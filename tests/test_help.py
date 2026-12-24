"""Тесты: /help в админ-группе, кнопка перехода в ЛС и авто-редирект ЛС-команд."""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.methods import EditMessageText, SendMessage  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
import help_handlers  # noqa: E402
from main import build_dispatcher  # noqa: E402

GROUP_ID = -1001234567890
ADMIN_TG = 222222
USER_TG = 424242


def _help_blocks() -> tuple[str, str]:
    text = help_handlers.HELP_TEXT
    dm_start = text.index("ТОЛЬКО В ЛИЧНЫХ СООБЩЕНИЯХ")
    group_start = text.index("МОЖНО ИСПОЛЬЗОВАТЬ В ГРУППЕ")
    nav_start = text.index("НАВИГАЦИЯ")
    return text[dm_start:group_start], text[group_start:nav_start]


def _commands(text: str) -> set[str]:
    # Команды отделяются от слэша в словах вроде "owner/co_owner".
    pattern = re.compile(r"(?<![\w/])/([A-Za-z0-9_]+)(?=\s|$|[,.)])")
    return set(pattern.findall(text))


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []

    async def make_request(self, bot, method, timeout=5, **kwargs):
        self.calls.append(method)
        name = method.__class__.__name__
        if name in {"SendMessage", "EditMessageText", "AnswerCallbackQuery"}:
            return SimpleNamespace(message_id=500 + len(self.calls))
        return True

    async def stream_content(self, *a, **k):
        return None

    async def close(self):
        pass

    def sends(self, chat_id: int | None = None) -> list[SendMessage]:
        result: list[SendMessage] = []
        for method in self.calls:
            if not isinstance(method, SendMessage):
                continue
            if chat_id is not None and method.chat_id != chat_id:
                continue
            result.append(method)
        return result

    def texts(self, chat_id: int | None = None) -> list[str]:
        return [str(getattr(m, "text", "") or "") for m in self.sends(chat_id)]


class HelpNavigationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_help_test_")
        conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        self.conn = conn
        admin = await repo.create_admin(
            conn, tg_user_id=ADMIN_TG, display_tag="Админ", role="admin"
        )
        self.admin_id = int(admin["id"])

        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.dp = build_dispatcher()
        self._mid = 5000
        self._upd = 9000

        patcher = patch.object(
            help_handlers, "bot_username", AsyncMock(return_value="test_bot")
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(
        self,
        uid: int,
        text: str,
        *,
        chat_id: int = GROUP_ID,
        chat_type: str = "supergroup",
    ) -> None:
        self._mid += 1
        self._upd += 1
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type=chat_type),
            from_user=User(id=uid, is_bot=False, first_name="U"),
            text=text,
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))

    async def _callback(self, uid: int, data: str) -> None:
        self._upd += 1
        callback = CallbackQuery(
            id=str(self._upd),
            from_user=User(id=uid, is_bot=False, first_name="U"),
            chat_instance="test",
            data=data,
            message=Message(
                message_id=self._mid,
                date=datetime.now(timezone.utc),
                chat=Chat(id=ADMIN_TG, type="private"),
                text="greeting",
                bot=self.bot,
            ),
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, callback_query=callback))

    async def test_help_in_group_has_sections_and_redirect_button(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/help")
        self.assertLess(len(help_handlers.HELP_TEXT), 4096)
        texts = self.session.texts(GROUP_ID)
        help_messages = [t for t in texts if "СПРАВКА ДЛЯ АДМИНОВ" in t]
        self.assertEqual(len(help_messages), 1, texts)
        help_text = help_messages[0]
        for expected in (
            "ТОЛЬКО В ЛИЧНЫХ СООБЩЕНИЯХ",
            "МОЖНО ИСПОЛЬЗОВАТЬ В ГРУППЕ",
            "НАВИГАЦИЯ",
            "/hotkeys",
            "/feedback_stats",
        ):
            self.assertIn(expected, help_text)
        replies = [
            kwargs
            for kwargs in self.session.sends(GROUP_ID)
            if getattr(kwargs, "text", None) == help_text
        ]
        self.assertEqual(len(replies), 1)
        markup = replies[0].reply_markup
        self.assertIsNotNone(markup)
        self.assertIsNone(replies[0].parse_mode)
        buttons = markup.inline_keyboard[0]
        self.assertEqual(buttons[0].text, "🤖 Перейти в ЛС")
        self.assertEqual(
            buttons[0].url, "https://t.me/test_bot?start=help_group"
        )

    async def test_dm_only_command_in_group_redirects_with_button(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/hotkey")
        texts = self.session.texts(GROUP_ID)
        redirect = [t for t in texts if "работает только в личных сообщениях" in t]
        self.assertEqual(len(redirect), 1, texts)
        self.assertIn("/hotkey", redirect[0])
        replies = [
            kwargs
            for kwargs in self.session.sends(GROUP_ID)
            if getattr(kwargs, "text", None) == redirect[0]
        ]
        self.assertEqual(len(replies), 1)
        url = replies[0].reply_markup.inline_keyboard[0][0].url
        self.assertEqual(url, "https://t.me/test_bot?start=help_group")

    async def test_group_available_command_is_not_redirected(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/list")
        texts = self.session.texts(GROUP_ID)
        self.assertFalse(
            any("работает только в личных сообщениях" in t for t in texts),
            texts,
        )
        self.assertTrue(
            any("На линии" in t or "Сейчас все заняты" in t for t in texts),
            texts,
        )

    async def test_set_schedule_in_group_redirects(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/set_schedule")
        texts = self.session.texts(GROUP_ID)
        self.assertTrue(
            any("/set_schedule" in t and "личных сообщениях" in t for t in texts),
            texts,
        )

    async def _ticket_count(self) -> int:
        cursor = await self.conn.execute("SELECT COUNT(*) FROM tickets")
        row = await cursor.fetchone()
        return int(row[0])

    async def test_deep_link_greets_admin_in_private(self) -> None:
        self.session.calls.clear()
        before = await self._ticket_count()
        await self._feed(ADMIN_TG, "/start help_group", chat_id=ADMIN_TG, chat_type="private")
        self.assertEqual(await self._ticket_count(), before)
        texts = self.session.texts(ADMIN_TG)
        self.assertTrue(
            any("Вы перешли из группы" in t for t in texts), texts
        )
        greeting = next(t for t in texts if "Вы перешли из группы" in t)
        replies = [
            kwargs
            for kwargs in self.session.sends(ADMIN_TG)
            if getattr(kwargs, "text", None) == greeting
        ]
        self.assertEqual(len(replies), 1)
        callback = replies[0].reply_markup.inline_keyboard[0][0].callback_data
        self.assertEqual(callback, "help:dm")

    async def test_help_callback_shows_full_help(self) -> None:
        await self._callback(ADMIN_TG, "help:dm")
        edited = [
            kwargs
            for kwargs in self.session.calls
            if isinstance(kwargs, EditMessageText)
        ]
        self.assertEqual(len(edited), 1, self.session.calls)
        self.assertIn("СПРАВКА ДЛЯ АДМИНОВ", edited[0].text)

    async def test_help_from_non_admin_private_is_not_shown(self) -> None:
        self.session.calls.clear()
        await self._feed(USER_TG, "/help", chat_id=USER_TG, chat_type="private")
        self.assertFalse(
            any("СПРАВКА ДЛЯ АДМИНОВ" in t for t in self.session.texts(USER_TG)),
            self.session.texts(USER_TG),
        )

    async def test_help_from_non_admin_in_group_is_ignored(self) -> None:
        self.session.calls.clear()
        await self._feed(USER_TG, "/help")
        texts = self.session.texts(GROUP_ID)
        self.assertEqual(texts, [], "не-админ в группе не получает ответа")
        self.assertFalse(
            any("СПРАВКА ДЛЯ АДМИНОВ" in t for t in texts),
            texts,
        )

    async def test_help_splits_commands_by_place(self) -> None:
        dm_block, group_block = _help_blocks()
        self.assertIn("ТОЛЬКО В ЛИЧНЫХ СООБЩЕНИЯХ", dm_block)
        self.assertIn("МОЖНО ИСПОЛЬЗОВАТЬ В ГРУППЕ", group_block)
        self.assertEqual(_commands(dm_block), set(help_handlers.DM_COMMANDS))
        self.assertEqual(_commands(group_block), set(help_handlers.GROUP_COMMANDS))
        self.assertIn("list", _commands(group_block))
        self.assertNotIn("list", _commands(dm_block))
        self.assertIn("hotkey", _commands(dm_block))
        self.assertNotIn("hotkey", _commands(group_block))
        self.assertIn("set_schedule", _commands(dm_block))
        self.assertNotIn("set_schedule", _commands(group_block))
        self.assertIn("dnd", _commands(group_block))
        self.assertNotIn("dnd", _commands(dm_block))

    async def test_help_has_no_html_markup(self) -> None:
        for forbidden in ("<b>", "</b>", "<i>", "</i>", "&lt;", "&gt;", "<", ">"):
            self.assertNotIn(forbidden, help_handlers.HELP_TEXT)

    async def test_redirect_has_no_html_markup(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/hotkey")
        texts = self.session.texts(GROUP_ID)
        redirect = next(
            t for t in texts if "работает только в личных сообщениях" in t
        )
        for forbidden in ("<b>", "</b>", "<i>", "</i>", "&lt;", "&gt;", "<", ">"):
            self.assertNotIn(forbidden, redirect)

    async def test_help_in_private_for_admin_has_no_redirect_button(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/help", chat_id=ADMIN_TG, chat_type="private")
        help_messages = [
            message
            for message in self.session.sends(ADMIN_TG)
            if "СПРАВКА ДЛЯ АДМИНОВ" in (message.text or "")
        ]
        self.assertEqual(len(help_messages), 1, self.session.texts(ADMIN_TG))
        self.assertIsNone(help_messages[0].reply_markup)


if __name__ == "__main__":
    unittest.main()