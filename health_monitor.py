"""Мониторинг здоровья бота и проактивные алерты для владельцев.

Модуль работает в памяти процесса:
- хранит время старта и реестр фоновых asyncio-задач;
- собирает метрики SQLite/диска и быстрые счётчики;
- перехватывает последнюю ERROR-запись логирования;
- отправляет алерты при падении фоновой задачи или превышении размера БД.

Внешние зависимости не добавляются: только стандартная библиотека и
существующие проектные модули database/repositories/config.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable

import aiosqlite

from config import settings
from database import get_conn

HEALTH_CHECK_INTERVAL_SECONDS = 300
DEFAULT_TASK_TICK_SECONDS = 30.0
MAX_ERROR_TEXT = 300
MAX_DB_ERROR_TEXT = 500

# Порядок и подписи фоновых воркеров, создаваемых в main.py.
TASK_ORDER: tuple[str, ...] = (
    "archive",
    "rest",
    "inactive",
    "norm",
    "summons",
    "shadow",
)
TASK_LABELS: dict[str, str] = {
    "archive": "Архивация",
    "rest": "Реестр отдыха",
    "inactive": "Авто-закрытие тикетов",
    "norm": "Отчёты по нормам",
    "summons": "Созывы /call",
    "shadow": "Shadow-синхронизация",
}


class LastCriticalErrorHandler(logging.Handler):
    """Хранит последнюю ERROR-запись: время, имя логгера и текст до 300 символов."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self._lock = threading.Lock()
        self.last_error: tuple[float, str, str] | None = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.levelno < logging.ERROR:
                return
            text = record.getMessage()
            if len(text) > MAX_ERROR_TEXT:
                text = text[: MAX_ERROR_TEXT - 3] + "..."
            with self._lock:
                self.last_error = (time.time(), record.name, text)
        except Exception:  # pragma: no cover - logging handler must never raise
            self.handleError(record)

    def clear(self) -> None:
        with self._lock:
            self.last_error = None


_CRITICAL_ERROR_HANDLER = LastCriticalErrorHandler()
_root_logger = logging.getLogger()
if not any(
    isinstance(handler, LastCriticalErrorHandler)
    for handler in _root_logger.handlers
):
    _root_logger.addHandler(_CRITICAL_ERROR_HANDLER)


def get_last_critical_error() -> tuple[float, str, str] | None:
    """Возвращает (время, логгер, текст) последней ERROR-записи или None."""
    with _CRITICAL_ERROR_HANDLER._lock:
        return _CRITICAL_ERROR_HANDLER.last_error


def clear_last_critical_error() -> None:
    _CRITICAL_ERROR_HANDLER.clear()


def format_last_critical_error() -> str:
    """Форматированный текст последней ошибки; «нет», если ошибок не было."""
    last = get_last_critical_error()
    if last is None:
        return "нет"
    timestamp, logger_name, text = last
    stamp = datetime.fromtimestamp(timestamp).strftime("%d.%m %H:%M")
    return f"[{stamp}] {logger_name}: {text}"


def _plural_tickets(count: int) -> str:
    """Русское склонение для «тикет/тикета/тикетов»."""
    if count % 100 in (11, 12, 13, 14):
        return "тикетов"
    if count % 10 == 1:
        return "тикет"
    if count % 10 in (2, 3, 4):
        return "тикета"
    return "тикетов"


def _plural_messages(count: int) -> str:
    if count % 100 in (11, 12, 13, 14):
        return "сообщений"
    if count % 10 == 1:
        return "сообщение"
    if count % 10 in (2, 3, 4):
        return "сообщения"
    return "сообщений"


