"""Тесты еженедельной HTML-сводки по админам (воскресенье 12:00 МСК).

Покрывают: сбор данных по всем админам (включая неактивных), формат HTML,
экранирование имён, пагинацию и цепочку «Следующие», расписание, отправку
только владельцу в ЛС и отсутствие записи отчёта в БД.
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
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

import database  # noqa: E402
import repositories as repo  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    Message,
    User,
)
from config import settings  # noqa: E402
from handlers.weekly_report import (  # noqa: E402
    build_weekly_pages,
    format_duration,
    next_weekly_report_run,
    run_weekly_admin_report,
    weekly_report_next,
)

MOSCOW = timezone(timedelta(hours=3))
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=MOSCOW)


class RecordingSession(BaseSession):
    """Записывает исходящие SendMessage/EditMessageReplyMarkup без сети."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[Any] = []
        self.edits: list[Any] = []
        self.last_message_id: int | None = None
        self._next_id = 5000

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        if name == "SendMessage":
            self.sent.append(method)
            self._next_id += 1
            self.last_message_id = self._next_id
            return SimpleNamespace(message_id=self._next_id)
        if name == "EditMessageReplyMarkup":
            self.edits.append(method)
            self._next_id += 1
            return True
        return True

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError
        yield  # pragma: no cover

    async def close(self) -> None:
        pass


def make_admin(
    index: int,
    *,
    messages: int = 10,
    replies: int = 10,
    taken: int = 1,
    closed: int = 1,
    warnings: int = 0,
    rest_seconds: int = 0,
    average: float | None = 10.0,
) -> dict:
    return {
        "admin_id": index,
        "tg_user_id": 1000 + index,
        "display_tag": f"Admin{index:02d}",
        "role": "admin",
        "telegram_username": None,
        "is_active": 1,
        "is_on_vacation": 0,
        "messages_count": messages,
        "replies_count": replies,
        "actions_count": messages,
        "taken_tickets": taken,
        "closed_tickets": closed,
        "warnings_count": warnings,
        "avg_response_minutes": average,
        "rest_seconds": rest_seconds,
    }


class TestFormatting(unittest.TestCase):
    def test_duration_plurals(self) -> None:
        self.assertEqual(format_duration(0), "0 дней")
        self.assertEqual(format_duration(3600), "1 час")
        self.assertEqual(format_duration(7200), "2 часа")
        self.assertEqual(format_duration(18000), "5 часов")
        self.assertEqual(format_duration(86400), "1 день")
        self.assertEqual(format_duration(90000), "1 день 1 час")
        self.assertEqual(format_duration(172800), "2 дня")
        self.assertEqual(format_duration(432000), "5 дней")
        self.assertEqual(format_duration(93600), "1 день 2 часа")
        self.assertEqual(format_duration(129600), "1 день 12 часов")

    def test_header_and_active_block(self) -> None:
        pages = build_weekly_pages(
            [
                make_admin(
                    1,
                    messages=5,
                    replies=4,
                    taken=3,
                    closed=2,
                    warnings=1,
                    rest_seconds=183600,  # 2 дня 3 часа
                )
            ],
            now=NOW,
        )
        self.assertEqual(len(pages), 1)
        text = pages[0]
        self.assertTrue(
            text.startswith(
                "<b>📊 Недельная сводка по команде</b>\n"
                "<i>Период: 13.12 - 20.12</i>"
            )
        )
        self.assertIn("<b>👤 @Admin01</b>", text)
        self.assertIn("🎫 Тикеты: 2 закрыто / 3 принято", text)
        self.assertIn("⏱️ Ответы: 4 шт. | Ср. время: 10 мин", text)
        self.assertIn("💬 Сообщения: 5 всего", text)
        self.assertIn("⚠️ Варны: 1 выдано", text)
        self.assertIn("🛌 Отдых: 2 дня 3 часа", text)

    def test_no_average_shows_dash(self) -> None:
        pages = build_weekly_pages(
            [make_admin(1, average=None)], now=NOW
        )
        self.assertIn("Ср. время: —", pages[0])

    def test_inactive_block(self) -> None:
        admin = make_admin(1)
        admin["messages_count"] = 0
        admin["replies_count"] = 0
        admin["actions_count"] = 0
        admin["rest_seconds"] = 0
        pages = build_weekly_pages([admin], now=NOW)
        text = pages[0]
        self.assertIn("<b>👤 @Admin01</b>", text)
        self.assertIn("❌ Нет активности за неделю", text)
        self.assertIn("🛌 Отдых: 0 дней", text)
        self.assertNotIn("🎫 Тикеты", text)
        self.assertNotIn("⚠️ Варны", text)

    def test_escapes_user_supplied_name(self) -> None:
        admin = make_admin(1)
        admin["telegram_username"] = None
        admin["display_tag"] = 'A & B <script>alert("x")</script>'
        text = build_weekly_pages([admin], now=NOW)[0]
        self.assertIn("&amp; B &lt;script&gt;", text)
        self.assertNotIn("<script>", text)

    def test_fallback_user_when_no_username_and_no_tag(self) -> None:
        admin = make_admin(1)
        admin["telegram_username"] = None
        admin["display_tag"] = ""
        text = build_weekly_pages([admin], now=NOW)[0]
        self.assertIn("<b>👤 @Пользователь</b>", text)

    def test_eleven_admins_two_pages(self) -> None:
        pages = build_weekly_pages(
            [make_admin(index) for index in range(11)], now=NOW
        )
        self.assertEqual(len(pages), 2)
        self.assertEqual(pages[0].count("<b>👤 @"), 10)
        self.assertEqual(pages[1].count("<b>👤 @"), 1)
        self.assertIn("Admin10", pages[1])
        self.assertNotIn("Admin00", pages[1])

    def test_many_admins_never_exceed_limit(self) -> None:
        pages = build_weekly_pages(
            [make_admin(index) for index in range(40)], now=NOW
        )
        self.assertGreaterEqual(len(pages), 4)
        for page in pages:
            self.assertLessEqual(len(page), 4096)
        self.assertEqual(sum(page.count("<b>👤 @") for page in pages), 40)

    def test_empty_admins(self) -> None:
        text = build_weekly_pages([], now=NOW)[0]
        self.assertIn("Администраторы не найдены.", text)


