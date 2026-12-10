"""Тесты реестра отдыхающих (Rest Registry).

Запуск: .venv/Scripts/python.exe -m unittest discover -s tests -v
Живая data/bot.db не используется: каждый тест работает на временной SQLite.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")

import database  # noqa: E402
import main as main_mod  # noqa: E402
import owner_handlers as oh  # noqa: E402
import repositories as repo  # noqa: E402
from aiogram.enums import ChatType  # noqa: E402
from aiogram.fsm.context import FSMContext  # noqa: E402
from aiogram.fsm.storage.base import StorageKey  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from states import RestFlow  # noqa: E402

FIXED_NOW = int(datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc).timestamp())


def msk_timestamp(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(
        datetime(
            year, month, day, hour, minute, tzinfo=ZoneInfo("Europe/Moscow")
        ).timestamp()
    )


class FakeChat:
    def __init__(self, chat_type=ChatType.PRIVATE) -> None:
        self.type = chat_type


class FakeMessage:
    def __init__(
        self,
        text: str | None = None,
        user_id: int = 1001,
        chat_type=ChatType.PRIVATE,
    ) -> None:
        self.text = text
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = FakeChat(chat_type)
        self.answers: list[tuple[str, object | None]] = []

    async def answer(self, text, reply_markup=None, **kwargs):
        self.answers.append((text, reply_markup))


class FakeCallbackMessage(FakeMessage):
    def __init__(self, text=None, user_id=1001, chat_type=ChatType.PRIVATE) -> None:
        super().__init__(text, user_id, chat_type)
        self.edits: list[tuple[str, object | None]] = []

    async def edit_text(self, text, reply_markup=None, **kwargs):
        self.edits.append((text, reply_markup))


class FakeCallback:
    def __init__(self, data: str, user_id: int = 1001) -> None:
        self.data = data
        self.id = f"cb-{data}"
        self.from_user = SimpleNamespace(id=user_id)
        self.message = FakeCallbackMessage()
        self.answers: list[str | None] = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)


def last_edit(target):
    return target.message.edits[-1]


def buttons(kb):
    return [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]


def callback_data_list(kb):
    return [b.callback_data for row in kb.inline_keyboard for b in row]


class RestDbTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rest_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)
        self.now = int(time.time())
        self.owner = await repo.create_admin(
            self.conn,
            tg_user_id=1001,
            display_tag="Owner",
            role="owner",
            telegram_username="kamal",
        )
        self.co_owner = await repo.create_admin(
            self.conn,
            tg_user_id=1002,
            display_tag="CoOwner",
            role="co_owner",
        )
        await repo.create_admin(
            self.conn, tg_user_id=1003, display_tag="Admin", role="admin"
        )
        self.gone = await repo.create_admin(
            self.conn, tg_user_id=1004, display_tag="Gone", role="admin"
        )
        await repo.set_admin_active(self.conn, self.gone["id"], False)
        self.state = FSMContext(
            MemoryStorage(), StorageKey(bot_id=1, chat_id=1001, user_id=1001)
        )

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def deactivate_tg(self, tg_id: int) -> None:
        admin = await repo.get_admin_by_tg_id(self.conn, tg_id)
        if admin is not None:
            await repo.set_admin_active(self.conn, admin["id"], False)

    async def add_admin(self, tg_id: int, tag: str, role: str = "admin", username=None):
        return await repo.create_admin(
            self.conn,
            tg_user_id=tg_id,
            display_tag=tag,
            role=role,
            telegram_username=username,
        )

    async def make_record(
        self,
        tg_id: int,
        return_at: int,
        *,
        reason: str = "причина",
        attempts: int = 0,
        notified: bool = False,
        error: str | None = None,
        name: str | None = None,
    ):
        row = await repo.add_rest_record(
            self.conn,
            admin_id=tg_id,
            admin_name=name or f"#{tg_id}",
            reason=reason,
            return_at=return_at,
            created_at=self.now - 100,
        )
        if attempts:
            for _ in range(attempts):
                await repo.bump_rest_attempt(
                    self.conn, row["id"], error or "boom"
                )
        if notified:
            await repo.mark_rest_notified(self.conn, row["id"], self.now - 1000)
        if error and not attempts:
            await self.conn.execute(
                "UPDATE rest_registry SET last_error = ? WHERE id = ?",
                (error, row["id"]),
            )
            await self.conn.commit()
        return row

    async def open_edit(self, record_id: int, source: str, page: int = 0):
        await self.state.update_data(
            rest_flow="edit",
            rest_record_id=record_id,
            rest_source=source,
            rest_page=page,
        )
        cb = FakeCallback(f"rest:edit:{record_id}")
        await oh.rest_edit_callback(cb, self.state)
        return cb

    async def start_add(self, tg_id: int) -> FakeCallback:
        cb = FakeCallback("rest:add")
        await oh.rest_add_callback(cb, self.state)
        cb_pick = FakeCallback(f"rest:pick:{tg_id}")
        await oh.rest_pick_callback(cb_pick, self.state)
        await oh.rest_add_reason_input(FakeMessage("причина"), self.state)
        return cb_pick


class TestRestParsing(unittest.TestCase):
    def test_relative_sklonenija(self) -> None:
        cases = {
            "1 час": 3600,
            "2 часа": 7200,
            "5 часов": 18000,
            "1 день": 86400,
            "2 дня": 172800,
            "5 дней": 432000,
            "1 сутки": 86400,
            "2 суток": 172800,
            "5 суток": 432000,
        }
        for text, seconds in cases.items():
            with self.subTest(text=text):
                self.assertEqual(
                    repo.parse_rest_return_at(text, now=FIXED_NOW),
                    FIXED_NOW + seconds,
                )

    def test_zero_rejected(self) -> None:
        for text in ("0 часов", "0 дней", "0 суток", "0 час"):
            with self.subTest(text=text), self.assertRaises(ValueError) as ctx:
                repo.parse_rest_return_at(text, now=FIXED_NOW)
            self.assertIn("положительное", str(ctx.exception))

    def test_tomorrow_defaults(self) -> None:
        self.assertEqual(
            repo.parse_rest_return_at("завтра", now=FIXED_NOW),
            msk_timestamp(2026, 12, 10, 18, 0),
        )
        self.assertEqual(
            repo.parse_rest_return_at("послезавтра", now=FIXED_NOW),
            msk_timestamp(2026, 12, 11, 18, 0),
        )
        self.assertEqual(
            repo.parse_rest_return_at("завтра 10:00", now=FIXED_NOW),
            msk_timestamp(2026, 12, 10, 10, 0),
        )
        self.assertEqual(
            repo.parse_rest_return_at("послезавтра в 09:30", now=FIXED_NOW),
            msk_timestamp(2026, 12, 11, 9, 30),
        )

    def test_explicit_dates(self) -> None:
        self.assertEqual(
            repo.parse_rest_return_at("12.12 18:00", now=FIXED_NOW),
            msk_timestamp(2026, 12, 12, 18, 0),
        )
        self.assertEqual(
            repo.parse_rest_return_at("12 декабря 18:00", now=FIXED_NOW),
            msk_timestamp(2026, 12, 12, 18, 0),
        )

    def test_past_rejected(self) -> None:
        with self.assertRaises(ValueError):
            repo.parse_rest_return_at("01.01 00:00", now=FIXED_NOW)
        with self.assertRaises(ValueError):
            repo.parse_rest_return_at("09.12 00:00", now=FIXED_NOW)

    def test_allow_past_for_edit(self) -> None:
        self.assertEqual(
            repo.parse_rest_return_at(
                "01.01 00:00", now=FIXED_NOW, allow_past=True
            ),
            msk_timestamp(2026, 1, 1, 0, 0),
        )

    def test_invalid(self) -> None:
        for text in ("", "   ", "вчера", "xyz", "2 часа и 3"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                repo.parse_rest_return_at(text, now=FIXED_NOW)


class TestRestNames(RestDbTest):
    async def test_username_prefixed(self) -> None:
        self.assertEqual(await repo.format_rest_admin_name(self.conn, 1001), "@kamal")

    async def test_tag_fallback(self) -> None:
        await self.add_admin(1010, "Призрак")
        self.assertEqual(
            await repo.format_rest_admin_name(self.conn, 1010), "#Призрак"
        )

    async def test_extra_at_and_hash_stripped(self) -> None:
        await self.add_admin(1010, "Призрак")
        await self.conn.execute(
            "UPDATE admins SET telegram_username = '@kamal' WHERE tg_user_id = 1001"
        )
        await self.conn.commit()
        await self.conn.execute(
            "UPDATE admins SET display_tag = '##Призрак' WHERE tg_user_id = 1010"
        )
        await self.conn.commit()
        self.assertEqual(await repo.format_rest_admin_name(self.conn, 1001), "@kamal")
        self.assertEqual(
            await repo.format_rest_admin_name(self.conn, 1010), "#Призрак"
        )

    async def test_html_escaped(self) -> None:
        await self.conn.execute(
            "UPDATE admins SET telegram_username = '<b>Kamal</b>' WHERE tg_user_id = 1001"
        )
        await self.conn.commit()
        self.assertEqual(
            await repo.format_rest_admin_name(self.conn, 1001),
            "@&lt;b&gt;Kamal&lt;/b&gt;",
        )

    async def test_truncated_to_64(self) -> None:
        await self.conn.execute(
            "UPDATE admins SET telegram_username = ? WHERE tg_user_id = 1001",
            ("a" * 70,),
        )
        await self.conn.commit()
        self.assertEqual(
            await repo.format_rest_admin_name(self.conn, 1001),
            "@" + ("a" * 64),
        )

    async def test_fallback_to_cached_name(self) -> None:
        await self.conn.execute("DELETE FROM admins WHERE tg_user_id = 1010")
        await self.conn.commit()
        self.assertEqual(
            await repo.format_rest_admin_name(self.conn, 1010, "@Cached"),
            "@Cached",
        )
        self.assertEqual(
            await repo.format_rest_admin_name(self.conn, 1010, "#Old"),
            "#Old",
        )
        self.assertEqual(
            await repo.format_rest_admin_name(self.conn, 1010, "Plain"), "Plain"
        )


class TestRestCountsAndLists(RestDbTest):
    async def test_counts_balance_and_filters(self) -> None:
        await self.add_admin(1005, "Five")
        await self.add_admin(1006, "Six")
        await self.make_record(1003, self.now + 86400, reason="active1")
        await self.make_record(
            1005, self.now + 86400, reason="active2", attempts=2
        )
        await self.make_record(
            1006, self.now - 100, reason="failed", attempts=5, error="boom"
        )
        await self.make_record(1004, self.now + 86400, reason="inactive")

        self.assertEqual(await repo.count_active_admins(self.conn), 5)
        self.assertEqual(await repo.count_rest_resting(self.conn), 2)
        self.assertEqual(await repo.count_rest_failed(self.conn), 1)

        text = await oh._owner_main_text(self.conn)
        self.assertIn("В строю: 2 · Отдыхают: 2", text)
        self.assertIn("⚠️ Ошибки доставки: 1", text)

        payload = await oh._rest_list_payload(self.conn, 0)
        self.assertIn("Admin", payload["text"])
        self.assertIn("Five", payload["text"])
        self.assertNotIn("Gone", payload["text"])
        self.assertNotIn("Six", payload["text"])

        failed_payload = await oh._rest_failed_payload(self.conn, 0)
        self.assertIn("Six", failed_payload["text"])
        self.assertNotIn("Gone", failed_payload["text"])
        self.assertNotIn("Admin", failed_payload["text"])

    async def test_empty_all_in_service(self) -> None:
        payload = await oh._rest_list_payload(self.conn, 0)
        self.assertEqual(payload["text"], "✅ Все админы в строю.")
        data = callback_data_list(payload["keyboard"])
        self.assertIn("rest:add", data)
        self.assertIn("owner:panel", data)

    async def test_empty_with_failed(self) -> None:
        await self.make_record(
            1006, self.now - 100, reason="failed", attempts=5, error="boom"
        )
        await self.add_admin(1006, "Six")
        payload = await oh._rest_list_payload(self.conn, 0)
        self.assertEqual(
            payload["text"],
            "✅ Активных записей отдыха нет\n⚠️ Ошибки доставки: 1",
        )
        self.assertIn("rest:failed:0", callback_data_list(payload["keyboard"]))

    async def test_no_admins(self) -> None:
        for admin in await repo.list_admins_with_categories(self.conn):
            await repo.set_admin_active(self.conn, admin["id"], False)
        payload = await oh._rest_list_payload(self.conn, 0)
        self.assertEqual(payload["text"], "🛌 Отдыхающие\n\nАдминов пока нет")
        self.assertIn("owner:panel", callback_data_list(payload["keyboard"]))


class TestRestPagination(RestDbTest):
    async def seed_active(self, count: int) -> None:
        for index in range(count):
            tg_id = 2000 + index
            await self.add_admin(tg_id, f"A{index}")
            await self.make_record(
                tg_id,
                self.now + 1000 + index,
                reason="р" * 200,
            )

    async def seed_failed(self, count: int) -> None:
        for index in range(count):
            tg_id = 2100 + index
            await self.add_admin(tg_id, f"F{index}")
            await self.make_record(
                tg_id,
                self.now - 1000 - index,
                reason="р" * 200,
                attempts=5,
                error="e" * 200,
            )

    async def test_list_pagination_and_clamp(self) -> None:
        await self.seed_active(12)
        with patch.object(repo, "REST_TEXT_SOFT_LIMIT", 1000):
            page0 = await oh._rest_list_payload(self.conn, 0)
            self.assertEqual(page0["page"], 0)
            self.assertEqual(page0["text"].count("🟡"), 5)
            page2 = await oh._rest_list_payload(self.conn, 2)
            self.assertEqual(page2["page"], 2)
            self.assertEqual(page2["text"].count("🟡"), 2)

            cb = FakeCallback("rest:list:99")
            await oh.rest_list_callback(cb, self.state)
            text, kb = last_edit(cb)
            self.assertEqual(text.count("🟡"), 2)
            texts = [b.text for row in kb.inline_keyboard for b in row]
            self.assertIn("⬅️", texts)
            self.assertNotIn("➡️", texts)

    async def test_failed_pagination_and_clamp(self) -> None:
        await self.seed_failed(12)
        with patch.object(repo, "REST_TEXT_SOFT_LIMIT", 1000):
            page0 = await oh._rest_failed_payload(self.conn, 0)
            self.assertEqual(page0["page"], 0)
            self.assertEqual(page0["text"].count("🟡"), 5)
            page2 = await oh._rest_failed_payload(self.conn, 2)
            self.assertEqual(page2["text"].count("🟡"), 2)

            cb = FakeCallback("rest:failed:99")
            await oh.rest_failed_callback(cb, self.state)
            text, kb = last_edit(cb)
            self.assertEqual(text.count("🟡"), 2)
            texts = [b.text for row in kb.inline_keyboard for b in row]
            self.assertIn("⬅️", texts)
            self.assertNotIn("➡️", texts)


class TestRestDuplicates(RestDbTest):
    async def test_active_duplicate_prompt(self) -> None:
        existing = await self.make_record(
            1003, self.now + 86400, reason="старая причина", attempts=2
        )
        cb = FakeCallback("rest:add")
        await oh.rest_add_callback(cb, self.state)
        cb_pick = FakeCallback("rest:pick:1003")
        await oh.rest_pick_callback(cb_pick, self.state)
        text, kb = last_edit(cb_pick)
        self.assertIn("уже есть отдых до", text)
        data = buttons(kb)
        self.assertIn(
            ("✏️ Обновить существующую", f"rest:edit:{existing['id']}"), data
        )
        self.assertIn(("❌ Отменить добавление", "rest:cancel_add"), data)

        cb_cancel = FakeCallback("rest:cancel_add")
        await oh.rest_cancel_add_callback(cb_cancel, self.state)
        self.assertIsNone(await self.state.get_state())
        still = await repo.get_rest_record(self.conn, existing["id"])
        self.assertEqual(still["reason"], "старая причина")
        self.assertEqual(still["attempts"], 2)

    async def test_failed_duplicate_prompt(self) -> None:
        await self.add_admin(1007, "Seven")
        existing = await self.make_record(
            1007, self.now - 100, reason="старая", attempts=5, error="boom"
        )
        cb = FakeCallback("rest:add")
        await oh.rest_add_callback(cb, self.state)
        cb_pick = FakeCallback("rest:pick:1007")
        await oh.rest_pick_callback(cb_pick, self.state)
        text, kb = last_edit(cb_pick)
        self.assertIn("недоставленным уведомлением", text)
        data = buttons(kb)
        self.assertIn(("🔄 Повторить", f"rest:retry:{existing['id']}"), data)
        self.assertIn(("✏️ Изменить", f"rest:edit:{existing['id']}"), data)
        self.assertIn(("🗑️ Удалить", f"rest:delete:{existing['id']}"), data)
        self.assertIn(("❌ Отменить добавление", "rest:cancel_add"), data)

    async def test_failed_duplicate_edit_returns_to_list(self) -> None:
        await self.add_admin(1007, "Seven")
        existing = await self.make_record(
            1007, self.now - 100, reason="старая", attempts=5, error="boom"
        )
        cb = FakeCallback("rest:add")
        await oh.rest_add_callback(cb, self.state)
        await oh.rest_pick_callback(FakeCallback("rest:pick:1007"), self.state)
        await oh.rest_edit_callback(
            FakeCallback(f"rest:edit:{existing['id']}"), self.state
        )
        await oh.rest_field_callback(
            FakeCallback(f"rest:field:{existing['id']}:reason"), self.state
        )
        message = FakeMessage("новая причина")
        await oh.rest_edit_reason_input(message, self.state)
        screen = message.answers[-1][0]
        self.assertIn("новая причина", screen)
        self.assertNotIn("Ошибок доставки нет", screen)
        self.assertEqual(await repo.count_rest_failed(self.conn), 0)

    async def test_cancel_during_admin_selection(self) -> None:
        cb = FakeCallback("rest:add")
        await oh.rest_add_callback(cb, self.state)
        message = FakeMessage("/cancel")
        await oh.rest_add_choosing_admin_input(message, self.state)
        self.assertIsNone(await self.state.get_state())
        self.assertIn("отменено", message.answers[0][0])


class TestRestTermAttempts(RestDbTest):
    async def test_three_attempts_then_cancel(self) -> None:
        await self.add_admin(1009, "Nine")
        await self.start_add(1009)
        last = None
        for text in ("abc", "xyz", "!!!"):
            message = FakeMessage(text)
            await oh.rest_add_term_input(message, self.state)
            last = message
        self.assertIsNone(await self.state.get_state())
        self.assertIn("После 3 попыток", last.answers[-1][0])
        self.assertIsNone(await repo.get_rest_by_admin(self.conn, 1009))

    async def test_valid_on_third_attempt(self) -> None:
        await self.add_admin(1010, "Ten")
        await self.start_add(1010)
        for text in ("abc", "xyz"):
            await oh.rest_add_term_input(FakeMessage(text), self.state)
        message = FakeMessage("2 часа")
        await oh.rest_add_term_input(message, self.state)
        record = await repo.get_rest_by_admin(self.conn, 1010)
        self.assertIsNotNone(record)
        self.assertEqual(record["attempts"], 0)
        self.assertEqual(record["reason"], "причина")
        self.assertAlmostEqual(
            record["return_at"] - (self.now + 7200), 0, delta=5
        )
        self.assertIn("✅ Отдых сохранён", message.answers[0][0])
        self.assertIn("Ten", message.answers[1][0])

    async def test_fsm_timeout_clears_state(self) -> None:
        await self.add_admin(1012, "Twelve")
        await self.start_add(1012)
        await self.state.update_data(
            rest_updated_at=int(time.time()) - repo.REST_FSM_TIMEOUT_SECONDS - 1
        )
        message = FakeMessage("2 часа")
        await oh.rest_add_term_input(message, self.state)
        self.assertIsNone(await self.state.get_state())
        self.assertIn("истекло", message.answers[0][0])
        self.assertIsNone(await repo.get_rest_by_admin(self.conn, 1012))

    async def test_reason_has_no_limit(self) -> None:
        await self.add_admin(1011, "Eleven")
        cb = FakeCallback("rest:add")
        await oh.rest_add_callback(cb, self.state)
        await oh.rest_pick_callback(FakeCallback("rest:pick:1011"), self.state)
        for _ in range(3):
            await oh.rest_add_reason_input(FakeMessage(""), self.state)
        message = FakeMessage("реальная причина")
        await oh.rest_add_reason_input(message, self.state)
        self.assertEqual(await self.state.get_state(), RestFlow.waiting_term)
        self.assertEqual((await self.state.get_data())["rest_reason"], "реальная причина")


class TestRestEditing(RestDbTest):
    async def test_edit_reason_from_list(self) -> None:
        record = await self.make_record(
            1003, self.now + 86400, reason="старая", attempts=3, error="old"
        )
        await self.open_edit(record["id"], "list", 0)
        field_cb = FakeCallback(f"rest:field:{record['id']}:reason")
        await oh.rest_field_callback(field_cb, self.state)
        prompt, _ = last_edit(field_cb)
        self.assertIn("Текущая причина: старая", prompt)

        message = FakeMessage("новая причина")
        await oh.rest_edit_reason_input(message, self.state)
        updated = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual(updated["reason"], "новая причина")
        self.assertEqual(updated["attempts"], 0)
        self.assertIsNone(updated["last_error"])
        screen_text = message.answers[-1][0]
        self.assertIn("новая причина", screen_text)
        self.assertIn("Admin", screen_text)

    async def test_edit_term_from_failed_returns_to_failed(self) -> None:
        await self.add_admin(1008, "Keeper")
        first = await self.make_record(
            1003, self.now - 100, reason="r1", attempts=5, error="e1"
        )
        second = await self.make_record(
            1008, self.now - 200, reason="r2", attempts=5, error="e2"
        )
        await self.open_edit(first["id"], "failed", 0)
        await oh.rest_field_callback(
            FakeCallback(f"rest:field:{first['id']}:term"), self.state
        )
        message = FakeMessage("12.12 18:00")
        await oh.rest_edit_term_input(message, self.state)
        updated = await repo.get_rest_record(self.conn, first["id"])
        self.assertEqual(updated["attempts"], 0)
        self.assertIsNone(updated["last_error"])
        screen_text = message.answers[-1][0]
        self.assertIn("Keeper", screen_text)
        self.assertNotIn("Admin", screen_text)
        self.assertEqual(await repo.count_rest_failed(self.conn), 1)
        self.assertIsNotNone(await repo.get_rest_record(self.conn, second["id"]))

    async def test_edit_past_term_requires_confirmation(self) -> None:
        record = await self.make_record(
            1003, self.now + 86400, reason="r", attempts=2, error="old"
        )
        await self.open_edit(record["id"], "list", 0)
        await oh.rest_field_callback(
            FakeCallback(f"rest:field:{record['id']}:term"), self.state
        )
        message = FakeMessage("01.01 00:00")
        await oh.rest_edit_term_input(message, self.state)
        text, kb = message.answers[-1]
        self.assertIn("в прошлом", text)
        data = callback_data_list(kb)
        self.assertIn(f"rest:confirm:overdue:{record['id']}", data)
        self.assertIn("rest:cancel_edit", data)
        unchanged = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual(unchanged["attempts"], 2)
        self.assertEqual(unchanged["last_error"], "old")

        await oh.rest_confirm_overdue_callback(
            FakeCallback(f"rest:confirm:overdue:{record['id']}"), self.state
        )
        updated = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual(updated["return_at"], msk_timestamp(2026, 1, 1, 0, 0))
        self.assertEqual(updated["attempts"], 0)
        self.assertIsNone(updated["last_error"])

    async def test_edit_both_updates_reason_and_term(self) -> None:
        record = await self.make_record(
            1003, self.now + 86400, reason="старая", attempts=4, error="old"
        )
        await self.open_edit(record["id"], "list", 0)
        await oh.rest_field_callback(
            FakeCallback(f"rest:field:{record['id']}:both"), self.state
        )
        await oh.rest_edit_both_reason_input(
            FakeMessage("новая причина"), self.state
        )
        await oh.rest_edit_both_term_input(FakeMessage("2 дня"), self.state)
        updated = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual(updated["reason"], "новая причина")
        self.assertAlmostEqual(
            updated["return_at"] - (self.now + 2 * 86400), 0, delta=5
        )
        self.assertEqual(updated["attempts"], 0)
        self.assertIsNone(updated["last_error"])

    async def test_edit_both_past_term_updates_reason(self) -> None:
        record = await self.make_record(
            1003, self.now + 86400, reason="старая", attempts=3, error="old"
        )
        await self.open_edit(record["id"], "failed", 0)
        await oh.rest_field_callback(
            FakeCallback(f"rest:field:{record['id']}:both"), self.state
        )
        await oh.rest_edit_both_reason_input(
            FakeMessage("новая причина"), self.state
        )
        await oh.rest_edit_both_term_input(FakeMessage("01.01 00:00"), self.state)
        confirm_cb = FakeCallback(f"rest:confirm:overdue:{record['id']}")
        await oh.rest_confirm_overdue_callback(confirm_cb, self.state)
        updated = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual(updated["reason"], "новая причина")
        self.assertEqual(updated["return_at"], msk_timestamp(2026, 1, 1, 0, 0))
        self.assertEqual(updated["attempts"], 0)
        self.assertIsNone(updated["last_error"])

    async def test_confirm_overdue_stale_shows_not_actual(self) -> None:
        record = await self.make_record(
            1003, self.now + 86400, reason="r", attempts=2, error="old"
        )
        await self.open_edit(record["id"], "list", 0)
        await oh.rest_field_callback(
            FakeCallback(f"rest:field:{record['id']}:term"), self.state
        )
        await oh.rest_edit_term_input(FakeMessage("01.01 00:00"), self.state)
        await repo.delete_rest_record(self.conn, record["id"])
        confirm_cb = FakeCallback(f"rest:confirm:overdue:{record['id']}")
        await oh.rest_confirm_overdue_callback(confirm_cb, self.state)
        self.assertIn("неактуальна", confirm_cb.answers[0])
        screen_text, _ = last_edit(confirm_cb)
        self.assertIn("Все админы в строю", screen_text)

    async def test_add_after_admin_deactivated_cancels(self) -> None:
        await self.start_add(1003)
        await self.deactivate_tg(1003)
        message = FakeMessage("2 часа")
        await oh.rest_add_term_input(message, self.state)
        self.assertIn("Админ недоступен", message.answers[0][0])
        self.assertIsNone(await repo.get_rest_by_admin(self.conn, 1003))
        self.assertIsNone(await self.state.get_state())

    async def test_edit_after_admin_deactivated(self) -> None:
        record = await self.make_record(1003, self.now + 86400, reason="r")
        await self.open_edit(record["id"], "list", 0)
        await self.deactivate_tg(1003)
        message = FakeMessage("новая")
        await oh.rest_edit_reason_input(message, self.state)
        self.assertIn("неактуальна", message.answers[0][0])
        screen_text = message.answers[-1][0]
        self.assertNotIn("новая", screen_text)


class TestRestRetryDelete(RestDbTest):
    async def test_retry_resets_and_stays_failed(self) -> None:
        await self.add_admin(1008, "Keeper")
        first = await self.make_record(
            1003, self.now - 100, reason="r1", attempts=5, error="e1"
        )
        second = await self.make_record(
            1008, self.now - 200, reason="r2", attempts=5, error="e2"
        )
        retry_cb = FakeCallback(f"rest:retry:{first['id']}")
        await oh.rest_retry_callback(retry_cb, self.state)
        self.assertEqual(
            (await repo.get_rest_record(self.conn, first["id"]))["attempts"], 0
        )
        text, kb = last_edit(retry_cb)
        self.assertIn("Keeper", text)
        self.assertNotIn("Admin", text)
        self.assertEqual(await repo.count_rest_failed(self.conn), 1)
        self.assertIsNotNone(await repo.get_rest_record(self.conn, second["id"]))

    async def test_retry_when_z_zero_shows_empty(self) -> None:
        record = await self.make_record(
            1003, self.now - 100, attempts=5, error="e"
        )
        retry_cb = FakeCallback(f"rest:retry:{record['id']}")
        await oh.rest_retry_callback(retry_cb, self.state)
        text, kb = last_edit(retry_cb)
        self.assertEqual(text, "Ошибок доставки нет")
        data = callback_data_list(kb)
        self.assertIn("rest:list:0", data)
        self.assertIn("owner:panel", data)

    async def test_delete_flow(self) -> None:
        record = await self.make_record(
            1003, self.now + 86400, reason="r"
        )
        delete_cb = FakeCallback(f"rest:delete:{record['id']}")
        await oh.rest_delete_callback(delete_cb, self.state)
        text, kb = last_edit(delete_cb)
        self.assertIn("Удалить запись", text)
        self.assertIn(f"rest:confirm:delete:{record['id']}", callback_data_list(kb))

        confirm_cb = FakeCallback(f"rest:confirm:delete:{record['id']}")
        await oh.rest_confirm_delete_callback(confirm_cb, self.state)
        self.assertIsNone(await repo.get_rest_record(self.conn, record["id"]))
        screen_text, _ = last_edit(confirm_cb)
        self.assertIn("Все админы в строю", screen_text)

    async def test_delete_failed_when_z_zero(self) -> None:
        record = await self.make_record(
            1003, self.now - 100, attempts=5, error="e"
        )
        delete_cb = FakeCallback(f"rest:delete:{record['id']}")
        await oh.rest_delete_callback(delete_cb, self.state)
        confirm_cb = FakeCallback(f"rest:confirm:delete:{record['id']}")
        await oh.rest_confirm_delete_callback(confirm_cb, self.state)
        text, kb = last_edit(confirm_cb)
        self.assertEqual(text, "Ошибок доставки нет")
        self.assertIn("rest:list:0", callback_data_list(kb))

    async def test_confirm_delete_stale_shows_not_actual(self) -> None:
        record = await self.make_record(1003, self.now + 86400, reason="r")
        delete_cb = FakeCallback(f"rest:delete:{record['id']}")
        await oh.rest_delete_callback(delete_cb, self.state)
        await repo.delete_rest_record(self.conn, record["id"])
        confirm_cb = FakeCallback(f"rest:confirm:delete:{record['id']}")
        await oh.rest_confirm_delete_callback(confirm_cb, self.state)
        self.assertIn("неактуальна", confirm_cb.answers[0])
        screen_text, _ = last_edit(confirm_cb)
        self.assertIn("Все админы в строю", screen_text)

    async def test_not_actual_after_admin_deactivated(self) -> None:
        record = await self.make_record(
            1003, self.now - 100, attempts=5, error="e"
        )
        await self.deactivate_tg(1003)
        cb = FakeCallback(f"rest:retry:{record['id']}")
        await oh.rest_retry_callback(cb, self.state)
        self.assertIn("неактуальна", cb.answers[0])
        screen_text, _ = last_edit(cb)
        self.assertNotIn("Admin", screen_text)


class TestRestMigration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rest_mig_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await self.conn.execute(
            """
            CREATE TABLE rest_registry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                admin_name TEXT NOT NULL,
                reason TEXT NOT NULL,
                return_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        await self.conn.execute(
            "INSERT INTO rest_registry "
            "(admin_id, admin_name, reason, return_at, created_at) "
            "VALUES (1003, '#Admin', 'старая', 123, 100)"
        )
        await self.conn.commit()

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_additive_columns_and_data(self) -> None:
        await database.create_tables(self.conn)
        cursor = await self.conn.execute("PRAGMA table_info(rest_registry)")
        columns = {row[1] for row in await cursor.fetchall()}
        self.assertTrue(
            {"notified", "notified_at", "attempts", "last_error"} <= columns
        )
        row = await (
            await self.conn.execute(
                "SELECT * FROM rest_registry WHERE id = 1"
            )
        ).fetchone()
        self.assertEqual(row["admin_id"], 1003)
        self.assertEqual(row["admin_name"], "#Admin")
        self.assertEqual(row["reason"], "старая")
        self.assertEqual(row["return_at"], 123)
        self.assertEqual(row["notified"], 0)
        self.assertEqual(row["attempts"], 0)
        self.assertIsNone(row["last_error"])

    async def test_unique_active_index(self) -> None:
        await database.create_tables(self.conn)
        now = int(time.time())
        with self.assertRaises(sqlite3.IntegrityError):
            await self.conn.execute(
                "INSERT INTO rest_registry "
                "(admin_id, admin_name, reason, return_at, created_at) "
                "VALUES (1003, '#X', 'duplicate', ?, ?)",
                (now + 86400, now),
            )
        await self.conn.rollback()
        await repo.mark_rest_notified(self.conn, 1, now)
        row = await repo.add_rest_record(
            self.conn,
            admin_id=1003,
            admin_name="#X",
            reason="new",
            return_at=now + 2 * 86400,
        )
        self.assertIsNotNone(row)


