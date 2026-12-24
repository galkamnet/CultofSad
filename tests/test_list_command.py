"""Тесты команды /list (статус админов).

Проверяют два режима: в группе — только свободные, в ЛС — полный список.
Статусы учитывают активные тикеты, DND, отпуск и флаг is_trainee.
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

import admin_handlers  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
import repositories as repo  # noqa: E402
from middleware import IsAdminCommandAllowed  # noqa: E402


class FakeMessage:
    def __init__(self, text: str, user_id: int, chat_type: str = "private") -> None:
        self.text = text
        self.from_user = SimpleNamespace(id=user_id, username=None)
        self.chat = SimpleNamespace(id=user_id, type=chat_type)
        self.answer_text: str | None = None

    async def answer(self, text, **kwargs):  # noqa: ANN001, ARG002
        self.answer_text = text


class ListDbTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_list_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        await repo.ensure_owner_admin(self.conn, 111, "TestOwner")
        self.support = await repo.get_category_by_slug(self.conn, "support")
        self.user = await repo.ensure_user(self.conn, 311)

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def add_admin(
        self,
        tg_user_id: int,
        tag: str,
        *,
        role: str = "admin",
        username: str | None = None,
        trainee: bool = False,
    ) -> dict:
        admin = await repo.create_admin(
            self.conn,
            tg_user_id=tg_user_id,
            display_tag=tag,
            role=role,
            telegram_username=username,
        )
        if trainee:
            await repo.set_admin_training(
                self.conn, tg_user_id=tg_user_id, is_trainee=True
            )
        await self.conn.commit()
        return dict(admin)

    async def assign_ticket(self, admin_id: int, status: str = "in_progress") -> dict:
        ticket = await repo.create_ticket(
            self.conn, user_id=self.user["id"], category_id=self.support["id"]
        )
        await self.conn.execute(
            "UPDATE tickets SET assigned_admin_id = ?, status = ? WHERE id = ?",
            (admin_id, status, ticket["id"]),
        )
        await self.conn.commit()
        return dict(ticket)

    async def set_dnd(self, admin_id: int, hours: float = 2) -> str:
        until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=hours)
        await repo.set_dnd_mode(self.conn, admin_id, until)
        await self.conn.commit()
        return repo.format_dnd_until_hhmm(until)


class TestListModes(ListDbTestBase):
    async def test_group_shows_only_free_admins(self) -> None:
        await self.add_admin(211, "Alpha", username="alpha_user")
        beta = await self.add_admin(225, "Beta")
        gamma = await self.add_admin(233, "Gamma")
        delta = await self.add_admin(244, "Delta", trainee=True)
        await self.assign_ticket(beta["id"])
        await self.set_dnd(gamma["id"])

        message = FakeMessage("/list", 211, chat_type="group")
        await admin_handlers.cmd_list(message)
        text = message.answer_text or ""

        self.assertIn("🟢 На линии:", text)
        self.assertIn("@alpha_user", text)
        self.assertIn("@Delta (стажер)", text)
        self.assertNotIn("@Beta", text)
        self.assertNotIn("@Gamma", text)
        self.assertNotIn("В тикете", text)

    async def test_private_shows_full_statuses(self) -> None:
        await self.add_admin(211, "Alpha", username="alpha_user")
        beta = await self.add_admin(225, "Beta")
        gamma = await self.add_admin(233, "Gamma")
        delta = await self.add_admin(244, "Delta", trainee=True)
        ticket = await self.assign_ticket(beta["id"])
        dnd_time = await self.set_dnd(gamma["id"])

        message = FakeMessage("/list", 111, chat_type="private")
        await admin_handlers.cmd_list(message)
        text = message.answer_text or ""

        self.assertIn("Статус команды:", text)
        self.assertIn("🟢 @alpha_user (Свободен)", text)
        self.assertIn(f"🔴 @Beta (В тикете #{ticket['id']})", text)
        self.assertIn(f"🔕 @Gamma (DND до {dnd_time})", text)
        self.assertIn("🟢 @Delta (Свободен) (стажер)", text)

    async def test_private_marks_trainee_busy(self) -> None:
        await self.add_admin(211, "Alpha", username="alpha_user")
        beta = await self.add_admin(225, "Beta", trainee=True)
        ticket = await self.assign_ticket(beta["id"])

        message = FakeMessage("/list", 111, chat_type="private")
        await admin_handlers.cmd_list(message)
        text = message.answer_text or ""

        self.assertIn(f"🔴 @Beta (В тикете #{ticket['id']}) (стажер)", text)
        self.assertNotIn("🟢 @Beta", text)

    async def test_group_when_no_free_admins(self) -> None:
        await self.add_admin(211, "Alpha", username="alpha_user")
        beta = await self.add_admin(225, "Beta")
        gamma = await self.add_admin(233, "Gamma")
        await self.assign_ticket((await repo.get_admin_by_tg_id(self.conn, 111))["id"])
        await self.assign_ticket((await repo.get_admin_by_tg_id(self.conn, 211))["id"])
        await self.assign_ticket(beta["id"])
        await self.set_dnd(gamma["id"])

        message = FakeMessage("/list", 211, chat_type="group")
        await admin_handlers.cmd_list(message)
        self.assertEqual(message.answer_text, "😴 Сейчас все заняты или в DND")

    async def test_closed_ticket_does_not_make_admin_busy(self) -> None:
        await self.add_admin(211, "Alpha", username="alpha_user")
        beta = await self.add_admin(225, "Beta")
        await self.assign_ticket(beta["id"], status="closed")

        message = FakeMessage("/list", 111, chat_type="private")
        await admin_handlers.cmd_list(message)
        text = message.answer_text or ""

        self.assertIn("🟢 @Beta (Свободен)", text)
        self.assertNotIn("В тикете", text)

    async def test_trainee_can_use_list(self) -> None:
        await self.add_admin(244, "Trainee", trainee=True)
        message = FakeMessage("/list", 244, chat_type="private")
        await admin_handlers.cmd_list(message)
        text = message.answer_text or ""
        self.assertIn("Статус команды:", text)
        self.assertIn("🟢 @Trainee (Свободен) (стажер)", text)

    async def test_non_admin_filtered(self) -> None:
        self.assertFalse(await IsAdminCommandAllowed()(FakeMessage("/list", 999)))
        self.assertTrue(await IsAdminCommandAllowed()(FakeMessage("/list", 111)))


class TestListDispatcherIntegration(ListDbTestBase):
    async def test_list_in_group_through_dispatcher(self) -> None:
        from aiogram import Bot
        from aiogram.client.session.base import BaseSession
        from aiogram.types import Chat, Message, Update, User

        class RecordingSession(BaseSession):
            def __init__(self) -> None:
                super().__init__()
                self.sent: list[object] = []
                self._next_id = 5000

            async def make_request(self, bot, method, timeout=None):
                if type(method).__name__ == "SendMessage":
                    self.sent.append(method)
                    self._next_id += 1
                    return SimpleNamespace(message_id=self._next_id)
                return True

            async def stream_content(self, *args, **kwargs):
                raise NotImplementedError
                yield  # pragma: no cover

            async def close(self) -> None:
                pass

        await self.add_admin(211, "Alpha", username="alpha_user")
        beta = await self.add_admin(225, "Beta")
        await self.assign_ticket(beta["id"])

        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        dispatcher = main.build_dispatcher()
        alpha = User(id=211, is_bot=False, first_name="Alpha")
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=1,
                message=Message(
                    message_id=1,
                    date=datetime.now(),
                    chat=Chat(id=-1001234567890, type="group"),
                    from_user=alpha,
                    text="/list",
                ),
            ),
        )
        self.assertEqual(len(session.sent), 1)
        self.assertIn("🟢 На линии:", session.sent[0].text)  # type: ignore[attr-defined]
        self.assertNotIn("🟢 @Beta", session.sent[0].text)  # type: ignore[attr-defined]