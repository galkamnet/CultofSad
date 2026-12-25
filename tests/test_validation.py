"""Тесты предотвращающей валидации: эмодзи-only и длина меньше 3 символов."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.methods import SendMessage  # noqa: E402
from aiogram.fsm.context import FSMContext  # noqa: E402
from aiogram.fsm.storage.base import StorageKey  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from handlers import user_first_ticket_message  # noqa: E402
from main import build_dispatcher  # noqa: E402
from states import TicketCreation  # noqa: E402
from validation import (  # noqa: E402
    BLOCKED_MESSAGE_TEXT,
    is_emoji_only,
    validate_message_text,
)

USER_TG = 987654321


class MockSession(BaseSession):
    """Session-заглушка: пишет вызовы API и не ходит в Telegram."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 5000

    async def make_request(self, bot, method, timeout=5, **kwargs):
        self.calls.append(method)
        if method.__class__.__name__ == "SendMessage":
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def close(self) -> None:
        pass

    def sends_to(self, chat_id: int) -> list[SendMessage]:
        return [
            call
            for call in self.calls
            if isinstance(call, SendMessage) and call.chat_id == chat_id
        ]


class ValidationUnitTests(unittest.TestCase):
    def test_blocks_emoji_only(self) -> None:
        texts = (
            "😢", "👋👋", "👍🏽", "❤️", "🇷🇺", "👨‍👩‍👧‍👦", "😢🙏", "  😢  ",
            "1️⃣", "#️⃣", "*️⃣", "1️⃣2️⃣", "〰️", "㊗",
        )
        for text in texts:
            with self.subTest(text=text):
                result = validate_message_text(text)
                self.assertFalse(result.is_valid)
                self.assertEqual(result.reason, "emoji_only")
                self.assertTrue(is_emoji_only(text))

    def test_blocks_too_short_text(self) -> None:
        for text in ("а", "ок", "..", "12", "   ", "  a  "):
            with self.subTest(text=text):
                result = validate_message_text(text)
                self.assertFalse(result.is_valid)
                self.assertEqual(result.reason, "too_short")

    def test_allows_meaningful_short_phrases(self) -> None:
        for text in ("Боль", "Страх", "Помоги", "Я устал", "  Боль  ", "123", "Привет 😢", "a 😢!", "1️⃣a"):
            with self.subTest(text=text):
                result = validate_message_text(text)
                self.assertTrue(result.is_valid, msg=f"{text!r} -> {result.reason}")


class FakeUserMessage:
    """Минимальный Message: только то, что использует хендлер."""

    def __init__(self, text: str) -> None:
        self.from_user = User(id=USER_TG, is_bot=False, first_name="Test")
        self.chat = Chat(id=USER_TG, type="private")
        self.text = text
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs: object) -> SimpleNamespace:
        self.answers.append(text)
        return SimpleNamespace(message_id=9000 + len(self.answers))


class HandlerValidationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_validation_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self.support = await repo.get_category_by_slug(self.conn, "support")
        self.assertIsNotNone(self.support)

        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.storage = MemoryStorage()
        self.state = FSMContext(
            storage=self.storage,
            key=StorageKey(
                bot_id=self.bot.id,
                chat_id=USER_TG,
                user_id=USER_TG,
                destiny="default",
            ),
        )

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _message(self, text: str) -> FakeUserMessage:
        return FakeUserMessage(text)

    async def _prepare_waiting(self) -> None:
        await self.state.set_state(TicketCreation.waiting_message)
        await self.state.set_data(
            {
                "category_id": self.support["id"],
                "category_slug": "support",
                "category_name": "Техподдержка",
            }
        )

    async def _user_id(self) -> int:
        user = await repo.get_user_by_tg_id(self.conn, USER_TG)
        self.assertIsNotNone(user)
        return int(user["id"])

    async def test_emoji_only_does_not_create_ticket_and_keeps_state(self) -> None:
        await self._prepare_waiting()
        message = self._message("😢")
        await user_first_ticket_message(message, self.state, self.bot)

        self.assertIsNone(
            await repo.get_latest_open_ticket_id_for_user(self.conn, await self._user_id())
        )
        self.assertEqual(await self.state.get_state(), TicketCreation.waiting_message)
        self.assertEqual(message.answers[-1], BLOCKED_MESSAGE_TEXT)

    async def test_short_text_does_not_create_ticket(self) -> None:
        await self._prepare_waiting()
        message = self._message("ок")
        await user_first_ticket_message(message, self.state, self.bot)

        self.assertIsNone(
            await repo.get_latest_open_ticket_id_for_user(self.conn, await self._user_id())
        )
        self.assertEqual(await self.state.get_state(), TicketCreation.waiting_message)
        self.assertEqual(message.answers[-1], BLOCKED_MESSAGE_TEXT)

    async def test_valid_text_creates_ticket_and_clears_state(self) -> None:
        await self._prepare_waiting()
        message = self._message("Я устал")
        await user_first_ticket_message(message, self.state, self.bot)

        ticket_id = await repo.get_latest_open_ticket_id_for_user(
            self.conn, await self._user_id()
        )
        self.assertIsNotNone(ticket_id)
        self.assertIsNone(await self.state.get_state())
        self.assertTrue(
            any("Ваш запрос принят" in answer for answer in message.answers)
        )

    async def test_open_ticket_skips_validation_and_appends(self) -> None:
        await repo.ensure_user(self.conn, USER_TG)
        user_id = await self._user_id()
        ticket = await repo.create_ticket(
            self.conn,
            user_id=user_id,
            category_id=self.support["id"],
        )
        await self._prepare_waiting()
        message = self._message("😢")

        await user_first_ticket_message(message, self.state, self.bot)

        self.assertEqual(
            await repo.get_latest_open_ticket_id_for_user(self.conn, user_id),
            ticket["id"],
        )
        self.assertIsNone(await self.state.get_state())
        self.assertEqual(
            message.answers[-1],
            "Сообщение отправлено в ваше обращение.",
        )

    async def _prepare_dispatcher_waiting(self) -> StorageKey:
        self.dp = build_dispatcher()
        support = self.support
        assert support is not None
        key = StorageKey(
            bot_id=self.bot.id,
            chat_id=USER_TG,
            user_id=USER_TG,
            destiny="default",
        )
        await self.dp.storage.set_state(key, TicketCreation.waiting_message)
        await self.dp.storage.set_data(
            key,
            {
                "category_id": support["id"],
                "category_slug": "support",
                "category_name": "Техподдержка",
            },
        )
        return key

    async def _feed(self, text: str, update_id: int) -> Message:
        message = Message(
            message_id=update_id + 1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=USER_TG, type="private"),
            from_user=User(id=USER_TG, is_bot=False, first_name="Test"),
            text=text,
        )
        await self.dp.feed_update(self.bot, Update(update_id=update_id, message=message))
        return message

    async def test_dispatcher_blocks_emoji_before_creating_ticket(self) -> None:
        key = await self._prepare_dispatcher_waiting()
        await self._feed("😢", update_id=7001)

        self.assertIsNone(
            await repo.get_latest_open_ticket_id_for_user(self.conn, await self._user_id())
        )
        self.assertEqual(await self.dp.storage.get_state(key), TicketCreation.waiting_message)
        self.assertEqual(self.session.sends_to(USER_TG)[-1].text, BLOCKED_MESSAGE_TEXT)

    async def test_dispatcher_valid_text_creates_ticket(self) -> None:
        key = await self._prepare_dispatcher_waiting()
        await self._feed("Я устал", update_id=7002)

        self.assertIsNotNone(
            await repo.get_latest_open_ticket_id_for_user(self.conn, await self._user_id())
        )
        self.assertIsNone(await self.dp.storage.get_state(key))
        self.assertTrue(
            any("Ваш запрос принят" in call.text for call in self.session.sends_to(USER_TG))
        )


if __name__ == "__main__":
    unittest.main()