class TestRestExtras(RestDbTest):
    async def test_main_panel_no_admins(self) -> None:
        for admin in (self.owner, self.co_owner):
            await repo.set_admin_active(self.conn, admin["id"], False)
        admin = await repo.get_admin_by_tg_id(self.conn, 1003)
        if admin is not None:
            await repo.set_admin_active(self.conn, admin["id"], False)
        message = FakeMessage()
        await oh.cmd_panel(message, self.state)
        text, kb = message.answers[-1]
        self.assertIn("Админов пока нет", text)
        self.assertIn(("🛌 Отдыхающие", "rest:list:0"), buttons(kb))

    async def test_main_summary_balance(self) -> None:
        await self.add_admin(1005, "Five")
        await self.add_admin(1006, "Six")
        await self.make_record(1003, self.now + 86400, reason="rest")
        await self.make_record(1005, self.now - 100, attempts=5, error="e")
        text = await oh._owner_main_text(self.conn)
        self.assertIn("В строю: 3 · Отдыхают: 1", text)
        self.assertIn("Ошибки доставки: 1", text)

    async def test_main_panel_failed_button(self) -> None:
        await self.make_record(1003, self.now - 100, attempts=5, error="e")
        message = FakeMessage()
        await oh.cmd_panel(message, self.state)
        text, kb = message.answers[-1]
        self.assertIn("Ошибки доставки: 1", text)
        self.assertIn(("⚠️ Не доставлено (1)", "rest:failed:0"), buttons(kb))

    async def test_main_panel_without_failed_button(self) -> None:
        await self.make_record(1003, self.now + 86400, reason="r")
        message = FakeMessage()
        await oh.cmd_panel(message, self.state)
        text, kb = message.answers[-1]
        self.assertIn("В строю:", text)
        self.assertNotIn("Не доставлено", text)
        self.assertNotIn(("⚠️ Не доставлено", "rest:failed:0"), buttons(kb))

    async def test_list_callback_clears_active_add_flow(self) -> None:
        await self.start_add(1003)
        self.assertEqual(await self.state.get_state(), RestFlow.waiting_term)
        cb = FakeCallback("rest:list:0")
        await oh.rest_list_callback(cb, self.state)
        self.assertIsNone(await self.state.get_state())
        text, _ = last_edit(cb)
        self.assertIn("Все админы в строю", text)

    async def test_pick_after_timeout_clears(self) -> None:
        await self.add_admin(1012, "Twelve")
        await oh.rest_add_callback(FakeCallback("rest:add"), self.state)
        await self.state.update_data(
            rest_updated_at=int(time.time()) - repo.REST_FSM_TIMEOUT_SECONDS - 1
        )
        pick = FakeCallback("rest:pick:1012")
        await oh.rest_pick_callback(pick, self.state)
        self.assertIn("истекло", pick.answers[0])
        self.assertIsNone(await self.state.get_state())

    async def test_permission_denied_for_regular_admin(self) -> None:
        cb = FakeCallback("rest:add", user_id=1003)
        await oh.rest_add_callback(cb, self.state)
        self.assertIn("Доступ запрещён", cb.answers[0])
        self.assertIsNone(await self.state.get_state())

    async def test_admin_list_pagination(self) -> None:
        for index in range(12):
            await self.add_admin(3000 + index, f"P{index}")
        cb = FakeCallback("rest:add")
        await oh.rest_add_callback(cb, self.state)
        _, kb = last_edit(cb)
        self.assertIn("➡️", [b.text for row in kb.inline_keyboard for b in row])

        cb2 = FakeCallback("rest:pick_page:1")
        await oh.rest_pick_page_callback(cb2, self.state)
        _, kb2 = last_edit(cb2)
        texts2 = [b.text for row in kb2.inline_keyboard for b in row]
        self.assertIn("⬅️", texts2)
        self.assertNotIn("➡️", texts2)

    async def test_list_reason_truncated_to_100(self) -> None:
        await self.make_record(1003, self.now + 86400, reason="р" * 200)
        payload = await oh._rest_list_payload(self.conn, 0)
        self.assertIn("р" * 100 + "…", payload["text"])
        self.assertNotIn("р" * 200, payload["text"])

    async def test_failed_error_truncated_to_100(self) -> None:
        await self.add_admin(1006, "Six")
        await self.make_record(
            1006, self.now - 100, reason="r", attempts=5, error="e" * 200
        )
        payload = await oh._rest_failed_payload(self.conn, 0)
        self.assertIn("e" * 100 + "…", payload["text"])
        self.assertNotIn("e" * 200, payload["text"])

    async def test_today_line(self) -> None:
        await self.add_admin(1005, "Five")
        await self.add_admin(1006, "Six")
        today_start = datetime.now(ZoneInfo("Europe/Moscow")).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        base = int(today_start.timestamp())
        await self.make_record(1003, base + 18 * 3600, reason="a")
        await self.make_record(1005, base + 20 * 3600, reason="b")
        await self.make_record(1006, base + 21 * 3600, reason="c")
        text = await oh._owner_main_text(self.conn)
        self.assertIn("⏰ Сегодня: 3 · 18:00, 20:00, 21:00", text)

    async def test_not_actual_after_record_deleted(self) -> None:
        record = await self.make_record(
            1003, self.now - 100, attempts=5, error="e"
        )
        await repo.delete_rest_record(self.conn, record["id"])
        cb = FakeCallback(f"rest:retry:{record['id']}")
        await oh.rest_retry_callback(cb, self.state)
        self.assertIn("неактуальна", cb.answers[0])
        screen_text, _ = last_edit(cb)
        self.assertNotIn("Admin", screen_text)

    async def test_failed_screen_has_record_actions(self) -> None:
        record = await self.make_record(
            1003, self.now - 100, attempts=5, error="e"
        )
        payload = await oh._rest_failed_payload(self.conn, 0)
        data = callback_data_list(payload["keyboard"])
        self.assertIn(f"rest:retry:{record['id']}", data)
        self.assertIn(f"rest:edit:{record['id']}", data)
        self.assertIn(f"rest:delete:{record['id']}", data)

    async def test_list_screen_has_record_actions(self) -> None:
        record = await self.make_record(1003, self.now + 86400, reason="r")
        payload = await oh._rest_list_payload(self.conn, 0)
        data = callback_data_list(payload["keyboard"])
        self.assertIn(f"rest:edit:{record['id']}", data)
        self.assertIn(f"rest:delete:{record['id']}", data)


