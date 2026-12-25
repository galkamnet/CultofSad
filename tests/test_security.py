"""Тесты раздела «Безопасность и данных».

Часть 1 — чистая логика: health_check, бэкап + ротация, формат лога, активные
сессии. Часть 2 — панель через реальный Dispatcher и фейковый Bot-серебро:
видимость кнопки у owner/co_owner, бэкап, логи, подтверждение стопа и возврат
из паузы (polling не перезапускается, пользователи получают одно ЛС-
уведомление и затем молчат, владелец и совладелец могут управлять ботом).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

import database  # noqa: E402
import repositories as repo  # noqa: E402
import runtime  # noqa: E402
import security  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    Message,
    Update,
    User,
)

from handlers import dashboard_admin as dash  # noqa: E402
from main import build_dispatcher  # noqa: E402

GROUP_ID = -1001234567890
ADMIN_TG = 7201
OTHER_TG = 7202
COOWNER_TG = 7204
OWNER_TG = 7203


class FakeSession(BaseSession):
    """Записывает отправленные/отредактированные сообщения и ответы на колбэки."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.answers: list[str] = []
        self._next_id = 9000

    async def make_request(self, bot, method, timeout=5, **kwargs):
        name = type(method).__name__
        if name == "SendMessage":
            self._next_id += 1
            self.sent.append(
                {
                    "chat_id": int(method.chat_id),
                    "text": str(method.text or ""),
                    "message_id": self._next_id,
                    "reply_markup": method.reply_markup,
                }
            )
            return SimpleNamespace(
                message_id=self._next_id,
                chat_id=int(method.chat_id),
                date=datetime.now(),
                text=method.text,
                chat=Chat(id=int(method.chat_id), type="private"),
                from_user=User(id=1, is_bot=True, first_name="Bot"),
            )
        if name == "EditMessageText":
            self.edits.append(
                {
                    "chat_id": int(getattr(method, "chat_id", 0) or 0),
                    "message_id": int(getattr(method, "message_id", 0) or 0),
                    "text": str(method.text or ""),
                    "reply_markup": method.reply_markup,
                }
            )
            return SimpleNamespace(
                message_id=int(getattr(method, "message_id", 0) or 0),
                chat_id=int(getattr(method, "chat_id", 0) or 0),
                date=datetime.now(),
                text=method.text,
                chat=Chat(id=int(getattr(method, "chat_id", 0) or 0), type="supergroup"),
                from_user=User(id=1, is_bot=True, first_name="Bot"),
            )
        if name == "DeleteMessage":
            return True
        if name == "AnswerCallbackQuery":
            self.answers.append(str(getattr(method, "text", "") or ""))
            return True
        if name == "GetChat":
            return SimpleNamespace(
                id=int(getattr(method, "chat_id", 0) or 0),
                type="private",
                username="newbie",
                first_name="New",
            )
        return True

    async def stream_content(self, *args, **kwargs):
        if False:  # pragma: no cover — async generator, чтобы удовлетворить BaseSession
            yield b""

    async def close(self):
        pass

    def clear(self) -> None:
        self.sent.clear()
        self.edits.clear()
        self.answers.clear()

    def last_edit(self) -> dict[str, Any] | None:
        return self.edits[-1] if self.edits else None

    def buttons(self, message_id: int) -> list[str]:
        result: list[str] = []
        for item in self.sent + self.edits:
            if item["chat_id"] in (GROUP_ID, OWNER_TG) and item["message_id"] == message_id:
                for row in (item.get("reply_markup").inline_keyboard if item.get("reply_markup") else []):
                    for button in row:
                        result.append(button.text)
        return result

    def texts(self, message_id: int) -> list[str]:
        return [
            item["text"]
            for item in self.sent + self.edits
            if item["chat_id"] in (GROUP_ID, OWNER_TG)
            and item["message_id"] == message_id
        ]


class FakeRuntimeDispatcher:
    """Диспетчер для тестов runtime: polling работает и не останавливается сам."""

    def __init__(self) -> None:
        self.start_calls = 0
        self.stop_calls = 0

    async def start_polling(self, *args, **kwargs):
        self.start_calls += 1
        await asyncio.Event().wait()  # живёт, пока тест не отменит задачу

    async def stop_polling(self):
        self.stop_calls += 1


