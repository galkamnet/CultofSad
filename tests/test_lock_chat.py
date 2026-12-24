"""Тесты /lock_chat и /unlock_chat: одно предупреждение, мгновенное удаление, тишина."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from main import build_dispatcher  # noqa: E402

GROUP_ID = -1001234567890
ADMIN_TG = 7201
COOWNER_TG = 7204
OWNER_TG = 7203


class LockSession(BaseSession):
    """Записывает отправленные сообщения, правки и удаления."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.deletes: list[dict[str, int]] = []
        self._next_id = 9000

    async def make_request(self, bot, method, timeout=5, **kwargs):
        name = type(method).__name__
        if name == "SendMessage":
            self._next_id += 1
            message_id = self._next_id
            self.sent.append(
                {
                    "chat_id": int(method.chat_id),
                    "text": str(method.text or ""),
                    "message_id": message_id,
                    "reply_markup": method.reply_markup,
                }
            )
            return SimpleNamespace(
                message_id=message_id,
                chat_id=int(method.chat_id),
                date=datetime.now(timezone.utc),
                text=method.text,
                chat=Chat(id=int(method.chat_id), type="supergroup"),
                from_user=User(id=1, is_bot=True, first_name="Bot"),
            )
        if name == "EditMessageText":
            self.edits.append(
                {
                    "chat_id": int(getattr(method, "chat_id", 0) or 0),
                    "message_id": int(getattr(method, "message_id", 0) or 0),
                    "text": str(method.text or ""),
                    "reply_markup": method.reply_markup,
                }
            )
            return SimpleNamespace(
                message_id=int(method.message_id),
                chat_id=int(method.chat_id),
                date=datetime.now(timezone.utc),
                text=method.text,
                chat=Chat(id=int(method.chat_id), type="supergroup"),
            )
        if name == "DeleteMessage":
            self.deletes.append(
                {"chat_id": int(method.chat_id), "message_id": int(method.message_id)}
            )
            return True
        if name == "AnswerCallbackQuery":
            return True
        if name == "GetChat":
            return SimpleNamespace(
                id=int(getattr(method, "chat_id", 0) or 0),
                type="private",
                username="newbie",
                first_name="New",
            )
        return True

    async def stream_content(self, *args, **kwargs):
        return None

    async def close(self):
        pass

    def group_sends(self) -> list[dict[str, Any]]:
        return [item for item in self.sent if item["chat_id"] == GROUP_ID]

    def clear(self) -> None:
        self.sent.clear()
        self.edits.clear()
        self.deletes.clear()


class LockChatTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_lock_test_")
        conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        self.conn = conn

        self.admin = await repo.create_admin(
            conn, tg_user_id=ADMIN_TG, display_tag="LockAdmin", role="admin"
        )
        self.co_owner = await repo.create_admin(
            conn, tg_user_id=COOWNER_TG, display_tag="LockCoOwner", role="co_owner"
        )
        self.owner = await repo.create_admin(
            conn, tg_user_id=OWNER_TG, display_tag="LockOwner", role="owner"
        )

        self.session = LockSession()
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )
        self.dp = build_dispatcher()
        self._mid = 8000
        self._upd = 6000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(
        self, user_id: int, text: str, *, reply_to: int | None = None
    ) -> int:
        self._mid += 1
        self._upd += 1
        reply_to_message = None
        if reply_to is not None:
            reply_to_message = Message(
                message_id=int(reply_to),
                date=datetime.now(timezone.utc),
                chat=Chat(id=GROUP_ID, type="supergroup"),
                from_user=User(id=1, is_bot=False, first_name="Card"),
                text="card",
            ).as_(self.bot)
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(id=int(user_id), is_bot=False, first_name="User"),
            text=text,
            reply_to_message=reply_to_message,
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))
        return self._mid

    async def _lock(self) -> int:
        await self._feed(OWNER_TG, "/lock_chat")
        sends = self.session.group_sends()
        self.assertEqual(len(sends), 1)
        return int(sends[0]["message_id"])

    async def test_lock_chat_sends_one_warning_and_persists_flag(self) -> None:
        warning_id = await self._lock()

        self.assertEqual(len(self.session.group_sends()), 1)
        self.assertIn("🔒 ЧАТ ЗАКРЫТ ВЛАДЕЛЬЦЕМ", self.session.group_sends()[0]["text"])
        self.assertIn(
            "Обычные админы не могут писать. Пишут только Owner и Co-owner.",
            self.session.group_sends()[0]["text"],
        )
        self.assertEqual(await repo.get_bot_state(self.conn, "chat_locked"), "1")
        self.assertEqual(
            int(await repo.get_bot_state(self.conn, "chat_lock_message_id")),
            warning_id,
        )
        chat_id_value = await repo.get_bot_state(self.conn, "chat_lock_chat_id")
        assert chat_id_value is not None
        self.assertEqual(int(chat_id_value), GROUP_ID)
        self.assertEqual(self.session.deletes, [])

    async def test_locked_admin_message_is_deleted_without_reply(self) -> None:
        warning_id = await self._lock()
        self.assertGreater(warning_id, 0)

        self.session.clear()
        message_id = await self._feed(ADMIN_TG, "обычный текст админа")

        self.assertIn(
            {"chat_id": GROUP_ID, "message_id": message_id}, self.session.deletes
        )
        self.assertEqual(self.session.group_sends(), [], "Новых сообщений быть не должно")
        self.assertEqual(self.session.edits, [])

    async def test_locked_owner_message_is_not_deleted(self) -> None:
        await self._lock()
        self.session.clear()

        await self._feed(OWNER_TG, "я владелец, пишу")

        self.assertEqual(self.session.deletes, [])
        self.assertEqual(self.session.group_sends(), [])

    async def test_unlock_deletes_warning_and_reopens_chat(self) -> None:
        warning_id = await self._lock()
        self.session.clear()

        await self._feed(OWNER_TG, "/unlock_chat")

        self.assertEqual(await repo.get_bot_state(self.conn, "chat_locked"), "0")
        self.assertIn(
            {"chat_id": GROUP_ID, "message_id": warning_id}, self.session.deletes
        )

        self.session.clear()
        message_id = await self._feed(ADMIN_TG, "снова пишу")
        self.assertNotIn(
            {"chat_id": GROUP_ID, "message_id": message_id}, self.session.deletes
        )

    async def test_locked_non_admin_is_deleted(self) -> None:
        await self._lock()
        self.session.clear()

        message_id = await self._feed(999999, "чужая попытка написать")

        self.assertIn(
            {"chat_id": GROUP_ID, "message_id": message_id}, self.session.deletes
        )
        self.assertEqual(self.session.group_sends(), [])

    async def test_locked_admin_reply_is_deleted(self) -> None:
        await self._lock()
        self.session.clear()

        message_id = await self._feed(
            ADMIN_TG, "ответ на карточку, который должен исчезнуть", reply_to=777777
        )

        self.assertIn(
            {"chat_id": GROUP_ID, "message_id": message_id}, self.session.deletes
        )
        self.assertEqual(self.session.group_sends(), [])

    async def test_regular_admin_cannot_unlock(self) -> None:
        warning_id = await self._lock()
        self.session.clear()

        command_id = await self._feed(ADMIN_TG, "/unlock_chat")

        self.assertEqual(await repo.get_bot_state(self.conn, "chat_locked"), "1")
        self.assertIn(
            {"chat_id": GROUP_ID, "message_id": command_id}, self.session.deletes
        )
        self.assertGreater(warning_id, 0)

    async def test_co_owner_can_lock_unlock_and_be_allowed(self) -> None:
        await self._feed(COOWNER_TG, "/lock_chat")
        sends = self.session.group_sends()
        self.assertEqual(len(sends), 1)
        warning_id = int(sends[0]["message_id"])

        self.session.clear()
        admin_id = await self._feed(ADMIN_TG, "обычное сообщение")
        self.assertIn(
            {"chat_id": GROUP_ID, "message_id": admin_id}, self.session.deletes
        )

        self.session.clear()
        await self._feed(COOWNER_TG, "я co-owner, пишу", reply_to=777777)
        self.assertEqual(self.session.deletes, [])

        self.session.clear()
        await self._feed(COOWNER_TG, "/unlock_chat")
        self.assertEqual(await repo.get_bot_state(self.conn, "chat_locked"), "0")
        self.assertIn(
            {"chat_id": GROUP_ID, "message_id": warning_id}, self.session.deletes
        )