class TestRestTimeoutMiddleware(unittest.IsolatedAsyncioTestCase):
    async def test_expires_and_clears(self) -> None:
        state = FSMContext(
            MemoryStorage(), StorageKey(bot_id=1, chat_id=1001, user_id=1001)
        )
        await state.set_state(RestFlow.waiting_term)
        await state.update_data(
            rest_updated_at=int(time.time()) - repo.REST_FSM_TIMEOUT_SECONDS - 1
        )
        event = FakeMessage("2 часа")
        called = {"value": False}

        async def handler(inner_event, inner_data):
            called["value"] = True
            return "ok"

        result = await oh.RestTimeoutMiddleware()(handler, event, {"state": state})
        self.assertIsNone(result)
        self.assertFalse(called["value"])
        self.assertIsNone(await state.get_state())
        self.assertIn("истекло", event.answers[0][0])

    async def test_fresh_passes_and_touches(self) -> None:
        state = FSMContext(
            MemoryStorage(), StorageKey(bot_id=1, chat_id=1001, user_id=1001)
        )
        await state.set_state(RestFlow.waiting_reason)
        event = FakeMessage("причина")

        async def handler(inner_event, inner_data):
            return "ok"

        result = await oh.RestTimeoutMiddleware()(handler, event, {"state": state})
        self.assertEqual(result, "ok")
        self.assertIsNotNone(await state.get_state())
        self.assertGreater(int((await state.get_data())["rest_updated_at"]), 0)