def format_uptime(seconds: float) -> str:
    """Короткий uptime: дни/часы/минуты/секунды, без лишних нулей."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}д {hours}ч {minutes}м"
    if hours:
        return f"{hours}ч {minutes}м"
    if minutes:
        return f"{minutes}м"
    return f"{secs}с"


def _format_age(timestamp: float | None) -> str:
    if not timestamp:
        return "—"
    return f"{format_uptime(max(0.0, time.time() - timestamp))} назад"


def _file_size_bytes(path: Path) -> int:
    try:
        return max(0, int(os.path.getsize(path)))
    except OSError:
        return 0


def _db_paths() -> tuple[Path, Path, Path]:
    base = Path(settings.database_path)
    return base, Path(f"{base}-wal"), Path(f"{base}-shm")


def _database_size_bytes() -> tuple[int, int, int, int]:
    """Возвращает (db, wal, shm, total) в байтах; отсутствующие файлы — 0."""
    db_path, wal_path, shm_path = _db_paths()
    db_size = _file_size_bytes(db_path)
    wal_size = _file_size_bytes(wal_path)
    shm_size = _file_size_bytes(shm_path)
    return db_size, wal_size, shm_size, db_size + wal_size + shm_size


def _mb(size: int) -> float:
    return size / (1024 * 1024)


async def _count_rows(conn: aiosqlite.Connection, table: str) -> int:
    """Быстрый COUNT(*); отсутствующая таблица/ошибка даёт 0."""
    try:
        cursor = await conn.execute(f"SELECT COUNT(*) FROM {table}")
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row is not None else 0
    except Exception:
        return 0


@dataclass
class DbStats:
    ok: bool
    error: str | None = None
    db_mb: float = 0.0
    wal_mb: float = 0.0
    shm_mb: float = 0.0
    total_mb: float = 0.0
    tickets: int = 0
    active_tickets: int = 0
    messages: int = 0
    archive: int = 0
    admins: int = 0
    shadow: int = 0


async def _collect_db_stats(conn: aiosqlite.Connection | None) -> DbStats:
    db_size, wal_size, shm_size, total_size = _database_size_bytes()
    stats = DbStats(
        ok=False,
        db_mb=_mb(db_size),
        wal_mb=_mb(wal_size),
        shm_mb=_mb(shm_size),
        total_mb=_mb(total_size),
    )
    if conn is None:
        stats.error = "Соединение SQLite не инициализировано"
        return stats

    try:
        cursor = await conn.execute("SELECT 1")
        await cursor.fetchone()
        await cursor.close()
    except Exception as exc:
        stats.error = f"{type(exc).__name__}: {exc}"[:MAX_DB_ERROR_TEXT]
        return stats

    stats.ok = True
    try:
        stats.tickets = await _count_rows(conn, "tickets")
        stats.active_tickets = await _count_rows(
            conn, "tickets WHERE COALESCE(status, '') != 'closed'"
        )
        stats.messages = await _count_rows(conn, "messages")
        stats.archive = await _count_rows(conn, "tickets_archive")
        stats.admins = await _count_rows(
            conn,
            "admins WHERE is_active = 1 AND role IN ('owner', 'co_owner', 'admin')",
        )
        stats.shadow = await _count_rows(conn, "ticket_shadow_watchers")
    except Exception as exc:  # pragma: no cover - defensive
        stats.error = f"Ошибка счётчиков: {type(exc).__name__}: {exc}"[:MAX_DB_ERROR_TEXT]
    return stats


@dataclass
class TrackedTask:
    key: str
    name: str
    task: asyncio.Task[Any] | None = None
    last_tick_at: float = 0.0
    last_error: str | None = None
    status: str = "running"
    started_at: float = field(default_factory=time.time)
    heartbeat: asyncio.Task[Any] | None = None


class HealthMonitor:
    """Реестр фоновых задач, метрики и алерты."""

    def __init__(self, *, started_at: float | None = None) -> None:
        self.started_at = float(started_at if started_at is not None else time.time())
        self.tasks: dict[str, TrackedTask] = {}
        self._alerted_tasks: set[str] = set()
        self._last_alert_at: dict[str, float] = {}
        self._bot: Any = None

    # --- реестр задач -------------------------------------------------

    def set_bot(self, bot: Any) -> None:
        """Устанавливает бота для немедленных алертов из done-callback."""
        self._bot = bot

    def register_task(
        self,
        key: str,
        coro_or_task: Awaitable[Any] | asyncio.Task[Any],
        *,
        display_name: str | None = None,
        tick_interval: float = DEFAULT_TASK_TICK_SECONDS,
    ) -> asyncio.Task[Any]:
        """Регистрирует фоновую задачу и стартует heartbeat.

        Heartbeat обновляет last_tick_at, пока задача жива; это позволяет
        показывать «тик N назад», не меняя логику самих воркеров.
        """
        if isinstance(coro_or_task, asyncio.Task):
            task = coro_or_task
        else:
            task = asyncio.create_task(coro_or_task, name=str(key))  # type: ignore[arg-type]

        entry = TrackedTask(
            key=str(key),
            name=display_name or TASK_LABELS.get(str(key), str(key)),
            task=task,
            last_tick_at=time.time(),
            started_at=time.time(),
        )
        self.tasks[str(key)] = entry
        task.add_done_callback(lambda done, key=str(key): self._on_task_done(key, done))
        if tick_interval and tick_interval > 0 and not task.done():
            entry.heartbeat = asyncio.create_task(
                self._heartbeat(str(key), float(tick_interval))
            )
        return task

    async def _heartbeat(self, key: str, interval: float) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                entry = self.tasks.get(key)
                if entry is None or entry.task is None or entry.task.done():
                    return
                entry.last_tick_at = time.time()
        except asyncio.CancelledError:
            raise

    def _on_task_done(self, key: str, task: asyncio.Task[Any]) -> None:
        entry = self.tasks.get(key)
        if entry is None:
            return
        entry.task = task
        if entry.heartbeat is not None and not entry.heartbeat.done():
            entry.heartbeat.cancel()

        if task.cancelled():
            entry.status = "stopped"
            entry.last_error = None
            return

        exception = task.exception()
        if exception is not None:
            entry.status = "error"
            entry.last_error = f"{type(exception).__name__}: {exception}"[:MAX_ERROR_TEXT]
            # Если бот ещё не установлен, check_once(bot) отправит алерт сам.
            if self._bot is not None:
                self._alerted_tasks.add(key)
                asyncio.create_task(
                    self._notify_task_failure(key, entry.last_error or "неизвестная ошибка")
                )
        else:
            entry.status = "stopped"
            entry.last_error = None

    def reset(self) -> None:
        """Очищает реестр/алерты (удобно в тестах; в проде не нужен)."""
        for entry in list(self.tasks.values()):
            if entry.heartbeat is not None and not entry.heartbeat.done():
                entry.heartbeat.cancel()
        self.tasks.clear()
        self._alerted_tasks.clear()
        self._last_alert_at.clear()

    # --- счётчики/получатели -----------------------------------------

    async def _owner_ids(self, conn: aiosqlite.Connection | None = None) -> list[int]:
        try:
            connection = conn or get_conn()
            cursor = await connection.execute(
                """
                SELECT tg_user_id
                FROM admins
                WHERE role IN ('owner', 'co_owner')
                  AND COALESCE(is_active, 1) != 0
                ORDER BY tg_user_id ASC
                """
            )
            rows = await cursor.fetchall()
            await cursor.close()
            ids = {int(row[0]) for row in rows if row and row[0] is not None}
        except Exception:
            # Если БД недоступна, всё равно уведомляем owner_ids из env.
            ids = set()
        ids.update(int(item) for item in settings.owner_ids)
        return sorted(ids)


    async def _send_to_owners(self, bot: Any, text: str) -> None:
        if bot is None:
            return
        for owner_id in await self._owner_ids():
            try:
                await bot.send_message(int(owner_id), text)
            except Exception as exc:
                # Один заблокированный получатель не должен ронять алерты.
                logger = logging.getLogger("health_monitor")
                logger.warning(
                    "Не удалось отправить алерт owner=%s: %s", int(owner_id), exc
                )

    # --- алерты ---------------------------------------------------------

    @staticmethod
    def _task_alert_text(key: str, error_text: str) -> str:
        label = TASK_LABELS.get(key, key)
        return (
            f"🚨 Алерт: остановлена фоновая задача {label}\n"
            f"Ошибка: {error_text}\n"
            f"Рекомендуется проверить логи и перезапустить бота."
        )

    @staticmethod
    def _db_alert_text(total_mb: float, limit_mb: int) -> str:
        return (
            "⚠️ Алерт: размер базы данных превысил лимит\n"
            f"Размер: {_mb(int(total_mb * 1024 * 1024)):.1f} МБ "
            f"(лимит {limit_mb} МБ)\n"
            "Рекомендуется проверить архивацию и очистку данных."
        )

    async def _notify_task_failure(self, key: str, error_text: str) -> None:
        await self._send_to_owners(self._bot, self._task_alert_text(key, error_text))

    async def check_once(self, bot: Any = None) -> list[str]:
        """Проверяет падения задач и размер БД; отправляет алерты.

        Возвращает ключи проблем, по которым алерт был отправлен в этом вызове.
        """
        bot = bot or self._bot
        sent: list[str] = []

        # 1. Падение фоновой задачи. Done-callback обычно уже отправил алерт;
        #    здесь обрабатываем случай, когда бот установлен позже.
        for key, entry in list(self.tasks.items()):
            if entry.task is None or not entry.task.done():
                continue
            if entry.task.cancelled():
                continue
            exception = entry.task.exception()
            if exception is None:
                continue
            if key in self._alerted_tasks:
                continue
            self._alerted_tasks.add(key)
            error_text = f"{type(exception).__name__}: {exception}"[:MAX_ERROR_TEXT]
            entry.status = "error"
            entry.last_error = error_text
            if bot is not None:
                await self._send_to_owners(bot, self._task_alert_text(key, error_text))
                sent.append(key)

        # 2. Превышение размера БД с кулдауном.
        if bot is not None:
            _, _, _, total_size = _database_size_bytes()
            limit_mb = max(0, int(settings.health_db_max_mb))
            if limit_mb <= 0:
                exceeded = total_size > 0
            else:
                exceeded = _mb(total_size) > limit_mb
            if exceeded:
                now = time.time()
                cooldown = max(0, int(settings.health_alert_cooldown_minutes)) * 60
                last = self._last_alert_at.get("db_size", 0.0)
                if cooldown <= 0 or now - last >= cooldown:
                    self._last_alert_at["db_size"] = now
                    await self._send_to_owners(
                        bot, self._db_alert_text(_mb(total_size), limit_mb)
                    )
                    sent.append("db_size")
        return sent

    async def run_periodic(
        self,
        bot: Any,
        *,
        interval: float = HEALTH_CHECK_INTERVAL_SECONDS,
    ) -> None:
        """Фоновая проверка раз в HEALTH_CHECK_INTERVAL_SECONDS."""
        while True:
            try:
                await self.check_once(bot)
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.getLogger("health_monitor").exception(
                    "Периодическая проверка здоровья упала"
                )
            await asyncio.sleep(interval)

    # --- отчёт ----------------------------------------------------------

    def _task_line(self, entry: TrackedTask) -> str:
        if entry.task is None or entry.task.done():
            if entry.status == "error":
                return f"• {entry.name}: 🔴 Ошибка: {entry.last_error or 'неизвестная ошибка'}"
            return f"• {entry.name}: 🔴 Остановлена"
        return f"• {entry.name}: 🟢 OK (тик {_format_age(entry.last_tick_at)})"

    def format_report(self, stats: DbStats) -> str:
        if stats.ok:
            db_line = (
                "🗄 База данных: 🟢 Работает "
                f"({stats.db_mb:.1f} МБ / лимит {int(settings.health_db_max_mb)} МБ "
                f"| WAL: {stats.wal_mb:.1f} МБ | SHM: {stats.shm_mb:.1f} МБ)"
            )
        else:
            db_line = (
                "🗄 База данных: 🔴 Недоступна "
                f"({stats.db_mb:.1f} МБ | WAL: {stats.wal_mb:.1f} МБ "
                f"| SHM: {stats.shm_mb:.1f} МБ)"
            )
            if stats.error:
                db_line += f" — {stats.error}"

        lines = [
            "🩺 Состояние системы CULT OF THE SAD",
            "",
            f"⏱ Uptime: {format_uptime(time.time() - self.started_at)}",
            db_line,
            (
                "📊 Основная база: "
                f"{stats.tickets} {_plural_tickets(stats.tickets)} "
                f"({stats.active_tickets} активных) · "
                f"{stats.messages} {_plural_messages(stats.messages)}"
            ),
            f"📦 В архиве: {stats.archive} {_plural_tickets(stats.archive)}",
            f"👥 Команда: {stats.admins} активных · 👁 Shadow: {stats.shadow}",
            "",
            "⚙️ Фоновые задачи:",
        ]

        if not self.tasks:
            for key in TASK_ORDER:
                lines.append(f"• {TASK_LABELS[key]}: ⚪ Не запущена")
        else:
            ordered_keys = [key for key in TASK_ORDER if key in self.tasks]
            ordered_keys.extend(key for key in self.tasks if key not in TASK_ORDER)
            for key in ordered_keys:
                lines.append(self._task_line(self.tasks[key]))
            for key in TASK_ORDER:
                if key not in self.tasks:
                    lines.append(f"• {TASK_LABELS[key]}: ⚪ Не запущена")

        lines.extend(
            [
                "",
                f"⚠️ Последняя ошибка: {format_last_critical_error()}",
            ]
        )
        # HTML-режим: экранируем все динамические/пользовательские фрагменты.
        return html.escape("\n".join(lines), quote=False)


async def build_health_report(
    conn: aiosqlite.Connection | None = None,
    *,
    monitor: HealthMonitor | None = None,
) -> str:
    """Собирает готовый HTML-текст отчёта /health."""
    monitor = monitor or get_health_monitor()
    try:
        connection = conn or get_conn()
    except Exception as exc:
        connection = None
        fallback_error = f"{type(exc).__name__}: {exc}"
    else:
        fallback_error = None

    stats = await _collect_db_stats(connection)
    if not stats.ok and fallback_error is not None:
        stats.error = fallback_error[:MAX_DB_ERROR_TEXT]
    return monitor.format_report(stats)


async def is_owner_allowed(
    conn: aiosqlite.Connection, user_id: int
) -> bool:
    """Активный owner/co_owner по admins либо ID из settings.owner_ids."""
    try:
        cursor = await conn.execute(
            """
            SELECT 1
            FROM admins
            WHERE tg_user_id = ?
              AND role IN ('owner', 'co_owner')
              AND COALESCE(is_active, 1) != 0
            LIMIT 1
            """,
            (int(user_id),),
        )
        row = await cursor.fetchone()
        await cursor.close()
    except Exception:
        return False
    if int(user_id) in settings.owner_ids:
        return True
    return row is not None


# Singleton, используемый main.py и хендлерами /health.
health_monitor = HealthMonitor()


def get_health_monitor() -> HealthMonitor:
    return health_monitor


# Удобные алиасы для тестов/внешнего вызова.
register_task = health_monitor.register_task
check_health = health_monitor.check_once
format_health_report = build_health_report