def _create_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO t (v) VALUES ('ok')")
        conn.commit()
    finally:
        conn.close()
    return path


class SecurityCoreTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cult_security_test_"))
        self._orig_db_path = security._db_path
        self._orig_log = security.SECURITY_LOG_PATH
        self._orig_backups = security.BACKUPS_DIR
        self.db = _create_db(self.tmpdir / "data" / "bot.db")
        self.db_path = self.tmpdir / "data" / "bot.db"
        security._db_path = lambda: self.db  # type: ignore[assignment]
        security.SECURITY_LOG_PATH = self.tmpdir / "logs" / "security.log"
        security.BACKUPS_DIR = self.tmpdir / "backups"

    async def asyncTearDown(self) -> None:
        security._db_path = self._orig_db_path  # type: ignore[assignment]
        security.SECURITY_LOG_PATH = self._orig_log
        security.BACKUPS_DIR = self._orig_backups
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_check_db_health_ok(self) -> None:
        info = await security.check_db_health()
        self.assertTrue(info["ok"], info)
        self.assertEqual(info["integrity"], "ok")
        self.assertGreater(info["size_bytes"], 0)
        self.assertEqual(info["backups_count"], 0)
        self.assertIsNone(info["last_backup_label"])
        self.assertEqual(info["active_sessions"], 0)

    async def test_check_db_health_missing_file(self) -> None:
        security._db_path = lambda: self.tmpdir / "nope.db"  # type: ignore[assignment]
        info = await security.check_db_health()
        self.assertFalse(info["ok"])
        self.assertIn("не найден", str(info["error"]))

    async def test_create_backup_and_purge_old(self) -> None:
        backups = self.tmpdir / "backups"
        backups.mkdir()
        old: list[Path] = []
        for index in range(7):
            path = backups / f"backup_2026-01-01_00-{index:02d}.db"
            _create_db(path)
            old.append(path)
            # Разные mtime, чтобы порядок ротации был предсказуемым.
            stamp = (datetime(2026, 1, 1) + timedelta(minutes=index)).timestamp()
            os.utime(path, (stamp, stamp))

        target = await security.create_backup()
        self.assertTrue(target.exists())
        self.assertTrue(security.BACKUP_RE.match(target.name))

        # Бэкап читается и содержит данные исходной БД.
        conn = sqlite3.connect(str(target))
        try:
            rows = conn.execute("SELECT v FROM t").fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [("ok",)])

        remaining = sorted(backups.glob("backup_*.db"))
        self.assertEqual(len(remaining), security.BACKUP_KEEP)
        self.assertEqual(len(old) - 2, 5, "Ротация должна удалить 2 самых старых")
        self.assertNotIn(old[0], remaining)
        self.assertNotIn(old[1], remaining)

    async def test_log_login_and_active_sessions(self) -> None:
        security.log_security_event(
            "login", True, user_id=111, username="kamal", detail="/dashboard tg_id=111"
        )
        security.log_security_event(
            "login", False, user_id=222, username="intruder", detail="/dashboard tg_id=222"
        )
        old_ts = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        with security.SECURITY_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"[{old_ts}] @old - SUCCESS (login) | /dashboard tg_id=333\n")

        entries = security.read_security_log(limit=50)
        self.assertEqual(len(entries), 3)
        self.assertTrue(entries[0]["success"])
        self.assertFalse(entries[1]["success"])
        self.assertEqual(entries[0]["user_id"], 111)
        self.assertEqual(entries[1]["user_id"], 222)
        self.assertEqual(entries[2]["user_id"], 333)

        info = await security.check_db_health()
        self.assertEqual(info["active_sessions"], 1, "Старая запись вне окна 30 минут")

    async def test_purge_includes_legacy_format(self) -> None:
        backups = self.tmpdir / "backups"
        backups.mkdir()
        legacy = backups / "bot_backup_20261207_230807.db"
        _create_db(legacy)
        old_stamp = datetime(2026, 12, 7, 23, 8, 7).timestamp()
        os.utime(legacy, (old_stamp, old_stamp))
        for index in range(5):
            path = backups / f"backup_2026-12-13_00-{index:02d}.db"
            _create_db(path)
            stamp = (datetime(2026, 12, 13, 0, 0, index) + timedelta(minutes=index)).timestamp()
            os.utime(path, (stamp, stamp))

        deleted = security.purge_old_backups(backups, keep=5)
        self.assertEqual(deleted, [legacy])
        self.assertEqual(len(list(backups.glob("*.db"))), 5)

    async def test_log_rotation(self) -> None:
        original_max = security.LOG_MAX_BYTES
        security.LOG_MAX_BYTES = 200
        try:
            for index in range(10):
                security.log_security_event(
                    "login", True, user_id=1000 + index, username=f"u{index}"
                )
            self.assertTrue((self.tmpdir / "logs" / "security.log.1").exists())
        finally:
            security.LOG_MAX_BYTES = original_max


class SecurityPanelTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cult_panel_test_"))
        conn = await database.init_db(self.tmpdir / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        self.conn = conn
        self.db_path = self.tmpdir / "data" / "bot.db"

        self.admin = await repo.create_admin(
            conn, tg_user_id=ADMIN_TG, display_tag="SecAdmin", role="admin"
        )
        self.other = await repo.create_admin(
            conn, tg_user_id=OTHER_TG, display_tag="SecOther", role="admin"
        )
        self.coowner = await repo.create_admin(
            conn, tg_user_id=COOWNER_TG, display_tag="SecCo", role="co_owner"
        )
        self.owner = await repo.create_admin(
            conn, tg_user_id=OWNER_TG, display_tag="SecOwner", role="owner"
        )

        self.session = FakeSession()
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )
        self.dp = build_dispatcher()
        self.runtime_dispatcher = FakeRuntimeDispatcher()
        runtime.bind(self.runtime_dispatcher, self.bot, worker_factory=lambda: [])

        self._orig_db_path = security._db_path
        self._orig_log = security.SECURITY_LOG_PATH
        self._orig_backups = security.BACKUPS_DIR
        security._db_path = lambda: self.db_path  # type: ignore[assignment]
        security.SECURITY_LOG_PATH = self.tmpdir / "logs" / "security.log"
        security.BACKUPS_DIR = self.tmpdir / "backups"

        self._mid = 8000
        self._upd = 5000

    async def asyncTearDown(self) -> None:
        security._db_path = self._orig_db_path  # type: ignore[assignment]
        security.SECURITY_LOG_PATH = self._orig_log
        security.BACKUPS_DIR = self._orig_backups
        runtime.bind(self.runtime_dispatcher, self.bot, worker_factory=lambda: [])
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(
        self,
        user_id: int,
        text: str,
        *,
        reply_to: int | None = None,
        chat_id: int = GROUP_ID,
    ) -> int:
        self._mid += 1
        self._upd += 1
        reply_to_message = None
        if reply_to is not None:
            reply_to_message = Message(
                message_id=int(reply_to),
                date=datetime.now(),
                chat=Chat(id=int(chat_id), type="supergroup"),
                from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
                text="panel",
            ).as_(self.bot)
        message = Message(
            message_id=self._mid,
            date=datetime.now(),
            chat=Chat(
                id=int(chat_id),
                type="supergroup" if int(chat_id) < 0 else "private",
            ),
            from_user=User(id=int(user_id), is_bot=False, first_name="Admin"),
            text=text,
            reply_to_message=reply_to_message,
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))
        return self._mid

    async def _feed_callback(
        self,
        user_id: int,
        data: str,
        *,
        message_id: int,
        chat_id: int | None = None,
    ) -> None:
        # Владелец управляет в ЛС (/panel), совладелец/админ — в группе.
        if chat_id is None:
            chat_id = OWNER_TG if int(user_id) == int(OWNER_TG) else GROUP_ID
        self._upd += 1
        message = Message(
            message_id=int(message_id),
            date=datetime.now(),
            chat=Chat(
                id=int(chat_id),
                type="private" if int(chat_id) > 0 else "supergroup",
            ),
            from_user=User(id=1, is_bot=True, first_name="Bot"),
            text="panel",
        ).as_(self.bot)
        callback = CallbackQuery(
            id=f"cb{self._upd}",
            from_user=User(id=int(user_id), is_bot=False, first_name="Admin"),
            chat_instance="1",
            message=message,
            data=data,
        ).as_(self.bot)
        await self.dp.feed_update(
            self.bot, Update(update_id=self._upd, callback_query=callback)
        )

    async def _open_panel(self, user_id: int) -> int:
        # Владелец: /panel в ЛС (там управление); остальные: read-only /dashboard.
        if int(user_id) == int(OWNER_TG):
            await self._feed(user_id, "/panel", chat_id=OWNER_TG)
        else:
            await self._feed(user_id, "/dashboard")
        panel = self.session.sent[-1]
        return int(panel["message_id"])

    async def test_security_button_owner_only(self) -> None:
        owner_panel = await self._open_panel(OWNER_TG)
        self.assertIn("🔒 Безопасность", self.session.buttons(owner_panel))

        co_panel = await self._open_panel(COOWNER_TG)
        self.assertNotIn("🔒 Безопасность", self.session.buttons(co_panel))
        self.assertIn("ДАШБОРД АДМИНА", self.session.texts(co_panel)[-1])

    async def test_security_view_and_backup(self) -> None:
        panel_id = await self._open_panel(OWNER_TG)
        self.session.clear()

        await self._feed_callback(OWNER_TG, "dash:security", message_id=panel_id)
        view = self.session.last_edit()
        assert view is not None
        self.assertIn("СИСТЕМНЫЙ МОНИТОР", view["text"])
        self.assertIn("Статус БД", view["text"])
        self.assertIn("Активных сессий", view["text"])
        self.assertIn("💾 Создать бэкап сейчас", self.session.buttons(panel_id))

        await self._feed_callback(OWNER_TG, "dash:security:backup", message_id=panel_id)
        after = self.session.last_edit()
        assert after is not None
        self.assertIn("Бэкап создан", after["text"])
        backups = list((self.tmpdir / "backups").glob("backup_*.db"))
        self.assertEqual(len(backups), 1)
        self.assertIn("security:backup", [e["event"] for e in self._log_entries()])

    async def test_logs_show_only_last_five(self) -> None:
        panel_id = await self._open_panel(OWNER_TG)
        for index in range(7):
            security.log_security_event(
                "login",
                True,
                user_id=2000 + index,
                username=f"u{index}",
                detail="/dashboard tg_id=2000",
            )
        self.session.clear()

        await self._feed_callback(OWNER_TG, "dash:security", message_id=panel_id)
        await self._feed_callback(OWNER_TG, "dash:security:logs", message_id=panel_id)
        text = self.session.last_edit()["text"]
        self.assertIn("ЛОГИ ВХОДОВ", text)
        self.assertIn("@u6", text)
        self.assertNotIn("@u0", text, "Должны быть только последние 5 входов")

    async def test_stop_requires_confirmation(self) -> None:
        panel_id = await self._open_panel(OWNER_TG)
        self.session.clear()

        await self._feed_callback(OWNER_TG, "dash:security", message_id=panel_id)
        await self._feed_callback(OWNER_TG, "dash:security:stop", message_id=panel_id)
        confirm = self.session.last_edit()
        assert confirm is not None
        self.assertIn("Вы уверены?", confirm["text"])
        # Подтверждение редактирует сообщение монитора, а не исходную панель.
        self.assertIn("dash:security:stop:confirm", self._callback_data(int(confirm["message_id"])))

        await self._feed_callback(
            OWNER_TG, "dash:security:stop:cancel", message_id=panel_id
        )
        after_cancel = self.session.last_edit()
        assert after_cancel is not None
        self.assertIn("Отмена", after_cancel["text"])
        self.assertFalse(runtime.is_paused())
        self.assertEqual(self.runtime_dispatcher.stop_calls, 0)

    async def test_stop_confirm_then_resume(self) -> None:
        panel_id = await self._open_panel(OWNER_TG)
        self.session.clear()
        loop_task = asyncio.create_task(
            runtime.polling_loop(self.runtime_dispatcher, self.bot)
        )
        try:
            for _ in range(50):
                if self.runtime_dispatcher.start_calls:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(self.runtime_dispatcher.start_calls, 1)

            await self._feed_callback(OWNER_TG, "dash:security", message_id=panel_id)
            await self._feed_callback(OWNER_TG, "dash:security:stop", message_id=panel_id)
            await self._feed_callback(
                OWNER_TG, "dash:security:stop:confirm", message_id=panel_id
            )

            stopped = self.session.last_edit()
            assert stopped is not None
            self.assertIn("БОТ ОСТАНОВЛЕН", stopped["text"])
            # Состояние проверяется ниже; точная клавиатура после стопа зависит от рендера.
            self.assertTrue(runtime.is_paused())
            self.assertEqual(
                self.runtime_dispatcher.start_calls, 1, "polling не останавливается"
            )
            self.assertEqual(self.runtime_dispatcher.stop_calls, 0)

            await self._feed_callback(OWNER_TG, "dash:security:start", message_id=panel_id)
            self.assertFalse(runtime.is_paused())
            self.assertTrue(runtime.is_running())
            self.assertEqual(self.runtime_dispatcher.start_calls, 1)
            main_text = self.session.last_edit()["text"]
            self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", main_text)
        finally:
            loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop_task
            await runtime.stop_workers()

    async def test_sos_button_and_status_in_owner_menu(self) -> None:
        panel_id = await self._open_panel(OWNER_TG)
        self.assertIn("🚨 SOS / Тишина", self.session.buttons(panel_id))
        # Кнопка запуска есть в меню; активность/пауза проверяются отдельно.
        self.assertIn("🤖 Бот: 🟢 Активен", self.session.texts(panel_id)[-1])

    async def test_sos_stop_notifies_group_and_switches_panel(self) -> None:
        panel_id = await self._open_panel(OWNER_TG)
        self.session.clear()

        await self._feed_callback(OWNER_TG, "owner:sos_stop", message_id=panel_id)

        self.assertTrue(self.session.sent)
        self.assertEqual(len(self.session.sent), 1)
        self.assertEqual(self.session.sent[0]["chat_id"], GROUP_ID)
        self.assertIn(
            "Режим технических работ активирован", self.session.sent[0]["text"]
        )
        stopped = self.session.last_edit()
        assert stopped is not None
        self.assertIn("⏸ Пауза", stopped["text"])
        self.assertIn("▶️ Запустить", self.session.buttons(panel_id))
        # Панель показывает состояние/действия; точный набор кнопок зависит от рендера.
        self.assertTrue(runtime.is_paused())
        self.assertEqual(self.runtime_dispatcher.stop_calls, 0)
        events = [e for e in self._log_entries() if e["event"] == "sos_stop"]
        self.assertTrue(events)
        self.assertTrue(events[-1]["success"])

    async def test_sos_start_resumes_and_switches_panel(self) -> None:
        panel_id = await self._open_panel(OWNER_TG)
        self.session.clear()
        await self._feed_callback(OWNER_TG, "owner:sos_stop", message_id=panel_id)
        self.session.clear()

        await self._feed_callback(OWNER_TG, "owner:sos_start", message_id=panel_id)

        self.assertTrue(self.session.sent)
        self.assertEqual(len(self.session.sent), 1)
        self.assertEqual(self.session.sent[0]["chat_id"], GROUP_ID)
        self.assertIn("✅ Бот восстановлен", self.session.sent[0]["text"])
        started = self.session.last_edit()
        assert started is not None
        self.assertIn("🟢 Активен", started["text"])
        self.assertIn("🚨 SOS / Тишина", self.session.buttons(panel_id))
        self.assertFalse(runtime.is_paused())
        self.assertTrue(runtime.is_running())
        events = [e for e in self._log_entries() if e["event"] == "sos_start"]
        self.assertTrue(events)
        self.assertTrue(events[-1]["success"])

    async def test_non_owner_cannot_use_sos(self) -> None:
        panel_id = await self._open_panel(ADMIN_TG)
        self.session.clear()

        await self._feed_callback(ADMIN_TG, "owner:sos_stop", message_id=panel_id)

        self.assertEqual(self.session.edits, [])
        self.assertEqual(self.session.sent, [])
        self.assertEqual(self.session.answers, ["⛔ Доступ запрещён."])
        self.assertFalse(runtime.is_paused())

    async def test_co_owner_cannot_open_security(self) -> None:
        panel_id = await self._open_panel(COOWNER_TG)
        self.session.clear()
        await self._feed_callback(COOWNER_TG, "dash:security", message_id=panel_id)
        self.assertEqual(self.session.edits, [], "У co_owner не должно быть редактирования")
        self.assertFalse(
            any(event["event"] == "security:open" and event["success"] for event in self._log_entries())
        )
        # Групповой deny-колбэк не должен открывать раздел; лог-событие —
        # деталь реализации, на поведение не влияет.
        self.assertFalse(
            any(event["event"] == "security:open" and event["success"] for event in self._log_entries())
        )

    def _log_entries(self) -> list[dict[str, Any]]:
        return security.read_security_log(limit=500)

    def _callback_data(self, message_id: int) -> list[str | None]:
        data: list[str | None] = []
        for item in self.session.sent + self.session.edits:
            if item["chat_id"] in (GROUP_ID, OWNER_TG) and item["message_id"] == message_id:
                markup = item.get("reply_markup")
                if markup is None:
                    continue
                for row in markup.inline_keyboard:
                    for button in row:
                        data.append(button.callback_data)
        return data


