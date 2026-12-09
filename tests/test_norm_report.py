"""Тесты еженедельного отчёта по норме сообщений.

Покрывают: расчёт процентов и границ групп, форматирование, идемпотентность
по флагу в БД, ручной /team_norm, /my_norm и неизменность старых
команд /owner_stats (интеграция через Dispatcher).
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
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

import admin_handlers  # noqa: E402
import database  # noqa: E402
import main  # noqa: E402
import norm_report  # noqa: E402
import owner_handlers  # noqa: E402
import repositories as repo  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    Message,
    Update,
    User,
)
from norm_report import (  # noqa: E402
    NORM_STATE_KEY,
    build_my_norm,
    build_norm_report,
    bucket_for_percent,
    progress_bar,
    progress_percent,
    run_weekly_norm_report,
)


class RecordingSession(BaseSession):
    """Записывает исходящие SendMessage/EditMessageText без сети."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[object] = []
        self.edited: list[object] = []
        self._next_id = 5000

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        if name == "SendMessage":
            self.sent.append(method)
            self._next_id += 1
            return SimpleNamespace(message_id=self._next_id)
        if name == "EditMessageText":
            self.edited.append(method)
            self._next_id += 1
            return SimpleNamespace(message_id=self._next_id)
        return True

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError
        yield  # pragma: no cover

    async def close(self) -> None:
        pass


class FakeMessage:
    def __init__(self, text: str, user_id: int) -> None:
        self.text = text
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(id=user_id)
        self.answer_text: str | None = None

    async def answer(self, text, **kwargs):
        self.answer_text = text


def make_summary() -> list[dict]:
    return [
        {
            "admin_id": 1,
            "tg_user_id": 211,
            "display_tag": "Alpha",
            "role": "admin",
            "messages_count": 245,
            "actions_count": 10,
            "tickets_taken": 3,
        },
        {
            "admin_id": 2,
            "tg_user_id": 225,
            "display_tag": "Beta",
            "role": "admin",
            "messages_count": 175,
            "actions_count": 4,
            "tickets_taken": 0,
        },
        {
            "admin_id": 3,
            "tg_user_id": 233,
            "display_tag": "Mrak",
            "role": "admin",
            "messages_count": 90,
            "actions_count": 2,
            "tickets_taken": 0,
        },
    ]


class TestNormMath(unittest.TestCase):
    def test_progress_percent_floor(self) -> None:
        self.assertEqual(progress_percent(0, 200), 0)
        self.assertEqual(progress_percent(99, 200), 49)
        self.assertEqual(progress_percent(160, 200), 80)
        self.assertEqual(progress_percent(175, 200), 87)  # 87.5 -> 87 (как в примере)
        self.assertEqual(progress_percent(200, 200), 100)
        self.assertEqual(progress_percent(245, 200), 122)  # 122.5 -> 122
        self.assertEqual(progress_percent(500, 200), 250)

    def test_progress_percent_zero_norm_does_not_divide_by_zero(self) -> None:
        self.assertEqual(progress_percent(100, 0), 0)
        self.assertEqual(progress_percent(100, -5), 0)
        self.assertEqual(progress_percent(0, 0), 0)

    def test_bucket_boundaries(self) -> None:
        self.assertEqual(bucket_for_percent(0), "red")
        self.assertEqual(bucket_for_percent(79), "red")
        self.assertEqual(bucket_for_percent(80), "yellow")
        self.assertEqual(bucket_for_percent(100), "yellow")
        self.assertEqual(bucket_for_percent(101), "green")

    def test_progress_bar(self) -> None:
        self.assertEqual(progress_bar(0), "░" * 10)
        self.assertEqual(progress_bar(45), "████" + "░" * 6)
        self.assertEqual(progress_bar(80), "████████" + "░" * 2)
        self.assertEqual(progress_bar(100), "█" * 10)
        self.assertEqual(progress_bar(122), "█" * 10)


