"""Тесты публичных команд модерации в группах: /warn /unwarn /mute /ban.

Проверяются:
- права: обычный admin выполняет, стажёр получает «Нет прав», обычный пользователь молчит;
- /warn только пишет в БД и показывает счётчик, без автоматических наказаний;
- /unwarn удаляет последний варн;
- /mute и /ban вызывают Bot API и публикуют результат в группе;
- причина обрезается до 200 символов и экранируется для HTML;
- схема user_warnings соответствует ТЗ, legacy warnings не тронута.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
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
from aiogram import Bot, Dispatcher, Router  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import Chat, Message, Update, User  # noqa: E402

from trigger_handlers import _admin_group_policy  # noqa: E402
from handlers.moderation_commands import (  # noqa: E402
    _cmd_ban,
    _cmd_mute,
    _cmd_unwarn,
    _cmd_warn,
    _command_args,
    _split_hours,
    _split_target,
    register_commands,
)

GROUP_ID = -1001234567890
OWNER_ID = 111
ADMIN_ID = 9001
TARGET_ID = 777
PLAIN_USER_ID = 31337
DENIED_TEXT = "⛔️ Эта команда доступна только владельцу и совладельцам"
NO_RIGHTS_TEXT = "⛔️ Нет прав"


def _fake_bot() -> SimpleNamespace:
    async def get_chat(chat_id):
        if isinstance(chat_id, int) or str(chat_id).lstrip("-").isdigit():
            uid = int(chat_id)
            return SimpleNamespace(id=uid, username=f"user{uid}")
        name = str(chat_id).lstrip("@")
        return SimpleNamespace(id=777 if name == "user777" else 888, username=name)

    return SimpleNamespace(
        get_chat=AsyncMock(side_effect=get_chat),
        restrict_chat_member=AsyncMock(return_value=True),
        ban_chat_member=AsyncMock(return_value=True),
    )


def _fake_message(
    user_id: int,
    text: str,
    *,
    reply_to: SimpleNamespace | None = None,
    chat_id: int = GROUP_ID,
) -> SimpleNamespace:
    return SimpleNamespace(
        from_user=SimpleNamespace(
            id=user_id,
            username="owner111" if user_id == OWNER_ID else "mod9001",
        ),
        text=text,
        chat=SimpleNamespace(id=chat_id, type="supergroup"),
        reply_to_message=reply_to,
        entities=[],
        answer=AsyncMock(),
    )


def _sent_text(message: SimpleNamespace) -> str:
    assert message.answer.await_count >= 1
    return str(message.answer.call_args_list[0].args[0])


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_modcmd_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        owner = await repo.get_admin_by_tg_id(self.conn, OWNER_ID)
        if owner is None:
            await repo.create_admin(
                self.conn,
                tg_user_id=OWNER_ID,
                display_tag="Owner",
                role="owner",
                telegram_username="owner111",
            )
        self.admin = await repo.create_admin(
            self.conn,
            tg_user_id=ADMIN_ID,
            display_tag="Mod",
            role="admin",
            telegram_username="mod9001",
        )
        self.bot = _fake_bot()

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)


class HelperTests(unittest.TestCase):
    def test_split_hours_variants(self) -> None:
        self.assertEqual(_split_hours(["2", "Причина"]), (2, ["Причина"]))
        self.assertEqual(_split_hours(["2h", "Причина"]), (2, ["Причина"]))
        self.assertEqual(_split_hours(["2ч", "Причина"]), (2, ["Причина"]))
        self.assertEqual(_split_hours(["2", "ч", "Причина"]), (2, ["Причина"]))
        self.assertEqual(_split_hours(["0", "Причина"]), (0, ["Причина"]))
        self.assertEqual(_split_hours(["abc", "Причина"]), (None, ["abc", "Причина"]))
        self.assertEqual(_split_hours([]), (None, []))

    def test_split_target(self) -> None:
        self.assertEqual(
            _split_target(["@user777", "Причина"], None),
            ("@user777", ["Причина"]),
        )
        self.assertEqual(_split_target(["777", "Причина"], None), ("777", ["Причина"]))
        self.assertEqual(_split_target(["Причина"], 777), ("777", ["Причина"]))
        self.assertEqual(_split_target([], 777), ("777", []))

    def test_command_args_with_bot_mention(self) -> None:
        message = SimpleNamespace(text="/warn@MyBot @user777 Причина")
        self.assertEqual(_command_args(message, "warn"), "@user777 Причина")
        self.assertIsNone(_command_args(message, "mute"))


class SchemaTests(_Base):
    async def test_user_warnings_schema_and_index(self) -> None:
        cursor = await self.conn.execute("PRAGMA table_info(user_warnings)")
        columns = {row[1]: row[2].upper() for row in await cursor.fetchall()}
        self.assertEqual(columns["id"], "INTEGER")
        self.assertEqual(columns["user_id"], "INTEGER")
        self.assertEqual(columns["admin_id"], "INTEGER")
        self.assertEqual(columns["reason"], "TEXT")
        self.assertEqual(columns["created_at"], "INTEGER")

        cursor = await self.conn.execute("PRAGMA index_list(user_warnings)")
        indexes = {row[1] for row in await cursor.fetchall()}
        self.assertIn("idx_user_warnings_user_id", indexes)

    async def test_legacy_warnings_table_untouched(self) -> None:
        cursor = await self.conn.execute("PRAGMA table_info(warnings)")
        columns = {row[1] for row in await cursor.fetchall()}
        self.assertIn("issued_by_admin_id", columns)
        self.assertIn("expires_at", columns)
        self.assertNotIn("user_id", columns)


class HandlerTests(_Base):
    async def test_warn_inserts_and_does_not_punish(self) -> None:
        message = _fake_message(OWNER_ID, "/warn @user777 Реклама")
        await _cmd_warn(message, self.bot)

        rows = await repo.list_user_warnings(self.conn, TARGET_ID)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["admin_id"], OWNER_ID)
        self.assertEqual(rows[0]["reason"], "Реклама")

        text = _sent_text(message)
        self.assertIn("⚠️ ПРЕДУПРЕЖДЕНИЕ", text)
        self.assertIn("@user777", text)
        self.assertIn("Реклама", text)
        self.assertIn("1/3", text)
        self.bot.restrict_chat_member.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_warn_three_shows_3_and_no_action(self) -> None:
        texts = []
        for reason in ("Первый", "Второй", "Третий"):
            message = _fake_message(OWNER_ID, f"/warn @user777 {reason}")
            await _cmd_warn(message, self.bot)
            texts.append(_sent_text(message))

        self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 3)
        self.assertIn("3/3", texts[-1])
        self.assertNotIn("4/3", texts[-1])
        self.bot.restrict_chat_member.assert_not_awaited()
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_unwarn_removes_latest_only(self) -> None:
        await _cmd_warn(_fake_message(OWNER_ID, "/warn @user777 Первый"), self.bot)
        await _cmd_warn(_fake_message(OWNER_ID, "/warn @user777 Второй"), self.bot)

        message = _fake_message(OWNER_ID, "/unwarn @user777")
        await _cmd_unwarn(message, self.bot)

        rows = await repo.list_user_warnings(self.conn, TARGET_ID)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "Первый")
        text = _sent_text(message)
        self.assertIn("✅ ВАРН СНЯТ", text)
        self.assertIn("1/3", text)

    async def test_unwarn_without_warnings(self) -> None:
        message = _fake_message(OWNER_ID, "/unwarn @user777")
        await _cmd_unwarn(message, self.bot)
        self.assertEqual(_sent_text(message), "У пользователя нет активных варнов")
        self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 0)

    async def test_mute_restricts_and_publishes(self) -> None:
        before = int(datetime.now(timezone.utc).timestamp())
        message = _fake_message(OWNER_ID, "/mute @user777 2 Причина мутa")
        await _cmd_mute(message, self.bot)
        after = int(datetime.now(timezone.utc).timestamp())

        self.bot.restrict_chat_member.assert_awaited_once()
        kwargs = self.bot.restrict_chat_member.call_args.kwargs
        self.assertEqual(kwargs["chat_id"], GROUP_ID)
        self.assertEqual(kwargs["user_id"], TARGET_ID)
        self.assertGreaterEqual(kwargs["until_date"], before + 2 * 3600 - 5)
        self.assertLessEqual(kwargs["until_date"], after + 2 * 3600 + 5)
        self.assertFalse(kwargs["permissions"].can_send_messages)
        self.assertFalse(kwargs["permissions"].can_send_polls)
        self.assertFalse(kwargs["permissions"].can_send_other_messages)
        self.assertFalse(kwargs["permissions"].can_add_web_page_previews)

        text = _sent_text(message)
        self.assertIn("🚫 МУТ", text)
        self.assertIn("@user777", text)
        self.assertIn("Срок: 2 ч", text)
        self.assertIn("Причина: Причина мутa", text)
        self.assertIn("@user111", text)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_ban_kicks_and_publishes(self) -> None:
        message = _fake_message(OWNER_ID, "/ban @user777 Спам")
        await _cmd_ban(message, self.bot)

        self.bot.ban_chat_member.assert_awaited_once()
        kwargs = self.bot.ban_chat_member.call_args.kwargs
        self.assertEqual(kwargs["chat_id"], GROUP_ID)
        self.assertEqual(kwargs["user_id"], TARGET_ID)

        text = _sent_text(message)
        self.assertIn("🛑 БАН", text)
        self.assertIn("@user777", text)
        self.assertIn("Спам", text)
        self.assertIn("@user111", text)
        self.bot.restrict_chat_member.assert_not_awaited()

    async def test_reason_truncated_before_escaping(self) -> None:
        raw = "<b>" + ("x" * 300) + "</b>"
        message = _fake_message(OWNER_ID, f"/warn @user777 {raw}")
        await _cmd_warn(message, self.bot)

        rows = await repo.list_user_warnings(self.conn, TARGET_ID)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]["reason"]), 200)
        self.assertTrue(rows[0]["reason"].startswith("<b>"))

        text = _sent_text(message)
        self.assertIn("&lt;b&gt;", text)
        self.assertNotIn("<b>", text)

    async def test_missing_reason_shows_usage(self) -> None:
        message = _fake_message(OWNER_ID, "/warn @user777")
        await _cmd_warn(message, self.bot)
        self.assertIn("Использование", _sent_text(message))
        self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 0)

    async def test_invalid_hours_shows_error(self) -> None:
        message = _fake_message(OWNER_ID, "/mute @user777 минута Причина")
        await _cmd_mute(message, self.bot)
        self.assertIn("срок в часах", _sent_text(message))
        self.bot.restrict_chat_member.assert_not_awaited()

    async def test_reply_mode_resolves_target(self) -> None:
        reply = SimpleNamespace(from_user=SimpleNamespace(id=TARGET_ID, username="user777"))
        message = _fake_message(
            OWNER_ID,
            "/mute 2 Причина ответом",
            reply_to=reply,
        )
        await _cmd_mute(message, self.bot)
        self.bot.restrict_chat_member.assert_awaited_once()
        self.assertEqual(self.bot.restrict_chat_member.call_args.kwargs["user_id"], TARGET_ID)


class _MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self._next_id = 5000

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = type(method).__name__
        if name == "GetChat":
            chat_id = getattr(method, "chat_id", None)
            if isinstance(chat_id, int) or str(chat_id).lstrip("-").isdigit():
                uid = int(chat_id)
                return Chat(id=uid, type="user", username=f"user{uid}")
            username = str(chat_id).lstrip("@")
            return Chat(
                id=777 if username == "user777" else 888,
                type="user",
                username=username,
            )
        if name == "SendMessage":
            self._next_id += 1
            return SimpleNamespace(message_id=self._next_id)
        if name in {"RestrictChatMember", "BanChatMember"}:
            return True
        return True

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError
        yield  # pragma: no cover

    async def close(self) -> None:
        pass


async def _feed(
    dispatcher: Dispatcher,
    bot: Bot,
    user_id: int,
    text: str,
    *,
    update_id: int,
) -> None:
    update = Update(
        update_id=update_id,
        message=Message(
            message_id=update_id,
            date=datetime.now(),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(id=user_id, is_bot=False, first_name="Tester", username="tester"),
            text=text,
        ),
    )
    await dispatcher.feed_update(bot, update)


def _sent_texts(session: _MockSession) -> list[str]:
    return [
        str(getattr(method, "text", ""))
        for method in session.calls
        if type(method).__name__ == "SendMessage"
    ]


class RoutingTests(_Base):
    async def _dispatcher(self) -> tuple[Bot, Dispatcher, _MockSession]:
        session = _MockSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        dispatcher = Dispatcher(storage=MemoryStorage())
        fresh = Router(name="moderation_commands_test")
        register_commands(fresh)
        dispatcher.include_router(fresh)
        return bot, dispatcher, session

    async def test_plain_admin_executes_all_four(self) -> None:
        bot, dispatcher, session = await self._dispatcher()
        try:
            commands = (
                "/warn @user777 Причина",
                "/unwarn @user777",
                "/mute @user777 2 Причина",
                "/ban @user777 Причина",
            )
            for index, text in enumerate(commands, start=1):
                await _feed(dispatcher, bot, ADMIN_ID, text, update_id=index)

            texts = _sent_texts(session)
            self.assertEqual(len(texts), 4)
            for text in texts:
                self.assertNotEqual(text, NO_RIGHTS_TEXT)
                self.assertNotIn("Нет прав", text)
            self.assertTrue(
                any(type(m).__name__ == "RestrictChatMember" for m in session.calls)
            )
            self.assertTrue(
                any(type(m).__name__ == "BanChatMember" for m in session.calls)
            )
            self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 0)
        finally:
            await bot.session.close()

    async def test_trainee_denied_all_four(self) -> None:
        trainee_id = 9002
        await repo.create_admin(
            self.conn,
            tg_user_id=trainee_id,
            display_tag="Trainee",
            role="admin",
            telegram_username="trainee9002",
        )
        await repo.set_admin_training(
            self.conn, tg_user_id=trainee_id, is_trainee=True
        )
        bot, dispatcher, session = await self._dispatcher()
        try:
            commands = (
                "/warn @user777 Причина",
                "/unwarn @user777",
                "/mute @user777 2 Причина",
                "/ban @user777 Причина",
            )
            for index, text in enumerate(commands, start=1):
                await _feed(dispatcher, bot, trainee_id, text, update_id=index)

            texts = _sent_texts(session)
            self.assertEqual(len(texts), 4)
            for text in texts:
                self.assertEqual(text, NO_RIGHTS_TEXT)
            self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 0)
            self.assertFalse(
                any(
                    type(m).__name__ in {"RestrictChatMember", "BanChatMember"}
                    for m in session.calls
                )
            )
        finally:
            await bot.session.close()

    async def test_admin_chat_silent(self) -> None:
        bot, dispatcher, session = await self._dispatcher()
        try:
            for index, text in enumerate(("привет", "Сюдаааа", "ок"), start=1):
                await _feed(dispatcher, bot, ADMIN_ID, text, update_id=index)
            self.assertEqual(_sent_texts(session), [])
        finally:
            await bot.session.close()

    async def test_natural_no_target_silent(self) -> None:
        bot, dispatcher, session = await self._dispatcher()
        try:
            for index, text in enumerate(("варн", "мут 2ч спам", "Сюдаааа"), start=1):
                await _feed(dispatcher, bot, OWNER_ID, text, update_id=index)
            self.assertEqual(_sent_texts(session), [])
            self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 0)
        finally:
            await bot.session.close()

    async def test_natural_target_executes(self) -> None:
        bot, dispatcher, session = await self._dispatcher()
        try:
            await _feed(dispatcher, bot, OWNER_ID, "варн @user777 Natural", update_id=1)
            texts = _sent_texts(session)
            self.assertTrue(any("ПРЕДУПРЕЖДЕНИЕ" in t and "1/3" in t for t in texts))
            self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 1)
        finally:
            await bot.session.close()

    async def test_owner_executes_all_four(self) -> None:
        bot, dispatcher, session = await self._dispatcher()
        try:
            await _feed(dispatcher, bot, OWNER_ID, "/warn @user777 Первый", update_id=1)
            await _feed(dispatcher, bot, OWNER_ID, "/warn @user777 Второй", update_id=2)
            await _feed(dispatcher, bot, OWNER_ID, "/unwarn @user777", update_id=3)
            await _feed(
                dispatcher,
                bot,
                OWNER_ID,
                "/mute @user777 2 Причина мутa",
                update_id=4,
            )
            await _feed(dispatcher, bot, OWNER_ID, "/ban @user777 Спам", update_id=5)

            texts = _sent_texts(session)
            self.assertTrue(any("ПРЕДУПРЕЖДЕНИЕ" in t and "1/3" in t for t in texts))
            self.assertTrue(any("ВАРН СНЯТ" in t and "1/3" in t for t in texts))
            self.assertTrue(any("МУТ" in t and "Срок: 2 ч" in t for t in texts))
            self.assertTrue(any("БАН" in t and "Спам" in t for t in texts))

            self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 1)
            self.assertTrue(
                any(type(m).__name__ == "RestrictChatMember" for m in session.calls)
            )
            self.assertTrue(
                any(type(m).__name__ == "BanChatMember" for m in session.calls)
            )
        finally:
            await bot.session.close()

    async def test_owner_three_warnings_no_punishment(self) -> None:
        bot, dispatcher, session = await self._dispatcher()
        try:
            for index, reason in enumerate(("Первый", "Второй", "Третий"), start=1):
                await _feed(
                    dispatcher,
                    bot,
                    OWNER_ID,
                    f"/warn @user777 {reason}",
                    update_id=index,
                )
            texts = _sent_texts(session)
            self.assertTrue(any("3/3" in t for t in texts))
            self.assertFalse(
                any(type(m).__name__ == "RestrictChatMember" for m in session.calls)
            )
            self.assertFalse(
                any(type(m).__name__ == "BanChatMember" for m in session.calls)
            )
        finally:
            await bot.session.close()

    async def test_plain_user_is_silent(self) -> None:
        bot, dispatcher, session = await self._dispatcher()
        try:
            await _feed(
                dispatcher,
                bot,
                PLAIN_USER_ID,
                "/warn @user777 Попытка",
                update_id=1,
            )
            self.assertEqual(_sent_texts(session), [])
            self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 0)
        finally:
            await bot.session.close()

    async def test_reason_escaping_in_routed_message(self) -> None:
        bot, dispatcher, session = await self._dispatcher()
        try:
            await _feed(
                dispatcher,
                bot,
                OWNER_ID,
                "/warn @user777 " + ("<b>" + "y" * 300 + "</b>"),
                update_id=1,
            )
            texts = _sent_texts(session)
            self.assertTrue(any("&lt;b&gt;" in t for t in texts))
            rows = await repo.list_user_warnings(self.conn, TARGET_ID)
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(rows[0]["reason"]), 200)
        finally:
            await bot.session.close()


class AdminGroupPolicyTests(_Base):
    async def test_non_admin_silenced(self) -> None:
        msg = _fake_message(PLAIN_USER_ID, "варн @user777 Причина")
        self.assertFalse(await _admin_group_policy(msg))

    async def test_admin_allowed(self) -> None:
        msg = _fake_message(ADMIN_ID, "привет")
        self.assertTrue(await _admin_group_policy(msg))

    async def test_trainee_allowed(self) -> None:
        trainee_id = 9002
        await repo.create_admin(
            self.conn,
            tg_user_id=trainee_id,
            display_tag="Trainee",
            role="admin",
            telegram_username="trainee9002",
        )
        await repo.set_admin_training(
            self.conn, tg_user_id=trainee_id, is_trainee=True
        )
        msg = _fake_message(trainee_id, "варн @user777 Причина")
        self.assertTrue(await _admin_group_policy(msg))

    async def test_non_admin_group_allowed(self) -> None:
        msg = _fake_message(PLAIN_USER_ID, "привет", chat_id=-100999)
        self.assertTrue(await _admin_group_policy(msg))


if __name__ == "__main__":
    unittest.main()