"""Тесты опроса обратной связи: схема без user_id, дубликаты, статистика, триггер."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111,222")

import database  # noqa: E402
import repositories as repo  # noqa: E402
from aiogram.fsm.context import FSMContext  # noqa: E402
from aiogram.fsm.storage.base import StorageKey  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from feedback_handlers import (  # noqa: E402
    _format_negative_feedback,
    _parse_rating_callback,
    _parse_skip_callback,
    format_feedback_stats,
    handle_feedback_comment,
    handle_feedback_rating,
    handle_feedback_skip,
)
from feedback_trigger import send_feedback_request  # noqa: E402
from states import FeedbackStates  # noqa: E402


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: object) -> SimpleNamespace:
        message_id = len(self.messages) + 1
        self.messages.append({**kwargs, "message_id": message_id})
        return SimpleNamespace(message_id=message_id)


class FakeCallbackMessage:
    def __init__(self, chat_id: int) -> None:
        self.chat = SimpleNamespace(id=chat_id)
        self.text = ""
        self.edited_text: str | None = None

    async def edit_text(self, text: str, **kwargs: object) -> None:
        self.text = text
        self.edited_text = text


class FakeCallback:
    def __init__(self, data: str, chat_id: int) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=111)
        self.message = FakeCallbackMessage(chat_id)
        self.answers: list[str | None] = []

    async def answer(self, text: str | None = None, **kwargs: object) -> None:
        self.answers.append(text)


class FakeUserMessage:
    def __init__(
        self,
        chat_id: int,
        text: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        self.chat = SimpleNamespace(id=chat_id, type="private")
        self.text = text
        self.reply_to_message = (
            SimpleNamespace(message_id=reply_to_message_id)
            if reply_to_message_id is not None
            else None
        )
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs: object) -> SimpleNamespace:
        self.answers.append(text)
        return SimpleNamespace(message_id=len(self.answers))


class TestFeedback(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_feedback_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)

        self.user = await repo.ensure_user(self.conn, 111)
        self.support = await repo.get_category_by_slug(self.conn, "support")
        self.storage = MemoryStorage()
        self.state = FSMContext(
            storage=self.storage,
            key=StorageKey(bot_id=1, chat_id=111, user_id=111),
        )

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _closed_ticket(self) -> Any:
        ticket = await repo.create_ticket(
            self.conn, user_id=self.user["id"], category_id=self.support["id"]
        )
        await repo.close_ticket(self.conn, ticket["id"])
        return ticket

    async def test_feedback_schema_has_no_user_id(self) -> None:
        cursor = await self.conn.execute("PRAGMA table_info(feedback)")
        columns = {str(row[1]) for row in await cursor.fetchall()}

        self.assertEqual(
            columns,
            {"id", "ticket_id", "rating", "comment", "created_at"},
        )
        self.assertNotIn("user_id", columns)

    async def test_duplicate_and_open_ticket_are_rejected(self) -> None:
        open_ticket = await repo.create_ticket(
            self.conn, user_id=self.user["id"], category_id=self.support["id"]
        )
        self.assertIsNone(await repo.add_feedback(self.conn, open_ticket["id"], 3))

        ticket = await self._closed_ticket()
        first = await repo.add_feedback(self.conn, ticket["id"], 3, "помогло")
        self.assertIsNotNone(first)
        self.assertEqual(first["rating"], 3)
        self.assertEqual(first["comment"], "помогло")

        self.assertIsNone(await repo.add_feedback(self.conn, ticket["id"], 1))
        self.assertTrue(await repo.has_feedback_for_ticket(self.conn, ticket["id"]))
        self.assertIsNotNone(await repo.get_feedback_by_ticket(self.conn, ticket["id"]))

    def test_callback_parsers(self) -> None:
        self.assertEqual(_parse_rating_callback("fb:rating:42:1"), (42, 1))
        self.assertEqual(_parse_rating_callback("fb:rating:42:3"), (42, 3))
        self.assertIsNone(_parse_rating_callback("fb:rating:42"))
        self.assertIsNone(_parse_rating_callback("fb:rating:abc:1"))
        self.assertEqual(_parse_skip_callback("fb:skip:42"), 42)
        self.assertIsNone(_parse_skip_callback("fb:skip:abc"))

    async def test_stats_and_negative_listing_include_user_context(self) -> None:
        positive = await self._closed_ticket()
        await repo.add_feedback(self.conn, positive["id"], 3, "ок")

        negative = await self._closed_ticket()
        await repo.add_feedback(self.conn, negative["id"], 1, "долго ждал")

        stats = await repo.get_feedback_stats(self.conn)
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["counts"], {1: 1, 2: 0, 3: 1})
        self.assertEqual(stats["average"], 2.0)

        rows = await repo.list_negative_feedback(self.conn, limit=10)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["ticket_id"], negative["id"])
        self.assertEqual(row["user_tg_id"], 111)
        self.assertEqual(row["comment"], "долго ждал")

    async def test_comment_can_be_added_only_once(self) -> None:
        ticket = await self._closed_ticket()
        await repo.add_feedback(self.conn, ticket["id"], 1, None)

        updated = await repo.add_feedback_comment(self.conn, ticket["id"], "первый")
        self.assertIsNotNone(updated)
        self.assertEqual(updated["comment"], "первый")

        again = await repo.add_feedback_comment(self.conn, ticket["id"], "второй")
        self.assertIsNone(again)

        row = await repo.get_feedback_by_ticket(self.conn, ticket["id"])
        self.assertEqual(row["comment"], "первый")

    async def test_trigger_sends_once_and_skips_open_ticket(self) -> None:
        bot = FakeBot()
        open_ticket = await repo.create_ticket(
            self.conn, user_id=self.user["id"], category_id=self.support["id"]
        )
        await send_feedback_request(bot, self.conn, open_ticket["id"], delay=0)
        self.assertEqual(bot.messages, [])

        ticket = await self._closed_ticket()
        await send_feedback_request(bot, self.conn, ticket["id"], delay=0)
        self.assertEqual(len(bot.messages), 1)

        sent = bot.messages[0]
        self.assertEqual(sent["chat_id"], 111)
        self.assertIn("закрыт", str(sent["text"]))
        keyboard = sent["reply_markup"]
        callback_data = [
            button.callback_data
            for row in keyboard.inline_keyboard
            for button in row
        ]
        self.assertIn(f"fb:rating:{ticket['id']}:1", callback_data)
        self.assertIn(f"fb:rating:{ticket['id']}:2", callback_data)
        self.assertIn(f"fb:rating:{ticket['id']}:3", callback_data)

        await repo.add_feedback(self.conn, ticket["id"], 2)
        await send_feedback_request(bot, self.conn, ticket["id"], delay=0)
        self.assertEqual(len(bot.messages), 1)

    async def test_negative_rating_opens_comment_flow(self) -> None:
        ticket = await self._closed_ticket()
        bot = FakeBot()
        callback = FakeCallback(f"fb:rating:{ticket['id']}:1", 111)

        await handle_feedback_rating(callback, self.state, bot)

        row = await repo.get_feedback_by_ticket(self.conn, ticket["id"])
        self.assertIsNotNone(row)
        self.assertEqual(row["rating"], 1)
        self.assertIsNone(row["comment"])
        self.assertEqual(callback.message.edited_text, "Спасибо за ответ! 🙏")
        self.assertEqual(len(bot.messages), 1)
        self.assertEqual(
            await self.state.get_state(), FeedbackStates.waiting_comment.state
        )

        request_id = int(bot.messages[0]["message_id"])
        reply = FakeUserMessage(111, "долго ждал", request_id)
        await handle_feedback_comment(reply, self.state)

        row = await repo.get_feedback_by_ticket(self.conn, ticket["id"])
        self.assertEqual(row["comment"], "долго ждал")
        self.assertIsNone(await self.state.get_state())
        self.assertEqual(reply.answers[-1], "Спасибо! Комментарий сохранён.")

    async def test_skip_callback_keeps_comment_empty(self) -> None:
        ticket = await self._closed_ticket()
        bot = FakeBot()
        await handle_feedback_rating(
            FakeCallback(f"fb:rating:{ticket['id']}:1", 111), self.state, bot
        )

        skip = FakeCallback(f"fb:skip:{ticket['id']}", 111)
        await handle_feedback_skip(skip, self.state)

        row = await repo.get_feedback_by_ticket(self.conn, ticket["id"])
        self.assertIsNotNone(row)
        self.assertIsNone(row["comment"])
        self.assertEqual(skip.answers[-1], "Ок, без комментария.")
        self.assertIsNone(await self.state.get_state())

    async def test_duplicate_rating_does_not_create_second_feedback(self) -> None:
        ticket = await self._closed_ticket()
        bot = FakeBot()
        await handle_feedback_rating(
            FakeCallback(f"fb:rating:{ticket['id']}:1", 111), self.state, bot
        )

        duplicate = FakeCallback(f"fb:rating:{ticket['id']}:2", 111)
        await handle_feedback_rating(duplicate, self.state, bot)

        self.assertEqual(
            duplicate.answers[-1], "Спасибо, отзыв уже был оставлен."
        )
        self.assertEqual(len(bot.messages), 1)
        row = await repo.get_feedback_by_ticket(self.conn, ticket["id"])
        self.assertEqual(row["rating"], 1)

    async def test_comment_requires_reply_to_bot_message(self) -> None:
        ticket = await self._closed_ticket()
        bot = FakeBot()
        await handle_feedback_rating(
            FakeCallback(f"fb:rating:{ticket['id']}:1", 111), self.state, bot
        )
        request_id = int(bot.messages[0]["message_id"])

        wrong_reply = FakeUserMessage(111, "не тот контекст", 999_999)
        await handle_feedback_comment(wrong_reply, self.state)

        row = await repo.get_feedback_by_ticket(self.conn, ticket["id"])
        self.assertIsNone(row["comment"])
        self.assertEqual(
            await self.state.get_state(), FeedbackStates.waiting_comment.state
        )

        correct_reply = FakeUserMessage(111, "правильный комментарий", request_id)
        await handle_feedback_comment(correct_reply, self.state)
        row = await repo.get_feedback_by_ticket(self.conn, ticket["id"])
        self.assertEqual(row["comment"], "правильный комментарий")

    async def test_command_cancels_comment_state(self) -> None:
        ticket = await self._closed_ticket()
        bot = FakeBot()
        await handle_feedback_rating(
            FakeCallback(f"fb:rating:{ticket['id']}:1", 111), self.state, bot
        )

        command = FakeUserMessage(111, "/start", 999_999)
        await handle_feedback_comment(command, self.state)

        self.assertIsNone(await self.state.get_state())
        self.assertEqual(command.answers[-1], "Комментарий отменён.")
        row = await repo.get_feedback_by_ticket(self.conn, ticket["id"])
        self.assertIsNone(row["comment"])

    async def test_rating_from_other_chat_is_rejected(self) -> None:
        ticket = await self._closed_ticket()
        bot = FakeBot()
        callback = FakeCallback(f"fb:rating:{ticket['id']}:2", 222)

        await handle_feedback_rating(callback, self.state, bot)

        self.assertEqual(callback.answers[-1], "Этот опрос не для вас.")
        self.assertIsNone(await repo.get_feedback_by_ticket(self.conn, ticket["id"]))

    def test_stats_formatting(self) -> None:
        text = format_feedback_stats(
            {"counts": {1: 1, 2: 0, 3: 2}, "total": 3, "average": 2.33}
        )
        self.assertIn("Всего отзывов: 3", text)
        self.assertIn("Средняя оценка: 2.33 / 3", text)
        self.assertIn("👍 Помогло (3): 2", text)
        self.assertIn("👎 Не помогло (1): 1", text)

        empty = format_feedback_stats(
            {"counts": {1: 0, 2: 0, 3: 0}, "total": 0, "average": None}
        )
        self.assertIn("Пока нет отзывов", empty)

    def test_negative_feedback_formatting(self) -> None:
        text = _format_negative_feedback(
            {
                "public_ref": "t_ab12cd34",
                "ticket_id": 7,
                "user_tg_id": 123456789,
                "username": "someone",
                "created_at": "2026-12-11 21:30:00",
                "comment": "x" * 300,
            }
        )
        self.assertIn("Тикет t_ab12cd34", text)
        self.assertIn("tg_id=123456789", text)
        self.assertIn("@someone", text)
        self.assertIn("…", text)


if __name__ == "__main__":
    unittest.main()