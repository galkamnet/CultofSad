"""Тесты модуля модерации: warn/mute/ban, тишина бана, изоляция команд, панель владельца."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111,222")

import database  # noqa: E402
import repositories as repo  # noqa: E402
from handlers import admin_group_reply, cmd_start, ticket_callback  # noqa: E402
from moderation_handlers import (  # noqa: E402
    cmd_ban_admin,
    cmd_ban_user,
    cmd_mute,
    cmd_unban_user,
    cmd_unmute,
    cmd_unwarn,
    cmd_warn,
    parse_duration_token,
)
from owner_handlers import _render_moderation  # noqa: E402
from utils import _field  # noqa: E402


class FakeState:
    """Минимальный FSMContext-заменитель для прямых вызовов хендлеров."""

    def __init__(self) -> None:
        self.state = None
        self.data: dict = {}
        self.cleared = False

    async def set_state(self, state) -> None:
        self.state = state

    async def set_data(self, data: dict) -> None:
        self.data.update(data)

    async def get_data(self) -> dict:
        return dict(self.data)

    async def clear(self) -> None:
        self.state = None
        self.data = {}
        self.cleared = True


def _fake_bot() -> SimpleNamespace:
    return SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=555)),
        get_chat=AsyncMock(return_value=SimpleNamespace(id=424242)),
    )


def _fake_message(tg_user_id: int, text: str, username: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        from_user=SimpleNamespace(id=tg_user_id, username=username),
        text=text,
        answer=AsyncMock(),
        chat=SimpleNamespace(type="private", id=tg_user_id),
    )


class TestDurationParsing(unittest.TestCase):
    def test_parse_duration_token(self) -> None:
        self.assertEqual(parse_duration_token("7d"), (timedelta(days=7), False))
        self.assertEqual(parse_duration_token("12H"), (timedelta(hours=12), False))
        self.assertEqual(parse_duration_token("perm"), (None, True))
        self.assertEqual(parse_duration_token("Permanent"), (None, True))
        self.assertIsNone(parse_duration_token("Спам"))
        self.assertIsNone(parse_duration_token("0d"))
        self.assertIsNone(parse_duration_token(""))


class TestModerationHandlers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_moderation_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        self.bot = _fake_bot()

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _target_admin(self):
        admin = await repo.create_admin(
            self.conn,
            tg_user_id=9001,
            display_tag="Support",
            role="admin",
            telegram_username="SupportUser",
        )
        universal = await repo.get_category_by_slug(self.conn, "universal")
        await repo.insert_admin_categories(self.conn, _field(admin, "id"), [_field(universal, "id")])
        return admin

    async def _assigned_ticket(self, admin_id: int, tg_user_id: int = 7001):
        user = await repo.ensure_user(self.conn, tg_user_id)
        category = await repo.get_category_by_slug(self.conn, "support")
        ticket = await repo.create_ticket(
            self.conn, user_id=_field(user, "id"), category_id=_field(category, "id")
        )
        await repo.assign_ticket(self.conn, _field(ticket, "id"), admin_id)
        return ticket

    def _answered_text(self, message) -> str:
        self.assertTrue(message.answer.await_count >= 1)
        return str(message.answer.call_args[0][0])

    async def test_warn_creates_warning_notifies_and_logs(self) -> None:
        target = await self._target_admin()
        message = _fake_message(111, "/warn @SupportUser 7d Игнорирование тикетов.")
        await cmd_warn(message, self.bot)  # type: ignore[arg-type]

        warnings = await repo.list_active_admin_warnings(self.conn, _field(target, "id"))
        self.assertEqual(len(warnings), 1)
        self.assertEqual(_field(warnings[0], "reason"), "Игнорирование тикетов.")
        self.assertIsNotNone(_field(warnings[0], "expires_at"))

        self.bot.send_message.assert_awaited()
        dm_kwargs = self.bot.send_message.call_args.kwargs
        self.assertEqual(dm_kwargs["chat_id"], 9001)
        self.assertIn("Предупреждение от Администрации", dm_kwargs["text"])
        self.assertIn("Игнорирование тикетов.", dm_kwargs["text"])

        cursor = await self.conn.execute(
            "SELECT action, target_type FROM moderation_logs WHERE action = 'warn'"
        )
        row = await cursor.fetchone()
        self.assertIsNotNone(row)
        self.assertIn("Предупреждение выдано #Support", self._answered_text(message))

    async def test_warn_resolves_at_username_by_display_tag_fallback(self) -> None:
        # Админ добавлен по tg_id: telegram_username в БД пуст, тег совпадает с именем без '@'.
        target = await repo.create_admin(
            self.conn, tg_user_id=9002, display_tag="Phantomqo", role="admin", telegram_username=None
        )
        message = _fake_message(111, "/warn @Phantomqo 7d Причина.")
        await cmd_warn(message, self.bot)  # type: ignore[arg-type]
        self.assertEqual(
            await repo.count_active_admin_warnings(self.conn, _field(target, "id")), 1
        )
        self.assertIn("Предупреждение выдано #Phantomqo", self._answered_text(message))

    async def test_warn_resolves_at_username_via_telegram_api_and_heals_db(self) -> None:
        target = await repo.create_admin(
            self.conn, tg_user_id=9003, display_tag="Support", role="admin", telegram_username=None
        )
        bot = _fake_bot()
        bot.get_chat = AsyncMock(return_value=SimpleNamespace(id=9003))
        message = _fake_message(111, "/warn @BrandNewName 7d Причина.")
        await cmd_warn(message, bot)  # type: ignore[arg-type]
        self.assertEqual(
            await repo.count_active_admin_warnings(self.conn, _field(target, "id")), 1
        )
        updated = await repo.get_admin_by_tg_id(self.conn, 9003)
        self.assertEqual(_field(updated, "telegram_username"), "BrandNewName")

    async def test_warn_requires_reason(self) -> None:
        target = await self._target_admin()
        message = _fake_message(111, "/warn @SupportUser 7d")
        await cmd_warn(message, self.bot)  # type: ignore[arg-type]
        self.assertIn("обязательна", self._answered_text(message))
        self.assertEqual(
            await repo.count_active_admin_warnings(self.conn, _field(target, "id")), 0
        )

    async def test_warn_default_period_is_seven_days(self) -> None:
        target = await self._target_admin()
        message = _fake_message(111, "/warn @SupportUser Причина без срока")
        await cmd_warn(message, self.bot)  # type: ignore[arg-type]
        warnings = await repo.list_active_admin_warnings(self.conn, _field(target, "id"))
        self.assertEqual(len(warnings), 1)
        expires = datetime.fromisoformat(str(_field(warnings[0], "expires_at")))
        delta = expires - repo.moderation_now()
        self.assertGreater(delta, timedelta(days=6))
        self.assertLess(delta, timedelta(days=8))

    async def test_three_warnings_auto_deactivate_and_return_tickets(self) -> None:
        target = await self._target_admin()
        ticket = await self._assigned_ticket(_field(target, "id"))
        last_message = None
        for _ in range(3):
            last_message = _fake_message(111, "/warn @SupportUser 7d Причина.")
            await cmd_warn(last_message, self.bot)  # type: ignore[arg-type]

        updated = await repo.get_admin_by_tg_id(self.conn, 9001)
        self.assertFalse(_field(updated, "is_active", 1))
        self.assertEqual(_field(updated, "role"), "admin")  # роль не меняется: деактивация через is_active

        ticket_after = await repo.get_ticket_details(self.conn, _field(ticket, "id"))
        self.assertEqual(_field(ticket_after, "status"), "open")
        self.assertIsNone(_field(ticket_after, "assigned_admin_id"))
        self.assertIn("автоматически деактивирован", self._answered_text(last_message))

    async def test_unwarn_clears_active_warnings(self) -> None:
        target = await self._target_admin()
        await cmd_warn(_fake_message(111, "/warn @SupportUser 7d Причина."), self.bot)  # type: ignore[arg-type]
        await cmd_unwarn(_fake_message(111, "/unwarn @SupportUser"))  # type: ignore[arg-type]
        self.assertEqual(
            await repo.count_active_admin_warnings(self.conn, _field(target, "id")), 0
        )

    async def test_mute_returns_tickets_blocks_take_and_reply(self) -> None:
        target = await self._target_admin()
        ticket = await self._assigned_ticket(_field(target, "id"))

        mute_message = _fake_message(111, "/mute @SupportUser 1h Перегрузка.")
        await cmd_mute(mute_message, self.bot)  # type: ignore[arg-type]
        self.assertTrue(await repo.is_admin_muted(self.conn, _field(target, "id")))
        after = await repo.get_ticket_details(self.conn, _field(ticket, "id"))
        self.assertEqual(_field(after, "status"), "open")
        self.assertIsNone(_field(after, "assigned_admin_id"))

        # Взятие тикета замьюченным админом запрещено.
        callback = SimpleNamespace(
            id="cb-mute-take-1",
            from_user=SimpleNamespace(id=9001, username="SupportUser"),
            data=f"ticket:take:{_field(ticket, 'id')}",
            message=SimpleNamespace(message_id=10, edit_text=AsyncMock(), edit_reply_markup=AsyncMock()),
            answer=AsyncMock(),
        )
        await ticket_callback(callback, self.bot)  # type: ignore[arg-type]
        _, kwargs = callback.answer.call_args
        self.assertIn("мут", str(kwargs.get("text")))
        self.assertTrue(kwargs.get("show_alert"))
        still_open = await repo.get_ticket_details(self.conn, _field(ticket, "id"))
        self.assertIsNone(_field(still_open, "assigned_admin_id"))

        # Reply в группе замьюченным админом запрещено.
        reply_message = SimpleNamespace(
            from_user=SimpleNamespace(id=9001, username="SupportUser"),
            chat=SimpleNamespace(id=-1001234567890),
            reply_to_message=SimpleNamespace(message_id=4242),
            text="Ответ пользователю",
            reply=AsyncMock(),
        )
        await admin_group_reply(reply_message, self.bot)  # type: ignore[arg-type]
        reply_message.reply.assert_awaited_once()
        self.assertIn("мут", str(reply_message.reply.call_args[0][0]))

    async def test_unmute_clears_mute(self) -> None:
        target = await self._target_admin()
        await cmd_mute(_fake_message(111, "/mute @SupportUser 1h Причина."), self.bot)  # type: ignore[arg-type]
        self.assertTrue(await repo.is_admin_muted(self.conn, _field(target, "id")))
        await cmd_unmute(_fake_message(111, "/unmute @SupportUser"))  # type: ignore[arg-type]
        self.assertFalse(await repo.is_admin_muted(self.conn, _field(target, "id")))

    async def test_ban_user_closes_tickets_and_silences_start(self) -> None:
        user = await repo.ensure_user(self.conn, 7001)
        category = await repo.get_category_by_slug(self.conn, "support")
        ticket = await repo.create_ticket(
            self.conn, user_id=_field(user, "id"), category_id=_field(category, "id")
        )

        message = _fake_message(111, "/ban 7001 24h Спам.")
        await cmd_ban_user(message, self.bot)  # type: ignore[arg-type]

        banned = await repo.get_user_by_tg_id(self.conn, 7001)
        self.assertTrue(_field(banned, "is_banned"))
        self.assertEqual(_field(banned, "ban_reason"), "Спам.")
        self.assertIsNotNone(_field(banned, "ban_expires_at"))
        self.assertTrue(await repo.is_user_banned(self.conn, 7001))

        ticket_after = await repo.get_ticket_details(self.conn, _field(ticket, "id"))
        self.assertEqual(_field(ticket_after, "status"), "closed")
        self.assertEqual(_field(ticket_after, "closed_reason"), "closed_by_moderation")

        # Тишина: /start забаненного не получает ответа.
        start_message = _fake_message(7001, "/start")
        await cmd_start(start_message)  # type: ignore[arg-type]
        start_message.answer.assert_not_awaited()

        # Разбан возвращает обычный ответ на /start.
        await cmd_unban_user(_fake_message(111, "/unban 7001"), self.bot)  # type: ignore[arg-type]
        self.assertFalse(await repo.is_user_banned(self.conn, 7001))
        start_message_2 = _fake_message(7001, "/start")
        await cmd_start(start_message_2)  # type: ignore[arg-type]
        start_message_2.answer.assert_awaited()

    async def test_ban_perm_and_reason_only_are_permanent(self) -> None:
        await cmd_ban_user(_fake_message(111, "/ban 7002 perm Реклама."), self.bot)  # type: ignore[arg-type]
        user = await repo.get_user_by_tg_id(self.conn, 7002)
        self.assertTrue(_field(user, "is_banned"))
        self.assertIsNone(_field(user, "ban_expires_at"))

        await cmd_ban_user(_fake_message(111, "/ban 7003 Просто спам"), self.bot)  # type: ignore[arg-type]
        user2 = await repo.get_user_by_tg_id(self.conn, 7003)
        self.assertTrue(_field(user2, "is_banned"))
        self.assertIsNone(_field(user2, "ban_expires_at"))
        self.assertEqual(_field(user2, "ban_reason"), "Просто спам")

    async def test_expired_ban_is_lazily_cleared(self) -> None:
        await repo.set_user_ban(
            self.conn, 7009, reason="Старый бан", expires_at=repo.moderation_now() - timedelta(hours=1)
        )
        self.assertFalse(await repo.is_user_banned(self.conn, 7009))
        user = await repo.get_user_by_tg_id(self.conn, 7009)
        self.assertFalse(_field(user, "is_banned"))

    async def test_ban_admin_deactivates_and_returns_tickets(self) -> None:
        target = await self._target_admin()
        ticket = await self._assigned_ticket(_field(target, "id"))
        message = _fake_message(111, "/ban_admin @SupportUser Нарушение правил.")
        await cmd_ban_admin(message, self.bot)  # type: ignore[arg-type]

        updated = await repo.get_admin_by_tg_id(self.conn, 9001)
        self.assertFalse(_field(updated, "is_active", 1))
        after = await repo.get_ticket_details(self.conn, _field(ticket, "id"))
        self.assertEqual(_field(after, "status"), "open")
        self.assertIsNone(_field(after, "assigned_admin_id"))
        self.assertIn("деактивирован", self._answered_text(message))

    async def test_moderation_panel_lists_and_buttons(self) -> None:
        target = await self._target_admin()
        await cmd_warn(_fake_message(111, "/warn @SupportUser 7d Причина."), self.bot)  # type: ignore[arg-type]
        await cmd_mute(_fake_message(111, "/mute @SupportUser 1h Причина."), self.bot)  # type: ignore[arg-type]
        await cmd_ban_user(_fake_message(111, "/ban 7010 perm Спам."), self.bot)  # type: ignore[arg-type]

        callback_message = SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock())
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=111), message=callback_message, answer=AsyncMock()
        )
        await _render_moderation(callback, self.conn)  # type: ignore[arg-type]

        callback_message.edit_text.assert_awaited_once()
        text = str(callback_message.edit_text.call_args[0][0])
        self.assertIn("Модерация", text)
        self.assertIn("#Support", text)
        self.assertIn("7010", text)

        markup = callback_message.edit_text.call_args.kwargs["reply_markup"]
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertTrue(any(c and c.startswith("owner:mod_unwarn:") for c in callbacks), callbacks)
        self.assertTrue(any(c and c.startswith("owner:mod_unmute:") for c in callbacks), callbacks)
        self.assertIn("owner:mod_unban:7010", callbacks)


class TestModerationCommandIsolation(unittest.IsolatedAsyncioTestCase):
    """Служебные команды модерации не срабатывают для обычных пользователей и admin."""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_moderation_router_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        target = await repo.create_admin(
            self.conn,
            tg_user_id=9001,
            display_tag="Support",
            role="admin",
            telegram_username="SupportUser",
        )
        self.target_id = _field(target, "id")

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_filters_reject_plain_user_and_admin(self) -> None:
        from middleware import IsAdminCommandAllowed
        from owner_handlers import IsOwnerFilter

        owner_filter = IsOwnerFilter()
        admin_filter = IsAdminCommandAllowed()

        plain = SimpleNamespace(from_user=SimpleNamespace(id=31337))
        plain_admin = SimpleNamespace(from_user=SimpleNamespace(id=9001))
        owner = SimpleNamespace(from_user=SimpleNamespace(id=111))

        self.assertFalse(await owner_filter(plain))
        self.assertFalse(await admin_filter(plain))
        self.assertFalse(await owner_filter(plain_admin))  # обычный admin — не owner
        self.assertTrue(await admin_filter(plain_admin))
        self.assertTrue(await owner_filter(owner))
        self.assertTrue(await admin_filter(owner))

    async def test_feed_update_routing_owner_and_plain_user(self) -> None:
        """Через свежий роутер: owner /warn проходит, обычный пользователь — нет.

        Свежий Router нужен, чтобы не прицеплять модульные синглтоны раньше
        test_module2.test_dispatcher_builds (повторный include падает).
        """
        from aiogram import Bot, Dispatcher, F, Router
        from aiogram.client.session.base import BaseSession
        from aiogram.enums import ChatType
        from aiogram.filters import Command
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.types import Chat, Message, Update, User

        from moderation_handlers import cmd_moderation_wrong_chat
        from middleware import IsAdminCommandAllowed
        from owner_handlers import IsOwnerFilter

        class MockSession(BaseSession):
            def __init__(self) -> None:
                super().__init__()
                self.calls = []
                self._next_id = 2000

            async def make_request(self, bot, method, timeout=None):
                self.calls.append(method)
                if type(method).__name__ in {
                    "SendMessage",
                    "SendPhoto",
                    "EditMessageText",
                    "EditMessageReplyMarkup",
                    "AnswerCallbackQuery",
                }:
                    self._next_id += 1
                    return SimpleNamespace(message_id=self._next_id)
                return True

            async def stream_content(self, *args, **kwargs):
                raise NotImplementedError
                yield  # noqa: unreachable

            async def close(self) -> None:
                pass

        session = MockSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        try:
            fresh_router = Router(name="moderation_test_fresh")
            fresh_router.message.register(
                cmd_warn,
                Command("warn"),
                F.chat.type == ChatType.PRIVATE,
                IsOwnerFilter(),
                IsAdminCommandAllowed(),
            )
            fresh_router.message.register(
                cmd_moderation_wrong_chat,
                Command("warn", "unwarn", "mute", "unmute", "ban", "unban", "ban_admin"),
            )
            dispatcher = Dispatcher(storage=MemoryStorage())
            dispatcher.include_router(fresh_router)

            plain_user = User(id=31337, is_bot=False, first_name="Plain")
            await dispatcher.feed_update(
                bot,
                Update(
                    update_id=1,
                    message=Message(
                        message_id=1,
                        date=datetime.now(),
                        chat=Chat(id=31337, type="private"),
                        from_user=plain_user,
                        text="/warn @SupportUser 7d Попытка.",
                    ),
                ),
            )
            self.assertEqual(
                await repo.count_active_admin_warnings(self.conn, self.target_id), 0
            )

            # Owner в группе: подсказка «только в ЛС», варн не создаётся.
            owner = User(id=111, is_bot=False, first_name="Owner", username="owner111")
            await dispatcher.feed_update(
                bot,
                Update(
                    update_id=15,
                    message=Message(
                        message_id=15,
                        date=datetime.now(),
                        chat=Chat(id=-1001234567890, type="supergroup"),
                        from_user=owner,
                        text="/warn @SupportUser 7d В группе.",
                    ),
                ),
            )
            self.assertEqual(
                await repo.count_active_admin_warnings(self.conn, self.target_id), 0
            )
            group_texts = [
                str(getattr(m, "text", "") or "")
                for m in session.calls  # type: ignore[attr-defined]
                if type(m).__name__ == "SendMessage"
            ]
            # В группах /warn обслуживает moderation_commands_router;
            # fallback-молчит, чтобы не дублировать ответ. Признак изоляции —
            # отсутствие прямого ответа и отсутствие варна.
            self.assertEqual(group_texts, [], group_texts)

            await dispatcher.feed_update(
                bot,
                Update(
                    update_id=2,
                    message=Message(
                        message_id=2,
                        date=datetime.now(),
                        chat=Chat(id=111, type="private"),
                        from_user=owner,
                        text="/warn @SupportUser 7d Игнорирование тикетов.",
                    ),
                ),
            )
        finally:
            await bot.session.close()

        self.assertEqual(
            await repo.count_active_admin_warnings(self.conn, self.target_id), 1
        )
        send_methods = [
            m for m in session.calls if type(m).__name__ == "SendMessage"  # type: ignore[attr-defined]
        ]
        self.assertTrue(
            any(getattr(m, "chat_id", None) == 9001 for m in send_methods), send_methods
        )


if __name__ == "__main__":
    unittest.main()