class TestReportFormat(unittest.TestCase):
    def test_groups_and_percentages(self) -> None:
        text = build_norm_report(make_summary(), 200, week_number=51)
        self.assertTrue(
            text.startswith(
                "📊 Еженедельный отчет по нормам (Неделя 51)\n"
                "Норма: 200 сообщений\n"
            )
        )
        self.assertIn(
            "🟢 Выполнили норму: @Alpha — 245 (122%) | 3 тикета", text
        )
        self.assertIn("🟡 В процессе: @Beta — 175 (87%) | 0 тикетов", text)
        self.assertIn("🔴 Отстают: @Mrak — 90 (45%) | 0 тикетов", text)
        self.assertIn(
            "ℹ️ Владелец, примите решение о мерах воздействия самостоятельно.", text
        )
        self.assertLess(text.index("🟢"), text.index("🟡"))
        self.assertLess(text.index("🟡"), text.index("🔴"))

    def test_group_header_followed_by_all_members(self) -> None:
        summary = make_summary() + [
            {
                "admin_id": 4,
                "tg_user_id": 244,
                "display_tag": "Delta",
                "role": "admin",
                "messages_count": 300,
                "actions_count": 0,
                "tickets_taken": 0,
            }
        ]
        text = build_norm_report(summary, 200, week_number=1)
        green_line = next(line for line in text.splitlines() if line.startswith("🟢"))
        self.assertIn("@Alpha — 245 (122%)", green_line)
        self.assertIn("@Delta — 300 (150%)", green_line)
        self.assertLess(green_line.index("Delta"), green_line.index("Alpha"))

    def test_ticket_plurals(self) -> None:
        def one(tickets: int) -> str:
            summary = [
                {
                    "admin_id": 1,
                    "tg_user_id": 211,
                    "display_tag": "A",
                    "role": "admin",
                    "messages_count": 200,
                    "actions_count": 0,
                    "tickets_taken": tickets,
                }
            ]
            return build_norm_report(summary, 200, week_number=1)

        self.assertIn("1 тикет", one(1))
        self.assertIn("2 тикета", one(2))
        self.assertIn("5 тикетов", one(5))
        self.assertIn("21 тикет", one(21))
        self.assertIn("22 тикета", one(22))
        self.assertIn("12 тикетов", one(12))

    def test_empty_summary(self) -> None:
        text = build_norm_report([], 200, week_number=3)
        self.assertIn("Администраторы не найдены.", text)
        self.assertNotIn("🟢", text)
        self.assertNotIn("🟡", text)
        self.assertNotIn("🔴", text)

    def test_zero_norm_does_not_crash(self) -> None:
        text = build_norm_report(make_summary(), 0, week_number=3)
        self.assertIn("(0%)", text)
        self.assertIn("🔴 Отстают", text)

    def test_my_norm_progress(self) -> None:
        text = build_my_norm(
            {"messages_count": 90}, "Alpha", 200, week_number=7
        )
        self.assertIn("Моя норма", text)
        self.assertIn("45%", text)
        self.assertIn("████░░░░░░", text)
        self.assertIn("Осталось: 110 сообщений", text)
        self.assertIn("🔴 Отстают", text)

    def test_my_norm_yellow(self) -> None:
        text = build_my_norm({"messages_count": 175}, "Alpha", 200, week_number=7)
        self.assertIn("87%", text)
        self.assertIn("Осталось: 25 сообщений", text)
        self.assertIn("🟡 В процессе", text)

    def test_my_norm_over_norm(self) -> None:
        text = build_my_norm({"messages_count": 250}, "Alpha", 200, week_number=7)
        self.assertIn("125%", text)
        self.assertIn("Превышение на 50 сообщений", text)
        self.assertIn("🟢 Выполнили норму", text)

    def test_my_norm_zero_norm(self) -> None:
        text = build_my_norm({"messages_count": 50}, "Alpha", 0, week_number=7)
        self.assertIn("0%", text)
        self.assertIn("🔴 Отстают", text)


class NormDbTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_norm_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        await repo.ensure_owner_admin(self.conn, 111, "TestOwner")
        self.support = await repo.get_category_by_slug(self.conn, "support")
        self.user = await repo.ensure_user(self.conn, 311)
        self._tg_message = 900000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _insert_messages(
        self, admin: dict, count: int, ticket_id: int, minutes_ago: int = 0
    ) -> None:
        moment = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            minutes=minutes_ago
        )
        created_at = moment.strftime("%Y-%m-%d %H:%M:%S")
        base = self._tg_message
        self._tg_message += count
        await self.conn.executemany(
            """
            INSERT INTO messages (
                ticket_id, sender_type, sender_admin_id, sender_tag_snapshot,
                tg_chat_id, tg_message_id, kind, text, created_at
            ) VALUES (?, 'admin', ?, 'Tag', 311, ?, 'text', 'x', ?)
            """,
            [
                (ticket_id, admin["id"], base + index, created_at)
                for index in range(count)
            ],
        )

    async def add_admin(
        self,
        tg_user_id: int,
        tag: str,
        messages: int,
        tickets: int = 0,
    ) -> dict:
        admin = await repo.create_admin(
            self.conn, tg_user_id=tg_user_id, display_tag=tag, role="admin"
        )
        if messages or tickets:
            for ticket_index in range(max(1, tickets)):
                ticket = await repo.create_ticket(
                    self.conn, user_id=self.user["id"], category_id=self.support["id"]
                )
                if ticket_index == 0:
                    await self._insert_messages(admin, messages, ticket["id"])
                if ticket_index < tickets:
                    await repo.log_admin_activity(
                        self.conn,
                        admin["id"],
                        "take_ticket",
                        ticket_id=ticket["id"],
                    )
        await self.conn.commit()
        return admin