class TestScheduling(unittest.TestCase):
    def test_monday_waits_for_sunday_1200(self) -> None:
        result = next_weekly_report_run(
            datetime(2026, 12, 7, 12, 0, tzinfo=MOSCOW)
        )
        self.assertEqual(result.date(), datetime(2026, 12, 13).date())
        self.assertEqual((result.weekday(), result.hour, result.minute), (6, 12, 0))

    def test_sunday_before_run_happens_today(self) -> None:
        result = next_weekly_report_run(
            datetime(2026, 12, 13, 11, 59, tzinfo=MOSCOW)
        )
        self.assertEqual(result.date(), datetime(2026, 12, 13).date())
        self.assertEqual((result.hour, result.minute), (12, 0))

    def test_sunday_after_run_waits_a_week(self) -> None:
        result = next_weekly_report_run(
            datetime(2026, 12, 13, 12, 0, tzinfo=MOSCOW)
        )
        self.assertEqual(result.date(), datetime(2026, 12, 20).date())
        self.assertEqual((result.hour, result.minute), (12, 0))


class WeeklyDbTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # database.init_db() reuses one global connection; reset it per test.
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_weekly_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        self.owner = await repo.ensure_owner_admin(self.conn, 111, "TestOwner")
        self.support = await repo.get_category_by_slug(self.conn, "support")
        self.user = await repo.ensure_user(self.conn, 311)
        self._ticket_seq = 0
        self._message_seq = 0

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _insert_ticket(
        self,
        *,
        admin_id: int,
        created_at: str,
        closed_at: str | None = None,
        status: str = "open",
    ) -> int:
        self._ticket_seq += 1
        cursor = await self.conn.execute(
            """
            INSERT INTO tickets
                (public_ref, user_id, category_id, status, assigned_admin_id,
                 created_at, closed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"t{self._ticket_seq:06d}",
                self.user["id"],
                self.support["id"],
                status,
                admin_id,
                created_at,
                closed_at,
            ),
        )
        await self.conn.commit()
        ticket_id = cursor.lastrowid
        assert ticket_id is not None
        return int(ticket_id)

    async def _insert_message(
        self, *, ticket_id: int, admin_id: int, created_at: str
    ) -> None:
        self._message_seq += 1
        await self.conn.execute(
            """
            INSERT INTO messages
                (ticket_id, sender_type, sender_admin_id, sender_tag_snapshot,
                 tg_chat_id, tg_message_id, kind, text, created_at)
            VALUES (?, 'admin', ?, 'Tag', 311, ?, 'text', 'x', ?)
            """,
            (ticket_id, admin_id, self._message_seq, created_at),
        )
        await self.conn.commit()

    async def _log(
        self,
        admin_id: int,
        action: str,
        *,
        ticket_id: int | None = None,
        created_at: str | None = None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO admin_activity_log
                (admin_id, action_type, ticket_id, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (admin_id, action, ticket_id, created_at),
        )
        await self.conn.commit()

    async def _warn(self, admin_id: int, created_at: str) -> None:
        """Публичный варн, ВЫДАННЫЙ админом с tg_user_id = admin_id."""
        await self.conn.execute(
            """
            INSERT INTO user_warnings (user_id, admin_id, reason, created_at)
            VALUES (?, ?, 'test', ?)
            """,
            (
                self.user["id"],
                admin_id,
                int(
                    datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S")
                    .replace(tzinfo=timezone.utc)
                    .timestamp()
                ),
            ),
        )
        await self.conn.commit()

    async def _rest(
        self,
        tg_user_id: int,
        created_at: datetime,
        return_at: datetime,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO rest_registry
                (admin_id, admin_name, reason, return_at, created_at)
            VALUES (?, 'Test', 'отдых', ?, ?)
            """,
            (
                tg_user_id,
                int(return_at.timestamp()),
                int(created_at.timestamp()),
            ),
        )
        await self.conn.commit()

    async def _scalar(self, query: str, *params):
        cursor = await self.conn.execute(query, params)
        row = await cursor.fetchone()
        return row[0] if row is not None else None


