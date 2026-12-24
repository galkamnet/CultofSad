"""Тесты /cleanup_whispers: удаление старых непрочитанных шепотов."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")

import database  # noqa: E402
import repositories as repo  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.exceptions import TelegramBadRequest  # noqa: E402
from aiogram.methods import DeleteMessage, SendMessage  # noqa: E402
from aiogram.types import (  # noqa: E402
    Chat,
    Message,
    Update,
    User,
)

import main  # noqa: E402
from whisper_handlers import cmd_cleanup_whispers  # noqa: E402

OWNER_ID = 111
ADMIN_ID = 222
GROUP_ID = int(os.environ["ADMIN_GROUP_ID"])


class FakeBot:
    def __init__(self) -> None:
        self.next_id = 8000
        self.sent: list[dict[str, Any]] = []
        self.deleted: list[tuple[int, int]] = []
        self.failed_deletes: set[tuple[int, int]] = set()

    async def send_message(
        self, chat_id: int, text: str = "", **kwargs: object
    ) -> SimpleNamespace:
        self.next_id += 1
        message = SimpleNamespace(
            message_id=self.next_id, chat_id=int(chat_id), text=text
        )
        self.sent.append(
            {
                "chat_id": int(chat_id),
                "text": text,
                "kwargs": kwargs,
                "message": message,
            }
        )
        return message

    async def delete_message(
        self, chat_id: int, message_id: int, **kwargs: object
    ) -> bool:
        pair = (int(chat_id), int(message_id))
        self.deleted.append(pair)
        if pair in self.failed_deletes:
            raise TelegramBadRequest(
                method=DeleteMessage(
                    chat_id=int(chat_id), message_id=int(message_id)
                ),
                message="Bad Request: message to be deleted not found",
            )
        return True

    async def answer_callback_query(
        self, text: str | None = None, show_alert: bool = False, **kwargs: object
    ) -> bool:
        return True

    async def __call__(self, method: object) -> object:
        """Позволяет aiogram-шлюзам (message.answer) работать."""
        name = type(method).__name__
        if name == "SendMessage":
            assert isinstance(method, SendMessage)
            return await self.send_message(
                chat_id=int(method.chat_id),
                text=str(method.text or ""),
                reply_markup=method.reply_markup,
                parse_mode=method.parse_mode,
            )
        if name == "DeleteMessage":
            assert isinstance(method, DeleteMessage)
            return await self.delete_message(
                chat_id=int(method.chat_id), message_id=int(method.message_id)
            )
        if name == "AnswerCallbackQuery":
            return True
        return True


class CleanupTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_cleanup_whispers_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)

        await repo.create_admin(
            self.conn,
            tg_user_id=OWNER_ID,
            display_tag="Owner",
            role="owner",
            telegram_username="owner_user",
        )
        await repo.create_admin(
            self.conn,
            tg_user_id=ADMIN_ID,
            display_tag="Admin",
            role="admin",
            telegram_username="admin_user",
        )
        await self.conn.commit()
        self.bot = FakeBot()

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _message(
        self,
        text: str,
        user_id: int,
        *,
        chat_id: int = OWNER_ID,
        chat_type: str = "private",
        message_id: int = 9000,
    ) -> Message:
        return Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type=chat_type),
            from_user=User(
                id=user_id,
                is_bot=False,
                first_name="User",
                username=f"user{user_id}",
            ),
            text=text,
        ).as_(self.bot)

    async def _insert_whisper(
        self,
        content: str,
        *,
        days_ago: int,
        message_id: int,
    ) -> int:
        created_at = (
            datetime.now(timezone.utc) - timedelta(days=days_ago)
        ).strftime("%Y-%m-%d %H:%M:%S")
        cursor = await self.conn.execute(
            """
            INSERT INTO whispers
                (message_id, chat_id, sender_id, target_id, content, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (message_id, GROUP_ID, OWNER_ID, ADMIN_ID, content, created_at),
        )
        await self.conn.commit()
        return int(cursor.lastrowid)


