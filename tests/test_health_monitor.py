"""Тесты мониторинга здоровья /health и проактивных алертов."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.exceptions import TelegramBadRequest  # noqa: E402
from aiogram.methods import EditMessageText  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from config import (  # noqa: E402
    DEFAULT_HEALTH_ALERT_COOLDOWN_MINUTES,
    DEFAULT_HEALTH_DB_MAX_MB,
    settings,
)
from health_handlers import health_command, health_refresh  # noqa: E402
from health_monitor import (  # noqa: E402
    HealthMonitor,
    build_health_report,
    clear_last_critical_error,
    format_last_critical_error,
    get_last_critical_error,
    get_health_monitor,
)

OWNER_TG = 5101
CO_OWNER_TG = 5102
ADMIN_TG = 5103
USER_TG = 5104
ENV_OWNER_TG = 5105
INACTIVE_OWNER_TG = 5106
GROUP_ID = -1009999999999


class ScriptedSession(BaseSession):
    """Заглушка Telegram API: записывает вызовы и не сетует."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []

    async def make_request(self, bot_instance, method, timeout=5, **kwargs):
        self.calls.append(method)
        name = type(method).__name__
        if name in {"SendMessage", "EditMessageText", "AnswerCallbackQuery"}:
            return SimpleNamespace(message_id=9000 + len(self.calls))
        return True

    async def stream_content(self, *args, **kwargs):
        return None

    async def close(self):
        pass

    def named(self, name: str) -> list[object]:
        return [call for call in self.calls if type(call).__name__ == name]

    def sends_to(self, chat_id: int) -> list[object]:
        return [
            call
            for call in self.named("SendMessage")
            if int(getattr(call, "chat_id", 0)) == int(chat_id)
        ]

    def texts_to(self, chat_id: int) -> list[str]:
        return [str(getattr(call, "text", "") or "") for call in self.sends_to(chat_id)]


class HealthMonitorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self._saved_owner_ids = settings.owner_ids
        self._saved_db_max = settings.health_db_max_mb
        self._saved_cooldown = settings.health_alert_cooldown_minutes
        self._saved_db_path = settings.database_path
        settings.owner_ids = []
        settings.health_db_max_mb = DEFAULT_HEALTH_DB_MAX_MB
        settings.health_alert_cooldown_minutes = DEFAULT_HEALTH_ALERT_COOLDOWN_MINUTES

        self.tmpdir = tempfile.mkdtemp(prefix="cult_health_test_")
        db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(db_path)
        settings.database_path = str(db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self.owner = await repo.create_admin(
            self.conn, tg_user_id=OWNER_TG, display_tag="HealthOwner", role="owner"
        )
        self.co_owner = await repo.create_admin(
            self.conn, tg_user_id=CO_OWNER_TG, display_tag="HealthCo", role="co_owner"
        )
        self.admin = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="HealthAdmin", role="admin"
        )
        self.inactive_owner = await repo.create_admin(
            self.conn,
            tg_user_id=INACTIVE_OWNER_TG,
            display_tag="HealthOff",
            role="owner",
        )
        await self.conn.execute(
            "UPDATE admins SET is_active = 0 WHERE tg_user_id = ?",
            (INACTIVE_OWNER_TG,),
        )
        await self.conn.commit()

        self.user = await repo.ensure_user(self.conn, USER_TG)
        self.category = await repo.get_category_by_slug(self.conn, "support")

        self.session = ScriptedSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.monitor = get_health_monitor()
        self.monitor.reset()
        self._background_tasks: list[asyncio.Task] = []

    async def asyncTearDown(self) -> None:
        for task in self._background_tasks:
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        self.monitor.reset()
        settings.owner_ids = self._saved_owner_ids
        settings.health_db_max_mb = self._saved_db_max
        settings.health_alert_cooldown_minutes = self._saved_cooldown
        settings.database_path = self._saved_db_path
        clear_last_critical_error()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- helpers ---

    def _message(self, user_id: int, text: str = "/health") -> Message:
        message = Message(
            message_id=1000 + len(self.session.calls),
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="User"),
            text=text,
        )
        return message.as_(self.bot)

    def _group_message(self, user_id: int) -> Message:
        message = Message(
            message_id=2000 + len(self.session.calls),
            date=datetime.now(timezone.utc),
            chat=Chat(id=GROUP_ID, type="group"),
            from_user=User(id=user_id, is_bot=False, first_name="User"),
            text="/health",
        )
        return message.as_(self.bot)

    def _callback(self, user_id: int, data: str = "health:refresh") -> CallbackQuery:
        message = Message(
            message_id=3000 + len(self.session.calls),
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="User"),
            text="старый отчёт",
        )
        callback = CallbackQuery(
            id="cb-health",
            from_user=User(id=user_id, is_bot=False, first_name="User"),
            chat_instance="chat-instance",
            data=data,
            message=message.as_(self.bot),
        )
        return callback.as_(self.bot)

    async def _ticket(self, *, status: str = "open", messages: int = 1) -> dict:
        user = await repo.ensure_user(self.conn, USER_TG)
        ticket = await repo.create_ticket(
            self.conn,
            user_id=int(user["id"]),
            category_id=int(self.category["id"]),
        )
        ticket_id = int(ticket["id"])
        if status != "open":
            await self.conn.execute(
                "UPDATE tickets SET status = ?, closed_at = ? WHERE id = ?",
                (status, int(time.time()), ticket_id),
            )
            await self.conn.commit()
        for index in range(messages):
            await repo.insert_message(
                self.conn,
                ticket_id=ticket_id,
                sender_type="user",
                tg_chat_id=USER_TG,
                tg_message_id=5000 + index,
                kind="text",
                text=f"message {index}",
            )
        return await repo.get_ticket_details(self.conn, ticket_id)

    async def _archive_one(self, ticket_id: int) -> None:
        await database._ensure_tickets_archive_table(self.conn)
        await self.conn.execute(
            """
            INSERT INTO tickets_archive (
                id, public_ref, user_id, category_id, status, assigned_admin_id,
                created_at, closed_at, closed_reason, inactive_prompt_sent_at,
                inactive_snoozed_until, archived_at
            )
            SELECT id, public_ref, user_id, category_id, status, assigned_admin_id,
                   created_at, closed_at, closed_reason, inactive_prompt_sent_at,
                   inactive_snoozed_until, CURRENT_TIMESTAMP
            FROM tickets WHERE id = ?
            """,
            (int(ticket_id),),
        )
        await self.conn.commit()

    def _start_task(self, key: str, coro, *, tick: float = 1000.0):
        task = self.monitor.register_task(key, coro, tick_interval=tick)
        self._background_tasks.append(task)
        return task

    # --- конфиг/формат ---

    def test_health_defaults(self) -> None:
        self.assertEqual(DEFAULT_HEALTH_DB_MAX_MB, 1000)
        self.assertEqual(DEFAULT_HEALTH_ALERT_COOLDOWN_MINUTES, 60)

    async def test_report_counts_uptime_and_tasks(self) -> None:
        await self._ticket(status="open", messages=2)
        closed = await self._ticket(status="closed", messages=1)
        await self._archive_one(int(closed["id"]))
        monitor = get_health_monitor()
        monitor.started_at = time.time() - (2 * 86400 + 14 * 3600 + 35 * 60 + 7)
        for key in ("archive", "rest", "inactive", "norm", "summons", "shadow"):
            self._start_task(key, asyncio.sleep(10000))

        text = await build_health_report(self.conn, monitor=monitor)

        self.assertIn("⏱ Uptime: 2д 14ч 35м", text)
        self.assertIn("🟢 Работает", text)
        self.assertIn("лимит 1000 МБ", text)
        self.assertIn("WAL:", text)
        self.assertIn("SHM:", text)
        self.assertIn("2 тикета (1 активных) · 3 сообщения", text)
        self.assertIn("1 тикет", text)  # архив
        self.assertIn("3 активных", text)
        self.assertIn("👁 Shadow: 0", text)
        for label in (
            "Архивация",
            "Реестр отдыха",
            "Авто-закрытие тикетов",
            "Отчёты по нормам",
            "Созывы /call",
            "Shadow-синхронизация",
        ):
            self.assertIn(f"• {label}: 🟢 OK", text)
        self.assertIn("Последняя ошибка: нет", text)

    async def test_report_lists_all_known_tasks_when_unregistered(self) -> None:
        text = await build_health_report(self.conn, monitor=get_health_monitor())
        for label in (
            "Архивация",
            "Реестр отдыха",
            "Авто-закрытие тикетов",
            "Отчёты по нормам",
            "Созывы /call",
            "Shadow-синхронизация",
        ):
            self.assertIn(f"• {label}: ⚪ Не запущена", text)

    async def test_report_db_unavailable(self) -> None:
        class BrokenConn:
            async def execute(self, query):
                raise RuntimeError("boom: database is locked")

        monitor = HealthMonitor(started_at=time.time() - 60)
        text = await build_health_report(BrokenConn(), monitor=monitor)

        self.assertIn("🔴 Недоступна", text)
        self.assertIn("boom: database is locked", text)

    # --- logging handler ---

    async def test_critical_error_handler(self) -> None:
        clear_last_critical_error()
        logging.getLogger("health.test").error("boom %s", "x")

        last = get_last_critical_error()
        self.assertIsNotNone(last)
        timestamp, logger_name, text = last
        self.assertGreater(timestamp, 0)
        self.assertEqual(logger_name, "health.test")
        self.assertIn("boom x", text)
        self.assertIn("[", format_last_critical_error())
        self.assertIn("health.test", format_last_critical_error())
        self.assertIn("boom x", format_last_critical_error())

    # --- /health доступ ---

    async def test_health_command_allowed_for_owner_and_co_owner(self) -> None:
        for user_id in (OWNER_TG, CO_OWNER_TG):
            await health_command(self._message(user_id), self.bot)
            texts = self.session.texts_to(user_id)
            self.assertTrue(any("🩺 Состояние системы" in text for text in texts))

    async def test_health_command_denied_for_admin_and_user(self) -> None:
        for user_id in (ADMIN_TG, USER_TG):
            await health_command(self._message(user_id), self.bot)
            texts = self.session.texts_to(user_id)
            self.assertTrue(any("только владельцу" in text for text in texts))
            self.assertFalse(any("🩺 Состояние системы" in text for text in texts))

    async def test_health_command_allows_env_owner_and_denies_inactive_owner(self) -> None:
        settings.owner_ids = [ENV_OWNER_TG]
        await health_command(self._message(ENV_OWNER_TG), self.bot)
        self.assertTrue(
            any("🩺 Состояние системы" in text for text in self.session.texts_to(ENV_OWNER_TG))
        )

        await health_command(self._message(INACTIVE_OWNER_TG), self.bot)
        texts = self.session.texts_to(INACTIVE_OWNER_TG)
        self.assertTrue(any("только владельцу" in text for text in texts))
        self.assertFalse(any("🩺 Состояние системы" in text for text in texts))

    async def test_health_command_group_hint(self) -> None:
        await health_command(self._group_message(OWNER_TG), self.bot)
        texts = self.session.texts_to(GROUP_ID)
        self.assertTrue(any("только в личных сообщениях" in text for text in texts))
        self.assertFalse(any("🩺 Состояние системы" in text for text in texts))

    async def test_health_refresh_updates_message(self) -> None:
        callback = self._callback(OWNER_TG)
        await health_refresh(callback, self.bot)

        edits = self.session.named("EditMessageText")
        self.assertEqual(len(edits), 1)
        self.assertIn("🩺 Состояние системы", str(getattr(edits[0], "text", "")))
        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(answers)

    async def test_health_report_includes_last_error(self) -> None:
        clear_last_critical_error()
        logging.getLogger("health.report").error("detail %s", "value")

        text = await build_health_report(self.conn, monitor=get_health_monitor())
        self.assertIn("health.report", text)
        self.assertIn("detail value", text)

    async def test_health_refresh_denied_for_admin(self) -> None:
        callback = self._callback(ADMIN_TG)
        await health_refresh(callback, self.bot)

        self.assertEqual(self.session.named("EditMessageText"), [])
        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(answers)
        self.assertTrue(
            any("Нет доступа" in str(getattr(call, "text", "")) for call in answers)
        )

    async def test_health_refresh_not_modified_is_handled(self) -> None:
        async def edit_text(*args, **kwargs):
            raise TelegramBadRequest(
                method=EditMessageText(chat_id=1, message_id=2, text="x"),
                message="Bad Request: message is not modified: specified new message content and reply markup are the same",
            )

        callback = self._callback(OWNER_TG)
        with patch.object(Message, "edit_text", new=AsyncMock(side_effect=edit_text)):
            await health_refresh(callback, self.bot)

        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(answers)

    # --- авто-алерты ---

    async def test_task_failure_alert(self) -> None:
        monitor = HealthMonitor()
        monitor.set_bot(self.bot)

        async def fail():
            await asyncio.sleep(0)
            raise RuntimeError("boom: background task")

        task = monitor.register_task("summons", fail(), tick_interval=100)
        self._background_tasks.append(task)
        await asyncio.sleep(0.2)

        texts = [
            text
            for chat_id in (OWNER_TG, CO_OWNER_TG)
            for text in self.session.texts_to(chat_id)
        ]
        self.assertTrue(
            any(
                "🚨 Алерт: остановлена фоновая задача Созывы /call" in text
                and "RuntimeError: boom: background task" in text
                for text in texts
            )
        )
        # Админ и обычный пользователь не получают алерт.
        self.assertFalse(
            any("Алерт: остановлена фоновая задача" in text for text in self.session.texts_to(ADMIN_TG))
        )
        self.assertFalse(
            any("Алерт: остановлена фоновая задача" in text for text in self.session.texts_to(USER_TG))
        )

    async def test_db_size_alert_and_cooldown(self) -> None:
        monitor = HealthMonitor()
        monitor.set_bot(self.bot)
        settings.health_db_max_mb = 0
        settings.health_alert_cooldown_minutes = 60

        sent_first = await monitor.check_once(self.bot)
        self.assertIn("db_size", sent_first)
        sent_second = await monitor.check_once(self.bot)
        self.assertEqual(sent_second, [])

        texts = [
            text
            for chat_id in (OWNER_TG, CO_OWNER_TG)
            for text in self.session.texts_to(chat_id)
        ]
        self.assertTrue(
            any(
                "размер базы данных превысил лимит" in text
                and "лимит 0 МБ" in text
                for text in texts
            )
        )
        self.assertFalse(
            any("размер базы данных превысил лимит" in text for text in self.session.texts_to(ADMIN_TG))
        )


if __name__ == "__main__":
    unittest.main()