class TestWeeklyReportDb(WeeklyDbTestBase):
    async def test_report_contains_all_admins_and_sends_only_to_owner(self) -> None:
        alpha = await repo.create_admin(
            self.conn,
            tg_user_id=222,
            display_tag="Alpha",
            role="admin",
            telegram_username="alpha",
        )
        beta = await repo.create_admin(
            self.conn,
            tg_user_id=333,
            display_tag="Beta",
            role="admin",
        )

        first = await self._insert_ticket(
            admin_id=alpha["id"],
            created_at="2026-12-14 10:00:00",
            closed_at="2026-12-14 12:00:00",
            status="closed",
        )
        second = await self._insert_ticket(
            admin_id=alpha["id"],
            created_at="2026-12-15 10:00:00",
        )
        await self._insert_message(
            ticket_id=first, admin_id=alpha["id"], created_at="2026-12-14 10:30:00"
        )
        await self._insert_message(
            ticket_id=second, admin_id=alpha["id"], created_at="2026-12-15 10:10:00"
        )
        for minute in (20, 21, 22):
            await self._insert_message(
                ticket_id=second,
                admin_id=alpha["id"],
                created_at=f"2026-12-15 10:{minute}:00",
            )
        await self._log(
            alpha["id"], "take_ticket", ticket_id=first, created_at="2026-12-14 10:05:00"
        )
        await self._log(
            alpha["id"], "take_ticket", ticket_id=second, created_at="2026-12-15 10:05:00"
        )
        await self._log(
            alpha["id"], "reply", created_at="2026-12-14 10:30:00"
        )
        await self._log(alpha["id"], "reply", created_at="2026-12-15 10:10:00")
        await self._warn(alpha["tg_user_id"], "2026-12-16 08:00:00")

        # Данные вне окна не должны попадать в отчёт.
        old_ticket = await self._insert_ticket(
            admin_id=alpha["id"],
            created_at="2026-12-01 10:00:00",
            closed_at="2026-12-01 11:00:00",
            status="closed",
        )
        await self._insert_message(
            ticket_id=old_ticket, admin_id=alpha["id"], created_at="2026-12-01 10:30:00"
        )
        await self._warn(alpha["tg_user_id"], "2026-12-01 08:00:00")

        # Сообщение ровно на границе окна (end) — вне периода.
        boundary_ticket = await self._insert_ticket(
            admin_id=alpha["id"],
            created_at="2026-12-20 08:00:00",
        )
        await self._insert_message(
            ticket_id=boundary_ticket,
            admin_id=alpha["id"],
            created_at="2026-12-20 09:00:00",
        )

        # Отдых 2 дня целиком внутри окна.
        await self._rest(
            222,
            datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc),
        )

        bot_state_before = await self._scalar("SELECT COUNT(*) FROM bot_state")
        tables_before = await self._scalar(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
        )

        session = RecordingSession()
        bot = Bot(token="42:test-session", session=session)
        with patch.object(settings, "owner_ids", [111]):
            ok = await run_weekly_admin_report(bot, now=NOW)

        self.assertTrue(ok)
        self.assertEqual(len(session.sent), 1)
        sent = session.sent[0]
        self.assertEqual(sent.chat_id, 111)
        self.assertEqual(sent.parse_mode, "HTML")

        text = sent.text
        self.assertIn("<b>👤 @alpha</b>", text)
        self.assertIn("🎫 Тикеты: 1 закрыто / 2 принято", text)
        self.assertIn("⏱️ Ответы: 2 шт. | Ср. время: 20 мин", text)
        self.assertIn("💬 Сообщения: 5 всего", text)
        self.assertIn("⚠️ Варны: 1 выдано", text)
        self.assertIn("🛌 Отдых: 2 дня", text)

        self.assertIn("<b>👤 @Beta</b>", text)
        self.assertIn("❌ Нет активности за неделю", text)
        self.assertIn("🛌 Отдых: 0 дней", text)

        # Старые данные и граница end не попали в отчёт.
        self.assertNotIn("2026-12-01", text)
        self.assertNotIn("💬 Сообщения: 6 всего", text)
        self.assertNotIn("🎫 Тикеты: 2 закрыто", text)

        # Отчёт не пишется в БД.
        self.assertEqual(
            await self._scalar("SELECT COUNT(*) FROM bot_state"), bot_state_before
        )
        tables_after = await self._scalar(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
        )
        self.assertEqual(tables_after, tables_before)
        cursor = await self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND (name LIKE '%report%' OR name LIKE '%weekly%')"
        )
        self.assertEqual(await cursor.fetchall(), [])

    async def test_pagination_sends_first_page_then_next_callback(self) -> None:
        for index in range(11):
            await repo.create_admin(
                self.conn,
                tg_user_id=500 + index,
                display_tag=f"Admin{index:02d}",
                role="admin",
            )

        session = RecordingSession()
        bot = Bot(token="42:test-session", session=session)
        with patch.object(settings, "owner_ids", [111]):
            ok = await run_weekly_admin_report(bot, now=NOW)
        self.assertTrue(ok)
        self.assertEqual(len(session.sent), 1)

        first = session.sent[0]
        self.assertEqual(first.text.count("<b>👤 @"), 10)
        button = first.reply_markup.inline_keyboard[0][0]
        self.assertEqual(button.text, "➡️ Следующие")
        self.assertEqual(button.callback_data, "wrep:next:2")

        self.assertIsNotNone(session.last_message_id)
        callback = CallbackQuery(
            id="1",
            from_user=User(id=111, is_bot=False, first_name="Owner"),
            chat_instance="instance",
            data="wrep:next:2",
            message=Message(
                chat=Chat(id=111, type="private"),
                message_id=session.last_message_id,
                date=datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc),
                text=first.text,
            ),
        )
        await weekly_report_next(callback.as_(bot), bot)

        self.assertEqual(len(session.sent), 2)
        second = session.sent[1]
        self.assertEqual(second.chat_id, 111)
        self.assertIn("Admin10", second.text)
        self.assertNotIn("Admin00", second.text)
        self.assertEqual(len(session.edits), 1)
        self.assertIsNone(session.edits[0].reply_markup)

    async def test_callback_with_stale_page_does_not_send(self) -> None:
        session = RecordingSession()
        bot = Bot(token="42:test-session", session=session)
        callback = CallbackQuery(
            id="2",
            from_user=User(id=111, is_bot=False, first_name="Owner"),
            chat_instance="instance",
            data="wrep:next:99",
            message=Message(
                chat=Chat(id=111, type="private"),
                message_id=1,
                date=datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc),
                text="old",
            ),
        )
        await weekly_report_next(callback.as_(bot), bot)
        self.assertEqual(session.sent, [])


if __name__ == "__main__":
    unittest.main()