class TestCleanupWhispers(CleanupTestBase):
    async def test_deletes_old_rows_and_messages_keeps_recent(self) -> None:
        old1 = await self._insert_whisper(
            "старый 1", days_ago=10, message_id=6001
        )
        old2 = await self._insert_whisper(
            "старый 2", days_ago=30, message_id=6002
        )
        old3 = await self._insert_whisper(
            "без сообщения", days_ago=20, message_id=0
        )
        recent = await self._insert_whisper(
            "свежий", days_ago=1, message_id=6003
        )
        self.bot.failed_deletes.add((GROUP_ID, 6002))

        message = self._message("/cleanup_whispers 7", OWNER_ID, message_id=9100)
        await cmd_cleanup_whispers(message, self.bot)

        self.assertIsNone(await repo.get_whisper(self.conn, old1))
        self.assertIsNone(await repo.get_whisper(self.conn, old2))
        self.assertIsNone(await repo.get_whisper(self.conn, old3))
        self.assertIsNotNone(await repo.get_whisper(self.conn, recent))

        self.assertIn((GROUP_ID, 6001), self.bot.deleted)
        self.assertIn((GROUP_ID, 6002), self.bot.deleted)
        self.assertNotIn((GROUP_ID, 6003), self.bot.deleted)

        replies = [
            item for item in self.bot.sent if int(item["chat_id"]) == OWNER_ID
        ]
        self.assertEqual(len(replies), 1)
        text = str(replies[0]["text"])
        self.assertIn("найдено 3", text)
        self.assertIn("Удалено записей из БД: 3", text)
        self.assertIn("Удалено сообщений в чате: 1", text)
        self.assertIn("Не удалось удалить сообщений: 1", text)

    async def test_no_old_whispers_does_nothing(self) -> None:
        recent = await self._insert_whisper(
            "свежий", days_ago=1, message_id=6001
        )

        message = self._message("/cleanup_whispers 7", OWNER_ID, message_id=9101)
        await cmd_cleanup_whispers(message, self.bot)

        self.assertIsNotNone(await repo.get_whisper(self.conn, recent))
        self.assertEqual(self.bot.deleted, [])
        replies = [
            item for item in self.bot.sent if int(item["chat_id"]) == OWNER_ID
        ]
        self.assertEqual(len(replies), 1)
        self.assertIn("нет", str(replies[0]["text"]))

    async def test_second_run_reports_nothing(self) -> None:
        old = await self._insert_whisper(
            "старый", days_ago=10, message_id=6001
        )

        first = self._message("/cleanup_whispers 7", OWNER_ID, message_id=9110)
        await cmd_cleanup_whispers(first, self.bot)
        self.assertIsNone(await repo.get_whisper(self.conn, old))
        deleted_after_first = len(self.bot.deleted)

        second = self._message("/cleanup_whispers 7", OWNER_ID, message_id=9111)
        await cmd_cleanup_whispers(second, self.bot)

        self.assertEqual(len(self.bot.deleted), deleted_after_first)
        replies = [
            item for item in self.bot.sent if int(item["chat_id"]) == OWNER_ID
        ]
        self.assertEqual(len(replies), 2)
        self.assertIn("нет", str(replies[-1]["text"]))

    async def test_invalid_arguments_delete_nothing(self) -> None:
        cases = (
            "/cleanup_whispers",
            "/cleanup_whispers 0",
            "/cleanup_whispers -1",
            "/cleanup_whispers abc",
            "/cleanup_whispers 3651",
            "/cleanup_whispers 7 extra",
        )
        for index, text in enumerate(cases):
            with self.subTest(text=text):
                self.bot.sent.clear()
                whisper_id = await self._insert_whisper(
                    "старый", days_ago=10, message_id=7000 + index
                )
                message = self._message(
                    text, OWNER_ID, message_id=9200 + index
                )
                await cmd_cleanup_whispers(message, self.bot)

                self.assertIsNotNone(
                    await repo.get_whisper(self.conn, whisper_id)
                )
                self.assertNotIn(
                    (GROUP_ID, 7000 + index), self.bot.deleted
                )
                self.assertEqual(len(self.bot.sent), 1)
                answer = str(self.bot.sent[0]["text"])
                self.assertTrue(
                    "Использование" in answer
                    or "целым числом" in answer
                    or "от 1 до" in answer,
                    answer,
                )


class RecordingSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 9500

    async def make_request(
        self, bot: object, method: object, timeout: float | None = None
    ) -> object:
        self.calls.append(method)
        name = type(method).__name__
        if name == "SendMessage":
            self.next_id += 1
            return SimpleNamespace(
                message_id=self.next_id,
                chat_id=method.chat_id,  # type: ignore[attr-defined]
                text=method.text,  # type: ignore[attr-defined]
            )
        if name == "DeleteMessage":
            return True
        if name == "GetMe":
            return SimpleNamespace(
                id=1,
                is_bot=True,
                first_name="Test",
                username="test_bot",
            )
        return True

    async def stream_content(self, *args: object, **kwargs: object) -> None:
        raise NotImplementedError
        yield  # pragma: no cover

    async def close(self) -> None:
        pass


class TestCleanupDispatcher(CleanupTestBase):
    async def test_owner_command_through_dispatcher(self) -> None:
        old = await self._insert_whisper(
            "старый", days_ago=10, message_id=6001
        )
        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        dispatcher = main.build_dispatcher()

        message = Message(
            message_id=9300,
            date=datetime.now(timezone.utc),
            chat=Chat(id=OWNER_ID, type="private"),
            from_user=User(
                id=OWNER_ID,
                is_bot=False,
                first_name="Owner",
                username="owner_user",
            ),
            text="/cleanup_whispers 7",
            bot=bot,
        )
        await dispatcher.feed_update(
            bot, Update(update_id=9400, message=message)
        )

        self.assertIsNone(await repo.get_whisper(self.conn, old))
        self.assertTrue(
            any(
                isinstance(call, DeleteMessage)
                and int(call.chat_id) == GROUP_ID  # type: ignore[attr-defined]
                and int(call.message_id) == 6001  # type: ignore[attr-defined]
                for call in session.calls
            )
        )
        replies = [
            call
            for call in session.calls
            if isinstance(call, SendMessage)
            and call.chat_id is not None
            and int(call.chat_id) == OWNER_ID
            and "Очистка шепотов" in str(call.text or "")
        ]
        self.assertEqual(len(replies), 1)

    async def test_non_owner_command_through_dispatcher(self) -> None:
        old = await self._insert_whisper(
            "старый", days_ago=10, message_id=6002
        )
        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        dispatcher = main.build_dispatcher()

        message = Message(
            message_id=9310,
            date=datetime.now(timezone.utc),
            chat=Chat(id=OWNER_ID, type="private"),
            from_user=User(
                id=999,
                is_bot=False,
                first_name="Stranger",
                username="stranger",
            ),
            text="/cleanup_whispers 7",
            bot=bot,
        )
        await dispatcher.feed_update(
            bot, Update(update_id=9410, message=message)
        )

        self.assertIsNotNone(await repo.get_whisper(self.conn, old))
        self.assertFalse(
            any(
                isinstance(call, DeleteMessage)
                and int(call.chat_id) == GROUP_ID  # type: ignore[attr-defined]
                and int(call.message_id) == 6002  # type: ignore[attr-defined]
                for call in session.calls
            )
        )


if __name__ == "__main__":
    unittest.main()