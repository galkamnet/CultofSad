"""Тесты срочных созывов: репозиторий, сервис, эскалации и Dispatcher-прогон."""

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

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.exceptions import TelegramRetryAfter  # noqa: E402
from aiogram.methods import SendMessage  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
import summons as summons_service  # noqa: E402
from admin_handlers import router as admin_panel_router  # noqa: E402
from handlers import admin_router, user_router  # noqa: E402
from main import build_dispatcher  # noqa: E402
from moderation_handlers import router as moderation_router  # noqa: E402
from owner_handlers import router as owner_router  # noqa: E402
from rp_handlers import router as rp_router  # noqa: E402
from summons_handlers import router as summons_router  # noqa: E402

OWNER = 111
CO_OWNER = 222
ADMIN_A = 333
ADMIN_B = 444
ADMIN_C = 555
USER = 999
GROUP = -1001234567890


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.next_id = 2000
        self.retry_once_for: set[int] = set()

    async def send_message(self, chat_id: int, text: str = "", **kwargs: object) -> SimpleNamespace:
        if chat_id in self.retry_once_for:
            self.retry_once_for.discard(chat_id)
            raise TelegramRetryAfter(
                method=SendMessage(chat_id=chat_id, text=text),
                message="retry later",
                retry_after=0,
            )
        self.next_id += 1
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=self.next_id)

    async def edit_message_text(self, **kwargs: object) -> SimpleNamespace:
        self.next_id += 1
        self.edited.append((int(kwargs["chat_id"]), int(kwargs["message_id"]), str(kwargs.get("text") or "")))
        return SimpleNamespace(message_id=self.next_id)


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 3000

    def clear(self) -> None:
        self.calls.clear()

    async def make_request(self, bot_instance: object, method: object, timeout: float = 5, **kwargs: object) -> object:
        self.calls.append(method)
        if method.__class__.__name__ in {"SendMessage", "EditMessageText", "EditMessageReplyMarkup", "SendPhoto"}:
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(self, bot_instance: object, method: object, timeout: float = 5, chunk_size: int = 1024, **kwargs: object) -> None:
        return None

    async def close(self) -> None:
        pass

    def sends_to(self, chat_id: int) -> list[object]:
        return [
            m
            for m in self.calls
            if m.__class__.__name__ == "SendMessage" and getattr(m, "chat_id", None) == chat_id
        ]

    def answers(self) -> list[str]:
        return [
            getattr(m, "text", None) or ""
            for m in self.calls
            if m.__class__.__name__ == "AnswerCallbackQuery"
        ]


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


