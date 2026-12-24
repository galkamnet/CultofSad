"""Анти-спам на создание тикетов: guard (unit) и флоу создания (integration)."""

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
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

import anti_spam  # noqa: E402
import database  # noqa: E402
import repositories as repo  # noqa: E402
from anti_spam import (  # noqa: E402
    TicketSpamGuard,
    is_spam_exempt,
    ticket_spam,
    wait_message,
)
from main import build_dispatcher  # noqa: E402

GROUP_ID = -1001234567890
ADMIN_TG = 222222
USER_TG = 500
OWNER_TG = 111


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestTicketSpamGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.guard = TicketSpamGuard(
            max_tickets=3, window_seconds=15 * 60, block_seconds=60 * 60, clock=self.clock
        )

    def test_limit_then_block(self) -> None:
        for _ in range(3):
            self.assertTrue(self.guard.check(USER_TG).allowed)
            self.guard.register(USER_TG)
        verdict = self.guard.check(USER_TG)
        self.assertFalse(verdict.allowed)
        self.assertTrue(verdict.block_just_set)
        self.assertEqual(verdict.wait_minutes, 60)
        self.assertEqual(self.guard.is_blocked(USER_TG), 60)

    def test_wait_message_matches_spec(self) -> None:
        self.assertEqual(
            wait_message(60),
            '⏳ Вы создали слишком много обращений. '
            'Подождите 60 мин. '
            'Если экстренно — напишите "СРОЧНО".',
        )

    def test_block_expiry_resets_history_even_with_longer_window(self) -> None:
        guard = TicketSpamGuard(
            max_tickets=3, window_seconds=60 * 60, block_seconds=60, clock=self.clock
        )
        for _ in range(3):
            guard.register(USER_TG)
        self.assertFalse(guard.check(USER_TG).allowed)
        self.clock.advance(61)
        self.assertEqual(guard.is_blocked(USER_TG), 0)
        self.assertTrue(guard.check(USER_TG).allowed)

    def test_four_tickets_in_ten_minutes_blocked(self) -> None:
        for _ in range(3):
            self.guard.register(USER_TG)
            self.clock.advance(3 * 60)
        verdict = self.guard.check(USER_TG)
        self.assertFalse(verdict.allowed)
        self.assertTrue(verdict.block_just_set)
        self.assertEqual(verdict.wait_minutes, 60)

    def test_block_silent_until_expiry(self) -> None:
        for _ in range(3):
            self.guard.register(USER_TG)
        self.assertFalse(self.guard.check(USER_TG).allowed)
        self.clock.advance(59 * 60)
        self.assertFalse(self.guard.check(USER_TG).allowed)
        self.assertEqual(self.guard.check(USER_TG).wait_minutes, 1)
        self.clock.advance(61)
        self.assertTrue(self.guard.check(USER_TG).allowed)

    def test_window_expires_without_block(self) -> None:
        for _ in range(3):
            self.guard.register(USER_TG)
        self.clock.advance(15 * 60 + 1)
        self.assertTrue(self.guard.check(USER_TG).allowed)

    def test_unblock_clears_everything(self) -> None:
        for _ in range(3):
            self.guard.register(USER_TG)
        self.assertFalse(self.guard.check(USER_TG).allowed)
        self.guard.unblock(USER_TG)
        self.assertEqual(self.guard.is_blocked(USER_TG), 0)
        self.assertTrue(self.guard.check(USER_TG).allowed)

    def test_emergency_keyword_rate_limit(self) -> None:
        self.assertTrue(self.guard.allow_emergency(USER_TG))
        self.assertFalse(self.guard.allow_emergency(USER_TG))
        self.clock.advance(10 * 60 + 1)
        self.assertTrue(self.guard.allow_emergency(USER_TG))

    def test_other_users_independent(self) -> None:
        for _ in range(3):
            self.guard.register(USER_TG)
        self.assertFalse(self.guard.check(USER_TG).allowed)
        self.assertTrue(self.guard.check(999).allowed)


