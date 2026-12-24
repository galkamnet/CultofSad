"""Тесты режима «Не беспокоить»: парсинг, миграция, команды, фильтры, авто-выдача."""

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

import aiosqlite  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from dnd_handlers import (  # noqa: E402
    _format_hhmm,
    cmd_dnd,
    cmd_dnd_off,
    parse_dnd_duration,
    run_dnd_expiry_cycle,
)
from main import build_dispatcher  # noqa: E402
from middleware import IsAdminCommandAllowed  # noqa: E402
from owner_handlers import _format_admin_list  # noqa: E402
from utils import _field  # noqa: E402

OWNER = 111
ADMIN_A = 333
ADMIN_B = 444
USER = 999
GROUP = -1001234567890


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str = "", **kwargs: object) -> SimpleNamespace:
        self.sent.append((int(chat_id), text))
        return SimpleNamespace(message_id=1000 + len(self.sent))


class FakeMessage:
    def __init__(self, user_id: int, text: str) -> None:
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(type="private")
        self.text = text
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs: object) -> SimpleNamespace:
        self.answers.append(text)
        return SimpleNamespace(message_id=100 + len(self.answers))


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 3000

    async def make_request(self, bot_instance: object, method: object, timeout: float = 5, **kwargs: object) -> object:
        self.calls.append(method)
        if method.__class__.__name__ == "SendMessage":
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


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class TestDnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_dnd_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        self.owner = await repo.create_admin(
            self.conn, tg_user_id=OWNER, display_tag="Owner", role="owner"
        )
        self.admin_a = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_A, display_tag="Alpha", role="admin"
        )
        self.admin_b = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_B, display_tag="Beta", role="admin"
        )
        support = await repo.get_category_by_slug(self.conn, "support")
        await repo.insert_admin_categories(self.conn, self.admin_a["id"], [support["id"]])
        await repo.insert_admin_categories(self.conn, self.admin_b["id"], [support["id"]])

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _set_dnd(self, admin_id: int, seconds: int) -> None:
        await repo.set_dnd_mode(
            self.conn, admin_id, _utc_now() + timedelta(seconds=seconds)
        )

    # --- парсинг ---

    def test_parse_dnd_duration(self) -> None:
        self.assertEqual(parse_dnd_duration("1h"), timedelta(hours=1))
        self.assertEqual(parse_dnd_duration("30m"), timedelta(minutes=30))
        self.assertEqual(parse_dnd_duration("2h"), timedelta(hours=2))
        self.assertEqual(parse_dnd_duration(" 45M "), timedelta(minutes=45))
        self.assertEqual(parse_dnd_duration("1H"), timedelta(hours=1))
        for bad in ("", " ", "0h", "0m", "-1h", "1x", "1.5h", "abc", "99999h"):
            with self.subTest(value=bad):
                self.assertIsNone(parse_dnd_duration(bad))

    def test_format_hhmm_converts_utc_to_moscow(self) -> None:
        self.assertEqual(_format_hhmm(datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)), "03:00")
        self.assertEqual(_format_hhmm(datetime(2026, 1, 1, 0, 0)), "03:00")

    # --- миграция ---

    async def test_migration_adds_dnd_columns_to_old_database(self) -> None:
        old_dir = tempfile.mkdtemp(prefix="cult_dnd_old_")
        old_path = Path(old_dir) / "old.db"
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
                    added_by_admin_id INTEGER REFERENCES admins(id),
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            await conn.commit()
            await database.create_tables(conn)
            cursor = await conn.execute("PRAGMA table_info(admins)")
            columns = {row[1] for row in await cursor.fetchall()}
            self.assertIn("dnd_until", columns)
            self.assertIn("is_dnd_active", columns)
        finally:
            await conn.close()
            shutil.rmtree(old_dir, ignore_errors=True)

    # --- репозиторий ---

    async def test_set_and_clear_dnd_mode(self) -> None:
        until = _utc_now() + timedelta(hours=2)
        row = await repo.set_dnd_mode(self.conn, self.admin_a["id"], until)
        self.assertEqual(row["is_dnd_active"], 1)
        self.assertEqual(row["dnd_until"], until.strftime("%Y-%m-%d %H:%M:%S"))
        self.assertTrue(await repo.is_dnd_admin(self.conn, self.admin_a["id"]))
        self.assertEqual(len(await repo.fetch_active_dnd_admins(self.conn)), 1)

        cleared = await repo.clear_dnd_mode(self.conn, self.admin_a["id"])
        self.assertEqual(cleared["is_dnd_active"], 0)
        self.assertIsNone(cleared["dnd_until"])
        self.assertEqual(len(await repo.fetch_active_dnd_admins(self.conn)), 0)

    async def test_expired_dnd_not_counted_as_active(self) -> None:
        await self._set_dnd(self.admin_a["id"], -60)
        self.assertEqual(len(await repo.fetch_active_dnd_admins(self.conn)), 0)
        self.assertEqual(await repo.count_dnd_active(self.conn), 0)
        # Даже до фоновой задачи истёкший режим не блокирует дежурство.
        self.assertEqual(await repo.get_admin_duty_status(self.conn, self.admin_a["id"]), "available")

    async def test_dnd_admin_excluded_from_assignment_and_summons(self) -> None:
        await self._set_dnd(self.admin_a["id"], 3600)
        support = await repo.get_category_by_slug(self.conn, "support")

        escalation_ids = {int(row["id"]) for row in await repo.get_escalation_admins(self.conn)}
        self.assertNotIn(self.admin_a["id"], escalation_ids)
        self.assertIn(self.admin_b["id"], escalation_ids)

        candidates = await repo.get_summons_candidates(
            self.conn, int(support["id"]), exclude_admin_id=-1
        )
        candidate_ids = {int(row["id"]) for row in candidates}
        self.assertNotIn(self.admin_a["id"], candidate_ids)
        self.assertIn(self.admin_b["id"], candidate_ids)

        self.assertEqual(
            await repo.get_admin_duty_status(self.conn, self.admin_a["id"]), "off_duty"
        )
        self.assertEqual(
            await repo.get_admin_duty_status(self.conn, self.admin_b["id"]), "available"
        )

    async def test_dnd_wins_over_available_duty_state(self) -> None:
        await repo.set_admin_duty_status(self.conn, self.admin_a["id"], "available")
        self.assertEqual(
            await repo.get_admin_duty_status(self.conn, self.admin_a["id"]), "available"
        )
        await self._set_dnd(self.admin_a["id"], 3600)
        self.assertEqual(
            await repo.get_admin_duty_status(self.conn, self.admin_a["id"]), "off_duty"
        )

    async def test_assign_ticket_refuses_dnd_admin(self) -> None:
        user = await repo.ensure_user(self.conn, USER)
        support = await repo.get_category_by_slug(self.conn, "support")
        ticket_for_a = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        await self._set_dnd(self.admin_a["id"], 3600)
        self.assertIsNone(
            await repo.assign_ticket(self.conn, ticket_for_a["id"], self.admin_a["id"])
        )

        ticket_for_b = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        self.assertIsNotNone(
            await repo.assign_ticket(self.conn, ticket_for_b["id"], self.admin_b["id"])
        )

        # После истечения срока (даже до фоновой чистки) назначение снова разрешено.
        await repo.clear_dnd_mode(self.conn, self.admin_a["id"])
        await self._set_dnd(self.admin_a["id"], -60)
        ticket_for_a2 = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        self.assertIsNotNone(
            await repo.assign_ticket(self.conn, ticket_for_a2["id"], self.admin_a["id"])
        )

    async def test_active_panel_owners_exclude_dnd(self) -> None:
        co_owner = await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="CoOwner", role="co_owner"
        )
        await self._set_dnd(co_owner["id"], 3600)
        owners = {int(row["id"]) for row in await repo.get_active_panel_owners(self.conn)}
        self.assertNotIn(co_owner["id"], owners)

    # --- команды ---

    async def test_dnd_command_enables_and_confirms(self) -> None:
        message = FakeMessage(ADMIN_A, "/dnd 30m")
        await cmd_dnd(message)
        self.assertEqual(len(message.answers), 1)
        self.assertIn("Режим DND включён до", message.answers[0])
        self.assertIn("Ты не будешь получать уведомления", message.answers[0])

        row = await repo.get_admin_by_id(self.conn, self.admin_a["id"])
        self.assertEqual(row["is_dnd_active"], 1)
        until = datetime.fromisoformat(str(row["dnd_until"]))
        self.assertAlmostEqual(
            (until - _utc_now()).total_seconds(), 1800, delta=5
        )

    async def test_dnd_invalid_format_keeps_previous_state(self) -> None:
        await self._set_dnd(self.admin_a["id"], 3600)
        before = await repo.get_admin_by_id(self.conn, self.admin_a["id"])

        message = FakeMessage(ADMIN_A, "/dnd часто")
        await cmd_dnd(message)
        self.assertEqual(message.answers[0], "Используй формат: 1h, 30m, 2h")

        after = await repo.get_admin_by_id(self.conn, self.admin_a["id"])
        self.assertEqual(after["is_dnd_active"], before["is_dnd_active"])
        self.assertEqual(after["dnd_until"], before["dnd_until"])

    async def test_dnd_off_clears_mode(self) -> None:
        await self._set_dnd(self.admin_a["id"], 3600)
        message = FakeMessage(ADMIN_A, "/dnd_off")
        await cmd_dnd_off(message)
        self.assertEqual(message.answers[0], "Режим DND выключен. Ты снова в строю")

        row = await repo.get_admin_by_id(self.conn, self.admin_a["id"])
        self.assertEqual(row["is_dnd_active"], 0)
        self.assertIsNone(row["dnd_until"])

    async def test_dnd_command_in_admin_group(self) -> None:
        session = MockSession()
        bot = Bot(token="123456789:test-token-for-tests", session=session)
        dispatcher = build_dispatcher()
        update = Update(
            update_id=7,
            message=Message(
                message_id=7,
                date=datetime.now(timezone.utc),
                chat=Chat(id=GROUP, type="supergroup"),
                from_user=User(id=ADMIN_A, is_bot=False, first_name="Alpha"),
                text="/dnd 2h",
            ),
        )
        await dispatcher.feed_update(bot, update)

        sent_texts = [str(getattr(call, "text", "")) for call in session.sends_to(GROUP)]
        self.assertTrue(any("Режим DND включён до" in text for text in sent_texts))
        row = await repo.get_admin_by_id(self.conn, self.admin_a["id"])
        self.assertEqual(row["is_dnd_active"], 1)

    async def test_dnd_off_when_inactive(self) -> None:
        message = FakeMessage(ADMIN_A, "/dnd_off")
        await cmd_dnd_off(message)
        self.assertEqual(message.answers[0], "Режим DND не активен.")

    # --- авто-выдача ---

    async def test_expiry_cycle_clears_and_notifies(self) -> None:
        await self._set_dnd(self.admin_a["id"], -30)
        bot = FakeBot()

        cleared = await run_dnd_expiry_cycle(bot)

        self.assertEqual(cleared, 1)
        row = await repo.get_admin_by_id(self.conn, self.admin_a["id"])
        self.assertEqual(row["is_dnd_active"], 0)
        self.assertIsNone(row["dnd_until"])
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0][0], ADMIN_A)
        self.assertIn("Ты снова в строю", bot.sent[0][1])

    async def test_expiry_cycle_keeps_future_dnd(self) -> None:
        await self._set_dnd(self.admin_a["id"], 3600)
        bot = FakeBot()

        cleared = await run_dnd_expiry_cycle(bot)

        self.assertEqual(cleared, 0)
        self.assertEqual(bot.sent, [])
        row = await repo.get_admin_by_id(self.conn, self.admin_a["id"])
        self.assertEqual(row["is_dnd_active"], 1)

    # --- списки и права ---

    async def test_owner_list_shows_dnd_until(self) -> None:
        await self._set_dnd(self.admin_a["id"], 3600)
        rows = await repo.list_admins_with_categories(self.conn)
        text = _format_admin_list(rows)
        self.assertIn("Alpha", text)
        self.assertIn("⏳", text)

    async def test_is_admin_command_allowed_filter(self) -> None:
        filter_obj = IsAdminCommandAllowed()

        class Msg:
            def __init__(self, user_id: int) -> None:
                self.from_user = SimpleNamespace(id=user_id)

        self.assertTrue(await filter_obj(Msg(ADMIN_A)))
        self.assertTrue(await filter_obj(Msg(OWNER)))
        self.assertFalse(await filter_obj(Msg(USER)))

    # --- диспетчер: маршрутизация и права ---

    async def test_dnd_commands_through_dispatcher(self) -> None:
        session = MockSession()
        bot = Bot(token="123456789:test-token-for-tests", session=session)
        dispatcher = build_dispatcher()

        def message(update_id: int, text: str) -> Update:
            return Update(
                update_id=update_id,
                message=Message(
                    message_id=update_id,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=ADMIN_A, type="private"),
                    from_user=User(id=ADMIN_A, is_bot=False, first_name="Alpha"),
                    text=text,
                ),
            )

        await dispatcher.feed_update(bot, message(1, "/dnd 30m"))
        sent_texts = [
            str(getattr(call, "text", ""))
            for call in session.sends_to(ADMIN_A)
        ]
        self.assertTrue(any("Режим DND включён до" in text for text in sent_texts))
        row = await repo.get_admin_by_id(self.conn, self.admin_a["id"])
        self.assertEqual(row["is_dnd_active"], 1)

        await dispatcher.feed_update(bot, message(2, "/dnd_off"))
        sent_texts = [str(getattr(call, "text", "")) for call in session.sends_to(ADMIN_A)]
        self.assertTrue(
            any("Ты снова в строю" in text for text in sent_texts)
        )
        row = await repo.get_admin_by_id(self.conn, self.admin_a["id"])
        self.assertEqual(row["is_dnd_active"], 0)


if __name__ == "__main__":
    unittest.main()