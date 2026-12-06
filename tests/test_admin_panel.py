"""Тесты панели администратора, /whois и генерации графиков."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111,222")

import database  # noqa: E402
import repositories as repo  # noqa: E402
from admin_handlers import _WHOIS_LAST_CALL, _check_whois_rate_limit, _get_chart_png, format_stats_text, parse_who_am_i, parse_who_are_you  # noqa: E402
from chart_style import BACKGROUND, BAR_COLORS, BAR_WIDTH, CHART_CACHE_VERSION, generate_chart_png  # noqa: E402
from middleware import IsAdminCommandAllowed  # noqa: E402


class TestWhoisHelpers(unittest.TestCase):
    def test_stats_text_triggers(self) -> None:
        self.assertTrue(parse_who_am_i(SimpleNamespace(text="кто я")))
        self.assertTrue(parse_who_am_i(SimpleNamespace(text="Кто я")))
        self.assertFalse(parse_who_am_i(SimpleNamespace(text="кто я лишний")))
        self.assertFalse(parse_who_am_i(SimpleNamespace(text="кто ты")))
        self.assertEqual(parse_who_are_you(SimpleNamespace(text="кто ты")), (True, None))
        self.assertEqual(parse_who_are_you(SimpleNamespace(text="кто ты @Soul")), (True, "@Soul"))
        self.assertEqual(parse_who_are_you(SimpleNamespace(text="Кто ты #Призрак")), (True, "#Призрак"))
        self.assertEqual(parse_who_are_you(SimpleNamespace(text="/whois @Soul")), (False, None))
        self.assertEqual(parse_who_are_you(SimpleNamespace(text="hello")), (False, None))
        self.assertEqual(parse_who_are_you(SimpleNamespace(text=None)), (False, None))

    def test_whois_rate_limit(self) -> None:
        _WHOIS_LAST_CALL.clear()
        self.assertTrue(_check_whois_rate_limit(42, now=100.0))
        self.assertFalse(_check_whois_rate_limit(42, now=110.0))
        self.assertTrue(_check_whois_rate_limit(42, now=116.0))
        self.assertTrue(_check_whois_rate_limit(43, now=110.0))

    def test_format_stats_text_breakdown(self) -> None:
        text = format_stats_text(
            {
                "day": {"messages": 1, "tickets_taken": 1},
                "week": {"messages": 2, "tickets_taken": 1},
                "month": {"messages": 5, "tickets_taken": 1},
                "all_time": {"messages": 5, "tickets_taken": 1},
            }
        )
        self.assertNotIn("Действий", text)
        self.assertIn("За день:", text)
        self.assertIn("За неделю:", text)
        self.assertIn("За месяц:", text)
        self.assertIn("Всё время:", text)
        self.assertIn("Сообщений:   5 | Тикетов:   1", text)


class TestChartGeneration(unittest.TestCase):
    def test_generate_chart_png(self) -> None:
        data = {
            "labels": ["01.12", "02.12"],
            "values": [1, 3],
            "metric": "actions_count",
            "period": "month",
            "palette": {"bg": "#1a2f2f", "bars": ["#ff6b6b", "#ffd93d"]},
        }
        png = generate_chart_png(data, title="Активность")
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(BACKGROUND, "#1a2f2f")
        self.assertEqual(BAR_COLORS, ["#9ccc65", "#dce775", "#fff176"])
        self.assertEqual(BAR_WIDTH, 0.6)

        single = generate_chart_png(
            {
                "labels": ["06.12"],
                "values": [5],
                "metric": "actions_count",
                "period": "month",
                "palette": {"bg": "#1a2f2f", "bars": ["#ff6b6b", "#ffd93d"]},
            },
            title="Активность",
        )
        self.assertTrue(single.startswith(b"\x89PNG"))


class TestAdminPanelRepository(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_admin_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_get_admin_by_telegram_username_case_insensitive(self) -> None:
        await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="Soul", role="admin", telegram_username="@SupportUser"
        )
        found = await repo.get_admin_by_telegram_username(self.conn, "supportuser")
        self.assertIsNotNone(found)
        self.assertEqual(found["tg_user_id"], 555)
        found2 = await repo.get_admin_by_telegram_username(self.conn, "@SUPPORTUSER")
        self.assertIsNotNone(found2)

    async def test_assigned_tickets_pagination_and_sorting(self) -> None:
        support = await repo.get_category_by_slug(self.conn, "support")
        admin = await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="Worker", role="admin"
        )
        await repo.insert_admin_categories(self.conn, admin["id"], [support["id"]])
        user = await repo.ensure_user(self.conn, 111)

        tickets = []
        for _ in range(6):
            ticket = await repo.create_ticket(
                self.conn, user_id=user["id"], category_id=support["id"]
            )
            await repo.assign_ticket(self.conn, ticket["id"], admin["id"])
            tickets.append(ticket)
        closed_ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        await repo.assign_ticket(self.conn, closed_ticket["id"], admin["id"])
        await repo.close_ticket(self.conn, closed_ticket["id"])

        self.assertEqual(await repo.count_assigned_tickets(self.conn, admin["id"]), 7)
        page1 = await repo.list_assigned_tickets(self.conn, admin["id"], limit=5, offset=0)
        page2 = await repo.list_assigned_tickets(self.conn, admin["id"], limit=5, offset=5)
        self.assertEqual(len(page1), 5)
        self.assertEqual(len(page2), 2)
        self.assertTrue(all(row["status"] == "in_progress" for row in page1))
        self.assertEqual(page2[-1]["status"], "closed")

    async def test_admin_stats_breakdown_windows(self) -> None:
        from datetime import datetime, timedelta, timezone

        admin = await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="BreakdownTag", role="admin"
        )
        support = await repo.get_category_by_slug(self.conn, "support")
        user = await repo.ensure_user(self.conn, 111)
        ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        recent = (now - timedelta(hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        old = (now - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")

        await repo.log_admin_activity(self.conn, admin["id"], "take_ticket", ticket_id=ticket["id"])
        await repo.insert_message(
            self.conn,
            ticket_id=ticket["id"],
            sender_type="admin",
            sender_admin_id=admin["id"],
            sender_tag_snapshot="BreakdownTag",
            tg_chat_id=111,
            tg_message_id=9101,
            kind="text",
            text="сегодня",
        )
        await repo.log_admin_activity(
            self.conn, admin["id"], "reply", ticket_id=ticket["id"], created_at=recent
        )
        await repo.log_admin_activity(
            self.conn, admin["id"], "take_ticket", ticket_id=ticket["id"], created_at=old
        )
        for created_at, tg_message_id in ((recent, 9102), (old, 9103)):
            await self.conn.execute(
                """
                INSERT INTO messages (
                    ticket_id, sender_type, sender_admin_id, sender_tag_snapshot,
                    tg_chat_id, tg_message_id, kind, text, created_at
                ) VALUES (?, 'admin', ?, ?, 111, ?, 'text', 'старое', ?)
                """,
                (ticket["id"], admin["id"], "BreakdownTag", tg_message_id, created_at),
            )
        await self.conn.commit()

        breakdown = await repo.get_admin_stats_breakdown(self.conn, admin["id"])
        self.assertEqual(set(breakdown), {"day", "week", "month", "all_time"})
        self.assertEqual(breakdown["day"], {"messages": 2, "tickets_taken": 1})
        self.assertEqual(breakdown["week"], {"messages": 2, "tickets_taken": 1})
        self.assertEqual(breakdown["month"], {"messages": 2, "tickets_taken": 1})
        self.assertEqual(breakdown["all_time"], {"messages": 3, "tickets_taken": 1})

    async def test_is_admin_command_allowed_filter(self) -> None:
        await repo.create_admin(self.conn, tg_user_id=555, display_tag="OwnerX", role="owner")
        await repo.create_admin(self.conn, tg_user_id=666, display_tag="CoX", role="co_owner")
        await repo.create_admin(self.conn, tg_user_id=777, display_tag="AdminX", role="admin")
        inactive = await repo.create_admin(
            self.conn, tg_user_id=888, display_tag="InactiveOwner", role="owner"
        )
        await repo.set_admin_active(self.conn, inactive["id"], False)

        admin_filter = IsAdminCommandAllowed()

        def msg(uid: int | None) -> SimpleNamespace:
            return SimpleNamespace(from_user=SimpleNamespace(id=uid) if uid is not None else None)

        self.assertTrue(await admin_filter(msg(555)))
        self.assertTrue(await admin_filter(msg(666)))
        self.assertTrue(await admin_filter(msg(777)))
        self.assertFalse(await admin_filter(msg(888)))
        self.assertFalse(await admin_filter(msg(999)))
        self.assertFalse(await admin_filter(msg(None)))

    async def test_chart_cache_roundtrip(self) -> None:
        admin = await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="ChartAdmin", role="admin"
        )
        cache_dir = Path(self.tmpdir) / "charts_cache"
        png1 = await _get_chart_png(self.conn, admin["id"], "all_time", "actions_count", cache_dir=cache_dir)
        self.assertTrue(png1.startswith(b"\x89PNG"))
        metric_hash = hashlib.sha1("actions_count".encode()).hexdigest()[:8]
        cache_file = cache_dir / f"{admin['id']}_all_time_{metric_hash}_{CHART_CACHE_VERSION}.png"
        self.assertTrue(cache_file.exists())
        mtime_before = cache_file.stat().st_mtime
        png2 = await _get_chart_png(self.conn, admin["id"], "all_time", "actions_count", cache_dir=cache_dir)
        self.assertEqual(png1, png2)
        self.assertEqual(cache_file.stat().st_mtime, mtime_before)


if __name__ == "__main__":
    unittest.main()