class TestSummonsService(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        summons_service._RETRY_QUEUE.clear()
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_summons_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        self.owner = await repo.create_admin(
            self.conn, tg_user_id=OWNER, display_tag="Владелец", role="owner"
        )
        self.support = await repo.get_category_by_slug(self.conn, "support")
        self.chat = await repo.get_category_by_slug(self.conn, "chat")
        self.universal = await repo.get_category_by_slug(self.conn, "universal")
        self.user = await repo.ensure_user(self.conn, USER)

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _make_admin(
        self,
        tg_id: int,
        tag: str,
        *,
        role: str = "admin",
        categories: tuple[Any, ...] = (),
        duty: str | None = None,
        vacation: bool = False,
    ) -> Any:
        admin = await repo.create_admin(self.conn, tg_user_id=tg_id, display_tag=tag, role=role)
        if categories:
            await repo.insert_admin_categories(self.conn, admin["id"], [cat["id"] for cat in categories])
        if duty:
            await repo.set_admin_duty_status(self.conn, admin["id"], duty)
        if vacation:
            await self.conn.execute("UPDATE admins SET is_on_vacation = 1 WHERE id = ?", (admin["id"],))
            await self.conn.commit()
        return admin

    async def _ticket(self) -> Any:
        ticket = await repo.create_ticket(
            self.conn, user_id=self.user["id"], category_id=self.support["id"]
        )
        return await repo.get_ticket_details(self.conn, ticket["id"])

    async def test_create_selects_available_category_and_universal(self) -> None:
        bot = FakeBot()
        admin_a = await self._make_admin(ADMIN_A, "TagA", categories=(self.support,))
        admin_b = await self._make_admin(ADMIN_B, "TagB", categories=(self.universal,))
        await self._make_admin(555, "NoCat", categories=())
        await self._make_admin(666, "Busy", categories=(self.support,), duty="busy")
        await self._make_admin(777, "Vacation", categories=(self.support,), vacation=True)
        await self._make_admin(888, "ChatOnly", categories=(self.chat,))
        ticket = await self._ticket()

        result = await summons_service.create_summons(
            self.conn,
            bot,
            initiator_admin=self.owner,
            ticket=ticket,
            reason="срочно",
            send_delay=0,
        )
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.sent_count, 2)
        sent_chats = {chat_id for chat_id, _text in bot.sent}
        self.assertEqual(sent_chats, {ADMIN_A, ADMIN_B})
        recipients = await repo.get_summons_recipients(self.conn, result.summons["id"])
        self.assertEqual({row["admin_id"] for row in recipients}, {admin_a["id"], admin_b["id"]})

        duplicate = await summons_service.create_summons(
            self.conn, bot, initiator_admin=self.owner, ticket=ticket, send_delay=0
        )
        self.assertFalse(duplicate.ok)

    async def test_claim_atomic_decline_and_cancel(self) -> None:
        bot = FakeBot()
        admin_a = await self._make_admin(ADMIN_A, "TagA", categories=(self.support,))
        admin_b = await self._make_admin(ADMIN_B, "TagB", categories=(self.support,))

        ticket = await self._ticket()
        created = await summons_service.create_summons(
            self.conn, bot, initiator_admin=self.owner, ticket=ticket, send_delay=0
        )
        self.assertTrue(created.ok)
        summons_id = created.summons["id"]

        claimed = await repo.claim_summons(self.conn, summons_id, admin_a["id"])
        self.assertIsNotNone(claimed)
        details = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(details["assigned_admin_id"], admin_a["id"])
        self.assertEqual(details["status"], "in_progress")
        self.assertIsNone(await repo.claim_summons(self.conn, summons_id, admin_b["id"]))
        self.assertIsNone(await repo.claim_summons(self.conn, summons_id, admin_a["id"]))
        cursor = await self.conn.execute(
            "SELECT COUNT(*) FROM duty_sessions WHERE summons_id = ?", (summons_id,)
        )
        self.assertEqual((await cursor.fetchone())[0], 1)
        self.assertEqual(await repo.get_admin_duty_status(self.conn, admin_a["id"]), "busy")

        ticket2 = await self._ticket()
        created2 = await summons_service.create_summons(
            self.conn, bot, initiator_admin=self.owner, ticket=ticket2, send_delay=0
        )
        declined = await repo.decline_summons_recipient(
            self.conn, created2.summons["id"], admin_b["id"]
        )
        self.assertIsNotNone(declined)
        self.assertEqual(
            (await repo.get_summons_recipient(self.conn, created2.summons["id"], admin_b["id"]))["status"],
            "declined",
        )
        cancelled = await repo.cancel_summons(self.conn, created2.summons["id"])
        self.assertIsNotNone(cancelled)
        self.assertIsNone(await repo.claim_summons(self.conn, created2.summons["id"], admin_a["id"]))

    async def test_escalation_levels_and_expire(self) -> None:
        bot = FakeBot()
        admin_a = await self._make_admin(ADMIN_A, "TagA", categories=(self.support,))
        ticket = await self._ticket()
        created = await summons_service.create_summons(
            self.conn, bot, initiator_admin=self.owner, ticket=ticket, send_delay=0
        )
        self.assertTrue(created.ok)
        summons_id = created.summons["id"]

        universal_admin = await self._make_admin(ADMIN_B, "UniTag", categories=(self.universal,))
        co_owner = await self._make_admin(CO_OWNER, "CoTag", role="co_owner")

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await self.conn.execute(
            "UPDATE summons SET created_at = ? WHERE id = ?",
            (_fmt(now - timedelta(minutes=6)), summons_id),
        )
        await self.conn.commit()
        await summons_service.process_due_summons(self.conn, bot)
        after_level2 = await repo.get_summons_by_id(self.conn, summons_id)
        self.assertGreaterEqual(after_level2["escalation_level"], 2)
        recipients = {row["admin_id"] for row in await repo.get_summons_recipients(self.conn, summons_id)}
        self.assertIn(universal_admin["id"], recipients)

        await self.conn.execute(
            "UPDATE summons SET created_at = ? WHERE id = ?",
            (_fmt(now - timedelta(minutes=8)), summons_id),
        )
        await self.conn.commit()
        await summons_service.process_due_summons(self.conn, bot)
        recipients = {row["admin_id"] for row in await repo.get_summons_recipients(self.conn, summons_id)}
        self.assertIn(co_owner["id"], recipients)

        await self.conn.execute(
            "UPDATE summons SET expires_at = ? WHERE id = ?",
            (_fmt(now - timedelta(minutes=1)), summons_id),
        )
        await self.conn.commit()
        await summons_service.process_due_summons(self.conn, bot)
        expired = await repo.get_summons_by_id(self.conn, summons_id)
        self.assertEqual(expired["status"], "expired")

    async def test_retry_after_queued_then_sent(self) -> None:
        bot = FakeBot()
        admin_a = await self._make_admin(ADMIN_A, "TagA", categories=(self.support,))
        bot.retry_once_for.add(ADMIN_A)
        ticket = await self._ticket()

        result = await summons_service.create_summons(
            self.conn, bot, initiator_admin=self.owner, ticket=ticket, send_delay=0
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.sent_count, 0)
        self.assertEqual(len(summons_service._RETRY_QUEUE), 1)

        sent = await summons_service.process_summons_retries(self.conn, bot)
        self.assertEqual(sent, 1)
        recipient = await repo.get_summons_recipient(self.conn, result.summons["id"], admin_a["id"])
        self.assertEqual(recipient["status"], "sent")
        self.assertIsNotNone(recipient["tg_message_id"])


