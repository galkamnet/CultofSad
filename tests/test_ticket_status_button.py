"""Тесты кнопки «📊 Статус обращения» и понятных статусов для пользователя."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Chat, Message, User

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111,222")

import database  # noqa: E402
import handlers as handlers_module  # noqa: E402
import handlers._legacy as legacy_module  # noqa: E402
import repositories as repo  # noqa: E402
from handlers import (  # noqa: E402
    close_my_ticket,
    cmd_start,
    cmd_status,
    continue_my_ticket,
    exhale,
    menu_settings,
    my_dialogs,
    status_check,
    user_first_ticket_message,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.base import StorageKey

from config import settings
from handlers._legacy import (  # noqa: E402
    WELCOME_IN_TICKET_TEXT,
    WELCOME_RETURNING_TEXT,
    _restore_welcome_menu,
    _user_status_phrase,
    admin_done,
    admin_sos,
    admin_take,
    admin_transfer_start,
    close_ticket_callback,
    cmd_close,
    cmd_status_private,
    my_ticket_callback,
    transfer_waiting_target,
    transfer_waiting_reason,
    cmd_myticket,
)
from repositories import insert_group_mapping
from keyboards import (  # noqa: E402
    MENU_CLOSE_TICKET_PREFIX,
    MENU_CONTINUE_TICKET_CALLBACK,
    MENU_EXHALE_CALLBACK,
    MENU_MY_DIALOGS_CALLBACK,
    MENU_SETTINGS_CALLBACK,
    MENU_STATUS_CALLBACK,
    dynamic_welcome_keyboard,
)

ADMIN_TG = 7201
USER_TG = 7202
CATEGORY_SLUG = "status_test"


def _keyboard_dump(markup):
    return [
        [(btn.text, btn.callback_data, btn.url) for btn in row]
        for row in markup.inline_keyboard
    ]


class TicketStatusButtonTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_status_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self._get_conn_patch = patch.object(handlers_module, "get_conn", lambda: self.conn)
        self._get_conn_patch.start()
        self._legacy_get_conn_patch = patch.object(
            legacy_module, "get_conn", lambda: self.conn
        )
        self._legacy_get_conn_patch.start()

        self.category = await repo.create_category(
            self.conn, name="Техподдержка", slug=CATEGORY_SLUG
        )
        self.admin = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="StatusAdmin", role="admin"
        )
        await repo.insert_admin_categories(
            self.conn, int(self.admin["id"]), [int(self.category["id"])]
        )
        self.user = await repo.ensure_user(self.conn, USER_TG)

    async def asyncTearDown(self) -> None:
        self._get_conn_patch.stop()
        self._legacy_get_conn_patch.stop()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- helpers ---

    async def _make_ticket(self, status: str = "open", assigned: bool = False):
        ticket = await repo.create_ticket(
            self.conn,
            user_id=self.user["id"],
            category_id=self.category["id"],
        )
        if status != "open":
            await self.conn.execute(
                "UPDATE tickets SET status = ? WHERE id = ?",
                (status, ticket["id"]),
            )
        if assigned:
            assigned_row = await repo.assign_ticket(self.conn, ticket["id"], self.admin["id"])
            self.assertIsNotNone(assigned_row)
        await self.conn.commit()
        return await repo.get_ticket_details(self.conn, ticket["id"])

    def _callback(self, callback_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=callback_id,
            from_user=SimpleNamespace(id=USER_TG),
            data=MENU_STATUS_CALLBACK,
            message=SimpleNamespace(answer=AsyncMock()),
            answer=AsyncMock(),
        )

    def _message(self, text: str) -> SimpleNamespace:
        return SimpleNamespace(
            from_user=SimpleNamespace(id=USER_TG),
            chat=Chat(id=USER_TG, type="private"),
            text=text,
            answer=AsyncMock(),
        )

    # --- /start ---

    async def test_cmd_start_shows_status_button_with_open_ticket(self) -> None:
        ticket = await self._make_ticket("open")
        message = self._message("/start")

        await cmd_start(message)

        message.answer.assert_awaited_once()
        kwargs = message.answer.call_args.kwargs
        dump = _keyboard_dump(kwargs["reply_markup"])
        # Пользователь в тикете: только управление им.
        self.assertEqual(
            dump[0],
            [("💬 Продолжить диалог #" + ticket["public_ref"], "menu:continue_ticket", None)],
        )
        self.assertEqual(
            dump[1],
            [("📍 Мой тикет", "user:status", None)],
        )
        self.assertEqual(
            dump[2],
            [("✅ Закрыть обращение", f"{MENU_CLOSE_TICKET_PREFIX}:{ticket['id']}", None)],
        )
        self.assertEqual(len(dump), 3)
        self.assertNotIn(MENU_STATUS_CALLBACK, [btn[1] for row in dump for btn in row])

    async def test_cmd_start_hides_status_button_without_ticket(self) -> None:
        message = self._message("/start")

        await cmd_start(message)

        dump = _keyboard_dump(message.answer.call_args.kwargs["reply_markup"])
        # Возвращающийся пользователь: начать + мои диалоги + настройки.
        self.assertEqual(
            dump[0],
            [("💬 Начать разговор", "menu:create_ticket", None)],
        )
        self.assertEqual(
            dump[1],
            [("📝 Мои диалоги", "menu:my_dialogs", None)],
        )
        self.assertEqual(
            dump[2],
            [("⚙️ Настройки", "menu:settings", None)],
        )
        self.assertEqual(len(dump), 3)
        self.assertNotIn(MENU_STATUS_CALLBACK, [btn[1] for row in dump for btn in row])

    async def test_cmd_start_hides_status_button_when_only_closed(self) -> None:
        await self._make_ticket("closed")
        message = self._message("/start")

        await cmd_start(message)

        dump = _keyboard_dump(message.answer.call_args.kwargs["reply_markup"])
        self.assertNotIn(MENU_STATUS_CALLBACK, [btn[1] for row in dump for btn in row])

    # --- кнопка статуса ---

    async def test_callback_shows_open_unassigned_ticket(self) -> None:
        await self._make_ticket("open")
        callback = self._callback("cb-status-open-1")

        await status_check(callback)

        callback.answer.assert_awaited_once()
        callback.message.answer.assert_awaited_once()
        text = callback.message.answer.await_args.args[0]
        self.assertEqual(callback.message.answer.await_args.kwargs["parse_mode"], "HTML")
        self.assertIn("📋 <b>СТАТУС ТВОЕГО ОБРАЩЕНИЯ</b>", text)
        self.assertIn(f"• Тема: {self.category['name']}", text)
        self.assertIn("• Этап: 🔍 Поиск свободного специалиста", text)
        self.assertIn("• Админ: Пока не назначен", text)
        self.assertIn(
            "<i>Если хочешь дополнить — просто напиши сообщение сюда.</i>",
            text,
        )

    async def test_callback_shows_assigned_in_progress_ticket(self) -> None:
        await self._make_ticket("in_progress", assigned=True)
        callback = self._callback("cb-status-progress-1")

        await status_check(callback)

        text = callback.message.answer.await_args.args[0]
        self.assertIn("• Этап: 💬 Специалист уже с тобой", text)
        self.assertIn("• Админ: #StatusAdmin", text)
        self.assertNotIn("Пока не назначен", text)

    async def test_callback_shows_waiting_user_as_with_specialist(self) -> None:
        await self._make_ticket("waiting_user", assigned=True)
        callback = self._callback("cb-status-waiting-1")

        await status_check(callback)

        text = callback.message.answer.await_args.args[0]
        self.assertIn("• Этап: 💬 Специалист уже с тобой", text)

    async def test_callback_without_ticket_shows_alert(self) -> None:
        callback = self._callback("cb-status-none-1")

        await status_check(callback)

        callback.message.answer.assert_not_awaited()
        _, kwargs = callback.answer.await_args
        self.assertTrue(kwargs.get("show_alert"))
        self.assertIn("нет обращения", kwargs.get("text", ""))

    # --- /status для совместимости ---

    async def test_status_command_shows_closed_ticket(self) -> None:
        await self._make_ticket("closed")
        message = self._message("/status")

        await cmd_status(message)

        text = message.answer.await_args.args[0]
        self.assertIn("• Этап: ✅ Обращение завершено", text)
        self.assertIn(f"• Тема: {self.category['name']}", text)

    async def test_status_command_without_ticket_hints_to_start(self) -> None:
        message = self._message("/status")

        await cmd_status(message)

        text = message.answer.await_args.args[0]
        self.assertIn("нет обращения", text)
        self.assertIn("/start", text)

    async def test_deep_link_shows_plain_status_phrase(self) -> None:
        ticket = await self._make_ticket("closed")
        message = self._message(f"/start {ticket['public_ref']}")

        await cmd_start(message)

        text = message.answer.await_args.args[0]
        self.assertIn("Статус: ✅ Обращение завершено", text)


    async def test_myticket_format_with_assigned_ticket(self) -> None:
        await self._make_ticket("in_progress", assigned=True)
        message = self._message("/myticket")

        await cmd_myticket(message)

        text = message.answer.await_args.args[0]
        self.assertIn("📋 Статус вашего обращения #", text)
        self.assertIn(f"Тема: {self.category['name']}", text)
        self.assertIn("Этап: 🟡 В работе", text)
        self.assertIn("Админ: StatusAdmin", text)
        self.assertIn("Время ожидания:", text)

    async def test_myticket_without_active_ticket(self) -> None:
        await self._make_ticket("closed")
        message = self._message("/myticket")

        await cmd_myticket(message)

        text = message.answer.await_args.args[0]
        self.assertEqual(text, "У вас сейчас нет открытых обращений.")

    async def test_close_command_closes_ticket_and_notifies_admins(self) -> None:
        ticket = await self._make_ticket("open")
        await insert_group_mapping(
            self.conn,
            ticket_id=int(ticket["id"]),
            group_chat_id=settings.admin_group_id,
            group_message_id=9991,
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        message = self._message("/close")
        message.answer.return_value = SimpleNamespace(message_id=7777)

        await cmd_close(message, bot)

        closed = await repo.get_ticket_details(self.conn, int(ticket["id"]))
        self.assertEqual(str(closed["status"]), "closed")
        self.assertEqual(str(closed["closed_reason"]), "user_closed")
        self.assertIn("Обращение закрыто. Спасибо!", message.answer.await_args.args[0])
        admin_text = bot.send_message.await_args.kwargs.get("text", "")
        self.assertIn("Пользователь закрыл тикет", admin_text)
        self.assertIn(f"#{closed['public_ref']}", admin_text)

    async def test_take_command_assigns_and_notifies_user(self) -> None:
        ticket = await self._make_ticket("open")
        await insert_group_mapping(
            self.conn,
            ticket_id=int(ticket["id"]),
            group_chat_id=settings.admin_group_id,
            group_message_id=9992,
        )
        bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
        message = SimpleNamespace(
            message_id=6001,
            chat=Chat(id=settings.admin_group_id, type="group"),
            from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
            text="/take",
            reply_to_message=SimpleNamespace(message_id=9992),
            answer=AsyncMock(),
            reply=AsyncMock(),
            bot=bot,
        )

        await admin_take(message, bot)

        updated = await repo.get_ticket_details(self.conn, int(ticket["id"]))
        self.assertEqual(int(updated["assigned_admin_id"]), int(self.admin["id"]))
        self.assertEqual(str(updated["status"]), "in_progress")
        message.reply.assert_awaited_with("✅ Тикет взят в работу.")
        user_text = bot.send_message.await_args.kwargs.get("text", "")
        self.assertIn("Ваш тикет взял в работу", user_text)

    async def test_transfer_command_reassigns_and_records_reason(self) -> None:
        second = await repo.create_admin(
            self.conn,
            tg_user_id=7203,
            display_tag="SecondAdmin",
            role="admin",
            telegram_username="second_admin",
        )
        self.assertIsNotNone(second)
        ticket = await self._make_ticket("open")
        await insert_group_mapping(
            self.conn,
            ticket_id=int(ticket["id"]),
            group_chat_id=settings.admin_group_id,
            group_message_id=9993,
        )
        bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
        message = SimpleNamespace(
            message_id=6002,
            chat=Chat(id=settings.admin_group_id, type="group"),
            from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
            text="/transfer @second_admin тест причина",
            reply_to_message=SimpleNamespace(message_id=9993),
            answer=AsyncMock(),
            reply=AsyncMock(),
            bot=bot,
        )
        state = FSMContext(
            MemoryStorage(),
            StorageKey(bot_id=1, chat_id=settings.admin_group_id, user_id=ADMIN_TG),
        )

        await admin_transfer_start(message, state)

        updated = await repo.get_ticket_details(self.conn, int(ticket["id"]))
        self.assertEqual(int(updated["assigned_admin_id"]), int(second["id"]))
        self.assertEqual(str(updated["status"]), "in_progress")
        cursor = await self.conn.execute(
            "SELECT text FROM messages WHERE ticket_id = ? ORDER BY id DESC LIMIT 1",
            (int(ticket["id"]),),
        )
        history = await cursor.fetchone()
        self.assertIsNotNone(history)
        self.assertIn("Передача тикета", history[0])
        self.assertIn("тест причина", history[0])
        self.assertIn("Вам передан тикет", bot.send_message.await_args.kwargs.get("text", ""))


    async def test_done_command_closes_and_notifies_user(self) -> None:
        ticket = await self._make_ticket("open")
        await insert_group_mapping(
            self.conn,
            ticket_id=int(ticket["id"]),
            group_chat_id=settings.admin_group_id,
            group_message_id=9994,
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        message = SimpleNamespace(
            message_id=6003,
            chat=Chat(id=settings.admin_group_id, type="group"),
            from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
            text="/done",
            reply_to_message=SimpleNamespace(message_id=9994),
            answer=AsyncMock(),
            reply=AsyncMock(),
            bot=bot,
        )

        await admin_done(message, bot)

        closed = await repo.get_ticket_details(self.conn, int(ticket["id"]))
        self.assertEqual(str(closed["status"]), "closed")
        self.assertEqual(str(closed["closed_reason"]), "admin_done")
        user_text = bot.send_message.await_args.kwargs.get("text", "")
        self.assertIn("Обращение завершено", user_text)
        self.assertIn(f"#{closed['public_ref']}", user_text)
        message.reply.assert_awaited()

    async def test_sos_command_creates_summons(self) -> None:
        ticket = await self._make_ticket("open")
        await insert_group_mapping(
            self.conn,
            ticket_id=int(ticket["id"]),
            group_chat_id=settings.admin_group_id,
            group_message_id=9995,
        )
        bot = SimpleNamespace(
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        message = SimpleNamespace(
            message_id=6004,
            chat=Chat(id=settings.admin_group_id, type="group"),
            from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
            text="/sos",
            reply_to_message=SimpleNamespace(message_id=9995),
            answer=AsyncMock(),
            reply=AsyncMock(),
            bot=bot,
        )

        await admin_sos(message, bot)

        cursor = await self.conn.execute(
            "SELECT COUNT(*) FROM summons WHERE ticket_id = ?",
            (int(ticket["id"]),),
        )
        row = await cursor.fetchone()
        self.assertGreaterEqual(int(row[0]), 1)
        message.reply.assert_awaited()

    async def test_transfer_without_args_asks_then_reassigns(self) -> None:
        second = await repo.create_admin(
            self.conn,
            tg_user_id=7204,
            display_tag="ThirdAdmin",
            role="admin",
            telegram_username="third_admin",
        )
        self.assertIsNotNone(second)
        ticket = await self._make_ticket("open")
        await insert_group_mapping(
            self.conn,
            ticket_id=int(ticket["id"]),
            group_chat_id=settings.admin_group_id,
            group_message_id=9996,
        )
        bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
        start = SimpleNamespace(
            message_id=6005,
            chat=Chat(id=settings.admin_group_id, type="group"),
            from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
            text="/transfer",
            reply_to_message=SimpleNamespace(message_id=9996),
            answer=AsyncMock(),
            reply=AsyncMock(),
            bot=bot,
        )
        state = FSMContext(
            MemoryStorage(),
            StorageKey(bot_id=1, chat_id=settings.admin_group_id, user_id=ADMIN_TG),
        )

        await admin_transfer_start(start, state)
        start.reply.assert_awaited_with("Кому передать тикет? Ответьте @username.")

        target_message = SimpleNamespace(
            message_id=6006,
            chat=Chat(id=settings.admin_group_id, type="group"),
            from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
            text="@third_admin",
            answer=AsyncMock(),
            reply=AsyncMock(),
            bot=bot,
        )
        await transfer_waiting_target(target_message, state)
        target_message.reply.assert_awaited_with(
            "Причина передачи (можно не указывать):"
        )

        reason_message = SimpleNamespace(
            message_id=6007,
            chat=Chat(id=settings.admin_group_id, type="group"),
            from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
            text="нужна смена рук",
            answer=AsyncMock(),
            reply=AsyncMock(),
            bot=bot,
        )
        await transfer_waiting_reason(reason_message, state, bot)

        updated = await repo.get_ticket_details(self.conn, int(ticket["id"]))
        self.assertEqual(int(updated["assigned_admin_id"]), int(second["id"]))


    async def test_close_menu_button_closes_user_ticket(self) -> None:
        ticket = await self._make_ticket("open")
        bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
        callback = SimpleNamespace(
            id="cb-close-menu-1",
            from_user=User(id=USER_TG, is_bot=False, first_name="User"),
            data=f"menu:close_ticket:{ticket['id']}",
            message=SimpleNamespace(
                chat=Chat(id=USER_TG, type="private"),
                answer=AsyncMock(return_value=SimpleNamespace(message_id=7788)),
            ),
            answer=AsyncMock(),
            bot=bot,
        )

        await close_ticket_callback(callback)

        closed = await repo.get_ticket_details(self.conn, int(ticket["id"]))
        self.assertEqual(str(closed["status"]), "closed")
        self.assertEqual(str(closed["closed_reason"]), "user_closed")
        callback.answer.assert_awaited()
        user_text = callback.message.answer.await_args.args[0]
        self.assertIn("Обращение закрыто. Спасибо!", user_text)
        self.assertIn("Пользователь закрыл тикет", bot.send_message.await_args.kwargs["text"])


    async def test_status_private_uses_new_format(self) -> None:
        await self._make_ticket("in_progress", assigned=True)
        message = self._message("/status")

        await cmd_status_private(message)

        text = message.answer.await_args.args[0]
        self.assertIn("📋 Статус вашего обращения #", text)
        self.assertIn("Этап: 🟡 В работе", text)
        self.assertIn("Админ: StatusAdmin", text)


    async def test_my_ticket_menu_button_shows_status(self) -> None:
        ticket = await self._make_ticket("in_progress", assigned=True)
        callback = SimpleNamespace(
            id="cb-my-ticket-1",
            from_user=User(id=USER_TG, is_bot=False, first_name="User"),
            data="user:status",
            message=SimpleNamespace(
                chat=Chat(id=USER_TG, type="private"),
                answer=AsyncMock(return_value=SimpleNamespace(message_id=7789)),
            ),
            answer=AsyncMock(),
            bot=SimpleNamespace(),
        )

        await my_ticket_callback(callback)

        text = callback.message.answer.await_args.args[0]
        self.assertIn("📋 Статус вашего обращения #", text)
        self.assertIn(f"#{ticket['public_ref']}", text)
        self.assertIn("Этап: 🟡 В работе", text)


class TicketStatusRestoreMenuTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_status_restore_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        self._get_conn_patch = patch.object(handlers_module, "get_conn", lambda: self.conn)
        self._get_conn_patch.start()
        self._legacy_get_conn_patch = patch.object(
            legacy_module, "get_conn", lambda: self.conn
        )
        self._legacy_get_conn_patch.start()
        self.category = await repo.create_category(
            self.conn, name="Техподдержка", slug=CATEGORY_SLUG
        )
        self.user = await repo.ensure_user(self.conn, USER_TG)

    async def asyncTearDown(self) -> None:
        self._get_conn_patch.stop()
        self._legacy_get_conn_patch.stop()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _make_ticket(self, status: str = "open"):
        ticket = await repo.create_ticket(
            self.conn,
            user_id=self.user["id"],
            category_id=self.category["id"],
        )
        if status != "open":
            await self.conn.execute(
                "UPDATE tickets SET status = ? WHERE id = ?",
                (status, ticket["id"]),
            )
        await self.conn.commit()
        return ticket

    async def test_restore_menu_adds_status_button_after_creation(self) -> None:
        ticket = await self._make_ticket("open")
        bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())

        await _restore_welcome_menu(  # type: ignore[arg-type]
            bot, self.conn, self.user["id"], message_id=555, chat_id=USER_TG
        )

        bot.edit_message_text.assert_awaited_once()
        kwargs = bot.edit_message_text.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], USER_TG)
        self.assertEqual(kwargs["message_id"], 555)
        self.assertEqual(kwargs["text"], WELCOME_IN_TICKET_TEXT.format(ref=ticket["public_ref"]))
        dump = _keyboard_dump(kwargs["reply_markup"])
        self.assertEqual(
            dump[0],
            [("💬 Продолжить диалог #" + ticket["public_ref"], "menu:continue_ticket", None)],
        )
        self.assertEqual(dump[1], [("📍 Мой тикет", "user:status", None)])
        self.assertEqual(
            dump[2],
            [("✅ Закрыть обращение", f"menu:close_ticket:{ticket['id']}", None)],
        )
        # «Кто на смене?» — пользовательская кнопка, без слэш-команд
        self.assertEqual(dump[3], [("🟢 Кто на смене?", "adm:who_on_shift", None)])
        self.assertEqual(len(dump), 4)

    async def test_restore_menu_without_ticket_hides_button(self) -> None:
        bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())

        await _restore_welcome_menu(  # type: ignore[arg-type]
            bot, self.conn, self.user["id"], message_id=556, chat_id=USER_TG
        )

        dump = _keyboard_dump(bot.edit_message_text.await_args.kwargs["reply_markup"])
        self.assertEqual(dump[0], [("💬 Начать разговор", "menu:create_ticket", None)])
        self.assertEqual(dump[1], [("📝 Мои диалоги", "menu:my_dialogs", None)])
        self.assertEqual(dump[2], [("⚙️ Настройки", "menu:settings", None)])
        # «Кто на смене?» присутствует и в меню без обращения
        self.assertEqual(dump[3], [("🟢 Кто на смене?", "adm:who_on_shift", None)])
        self.assertEqual(len(dump), 4)
        self.assertNotIn(MENU_STATUS_CALLBACK, [btn[1] for row in dump for btn in row])

    async def test_restore_menu_skips_duplicate_when_not_modified(self) -> None:
        await self._make_ticket("open")
        bot = SimpleNamespace(
            edit_message_text=AsyncMock(side_effect=Exception("Bad Request: message is not modified")),
            send_message=AsyncMock(),
        )

        await _restore_welcome_menu(  # type: ignore[arg-type]
            bot, self.conn, self.user["id"], message_id=557, chat_id=USER_TG
        )

        bot.send_message.assert_not_awaited(), "Не должно быть дубля меню"

    async def test_restore_menu_falls_back_to_new_message(self) -> None:
        ticket = await self._make_ticket("open")
        bot = SimpleNamespace(
            edit_message_text=AsyncMock(side_effect=Exception("Bad Request: message to edit not found")),
            send_message=AsyncMock(),
        )

        await _restore_welcome_menu(  # type: ignore[arg-type]
            bot, self.conn, self.user["id"], message_id=558, chat_id=USER_TG
        )

        bot.send_message.assert_awaited_once()
        dump = _keyboard_dump(bot.send_message.await_args.kwargs["reply_markup"])
        self.assertEqual(
            dump[0],
            [("💬 Продолжить диалог #" + ticket["public_ref"], "menu:continue_ticket", None)],
        )


class _MockSession(BaseSession):
    """Session-заглушка: пишет вызовы API, сеть не трогает."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self._next_id = 1000

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = type(method).__name__
        if name == "AnswerCallbackQuery":
            return True
        if name in {"SendMessage", "EditMessageText", "EditMessageReplyMarkup"}:
            self._next_id += 1
            return SimpleNamespace(
                message_id=self._next_id,
                chat_id=getattr(method, "chat_id", None),
                text=getattr(method, "text", None),
                edit_text=AsyncMock(),
                answer=AsyncMock(),
                delete=AsyncMock(),
            )
        return True

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError
        yield  # pragma: no cover

    async def close(self) -> None:
        pass

    def named(self, name: str) -> list[object]:
        return [call for call in self.calls if type(call).__name__ == name]