class TestRestBackground(RestDbTest):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.add_admin(1005, "Five")
        await self.add_admin(1006, "Six")

    async def test_recipients_union(self) -> None:
        await self.add_admin(1007, "Seven", role="co_owner")
        await self.add_admin(1008, "EnvOwner", role="admin")
        record = await self.make_record(
            1003, self.now - 100, reason="причина"
        )
        bot = FakeBot()
        with patch.object(repo.settings, "owner_ids", [1001, 1002, 1008]):
            await main_mod.run_rest_registry_cycle(bot)
        chats = {chat for chat, _ in bot.sent}
        self.assertEqual(chats, {1001, 1002, 1007, 1008})
        self.assertEqual(len(bot.sent), 4)
        for _, text in bot.sent:
            self.assertIn("🟢", text)
            self.assertIn("причина", text)
        self.assertEqual(
            (await repo.get_rest_record(self.conn, record["id"]))["notified"], 1
        )

    async def test_send_before_update(self) -> None:
        record = await self.make_record(1003, self.now - 100, reason="r")
        seen = {}
        conn = self.conn

        class OrderBot:
            async def send_message(self, chat_id, text, **kwargs):
                row = await repo.get_rest_record(conn, record["id"])
                seen["notified_during_send"] = row["notified"]

        with patch.object(repo.settings, "owner_ids", []):
            # 1001/1002 активны, поэтому получатели есть — подменим на одного
            await repo.set_admin_active(self.conn, self.co_owner["id"], False)
            await main_mod.run_rest_registry_cycle(OrderBot())
        self.assertFalse(seen["notified_during_send"])
        self.assertEqual(
            (await repo.get_rest_record(self.conn, record["id"]))["notified"], 1
        )

    async def test_delivery_failure_increments_attempts(self) -> None:
        record = await self.make_record(
            1003, self.now - 100, reason="r"
        )
        bot = FakeBot(fail_chats={1001})
        with patch.object(repo.settings, "owner_ids", []):
            await main_mod.run_rest_registry_cycle(bot)
        row = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["last_error"], "forbidden")
        self.assertEqual(row["notified"], 0)

    async def test_db_fix_failure_keeps_attempts(self) -> None:
        record = await self.make_record(
            1003, self.now - 100, reason="r"
        )
        with patch.object(repo.settings, "owner_ids", []), patch.object(
            repo, "mark_rest_notified", side_effect=RuntimeError("db down")
        ):
            await main_mod.run_rest_registry_cycle(FakeBot())
        row = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual(row["attempts"], 0)
        self.assertIsNone(row["last_error"])
        self.assertEqual(row["notified"], 0)

    async def test_bump_failure_does_not_stop_cycle(self) -> None:
        record = await self.make_record(1003, self.now - 100, reason="first")
        other = await self.make_record(1005, self.now - 200, reason="second")
        original_bump = repo.bump_rest_attempt

        async def bump_or_fail(conn, record_id, error_text):
            if int(record_id) == int(record["id"]):
                raise RuntimeError("counter db down")
            return await original_bump(conn, record_id, error_text)

        with patch.object(repo.settings, "owner_ids", [1001]), patch.object(
            repo, "bump_rest_attempt", side_effect=bump_or_fail
        ):
            await main_mod.run_rest_registry_cycle(FakeBot())
        self.assertEqual(
            (await repo.get_rest_record(self.conn, record["id"]))["attempts"], 0
        )
        self.assertEqual(
            (await repo.get_rest_record(self.conn, other["id"]))["notified"], 1
        )

    async def test_attempts_reach_failed(self) -> None:
        record = await self.make_record(
            1003, self.now - 100, reason="r"
        )
        bot = FakeBot(fail_chats={1001, 1002})
        with patch.object(repo.settings, "owner_ids", []):
            for _ in range(repo.REST_MAX_ATTEMPTS):
                await main_mod.run_rest_registry_cycle(bot)
        row = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual(row["attempts"], 5)
        self.assertIsNotNone(row["last_error"])
        self.assertEqual(await repo.count_rest_failed(self.conn), 1)
        self.assertEqual(await repo.count_rest_resting(self.conn), 0)

    async def test_empty_recipients_marks_overdue_only(self) -> None:
        due = await self.make_record(1003, self.now - 100, reason="due")
        failed = await self.make_record(
            1005, self.now - 200, reason="failed", attempts=5, error="boom"
        )
        bot = FakeBot()
        with patch.object(repo.settings, "owner_ids", []):
            await repo.set_admin_active(self.conn, self.owner["id"], False)
            await repo.set_admin_active(self.conn, self.co_owner["id"], False)
            await main_mod.run_rest_registry_cycle(bot)
        self.assertEqual(len(bot.sent), 0)
        due_row = await repo.get_rest_record(self.conn, due["id"])
        self.assertEqual(due_row["notified"], 1)
        self.assertIsNotNone(due_row["notified_at"])
        failed_row = await repo.get_rest_record(self.conn, failed["id"])
        self.assertEqual(failed_row["notified"], 0)
        self.assertEqual(failed_row["attempts"], 5)

    async def test_inactive_failed_record_not_notified_and_cleaned(self) -> None:
        record = await self.make_record(
            1004, self.now - 100, attempts=5, error="e"
        )
        bot = FakeBot()
        with patch.object(repo.settings, "owner_ids", [1001]):
            await main_mod.run_rest_registry_cycle(bot)
        self.assertEqual(len(bot.sent), 0)
        self.assertIsNone(await repo.get_rest_record(self.conn, record["id"]))

    async def test_cycle_deletes_inactive_admin_records(self) -> None:
        record = await self.make_record(
            1004, self.now - 100, reason="inactive"
        )
        bot = FakeBot()
        with patch.object(repo.settings, "owner_ids", [1001]):
            await main_mod.run_rest_registry_cycle(bot)
        self.assertIsNone(await repo.get_rest_record(self.conn, record["id"]))

    async def test_cleanup_retention(self) -> None:
        old_ok = await self.make_record(
            1003, self.now - 200000, reason="old ok"
        )
        await repo.mark_rest_notified(
            self.conn, old_ok["id"], self.now - 200000
        )
        old_failed = await self.make_record(
            1005, self.now - 800000, reason="old fail", attempts=5, error="e"
        )
        recent = await self.make_record(
            1006, self.now - 1000, reason="recent", attempts=5, error="e"
        )
        deleted = await repo.cleanup_old_rest_records(self.conn, self.now)
        self.assertEqual(deleted, 2)
        self.assertIsNone(await repo.get_rest_record(self.conn, old_ok["id"]))
        self.assertIsNone(await repo.get_rest_record(self.conn, old_failed["id"]))
        self.assertIsNotNone(await repo.get_rest_record(self.conn, recent["id"]))

    async def test_edit_and_retry_reset_attempts(self) -> None:
        record = await self.make_record(
            1003, self.now + 86400, reason="old", attempts=3, error="old"
        )
        await repo.edit_rest_record(self.conn, record["id"], reason="new")
        row = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual((row["attempts"], row["last_error"]), (0, None))
        await repo.bump_rest_attempt(self.conn, record["id"], "e2")
        await repo.retry_rest_record(self.conn, record["id"])
        row = await repo.get_rest_record(self.conn, record["id"])
        self.assertEqual((row["attempts"], row["last_error"]), (0, None))


class FakeBot:
    def __init__(self, fail_chats=None) -> None:
        self.sent: list[tuple[int, str]] = []
        self.fail_chats = set(fail_chats or [])

    async def send_message(self, chat_id, text, **kwargs):
        if chat_id in self.fail_chats:
            raise RuntimeError("forbidden")
        self.sent.append((chat_id, text))


# Удобный доступ к последнему edit в тестах, где нужен FakeCallback.
def _last_callback_edit(callback: FakeCallback):
    return callback.message.edits[-1]


# В тестах выше используется self.callback_last; создаём его в базовом классе.
RestDbTest.callback_last = None  # type: ignore[attr-defined]


class TestMainKeyboard(unittest.TestCase):
    def test_rest_button_in_main_menu(self) -> None:
        kb = oh._main_keyboard()
        texts = [b.text for row in kb.inline_keyboard for b in row]
        data = callback_data_list(kb)
        self.assertIn("🛌 Отдыхающие", texts)
        self.assertIn("rest:list:0", data)