class TestSummonsDispatcher(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        summons_service._RETRY_QUEUE.clear()
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_summons_route_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        self.owner = await repo.create_admin(
            self.conn, tg_user_id=OWNER, display_tag="Владелец", role="owner"
        )
        support = await repo.get_category_by_slug(self.conn, "support")
        self.admin_a = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_A, display_tag="SupportTag", role="admin", telegram_username="SupportUser"
        )
        self.admin_b = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_B, display_tag="OtherTag", role="admin"
        )
        await repo.insert_admin_categories(self.conn, self.admin_a["id"], [support["id"]])
        await repo.insert_admin_categories(self.conn, self.admin_b["id"], [support["id"]])
        self.user = await repo.ensure_user(self.conn, USER)
        self.ticket = await repo.create_ticket(
            self.conn, user_id=self.user["id"], category_id=support["id"]
        )
        self.ticket = await repo.get_ticket_details(self.conn, self.ticket["id"])
        self.session = MockSession()
        self.bot = Bot(token="123456789:AAEtesttesttesttesttesttesttest", session=self.session)
        # Module-level routers are singletons already attached by earlier
        # build_dispatcher() calls in the same process; detach before reuse.
        for router_obj in (owner_router, summons_router, admin_panel_router, rp_router, moderation_router, admin_router, user_router):
            try:
                object.__setattr__(router_obj, "_parent_router", None)
            except Exception:
                try:
                    router_obj.parent_router = None
                except Exception:
                    pass
        self.dp = build_dispatcher()

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _user(self, uid: int, username: str | None = None) -> User:
        return User(id=uid, is_bot=False, first_name="User", username=username)

    def _message(self, mid: int, chat_id: int, uid: int, text: str | None = None, username: str | None = None) -> Message:
        return Message(
            message_id=mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="supergroup" if chat_id < 0 else "private"),
            from_user=self._user(uid, username),
            text=text,
        )

    async def test_owner_call_and_accept_race(self) -> None:
        public_ref = self.ticket["public_ref"]
        await self.dp.feed_update(
            self.bot,
            Update(
                update_id=5001,
                message=self._message(1, OWNER, OWNER, f"/call {public_ref} срочная причина"),
            ),
        )
        summons = await repo.get_active_summons_for_ticket(self.conn, self.ticket["id"])
        self.assertIsNotNone(summons)
        summons_id = summons["id"]
        self.assertIn(ADMIN_A, {m.chat_id for m in self.session.sends_to(ADMIN_A)})

        # Plain admin cannot create another summons via /call.
        await self.dp.feed_update(
            self.bot,
            Update(
                update_id=5002,
                message=self._message(2, ADMIN_A, ADMIN_A, f"/call {public_ref} ещё"),
            ),
        )
        active_after = await repo.get_active_summons_for_ticket(self.conn, self.ticket["id"])
        self.assertEqual(active_after["id"], summons_id)

        def accept_callback(uid: int, cb_id: str) -> CallbackQuery:
            return CallbackQuery(
                id=cb_id,
                from_user=self._user(uid),
                chat_instance="ci",
                data=f"summons:accept:{summons_id}",
                message=self._message(7001, GROUP, uid, "card"),
            )

        await self.dp.feed_update(
            self.bot, Update(update_id=5003, callback_query=accept_callback(ADMIN_A, "acc-a"))
        )
        details = await repo.get_ticket_details(self.conn, self.ticket["id"])
        self.assertEqual(details["assigned_admin_id"], self.admin_a["id"])
        user_sends = self.session.sends_to(USER)
        self.assertTrue(any("#SupportTag" in (m.text or "") for m in user_sends), self.session.calls)

        self.session.clear()
        await self.dp.feed_update(
            self.bot, Update(update_id=5004, callback_query=accept_callback(ADMIN_B, "acc-b"))
        )
        self.assertTrue(any("#SupportTag" in t for t in self.session.answers()), self.session.answers())
        self.assertFalse(self.session.sends_to(USER))
        details = await repo.get_ticket_details(self.conn, self.ticket["id"])
        self.assertEqual(details["assigned_admin_id"], self.admin_a["id"])


if __name__ == "__main__":
    unittest.main()