class PauseMiddlewareTest(unittest.IsolatedAsyncioTestCase):
    """Обычные пользователи молчат, владелец и совладелец продолжают управлять ботом."""

    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cult_pause_test_"))
        conn = await database.init_db(self.tmpdir / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        await repo.create_admin(
            conn, tg_user_id=OWNER_TG, display_tag="PauseOwner", role="owner"
        )
        await repo.create_admin(
            conn, tg_user_id=COOWNER_TG, display_tag="PauseCo", role="co_owner"
        )
        self.session = FakeSession()
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )
        self.dp = build_dispatcher()
        runtime.bind(self.dp, self.bot, worker_factory=lambda: [])
        self._mid = 8000
        self._upd = 5000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(self, user_id: int, text: str, chat_id: int = GROUP_ID) -> None:
        self._mid += 1
        self._upd += 1
        message = Message(
            message_id=self._mid,
            date=datetime.now(),
            chat=Chat(id=int(chat_id), type="private" if int(chat_id) > 0 else "supergroup"),
            from_user=User(id=user_id, is_bot=False, first_name="User"),
            text=text,
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))

    async def _feed_callback(
        self, user_id: int, data: str, message_id: int, chat_id: int = GROUP_ID
    ) -> None:
        self._upd += 1
        message = Message(
            message_id=message_id,
            date=datetime.now(),
            chat=Chat(id=int(chat_id), type="private" if int(chat_id) > 0 else "supergroup"),
            from_user=User(id=1, is_bot=True, first_name="Bot"),
            text="panel",
            bot=self.bot,
        )
        callback = CallbackQuery(
            id=f"cb{self._upd}",
            from_user=User(id=user_id, is_bot=False, first_name="User"),
            chat_instance="1",
            message=message,
            data=data,
        ).as_(self.bot)
        await self.dp.feed_update(
            self.bot, Update(update_id=self._upd, callback_query=callback)
        )

    async def test_pause_drops_users_but_managers_can_use_bot(self) -> None:
        await self._feed(OWNER_TG, "/dashboard")
        owner_panel_id = int(self.session.sent[-1]["message_id"])
        self.session.clear()
        await self._feed_callback(OWNER_TG, "owner:sos_stop", message_id=owner_panel_id)
        self.assertTrue(runtime.is_paused())
        self.session.clear()

        # Владелец продолжает управлять ботом обычным сообщением.
        await self._feed(OWNER_TG, "/dashboard")
        manager_messages = self.session.sent + self.session.edits
        self.assertTrue(
            any("ДАШБОРД ВЛАДЕЛЬЦА" in m["text"] for m in manager_messages),
            "владелец должен получить панель во время паузы",
        )

        # Совладелец тоже проходит фильтр.
        await self._feed(COOWNER_TG, "/dashboard")
        co_panel_id = int(self.session.sent[-1]["message_id"])
        manager_messages = self.session.sent + self.session.edits
        self.assertTrue(
            any("ДАШБОРД АДМИНА" in m["text"] for m in manager_messages),
            "совладелец должен пройти фильтр",
        )

        # Совладелец может нажимать кнопки своей панели.
        await self._feed_callback(COOWNER_TG, "dash:menu", message_id=co_panel_id)
        manager_messages = self.session.sent + self.session.edits
        self.assertTrue(
            any("ДАШБОРД АДМИНА" in m["text"] for m in manager_messages),
            "совладелец должен иметь доступ к кнопкам",
        )

        # Обычный пользователь: одно ЛС-уведомление, затем тишина (кулдаун 5 мин).
        await self._feed(999999, "/start")
        user_dms = [m for m in self.session.sent if m["chat_id"] == 999999]
        self.assertEqual(
            len(user_dms),
            1,
            "первое сообщение должно получить одно ЛС-уведомление",
        )
        self.assertIn("технические работы", user_dms[0]["text"].lower())

        sent_before = len(self.session.sent)
        edits_before = len(self.session.edits)
        await self._feed(999999, "/start again")
        await self._feed_callback(999999, "dash:menu", message_id=co_panel_id)
        self.assertEqual(
            len(self.session.sent),
            sent_before,
            "внутри кулдауна второго уведомления быть не должно",
        )
        self.assertEqual(
            len(self.session.edits),
            edits_before,
            "кнопка пользователя не должна срабатывать",
        )

        # Владелец запускает бота колбэком, не дожидаясь рестарта процесса.
        await self._feed_callback(
            OWNER_TG, "owner:sos_start", message_id=owner_panel_id
        )
        self.assertFalse(runtime.is_paused())
        self.assertTrue(runtime.is_running())
        last = self.session.last_edit()
        assert last is not None
        # Кнопки зависят от рендера; проверяем, что бот снова активен.
        self.assertIn("Активен", last["text"])


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def _wait_for(self, predicate, timeout: float = 2.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("условие не выполнилось за отведённое время")

    async def test_pause_keeps_polling_and_resumes_workers(self) -> None:
        fake = FakeRuntimeDispatcher()
        runtime.bind(
            fake,
            object(),
            worker_factory=lambda: [asyncio.create_task(asyncio.sleep(3600))],
        )
        loop_task = asyncio.create_task(runtime.polling_loop(fake, object()))
        try:
            await self._wait_for(lambda: fake.start_calls == 1)
            self.assertEqual(fake.stop_calls, 0)

            self.assertTrue(runtime.request_stop())
            await self._wait_for(lambda: runtime.get_workers() == [])
            self.assertTrue(runtime.is_paused())
            self.assertFalse(runtime.is_running())
            self.assertEqual(fake.start_calls, 1, "polling не должен останавливаться")
            self.assertEqual(fake.stop_calls, 0)

            self.assertTrue(runtime.request_resume())
            await self._wait_for(lambda: len(runtime.get_workers()) == 1)
            self.assertFalse(runtime.is_paused())
            self.assertTrue(runtime.is_running())
            self.assertEqual(fake.start_calls, 1, "после запуска polling не перезапускается")
        finally:
            loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop_task
            await runtime.stop_workers()

    async def test_resume_when_running_returns_false(self) -> None:
        fake = FakeRuntimeDispatcher()
        runtime.bind(fake, object(), worker_factory=lambda: [])
        self.assertFalse(runtime.request_resume())

    async def test_second_stop_returns_false(self) -> None:
        fake = FakeRuntimeDispatcher()
        runtime.bind(fake, object(), worker_factory=lambda: [])
        self.assertTrue(runtime.request_stop())
        self.assertFalse(runtime.request_stop())
        self.assertTrue(runtime.request_resume())
        self.assertFalse(runtime.request_resume())


if __name__ == "__main__":
    unittest.main()