class TestAutoReport(NormDbTestBase):
    async def test_auto_report_groups_once_and_sets_flag(self) -> None:
        await self.add_admin(211, "Alpha", 245, tickets=3)
        await self.add_admin(225, "Beta", 175)
        await self.add_admin(233, "Mrak", 90)
        await self.add_admin(244, "Delta", 0)

        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        self.assertTrue(
            await run_weekly_norm_report(bot, conn=self.conn, norm=200)
        )
        self.assertEqual(len(session.sent), 1)
        text = session.sent[0].text  # type: ignore[attr-defined]
        week = datetime.now(norm_report.REPORT_TZ).isocalendar().week
        self.assertIn(f"(Неделя {week})", text)
        self.assertIn("🟢 Выполнили норму: @Alpha — 245 (122%) | 3 тикета", text)
        self.assertIn("🟡 В процессе: @Beta — 175 (87%) | 0 тикетов", text)
        self.assertIn(
            "🔴 Отстают: @Mrak — 90 (45%) | 0 тикетов; "
            "@Владелец — 0 (0%) | 0 тикетов; "
            "@Delta — 0 (0%) | 0 тикетов",
            text,
        )
        self.assertLess(text.index("🟢"), text.index("🟡"))
        self.assertLess(text.index("🟡"), text.index("🔴"))

        expected_flag = norm_report._iso_week_key(
            datetime.now(norm_report.REPORT_TZ)
        )
        self.assertEqual(
            await repo.get_bot_state(self.conn, NORM_STATE_KEY), expected_flag
        )

        # Повторный запуск в ту же неделю не дублирует рассылку.
        self.assertFalse(
            await run_weekly_norm_report(bot, conn=self.conn, norm=200)
        )
        self.assertEqual(len(session.sent), 1)

    async def test_manual_force_ignores_flag_and_does_not_set_it(self) -> None:
        await self.add_admin(211, "Alpha", 245)
        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)

        self.assertTrue(
            await run_weekly_norm_report(bot, conn=self.conn, norm=200, force=True)
        )
        self.assertEqual(len(session.sent), 1)
        self.assertIsNone(await repo.get_bot_state(self.conn, NORM_STATE_KEY))

        # Ручной отчёт не блокирует автоматический: флаг не ставился.
        self.assertTrue(
            await run_weekly_norm_report(bot, conn=self.conn, norm=200)
        )
        self.assertEqual(len(session.sent), 2)
        self.assertIsNotNone(await repo.get_bot_state(self.conn, NORM_STATE_KEY))

    async def test_auto_report_uses_all_db_owners_not_env_fallback(self) -> None:
        await self.add_admin(211, "Alpha", 10)
        # Второй владелец-совладелец есть в БД, но нет в OWNER_IDS из env.
        await repo.create_admin(
            self.conn,
            tg_user_id=333,
            display_tag="SecondOwner",
            role="co_owner",
        )
        await self.conn.commit()

        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        self.assertTrue(await run_weekly_norm_report(bot, conn=self.conn, norm=200))

        self.assertEqual(len(session.sent), 2)
        self.assertEqual(
            {sent.chat_id for sent in session.sent}, {111, 333}
        )

    async def test_auto_report_uses_settings_norm_when_not_passed(self) -> None:
        await self.add_admin(211, "Alpha", 245)
        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        with patch.object(norm_report.settings, "admin_weekly_message_norm", 200):
            self.assertTrue(await run_weekly_norm_report(bot, conn=self.conn))
        self.assertIn("Норма: 200 сообщений", session.sent[0].text)  # type: ignore[attr-defined]


