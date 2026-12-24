"""Тесты глобального поиска /search и выгрузки результата в .txt."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import Chat, Message, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from config import settings  # noqa: E402
from search_handlers import (  # noqa: E402
    SEARCH_LIMIT,
    _build_line,
    _format_created_at,
    search_command,
    search_waiting_keyword,
)
from states import SearchFlow  # noqa: E402

ADMIN_TG = 5201
USER_TG = 5202
OTHER_USER_TG = 5203


class ScriptedSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []

    async def make_request(self, bot_instance, method, timeout=5, **kwargs):
        self.calls.append(method)
        name = type(method).__name__
        if name in {"SendMessage", "SendDocument", "EditMessageText"}:
            return SimpleNamespace(message_id=9000 + len(self.calls))
        return True

    async def stream_content(self, *args, **kwargs):
        return None

    async def close(self):
        pass

    def named(self, name: str) -> list[object]:
        return [call for call in self.calls if type(call).__name__ == name]

    def texts_to(self, chat_id: int) -> list[str]:
        return [
            str(getattr(call, "text", "") or "")
            for call in self.named("SendMessage")
            if int(getattr(call, "chat_id", 0)) == int(chat_id)
        ]


class SearchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self._saved_owner_ids = settings.owner_ids
        self._saved_db_path = settings.database_path
        self.tmpdir = tempfile.mkdtemp(prefix="cult_search_test_")
        db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(db_path)
        settings.database_path = str(db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self.admin = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="SearchAdmin", role="admin"
        )
        self.user = await repo.ensure_user(self.conn, USER_TG)
        await self.conn.execute(
            "UPDATE users SET username = ? WHERE id = ?",
            ("Ivan", int(self.user["id"])),
        )
        self.other_user = await repo.ensure_user(self.conn, OTHER_USER_TG)
        await self.conn.execute(
            "UPDATE users SET username = ? WHERE id = ?",
            ("Anna", int(self.other_user["id"])),
        )
        category = await repo.get_category_by_slug(self.conn, "support")
        self.ticket = await repo.create_ticket(
            self.conn, user_id=int(self.user["id"]), category_id=int(category["id"])
        )
        self.other_ticket = await repo.create_ticket(
            self.conn, user_id=int(self.other_user["id"]), category_id=int(category["id"])
        )

        await repo.insert_message(
            self.conn,
            ticket_id=int(self.ticket["id"]),
            sender_type="user",
            tg_chat_id=USER_TG,
            tg_message_id=1001,
            kind="text",
            text="Привет, нужна помощь",
        )
        await repo.insert_message(
            self.conn,
            ticket_id=int(self.ticket["id"]),
            sender_type="admin",
            sender_admin_id=int(self.admin["id"]),
            sender_tag_snapshot="SearchAdmin",
            tg_chat_id=-100,
            tg_message_id=1002,
            kind="text",
            text="Ответ на ПРИВЕТ",
        )
        await repo.insert_message(
            self.conn,
            ticket_id=int(self.other_ticket["id"]),
            sender_type="user",
            tg_chat_id=OTHER_USER_TG,
            tg_message_id=1003,
            kind="text",
            text="Совершенно другая тема",
        )
        await self.conn.execute(
            "INSERT INTO messages (ticket_id, sender_type, tg_chat_id, tg_message_id, kind, text) "
            "VALUES (?, 'system', ?, 1004, 'text', 'system PRIVET')",
            (int(self.ticket["id"]), USER_TG),
        )
        await self.conn.commit()

        self.session = ScriptedSession()
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )

    async def asyncTearDown(self) -> None:
        settings.owner_ids = self._saved_owner_ids
        settings.database_path = self._saved_db_path
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _message(self, user_id: int, text: str, *, chat_id: int | None = None) -> Message:
        chat_id = int(chat_id or user_id)
        message = Message(
            message_id=5000 + len(self.session.calls),
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="Admin"),
            text=text,
        )
        return message.as_(self.bot)

    def _state(self) -> SimpleNamespace:
        return SimpleNamespace(set_state=AsyncMock(), clear=AsyncMock())

    async def test_search_sends_report_with_user_and_admin_messages(self) -> None:
        await search_command(
            self._message(ADMIN_TG, "/search привет"),
            self.bot,
            self._state(),
        )

        documents = self.session.named("SendDocument")
        self.assertEqual(len(documents), 1)
        document = documents[0].document
        self.assertRegex(document.filename, r"^search_привет_\d{2}-\d{2}-\d{4}_\d{2}-\d{2}\.txt$")
        content = document.data.decode("utf-8")
        self.assertIn("Тикет #1", content)
        self.assertIn("Имя: Ivan", content)
        self.assertIn("Имя: SearchAdmin", content)
        self.assertIn('Текст: "Ответ на ПРИВЕТ"', content)
        self.assertNotIn("Совершенно другая тема", content)
        self.assertNotIn("system PRIVET", content)

    async def test_search_without_keyword_requests_it_and_waiting_message_works(self) -> None:
        state = self._state()
        await search_command(self._message(ADMIN_TG, "/search"), self.bot, state)

        state.set_state.assert_awaited_once_with(SearchFlow.waiting_keyword)
        texts = self.session.texts_to(ADMIN_TG)
        self.assertTrue(any("Введите ключевое слово" in text for text in texts))
        self.assertEqual(self.session.named("SendDocument"), [])

        await search_waiting_keyword(
            self._message(ADMIN_TG, "привет"),
            self.bot,
            state,
        )
        state.clear.assert_awaited()
        documents = self.session.named("SendDocument")
        self.assertEqual(len(documents), 1)
        self.assertIn("Привет, нужна помощь", documents[0].document.data.decode("utf-8"))

    async def test_search_no_results_returns_exact_message(self) -> None:
        await search_command(
            self._message(ADMIN_TG, "/search абсолютно_нет_совсем"),
            self.bot,
            self._state(),
        )
        texts = self.session.texts_to(ADMIN_TG)
        self.assertTrue(
            any(
                'По запросу "абсолютно_нет_совсем" ничего не найдено' == text
                for text in texts
            )
        )
        self.assertEqual(self.session.named("SendDocument"), [])

    async def test_search_denied_for_non_admin(self) -> None:
        await search_command(
            self._message(USER_TG, "/search привет"),
            self.bot,
            self._state(),
        )
        texts = self.session.texts_to(USER_TG)
        self.assertTrue(any("Нет доступа" in text for text in texts))
        self.assertEqual(self.session.named("SendDocument"), [])

    async def test_search_is_case_insensitive_for_cyrillic(self) -> None:
        await search_command(
            self._message(ADMIN_TG, "/search ПРИВЕТ"),
            self.bot,
            self._state(),
        )
        documents = self.session.named("SendDocument")
        self.assertEqual(len(documents), 1)
        content = documents[0].document.data.decode("utf-8")
        self.assertIn("Привет, нужна помощь", content)
        self.assertIn("Ответ на ПРИВЕТ", content)

    async def test_search_limit_keeps_200_newest(self) -> None:
        for index in range(SEARCH_LIMIT + 20):
            await repo.insert_message(
                self.conn,
                ticket_id=int(self.ticket["id"]),
                sender_type="user",
                tg_chat_id=USER_TG,
                tg_message_id=2000 + index,
                kind="text",
                text=f"проверка новое сообщение {index}",
            )
        await self.conn.commit()

        await search_command(
            self._message(ADMIN_TG, "/search проверка"),
            self.bot,
            self._state(),
        )
        documents = self.session.named("SendDocument")
        self.assertEqual(len(documents), 1)
        lines = [
            line
            for line in documents[0].document.data.decode("utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(lines), SEARCH_LIMIT)
        self.assertIn("проверка новое сообщение 219", lines[0])
        self.assertIn("проверка новое сообщение 20", lines[-1])

    async def test_build_line_uses_expected_format(self) -> None:
        row = {
            "ticket_id": 42,
            "sender_type": "user",
            "sender_admin_id": None,
            "sender_tag_snapshot": None,
            "text": "Текст",
            "caption": None,
            "created_at": "2026-12-10 15:30:00",
            "user_username": "ivan",
            "admin_tag": None,
        }
        self.assertEqual(
            _build_line(row),
            '[10.12.2026 15:30] | Тикет #42 | Имя: ivan | Текст: "Текст"',
        )
        self.assertEqual(_format_created_at("2026-12-10T15:30:00+03:00"), "10.12.2026 15:30")


if __name__ == "__main__":
    unittest.main()