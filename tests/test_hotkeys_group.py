"""Тесты использования хоткеев в админ-группе: Reply -> триггер -> шаблон пользователю.

Сценарий: админ отвечает на карточку тикета сообщением, начинающимся с его
триггера (например, <code>!привет</code>). Бот отправляет шаблон пользователю
с префиксом админа и удаляет сообщение-триггер в группе.
"""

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
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from main import build_dispatcher  # noqa: E402

GROUP_ID = -1001234567890
ADMIN_TG = 7201
OTHER_ADMIN_TG = 7202
OUTSIDE_TG = 7203
USER_TG = 7204
CARD_MESSAGE_ID = 9001


class HotkeyGroupSession(BaseSession):
    """Записывает отправленные сообщения и удаления, отвечает заглушками."""

    def __init__(self, *, fail_deletes: bool = False) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.fail_deletes = fail_deletes

    async def make_request(self, bot, method, timeout=5, **kwargs):
        self.calls.append(method)
        name = type(method).__name__
        if name == "DeleteMessage" and self.fail_deletes:
            raise RuntimeError("message can't be deleted")
        if name in {"SendMessage", "EditMessageText", "AnswerCallbackQuery"}:
            return SimpleNamespace(message_id=500 + len(self.calls))
        return True

    async def stream_content(self, *args, **kwargs):
        return None

    async def close(self):
        pass

    def sent_texts(self, chat_id: int) -> list[str]:
        return [
            str(method.text or "")
            for method in self.calls
            if type(method).__name__ == "SendMessage"
            and int(getattr(method, "chat_id", 0)) == int(chat_id)
        ]

    def deletes(self) -> list[object]:
        return [
            method
            for method in self.calls
            if type(method).__name__ == "DeleteMessage"
        ]


class HotkeyGroupTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_hotkey_group_test_")
        conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        self.conn = conn

        admin = await repo.create_admin(
            conn, tg_user_id=ADMIN_TG, display_tag="HotGroupAdmin", role="admin"
        )
        self.admin_id = int(admin["id"])
        categories = await repo.list_categories(conn)
        category_id = int(categories[0]["id"])
        await repo.insert_admin_categories(conn, self.admin_id, [category_id])

        user = await repo.ensure_user(conn, USER_TG)
        self.user_id = int(user["id"])
        ticket = await repo.create_ticket(
            conn, user_id=self.user_id, category_id=category_id
        )
        self.ticket_id = int(ticket["id"])
        await repo.insert_group_mapping(
            conn,
            ticket_id=self.ticket_id,
            group_chat_id=GROUP_ID,
            group_message_id=CARD_MESSAGE_ID,
        )

        self.hotkey = await repo.add_hotkey(
            conn,
            admin_id=self.admin_id,
            trigger="!привет",
            content="Привет! Это шаблон хоткея.",
        )

        self.session = HotkeyGroupSession()
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )
        self.dp = build_dispatcher()
        self._mid = 5000
        self._upd = 9000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(
        self,
        user_id: int,
        text: str,
        *,
        reply_to: int | None = None,
        chat_id: int = GROUP_ID,
    ) -> int:
        self._mid += 1
        self._upd += 1
        reply_to_message = None
        if reply_to is not None:
            reply_to_message = Message(
                message_id=int(reply_to),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(chat_id), type="supergroup"),
                from_user=User(id=USER_TG, is_bot=False, first_name="User"),
                text="card",
            ).as_(self.bot)
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(
                id=int(chat_id),
                type="supergroup" if int(chat_id) < 0 else "private",
            ),
            from_user=User(id=int(user_id), is_bot=False, first_name="Admin"),
            text=text,
            reply_to_message=reply_to_message,
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))
        return self._mid

    async def test_admin_reply_hotkey_deletes_and_sends_to_user(self) -> None:
        self.session.calls.clear()
        reply_id = await self._feed(ADMIN_TG, "!Привет", reply_to=CARD_MESSAGE_ID)

        sent = self.session.sent_texts(USER_TG)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("CULT OF THE SAD"))
        self.assertIn("Это шаблон хоткея", sent[0])
        self.assertNotIn("!Привет", sent[0])

        deletes = self.session.deletes()
        self.assertEqual(len(deletes), 1)
        self.assertEqual(int(deletes[0].chat_id), GROUP_ID)
        self.assertEqual(int(deletes[0].message_id), reply_id)
        self.assertEqual(self.session.sent_texts(GROUP_ID), [])

        cursor = await self.conn.execute(
            "SELECT text, sender_type, sender_admin_id FROM messages "
            "WHERE ticket_id = ? ORDER BY id DESC LIMIT 1",
            (self.ticket_id,),
        )
        row = await cursor.fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["text"], "Привет! Это шаблон хоткея.")
        self.assertEqual(row["sender_type"], "admin")
        self.assertEqual(int(row["sender_admin_id"]), self.admin_id)

    async def test_hotkey_dialog_then_group_reply_is_silent(self) -> None:
        await self._feed(ADMIN_TG, "/hotkey", chat_id=ADMIN_TG)
        await self._feed(ADMIN_TG, "!быстро", chat_id=ADMIN_TG)
        await self._feed(ADMIN_TG, "Быстрый ответ", chat_id=ADMIN_TG)
        self.session.calls.clear()

        reply_id = await self._feed(
            ADMIN_TG,
            "!БЫСТРО дополнительный",
            reply_to=CARD_MESSAGE_ID,
        )

        sent = self.session.sent_texts(USER_TG)
        self.assertEqual(len(sent), 1)
        self.assertIn("Быстрый ответ", sent[0])
        self.assertNotIn("дополнительный", sent[0])

        deletes = self.session.deletes()
        self.assertEqual(len(deletes), 1)
        self.assertEqual(int(deletes[0].message_id), reply_id)
        self.assertEqual(self.session.sent_texts(GROUP_ID), [])

    async def test_template_sent_when_delete_fails(self) -> None:
        self.session.fail_deletes = True
        self.session.calls.clear()

        await self._feed(ADMIN_TG, "!привет", reply_to=CARD_MESSAGE_ID)

        sent = self.session.sent_texts(USER_TG)
        self.assertEqual(len(sent), 1)
        self.assertIn("Это шаблон хоткея", sent[0])
        self.assertTrue(
            any(type(call).__name__ == "DeleteMessage" for call in self.session.calls)
        )

    async def test_multitext_uses_first_token_as_trigger(self) -> None:
        self.session.calls.clear()
        await self._feed(
            ADMIN_TG,
            "!привет дополнительный текст",
            reply_to=CARD_MESSAGE_ID,
        )

        sent = self.session.sent_texts(USER_TG)
        self.assertEqual(len(sent), 1)
        self.assertIn("Это шаблон хоткея", sent[0])
        self.assertNotIn("дополнительный", sent[0])
        self.assertEqual(len(self.session.deletes()), 1)

    async def test_no_reply_no_hotkey_action(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "!привет")

        self.assertEqual(self.session.sent_texts(USER_TG), [])
        self.assertEqual(self.session.deletes(), [])

    async def test_other_admins_hotkey_does_not_trigger(self) -> None:
        other = await repo.create_admin(
            self.conn,
            tg_user_id=OTHER_ADMIN_TG,
            display_tag="OtherHotAdmin",
            role="admin",
        )
        await repo.insert_admin_categories(
            self.conn, int(other["id"]), [int((await repo.list_categories(self.conn))[0]["id"])]
        )
        await repo.add_hotkey(
            self.conn,
            admin_id=int(other["id"]),
            trigger="!чужой",
            content="Чужой шаблон",
        )

        self.session.calls.clear()
        await self._feed(ADMIN_TG, "!чужой", reply_to=CARD_MESSAGE_ID)

        sent = self.session.sent_texts(USER_TG)
        self.assertEqual(len(sent), 1)
        self.assertIn("!чужой", sent[0])
        self.assertNotIn("Чужой шаблон", sent[0])
        self.assertEqual(self.session.deletes(), [])

    async def test_trigger_is_whole_word_not_prefix(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "!приветик", reply_to=CARD_MESSAGE_ID)

        sent = self.session.sent_texts(USER_TG)
        self.assertEqual(len(sent), 1)
        self.assertIn("!приветик", sent[0])
        self.assertNotIn("Это шаблон хоткея", sent[0])
        self.assertEqual(self.session.deletes(), [])

    async def test_non_admin_reply_does_not_use_hotkey(self) -> None:
        self.session.calls.clear()
        await self._feed(OUTSIDE_TG, "!привет", reply_to=CARD_MESSAGE_ID)

        self.assertEqual(self.session.sent_texts(USER_TG), [])
        self.assertEqual(self.session.deletes(), [])