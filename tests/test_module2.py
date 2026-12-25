"""Юнит-тесты ядра Модуля 2 (без сети; отдельная проверка ходит в настоящую SQLite)."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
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
os.environ.setdefault("OWNER_IDS", "111,222")

import aiosqlite  # noqa: E402
import database  # noqa: E402
import repositories as repo  # noqa: E402
from config import settings  # noqa: E402
from handlers import (  # noqa: E402
    _admin_can_access_ticket,
    _admin_reply_prefix,
    _sanitize_display_tag,
    _ticket_card_text,
    extract_message_content,
    make_public_ref,
)
from keyboards import categories_keyboard, ticket_card_keyboard  # noqa: E402
from main import build_dispatcher  # noqa: E402
from models import format_display_tag, is_valid_display_tag
from priority import build_escalation_message, format_mention  # noqa: E402
from owner_handlers import IsOwnerFilter, _blocked_by_owner_protection, _format_admin_list  # noqa: E402
from utils import _field  # noqa: E402


class FakeCursor:
    """Курсор-заменитель aiosqlite с заранее заданным результатом."""

    def __init__(self, result: object) -> None:
        self._result = result

    async def fetchone(self) -> object:
        if isinstance(self._result, BaseException):
            raise self._result
        return self._result

    async def fetchall(self) -> object:
        if isinstance(self._result, BaseException):
            raise self._result
        return self._result


class FakeConn:
    """Минимальный aiosqlite.Connection-заменитель с заранее заданными результатами."""

    def __init__(self) -> None:
        self.fetchone_results: list[object] = []
        self.fetchall_results: list[object] = []
        self.execute_calls: list[tuple[str, tuple[object, ...]]] = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, query: str, params: tuple[object, ...] = ()) -> FakeCursor:
        self.execute_calls.append((query, params))
        if self.fetchone_results:
            return FakeCursor(self.fetchone_results.pop(0))
        if self.fetchall_results:
            return FakeCursor(self.fetchall_results.pop(0))
        return FakeCursor(None)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class TestPureHelpers(unittest.TestCase):
    def test_public_ref_format(self) -> None:
        for _ in range(20):
            self.assertIsNotNone(re.fullmatch(r"t_[A-Za-z0-9]{8}", make_public_ref()))

    def test_sanitize_display_tag(self) -> None:
        tag = _sanitize_display_tag("bad name!", "owner_111")
        self.assertLessEqual(len(tag), 30)
        self.assertIsNotNone(re.fullmatch(r"[a-zA-Zа-яА-ЯёЁ0-9_.-]{1,30}", tag))

    def test_extract_photo_uses_largest_size(self) -> None:
        message = SimpleNamespace(
            photo=[SimpleNamespace(file_id="small"), SimpleNamespace(file_id="large")],
            caption="подпись",
            video=None,
            document=None,
            text=None,
        )
        content = extract_message_content(message)
        self.assertIsNotNone(content)
        self.assertEqual(content.kind, "photo")
        self.assertEqual(content.media_file_id, "large")
        self.assertEqual(content.caption, "подпись")

    def test_extract_text_and_unsupported(self) -> None:
        text_msg = SimpleNamespace(photo=None, video=None, document=None, text="hi")
        self.assertEqual(extract_message_content(text_msg).kind, "text")

        empty_msg = SimpleNamespace(photo=None, video=None, document=None, text=None)
        self.assertIsNone(extract_message_content(empty_msg))

    def test_keyboards_callback_data(self) -> None:
        categories = [
            {"slug": "support", "name": "Поддержка"},
            SimpleNamespace(slug="chat", name="Общение"),
            {"slug": "old", "name": "Старая", "is_active": 0},
        ]
        kb = categories_keyboard(categories)
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertEqual(callbacks, ["cat:support", "cat:chat"])

        ticket_kb = ticket_card_keyboard(42)
        ticket_callbacks = [btn.callback_data for row in ticket_kb.inline_keyboard for btn in row]
        self.assertEqual(
            ticket_callbacks,
            ["ticket:take:42", "ticket:close:42", "summons:create:42"],
        )

        taken_kb = ticket_card_keyboard(42, taken=True)
        taken_callbacks = [btn.callback_data for row in taken_kb.inline_keyboard for btn in row]
        self.assertEqual(
            taken_callbacks,
            ["ticket:close:42", "summons:create:42"],
        )

    def test_display_tag_rules(self) -> None:
        valid = ["Призрак", "Владелец", "Техподдержка", "Support_01", "admin-2", "A", "a" * 30, "Ёлка", "Tag-1.2_3"]
        for tag in valid:
            self.assertTrue(is_valid_display_tag(tag), tag)
        invalid = ["#Призрак", "Мой тег", "", "   ", "a" * 31, "тег ", " тег", "тег#x", "тег!", "тег,другой"]
        for tag in invalid:
            self.assertFalse(is_valid_display_tag(tag), tag)
        self.assertEqual(format_display_tag("Призрак"), "#Призрак")
        self.assertEqual(format_display_tag("#Призрак"), "#Призрак")
        self.assertEqual(format_display_tag("##Призрак"), "#Призрак")

    def test_utils_field(self) -> None:
        self.assertEqual(_field({"a": 1}, "a"), 1)
        self.assertEqual(_field(SimpleNamespace(a=2), "a"), 2)
        self.assertEqual(_field({"a": 1}, "missing", "fallback"), "fallback")
        self.assertIsNone(_field(None, "a"))

    def test_format_admin_list(self) -> None:
        rows = [
            {
                "tg_user_id": 111,
                "display_tag": "Владелец",
                "role": "owner",
                "category_names": "Поддержка, Общение, Универсал",
            },
            {
                "tg_user_id": 222,
                "display_tag": "Душа",
                "role": "admin",
                "category_names": "Поддержка",
            },
        ]
        text = _format_admin_list(rows, {"Поддержка", "Общение", "Универсал"})
        self.assertIn("ID: 111", text)
        self.assertIn("Кат.: Все", text)
        self.assertIn("Тег: #Душа", text)
        self.assertIn("Кат.: Поддержка", text)

    def test_dispatcher_builds(self) -> None:
        dispatcher = build_dispatcher()
        router_names = [router.name for router in dispatcher.sub_routers]
        self.assertIn("admin", router_names)
        self.assertIn("owner", router_names)
        self.assertIn("user", router_names)


class TestRepositories(unittest.IsolatedAsyncioTestCase):
    async def test_create_ticket_retries_on_public_ref_collision(self) -> None:
        conn = FakeConn()
        conn.fetchone_results = [
            sqlite3.IntegrityError("UNIQUE constraint failed: tickets.public_ref"),
            {"id": 7, "public_ref": "t_second"},
        ]
        ticket = await repo.create_ticket(conn, user_id=1, category_id=2)  # type: ignore[arg-type]
        self.assertEqual(ticket["id"], 7)
        self.assertEqual(len(conn.execute_calls), 2)
        self.assertEqual(conn.rollbacks, 1)

    def test_admin_reply_prefix_and_card_privacy(self) -> None:
        self.assertEqual(_admin_reply_prefix("Soul"), "CULT OF THE SAD ➜ #Soul\n")
        self.assertEqual(_admin_reply_prefix("#Soul"), "CULT OF THE SAD ➜ #Soul\n")
        card = _ticket_card_text(
            {
                "public_ref": "t_abc12345",
                "category_name": "Поддержка",
                "user_tg_id": 999999,
                "user_first_name": "Анна",
                "user_last_name": "Иванова",
            },
            preview="Не проходит оплата, ошибка 502 при checkout",
        )
        self.assertNotIn("999999", card)
        self.assertNotIn("t_abc12345", card)
        self.assertNotIn("Пользователь:", card)
        self.assertIn("👤 <b>Анна</b>", card)
        self.assertNotIn("Анна Иванова", card)
        self.assertIn(
            "📝 <b>Суть:</b> Не проходит оплата, ошибка 502 при checkout", card
        )
        self.assertIn("⚖️ <b>Статус:</b> 🟢 Новый", card)
        waiting_card = _ticket_card_text(
            {
                "public_ref": "t_abc12345",
                "category_name": "Поддержка",
                "status": "waiting_user",
                "user_first_name": "Анна",
            },
            preview="Нужна помощь с оплатой",
        )
        self.assertIn("🟡 В ожидании", waiting_card)
        assigned_card = _ticket_card_text(
            {
                "public_ref": "t_abc12345",
                "category_name": "Поддержка",
                "status": "in_progress",
                "assigned_admin_tag": "#Soul",
                "user_first_name": "Игорь",
            },
            preview="Проверяю подключение",
        )
        self.assertNotIn("Взял в работу", assigned_card)
        self.assertIn("👤 <b>Игорь</b>", assigned_card)
        self.assertIn("🔵 В работе", assigned_card)
        self.assertNotIn("##Soul", assigned_card)
        self.assertNotIn("t_abc12345", assigned_card)

    def test_initial_card_uses_first_name_only(self) -> None:
        from handlers._legacy import _card_display_name

        card = _ticket_card_text(
            {"public_ref": "t_initial", "category_name": "Поддержка"},
            user_name=_card_display_name(
                SimpleNamespace(first_name="Анна", last_name="Иванова")
            ),
        )
        self.assertIn("👤 <b>Анна</b>", card)
        self.assertNotIn("Анна Иванова", card)
        self.assertNotIn("t_initial", card)

    def test_ticket_card_ignores_username_and_keeps_full_first_name(self) -> None:
        by_username = _ticket_card_text(
            {
                "public_ref": "t_user",
                "category_name": "Общение",
                "user_username": "someone",
                "user_first_name": "Мария",
            }
        )
        self.assertIn("👤 <b>Мария</b>", by_username)
        self.assertNotIn("someone", by_username)
        self.assertNotIn("t_user", by_username)

        long_name = _ticket_card_text(
            {
                "public_ref": "t_long",
                "category_name": "Поддержка",
                "user_first_name": "А" * 40,
            }
        )
        self.assertIn("А" * 40, long_name)

        escaped = _ticket_card_text(
            {
                "public_ref": "t_html",
                "category_name": "Поддержка",
                "user_first_name": "<script>",
            }
        )
        self.assertIn("&lt;script&gt;", escaped)
        self.assertNotIn("<script>", escaped)

    def test_ticket_card_preview_is_truncated_to_60_chars(self) -> None:
        card = _ticket_card_text(
            {
                "public_ref": "t_preview",
                "status": "open",
                "user_first_name": "Мария",
            },
            preview="Привет " + "это очень длинное сообщение " * 10,
        )
        summary = card.split("📝 <b>Суть:</b> ", 1)[1].split("\n", 1)[0]
        self.assertLessEqual(len(summary), 60)
        self.assertTrue(summary.endswith("…"))

    def test_ticket_card_shows_relative_age(self) -> None:
        from datetime import datetime, timedelta, timezone

        from ticket_format import _relative_age

        self.assertEqual(
            _relative_age(
                "2026-01-01 10:00:00",
                now=datetime(2026, 1, 1, 10, 12, tzinfo=timezone.utc),
            ),
            "12 мин назад",
        )
        created = (
            datetime.now(timezone.utc) - timedelta(minutes=12)
        ).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        card = _ticket_card_text(
            {
                "public_ref": "t_age",
                "status": "open",
                "user_first_name": "Мария",
                "created_at": created,
            },
            preview="Тест",
        )
        self.assertIn("• 12 мин назад", card)

    def test_ticket_card_omits_priority_and_shows_first_name(self) -> None:
        critical = _ticket_card_text(
            {
                "public_ref": "t_crit",
                "priority": 2,
                "status": "open",
                "user_first_name": "Анна",
            },
            preview="Не открывается сайт",
        )
        self.assertNotIn("t_crit", critical)
        self.assertIn("👤 <b>Анна</b>", critical)
        self.assertNotIn("Приоритет", critical)
        self.assertIn("📝 <b>Суть:</b> Не открывается сайт", critical)

        elevated = _ticket_card_text(
            {
                "public_ref": "t_high",
                "priority": 1,
                "status": "open",
                "user_first_name": "Игорь",
            },
            preview="Неправильный баланс",
        )
        self.assertNotIn("t_high", elevated)
        self.assertIn("👤 <b>Игорь</b>", elevated)
        self.assertNotIn("Приоритет", elevated)

        normal = _ticket_card_text(
            {
                "public_ref": "t_norm",
                "priority": 0,
                "status": "open",
                "user_first_name": "Мария",
            },
            preview="Вопрос по оплате",
        )
        self.assertNotIn("t_norm", normal)
        self.assertIn("👤 <b>Мария</b>", normal)
        self.assertNotIn("Приоритет:", normal)

    def test_escalation_message_and_mention_escaping(self) -> None:
        mention = format_mention({"tg_user_id": 123, "display_tag": "<Boss>"})
        self.assertIn('tg://user?id=123', mention)
        self.assertIn("&lt;Boss&gt;", mention)

        text = build_escalation_message(
            {
                "public_ref": "t_abc",
                "category_name": "Поддержка",
                "user_first_name": "Анна",
            },
            [mention],
        )
        self.assertIn("Критический тикет 👤 Анна | Поддержка", text)
        self.assertNotIn("#t_abc", text)
        self.assertIn(mention, text)
        self.assertIn("5 минут", text)

    async def test_notify_assigned_admin_uses_human_headline(self) -> None:
        from schedule_routing import notify_assigned_admin

        class FakeBot:
            def __init__(self) -> None:
                self.messages: list[tuple[int, str]] = []

            async def send_message(self, chat_id: int, text: str, **kwargs: object):
                self.messages.append((int(chat_id), text))
                return SimpleNamespace(message_id=len(self.messages))

        bot = FakeBot()
        admin = {"id": 1, "tg_user_id": 555, "display_tag": "#Soul"}
        ticket = {
            "id": 42,
            "public_ref": "t_secret",
            "priority": 0,
            "category_name": "Поддержка",
            "user_first_name": "Анна",
            "user_last_name": "Иванова",
        }
        self.assertTrue(await notify_assigned_admin(bot, admin, ticket, reason="manual"))
        text = bot.messages[0][1]
        self.assertIn("🆕 👤 Анна | Поддержка", text)
        self.assertNotIn("t_secret", text)
        self.assertNotIn("<b>", text)

    async def test_try_mark_callback_processed(self) -> None:
        conn = FakeConn()
        conn.fetchone_results = [None, ("cb-1",)]
        self.assertFalse(await repo.try_mark_callback_processed(conn, "cb-1"))  # type: ignore[arg-type]
        self.assertTrue(await repo.try_mark_callback_processed(conn, "cb-1"))  # type: ignore[arg-type]


class TestSQLiteIntegration(unittest.IsolatedAsyncioTestCase):
    """Прогон репозиториев против настоящей временной SQLite-базы."""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_core_flow_on_real_sqlite(self) -> None:
        categories = await repo.list_categories(self.conn)
        self.assertEqual([row["slug"] for row in categories], ["support", "chat", "universal"])

        # Повторное создание схемы идемпотентно: дубликатов категорий нет.
        await database.create_tables(self.conn)
        self.assertEqual(len(await repo.list_categories(self.conn)), 3)

        user = await repo.ensure_user(self.conn, 111)
        self.assertEqual(user["id"], 1)
        self.assertEqual((await repo.ensure_user(self.conn, 111))["id"], 1)

        admin = await repo.ensure_owner_admin(self.conn, 999, "owner_999")
        self.assertEqual(admin["role"], "owner")

        category = await repo.get_category_by_slug(self.conn, "support")
        self.assertIsNotNone(category)

        ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=category["id"]
        )
        message_id = await repo.insert_message(
            self.conn,
            ticket_id=ticket["id"],
            sender_type="user",
            tg_chat_id=-1001234567890,
            tg_message_id=555,
            kind="text",
            text="привет",
        )
        self.assertGreater(message_id, 0)

        await repo.insert_group_mapping(
            self.conn, ticket_id=ticket["id"], group_chat_id=-1001234567890, group_message_id=556
        )
        self.assertEqual(
            await repo.get_ticket_id_by_group_message(
                self.conn, group_chat_id=-1001234567890, group_message_id=556
            ),
            ticket["id"],
        )

        self.assertTrue(await repo.try_mark_callback_processed(self.conn, "cb-real-1"))
        self.assertFalse(await repo.try_mark_callback_processed(self.conn, "cb-real-1"))

        details = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(details["user_tg_id"], 111)
        self.assertEqual(details["category_name"], "Поддержка")

        assigned = await repo.assign_ticket(self.conn, ticket["id"], admin["id"])
        self.assertIsNotNone(assigned)
        self.assertEqual(assigned["status"], "in_progress")

        await repo.mark_ticket_admin_replied(self.conn, ticket["id"], admin["id"])
        details = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(details["status"], "in_progress")
        self.assertEqual(details["assigned_admin_tag"], "owner_999")

        await repo.mark_ticket_user_followup(self.conn, ticket["id"])
        details = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(details["status"], "waiting_user")

        closed = await repo.close_ticket(self.conn, ticket["id"])
        self.assertIsNotNone(closed)
        self.assertEqual(closed["status"], "closed")
        self.assertIsNotNone(closed["closed_at"])

    async def test_ticket_card_uses_stored_user_name(self) -> None:
        user = await repo.ensure_user(
            self.conn, 111, first_name="Анна", last_name="Иванова"
        )
        category = await repo.get_category_by_slug(self.conn, "support")
        ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=category["id"]
        )
        details = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(details["user_first_name"], "Анна")
        self.assertEqual(details["user_last_name"], "Иванова")
        card = _ticket_card_text(details)
        self.assertIn("👤 <b>Анна</b>", card)
        self.assertNotIn("Анна Иванова", card)
        self.assertNotIn(ticket["public_ref"], card)

    async def test_seed_default_data_is_idempotent(self) -> None:
        seeded = await database.seed_default_data(self.conn)
        self.assertEqual(seeded, settings.owner_ids)

        rows = await repo.list_admins_with_categories(self.conn)
        self.assertEqual(len(rows), len(settings.owner_ids))
        for row in rows:
            self.assertEqual(row["role"], "owner")
            self.assertEqual(row["categories_count"], 3)

        await database.seed_default_data(self.conn)
        rows_after = await repo.list_admins_with_categories(self.conn)
        self.assertEqual(len(rows_after), len(settings.owner_ids))

    async def test_owner_admin_management_repositories(self) -> None:
        admin = await repo.create_admin(self.conn, tg_user_id=555, display_tag="Soul", role="admin")
        support = await repo.get_category_by_slug(self.conn, "support")
        chat = await repo.get_category_by_slug(self.conn, "chat")
        universal = await repo.get_category_by_slug(self.conn, "universal")

        await repo.insert_admin_categories(self.conn, admin["id"], [universal["id"]])
        await repo.set_admin_categories(self.conn, admin["id"], [support["id"], chat["id"]])

        rows = [row for row in await repo.list_admins_with_categories(self.conn) if row["tg_user_id"] == 555]
        self.assertEqual(len(rows), 1)
        names = {name.strip() for name in rows[0]["category_names"].split(",")}
        self.assertEqual(names, {"Поддержка", "Общение"})

        self.assertTrue(await repo.delete_admin_by_tg_id(self.conn, 555))
        self.assertIsNone(await repo.get_admin_by_tg_id(self.conn, 555))

    async def test_sqlite_wal_and_busy_timeout(self) -> None:
        journal = await (await self.conn.execute("PRAGMA journal_mode")).fetchone()
        busy = await (await self.conn.execute("PRAGMA busy_timeout")).fetchone()
        self.assertEqual(str(journal[0]).lower(), "wal")
        self.assertEqual(int(busy[0]), 5000)

    async def test_admin_activity_stats_periods_and_chart(self) -> None:
        admin = await repo.create_admin(
            self.conn,
            tg_user_id=555,
            display_tag="StatsTag",
            role="admin",
            telegram_username="@StatsUser",
        )
        self.assertEqual(admin["telegram_username"], "StatsUser")
        self.assertIsNotNone(admin["created_at"])

        support = await repo.get_category_by_slug(self.conn, "support")
        user = await repo.ensure_user(self.conn, 111)
        ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        old = (now - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")

        await repo.log_admin_activity(self.conn, admin["id"], "take_ticket", ticket_id=ticket["id"])
        await repo.insert_message(
            self.conn,
            ticket_id=ticket["id"],
            sender_type="admin",
            sender_admin_id=admin["id"],
            sender_tag_snapshot="StatsTag",
            tg_chat_id=111,
            tg_message_id=9001,
            kind="text",
            text="сегодня",
        )
        await repo.log_admin_activity(
            self.conn, admin["id"], "reply", ticket_id=ticket["id"], created_at=yesterday
        )
        await repo.log_admin_activity(
            self.conn, admin["id"], "take_ticket", ticket_id=ticket["id"], created_at=old
        )

        day = await repo.get_admin_stats(self.conn, admin["id"], "day")
        self.assertEqual((day["messages_count"], day["actions_count"], day["tickets_taken"]), (1, 1, 1))
        week = await repo.get_admin_stats(self.conn, admin["id"], "week")
        self.assertEqual((week["messages_count"], week["actions_count"], week["tickets_taken"]), (1, 2, 1))
        month = await repo.get_admin_stats(self.conn, admin["id"], "month")
        self.assertEqual(month["actions_count"], 2)
        all_time = await repo.get_admin_stats(self.conn, admin["id"], "all_time")
        self.assertEqual((all_time["messages_count"], all_time["actions_count"], all_time["tickets_taken"]), (1, 3, 1))

        chart = await repo.get_chart_data(self.conn, admin["id"], "actions_count", "month")
        self.assertEqual(chart["palette"], {"bg": "#1a2f2f", "bars": ["#9ccc65", "#dce775", "#fff176"]})
        self.assertEqual(chart["labels"][-1], now.strftime("%d.%m"))
        self.assertEqual(chart["values"][-1], 1)
        self.assertGreaterEqual(len(chart["labels"]), 2)

        inactive = await repo.create_admin(
            self.conn, tg_user_id=666, display_tag="InactiveStats", role="admin"
        )
        await repo.log_admin_activity(self.conn, inactive["id"], "other")
        await repo.set_admin_active(self.conn, inactive["id"], False)
        summary_ids = {
            item["tg_user_id"] for item in await repo.get_all_admins_summary(self.conn, "all_time")
        }
        self.assertIn(555, summary_ids)
        self.assertNotIn(666, summary_ids)

        empty_admin = await repo.create_admin(
            self.conn, tg_user_id=777, display_tag="EmptyStats", role="admin"
        )
        empty_stats = await repo.get_admin_stats(self.conn, empty_admin["id"], "day")
        self.assertEqual(
            (empty_stats["messages_count"], empty_stats["actions_count"], empty_stats["tickets_taken"]),
            (0, 0, 0),
        )
        empty_chart = await repo.get_chart_data(self.conn, empty_admin["id"], "actions_count", "day")
        self.assertEqual(empty_chart["values"], [0])

    async def test_panel_access_roles(self) -> None:
        await database.seed_default_data(self.conn)
        await repo.create_admin(self.conn, tg_user_id=333, display_tag="CoSoul", role="co_owner")
        await repo.create_admin(self.conn, tg_user_id=444, display_tag="Plain", role="admin")
        inactive_owner = await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="SleepyOwner", role="owner"
        )
        await repo.set_admin_active(self.conn, inactive_owner["id"], False)

        owner_filter = IsOwnerFilter()

        def msg(uid: int) -> SimpleNamespace:
            return SimpleNamespace(from_user=SimpleNamespace(id=uid))

        self.assertTrue(await owner_filter(msg(settings.owner_ids[0])))
        self.assertTrue(await owner_filter(msg(333)))
        self.assertFalse(await owner_filter(msg(444)))
        self.assertFalse(await owner_filter(msg(555)))
        self.assertFalse(await owner_filter(msg(999999)))

    async def test_assign_ticket_atomic_first_only(self) -> None:
        support = await repo.get_category_by_slug(self.conn, "support")
        admin_a = await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="TagA", role="admin"
        )
        admin_b = await repo.create_admin(
            self.conn, tg_user_id=556, display_tag="TagB", role="admin"
        )
        await repo.insert_admin_categories(
            self.conn, admin_a["id"], [support["id"]]
        )
        await repo.insert_admin_categories(
            self.conn, admin_b["id"], [support["id"]]
        )
        user = await repo.ensure_user(self.conn, 111)
        ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )

        first = await repo.assign_ticket(self.conn, ticket["id"], admin_a["id"])
        self.assertIsNotNone(first)
        self.assertEqual(first["assigned_admin_id"], admin_a["id"])
        self.assertEqual(first["status"], "in_progress")

        self.assertIsNone(await repo.assign_ticket(self.conn, ticket["id"], admin_b["id"]))
        self.assertIsNone(await repo.assign_ticket(self.conn, ticket["id"], admin_a["id"]))
        details = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(details["assigned_admin_id"], admin_a["id"])

        closed_ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        await repo.close_ticket(self.conn, closed_ticket["id"])
        self.assertIsNone(
            await repo.assign_ticket(self.conn, closed_ticket["id"], admin_a["id"])
        )
        closed_details = await repo.get_ticket_details(self.conn, closed_ticket["id"])
        self.assertIsNone(closed_details["assigned_admin_id"])
        self.assertEqual(closed_details["status"], "closed")

    async def test_category_access_universal_and_references(self) -> None:
        support = await repo.get_category_by_slug(self.conn, "support")
        chat = await repo.get_category_by_slug(self.conn, "chat")
        universal = await repo.get_category_by_slug(self.conn, "universal")
        admin = await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="SupportOnly", role="admin"
        )
        await repo.insert_admin_categories(self.conn, admin["id"], [support["id"]])

        self.assertTrue(await repo.admin_has_category_access(self.conn, admin["id"], support["id"]))
        self.assertFalse(await repo.admin_has_category_access(self.conn, admin["id"], chat["id"]))

        user = await repo.ensure_user(self.conn, 111)
        support_ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        chat_ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=chat["id"]
        )
        self.assertTrue(await _admin_can_access_ticket(self.conn, admin, support_ticket))
        self.assertFalse(await _admin_can_access_ticket(self.conn, admin, chat_ticket))

        await repo.add_admin_category(self.conn, admin["id"], universal["id"])
        self.assertTrue(await _admin_can_access_ticket(self.conn, admin, chat_ticket))
        direct_ids = {
            row["tg_user_id"]
            for row in await repo.get_admins_by_category(self.conn, support["id"])
        }
        effective_ids = {
            row["tg_user_id"]
            for row in await repo.get_admins_by_category(
                self.conn, chat["id"], include_universal=True
            )
        }
        self.assertIn(555, direct_ids)
        self.assertIn(555, effective_ids)

        await repo.remove_admin_category(self.conn, admin["id"], universal["id"])
        fresh = await repo.create_admin(
            self.conn, tg_user_id=666, display_tag="NoRefs", role="admin"
        )
        self.assertEqual(await repo.count_admin_references(self.conn, fresh["id"]), 0)
        self.assertTrue(await repo.delete_admin_by_id(self.conn, fresh["id"]))

        with_ref = await repo.create_admin(
            self.conn, tg_user_id=667, display_tag="WithRef", role="admin"
        )
        await repo.insert_message(
            self.conn,
            ticket_id=support_ticket["id"],
            sender_type="admin",
            sender_admin_id=with_ref["id"],
            sender_tag_snapshot="WithRef",
            tg_chat_id=111,
            tg_message_id=4242,
            kind="text",
            text="hi",
        )
        self.assertGreater(await repo.count_admin_references(self.conn, with_ref["id"]), 0)

    async def test_last_panel_owner_protection(self) -> None:
        sole = await repo.create_admin(
            self.conn, tg_user_id=999, display_tag="SoleOwner", role="owner"
        )
        self.assertTrue(await _blocked_by_owner_protection(self.conn, sole, deactivate=True))
        self.assertTrue(await _blocked_by_owner_protection(self.conn, sole, new_role="admin"))
        self.assertTrue(await _blocked_by_owner_protection(self.conn, sole, new_role="co_owner"))

        await repo.create_admin(self.conn, tg_user_id=888, display_tag="SecondOwner", role="owner")
        self.assertFalse(await _blocked_by_owner_protection(self.conn, sole, deactivate=True))
        self.assertFalse(await _blocked_by_owner_protection(self.conn, sole, new_role="co_owner"))

    async def test_display_tag_uniqueness_case_insensitive(self) -> None:
        created = await repo.create_admin(
            self.conn, tg_user_id=666, display_tag="#Soul2", role="admin"
        )
        self.assertEqual(created["display_tag"], "Soul2")
        self.assertIsNotNone(await repo.get_admin_by_display_tag(self.conn, "soul2"))
        self.assertIsNotNone(await repo.get_admin_by_display_tag(self.conn, "SOUL2"))

        await repo.create_admin(self.conn, tg_user_id=667, display_tag="Призрак", role="admin")
        found = await repo.get_admin_by_display_tag(self.conn, "призрак")
        self.assertIsNotNone(found)
        self.assertEqual(found["tg_user_id"], 667)

    async def test_tag_change_preserves_message_snapshot(self) -> None:
        admin = await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="OldTag", role="admin"
        )
        user = await repo.ensure_user(self.conn, 111)
        category = await repo.get_category_by_slug(self.conn, "support")
        ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=category["id"]
        )
        message_id = await repo.insert_message(
            self.conn,
            ticket_id=ticket["id"],
            sender_type="admin",
            sender_admin_id=admin["id"],
            sender_tag_snapshot="OldTag",
            tg_chat_id=111,
            tg_message_id=777,
            kind="text",
            text="ответ",
        )

        await repo.update_admin_display_tag(self.conn, admin["id"], "NewTag")

        cursor = await self.conn.execute(
            "SELECT sender_tag_snapshot FROM messages WHERE id = ?", (message_id,)
        )
        row = await cursor.fetchone()
        self.assertEqual(row["sender_tag_snapshot"], "OldTag")
        self.assertEqual((await repo.get_admin_by_id(self.conn, admin["id"]))["display_tag"], "NewTag")

    async def test_category_deactivation_preserves_ticket_history(self) -> None:
        user = await repo.ensure_user(self.conn, 111)
        category = await repo.get_category_by_slug(self.conn, "support")
        ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=category["id"]
        )

        await repo.set_category_active(self.conn, category["id"], False)

        active_slugs = [row["slug"] for row in await repo.list_categories(self.conn)]
        all_slugs = [row["slug"] for row in await repo.list_categories(self.conn, include_inactive=True)]
        self.assertNotIn("support", active_slugs)
        self.assertIn("support", all_slugs)

        details = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(details["category_name"], "Поддержка")

    async def test_priority_crud_and_escalation_candidates(self) -> None:
        support = await repo.get_category_by_slug(self.conn, "support")
        user = await repo.ensure_user(self.conn, 111)
        owner = await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="Owner", role="owner"
        )
        self.assertIsNotNone(owner)

        ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        details = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(details["priority"], 0)

        updated = await repo.set_ticket_priority(self.conn, ticket["id"], 2)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["priority"], 2)
        details = await repo.get_ticket_details(self.conn, ticket["id"])
        self.assertEqual(details["priority"], 2)

        with self.assertRaises(ValueError):
            await repo.set_ticket_priority(self.conn, ticket["id"], 3)

        # Критический и без админа старше 5 минут — кандидат на пинг.
        await self.conn.execute(
            "UPDATE tickets SET created_at = datetime('now', '-10 minutes') WHERE id = ?",
            (ticket["id"],),
        )
        await self.conn.commit()
        candidates = await repo.get_priority_escalation_candidates(self.conn)
        self.assertEqual([int(row["id"]) for row in candidates], [ticket["id"]])

        # После пина повтор не должен приходить раньше чем через 5 минут.
        await repo.record_priority_ping(self.conn, ticket["id"])
        state = await repo.get_priority_ping_state(self.conn, ticket["id"])
        self.assertEqual(int(state["ping_count"]), 1)
        candidates_after = await repo.get_priority_escalation_candidates(self.conn)
        self.assertNotIn(
            ticket["id"], [int(row["id"]) for row in candidates_after]
        )

        # Назначенный тикет не пингуется, даже если старый.
        second = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        await repo.set_ticket_priority(self.conn, second["id"], 2)
        await repo.assign_ticket(self.conn, second["id"], owner["id"])
        await self.conn.execute(
            "UPDATE tickets SET created_at = datetime('now', '-10 minutes') WHERE id = ?",
            (second["id"],),
        )
        await self.conn.commit()
        final_candidates = await repo.get_priority_escalation_candidates(self.conn)
        self.assertNotIn(
            second["id"], [int(row["id"]) for row in final_candidates]
        )

    async def test_escalation_admins_exclude_busy(self) -> None:
        free = await repo.create_admin(
            self.conn, tg_user_id=666, display_tag="Free", role="admin"
        )
        busy = await repo.create_admin(
            self.conn, tg_user_id=777, display_tag="Busy", role="admin"
        )
        dnd = await repo.create_admin(
            self.conn, tg_user_id=888, display_tag="Dnd", role="admin"
        )
        self.assertIsNotNone(free)
        self.assertIsNotNone(busy)
        self.assertIsNotNone(dnd)
        await repo.set_admin_duty_status(self.conn, busy["id"], "busy")
        await repo.set_dnd_mode(
            self.conn, dnd["id"], datetime.now(timezone.utc) + timedelta(hours=1)
        )

        admins = await repo.get_escalation_admins(self.conn)
        ids = {int(admin["id"]) for admin in admins}
        self.assertIn(free["id"], ids)
        self.assertNotIn(busy["id"], ids)
        self.assertNotIn(dnd["id"], ids)

    async def test_migration_adds_priority_to_existing_tickets(self) -> None:
        old_path = Path(self.tmpdir) / "old_priority" / "bot.db"
        old_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(old_path)
        conn.row_factory = aiosqlite.Row
        try:
            await conn.executescript(
                """
                CREATE TABLE admins (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER UNIQUE NOT NULL,
                    display_tag TEXT NOT NULL,
                    role TEXT NOT NULL,
                    is_on_vacation BOOLEAN DEFAULT 0,
                    added_by_admin_id INTEGER,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER UNIQUE NOT NULL
                );
                CREATE TABLE categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    slug TEXT UNIQUE NOT NULL
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL,
                    sender_type TEXT NOT NULL,
                    sender_admin_id INTEGER,
                    tg_chat_id INTEGER NOT NULL,
                    tg_message_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT
                );
                CREATE TABLE tickets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    public_ref TEXT UNIQUE NOT NULL,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    category_id INTEGER NOT NULL REFERENCES categories(id),
                    status TEXT NOT NULL DEFAULT 'open',
                    assigned_admin_id INTEGER,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    closed_at DATETIME
                );
                INSERT INTO users (tg_user_id) VALUES (111);
                INSERT INTO categories (name, slug) VALUES ('Поддержка', 'support');
                INSERT INTO tickets (public_ref, user_id, category_id)
                VALUES ('t_old', 1, 1);
                """
            )
            await conn.commit()

            await database.run_migrations(conn)

            columns = {
                row[1]
                for row in await (await conn.execute("PRAGMA table_info(tickets)")).fetchall()
            }
            self.assertIn("priority", columns)
            user_columns = {
                row[1]
                for row in await (await conn.execute("PRAGMA table_info(users)")).fetchall()
            }
            self.assertIn("first_name", user_columns)
            self.assertIn("last_name", user_columns)
            row = await (
                await conn.execute("SELECT priority FROM tickets WHERE id = 1")
            ).fetchone()
            self.assertEqual(row[0], 0)

            updated = await repo.set_ticket_priority(conn, 1, 1)
            self.assertEqual(updated["priority"], 1)
        finally:
            await conn.close()

    async def test_migration_additive_dedupes_tags_and_backfills_snapshot(self) -> None:
        old_path = Path(self.tmpdir) / "old" / "bot.db"
        old_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(old_path)
        conn.row_factory = aiosqlite.Row
        try:
            await conn.executescript(
                """
                CREATE TABLE admins (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER UNIQUE NOT NULL,
                    display_tag TEXT NOT NULL,
                    role TEXT NOT NULL,
                    is_on_vacation BOOLEAN DEFAULT 0,
                    added_by_admin_id INTEGER,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    slug TEXT UNIQUE NOT NULL,
                    is_system_reserved BOOLEAN DEFAULT 0
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL,
                    sender_type TEXT NOT NULL,
                    sender_admin_id INTEGER,
                    tg_chat_id INTEGER NOT NULL,
                    tg_message_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT
                );
                INSERT INTO admins (tg_user_id, display_tag, role) VALUES (1, 'Владелец', 'owner');
                INSERT INTO admins (tg_user_id, display_tag, role) VALUES (2, 'владелец', 'admin');
                INSERT INTO admins (tg_user_id, display_tag, role) VALUES (3, '#Третий', 'admin');
                INSERT INTO categories (name, slug, is_system_reserved) VALUES ('Поддержка', 'support', 0);
                INSERT INTO messages (ticket_id, sender_type, sender_admin_id, tg_chat_id, tg_message_id, kind, text)
                VALUES (1, 'admin', 2, 111, 42, 'text', 'старый ответ');
                """
            )
            await conn.commit()

            await database.run_migrations(conn)

            admin_cols = {
                row[1] for row in await (await conn.execute("PRAGMA table_info(admins)")).fetchall()
            }
            category_cols = {
                row[1]
                for row in await (await conn.execute("PRAGMA table_info(categories)")).fetchall()
            }
            message_cols = {
                row[1] for row in await (await conn.execute("PRAGMA table_info(messages)")).fetchall()
            }
            self.assertIn("is_active", admin_cols)
            self.assertIn("is_active", category_cols)
            self.assertIn("sender_tag_snapshot", message_cols)

            dup_cursor = await conn.execute(
                "SELECT COUNT(*) FROM (SELECT display_tag FROM admins GROUP BY display_tag HAVING COUNT(*) > 1)"
            )
            self.assertEqual((await dup_cursor.fetchone())[0], 0)

            second = await (await conn.execute("SELECT display_tag FROM admins WHERE id = 2")).fetchone()
            self.assertTrue(second[0].casefold().startswith("владелец_"))
            third = await (await conn.execute("SELECT display_tag FROM admins WHERE id = 3")).fetchone()
            self.assertEqual(third[0], "Третий")

            snap = await (
                await conn.execute("SELECT sender_tag_snapshot FROM messages WHERE id = 1")
            ).fetchone()
            self.assertEqual(snap[0], "владелец")

            index = await (
                await conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_admins_display_tag_unique'"
                )
            ).fetchone()
            self.assertIsNotNone(index)
        finally:
            await conn.close()


if __name__ == "__main__":
    unittest.main()