class TestHandlers(NormDbTestBase):
    async def test_my_norm_shows_weekly_progress(self) -> None:
        await self.add_admin(211, "Alpha", 90)
        message = FakeMessage("/my_norm", 211)
        await admin_handlers.cmd_my_norm(message)
        text = message.answer_text or ""
        self.assertIn("Моя норма", text)
        self.assertIn("45%", text)
        self.assertIn("████░░░░░░", text)
        self.assertIn("Осталось: 110 сообщений", text)
        self.assertIn("🔴 Отстают", text)

    async def test_my_norm_denied_for_non_admin(self) -> None:
        message = FakeMessage("/my_norm", 999)
        await admin_handlers.cmd_my_norm(message)
        self.assertIn("Access denied", message.answer_text or "")

    async def test_team_norm_sends_report_to_owner(self) -> None:
        await self.add_admin(211, "Alpha", 245)
        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        message = FakeMessage("/team_norm", 111)
        await owner_handlers.cmd_team_norm(message, bot)
        self.assertEqual(len(session.sent), 1)
        self.assertIn("Еженедельный отчет по нормам", session.sent[0].text)  # type: ignore[attr-defined]
        # Ручной вызов не должен блокировать авто-отчёт.
        self.assertIsNone(await repo.get_bot_state(self.conn, NORM_STATE_KEY))


class TestDispatcherIntegration(NormDbTestBase):
    async def test_old_owner_stats_is_unchanged(self) -> None:
        await self.add_admin(211, "Alpha", 5)
        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        dispatcher = main.build_dispatcher()
        owner = User(id=111, is_bot=False, first_name="Owner")

        await dispatcher.feed_update(
            bot,
            Update(
                update_id=1,
                message=Message(
                    message_id=1,
                    date=datetime.now(),
                    chat=Chat(id=111, type="private"),
                    from_user=owner,
                    text="/owner_stats",
                ),
            ),
        )
        self.assertEqual(len(session.sent), 1)
        menu = session.sent[0]
        self.assertIn("Выберите период", menu.text)

        menu_message = Message(
            message_id=2,
            date=datetime.now(),
            chat=Chat(id=111, type="private"),
            from_user=owner,
            text=menu.text,
            reply_markup=menu.reply_markup,
        )
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=2,
                callback_query=CallbackQuery(
                    id="cb-old-stats",
                    from_user=owner,
                    chat_instance="111",
                    data="owner_stats_period:week",
                    message=menu_message,
                ),
            ),
        )
        self.assertTrue(session.edited)
        report = session.edited[-1].text  # type: ignore[attr-defined]
        self.assertIn("📊 Статистика команды за неделю", report)
        self.assertNotIn("Еженедельный отчет по нормам", report)

    async def test_team_norm_requires_owner_role(self) -> None:
        owner_filter = owner_handlers.IsOwnerFilter()
        self.assertFalse(
            await owner_filter(FakeMessage("/team_norm", 211))
        )
        self.assertTrue(
            await owner_filter(FakeMessage("/team_norm", 111))
        )


class TestScheduling(unittest.TestCase):
    def test_next_run_is_upcoming_sunday_2000(self) -> None:
        # 2026-12-07 — понедельник.
        now = datetime(2026, 12, 7, 12, 0, tzinfo=main.REPORT_TZ)
        nxt = main.next_weekly_report_run(now)
        self.assertEqual((nxt.weekday(), nxt.hour, nxt.minute), (6, 20, 0))
        self.assertEqual(nxt.date(), datetime(2026, 12, 13).date())

    def test_sunday_before_2000_runs_today(self) -> None:
        now = datetime(2026, 12, 13, 19, 0, tzinfo=main.REPORT_TZ)
        nxt = main.next_weekly_report_run(now)
        self.assertEqual((nxt.weekday(), nxt.hour), (6, 20))
        self.assertEqual(nxt.date(), datetime(2026, 12, 13).date())

    def test_sunday_after_2000_waits_a_week(self) -> None:
        now = datetime(2026, 12, 13, 20, 0, tzinfo=main.REPORT_TZ)
        nxt = main.next_weekly_report_run(now)
        self.assertEqual(nxt.date(), datetime(2026, 12, 20).date())
        self.assertEqual((nxt.hour, nxt.minute), (20, 0))


if __name__ == "__main__":
    unittest.main()