class _FakeState:
    def __init__(self, data: dict) -> None:
        self.data = dict(data)
        self.state = None
        self.cleared = False

    async def set_state(self, state) -> None:
        self.state = state

    async def set_data(self, data: dict) -> None:
        self.data = dict(data)

    async def get_data(self) -> dict:
        return dict(self.data)

    async def clear(self) -> None:
        self.state = None
        self.data = {}
        self.cleared = True


class TicketCreationFlowTest(unittest.IsolatedAsyncioTestCase):
    """Создание тикета обновляет сообщение меню: появляется кнопка статуса."""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_status_flow_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        self._get_conn_patch = patch.object(handlers_module, "get_conn", lambda: self.conn)
        self._get_conn_patch.start()
        self._legacy_get_conn_patch = patch.object(
            legacy_module, "get_conn", lambda: self.conn
        )
        self._legacy_get_conn_patch.start()
        self.category = await repo.create_category(
            self.conn, name="Техподдержка", slug=CATEGORY_SLUG
        )
        self.user = await repo.ensure_user(self.conn, USER_TG)
        self.session = _MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)

    async def asyncTearDown(self) -> None:
        self._get_conn_patch.stop()
        self._legacy_get_conn_patch.stop()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_creation_restores_welcome_menu_with_status_button(self) -> None:
        state = _FakeState(
            {
                "category_id": self.category["id"],
                "category_slug": self.category["slug"],
                "category_name": self.category["name"],
                "welcome_message_id": 777,
                "welcome_chat_id": USER_TG,
            }
        )
        message = SimpleNamespace(
            message_id=100,
            date=datetime.now(),
            chat=Chat(id=USER_TG, type="private"),
            from_user=User(id=USER_TG, is_bot=False, first_name="Test"),
            text="нужен совет",
            answer=AsyncMock(),
        )

        await user_first_ticket_message(message, state, self.bot)  # type: ignore[arg-type]

        cursor = await self.conn.execute(
            "SELECT COUNT(*) FROM tickets WHERE user_id = ?", (self.user["id"],)
        )
        row = await cursor.fetchone()
        self.assertEqual(int(row[0]), 1)

        ticket_row = await self.conn.execute(
            "SELECT id, public_ref FROM tickets WHERE user_id = ?", (self.user["id"],)
        )
        ticket_id, ticket_ref = await ticket_row.fetchone()

        edits = [
            call
            for call in self.session.named("EditMessageText")
            if int(getattr(call, "chat_id")) == USER_TG
            and int(getattr(call, "message_id")) == 777
        ]
        self.assertEqual(len(edits), 1, "Меню должно быть обновлено ровно один раз")
        edit = edits[0]
        self.assertEqual(int(getattr(edit, "chat_id")), USER_TG)
        self.assertEqual(int(getattr(edit, "message_id")), 777)
        self.assertEqual(
            getattr(edit, "text"), WELCOME_IN_TICKET_TEXT.format(ref=ticket_ref)
        )
        dump = _keyboard_dump(getattr(edit, "reply_markup"))
        self.assertEqual(
            dump[0],
            [("💬 Продолжить диалог #" + ticket_ref, "menu:continue_ticket", None)],
        )
        self.assertEqual(
            dump[1], [("📍 Мой тикет", "user:status", None)])
        self.assertEqual(
            dump[2],
            [("✅ Закрыть обращение", f"menu:close_ticket:{ticket_id}", None)],
        )
        # в пользовательском меню есть «Кто на смене?» (без слэш-команд)
        self.assertEqual(dump[3], [("🟢 Кто на смене?", "adm:who_on_shift", None)])
        self.assertEqual(len(dump), 4)