async def _noop_edit_text(*args, **kwargs):
    return None


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []

    async def make_request(self, bot_instance, method, timeout=5, **kwargs):
        self.calls.append(method)
        if method.__class__.__name__ in {
            "SendMessage",
            "EditMessageText",
            "AnswerCallbackQuery",
        }:
            return SimpleNamespace(message_id=500 + len(self.calls), edit_text=_noop_edit_text)
        return True

    async def stream_content(self, *a, **k):
        return None

    async def close(self):
        pass

    def texts(self) -> list[str]:
        return [str(getattr(m, "text", "") or "") for m in self.calls]

    def sends_to(self, chat_id: int) -> list[str]:
        return [str(m.text) for m in self.calls if getattr(m, "chat_id", None) == chat_id]


class TicketFlowSpamTest(unittest.IsolatedAsyncioTestCase):
    """Интеграция: реальный диспетчер, FSM выбора категории + сообщение."""

    async def asyncSetUp(self) -> None:
        await database.close_db()
        ticket_spam.reset()
        anti_spam.ticket_spam.reset()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_spam_test_")
        conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        self.conn = conn
        admin = await repo.create_admin(
            conn, tg_user_id=ADMIN_TG, display_tag="Админ", role="admin"
        )
        self.admin_id = int(admin["id"])
        categories = await repo.list_categories(conn)
        self.slug = str(categories[0]["slug"])
        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.dp = build_dispatcher()
        self._mid = 7000
        self._upd = 3000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(self, uid: int, text: str, *, chat_id: int | None = None) -> None:
        self._mid += 1
        self._upd += 1
        chat_id = uid if chat_id is None else chat_id
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=User(id=uid, is_bot=False, first_name="U"),
            text=text,
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))

    async def _pick_category(self, uid: int) -> None:
        self._mid += 1
        self._upd += 1
        callback = CallbackQuery(
            id=f"cb-{self._mid}",
            from_user=User(id=uid, is_bot=False, first_name="U"),
            chat_instance="ci",
            data=f"cat:{self.slug}",
            message=Message(
                message_id=self._mid,
                date=datetime.now(timezone.utc),
                chat=Chat(id=uid, type="private"),
                from_user=User(id=uid, is_bot=False, first_name="U"),
                text="menu",
                bot=self.bot,
            ),
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, callback_query=callback))

    async def _close_open_ticket(self, uid: int) -> None:
        """Закрывает открытый тикет: по ТЗ новый тикет создаётся без него."""
        user = await repo.get_user_by_tg_id(self.conn, uid)
        if user is None:
            return
        ticket_id = await repo.get_latest_open_ticket_id_for_user(self.conn, int(user["id"]))
        if ticket_id is not None:
            await repo.close_ticket(self.conn, int(ticket_id))

    async def _new_ticket(self, uid: int) -> None:
        await self._close_open_ticket(uid)
        await self._pick_category(uid)
        await self._feed(uid, f"Сообщение от {uid}")

    async def _tickets(self) -> int:
        async with self.conn.execute("SELECT COUNT(*) FROM tickets") as cur:
            return (await cur.fetchone())[0]

    async def test_four_tickets_blocked_and_admins_notified(self) -> None:
        before = await self._tickets()
        for index in range(3):
            self.session.calls.clear()
            await self._new_ticket(USER_TG)
            self.assertEqual(await self._tickets(), before + index + 1)

        # Четвёртый тикет: тишина по тикету, ответ ожидания, алерт админам.
        self.session.calls.clear()
        await self._new_ticket(USER_TG)
        self.assertEqual(await self._tickets(), before + 3, "тикет не создаётся")
        user_texts = self.session.sends_to(USER_TG)
        wait_texts = [t for t in user_texts if "слишком много" in t]
        self.assertEqual(wait_texts, [wait_message(60)], user_texts)
        group_texts = self.session.sends_to(GROUP_ID)
        self.assertEqual(
            group_texts,
            [f"🚨 Возможный спам от user_id {USER_TG}. Лимит превышен."],
        )

        # Повторный запрос — всё ещё блокирован, второй алерт не нужен.
        self.session.calls.clear()
        await self._new_ticket(USER_TG)
        self.assertEqual(await self._tickets(), before + 3)
        self.assertEqual(
            len([t for t in self.session.sends_to(GROUP_ID) if "Возможный спам" in t]), 0
        )
        self.assertTrue(wait_message(60).startswith("⏳"))

    async def test_emergency_keyword_bypasses_limit_with_alert(self) -> None:
        for _ in range(3):
            await self._new_ticket(USER_TG)
        await self._close_open_ticket(USER_TG)
        self.session.calls.clear()
        await self._pick_category(USER_TG)
        await self._feed(USER_TG, "СРОЧНО: авария в системе")
        self.assertEqual(await self._tickets(), 4, "СРОЧНО создаёт тикет")
        self.assertTrue(
            any("Срочное обращение" in t for t in self.session.sends_to(GROUP_ID))
        )

    async def test_emergency_keyword_rate_limited(self) -> None:
        for _ in range(3):
            await self._new_ticket(USER_TG)
        await self._close_open_ticket(USER_TG)
        await self._pick_category(USER_TG)
        await self._feed(USER_TG, "СРОЧНО: первая")
        before = await self._tickets()
        self.session.calls.clear()
        await self._close_open_ticket(USER_TG)
        await self._pick_category(USER_TG)
        await self._feed(USER_TG, "СРОЧНО: вторая")
        self.assertEqual(await self._tickets(), before, "второй СРОЧНО в тот же момент не проходит")
        self.assertTrue(
            any("слишком много" in t for t in self.session.sends_to(USER_TG))
        )

    async def test_owner_not_limited(self) -> None:
        before = await self._tickets()
        for index in range(5):
            self.session.calls.clear()
            await self._new_ticket(OWNER_TG)
            self.assertEqual(await self._tickets(), before + index + 1)
        self.assertFalse(
            [t for t in self.session.sends_to(GROUP_ID) if "Возможный спам" in t]
        )

    async def test_unblock_spam_command_resets_guard(self) -> None:
        for _ in range(3):
            await self._new_ticket(USER_TG)
        self.session.calls.clear()
        await self._feed(USER_TG, "ещё один", chat_id=USER_TG)
        self.assertEqual(await self._tickets(), 3)

        # Owner снимает блок в ЛС.
        self.session.calls.clear()
        await self._feed(OWNER_TG, "/unblock_spam 500", chat_id=OWNER_TG)
        self.assertTrue(
            any("снят" in t for t in self.session.sends_to(OWNER_TG))
        )

        self.session.calls.clear()
        await self._new_ticket(USER_TG)
        self.assertEqual(await self._tickets(), 4, "после /unblock_spam тикет создаётся")

    async def test_regular_admin_cannot_unblock_spam(self) -> None:
        for _ in range(3):
            await self._new_ticket(USER_TG)
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/unblock_spam 500", chat_id=ADMIN_TG)
        # Обычный админ не должен снимать блок.
        self.assertEqual(self.session.sends_to(ADMIN_TG), [])
        self.session.calls.clear()
        await self._new_ticket(USER_TG)
        self.assertEqual(await self._tickets(), 3, "блок от обычного админа не снят")

    async def test_co_owner_can_unblock_spam(self) -> None:
        co_owner_id = 777777
        await repo.create_admin(
            self.conn, tg_user_id=co_owner_id, display_tag="Совладелец", role="co_owner"
        )
        for _ in range(3):
            await self._new_ticket(USER_TG)
        self.session.calls.clear()
        await self._feed(co_owner_id, "/unblock_spam 500", chat_id=co_owner_id)
        self.assertTrue(
            any("снят" in t for t in self.session.sends_to(co_owner_id))
        )
        self.session.calls.clear()
        await self._new_ticket(USER_TG)
        self.assertEqual(await self._tickets(), 4, "co-owner разблокировал тикет")

    async def test_non_admin_cannot_unblock_spam(self) -> None:
        for _ in range(3):
            await self._new_ticket(USER_TG)
        self.session.calls.clear()
        await self._feed(USER_TG, "/unblock_spam 500", chat_id=USER_TG)
        # Ни подтверждения, ни снятия блока: тикет по-прежнему не создаётся.
        self.assertEqual(self.session.sends_to(USER_TG), [])
        self.session.calls.clear()
        await self._new_ticket(USER_TG)
        self.assertEqual(await self._tickets(), 3)

    async def test_is_spam_exempt_for_owner_and_co_owner(self) -> None:
        self.assertTrue(await is_spam_exempt(OWNER_TG))
        self.assertFalse(await is_spam_exempt(USER_TG))
        admin = await repo.create_admin(
            self.conn, tg_user_id=777777, display_tag="Совладелец", role="co_owner"
        )
        self.assertIsNotNone(admin)
        self.assertTrue(await is_spam_exempt(777777))


if __name__ == "__main__":
    unittest.main()
