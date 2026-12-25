"""Фундамент статистики и нормы: строгая неделя Пн-Вс МСК, closed_at, ответы, отзывы.

Проверяем бэкенд без изменения интерфейса:
- норма считает только сообщения и не смешивает недели;
- закрытые тикеты берутся по closed_at, а не created_at;
- средний первый ответ считается из сообщений;
- рейтинг отзывов и сводка команды работают по тем же окнам.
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
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

import database  # noqa: E402
import repositories as repo  # noqa: E402
import admin_handlers  # noqa: E402
from periods import MSK  # noqa: E402


class StatsFoundationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_stats_foundation_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"

    async def asyncSetUp(self) -> None:
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        self.owner = await repo.ensure_owner_admin(self.conn, 111, "TestOwner")
        self.support = await repo.get_category_by_slug(self.conn, "support")
        self.user = await repo.ensure_user(self.conn, 111)
        self._tg_message_id = 9000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _msk_text(self, value: str) -> str:
        moment = datetime.fromisoformat(value).replace(tzinfo=MSK)
        return moment.astimezone(timezone.utc).replace(tzinfo=None).strftime(
            "%Y-%m-%d %H:%M:%S"
        )

    async def _create_admin(self, tg_id: int, tag: str) -> dict:
        return await repo.create_admin(
            self.conn, tg_user_id=tg_id, display_tag=tag, role="admin"
        )

    async def _create_ticket(
        self,
        admin: dict,
        *,
        created_msk: str,
        closed_msk: str | None = None,
    ) -> dict:
        ticket = await repo.create_ticket(
            self.conn, user_id=self.user["id"], category_id=self.support["id"]
        )
        await repo.assign_ticket(self.conn, ticket["id"], admin["id"])
        await self.conn.execute(
            """
            UPDATE tickets
            SET created_at = ?, closed_at = ?, status = ?
            WHERE id = ?
            """,
            (
                self._msk_text(created_msk),
                self._msk_text(closed_msk) if closed_msk else None,
                "closed" if closed_msk else "open",
                ticket["id"],
            ),
        )
        await self.conn.commit()
        return ticket

    async def _add_admin_message(
        self, admin: dict, ticket: dict, created_msk: str, text: str = "ответ"
    ) -> None:
        self._tg_message_id += 1
        await self.conn.execute(
            """
            INSERT INTO messages (
                ticket_id, sender_type, sender_admin_id, sender_tag_snapshot,
                tg_chat_id, tg_message_id, kind, text, created_at
            ) VALUES (?, 'admin', ?, ?, 111, ?, 'text', ?, ?)
            """,
            (
                ticket["id"],
                admin["id"],
                "Tag",
                self._tg_message_id,
                text,
                self._msk_text(created_msk),
            ),
        )
        await self.conn.commit()

    async def _add_feedback(self, ticket: dict, rating: int) -> None:
        await self.conn.execute(
            "INSERT INTO feedback (ticket_id, rating, created_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (ticket["id"], rating),
        )
        await self.conn.commit()

    async def test_norm_sunday_2350_is_in_current_week(self) -> None:
        admin = await self._create_admin(555, "WeekSun")
        ticket = await self._create_ticket(admin, created_msk="2026-12-27 12:00:00")
        await self._add_admin_message(admin, ticket, "2026-12-27 23:50:00")
        now = datetime(2026, 12, 27, 23, 55, tzinfo=MSK)

        self.assertEqual(await repo.get_admin_norm_count(self.conn, admin["id"], now=now), 1)

    async def test_norm_monday_0010_is_in_next_week(self) -> None:
        admin = await self._create_admin(556, "WeekMon")
        ticket = await self._create_ticket(admin, created_msk="2026-12-27 12:00:00")
        await self._add_admin_message(admin, ticket, "2026-12-27 23:50:00")
        await self._add_admin_message(admin, ticket, "2026-12-28 00:10:00")
        now = datetime(2026, 12, 28, 0, 20, tzinfo=MSK)

        # Вс 23:50 — предыдущая неделя, Пн 00:10 — текущая.
        self.assertEqual(await repo.get_admin_norm_count(self.conn, admin["id"], now=now), 1)
        breakdown = await repo.get_admin_stats_breakdown(
            self.conn, admin["id"], now=now
        )
        self.assertEqual(breakdown["week"]["messages"], 1)
        self.assertEqual(breakdown["all_time"]["messages"], 2)

    async def test_day_boundary_uses_msk_midnight(self) -> None:
        admin = await self._create_admin(590, "DayBoundary")
        ticket = await self._create_ticket(admin, created_msk="2026-12-28 00:00:00")
        await self._add_admin_message(admin, ticket, "2026-12-27 23:50:00")
        await self._add_admin_message(admin, ticket, "2026-12-28 00:10:00")
        now = datetime(2026, 12, 28, 0, 20, tzinfo=MSK)

        # Вс 23:50 — вчера, Пн 00:10 — сегодняшний день.
        day = await repo.get_admin_stats(self.conn, admin["id"], "day", now=now)
        week = await repo.get_admin_stats(self.conn, admin["id"], "week", now=now)
        all_time = await repo.get_admin_stats(self.conn, admin["id"], "all_time", now=now)
        self.assertEqual(day["messages_count"], 1)
        self.assertEqual(week["messages_count"], 1)
        self.assertEqual(all_time["messages_count"], 2)

    async def test_month_boundary_uses_first_of_month(self) -> None:
        admin = await self._create_admin(591, "MonthBoundary")
        ticket = await self._create_ticket(admin, created_msk="2026-02-01 00:00:00")
        await self._add_admin_message(admin, ticket, "2026-01-31 23:50:00")
        await self._add_admin_message(admin, ticket, "2026-02-01 00:10:00")
        now = datetime(2026, 2, 1, 0, 20, tzinfo=MSK)

        # 31 янв 23:50 — прошлый месяц, 1 фев 00:10 — текущий.
        month = await repo.get_admin_stats(self.conn, admin["id"], "month", now=now)
        all_time = await repo.get_admin_stats(self.conn, admin["id"], "all_time", now=now)
        self.assertEqual(month["messages_count"], 1)
        self.assertEqual(all_time["messages_count"], 2)

    async def test_norm_counts_only_messages_not_tickets(self) -> None:
        admin = await self._create_admin(557, "NormNoMessages")
        ticket = await self._create_ticket(admin, created_msk="2026-12-21 10:00:00")
        await repo.log_admin_activity(
            self.conn, admin["id"], "take_ticket", ticket_id=ticket["id"]
        )
        now = datetime(2026, 12, 21, 18, 0, tzinfo=MSK)

        self.assertEqual(await repo.get_admin_norm_count(self.conn, admin["id"], now=now), 0)

    async def test_tickets_closed_uses_closed_at_not_created_at(self) -> None:
        now = datetime(2026, 12, 26, 12, 0, tzinfo=MSK)  # Суббота

        created_closed = await self._create_admin(560, "ClosedThisWeek")
        # Создан прошлым понедельником, закрыт в этой неделе -> считается.
        await self._create_ticket(
            created_closed,
            created_msk="2026-12-14 10:00:00",
            closed_msk="2026-12-25 18:00:00",
        )
        # Создан этой неделей, закрыт прошлой -> не считается.
        await self._create_ticket(
            created_closed,
            created_msk="2026-12-21 10:00:00",
            closed_msk="2026-12-18 18:00:00",
        )
        # Обычный случай: создан и закрыт в этой неделе.
        await self._create_ticket(
            created_closed,
            created_msk="2026-12-21 10:00:00",
            closed_msk="2026-12-25 18:00:00",
        )

        stats = await repo.get_admin_stats(
            self.conn, created_closed["id"], "week", now=now
        )
        self.assertEqual(stats["tickets_closed"], 2)

        wrong_window = await self._create_admin(561, "ClosedWrongWindow")
        await self._create_ticket(
            wrong_window,
            created_msk="2026-12-21 10:00:00",
            closed_msk="2026-12-18 18:00:00",
        )
        stats_wrong = await repo.get_admin_stats(
            self.conn, wrong_window["id"], "week", now=now
        )
        self.assertEqual(stats_wrong["tickets_closed"], 0)

    async def test_avg_first_response_is_computed_from_messages(self) -> None:
        admin = await self._create_admin(562, "AvgResponse")
        first = await self._create_ticket(admin, created_msk="2026-12-21 10:00:00")
        await self._add_admin_message(admin, first, "2026-12-21 10:30:00")  # 30 мин
        second = await self._create_ticket(admin, created_msk="2026-12-21 10:00:00")
        await self._add_admin_message(admin, second, "2026-12-21 11:30:00")  # 90 мин
        no_reply = await self._create_ticket(admin, created_msk="2026-12-21 10:00:00")
        self.assertIsNotNone(no_reply["id"])

        stats = await repo.get_admin_stats(
            self.conn,
            admin["id"],
            "week",
            now=datetime(2026, 12, 22, 12, 0, tzinfo=MSK),
        )
        self.assertAlmostEqual(stats["avg_first_response"], 60.0, places=3)

    async def test_feedback_rating_uses_closed_tickets_in_period(self) -> None:
        admin = await self._create_admin(563, "FeedbackRating")
        this_week_1 = await self._create_ticket(
            admin, created_msk="2026-12-21 10:00:00", closed_msk="2026-12-21 12:00:00"
        )
        this_week_2 = await self._create_ticket(
            admin, created_msk="2026-12-21 10:00:00", closed_msk="2026-12-21 13:00:00"
        )
        previous_week = await self._create_ticket(
            admin, created_msk="2026-12-14 10:00:00", closed_msk="2026-12-15 12:00:00"
        )
        await self._add_feedback(this_week_1, 2)
        await self._add_feedback(this_week_2, 3)
        await self._add_feedback(previous_week, 1)

        stats = await repo.get_admin_stats(
            self.conn,
            admin["id"],
            "week",
            now=datetime(2026, 12, 26, 12, 0, tzinfo=MSK),
        )
        self.assertAlmostEqual(stats["feedback_rating"], 2.5)

    async def test_all_admins_summary_uses_strict_week_and_new_metrics(self) -> None:
        now = datetime(2026, 12, 26, 12, 0, tzinfo=MSK)  # Сб
        admin = await self._create_admin(570, "SummaryWeek")
        current = await self._create_ticket(admin, created_msk="2026-12-21 10:00:00")
        await self._add_admin_message(admin, current, "2026-12-21 10:05:00")
        previous = await self._create_ticket(admin, created_msk="2026-12-14 10:00:00")
        await self._add_admin_message(admin, previous, "2026-12-14 10:05:00")

        week = {
            item["tg_user_id"]: item
            for item in await repo.get_all_admins_summary(
                self.conn, "week", now=now
            )
        }
        all_time = {
            item["tg_user_id"]: item
            for item in await repo.get_all_admins_summary(
                self.conn, "all_time", now=now
            )
        }
        self.assertEqual(week[570]["messages_count"], 1)
        self.assertEqual(all_time[570]["messages_count"], 2)
        self.assertIn("tickets_closed", week[570])
        self.assertIn("avg_first_response", week[570])
        self.assertIn("feedback_rating", week[570])
        self.assertIsInstance(week[570]["tickets_closed"], int)
        self.assertAlmostEqual(week[570]["avg_first_response"], 5.0, places=3)

    async def test_who_am_i_chart_uses_messages_count(self) -> None:
        admin = await self._create_admin(600, "WhoAmI")
        ticket = await self._create_ticket(admin, created_msk="2026-12-21 10:00:00")
        await self._add_admin_message(admin, ticket, "2026-12-21 10:05:00")
        await self._add_admin_message(admin, ticket, "2026-12-21 10:10:00")

        message = SimpleNamespace(
            from_user=SimpleNamespace(id=admin["tg_user_id"], username="whoami"),
            chat=SimpleNamespace(id=111),
            text="кто ты #WhoAmI",
            answer=AsyncMock(),
            reply=AsyncMock(),
        )
        bot = SimpleNamespace(send_photo=AsyncMock())
        with patch(
            "admin_handlers._get_chart_png",
            new=AsyncMock(return_value=b"PNG"),
        ) as chart:
            await admin_handlers.who_are_you_handler(message, bot)

        chart.assert_awaited_once()
        call = chart.await_args
        assert call is not None
        self.assertEqual(call.args[3], "messages_count")
        caption = bot.send_photo.await_args.kwargs["caption"]
        self.assertIn("Всё время:", caption)
        self.assertRegex(caption, r"Сообщений:\s+2")

    async def test_norm_summary_includes_active_admins_only(self) -> None:
        now = datetime(2026, 12, 26, 12, 0, tzinfo=MSK)
        active = await self._create_admin(580, "NormActive")
        inactive = await self._create_admin(581, "NormInactive")
        ticket = await self._create_ticket(active, created_msk="2026-12-21 10:00:00")
        await self._add_admin_message(active, ticket, "2026-12-21 10:05:00")
        inactive_ticket = await self._create_ticket(
            inactive, created_msk="2026-12-21 10:00:00"
        )
        await self._add_admin_message(inactive, inactive_ticket, "2026-12-21 10:05:00")
        await repo.set_admin_active(self.conn, inactive["id"], False)

        summary = await repo.get_all_admins_norm_summary(self.conn, now=now)
        ids = {item["tg_user_id"] for item in summary}
        self.assertIn(580, ids)
        self.assertNotIn(581, ids)
        active_item = next(item for item in summary if item["tg_user_id"] == 580)
        self.assertEqual(active_item["messages_count"], 1)


if __name__ == "__main__":
    unittest.main()