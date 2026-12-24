"""Раздел «Безопасность и данные»: мониторинг БД, бэкапы, лог входов.

Модуль стоит отдельно от обработчиков, чтобы панель осталась тонкой, а логика
была тестируема без Telegram:

* ``check_db_health()`` — ``PRAGMA integrity_check``, размер файла (с WAL),
  последний бэкап, число активных сессий по логу входов.
* ``create_backup()`` — консистентный снапшот через ``sqlite3.Connection.backup()``
  (копия файла при работающем WAL может отдать неконсистентный снимок), затем
  ротация: остаются последние ``BACKUP_KEEP`` бэкапов.
* ``log_security_event()`` / ``read_security_log()`` — append-only лог
  ``logs/security.log`` в формате ``[время] @user - SUCCESS|FAILURE (event) | detail``.

Все функции, работающие с диском/БД, умеют принимать путь явно — так их можно
проверять на временных файлах, не трогая боевые ``data/bot.db`` и ``backups/``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from config import BASE_DIR, settings

logger = logging.getLogger("security")

SECURITY_LOG_PATH = Path(
    os.getenv("SECURITY_LOG_PATH", str(BASE_DIR / "logs" / "security.log"))
)
BACKUPS_DIR = Path(os.getenv("BACKUP_DIR", str(BASE_DIR / "backups")))

BACKUP_KEEP = 5
LOG_MAX_BYTES = 1_000_000  # 1 МБ — затем ротация в security.log.1
SESSION_WINDOW = timedelta(minutes=30)
BACKUP_RE = re.compile(r"^backup_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}(_\d+)?\.db$")
# Ротация затрагивает и старый формат bot_backup_YYYYMMDD_HHMMSS.db, чтобы
# на диске всегда было не больше BACKUP_KEEP файлов.
BACKUP_LEGACY_RE = re.compile(r"^bot_backup_\d{8}_\d{6}\.db$")

_LOG_RE = re.compile(
    r"^\[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s+"
    r"(?P<who>\S+)\s+-\s+(?P<status>SUCCESS|FAILURE)\s+"
    r"(?:\((?P<event>[^)]*)\))?(?:\s+(?P<detail>.*))?$"
)


# --- Пути и формат --------------------------------------------------------


def _db_path() -> Path:
    """Файл БД из настроек (относительный путь — от корня проекта)."""
    path = Path(settings.database_path)
    return path if path.is_absolute() else BASE_DIR / path


def now_label() -> str:
    """Локальное время для панели и логов (МСК на сервере/у владельца)."""
    return datetime.now().strftime("%d.%m.%Y %H:%M:%S")


def format_size(num_bytes: float | int | None) -> str:
    value = float(num_bytes or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            if unit == "Б":
                return f"{int(value)} Б"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ГБ"


# --- Лог ------------------------------------------------------------------


def log_security_event(
    event: str,
    success: bool,
    *,
    user_id: int | None = None,
    username: str | None = None,
    detail: str | None = None,
) -> None:
    """Дописывает одну запись в ``logs/security.log``.

    Формат строки::

        [2026-12-13 14:00:01] @kamal - SUCCESS (login) | /dashboard tg_id=123

    Ошибка записи не должна ломать панель: только лог в консоль.
    """
    try:
        SECURITY_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if SECURITY_LOG_PATH.exists() and SECURITY_LOG_PATH.stat().st_size >= LOG_MAX_BYTES:
            try:
                SECURITY_LOG_PATH.replace(
                    SECURITY_LOG_PATH.with_name(SECURITY_LOG_PATH.name + ".1")
                )
            except OSError:
                logger.warning("Не удалось ротировать %s", SECURITY_LOG_PATH, exc_info=True)
        who = f"@{username}" if username else (f"id:{user_id}" if user_id is not None else "system")
        line = (
            f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {who} - "
            f"{'SUCCESS' if success else 'FAILURE'} ({event})"
        )
        if detail:
            line += f" | {detail}"
        with SECURITY_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        logger.exception("Не удалось записать security-лог %s", SECURITY_LOG_PATH)


def _parse_line(line: str) -> dict[str, Any] | None:
    match = _LOG_RE.match(line.strip())
    if match is None:
        return None
    try:
        timestamp = datetime.strptime(match.group("ts"), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    who = match.group("who")
    user_id: int | None = None
    if who.startswith("id:"):
        try:
            user_id = int(who[3:])
        except ValueError:
            user_id = None
    else:
        found = re.search(r"tg_id=(\d+)", match.group("detail") or "")
        if found:
            user_id = int(found.group(1))
    status = match.group("status")
    return {
        "ts": timestamp,
        "who": who,
        "status": status,
        "success": status == "SUCCESS",
        "event": match.group("event") or "",
        "detail": (match.group("detail") or "").lstrip("| ").strip(),
        "user_id": user_id,
    }


def read_security_log(
    limit: int = 200, path: Path | str | None = None
) -> list[dict[str, Any]]:
    """Последние ``limit`` корректных записей лога (в порядке появления)."""
    target = Path(path) if path is not None else SECURITY_LOG_PATH
    try:
        if not target.exists():
            return []
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        logger.exception("Не удалось прочитать security-лог %s", target)
        return []
    # Часть строк может быть недописанной — берём запас и фильтруем.
    raw_lines = text.splitlines()[-max(1, int(limit) * 2) :]
    entries = [entry for entry in map(_parse_line, raw_lines) if entry is not None]
    return entries[-int(limit) :] if limit else entries


async def _count_active_sessions() -> int:
    cutoff = datetime.now() - SESSION_WINDOW
    users = {
        int(entry["user_id"])
        for entry in read_security_log(limit=500)
        if entry["event"] == "login"
        and entry["success"]
        and entry["user_id"] is not None
        and entry["ts"] >= cutoff
    }
    return len(users)


# --- БД -------------------------------------------------------------------


def _db_health_sync(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "integrity": "n/a",
        "size_bytes": 0,
        "wal_bytes": 0,
        "error": None,
    }
    if not path.exists():
        result["error"] = f"Файл базы не найден: {path}"
        return result
    try:
        result["size_bytes"] = path.stat().st_size
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.exists():
                result["wal_bytes"] += sidecar.stat().st_size
        conn = sqlite3.connect(str(path), timeout=10)
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            rows = [str(row[0]) for row in conn.execute("PRAGMA integrity_check")]
        finally:
            conn.close()
        result["integrity"] = "ok" if rows and all(row == "ok" for row in rows) else "; ".join(rows[:3])
        result["ok"] = result["integrity"] == "ok"
        if not result["ok"]:
            result["error"] = f"integrity_check: {result['integrity']}"
    except Exception as exc:  # noqa: BLE001 — отдаём причину в панель, не падаем
        result["error"] = str(exc) or exc.__class__.__name__
    return result


def _create_backup_sync(path: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    target = dest_dir / f"backup_{stamp}.db"
    suffix = 1
    while target.exists():
        target = dest_dir / f"backup_{stamp}_{suffix}.db"
        suffix += 1
    source = sqlite3.connect(str(path), timeout=10)
    destination = sqlite3.connect(str(target))
    try:
        source.backup(destination)
        destination.commit()
        row = destination.execute("PRAGMA integrity_check").fetchone()
        if row is None or str(row[0]) != "ok":
            raise RuntimeError(f"integrity_check бэкапа: {row}")
    finally:
        destination.close()
        source.close()
    return target


def _backup_files(dest: Path) -> list[Path]:
    """Все бэкапы известных форматов в папке (по имени, не по mtime)."""
    if not dest.exists():
        return []
    return [
        path
        for path in dest.glob("*.db")
        if path.is_file()
        and (BACKUP_RE.match(path.name) or BACKUP_LEGACY_RE.match(path.name))
    ]


def purge_old_backups(
    backups_dir: Path | str | None = None, *, keep: int = BACKUP_KEEP
) -> list[Path]:
    """Оставляет ``keep`` последних бэкапов, удаляет остальные. Возвращает удалённые."""
    dest = Path(backups_dir) if backups_dir is not None else BACKUPS_DIR
    backups = _backup_files(dest)
    backups.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    deleted: list[Path] = []
    for path in backups[max(0, keep) :]:
        try:
            path.unlink()
            deleted.append(path)
        except OSError:
            logger.warning("Не удалось удалить старый бэкап %s", path, exc_info=True)
    return deleted


async def check_db_health(
    db_path: Path | str | None = None,
    backups_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Снимок состояния БД для раздела «Безопасность».

    Возвращает словарь: ``ok``, ``integrity``, ``size_bytes``, ``wal_bytes``,
    ``error``, ``backups_count``, ``last_backup_label``, ``active_sessions``.
    """
    path = Path(db_path) if db_path is not None else _db_path()
    dest = Path(backups_dir) if backups_dir is not None else BACKUPS_DIR
    info = await asyncio.to_thread(_db_health_sync, path)
    backups: list[Path] = []
    if dest.exists():
        try:
            backups = sorted(
                _backup_files(dest),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            logger.warning("Не удалось посмотреть бэкапы в %s", dest, exc_info=True)
    info["backups_count"] = len(backups)
    info["last_backup_label"] = (
        datetime.fromtimestamp(backups[0].stat().st_mtime).strftime("%d.%m.%Y %H:%M")
        if backups
        else None
    )
    info["active_sessions"] = await _count_active_sessions()
    info["ok"] = bool(info.get("ok")) and path.exists()
    return info


async def create_backup(
    db_path: Path | str | None = None,
    backups_dir: Path | str | None = None,
    *,
    keep: int = BACKUP_KEEP,
) -> Path:
    """Создаёт бэкап и оставляет только ``keep`` последних. Возвращает путь файла."""
    path = Path(db_path) if db_path is not None else _db_path()
    dest = Path(backups_dir) if backups_dir is not None else BACKUPS_DIR
    if not path.exists():
        raise FileNotFoundError(f"Файл базы не найден: {path}")
    target = await asyncio.to_thread(_create_backup_sync, path, dest)
    deleted = await asyncio.to_thread(purge_old_backups, dest, keep=keep)
    if deleted:
        logger.info("[BACKUP] Удалено старых бэкапов: %s", len(deleted))
    return target