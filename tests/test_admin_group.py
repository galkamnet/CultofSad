"""Админ-группа: обычные сообщения не создают тикеты, триггеры и ответы работают."""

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
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
import trigger_handlers as th  # noqa: E402
from main import build_dispatcher  # noqa: E402

GROUP_ID = -1001234567890
ADMIN_TG = 222222
USER_TG = 424242
OUTSIDE_TG = 600


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []

    async def make_request(self, bot_instance, method, timeout=5, **kwargs):
        self.calls.append(method)
        if method.__class__.__name__ in {"SendMessage", "EditMessageText", "AnswerCallbackQuery"}:
            return SimpleNamespace(message_id=500 + len(self.calls))
        return True

    async def stream_content(self, *a, **k):
        return None

    async def close(self):
        pass

    def texts(self) -> list[str]:
        return [str(getattr(m, "text", "") or "") for m in self.calls]

    def sends_to(self, chat_id: int) -> list[str]:
        return [str(m.text) for m in self.calls if getattr(m, "chat_id", None) == chat_id]


class AdminGroupPolicyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_group_test_")
        conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        self.conn = conn
        admin = await repo.create_admin(
            conn, tg_user_id=ADMIN_TG, display_tag="Админ", role="admin"
        )
        self.admin_id = int(admin["id"])
        categories = await repo.list_categories(conn)
        self.category_id = int(categories[0]["id"])
        await repo.insert_admin_categories(conn, self.admin_id, [self.category_id])
        await repo.create_mention_trigger(conn, "Тень", self.admin_id)
        await th.refresh_trigger_cache(conn)

        user = await repo.ensure_user(conn, USER_TG)
        self.user_id = int(user["id"])
        self.ticket = await repo.create_ticket(
            conn, user_id=self.user_id, category_id=self.category_id
        )
        self.ticket_id = int(self.ticket["id"])
        # Карточка тикета в группе: сообщение 9001 связано с тикетом.
        await repo.insert_group_mapping(
            conn,
            ticket_id=self.ticket_id,
            group_chat_id=GROUP_ID,
            group_message_id=9001,
        )

        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.dp = build_dispatcher()
        self._mid = 5000
        self._upd = 9000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(self, uid: int, text: str, *, reply_to: int | None = None, chat_id: int = GROUP_ID):
        self._mid += 1
        self._upd += 1
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="supergroup" if chat_id < 0 else "private"),
            from_user=User(id=uid, is_bot=False, first_name="U"),
            text=text,
            reply_to_message=(
                Message(
                    message_id=reply_to,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=chat_id, type="supergroup"),
                    from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
                    text="card",
                )
                if reply_to
                else None
            ),
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))

    async def _tickets(self) -> int:
        async with self.conn.execute("SELECT COUNT(*) FROM tickets") as cur:
            return (await cur.fetchone())[0]

    async def test_plain_group_message_is_silent_and_creates_no_ticket(self) -> None:
        before = await self._tickets()
        self.session.calls.clear()
        await self._feed(OUTSIDE_TG, "Привет, кто там?")
        self.assertEqual(self.session.calls, [], "обычное сообщение не должно давать ответов")
        self.assertEqual(await self._tickets(), before)

    async def test_trigger_in_group_notifies_but_creates_no_ticket(self) -> None:
        before = await self._tickets()
        self.session.calls.clear()
        await self._feed(OUTSIDE_TG, "Тень, ты видишь?")
        texts = self.session.texts()
        self.assertTrue(any("был упомянут" in t for t in texts))
        self.assertTrue(any("Вас позвали в группе" in t for t in texts))
        self.assertEqual(await self._tickets(), before)

    async def test_non_admin_command_in_group_refused(self) -> None:
        before = await self._tickets()
        self.session.calls.clear()
        await self._feed(OUTSIDE_TG, "/start")
        self.assertEqual(len(self.session.calls), 1, "единственный ответ — отказ в правах")
        self.assertIn("нет права", self.session.texts()[0].lower())
        self.assertNotIn("Добро пожаловать", " ".join(self.session.texts()))
        self.assertEqual(await self._tickets(), before)

    async def test_admin_command_in_group_still_works(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/start")
        self.assertTrue(self.session.texts(), "команда админа в группе должна обрабатываться")
        self.assertEqual(await self._tickets(), 1, "команда не должна создавать тикет")

    async def test_admin_reply_to_ticket_reaches_user(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "Ответ админа по тикету", reply_to=9001)
        sent_to_user = self.session.sends_to(USER_TG)
        self.assertEqual(len(sent_to_user), 1)
        self.assertIn("Ответ админа по тикету", sent_to_user[0])
        self.assertTrue(sent_to_user[0].startswith("CULT OF THE SAD"), "ответ должен идти с тегом админа")
        self.assertEqual(await self._tickets(), 1, "ответ не создаёт новый тикет")

    async def test_non_admin_reply_to_ticket_is_ignored(self) -> None:
        self.session.calls.clear()
        await self._feed(OUTSIDE_TG, "чужой ответ", reply_to=9001)
        self.assertEqual(self.session.sends_to(USER_TG), [])
        self.assertEqual(await self._tickets(), 1)

    async def test_private_flow_untouched(self) -> None:
        self.session.calls.clear()
        await self._feed(OUTSIDE_TG, "/start", chat_id=OUTSIDE_TG)
        self.assertTrue(self.session.texts(), "личка /start работает как раньше")


if __name__ == "__main__":
    unittest.main()