class TicketStatusPhrasesTest(unittest.TestCase):
    def test_phrases_for_all_technical_statuses(self) -> None:
        self.assertEqual(
            _user_status_phrase("open"),
            "🔍 Поиск свободного специалиста",
        )
        self.assertEqual(
            _user_status_phrase("in_progress"),
            "💬 Специалист уже с тобой",
        )
        self.assertEqual(
            _user_status_phrase("waiting_user"),
            "💬 Специалист уже с тобой",
        )
        self.assertEqual(
            _user_status_phrase("closed"),
            "✅ Обращение завершено",
        )

    def test_unknown_status_falls_back_to_searching(self) -> None:
        self.assertEqual(
            _user_status_phrase("weird"),
            "🔍 Поиск свободного специалиста",
        )
        self.assertEqual(_user_status_phrase(None), "🔍 Поиск свободного специалиста")


class DynamicMenuCallbacksTest(unittest.IsolatedAsyncioTestCase):
    """Обработчики кнопок динамического меню: они не должны быть мёртвыми."""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_dynamic_menu_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        self._get_conn_patch = patch.object(
            handlers_module, "get_conn", lambda: self.conn
        )
        self._get_conn_patch.start()
        self._legacy_get_conn_patch = patch.object(
            legacy_module, "get_conn", lambda: self.conn
        )
        self._legacy_get_conn_patch.start()
        self.category = await repo.create_category(
            self.conn, name="Техподдержка", slug="dynamic_menu"
        )
        self.user = await repo.ensure_user(self.conn, USER_TG)

    async def asyncTearDown(self) -> None:
        self._get_conn_patch.stop()
        self._legacy_get_conn_patch.stop()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _make_ticket(self, status: str = "open") -> Any:
        ticket = await repo.create_ticket(
            self.conn, user_id=self.user["id"], category_id=self.category["id"]
        )
        if status != "open":
            await self.conn.execute(
                "UPDATE tickets SET status = ? WHERE id = ?", (status, ticket["id"])
            )
        await self.conn.commit()
        return await repo.get_ticket_details(self.conn, ticket["id"])

    def _callback(self, data: str, callback_id: str = "cb-dynamic-1") -> SimpleNamespace:
        return SimpleNamespace(
            id=callback_id,
            from_user=SimpleNamespace(id=USER_TG),
            data=data,
            message=SimpleNamespace(
                answer=AsyncMock(),
                edit_text=AsyncMock(),
                message_id=555,
                chat=SimpleNamespace(id=USER_TG),
            ),
            answer=AsyncMock(),
        )

    async def test_exhale_sends_calm_message(self) -> None:
        callback = self._callback(MENU_EXHALE_CALLBACK, "cb-exhale-1")
        await exhale(callback)  # type: ignore[arg-type]
        callback.message.answer.assert_awaited_once()
        text = callback.message.answer.await_args.args[0]
        self.assertIn("Просто выдохнуть", text)
        callback.answer.assert_awaited()

    async def test_settings_shows_current_params(self) -> None:
        callback = self._callback(MENU_SETTINGS_CALLBACK, "cb-settings-1")
        await menu_settings(callback)  # type: ignore[arg-type]
        text = callback.message.answer.await_args.args[0]
        self.assertIn("Настройки", text)
        self.assertIn("Язык интерфейса: русский", text)

    async def test_my_dialogs_empty(self) -> None:
        callback = self._callback(MENU_MY_DIALOGS_CALLBACK, "cb-dialogs-empty-1")
        await my_dialogs(callback)  # type: ignore[arg-type]
        text = callback.message.answer.await_args.args[0]
        self.assertIn("Пока нет обращений", text)

    async def test_my_dialogs_lists_open_and_closed(self) -> None:
        open_ticket = await self._make_ticket("open")
        closed_ticket = await self._make_ticket("closed")
        callback = self._callback(MENU_MY_DIALOGS_CALLBACK, "cb-dialogs-2")
        await my_dialogs(callback)  # type: ignore[arg-type]
        text = callback.message.answer.await_args.args[0]
        self.assertIn(f"#{open_ticket['public_ref']}", text)
        self.assertIn(f"#{closed_ticket['public_ref']}", text)
        self.assertIn("Обращение завершено", text)

    async def test_continue_shows_status_and_prompt(self) -> None:
        await self._make_ticket("open")
        callback = self._callback(MENU_CONTINUE_TICKET_CALLBACK, "cb-continue-1")
        await continue_my_ticket(callback)  # type: ignore[arg-type]
        text = callback.message.answer.await_args.args[0]
        self.assertIn("СТАТУС ТВОЕГО ОБРАЩЕНИЯ", text)
        self.assertIn("просто напиши сообщение сюда", text)

    async def test_continue_without_ticket(self) -> None:
        callback = self._callback(MENU_CONTINUE_TICKET_CALLBACK, "cb-continue-2")
        await continue_my_ticket(callback)  # type: ignore[arg-type]
        text = callback.message.answer.await_args.args[0]
        self.assertIn("Активного диалога нет", text)

    async def test_close_closes_own_ticket_and_restores_menu(self) -> None:
        ticket = await self._make_ticket("open")
        bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
        callback = self._callback(
            f"{MENU_CLOSE_TICKET_PREFIX}:{ticket['id']}", "cb-close-1"
        )
        await close_my_ticket(callback, bot)  # type: ignore[arg-type]

        row = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(row["status"], "closed")
        self.assertEqual(row["closed_reason"], "closed_by_user")
        bot.edit_message_text.assert_awaited_once()
        dump = _keyboard_dump(bot.edit_message_text.await_args.kwargs["reply_markup"])
        self.assertEqual(dump[0], [("💬 Начать разговор", "menu:create_ticket", None)])
        self.assertEqual(dump[2], [("⚙️ Настройки", "menu:settings", None)])

    async def test_close_rejects_other_users_ticket(self) -> None:
        other = await repo.ensure_user(self.conn, 9999)
        ticket = await repo.create_ticket(
            self.conn, user_id=other["id"], category_id=self.category["id"]
        )
        await self.conn.commit()
        bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
        callback = self._callback(
            f"{MENU_CLOSE_TICKET_PREFIX}:{ticket['id']}", "cb-close-2"
        )
        await close_my_ticket(callback, bot)  # type: ignore[arg-type]

        row = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(row["status"], "open")
        callback.answer.assert_awaited()
        self.assertEqual(
            callback.answer.await_args.kwargs.get("text"), "Не нашёл этот диалог."
        )
        bot.edit_message_text.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
