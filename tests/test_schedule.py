"""Тесты time-based routing: расписание админов, выбор админа и команды.

Покрывает:
- парсинг/сериализацию расписания и границы интервалов;
- Приоритет 1 (расписание) vs Приоритет 2 (без расписания);
- исключения DND / отпуска / мута / отдыха / лимита активных тикетов;
- автоназначение нового тикета и запись в logs/routing.log;
- команды /set_schedule и /clear_schedule в ЛС.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

import aiosqlite  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    Message,
    Update,
    User,
)

import database  # noqa: E402
import repositories as repo  # noqa: E402
import schedule_routing as sr  # noqa: E402
from main import build_dispatcher  # noqa: E402
from schedule_routing import (  # noqa: E402
    MAX_INTERVALS_PER_DAY,
    ScheduleError,
    format_schedule,
    format_schedule_human,
    parse_interval,
    parse_intervals_text,
    parse_schedule,
    schedule_contains,
    select_ticket_admin,
)

ADMIN_MON = 333
ADMIN_TUE = 444
ADMIN_NONE = 555
ADMIN_VACATION = 666
USER = 999
GROUP = -1001234567890


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 3000

    async def make_request(
        self, bot_instance: object, method: object, timeout: float = 5, **kwargs: object
    ) -> object:
        self.calls.append(method)
        if method.__class__.__name__ == "SendMessage":
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(
        self,
        bot_instance: object,
        method: object,
        timeout: float = 5,
        chunk_size: int = 1024,
        **kwargs: object,
    ) -> None:
        return None

    async def close(self) -> None:
        pass

    def sends_to(self, chat_id: int) -> list[object]:
        return [
            m
            for m in self.calls
            if m.__class__.__name__ == "SendMessage"
            and getattr(m, "chat_id", None) == chat_id
        ]


def _msk(*args: object) -> datetime:
    """Собрать локальный московский datetime (без tz, как в примерах)."""
    return datetime(*args, tzinfo=timezone(timedelta(hours=3)))


def _utc_naive(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


class ScheduleParsingTests(unittest.TestCase):
    def test_parse_intervals_text_multiple_and_merge(self) -> None:
        intervals = parse_intervals_text("18:00-22:00, 10:00-14:00")
        self.assertEqual(
            intervals,
            [
                (datetime.strptime("10:00", "%H:%M").time(), datetime.strptime("14:00", "%H:%M").time()),
                (datetime.strptime("18:00", "%H:%M").time(), datetime.strptime("22:00", "%H:%M").time()),
            ],
        )
        self.assertEqual(
            parse_intervals_text("18:00-20:00 20:00-22:00"),
            [(datetime.strptime("18:00", "%H:%M").time(), datetime.strptime("22:00", "%H:%M").time())],
        )

    def test_parse_interval_rejects_invalid_ranges(self) -> None:
        for start, end in (("22:00", "18:00"), ("22:00", "22:00"), ("24:00", "23:00")):
            with self.subTest(start=start, end=end):
                with self.assertRaises(ScheduleError):
                    parse_interval(start, end)

    def test_parse_schedule_accepts_int_and_string_intervals(self) -> None:
        parsed = parse_schedule('{"mon": [[18, 22], ["10:00", "14:00"]]}')
        self.assertIsNotNone(parsed)
        self.assertEqual(
            parsed["mon"],
            [
                (datetime.strptime("10:00", "%H:%M").time(), datetime.strptime("14:00", "%H:%M").time()),
                (datetime.strptime("18:00", "%H:%M").time(), datetime.strptime("22:00", "%H:%M").time()),
            ],
        )
        self.assertIsNone(parse_schedule(None))
        self.assertIsNone(parse_schedule("{}"))
        self.assertIsNone(parse_schedule('{"mon": []}'))

    def test_format_schedule_roundtrip(self) -> None:
        payload = {
            "mon": [
                (datetime.strptime("18:00", "%H:%M").time(), datetime.strptime("22:00", "%H:%M").time()),
                (datetime.strptime("10:00", "%H:%M").time(), datetime.strptime("14:00", "%H:%M").time()),
            ],
            "sun": [],
        }
        text = format_schedule(payload)
        self.assertIsNotNone(text)
        self.assertEqual(parse_schedule(text), {
            "mon": [
                (datetime.strptime("10:00", "%H:%M").time(), datetime.strptime("14:00", "%H:%M").time()),
                (datetime.strptime("18:00", "%H:%M").time(), datetime.strptime("22:00", "%H:%M").time()),
            ]
        })
        self.assertIsNone(format_schedule({"mon": []}))

    def test_schedule_contains_boundaries_and_none(self) -> None:
        schedule = {
            "mon": [
                (datetime.strptime("18:00", "%H:%M").time(), datetime.strptime("22:00", "%H:%M").time())
            ]
        }
        self.assertTrue(schedule_contains(schedule, _msk(2026, 12, 14, 18, 0)))
        self.assertTrue(schedule_contains(schedule, _msk(2026, 12, 14, 21, 59)))
        self.assertFalse(schedule_contains(schedule, _msk(2026, 12, 14, 22, 0)))
        self.assertFalse(schedule_contains(schedule, _msk(2026, 12, 15, 18, 0)))
        self.assertTrue(schedule_contains(None, _msk(2026, 12, 14, 3, 0)))

    def test_format_schedule_human(self) -> None:
        text = format_schedule_human(
            {
                "mon": [
                    (datetime.strptime("18:00", "%H:%M").time(), datetime.strptime("22:00", "%H:%M").time())
                ]
            }
        )
        self.assertIn("Пн: 18:00-22:00", text)
        self.assertIn("не задано", format_schedule_human(None))

    def test_parse_intervals_text_spaces_around_dash(self) -> None:
        self.assertEqual(
            parse_intervals_text("18:00 - 22:00"),
            [(datetime.strptime("18:00", "%H:%M").time(), datetime.strptime("22:00", "%H:%M").time())],
        )

    def test_parse_intervals_text_rejects_too_many_intervals(self) -> None:
        text = ", ".join(f"{9 + index}:00-{10 + index}:00" for index in range(6))
        with self.assertRaises(ScheduleError):
            parse_intervals_text(text)


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_schedule_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        # Убираем universal-админов из сида, иначе они всегда доступны и мешают тесту.
        await self.conn.execute(
            "DELETE FROM admin_categories WHERE category_id IN "
            "(SELECT id FROM categories WHERE slug = 'universal')"
        )
        await self.conn.commit()

        # Отдельная категория, чтобы не тянуть universal-админов из сида.
        self.support = await repo.create_category(
            self.conn, name="Тест расписания", slug="sched_test"
        )
        self.mon = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_MON, display_tag="Mon", role="admin"
        )
        self.tue = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TUE, display_tag="Tue", role="admin"
        )
        self.none = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_NONE, display_tag="None", role="admin"
        )
        self.vacation = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_VACATION, display_tag="Vac", role="admin"
        )

        for admin in (self.mon, self.tue, self.none, self.vacation):
            await repo.add_admin_category(self.conn, int(admin["id"]), int(self.support["id"]))

        await repo.set_admin_work_schedule(
            self.conn,
            int(self.mon["id"]),
            format_schedule(
                {
                    "mon": [
                        (
                            datetime.strptime("18:00", "%H:%M").time(),
                            datetime.strptime("22:00", "%H:%M").time(),
                        )
                    ]
                }
            ),
        )
        await repo.set_admin_work_schedule(
            self.conn,
            int(self.tue["id"]),
            format_schedule(
                {
                    "tue": [
                        (
                            datetime.strptime("10:00", "%H:%M").time(),
                            datetime.strptime("14:00", "%H:%M").time(),
                        )
                    ]
                }
            ),
        )
        # у self.none расписания нет (NULL)

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _create_ticket(self) -> object:
        user = await repo.ensure_user(self.conn, USER)
        return await repo.create_ticket(
            self.conn, user_id=int(user["id"]), category_id=int(self.support["id"])
        )

    async def _assign_to(self, admin: object, count: int = 1) -> None:
        for _ in range(count):
            ticket = await self._create_ticket()
            updated = await repo.assign_ticket(self.conn, int(ticket["id"]), int(admin["id"]))
            self.assertIsNotNone(updated)

    async def test_schedule_match_priority_over_no_schedule(self) -> None:
        now = _msk(2026, 12, 14, 19, 0)  # Пн 19:00
        choice = await select_ticket_admin(self.conn, int(self.support["id"]), now=now)
        self.assertIsNotNone(choice)
        self.assertEqual(int(choice.admin["id"]), int(self.mon["id"]))  # type: ignore[arg-type]
        self.assertEqual(choice.reason, "schedule_match")

    async def test_timezone_accepts_utc_and_naive_msk(self) -> None:
        utc_now = _msk(2026, 12, 14, 19, 0).astimezone(timezone.utc)
        choice = await select_ticket_admin(
            self.conn, int(self.support["id"]), now=utc_now
        )
        self.assertEqual(int(choice.admin["id"]), int(self.mon["id"]))  # type: ignore[arg-type]

        naive_now = datetime(2026, 12, 14, 19, 0)
        choice = await select_ticket_admin(
            self.conn, int(self.support["id"]), now=naive_now
        )
        self.assertEqual(int(choice.admin["id"]), int(self.mon["id"]))  # type: ignore[arg-type]

    async def test_fallback_to_admin_without_schedule(self) -> None:
        now = _msk(2026, 12, 14, 12, 0)  # Пн 12:00, у Mon и Tue вне смен
        choice = await select_ticket_admin(self.conn, int(self.support["id"]), now=now)
        self.assertIsNotNone(choice)
        self.assertEqual(int(choice.admin["id"]), int(self.none["id"]))  # type: ignore[arg-type]
        self.assertEqual(choice.reason, "no_schedule")

    async def test_none_when_no_schedule_match_and_no_always_available(self) -> None:
        await repo.set_admin_work_schedule(
            self.conn, int(self.none["id"]), None
        )
        # Убираем always-available и админа без смены, чтобы остались только Mon/Tue.
        await repo.delete_admin_by_id(self.conn, int(self.none["id"]))
        await repo.delete_admin_by_id(self.conn, int(self.vacation["id"]))
        now = _msk(2026, 12, 14, 12, 0)
        choice = await select_ticket_admin(self.conn, int(self.support["id"]), now=now)
        self.assertIsNone(choice)

    async def test_dnd_admin_excluded(self) -> None:
        await repo.set_dnd_mode(
            self.conn,
            int(self.mon["id"]),
            _utc_naive(_msk(2026, 12, 14, 19, 0)) + timedelta(hours=2),
        )
        now = _msk(2026, 12, 14, 19, 0)
        choice = await select_ticket_admin(self.conn, int(self.support["id"]), now=now)
        self.assertIsNotNone(choice)
        self.assertEqual(int(choice.admin["id"]), int(self.none["id"]))  # type: ignore[arg-type]
        self.assertEqual(choice.reason, "no_schedule")

    async def test_vacation_admin_excluded(self) -> None:
        await self.conn.execute(
            "UPDATE admins SET is_on_vacation = 1 WHERE id = ?", (int(self.vacation["id"]),)
        )
        await self.conn.commit()
        now = _msk(2026, 12, 14, 19, 0)
        choice = await select_ticket_admin(self.conn, int(self.support["id"]), now=now)
        self.assertIsNotNone(choice)
        self.assertEqual(int(choice.admin["id"]), int(self.mon["id"]))  # type: ignore[arg-type]

    async def test_active_limit_skips_admin(self) -> None:
        await self._assign_to(self.mon, count=2)
        now = _msk(2026, 12, 14, 19, 0)
        choice = await select_ticket_admin(
            self.conn, int(self.support["id"]), now=now, max_active_per_admin=2
        )
        self.assertIsNotNone(choice)
        self.assertEqual(int(choice.admin["id"]), int(self.none["id"]))  # type: ignore[arg-type]

    async def test_rest_registry_admin_excluded(self) -> None:
        await self.conn.execute(
            """
            INSERT INTO rest_registry
                (admin_id, admin_name, reason, return_at, created_at, notified)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            (
                int(self.mon["tg_user_id"]),
                "Mon",
                "test",
                int((_msk(2026, 12, 14, 19, 0) + timedelta(hours=1)).timestamp()),
                int(time.time()),
            ),
        )
        await self.conn.commit()
        now = _msk(2026, 12, 14, 19, 0)
        choice = await select_ticket_admin(self.conn, int(self.support["id"]), now=now)
        self.assertIsNotNone(choice)
        self.assertEqual(int(choice.admin["id"]), int(self.none["id"]))  # type: ignore[arg-type]

    async def test_route_new_ticket_assigns_and_logs(self) -> None:
        log_path = Path(self.tmpdir) / "routing.log"
        original_log = sr.ROUTING_LOG
        sr.ROUTING_LOG = log_path
        try:
            ticket = await self._create_ticket()
            await repo.update_admin_username(self.conn, int(self.mon["id"]), "mon_user")
            result = await sr.route_new_ticket(self.conn, ticket, now=_msk(2026, 12, 14, 19, 0))
            self.assertIsNotNone(result.admin)
            self.assertEqual(result.reason, "schedule_match")
            fresh = await repo.get_ticket_details(self.conn, int(ticket["id"]))
            self.assertEqual(int(fresh["assigned_admin_id"]), int(self.mon["id"]))  # type: ignore[arg-type]

            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertTrue(
                any(
                    f"Ticket #{ticket['id']} -> @mon_user (Reason: schedule_match)" in line
                    for line in lines
                ),
                lines,
            )
        finally:
            sr.ROUTING_LOG = original_log

    async def test_route_does_not_reassign_assigned_ticket(self) -> None:
        ticket = await self._create_ticket()
        assigned = await repo.assign_ticket(self.conn, int(ticket["id"]), int(self.tue["id"]))
        self.assertIsNotNone(assigned)

        result = await sr.route_new_ticket(
            self.conn, ticket, now=_msk(2026, 12, 14, 19, 0)
        )
        self.assertEqual(result.reason, "already_assigned")
        self.assertEqual(int(result.admin["id"]), int(self.tue["id"]))  # type: ignore[arg-type]
        fresh = await repo.get_ticket_details(self.conn, int(ticket["id"]))
        self.assertEqual(int(fresh["assigned_admin_id"]), int(self.tue["id"]))  # type: ignore[arg-type]

    async def test_route_fallback_logs_unassigned(self) -> None:
        log_path = Path(self.tmpdir) / "routing_fallback.log"
        original_log = sr.ROUTING_LOG
        sr.ROUTING_LOG = log_path
        try:
            # Убираем always-available и всех, кто сейчас на работе.
            await repo.set_admin_work_schedule(self.conn, int(self.none["id"]), None)
            # Убираем always-available (none) и админа без смены (vacation).
            await repo.delete_admin_by_id(self.conn, int(self.none["id"]))
            await repo.delete_admin_by_id(self.conn, int(self.vacation["id"]))

            ticket = await self._create_ticket()
            result = await sr.route_new_ticket(self.conn, ticket, now=_msk(2026, 12, 14, 12, 0))
            self.assertIsNone(result.admin)
            self.assertEqual(result.reason, "fallback")
            fresh = await repo.get_ticket_details(self.conn, int(ticket["id"]))
            self.assertIsNone(fresh["assigned_admin_id"])

            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertTrue(
                any("UNASSIGNED" in line and "(Reason: fallback)" in line for line in lines),
                lines,
            )
        finally:
            sr.ROUTING_LOG = original_log


class ScheduleMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_schedule_migration_")

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_migration_adds_work_schedule_to_old_database(self) -> None:
        old_path = Path(self.tmpdir) / "old.db"
        conn = await aiosqlite.connect(old_path)
        try:
            await conn.execute(
                """
                CREATE TABLE admins (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER UNIQUE NOT NULL,
                    display_tag TEXT NOT NULL,
                    role TEXT NOT NULL,
                    is_on_vacation BOOLEAN DEFAULT 0,
                    is_active BOOLEAN DEFAULT 1,
                    is_trainee BOOLEAN DEFAULT 0,
                    approved_count INTEGER DEFAULT 0,
                    telegram_username TEXT,
                    inactive_count INTEGER DEFAULT 0,
                    added_by_admin_id INTEGER,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    dnd_until DATETIME,
                    is_dnd_active BOOLEAN DEFAULT 0
                )
                """
            )
            await conn.commit()
            await database.create_tables(conn)
            cursor = await conn.execute("PRAGMA table_info(admins)")
            columns = {row[1] for row in await cursor.fetchall()}
            self.assertIn("work_schedule", columns)
        finally:
            await conn.close()


class ScheduleCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_schedule_cmd_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self.support = await repo.get_category_by_slug(self.conn, "support")
        self.admin = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_MON, display_tag="SchedAdmin", role="admin"
        )
        await repo.add_admin_category(self.conn, int(self.admin["id"]), int(self.support["id"]))

        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.dispatcher = build_dispatcher()
        self._mid = 7000
        self._upd = 3000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(
        self,
        text: str,
        uid: int = ADMIN_MON,
        chat_id: int | None = None,
        chat_type: str = "private",
    ) -> None:
        self._mid += 1
        self._upd += 1
        chat_id = uid if chat_id is None else chat_id
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type=chat_type),
            from_user=User(id=uid, is_bot=False, first_name="Admin"),
            text=text,
            bot=self.bot,
        )
        await self.dispatcher.feed_update(self.bot, Update(update_id=self._upd, message=message))

    async def _callback(self, data: str, uid: int = ADMIN_MON) -> None:
        self._mid += 1
        self._upd += 1
        callback = CallbackQuery(
            id=f"cb-{self._mid}",
            from_user=User(id=uid, is_bot=False, first_name="Admin"),
            chat_instance="ci",
            data=data,
            message=Message(
                message_id=self._mid,
                date=datetime.now(timezone.utc),
                chat=Chat(id=uid, type="private"),
                from_user=User(id=uid, is_bot=False, first_name="Admin"),
                text="menu",
                bot=self.bot,
            ),
            bot=self.bot,
        )
        await self.dispatcher.feed_update(self.bot, Update(update_id=self._upd, callback_query=callback))

    async def _sent_texts(self) -> list[str]:
        return [str(getattr(call, "text", "")) for call in self.session.sends_to(ADMIN_MON)]

    async def test_set_schedule_flow_saves_and_clears(self) -> None:
        await self._feed("/set_schedule")
        self.assertTrue(
            any("Расписание дежурств" in text for text in await self._sent_texts()),
            await self._sent_texts(),
        )

        await self._callback("sched_day:mon")
        await self._feed("18:00-22:00, 10:00-14:00")
        texts = await self._sent_texts()
        self.assertTrue(
            any("✅ День: Пн" in text and "18:00-22:00" in text for text in texts),
            texts,
        )

        await self._callback("sched_save")
        raw = await repo.get_admin_work_schedule(self.conn, int(self.admin["id"]))
        parsed = parse_schedule(raw)
        self.assertIsNotNone(parsed)
        self.assertEqual(
            parsed["mon"],
            [
                (datetime.strptime("10:00", "%H:%M").time(), datetime.strptime("14:00", "%H:%M").time()),
                (datetime.strptime("18:00", "%H:%M").time(), datetime.strptime("22:00", "%H:%M").time()),
            ],
        )

        await self._feed("/clear_schedule")
        await self._callback("sched_clear_confirm")
        self.assertIsNone(await repo.get_admin_work_schedule(self.conn, int(self.admin["id"])))

    async def test_invalid_input_keeps_previous_schedule(self) -> None:
        await repo.set_admin_work_schedule(
            self.conn,
            int(self.admin["id"]),
            format_schedule(
                {
                    "mon": [
                        (
                            datetime.strptime("18:00", "%H:%M").time(),
                            datetime.strptime("22:00", "%H:%M").time(),
                        )
                    ]
                }
            ),
        )
        before = await repo.get_admin_work_schedule(self.conn, int(self.admin["id"]))

        await self._feed("/set_schedule")
        await self._callback("sched_day:mon")
        await self._feed("25:00-26:00")
        texts = await self._sent_texts()
        self.assertTrue(any("⚠️" in text for text in texts), texts)
        after = await repo.get_admin_work_schedule(self.conn, int(self.admin["id"]))
        self.assertEqual(before, after)

    async def test_clear_day_removes_only_that_day(self) -> None:
        await repo.set_admin_work_schedule(
            self.conn,
            int(self.admin["id"]),
            format_schedule(
                {
                    "mon": [
                        (
                            datetime.strptime("18:00", "%H:%M").time(),
                            datetime.strptime("22:00", "%H:%M").time(),
                        )
                    ],
                    "wed": [
                        (
                            datetime.strptime("10:00", "%H:%M").time(),
                            datetime.strptime("14:00", "%H:%M").time(),
                        )
                    ],
                }
            ),
        )

        await self._feed("/set_schedule")
        await self._callback("sched_day:mon")
        await self._callback("sched_clear_day")
        await self._callback("sched_save")

        parsed = parse_schedule(
            await repo.get_admin_work_schedule(self.conn, int(self.admin["id"]))
        )
        self.assertIsNotNone(parsed)
        self.assertNotIn("mon", parsed or {})
        self.assertIn("wed", parsed or {})

    async def test_clear_day_then_other_day_keeps_removal(self) -> None:
        await repo.set_admin_work_schedule(
            self.conn,
            int(self.admin["id"]),
            format_schedule(
                {
                    "mon": [
                        (
                            datetime.strptime("18:00", "%H:%M").time(),
                            datetime.strptime("22:00", "%H:%M").time(),
                        )
                    ],
                    "wed": [
                        (
                            datetime.strptime("10:00", "%H:%M").time(),
                            datetime.strptime("14:00", "%H:%M").time(),
                        )
                    ],
                }
            ),
        )

        await self._feed("/set_schedule")
        await self._callback("sched_day:mon")
        await self._callback("sched_clear_day")
        await self._callback("sched_other_day")
        await self._callback("sched_day:wed")
        await self._callback("sched_save")

        parsed = parse_schedule(
            await repo.get_admin_work_schedule(self.conn, int(self.admin["id"]))
        )
        self.assertIsNotNone(parsed)
        self.assertNotIn("mon", parsed or {})
        self.assertIn("wed", parsed or {})

    async def test_set_schedule_in_group_requires_private(self) -> None:
        await self._feed("/set_schedule", uid=ADMIN_MON, chat_id=GROUP, chat_type="supergroup")
        texts = [str(getattr(call, "text", "")) for call in self.session.sends_to(GROUP)]
        self.assertTrue(
            any("личных сообщениях" in text for text in texts),
            texts,
        )

    async def test_set_schedule_requires_admin(self) -> None:
        await self._feed("/set_schedule", uid=USER)
        self.assertEqual(await self._sent_texts(), [])
        self.assertIsNone(await repo.get_admin_work_schedule(self.conn, int(self.admin["id"])))


if __name__ == "__main__":
    unittest.main()