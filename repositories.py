"""Запросы к SQLite для основного моста пользователь <-> админы.

Модуль содержит только работу с БД: без Telegram-объектов и бизнес-правил
отправки сообщений. Хендлеры комбинируют эти функции с отправкой через Bot API.
"""

from __future__ import annotations

import html
import json
import re
import secrets
import sqlite3
import string
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from config import OWNER_TIMEZONE, settings
from db_lock import db_lock
from models import normalize_tag_for_storage, normalize_tag_key
from periods import MSK, msk_date, msk_period_bounds, msk_week_bounds
from utils import _field, parse_tg_username

_PUBLIC_REF_ALPHABET = string.ascii_letters + string.digits

PRIORITY_VALUES = (0, 1, 2)
FEEDBACK_RATINGS = (1, 2, 3)
FEEDBACK_COMMENT_MAX_LENGTH = 1000
OWNER_NOTE_MAX_LENGTH = 4000


async def _fetchone(conn: aiosqlite.Connection, query: str, *params: Any) -> Any:
    """Выполняет запрос и возвращает первую строку (или None), коммитит запись."""
    async with db_lock():
        cursor = await conn.execute(query, params)
        row = await cursor.fetchone()
        await conn.commit()
        return row


async def _fetchall(conn: aiosqlite.Connection, query: str, *params: Any) -> list[Any]:
    """Выполняет запрос и возвращает все строки."""
    async with db_lock():
        cursor = await conn.execute(query, params)
        return await cursor.fetchall()


async def _fetchval(conn: aiosqlite.Connection, query: str, *params: Any) -> Any:
    """Выполняет запрос и возвращает первую колонку первой строки (или None)."""
    row = await _fetchone(conn, query, *params)
    return row[0] if row is not None else None


def _dt_text(value: datetime | None) -> str | None:
    """Naive datetime -> текст, совместимый с CURRENT_TIMESTAMP в SQLite."""
    return value.strftime("%Y-%m-%d %H:%M:%S") if value is not None else None


def _utc_naive(moment: datetime | None) -> datetime:
    """Naive UTC; naive-вход считается UTC (как в существующем коде)."""
    if moment is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


async def _execute(conn: aiosqlite.Connection, query: str, *params: Any) -> None:
    """Выполняет запись без возвращаемой строки и коммитит её."""
    async with db_lock():
        await conn.execute(query, params)
        await conn.commit()


def make_public_ref() -> str:
    """Генерирует публичный slug тикета вида t_xYzAbC12."""
    return "t_" + "".join(secrets.choice(_PUBLIC_REF_ALPHABET) for _ in range(8))


def _normalize_username(username: str | None) -> str | None:
    if not username:
        return None
    value = str(username).strip().lstrip("@")
    return value or None


async def ensure_user(
    conn: aiosqlite.Connection,
    tg_user_id: int,
    *,
    first_name: str | None = None,
    last_name: str | None = None,
) -> aiosqlite.Row:
    """Создаёт пользователя при первом обращении и возвращает его запись.

    Имя и фамилия сохраняются, чтобы заголовок тикета мог показывать
    человеческий ярлык вместо технического public_ref.
    """
    normalized_first = " ".join(str(first_name or "").split())[:64] or None
    normalized_last = " ".join(str(last_name or "").split())[:64] or None
    return await _fetchone(
        conn,
        """
        INSERT INTO users (tg_user_id, first_name, last_name)
        VALUES (?, ?, ?)
        ON CONFLICT (tg_user_id) DO UPDATE SET
            tg_user_id = EXCLUDED.tg_user_id,
            is_bot_blocked = 0,
            first_name = COALESCE(EXCLUDED.first_name, users.first_name),
            last_name = COALESCE(EXCLUDED.last_name, users.last_name)
        RETURNING *
        """,
        tg_user_id,
        normalized_first,
        normalized_last,
    )


async def get_user_by_tg_id(conn: aiosqlite.Connection, tg_user_id: int) -> aiosqlite.Row | None:
    """Возвращает пользователя по Telegram ID."""
    return await _fetchone(conn, "SELECT * FROM users WHERE tg_user_id = ?", tg_user_id)


async def get_user_by_id(conn: aiosqlite.Connection, user_id: int) -> aiosqlite.Row | None:
    """Возвращает пользователя по внутреннему id (users.id)."""
    return await _fetchone(conn, "SELECT * FROM users WHERE id = ?", int(user_id))


async def get_user_by_telegram_username(
    conn: aiosqlite.Connection, username: str | None
) -> aiosqlite.Row | None:
    """Возвращает пользователя по Telegram username без учёта регистра.

    Telegram не даёт гарантировать уникальность ников внутри бота, поэтому
    при дубле берётся самая свежая запись (max id).
    """
    target = _normalize_username(username)
    if target is None:
        return None
    return await _fetchone(
        conn,
        "SELECT * FROM users WHERE username COLLATE NOCASE = ? ORDER BY id DESC LIMIT 1",
        target,
    )


async def list_categories(
    conn: aiosqlite.Connection, *, include_inactive: bool = False
) -> list[aiosqlite.Row]:
    """Возвращает активные категории; с include_inactive=True — все категории."""
    if include_inactive:
        return await _fetchall(conn, "SELECT * FROM categories ORDER BY id ASC")
    return await _fetchall(
        conn,
        "SELECT * FROM categories WHERE COALESCE(is_active, 1) != 0 ORDER BY id ASC",
    )


async def get_category_by_slug(conn: aiosqlite.Connection, slug: str) -> aiosqlite.Row | None:
    """Возвращает категорию по slug."""
    return await _fetchone(conn, "SELECT * FROM categories WHERE slug = ?", slug)


# --- Библиотека ресурсов (закрытая админская панель) ---


async def list_resource_categories(
    conn: aiosqlite.Connection, *, include_inactive: bool = False
) -> list[aiosqlite.Row]:
    """Возвращает категории библиотеки ресурсов; с include_inactive=True — все."""
    if include_inactive:
        return await _fetchall(
            conn, "SELECT * FROM resource_categories ORDER BY id ASC"
        )
    return await _fetchall(
        conn,
        "SELECT * FROM resource_categories "
        "WHERE COALESCE(is_active, 1) != 0 ORDER BY id ASC",
    )


async def get_resource_category(
    conn: aiosqlite.Connection, category_id: int
) -> aiosqlite.Row | None:
    """Возвращает категорию библиотеки ресурсов по id."""
    return await _fetchone(
        conn, "SELECT * FROM resource_categories WHERE id = ?", int(category_id)
    )


async def add_resource(
    conn: aiosqlite.Connection, *, category: str, content: str
) -> aiosqlite.Row:
    """Сохраняет ресурс в категорию и возвращает его запись."""
    return await _fetchone(
        conn,
        "INSERT INTO resources (category, content) VALUES (?, ?) RETURNING *",
        category,
        content,
    )


async def list_resources(
    conn: aiosqlite.Connection, category: str, *, limit: int = 100
) -> list[aiosqlite.Row]:
    """Возвращает ресурсы категории от новых к старым."""
    return await _fetchall(
        conn,
        "SELECT * FROM resources WHERE category = ? "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        category,
        int(limit),
    )


async def get_resource(
    conn: aiosqlite.Connection, resource_id: int
) -> aiosqlite.Row | None:
    """Возвращает ресурс по id."""
    return await _fetchone(
        conn, "SELECT * FROM resources WHERE id = ?", int(resource_id)
    )


async def delete_resource(conn: aiosqlite.Connection, resource_id: int) -> bool:
    """Удаляет ресурс. True, если строку удалили."""
    async with db_lock():
        cursor = await conn.execute(
            "DELETE FROM resources WHERE id = ?", (int(resource_id),)
        )
        await conn.commit()
        return cursor.rowcount > 0


# --- Персональные горячие клавиши админов ---

MAX_HOTKEY_TRIGGER_LENGTH = 64
MAX_HOTKEY_CONTENT_LENGTH = 4000

# «!» + 1–63 непробельных символа: итого 2–64, без пробелов внутри.
_HOTKEY_TRIGGER_RE = re.compile(r"!\S{1,63}", re.UNICODE)


def normalize_hotkey_trigger(trigger: str) -> str:
    """Возвращает триггер в casefold-регистре или бросает ValueError.

    Триггер должен начинаться с «!» и быть одним словом: многословные
    триггеры опасны, потому что сопоставление по префиксу съест хвост
    сообщения.
    """
    value = str(trigger).strip().casefold()
    if not _HOTKEY_TRIGGER_RE.fullmatch(value):
        raise ValueError(
            "Триггер должен начинаться с «!», быть одним словом "
            "и длиной 2–64 символа"
        )
    return value


async def add_hotkey(
    conn: aiosqlite.Connection,
    *,
    admin_id: int,
    trigger: str,
    content: str,
) -> aiosqlite.Row:
    """Создаёт персональный хоткей. Триггер хранится в нижнем регистре."""
    normalized_trigger = normalize_hotkey_trigger(trigger)
    value = str(content).strip()
    if not value:
        raise ValueError("Текст хоткея не может быть пустым")
    if len(value) > MAX_HOTKEY_CONTENT_LENGTH:
        raise ValueError(
            f"Текст хоткея длиннее {MAX_HOTKEY_CONTENT_LENGTH} символов"
        )
    return await _fetchone(
        conn,
        "INSERT INTO admin_hotkeys (admin_id, trigger, content) "
        "VALUES (?, ?, ?) RETURNING *",
        int(admin_id),
        normalized_trigger,
        value,
    )


async def list_hotkeys(
    conn: aiosqlite.Connection, admin_id: int
) -> list[aiosqlite.Row]:
    """Возвращает хоткеи админа по алфавиту триггеров."""
    return await _fetchall(
        conn,
        "SELECT * FROM admin_hotkeys WHERE admin_id = ? "
        "ORDER BY trigger ASC",
        int(admin_id),
    )


async def get_hotkey(
    conn: aiosqlite.Connection, hotkey_id: int, admin_id: int
) -> aiosqlite.Row | None:
    """Возвращает хоткей только своему владельцу (или None)."""
    return await _fetchone(
        conn,
        "SELECT * FROM admin_hotkeys WHERE id = ? AND admin_id = ?",
        int(hotkey_id),
        int(admin_id),
    )


async def get_hotkey_by_trigger(
    conn: aiosqlite.Connection, admin_id: int, trigger: str
) -> aiosqlite.Row | None:
    """Проверяет занятость триггера у админа (регистр не важен)."""
    return await _fetchone(
        conn,
        "SELECT * FROM admin_hotkeys WHERE admin_id = ? AND trigger = ?",
        int(admin_id),
        normalize_hotkey_trigger(trigger),
    )


async def update_hotkey_content(
    conn: aiosqlite.Connection,
    hotkey_id: int,
    admin_id: int,
    content: str,
) -> bool:
    """Обновляет текст хоткея владельца. False, если хоткей не найден."""
    value = str(content).strip()
    if not value:
        raise ValueError("Текст хоткея не может быть пустым")
    if len(value) > MAX_HOTKEY_CONTENT_LENGTH:
        raise ValueError(
            f"Текст хоткея длиннее {MAX_HOTKEY_CONTENT_LENGTH} символов"
        )
    async with db_lock():
        cursor = await conn.execute(
            "UPDATE admin_hotkeys SET content = ? WHERE id = ? AND admin_id = ?",
            (value, int(hotkey_id), int(admin_id)),
        )
        await conn.commit()
        return cursor.rowcount > 0


async def update_hotkey_trigger(
    conn: aiosqlite.Connection,
    hotkey_id: int,
    admin_id: int,
    trigger: str,
) -> bool:
    """Меняет триггер хоткея владельца.

    False, если хоткей не найден или новый триггер занят этим админом
    (в т.ч. регистронезависимо).
    """
    normalized_trigger = normalize_hotkey_trigger(trigger)
    async with db_lock():
        try:
            cursor = await conn.execute(
                "UPDATE admin_hotkeys SET trigger = ? WHERE id = ? AND admin_id = ?",
                (normalized_trigger, int(hotkey_id), int(admin_id)),
            )
            await conn.commit()
            return cursor.rowcount > 0
        except sqlite3.IntegrityError:
            await conn.rollback()
            return False


async def delete_hotkey(
    conn: aiosqlite.Connection, hotkey_id: int, admin_id: int
) -> bool:
    """Удаляет хоткей владельца. False, если хоткей не найден."""
    async with db_lock():
        cursor = await conn.execute(
            "DELETE FROM admin_hotkeys WHERE id = ? AND admin_id = ?",
            (int(hotkey_id), int(admin_id)),
        )
        await conn.commit()
        return cursor.rowcount > 0


async def add_owner_note(
    conn: aiosqlite.Connection, owner_id: int, content: str
) -> aiosqlite.Row:
    """Создаёт заметку владельца (is_done=0). Текст не логируется."""
    value = str(content).strip()
    if not value:
        raise ValueError("Текст заметки не может быть пустым")
    if len(value) > OWNER_NOTE_MAX_LENGTH:
        raise ValueError(f"Текст заметки длиннее {OWNER_NOTE_MAX_LENGTH} символов")
    return await _fetchone(
        conn,
        "INSERT INTO owner_notes (owner_id, content, is_done) "
        "VALUES (?, ?, 0) RETURNING *",
        int(owner_id),
        value,
    )


async def list_owner_notes(
    conn: aiosqlite.Connection, owner_id: int, *, limit: int | None = None
) -> list[aiosqlite.Row]:
    """Заметки владельца: незакрытые сверху, затем по дате создания.

    Возвращает только строки владельца — чужой content недоступен даже
    при подмене id в callback.
    """
    query = (
        "SELECT * FROM owner_notes WHERE owner_id = ? "
        "ORDER BY is_done ASC, created_at DESC, id DESC"
    )
    params: list[Any] = [int(owner_id)]
    if limit is not None:
        query += " LIMIT ?"
        params.append(int(limit))
    return await _fetchall(conn, query, *params)


async def get_owner_note(
    conn: aiosqlite.Connection, note_id: int, owner_id: int
) -> aiosqlite.Row | None:
    """Возвращает заметку только её владельцу (или None)."""
    return await _fetchone(
        conn,
        "SELECT * FROM owner_notes WHERE id = ? AND owner_id = ?",
        int(note_id),
        int(owner_id),
    )


async def toggle_owner_note(
    conn: aiosqlite.Connection, note_id: int, owner_id: int
) -> aiosqlite.Row | None:
    """Переключает is_done у заметки владельца. None, если заметки нет."""
    return await _fetchone(
        conn,
        "UPDATE owner_notes SET is_done = 1 - is_done "
        "WHERE id = ? AND owner_id = ? RETURNING *",
        int(note_id),
        int(owner_id),
    )


async def delete_owner_note(
    conn: aiosqlite.Connection, note_id: int, owner_id: int
) -> bool:
    """Удаляет заметку владельца. False, если заметки не было."""
    async with db_lock():
        cursor = await conn.execute(
            "DELETE FROM owner_notes WHERE id = ? AND owner_id = ?",
            (int(note_id), int(owner_id)),
        )
        await conn.commit()
        return cursor.rowcount > 0


async def get_admin_by_tg_id(conn: aiosqlite.Connection, tg_user_id: int) -> aiosqlite.Row | None:
    """Возвращает админа по Telegram ID."""
    return await _fetchone(conn, "SELECT * FROM admins WHERE tg_user_id = ?", tg_user_id)


async def ensure_owner_admin(
    conn: aiosqlite.Connection,
    tg_user_id: int,
    display_tag: str,
    telegram_username: str | None = None,
) -> aiosqlite.Row:
    """Создаёт запись владельца из OWNER_IDS, если её ещё нет."""
    display_tag = normalize_tag_for_storage(display_tag)
    telegram_username = _normalize_username(telegram_username)
    return await _fetchone(conn, 
        """
        INSERT INTO admins (tg_user_id, display_tag, role, is_on_vacation, is_active, telegram_username, created_at)
        VALUES (?, ?, 'owner', 0, 1, ?, CURRENT_TIMESTAMP)
        ON CONFLICT (tg_user_id) DO UPDATE SET role = 'owner', is_active = 1,
            telegram_username = COALESCE(EXCLUDED.telegram_username, admins.telegram_username)
        RETURNING *
        """,
        tg_user_id,
        display_tag,
        telegram_username,
    )


async def get_admin_by_display_tag(
    conn: aiosqlite.Connection, display_tag: str
) -> aiosqlite.Row | None:
    """Возвращает админа по тегу без учёта регистра (и без ведущего '#')."""
    target = normalize_tag_key(display_tag)
    if not target:
        return None
    rows = await _fetchall(conn, "SELECT * FROM admins ORDER BY id ASC")
    for row in rows:
        if normalize_tag_key(row["display_tag"]) == target:
            return row
    return None


# --- «Шепоты»: одноразовые личные сообщения в админ-группе ---


async def create_whisper(
    conn: aiosqlite.Connection,
    *,
    message_id: int | None,
    chat_id: int,
    sender_id: int,
    target_id: int,
    content: str,
    expires_at: float | None = None,
) -> aiosqlite.Row:
    """Создаёт запись шепота.

        message_id на момент создания — временный 0: id записи нужен для
        callback_data, а фактический message_id заполняется после отправки
        (update_whisper_message). 0 не совпадает с реальными message_id Telegram
        (они начинаются с 1), поэтому это безопасный заполнитель для NOT NULL.
        expires_at — unix timestamp или None, если шепот удалять не нужно.
        """
    return await _fetchone(
        conn,
        """
        INSERT INTO whispers (message_id, chat_id, sender_id, target_id, content, expires_at)
        VALUES (?, ?, ?, ?, ?, ?)
        RETURNING *
        """,
        message_id,
        int(chat_id),
        int(sender_id),
        int(target_id),
        content,
        expires_at,
    )


async def update_whisper_message(
    conn: aiosqlite.Connection, whisper_id: int, message_id: int
) -> bool:
    """Записывает message_id отправленного сообщения бота."""
    async with db_lock():
        cursor = await conn.execute(
            "UPDATE whispers SET message_id = ? WHERE id = ?",
            (int(message_id), int(whisper_id)),
        )
        await conn.commit()
        return cursor.rowcount > 0


async def get_whisper(
    conn: aiosqlite.Connection, whisper_id: int
) -> aiosqlite.Row | None:
    """Возвращает запись шепота по id или None, если её уже нет."""
    return await _fetchone(
        conn, "SELECT * FROM whispers WHERE id = ?", int(whisper_id)
    )


async def delete_whisper(conn: aiosqlite.Connection, whisper_id: int) -> bool:
    """Удаляет запись шепота. True, если строку удалили."""
    async with db_lock():
        cursor = await conn.execute(
            "DELETE FROM whispers WHERE id = ?", (int(whisper_id),)
        )
        await conn.commit()
        return cursor.rowcount > 0


async def fetch_expired_whispers(
    conn: aiosqlite.Connection, now: float, limit: int = 100
) -> list[aiosqlite.Row]:
    """Возвращает просроченные шепоты (expires_at <= now) по возрастанию срока."""
    return await _fetchall(
        conn,
        """
        SELECT id, chat_id, message_id, expires_at
        FROM whispers
        WHERE expires_at IS NOT NULL AND expires_at <= ?
        ORDER BY expires_at ASC, id ASC
        LIMIT ?
        """,
        float(now),
        int(limit),
    )


async def fetch_whispers_before(
    conn: aiosqlite.Connection, days: int
) -> list[aiosqlite.Row]:
    """Возвращает непрочитанные шепоты старше N дней.

        В схеме `whispers` нет колонки `is_read`: прочитанный шепот удаляется
        сразу после доставки адресату, поэтому любая оставшаяся строка — ещё
        не прочитанный. Колонка `expires_at` — отдельный TTL, его удаляет
        фоновая задача; эта команда берёт все оставшиеся записи старше N дней,
        включая истёкшие, если они тоже старее N дней.
        """
    if days < 1:
        raise ValueError("days must be positive")
    return await _fetchall(
            conn,
            "SELECT id, chat_id, message_id FROM whispers "
            "WHERE created_at < datetime('now', ?) "
            "ORDER BY created_at ASC, id ASC",
            f"-{int(days)} days",
        )


async def delete_whispers_ids(
    conn: aiosqlite.Connection, whisper_ids: list[int]
) -> int:
    """Удаляет записи шепотов по id и возвращает число удалённых строк."""
    ids = [int(whisper_id) for whisper_id in whisper_ids if int(whisper_id) > 0]
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    async with db_lock():
        cursor = await conn.execute(
            f"DELETE FROM whispers WHERE id IN ({placeholders})", ids
        )
        await conn.commit()
        return cursor.rowcount


async def create_admin(
    conn: aiosqlite.Connection,
    *,
    tg_user_id: int,
    display_tag: str,
    role: str = "admin",
    telegram_username: str | None = None,
) -> aiosqlite.Row:
    """Создаёт запись админа и возвращает её."""
    display_tag = normalize_tag_for_storage(display_tag)
    telegram_username = _normalize_username(telegram_username)
    return await _fetchone(
        conn,
        """
        INSERT INTO admins (tg_user_id, display_tag, role, is_on_vacation, telegram_username, created_at)
        VALUES (?, ?, ?, 0, ?, CURRENT_TIMESTAMP)
        RETURNING *
        """,
        tg_user_id,
        display_tag,
        role,
        telegram_username,
    )


async def display_tag_for_user(
    conn: aiosqlite.Connection,
    *,
    tg_user_id: int,
    username: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
) -> str:
    """Собирает уникальный display_tag из локального профиля пользователя.

    Не обращается к Telegram: тег строится из сохранённого username/имени,
    поэтому неизвестный ник не требует getChat и не блокирует добавление.
    """
    base = str(_normalize_username(username) or "").strip()
    if not base:
        base = " ".join(
            part
            for part in (first_name, last_name)
            if part and str(part).strip()
        )
    slug = normalize_tag_for_storage(base).lstrip("@").strip()
    slug = re.sub(r"[^A-Za-z0-9_А-Яа-яЁё.-]", "_", slug)[:30].strip("._-") or f"admin_{tg_user_id}"
    candidate = slug
    counter = 1
    while await get_admin_by_display_tag(conn, candidate) is not None:
        suffix = f"_{tg_user_id}" if counter == 1 else f"_{tg_user_id}_{counter}"
        candidate = (slug[: 30 - len(suffix)].rstrip("._-") or "admin") + suffix
        counter += 1
    return candidate



async def get_admin_work_schedule(conn: aiosqlite.Connection, admin_id: int) -> str | None:
    """Возвращает JSON-расписание админа или NULL, если не задано."""
    row = await _fetchone(
        conn, "SELECT work_schedule FROM admins WHERE id = ?", int(admin_id)
    )
    if row is None:
        return None
    value = row["work_schedule"]
    if value is None:
        return None
    value = str(value).strip()
    return value or None


async def set_admin_work_schedule(
    conn: aiosqlite.Connection,
    admin_id: int,
    schedule_json: str | None,
) -> aiosqlite.Row | None:
    """Сохраняет расписание; None очищает поле (админ доступен всегда)."""
    return await _fetchone(
        conn,
        "UPDATE admins SET work_schedule = ? WHERE id = ? RETURNING *",
        schedule_json,
        int(admin_id),
    )


async def list_admins_with_categories(conn: aiosqlite.Connection) -> list[Any]:
    """Возвращает админов вместе со списком названий их категорий."""
    return await _fetchall(
        conn,
        """
        SELECT
                    a.id,
                    a.tg_user_id,
                    a.display_tag,
                    a.admin_tag,
                    a.is_on_shift,
                    a.shift_end_time,
                    a.role,
                    a.is_on_vacation,
                    a.is_active,
                    a.is_trainee,
                    a.telegram_username,
                    a.inactive_count,
                    a.dnd_until,
                    a.is_dnd_active,
                    a.created_at,
                    GROUP_CONCAT(c.name, ', ') AS category_names,
                    COUNT(c.id) AS categories_count
                FROM admins AS a
        LEFT JOIN admin_categories AS ac ON ac.admin_id = a.id
        LEFT JOIN categories AS c ON c.id = ac.category_id
        GROUP BY a.id, a.tg_user_id, a.display_tag, a.admin_tag, a.is_on_shift, a.shift_end_time, a.role, a.is_on_vacation, a.is_active, a.is_trainee, a.telegram_username, a.inactive_count, a.dnd_until, a.is_dnd_active, a.created_at
        ORDER BY a.id ASC
        """,
    )


async def insert_admin_categories(
    conn: aiosqlite.Connection, admin_id: int, category_ids: list[int]
) -> None:
    """Добавляет связи админа с категориями (без дублей)."""
    for category_id in category_ids:
        await _execute(
            conn,
            """
            INSERT OR IGNORE INTO admin_categories (admin_id, category_id)
            VALUES (?, ?)
            """,
            admin_id,
            category_id,
        )


async def create_admin_by_username(
    conn: aiosqlite.Connection,
    username: str | None,
    *,
    role: str = "admin",
) -> tuple[aiosqlite.Row | None, str | None]:
    """Создаёт администратора по нику, взяв user_id из локальной базы users.

    Не обращается к Telegram API (getChat и т.п.): неизвестный ник не
    резолвится, а возвращается ошибка "not_found". Возвращает
    (admin, None) при успехе и (None, error_code), где error_code — один из
    "invalid_username", "not_found", "duplicate".
    """
    normalized = parse_tg_username(username)
    if normalized is None:
        return None, "invalid_username"
    user = await get_user_by_telegram_username(conn, normalized)
    if user is None:
        return None, "not_found"
    tg_user_id = int(_field(user, "tg_user_id"))
    if await get_admin_by_tg_id(conn, tg_user_id) is not None:
        return None, "duplicate"
    tag = await display_tag_for_user(
        conn,
        tg_user_id=tg_user_id,
        username=_field(user, "username"),
        first_name=_field(user, "first_name"),
        last_name=_field(user, "last_name"),
    )
    try:
        admin = await create_admin(
            conn,
            tg_user_id=tg_user_id,
            display_tag=tag,
            role=role,
            telegram_username=_field(user, "username"),
        )
    except sqlite3.IntegrityError:
        await conn.rollback()
        return None, "duplicate"
    universal = await get_category_by_slug(conn, "universal")
    if universal is not None:
        await insert_admin_categories(conn, _field(admin, "id"), [_field(universal, "id")])
    return admin, None


async def set_admin_categories(
    conn: aiosqlite.Connection, admin_id: int, category_ids: list[int]
) -> None:
    """Полностью заменяет категории админа на переданные."""
    await _execute(conn, "DELETE FROM admin_categories WHERE admin_id = ?", admin_id)
    await insert_admin_categories(conn, admin_id, category_ids)


async def delete_admin_by_tg_id(conn: aiosqlite.Connection, tg_user_id: int) -> bool:
    """Удаляет админа по Telegram ID; возвращает True, если запись была."""
    cursor = await conn.execute("DELETE FROM admins WHERE tg_user_id = ?", (tg_user_id,))
    await conn.commit()
    return cursor.rowcount > 0


async def get_admin_by_id(conn: aiosqlite.Connection, admin_id: int) -> aiosqlite.Row | None:
    """Возвращает админа по внутреннему id."""
    return await _fetchone(conn, "SELECT * FROM admins WHERE id = ?", admin_id)


async def get_admin_by_tag(
    conn: aiosqlite.Connection, tag: str
) -> aiosqlite.Row | None:
    """Возвращает админа по публичному тегу (без учёта регистра)."""
    return await _fetchone(
        conn,
        "SELECT * FROM admins WHERE admin_tag COLLATE NOCASE = ?",
        tag,
    )


async def set_admin_tag(
    conn: aiosqlite.Connection, admin_id: int, tag: str
) -> None:
    """Устанавливает публичный анонимный тег админа."""
    await _execute(
        conn,
        "UPDATE admins SET admin_tag = ? WHERE id = ?",
        tag,
        int(admin_id),
    )


async def count_active_panel_owners(
    conn: aiosqlite.Connection, *, exclude_admin_id: int | None = None
) -> int:
    """Считает активных owner/co_owner (можно исключить одного админа)."""
    if exclude_admin_id is None:
        value = await _fetchval(
            conn,
            """
            SELECT COUNT(*) FROM admins
            WHERE role IN ('owner', 'co_owner') AND COALESCE(is_active, 1) != 0
            """,
        )
    else:
        value = await _fetchval(
            conn,
            """
            SELECT COUNT(*) FROM admins
            WHERE role IN ('owner', 'co_owner') AND COALESCE(is_active, 1) != 0 AND id != ?
            """,
            exclude_admin_id,
        )
    return int(value or 0)


async def count_active_owners(
    conn: aiosqlite.Connection, *, exclude_admin_id: int | None = None
) -> int:
    """Считает активных owner (можно исключить одного админа)."""
    if exclude_admin_id is None:
        value = await _fetchval(
            conn,
            """
            SELECT COUNT(*) FROM admins
            WHERE role = 'owner' AND COALESCE(is_active, 1) != 0
            """,
        )
    else:
        value = await _fetchval(
            conn,
            """
            SELECT COUNT(*) FROM admins
            WHERE role = 'owner' AND COALESCE(is_active, 1) != 0 AND id != ?
            """,
            exclude_admin_id,
        )
    return int(value or 0)


async def update_admin_role(
    conn: aiosqlite.Connection, admin_id: int, role: str
) -> aiosqlite.Row | None:
    """Меняет роль админа и возвращает обновлённую запись."""
    return await _fetchone(
        conn,
        "UPDATE admins SET role = ? WHERE id = ? RETURNING *",
        role,
        admin_id,
    )


async def update_admin_display_tag(
    conn: aiosqlite.Connection, admin_id: int, display_tag: str
) -> aiosqlite.Row | None:
    """Меняет тег админа (история сообщений не переписывается)."""
    display_tag = normalize_tag_for_storage(display_tag)
    return await _fetchone(
        conn,
        "UPDATE admins SET display_tag = ? WHERE id = ? RETURNING *",
        display_tag,
        admin_id,
    )


async def update_admin_username(
    conn: aiosqlite.Connection, admin_id: int, telegram_username: str | None
) -> aiosqlite.Row | None:
    """Обновляет Telegram username админа, если он известен."""
    normalized = _normalize_username(telegram_username)
    if normalized is None:
        return await get_admin_by_id(conn, admin_id)
    return await _fetchone(
        conn,
        "UPDATE admins SET telegram_username = ? WHERE id = ? RETURNING *",
        normalized,
        admin_id,
    )


async def set_admin_active(
    conn: aiosqlite.Connection, admin_id: int, active: bool
) -> aiosqlite.Row | None:
    """Мягко активирует/деактивирует админа без удаления записи."""
    return await _fetchone(
        conn,
        "UPDATE admins SET is_active = ? WHERE id = ? RETURNING *",
        1 if active else 0,
        admin_id,
    )


async def get_managing_admin(
    conn: aiosqlite.Connection, tg_user_id: int
) -> aiosqlite.Row | None:
    """Возвращает активного owner/co_owner по Telegram ID (права обучения)."""
    admin = await get_admin_by_tg_id(conn, tg_user_id)
    if admin is None:
        return None
    is_active = admin["is_active"]
    if is_active is not None and not bool(is_active):
        return None
    if admin["role"] not in {"owner", "co_owner"}:
        return None
    return admin


async def list_managers(
    conn: aiosqlite.Connection,
) -> list[aiosqlite.Row]:
    """Активные owner/co_owner (получатели уведомлений режима обучения)."""
    return await _fetchall(
        conn,
        """
        SELECT tg_user_id, display_tag, telegram_username
        FROM admins
        WHERE role IN ('owner', 'co_owner') AND COALESCE(is_active, 1) = 1
        ORDER BY id ASC
        """,
    )


async def list_admin_training_status(
    conn: aiosqlite.Connection,
) -> list[aiosqlite.Row]:
    """Список всех админов с флагом стажёра и счётчиком одобрений (для памяти бота)."""
    return await _fetchall(
        conn,
        "SELECT tg_user_id, is_trainee, approved_count FROM admins ORDER BY id ASC",
    )


async def set_admin_training(
    conn: aiosqlite.Connection,
    *,
    tg_user_id: int,
    is_trainee: bool,
    approved_count: int | None = None,
) -> aiosqlite.Row | None:
    """Устанавливает статус стажёра; approved_count можно задать явно."""
    if approved_count is None:
        return await _fetchone(
            conn,
            "UPDATE admins SET is_trainee = ? WHERE tg_user_id = ? RETURNING *",
            1 if is_trainee else 0,
            tg_user_id,
        )
    return await _fetchone(
        conn,
        "UPDATE admins SET is_trainee = ?, approved_count = ? WHERE tg_user_id = ? RETURNING *",
        1 if is_trainee else 0,
        int(approved_count),
        tg_user_id,
    )


async def bump_admin_approved_count(
    conn: aiosqlite.Connection, tg_user_id: int
) -> aiosqlite.Row | None:
    """Увеличивает счётчик одобренных ответов на 1 и возвращает строку админа."""
    return await _fetchone(
        conn,
        "UPDATE admins SET approved_count = approved_count + 1 "
        "WHERE tg_user_id = ? RETURNING *",
        tg_user_id,
    )


async def get_admin_category_ids(conn: aiosqlite.Connection, admin_id: int) -> list[int]:
    """Возвращает id категорий, назначенных админу."""
    rows = await _fetchall(
        conn,
        "SELECT category_id FROM admin_categories WHERE admin_id = ? ORDER BY category_id ASC",
        admin_id,
    )
    return [int(row[0]) for row in rows]


async def add_admin_category(conn: aiosqlite.Connection, admin_id: int, category_id: int) -> None:
    """Добавляет одну связь админ-категория."""
    await _execute(
        conn,
        "INSERT OR IGNORE INTO admin_categories (admin_id, category_id) VALUES (?, ?)",
        admin_id,
        category_id,
    )


async def remove_admin_category(conn: aiosqlite.Connection, admin_id: int, category_id: int) -> None:
    """Удаляет одну связь админ-категория."""
    await _execute(
        conn,
        "DELETE FROM admin_categories WHERE admin_id = ? AND category_id = ?",
        admin_id,
        category_id,
    )


async def get_category_by_id(conn: aiosqlite.Connection, category_id: int) -> aiosqlite.Row | None:
    """Возвращает категорию по id (включая неактивные)."""
    return await _fetchone(conn, "SELECT * FROM categories WHERE id = ?", category_id)


async def get_category_by_name(conn: aiosqlite.Connection, name: str) -> aiosqlite.Row | None:
    """Возвращает категорию по названию."""
    return await _fetchone(conn, "SELECT * FROM categories WHERE name = ?", name)


async def create_category(
    conn: aiosqlite.Connection, *, name: str, slug: str, is_system_reserved: bool = False
) -> aiosqlite.Row:
    """Создаёт новую активную категорию."""
    return await _fetchone(
        conn,
        """
        INSERT INTO categories (name, slug, is_system_reserved, is_active)
        VALUES (?, ?, ?, 1)
        RETURNING *
        """,
        name,
        slug,
        1 if is_system_reserved else 0,
    )


async def update_category_name(
    conn: aiosqlite.Connection, category_id: int, name: str
) -> aiosqlite.Row | None:
    """Меняет только отображаемое название категории; slug и история не трогаются."""
    return await _fetchone(
        conn,
        "UPDATE categories SET name = ? WHERE id = ? RETURNING *",
        name,
        category_id,
    )


async def set_category_active(
    conn: aiosqlite.Connection, category_id: int, active: bool
) -> aiosqlite.Row | None:
    """Включает/выключает категорию без удаления и без потери истории тикетов."""
    return await _fetchone(
        conn,
        "UPDATE categories SET is_active = ? WHERE id = ? RETURNING *",
        1 if active else 0,
        category_id,
    )


async def admin_has_category_access(
    conn: aiosqlite.Connection, admin_id: int, category_id: int
) -> bool:
    """True, если админу назначена категория тикета или категория universal."""
    value = await _fetchval(
        conn,
        """
        SELECT COUNT(*)
        FROM admin_categories AS ac
        JOIN categories AS c ON c.id = ac.category_id
        WHERE ac.admin_id = ? AND (ac.category_id = ? OR c.slug = 'universal')
        """,
        admin_id,
        category_id,
    )
    return bool(value)


async def get_admins_by_category(
    conn: aiosqlite.Connection, category_id: int, *, include_universal: bool = False
) -> list[aiosqlite.Row]:
    """Администраторы категории; с include_universal — также все с universal."""
    if include_universal:
        return await _fetchall(
            conn,
            """
            SELECT DISTINCT a.*
            FROM admins AS a
            JOIN admin_categories AS ac ON ac.admin_id = a.id
            JOIN categories AS c ON c.id = ac.category_id
            WHERE ac.category_id = ? OR c.slug = 'universal'
            ORDER BY a.id ASC
            """,
            category_id,
        )
    return await _fetchall(
        conn,
        """
        SELECT a.*
        FROM admins AS a
        JOIN admin_categories AS ac ON ac.admin_id = a.id
        WHERE ac.category_id = ?
        ORDER BY a.id ASC
        """,
        category_id,
    )


async def bind_active_panel_owners_to_category(
    conn: aiosqlite.Connection, category_id: int
) -> None:
    """Привязывает новую категорию ко всем активным owner/co_owner."""
    await _execute(
        conn,
        """
        INSERT OR IGNORE INTO admin_categories (admin_id, category_id)
        SELECT id, ? FROM admins
        WHERE role IN ('owner', 'co_owner') AND COALESCE(is_active, 1) != 0
        """,
        category_id,
    )


async def count_admin_references(conn: aiosqlite.Connection, admin_id: int) -> int:
    """Считает исторические ссылки на админа (тикеты, сообщения, варны, награды)."""
    total = 0
    for query in (
        "SELECT COUNT(*) FROM tickets WHERE assigned_admin_id = ?",
        "SELECT COUNT(*) FROM messages WHERE sender_admin_id = ?",
        "SELECT COUNT(*) FROM messages WHERE deleted_by_admin_id = ?",
        "SELECT COUNT(*) FROM warnings WHERE admin_id = ?",
        "SELECT COUNT(*) FROM warnings WHERE issued_by_admin_id = ?",
        "SELECT COUNT(*) FROM awards WHERE admin_id = ?",
        "SELECT COUNT(*) FROM awards WHERE awarded_by_admin_id = ?",
    ):
        total += int(await _fetchval(conn, query, admin_id) or 0)
    return total


_REWARD_HISTORY_SQL = """
SELECT r.id, r.recipient_id, r.issuer_id, r.reward_name, r.issued_at,
       u.username AS recipient_username, u.tg_user_id AS recipient_tg_id,
       a.telegram_username AS issuer_username, a.display_tag AS issuer_tag
FROM user_rewards AS r
LEFT JOIN users AS u ON u.id = r.recipient_id
LEFT JOIN admins AS a ON a.id = r.issuer_id
"""


async def create_user_reward(
    conn: aiosqlite.Connection,
    *,
    recipient_id: int,
    issuer_id: int,
    reward_name: str,
) -> aiosqlite.Row:
    """Сохраняет награду и возвращает вставленную строку.

    ``recipient_id``/``issuer_id`` — внутренние id из users/admins (как в
    tickets.user_id и admin_activity_log.admin_id), а не Telegram ID.
    """
    name = str(reward_name or "").strip()
    if not name:
        raise ValueError("reward_name cannot be empty")
    return await _fetchone(
        conn,
        """
        INSERT INTO user_rewards (recipient_id, issuer_id, reward_name)
        VALUES (?, ?, ?)
        RETURNING id, recipient_id, issuer_id, reward_name, issued_at
        """,
        int(recipient_id),
        int(issuer_id),
        name,
    )


async def list_user_rewards(
    conn: aiosqlite.Connection,
    *,
    limit: int = 10,
    recipient_id: int | None = None,
) -> list[aiosqlite.Row]:
    """Последние награды; при ``recipient_id`` — только награды этого пользователя."""
    limit_value = max(1, min(int(limit), 100))
    if recipient_id is None:
        return await _fetchall(
            conn,
            _REWARD_HISTORY_SQL
            + " ORDER BY r.issued_at DESC, r.id DESC LIMIT ?",
            limit_value,
        )
    return await _fetchall(
        conn,
        _REWARD_HISTORY_SQL
        + " WHERE r.recipient_id = ? ORDER BY r.issued_at DESC, r.id DESC LIMIT ?",
        int(recipient_id),
        limit_value,
    )


async def count_user_rewards_by_admin(
    conn: aiosqlite.Connection, issuer_id: int
) -> int:
    """Сколько наград выдал админ (по внутреннему id из admins.id)."""
    return int(
        await _fetchval(
            conn, "SELECT COUNT(*) FROM user_rewards WHERE issuer_id = ?", int(issuer_id)
        )
        or 0
    )


async def list_user_rewards_by_admin(
    conn: aiosqlite.Connection,
    issuer_id: int,
    *,
    limit: int = 5,
) -> list[aiosqlite.Row]:
    """Последние награды, выданные админом (для блока в статистике)."""
    return await _fetchall(
        conn,
        _REWARD_HISTORY_SQL
        + " WHERE r.issuer_id = ? ORDER BY r.issued_at DESC, r.id DESC LIMIT ?",
        int(issuer_id),
        max(1, min(int(limit), 50)),
    )


async def get_admin_feedback_rating(
    conn: aiosqlite.Connection, admin_id: int
) -> dict[str, float | int | None]:
    """Средняя оценка отзывов по закрытым тикетам админа (шкала 1–3).

    Возвращает ``average`` (None, если отзывов нет) и количество отзывов.
    """
    row = await _fetchone(
        conn,
        """
        SELECT AVG(f.rating) AS avg_rating, COUNT(*) AS feedbacks
        FROM tickets AS t
        JOIN feedback AS f ON f.ticket_id = t.id
        WHERE t.assigned_admin_id = ? AND t.status = 'closed'
        """,
        int(admin_id),
    )
    if row is None:
        return {"average": None, "count": 0}
    return {
        "average": float(row["avg_rating"]) if row["avg_rating"] is not None else None,
        "count": int(row["feedbacks"] or 0),
    }


async def delete_admin_by_id(conn: aiosqlite.Connection, admin_id: int) -> bool:
    """Физически удаляет админа по внутреннему id (вызывающий код проверяет ссылки)."""
    cursor = await conn.execute("DELETE FROM admins WHERE id = ?", (admin_id,))
    await conn.commit()
    return cursor.rowcount > 0


STATS_PERIODS = {"day", "week", "month", "all_time"}
STATS_METRICS = {"messages_count", "actions_count", "tickets_taken"}


def _validate_stats_period(period: str) -> None:
    if period not in STATS_PERIODS:
        raise ValueError(f"Unknown stats period: {period}")


def _period_filter(
    field: str, start: datetime | None, end: datetime | None
) -> tuple[str, list[Any]]:
    """SQL-фрагмент по полю и границам периода; end исключительный."""
    if start is None:
        return "", []
    return f" AND {field} >= ? AND {field} < ?", [_dt_text(start), _dt_text(end)]


async def get_admin_norm_count(
    conn: aiosqlite.Connection, admin_id: int, *, now: datetime | None = None
) -> int:
    """Строгая норма: только сообщения админа за Пн-Вс МСК.

    Период: с понедельника 00:00 по воскресенье 23:59:59.999 МСК.
    Взятые/закрытые тикеты и действия не входят в норму.
    """
    start, end = msk_week_bounds(now)
    count = await _fetchval(
        conn,
        """
        SELECT COUNT(*) FROM messages
        WHERE sender_admin_id = ? AND created_at >= ? AND created_at < ?
        """,
        admin_id,
        _dt_text(start),
        _dt_text(end),
    )
    return int(count or 0)


async def log_admin_activity(
    conn: aiosqlite.Connection,
    admin_id: int,
    action_type: str,
    *,
    ticket_id: int | None = None,
    message_id: int | None = None,
    created_at: str | None = None,
) -> int:
    """Записывает действие администратора в admin_activity_log и возвращает id записи."""
    if created_at is not None:
        return await _fetchval(
            conn,
            """
            INSERT INTO admin_activity_log (admin_id, action_type, ticket_id, message_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            RETURNING id
            """,
            admin_id,
            action_type,
            ticket_id,
            message_id,
            created_at,
        )
    return await _fetchval(
        conn,
        """
        INSERT INTO admin_activity_log (admin_id, action_type, ticket_id, message_id)
        VALUES (?, ?, ?, ?)
        RETURNING id
        """,
        admin_id,
        action_type,
        ticket_id,
        message_id,
    )


async def get_admin_stats(
    conn: aiosqlite.Connection,
    admin_id: int,
    period: str = "all_time",
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Метрики одного админа за период.

    ``week``/``month``/``day`` — календарные окна МСК (Пн-Вс, месяц, день).
    ``tickets_closed`` считается по ``closed_at``, ``avg_first_response`` —
    реальный первый ответ админа на тикет, ``feedback_rating`` — средний
    рейтинг отзывов по закрытым тикетам периода.
    """
    _validate_stats_period(period)
    start, end = msk_period_bounds(period, now)

    time_filter, time_params = _period_filter("created_at", start, end)
    messages_count = await _fetchval(
        conn,
        f"SELECT COUNT(*) FROM messages WHERE sender_admin_id = ?{time_filter}",
        admin_id,
        *time_params,
    )
    actions_count = await _fetchval(
        conn,
        f"SELECT COUNT(*) FROM admin_activity_log WHERE admin_id = ?{time_filter}",
        admin_id,
        *time_params,
    )
    tickets_taken = await _fetchval(
        conn,
        f"""
        SELECT COUNT(DISTINCT ticket_id) FROM admin_activity_log
        WHERE admin_id = ? AND action_type = 'take_ticket'
          AND ticket_id IS NOT NULL{time_filter}
        """,
        admin_id,
        *time_params,
    )

    closed_filter, closed_params = _period_filter("t.closed_at", start, end)
    tickets_closed = await _fetchval(
        conn,
        f"""
        SELECT COUNT(*) FROM tickets t
        WHERE t.assigned_admin_id = ? AND t.status = 'closed'{closed_filter}
        """,
        admin_id,
        *closed_params,
    )

    ticket_filter, ticket_params = _period_filter("t.created_at", start, end)
    avg_first_response = await _fetchval(
        conn,
        f"""
        SELECT AVG(minutes) FROM (
            SELECT (julianday(MIN(m.created_at)) - julianday(t.created_at)) * 1440.0 AS minutes
            FROM tickets t
            JOIN messages m
              ON m.ticket_id = t.id
             AND m.sender_type = 'admin'
             AND m.sender_admin_id = ?
             AND m.created_at >= t.created_at
            WHERE t.assigned_admin_id = ?{ticket_filter}
            GROUP BY t.id
        )
        """,
        admin_id,
        admin_id,
        *ticket_params,
    )

    feedback_filter, feedback_params = _period_filter("t.closed_at", start, end)
    feedback_rating = await _fetchval(
        conn,
        f"""
        SELECT AVG(f.rating) FROM tickets t
        JOIN feedback f ON f.ticket_id = t.id
        WHERE t.assigned_admin_id = ? AND t.status = 'closed'{feedback_filter}
        """,
        admin_id,
        *feedback_params,
    )

    return {
        "admin_id": admin_id,
        "period": period,
        "messages_count": int(messages_count or 0),
        "actions_count": int(actions_count or 0),
        "tickets_taken": int(tickets_taken or 0),
        "tickets_closed": int(tickets_closed or 0),
        "avg_first_response": float(avg_first_response) if avg_first_response is not None else None,
        "feedback_rating": float(feedback_rating) if feedback_rating is not None else None,
    }


async def get_admin_stats_breakdown(
    conn: aiosqlite.Connection,
    admin_id: int,
    *,
    now: datetime | None = None,
) -> dict[str, dict[str, int]]:
    """Разбивка по дню/неделе/месяцу/всему времени: сообщения и взятые тикеты.

    Периоды — календарные окна МСК (Пн-Вс для недели), чтобы «кто я»
    совпадал со статистикой команды.
    """
    breakdown: dict[str, dict[str, int]] = {}
    for period in ("day", "week", "month", "all_time"):
        stats = await get_admin_stats(conn, admin_id, period, now=now)
        breakdown[period] = {
            "messages": stats["messages_count"],
            "tickets_taken": stats["tickets_taken"],
        }
    return breakdown


async def get_all_admins_norm_summary(
    conn: aiosqlite.Connection, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Сводка для отчёта нормы: активные админы и строгая неделя Пн-Вс МСК.

    Норма считается только по ``messages_count``; ``tickets_taken`` —
    дополнительный контекст для отчёта и не влияет на процент.
    """
    start, end = msk_week_bounds(now)
    start_text, end_text = _dt_text(start), _dt_text(end)
    message_counts = {
        int(row[0]): int(row[1] or 0)
        for row in await _fetchall(
            conn,
            """
            SELECT sender_admin_id, COUNT(*) FROM messages
            WHERE created_at >= ? AND created_at < ?
            GROUP BY sender_admin_id
            """,
            start_text,
            end_text,
        )
    }
    ticket_counts = {
        int(row[0]): int(row[1] or 0)
        for row in await _fetchall(
            conn,
            """
            SELECT admin_id, COUNT(DISTINCT ticket_id) FROM admin_activity_log
            WHERE action_type = 'take_ticket' AND ticket_id IS NOT NULL
              AND created_at >= ? AND created_at < ?
            GROUP BY admin_id
            """,
            start_text,
            end_text,
        )
    }
    result: list[dict[str, Any]] = []
    for row in await list_admins_with_categories(conn):
        if not int(row["is_active"] or 0):
            continue
        admin_id = int(row["id"])
        result.append(
            {
                "admin_id": admin_id,
                "tg_user_id": int(row["tg_user_id"]),
                "display_tag": row["display_tag"],
                "role": row["role"],
                "telegram_username": row["telegram_username"],
                "is_active": 1,
                "messages_count": message_counts.get(admin_id, 0),
                "tickets_taken": ticket_counts.get(admin_id, 0),
            }
        )
    return result


async def get_all_admins_summary(
    conn: aiosqlite.Connection,
    period: str = "all_time",
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Сводка только по активным админам за период.

    Периоды — календарные окна МСК. Включает сообщения, действия, взятые
    тикеты, закрытые тикеты (``closed_at``), средний первый ответ и рейтинг
    отзывов.
    """
    _validate_stats_period(period)
    rows = await list_admins_with_categories(conn)
    summary: list[dict[str, Any]] = []
    for row in rows:
        if not (row["is_active"] if "is_active" in row.keys() else 1):
            continue
        stats = await get_admin_stats(conn, int(row["id"]), period, now=now)
        summary.append(
            {
                "admin_id": int(row["id"]),
                "tg_user_id": int(row["tg_user_id"]),
                "display_tag": row["display_tag"],
                "role": row["role"],
                "telegram_username": row["telegram_username"],
                **stats,
            }
        )
    return summary


def _to_utc_naive(value: datetime) -> datetime:
    """Приводит datetime к naive UTC (SQLite хранит DATETIME без таймзоны)."""
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


async def get_admins_weekly_report(
    conn: aiosqlite.Connection,
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    """Собирает данные для еженедельной сводки по админам за период [start, end).

    ``start``/``end`` — моменты времени; внутренне приводятся к naive UTC,
    как хранятся DATETIME-колонки. Возвращает запись по КАЖДОМУ админу
    таблицы ``admins`` (включая ``is_active = 0``), поэтому неактивные не
    скрываются. Среднее время ответа — по первому ответу админа в тикете
    (first admin message - tickets.created_at) по тикетам, где за период
    был хотя бы один ответ. Варны — выданные админом за период публичные
    предупреждения из ``user_warnings`` (admin_id = Telegram ID выдавшего).
    Отдых берётся из ``rest_registry``: там
    ``admin_id`` хранит ``tg_user_id``, а длина — пересечение
    [created_at, return_at] с периодом (будущий return_at обрезается по end).
    """
    start_utc = _to_utc_naive(start)
    end_utc = _to_utc_naive(end)
    start_text = start_utc.strftime("%Y-%m-%d %H:%M:%S")
    end_text = end_utc.strftime("%Y-%m-%d %H:%M:%S")
    start_ts = int(start_utc.replace(tzinfo=timezone.utc).timestamp())
    end_ts = int(end_utc.replace(tzinfo=timezone.utc).timestamp())

    result: list[dict[str, Any]] = []
    for row in await list_admins_with_categories(conn):
        admin_id = int(row["id"])
        tg_user_id = int(row["tg_user_id"])

        messages_count = int(
            await _fetchval(
                conn,
                "SELECT COUNT(*) FROM messages "
                "WHERE sender_admin_id = ? AND created_at >= ? AND created_at < ?",
                admin_id,
                start_text,
                end_text,
            )
            or 0
        )
        replies_count = int(
            await _fetchval(
                conn,
                "SELECT COUNT(*) FROM admin_activity_log "
                "WHERE admin_id = ? AND action_type = 'reply' "
                "AND created_at >= ? AND created_at < ?",
                admin_id,
                start_text,
                end_text,
            )
            or 0
        )
        actions_count = int(
            await _fetchval(
                conn,
                "SELECT COUNT(*) FROM admin_activity_log "
                "WHERE admin_id = ? AND created_at >= ? AND created_at < ?",
                admin_id,
                start_text,
                end_text,
            )
            or 0
        )
        taken_tickets = int(
            await _fetchval(
                conn,
                "SELECT COUNT(DISTINCT ticket_id) FROM admin_activity_log "
                "WHERE admin_id = ? AND action_type = 'take_ticket' "
                "AND ticket_id IS NOT NULL AND created_at >= ? AND created_at < ?",
                admin_id,
                start_text,
                end_text,
            )
            or 0
        )
        closed_tickets = int(
            await _fetchval(
                conn,
                "SELECT COUNT(*) FROM tickets "
                "WHERE assigned_admin_id = ? AND status = 'closed' "
                "AND closed_at >= ? AND closed_at < ?",
                admin_id,
                start_text,
                end_text,
            )
            or 0
        )
        # Варны, ВЫДАННЫЕ админом за период: user_warnings.admin_id хранит
        # Telegram ID выдавшего, created_at — unix timestamp (int).
        warnings_count = int(
            await _fetchval(
                conn,
                "SELECT COUNT(*) FROM user_warnings "
                "WHERE admin_id = ? AND created_at >= ? AND created_at < ?",
                tg_user_id,
                start_ts,
                end_ts,
            )
            or 0
        )

        reply_rows = await _fetchall(
            conn,
            """
            SELECT t.created_at AS ticket_created, MIN(m.created_at) AS first_reply
            FROM messages AS m
            JOIN tickets AS t ON t.id = m.ticket_id
            WHERE m.sender_admin_id = ? AND m.created_at >= ? AND m.created_at < ?
            GROUP BY t.id
            """,
            admin_id,
            start_text,
            end_text,
        )
        deltas: list[float] = []
        for reply_row in reply_rows:
            ticket_created = _parse_db_datetime(reply_row["ticket_created"])
            first_reply = _parse_db_datetime(reply_row["first_reply"])
            if ticket_created is None or first_reply is None:
                continue
            seconds = (first_reply - ticket_created).total_seconds()
            if seconds > 0:
                deltas.append(seconds)
        avg_response_minutes = (
            round(sum(deltas) / len(deltas) / 60, 1) if deltas else None
        )

        rest_rows = await _fetchall(
            conn,
            "SELECT created_at, return_at FROM rest_registry "
            "WHERE admin_id = ? AND return_at > ? AND created_at < ?",
            tg_user_id,
            start_ts,
            end_ts,
        )
        rest_seconds = sum(
            max(
                0,
                min(int(r["return_at"]), end_ts) - max(int(r["created_at"]), start_ts),
            )
            for r in rest_rows
        )

        result.append(
            {
                "admin_id": admin_id,
                "tg_user_id": tg_user_id,
                "display_tag": row["display_tag"],
                "role": row["role"],
                "telegram_username": row["telegram_username"],
                "is_active": int(row["is_active"] or 0),
                "is_on_vacation": int(row["is_on_vacation"] or 0),
                "messages_count": messages_count,
                "replies_count": replies_count,
                "actions_count": actions_count,
                "taken_tickets": taken_tickets,
                "closed_tickets": closed_tickets,
                "warnings_count": warnings_count,
                "avg_response_minutes": avg_response_minutes,
                "rest_seconds": rest_seconds,
            }
        )
    return result


async def _metric_timeline(
    conn: aiosqlite.Connection,
    admin_id: int,
    metric: str,
    period: str = "all_time",
    granularity: str = "day",
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    if metric not in STATS_METRICS:
        raise ValueError(f"Unknown stats metric: {metric}")
    _validate_stats_period(period)
    if granularity not in {"day", "hour"}:
        raise ValueError(f"Unknown stats granularity: {granularity}")
    effective_granularity = granularity if granularity == "day" or period == "day" else "day"

    if metric == "messages_count":
        table, where, count_expr = "messages", "sender_admin_id = ?", "COUNT(*)"
    elif metric == "tickets_taken":
        table = "admin_activity_log"
        where = "admin_id = ? AND action_type = 'take_ticket' AND ticket_id IS NOT NULL"
        count_expr = "COUNT(DISTINCT ticket_id)"
    else:
        table, where, count_expr = "admin_activity_log", "admin_id = ?", "COUNT(*)"

    start, end = msk_period_bounds(period, now)
    now_utc = _utc_naive(now)
    bucket_expr = (
        "strftime('%Y-%m-%d %H:00', created_at, '+3 hours')"
        if effective_granularity == "hour"
        else "strftime('%Y-%m-%d', created_at, '+3 hours')"
    )

    if start is None:
        condition = "AND 1=1"
        params: list[Any] = [admin_id]
        min_bucket = await _fetchval(
            conn,
            f"SELECT MIN({bucket_expr}) FROM {table} WHERE {where}",
            admin_id,
        )
        if min_bucket:
            start_date = datetime.fromisoformat(str(min_bucket)[:10]).date()
        else:
            start_date = msk_date(now_utc)
    else:
        condition = "AND created_at >= ? AND created_at < ?"
        params = [admin_id, _dt_text(start), _dt_text(end)]
        start_date = msk_date(start)

    rows = await _fetchall(
        conn,
        f"SELECT {bucket_expr} AS bucket, {count_expr} AS value "
        f"FROM {table} WHERE {where} {condition} GROUP BY bucket ORDER BY bucket ASC",
        *params,
    )
    values_by_bucket = {str(row[0]): int(row[1] or 0) for row in rows}

    if effective_granularity == "hour":
        now_msk = now_utc.replace(tzinfo=timezone.utc).astimezone(MSK)
        hour_start = now_msk.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
        buckets = [hour_start + timedelta(hours=i) for i in range(24)]
        keys = [bucket.strftime("%Y-%m-%d %H:00") for bucket in buckets]
        return [
            {
                "label": key[11:],
                "value": values_by_bucket.get(key, 0),
                "bucket": key,
            }
            for key in keys
        ]

    today = msk_date(now_utc)
    timeline: list[dict[str, Any]] = []
    current = start_date
    while current <= today:
        key = current.isoformat()
        timeline.append(
            {
                "label": current.strftime("%d.%m"),
                "value": values_by_bucket.get(key, 0),
                "bucket": key,
            }
        )
        current += timedelta(days=1)
    return timeline


async def get_activity_timeline(
    conn: aiosqlite.Connection,
    admin_id: int,
    period: str = "all_time",
    granularity: str = "day",
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Точки временной линии активности (действия) для графика."""
    return await _metric_timeline(
        conn, admin_id, "actions_count", period, granularity, now=now
    )


async def get_chart_data(
    conn: aiosqlite.Connection,
    admin_id: int,
    metric: str = "actions_count",
    period: str = "all_time",
    granularity: str = "day",
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Данные для графика: метки и значения по календарным окнам МСК."""
    if metric not in STATS_METRICS:
        raise ValueError(f"Unknown stats metric: {metric}")
    points = await _metric_timeline(
        conn, admin_id, metric, period, granularity, now=now
    )
    return {
        "labels": [point["label"] for point in points],
        "values": [int(point["value"]) for point in points],
        "metric": metric,
        "period": period,
        "palette": {"bg": "#1a2f2f", "bars": ["#9ccc65", "#dce775", "#fff176"]},
    }


async def get_admin_by_telegram_username(
    conn: aiosqlite.Connection, telegram_username: str
) -> aiosqlite.Row | None:
    """Возвращает админа по Telegram username без учёта регистра и ведущего '@'."""
    target = _normalize_username(telegram_username)
    if target is None:
        return None
    target_key = target.casefold()
    rows = await _fetchall(conn, "SELECT * FROM admins ORDER BY id ASC")
    for row in rows:
        if (_normalize_username(row["telegram_username"]) or "").casefold() == target_key:
            return row
    return None


async def list_assigned_tickets(
    conn: aiosqlite.Connection, admin_id: int, *, limit: int = 5, offset: int = 0
) -> list[Any]:
    """Тикеты, назначенные админу: сначала критические/повышенные, затем активные."""
    return await _fetchall(
        conn,
        """
        SELECT
            t.id,
            t.public_ref,
            t.category_id,
            t.status,
            t.priority,
            t.created_at,
            t.closed_at,
            c.name AS category_name,
            c.slug AS category_slug,
            u.first_name AS user_first_name,
            u.last_name AS user_last_name,
            u.username AS user_username,
            MAX(m.created_at) AS last_message_at,
            COUNT(m.id) AS messages_count
        FROM tickets AS t
        JOIN categories c ON c.id = t.category_id
        JOIN users u ON u.id = t.user_id
        LEFT JOIN messages AS m ON m.ticket_id = t.id
        WHERE t.assigned_admin_id = ?
        GROUP BY t.id, t.public_ref, t.category_id, t.status, t.priority, t.created_at, t.closed_at, c.name, c.slug, u.first_name, u.last_name, u.username
        ORDER BY
            CASE t.priority WHEN 2 THEN 0 WHEN 1 THEN 1 ELSE 2 END,
            CASE t.status
                WHEN 'in_progress' THEN 0
                WHEN 'waiting_user' THEN 1
                WHEN 'open' THEN 2
                ELSE 3
            END,
            COALESCE(MAX(m.created_at), t.created_at) DESC,
            t.id DESC
        LIMIT ? OFFSET ?
        """,
        admin_id,
        limit,
        offset,
    )


async def list_active_tickets_by_admin(
    conn: aiosqlite.Connection,
) -> dict[int, list[int]]:
    """Возвращает незакрытые тикеты по админам: {admin_id: [ticket_id, ...]}.

    Активными считаются тикеты со статусами open, in_progress и waiting_user;
    закрытые не мешают админу принимать новые тикеты.
    """
    rows = await _fetchall(
        conn,
        """
        SELECT assigned_admin_id AS admin_id, id
        FROM tickets
        WHERE status IN ('open', 'in_progress', 'waiting_user')
          AND assigned_admin_id IS NOT NULL
        ORDER BY id ASC
        """,
    )
    grouped: dict[int, list[int]] = {}
    for row in rows:
        grouped.setdefault(int(row["admin_id"]), []).append(int(row["id"]))
    return grouped


async def list_active_tickets_for_card_sync(
    conn: aiosqlite.Connection, limit: int = 200
) -> list[Any]:
    """Активные тикеты для обновления клавиатур карточек при запуске.

    Нужны минимум id, public_ref и назначенный админ; остальные поля
    карточке не требуются (текст не переписываем).
    """
    return await _fetchall(
        conn,
        """
        SELECT t.id, t.public_ref, t.assigned_admin_id, t.status
        FROM tickets AS t
        WHERE t.status IN ('open', 'in_progress', 'waiting_user')
        ORDER BY t.id ASC
        LIMIT ?
        """,
        int(limit),
    )



async def count_active_tickets_by_admin(conn: aiosqlite.Connection) -> dict[int, int]:
    """Считает активные тикеты по админам: {admin_id: количество}."""
    rows = await _fetchall(
        conn,
        """
        SELECT assigned_admin_id AS admin_id, COUNT(*) AS cnt
        FROM tickets
        WHERE status IN ('open', 'in_progress', 'waiting_user')
          AND assigned_admin_id IS NOT NULL
        GROUP BY assigned_admin_id
        """,
    )
    return {int(row["admin_id"]): int(row["cnt"]) for row in rows}


async def count_owner_notes(conn: aiosqlite.Connection, owner_id: int) -> int:
    """Всего заметок владельца (открытых и закрытых)."""
    value = await _fetchval(
        conn, "SELECT COUNT(*) FROM owner_notes WHERE owner_id = ?", int(owner_id)
    )
    return int(value or 0)


async def list_dashboard_rest_records(
    conn: aiosqlite.Connection, limit: int = 50
) -> list[aiosqlite.Row]:
    """Активные записи реестра отдыха с данными админа — для дашбордов.

    admin_id в rest_registry хранит tg_user_id, поэтому join идёт по admins.tg_user_id.
    """
    return await _fetchall(
        conn,
        """
        SELECT r.id, r.admin_id, r.admin_name, r.reason, r.return_at, r.notified
        FROM rest_registry AS r
        JOIN admins AS a ON a.tg_user_id = r.admin_id
        WHERE r.notified = 0
          AND r.attempts < 5
          AND a.is_active = 1
          AND a.role IN ('owner', 'co_owner', 'admin')
        ORDER BY r.return_at ASC, r.id ASC
        LIMIT ?
        """,
        int(limit),
    )


async def count_assigned_tickets(conn: aiosqlite.Connection, admin_id: int) -> int:
    """Общее число тикетов, назначенных админу (для пагинации)."""
    value = await _fetchval(
        conn, "SELECT COUNT(*) FROM tickets WHERE assigned_admin_id = ?", admin_id
    )
    return int(value or 0)


async def count_closed_tickets_by_admin(
    conn: aiosqlite.Connection, admin_id: int
) -> int:
    """Закрытые тикеты, назначенные админу (все время)."""
    return int(
        await _fetchval(
            conn,
            "SELECT COUNT(*) FROM tickets "
            "WHERE status = 'closed' AND assigned_admin_id = ?",
            int(admin_id),
        )
        or 0
    )


async def get_closed_tickets_counts_by_admin(
    conn: aiosqlite.Connection,
) -> dict[int, int]:
    """Закрытые тикеты по админам (все время) — одна выборка для списка."""
    rows = await _fetchall(
        conn,
        """
        SELECT assigned_admin_id AS admin_id, COUNT(*) AS closed
        FROM tickets
        WHERE status = 'closed' AND assigned_admin_id IS NOT NULL
        GROUP BY assigned_admin_id
        """,
    )
    return {int(row["admin_id"]): int(row["closed"]) for row in rows}


async def get_ticket_messages(conn: aiosqlite.Connection, ticket_id: int) -> list[Any]:
    """История сообщений тикета в хронологическом порядке."""
    return await _fetchall(
        conn,
        "SELECT * FROM messages WHERE ticket_id = ? ORDER BY created_at ASC, id ASC",
        ticket_id,
    )


async def get_ticket_preview(conn: aiosqlite.Connection, ticket_id: int) -> str:
    """Первый пользовательский текст тикета — сводка «Суть» в карточке."""
    row = await _fetchone(
        conn,
        """
        SELECT text, caption FROM messages
        WHERE ticket_id = ? AND sender_type = 'user'
        ORDER BY created_at ASC, id ASC
        LIMIT 1
        """,
        int(ticket_id),
    )
    if row is None:
        return ""
    value = _field(row, "text") or _field(row, "caption") or ""
    return " ".join(str(value).split())


async def get_rp_action_by_id(conn: aiosqlite.Connection, rp_action_id: int) -> aiosqlite.Row | None:
    """Возвращает RP-действие по id."""
    return await _fetchone(conn, "SELECT * FROM rp_actions WHERE id = ?", rp_action_id)


async def set_bond_request_message(
    conn: aiosqlite.Connection, bond_id: int, chat_id: int, message_id: int
) -> None:
    """Запоминает сообщение заявки на связь для последующего редактирования."""
    await _execute(
        conn,
        "UPDATE bonds SET request_chat_id = ?, request_message_id = ? WHERE id = ?",
        chat_id,
        message_id,
        bond_id,
    )


def _dnd_now_naive() -> datetime:
    """Текущий момент в UTC без tz (совпадает с форматом storage-колонок)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_db_datetime(value: Any) -> datetime | None:
    """Парсит DATETIME из SQLite (строка или datetime) в naive UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace(" ", "T"))
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def is_dnd_admin_row(admin: Any, now: datetime | None = None) -> bool:
    """True, если админ в режиме DND на момент now (naive UTC)."""
    if not _field(admin, "is_dnd_active", 0):
        return False
    until = _parse_db_datetime(_field(admin, "dnd_until"))
    if until is None:
        # Активный флаг без срока: считаем, что режим держится до ручного выключения.
        return True
    if now is None:
        now = _dnd_now_naive()
    return until > now


def format_dnd_until_hhmm(value: Any) -> str:
    """HH:MM по Europe/Moscow для dnd_until, сохранённого в UTC."""
    parsed = _parse_db_datetime(value)
    if parsed is None:
        return "—"
    moscow = timezone(timedelta(hours=3))
    return parsed.replace(tzinfo=timezone.utc).astimezone(moscow).strftime("%H:%M")


async def is_dnd_admin(conn: aiosqlite.Connection, admin_id: int, now: datetime | None = None) -> bool:
    """Проверяет режим DND конкретного админа по БД."""
    admin = await get_admin_by_id(conn, int(admin_id))
    return admin is not None and is_dnd_admin_row(admin, now)


async def fetch_active_dnd_admins(
    conn: aiosqlite.Connection, now: datetime | None = None
) -> list[Any]:
    """Админы, у которых DND активен на момент now (naive UTC)."""
    current = _dnd_now_naive() if now is None else now
    now_str = current.strftime("%Y-%m-%d %H:%M:%S")
    return await _fetchall(
        conn,
        """
        SELECT * FROM admins
        WHERE COALESCE(is_dnd_active, 0) = 1
          AND (dnd_until IS NULL OR dnd_until = '' OR dnd_until > ?)
        ORDER BY id ASC
        """,
        now_str,
    )


async def fetch_expired_dnd_admins(
    conn: aiosqlite.Connection, now: datetime | None = None
) -> list[Any]:
    """Админы, чей срок DND истёк, но флаг ещё включён."""
    current = _dnd_now_naive() if now is None else now
    now_str = current.strftime("%Y-%m-%d %H:%M:%S")
    return await _fetchall(
        conn,
        """
        SELECT * FROM admins
        WHERE COALESCE(is_dnd_active, 0) = 1
          AND dnd_until IS NOT NULL
          AND dnd_until != ''
          AND dnd_until <= ?
        ORDER BY id ASC
        """,
        now_str,
    )


async def set_dnd_mode(
    conn: aiosqlite.Connection, admin_id: int, dnd_until: datetime
) -> Any | None:
    """Включает DND на срок до dnd_until (naive UTC или aware; tz приводится к UTC)."""
    if dnd_until.tzinfo is not None:
        dnd_until = dnd_until.astimezone(timezone.utc).replace(tzinfo=None)
    until_str = dnd_until.strftime("%Y-%m-%d %H:%M:%S")
    return await _fetchone(
        conn,
        "UPDATE admins SET dnd_until = ?, is_dnd_active = 1 WHERE id = ? RETURNING *",
        until_str,
        int(admin_id),
    )


async def clear_dnd_mode(conn: aiosqlite.Connection, admin_id: int) -> Any | None:
    """Снимает DND и очищает срок."""
    return await _fetchone(
        conn,
        "UPDATE admins SET is_dnd_active = 0, dnd_until = NULL WHERE id = ? RETURNING *",
        int(admin_id),
    )


async def count_dnd_active(conn: aiosqlite.Connection, now: datetime | None = None) -> int:
    """Сколько админов сейчас в DND."""
    current = _dnd_now_naive() if now is None else now
    now_str = current.strftime("%Y-%m-%d %H:%M:%S")
    value = await _fetchval(
        conn,
        """
        SELECT COUNT(*) FROM admins
        WHERE COALESCE(is_dnd_active, 0) = 1
          AND (dnd_until IS NULL OR dnd_until = '' OR dnd_until > ?)
        """,
        now_str,
    )
    return int(value or 0)


async def get_admin_duty_status(conn: aiosqlite.Connection, admin_id: int) -> str:
    """Статус дежурства; DND и отдых дают off_duty, иначе доступность по флагам."""
    admin = await get_admin_by_id(conn, int(admin_id))
    if admin is None or not _field_fallback(admin, "is_active", 1) or _field_fallback(admin, "is_on_vacation", 0):
        return "off_duty"
    if is_dnd_admin_row(admin):
        return "off_duty"

    row = await _fetchone(
        conn, "SELECT status, available_until FROM admin_duty_states WHERE admin_id = ?", admin_id
    )
    if row is not None:
        if row["status"] == "available" and row["available_until"] and row["available_until"] < "":
            pass
        # Сравнение с CURRENT_TIMESTAMP делает SQL ниже точнее строкового парсинга здесь.
        fresh = await _fetchval(
            conn,
            """
            SELECT COUNT(*) FROM admin_duty_states
            WHERE admin_id = ? AND status = 'available'
              AND (available_until IS NULL OR available_until >= CURRENT_TIMESTAMP)
            """,
            admin_id,
        )
        if fresh:
            return "available"
        return str(row["status"]) if row["status"] != "available" else "off_duty"
    return "available"


def _field_fallback(item: Any, name: str, default: Any = None) -> Any:
    try:
        return item[name]
    except Exception:
        return getattr(item, name, default)


async def set_admin_duty_status(
    conn: aiosqlite.Connection,
    admin_id: int,
    status: str,
    available_until: str | None = None,
) -> None:
    """Устанавливает статус дежурства админа (upsert)."""
    await _execute(
        conn,
        """
        INSERT INTO admin_duty_states (admin_id, status, available_until, updated_at)
        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(admin_id) DO UPDATE SET
            status = EXCLUDED.status,
            available_until = EXCLUDED.available_until,
            updated_at = CURRENT_TIMESTAMP
        """,
        admin_id,
        status,
        available_until,
    )


async def get_admin_duty_state(
    conn: aiosqlite.Connection, admin_id: int
) -> aiosqlite.Row | None:
    """Возвращает строку состояния дежурства админа (включая started_at)."""
    return await _fetchone(
        conn,
        "SELECT status, available_until, started_at FROM admin_duty_states WHERE admin_id = ?",
        admin_id,
    )


async def start_admin_shift(
    conn: aiosqlite.Connection,
    admin_id: int,
    duration_minutes: int | None,
) -> None:
    """Открывает смену (совместимость). Делегирует в set_admin_shift."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    end = None if duration_minutes is None else now + timedelta(minutes=duration_minutes)
    await set_admin_shift(conn, int(admin_id), on_shift=True, shift_end_time=end)


async def end_admin_shift(conn: aiosqlite.Connection, admin_id: int) -> None:
    """Закрывает смену (совместимость). Делегирует в set_admin_shift(False)."""
    await set_admin_shift(conn, int(admin_id), on_shift=False)


async def set_admin_shift(
    conn: aiosqlite.Connection,
    admin_id: int,
    *,
    on_shift: bool,
    shift_end_time: datetime | None = None,
) -> None:
    """Синхронизирует статус смены в admins и admin_duty_states.

    admins.is_on_shift / shift_end_time — источник для публичного списка
    (get_on_shift_tags). admin_duty_states — для созывов/статуса. Обе
    таблицы обновляются в одной транзакции, чтобы не разъехались.
    """
    admin_id = int(admin_id)
    end_str = (
        shift_end_time.strftime("%Y-%m-%d %H:%M:%S")
        if shift_end_time is not None
        else None
    )
    now_str = datetime.now(timezone.utc).replace(tzinfo=None).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    async with db_lock():
        await conn.execute(
            "UPDATE admins SET is_on_shift = ?, shift_end_time = ? WHERE id = ?",
            (1 if on_shift else 0, end_str, admin_id),
        )
        if on_shift:
            await conn.execute(
                """
                INSERT INTO admin_duty_states
                    (admin_id, status, available_until, started_at, updated_at)
                VALUES (?, 'available', ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(admin_id) DO UPDATE SET
                    status = 'available',
                    available_until = EXCLUDED.available_until,
                    started_at = EXCLUDED.started_at,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (admin_id, end_str, now_str),
            )
        else:
            await conn.execute(
                """
                INSERT INTO admin_duty_states
                    (admin_id, status, available_until, started_at, updated_at)
                VALUES (?, 'off_duty', NULL, NULL, CURRENT_TIMESTAMP)
                ON CONFLICT(admin_id) DO UPDATE SET
                    status = 'off_duty',
                    available_until = NULL,
                    started_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (admin_id,),
            )
        await conn.commit()


async def get_on_shift_tags(conn: aiosqlite.Connection) -> list[str]:
    """Отсортированные публичные теги админов, которые сейчас на смене.

    Учитываются только явные смены (is_on_shift=1) с неистёкшим сроком,
    активные админы без отпуска и без активного DND. Админы без тега
    в список не попадают. NULL-теги не конфликтуют уникальным индексом.
    """
    rows = await _fetchall(
        conn,
        """
        SELECT admin_tag
        FROM admins
        WHERE COALESCE(is_on_shift, 0) = 1
          AND admin_tag IS NOT NULL
          AND TRIM(admin_tag) <> ''
          AND COALESCE(is_active, 1) != 0
          AND COALESCE(is_on_vacation, 0) = 0
          AND (shift_end_time IS NULL OR shift_end_time >= CURRENT_TIMESTAMP)
          AND NOT (
              COALESCE(is_dnd_active, 0) = 1
              AND (dnd_until IS NULL OR dnd_until = '' OR dnd_until > CURRENT_TIMESTAMP)
          )
        ORDER BY admin_tag COLLATE NOCASE ASC
        """,
    )
    return [str(row["admin_tag"]) for row in rows]


async def list_on_shift_admins(conn: aiosqlite.Connection) -> list[Any]:
    """Админы с явной активной сменой (status='available', срок не истёк).

    Отличается от get_admin_duty_status: та возвращает 'available' и для
    отсутствия записи (админ доступен для созывов), а здесь показываем
    только тех, кто реально нажал «Встать на смену».
    """
    return await _fetchall(
        conn,
        """
        SELECT a.*
        FROM admins AS a
        INNER JOIN admin_duty_states AS d ON d.admin_id = a.id
        WHERE COALESCE(a.is_active, 1) != 0
          AND COALESCE(a.is_on_vacation, 0) = 0
          AND d.status = 'available'
          AND (d.available_until IS NULL OR d.available_until >= CURRENT_TIMESTAMP)
          AND NOT (
              COALESCE(a.is_dnd_active, 0) = 1
              AND (a.dnd_until IS NULL OR a.dnd_until = '' OR a.dnd_until > CURRENT_TIMESTAMP)
          )
        ORDER BY a.id ASC
        """,
    )


async def get_available_admin_tags(conn: aiosqlite.Connection) -> list[str]:
    """Теги активных админов, доступных для тикетов.

    Админ доступен, если он активен, не в отпуске, нет активной записи
    в реестре отдыха и нет активного DND. Теги сортируются без учёта
    регистра. Используется в приватной панели владельца.
    """
    rows = await _fetchall(
        conn,
        """
        SELECT a.display_tag
        FROM admins AS a
        WHERE COALESCE(a.is_active, 1) != 0
          AND a.role IN ('owner', 'co_owner', 'admin')
          AND COALESCE(a.is_on_vacation, 0) = 0
          AND TRIM(COALESCE(a.display_tag, '')) <> ''
          AND NOT EXISTS (
              SELECT 1
              FROM rest_registry AS r
              WHERE r.admin_id = a.tg_user_id
                AND r.notified = 0
                AND r.attempts < 5
          )
          AND NOT (
              COALESCE(a.is_dnd_active, 0) = 1
              AND (a.dnd_until IS NULL OR a.dnd_until = '' OR a.dnd_until > CURRENT_TIMESTAMP)
          )
        ORDER BY a.display_tag COLLATE NOCASE ASC
        """,
    )
    return [str(row["display_tag"]) for row in rows]


async def list_owners(conn: aiosqlite.Connection) -> list[Any]:
    """Возвращает список всех владельцев."""
    return await _fetchall(
        conn, "SELECT * FROM admins WHERE role = 'owner' AND is_active = 1"
    )


async def delete_admin(
    conn: aiosqlite.Connection, admin_id: int
) -> bool:
    """Удаляет администратора по внутреннему id."""
    result = await delete_admin_by_id(conn, admin_id)
    return bool(result)


async def get_summons_candidates(
    conn: aiosqlite.Connection,
    category_id: int,
    *,
    exclude_admin_id: int | None = None,
    limit: int = 25,
) -> list[Any]:
    """Активные доступные админы категории или universal, без инициатора."""
    exclude_id = exclude_admin_id if exclude_admin_id is not None else -1
    return await _fetchall(
        conn,
        """
        SELECT a.*
        FROM admins AS a
        LEFT JOIN admin_duty_states AS d ON d.admin_id = a.id
        WHERE COALESCE(a.is_active, 1) != 0
          AND COALESCE(a.is_on_vacation, 0) = 0
          AND COALESCE(d.status, 'available') = 'available'
          AND (d.available_until IS NULL OR d.available_until >= CURRENT_TIMESTAMP)
          AND NOT (
              COALESCE(a.is_dnd_active, 0) = 1
              AND (a.dnd_until IS NULL OR a.dnd_until = '' OR a.dnd_until > CURRENT_TIMESTAMP)
          )
          AND a.id != ?
          AND EXISTS (
              SELECT 1
              FROM admin_categories AS ac
              JOIN categories AS c ON c.id = ac.category_id
              WHERE ac.admin_id = a.id AND (ac.category_id = ? OR c.slug = 'universal')
          )
        ORDER BY a.id ASC
        LIMIT ?
        """,
        exclude_id,
        category_id,
        limit,
    )


async def get_active_summons_for_ticket(
    conn: aiosqlite.Connection, ticket_id: int
) -> aiosqlite.Row | None:
    """Активный (pending) созыв тикета, если есть."""
    return await _fetchone(
        conn,
        """
        SELECT * FROM summons
        WHERE ticket_id = ? AND status = 'pending'
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        ticket_id,
    )


async def get_latest_summons_for_ticket(
    conn: aiosqlite.Connection, ticket_id: int
) -> aiosqlite.Row | None:
    """Самый свежий созыв тикета любого статуса (для cooldown)."""
    return await _fetchone(
        conn,
        "SELECT * FROM summons WHERE ticket_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
        ticket_id,
    )


async def create_summons(
    conn: aiosqlite.Connection,
    *,
    ticket_id: int,
    category_id: int | None,
    initiated_by_admin_id: int,
    reason: str | None,
    expires_at: str,
    priority: str = "high",
) -> aiosqlite.Row:
    """Создаёт запись созыва в статусе pending."""
    return await _fetchone(
        conn,
        """
        INSERT INTO summons (
            ticket_id, category_id, initiated_by_admin_id, reason, priority, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        RETURNING *
        """,
        ticket_id,
        category_id,
        initiated_by_admin_id,
        reason,
        priority,
        expires_at,
    )


async def get_summons_by_id(conn: aiosqlite.Connection, summons_id: int) -> aiosqlite.Row | None:
    """Возвращает созыв по id."""
    return await _fetchone(conn, "SELECT * FROM summons WHERE id = ?", summons_id)


async def insert_summons_recipient(
    conn: aiosqlite.Connection, summons_id: int, admin_id: int, tg_chat_id: int
) -> aiosqlite.Row:
    """Создаёт получателя созыва (до отправки помечается failed, затем sent)."""
    row = await _fetchone(
        conn,
        """
        INSERT INTO summons_recipients (summons_id, admin_id, status, tg_chat_id)
        VALUES (?, ?, 'failed', ?)
        ON CONFLICT(summons_id, admin_id) DO NOTHING
        RETURNING *
        """,
        summons_id,
        admin_id,
        tg_chat_id,
    )
    if row is not None:
        return row
    existing = await get_summons_recipient(conn, summons_id, admin_id)
    if existing is None:
        raise RuntimeError("Не удалось создать получателя созыва")
    return existing


async def get_summons_recipient(
    conn: aiosqlite.Connection, summons_id: int, admin_id: int
) -> aiosqlite.Row | None:
    """Возвращает получателя созыва по паре summons/admin."""
    return await _fetchone(
        conn,
        "SELECT * FROM summons_recipients WHERE summons_id = ? AND admin_id = ?",
        summons_id,
        admin_id,
    )


async def get_summons_recipients(conn: aiosqlite.Connection, summons_id: int) -> list[Any]:
    """Все получатели созыва в порядке создания."""
    return await _fetchall(
        conn,
        "SELECT * FROM summons_recipients WHERE summons_id = ? ORDER BY id ASC",
        summons_id,
    )


async def set_recipient_sent(
    conn: aiosqlite.Connection, recipient_id: int, tg_message_id: int
) -> None:
    """Помечает получателя отправленным и запоминает сообщение для редактирования."""
    await _execute(
        conn,
        """
        UPDATE summons_recipients
        SET status = 'sent', tg_message_id = ?, notified_at = CURRENT_TIMESTAMP, responded_at = NULL
        WHERE id = ?
        """,
        tg_message_id,
        recipient_id,
    )


async def set_recipient_failed(conn: aiosqlite.Connection, recipient_id: int) -> None:
    """Помечает попытку отправки получателю как failed."""
    await _execute(
        conn,
        "UPDATE summons_recipients SET status = 'failed' WHERE id = ?",
        recipient_id,
    )


async def decline_summons_recipient(
    conn: aiosqlite.Connection, summons_id: int, admin_id: int
) -> aiosqlite.Row | None:
    """Атомарно переводит ответ отправившегося адресата в declined."""
    return await _fetchone(
        conn,
        """
        UPDATE summons_recipients
        SET status = 'declined', responded_at = CURRENT_TIMESTAMP
        WHERE summons_id = ? AND admin_id = ? AND status = 'sent'
        RETURNING *
        """,
        summons_id,
        admin_id,
    )


async def claim_summons(
    conn: aiosqlite.Connection, summons_id: int, admin_id: int
) -> dict[str, Any] | None:
    """Атомарно захватывает созыв, назначает тикет и создаёт duty-сессию.

    Возвращает словарь с id/ticket_id только при первом успешном захвате;
    уже занятый/закрытый/истёкший созыв возвращает None без побочных эффектов.
    """
    try:
        await conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        pass
    try:
        cursor = await conn.execute(
            """
            UPDATE summons
            SET status = 'claimed', claimed_by_admin_id = ?, claimed_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending'
            RETURNING id, ticket_id
            """,
            (admin_id, summons_id),
        )
        row = await cursor.fetchone()
        if row is None:
            await conn.rollback()
            return None
        data = dict(row)
        ticket_id = int(data["ticket_id"])
        cursor = await conn.execute(
            """
            UPDATE tickets
            SET assigned_admin_id = ?, status = 'in_progress'
            WHERE id = ? AND status <> 'closed'
              AND (assigned_admin_id IS NULL OR assigned_admin_id = ?)
            RETURNING id
            """,
            (admin_id, ticket_id, admin_id),
        )
        if await cursor.fetchone() is None:
            await conn.rollback()
            return None
        await conn.execute(
            """
            UPDATE summons_recipients
            SET status = 'accepted', responded_at = CURRENT_TIMESTAMP
            WHERE summons_id = ? AND admin_id = ?
            """,
            (summons_id, admin_id),
        )
        await conn.execute(
            """
            INSERT INTO duty_sessions (admin_id, ticket_id, summons_id, started_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (admin_id, ticket_id, summons_id),
        )
        await conn.execute(
            """
            INSERT INTO admin_duty_states (admin_id, status, updated_at)
            VALUES (?, 'busy', CURRENT_TIMESTAMP)
            ON CONFLICT(admin_id) DO UPDATE SET status = 'busy', updated_at = CURRENT_TIMESTAMP
            """,
            (admin_id,),
        )
        await conn.commit()
        return data
    except Exception:
        await conn.rollback()
        raise


async def cancel_summons(conn: aiosqlite.Connection, summons_id: int) -> aiosqlite.Row | None:
    """Отменяет pending-созыв."""
    return await _fetchone(
        conn,
        "UPDATE summons SET status = 'cancelled' WHERE id = ? AND status = 'pending' RETURNING *",
        summons_id,
    )


async def expire_summons(conn: aiosqlite.Connection, summons_id: int) -> dict[str, Any] | None:
    """Истекает pending-созыв и переводит отправленных получателей в expired."""
    try:
        await conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        pass
    try:
        cursor = await conn.execute(
            "UPDATE summons SET status = 'expired' WHERE id = ? AND status = 'pending' RETURNING id, ticket_id",
            (summons_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            await conn.rollback()
            return None
        data = dict(row)
        await conn.execute(
            "UPDATE summons_recipients SET status = 'expired' WHERE summons_id = ? AND status = 'sent'",
            (summons_id,),
        )
        await conn.commit()
        return data
    except Exception:
        await conn.rollback()
        raise


async def list_pending_summons(conn: aiosqlite.Connection) -> list[Any]:
    """Все pending-созывы для фонового воркера эскалаций."""
    return await _fetchall(
        conn,
        "SELECT * FROM summons WHERE status = 'pending' ORDER BY created_at ASC, id ASC",
    )


async def mark_escalation_level(
    conn: aiosqlite.Connection, summons_id: int, level: int
) -> bool:
    """Атомарно продвигает уровень эскалации, если он ещё не достигнут."""
    row = await _fetchone(
        conn,
        """
        UPDATE summons
        SET escalation_level = ?, escalated_at = CURRENT_TIMESTAMP
        WHERE id = ? AND status = 'pending' AND escalation_level < ?
        RETURNING id
        """,
        level,
        summons_id,
        level,
    )
    return row is not None


async def get_bot_state(conn: aiosqlite.Connection, key: str) -> str | None:
    """Служебное значение из bot_state (или None). Не статистика: флаги/состояние."""
    row = await _fetchone(conn, "SELECT value FROM bot_state WHERE key = ?", key)
    return row[0] if row is not None else None


async def set_bot_state(conn: aiosqlite.Connection, key: str, value: str) -> None:
    """Сохраняет служебное значение в bot_state (upsert)."""
    await _execute(
        conn,
        """
        INSERT INTO bot_state (key, value, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
        """,
        key,
        value,
    )


async def try_mark_summons_callback(
    conn: aiosqlite.Connection,
    callback_id: str,
    *,
    ticket_id: int | None = None,
    action: str | None = None,
    admin_id: int | None = None,
) -> bool:
    """Идемпотентно фиксирует callback созыва с метаданными действия."""
    row = await _fetchone(
        conn,
        """
        INSERT INTO callback_idempotency (callback_id, ticket_id, action, admin_id)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(callback_id) DO NOTHING
        RETURNING callback_id
        """,
        callback_id,
        ticket_id,
        action,
        admin_id,
    )
    return row is not None


# --- Модерация: баны пользователей, варны и муты админов, аудит ---


def moderation_now() -> datetime:
    """Текущее UTC-время без tzinfo — формат CURRENT_TIMESTAMP в SQLite."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def format_db_datetime(value: datetime) -> str:
    """Форматирует datetime в строку 'YYYY-MM-DD HH:MM:SS' для DATETIME-колонок."""
    return value.strftime("%Y-%m-%d %H:%M:%S")


async def is_user_banned(conn: aiosqlite.Connection, tg_user_id: int) -> bool:
    """True, если пользователь забанен и срок бана не истёк (истёкший бан снимается лениво)."""
    user = await get_user_by_tg_id(conn, tg_user_id)
    if user is None or not user["is_banned"]:
        return False
    expires_at = user["ban_expires_at"] if "ban_expires_at" in user.keys() else None
    if expires_at and str(expires_at) <= format_db_datetime(moderation_now()):
        await clear_user_ban(conn, tg_user_id)
        return False
    return True


async def set_user_ban(
    conn: aiosqlite.Connection,
    tg_user_id: int,
    *,
    reason: str,
    expires_at: datetime | None,
) -> aiosqlite.Row:
    """Банит пользователя (создаёт запись при отсутствии); expires_at=None — перманентный бан."""
    await ensure_user(conn, tg_user_id)
    return await _fetchone(
        conn,
        """
        UPDATE users SET is_banned = 1, ban_reason = ?, ban_expires_at = ?
        WHERE tg_user_id = ? RETURNING *
        """,
        reason or None,
        format_db_datetime(expires_at) if expires_at is not None else None,
        tg_user_id,
    )


async def clear_user_ban(conn: aiosqlite.Connection, tg_user_id: int) -> aiosqlite.Row | None:
    """Снимает бан пользователя; возвращает обновлённую запись или None."""
    return await _fetchone(
        conn,
        """
        UPDATE users SET is_banned = 0, ban_reason = NULL, ban_expires_at = NULL
        WHERE tg_user_id = ? RETURNING *
        """,
        tg_user_id,
    )


async def list_banned_users(conn: aiosqlite.Connection) -> list[aiosqlite.Row]:
    """Активно забаненные пользователи (срок не истёк), свежие первыми."""
    now = format_db_datetime(moderation_now())
    return await _fetchall(
        conn,
        """
        SELECT * FROM users
        WHERE is_banned != 0 AND (ban_expires_at IS NULL OR ban_expires_at > ?)
        ORDER BY id DESC
        """,
        now,
    )


async def close_open_tickets_by_user(conn: aiosqlite.Connection, user_id: int) -> int:
    """Закрывает все незакрытые тикеты пользователя как закрытые модерацией."""
    cursor = await conn.execute(
        """
        UPDATE tickets
        SET status = 'closed', closed_at = CURRENT_TIMESTAMP,
            closed_reason = 'closed_by_moderation'
        WHERE user_id = ? AND status <> 'closed'
        """,
        (user_id,),
    )
    await conn.commit()
    return int(cursor.rowcount or 0)


async def return_admin_tickets_to_pool(conn: aiosqlite.Connection, admin_id: int) -> int:
    """Возвращает назначенные админу открытые тикеты (in_progress/waiting_user) в общий пул."""
    cursor = await conn.execute(
        """
        UPDATE tickets SET status = 'open', assigned_admin_id = NULL
        WHERE assigned_admin_id = ? AND status IN ('in_progress', 'waiting_user')
        """,
        (admin_id,),
    )
    await conn.commit()
    return int(cursor.rowcount or 0)


async def issue_admin_warning(
    conn: aiosqlite.Connection,
    *,
    admin_id: int,
    issued_by_admin_id: int,
    reason: str,
    expires_at: datetime | None,
) -> aiosqlite.Row:
    """Создаёт предупреждение в существующей таблице warnings; expires_at=None — перманентное."""
    return await _fetchone(
        conn,
        """
        INSERT INTO warnings (admin_id, issued_by_admin_id, reason, expires_at, is_permanent)
        VALUES (?, ?, ?, ?, ?)
        RETURNING *
        """,
        admin_id,
        issued_by_admin_id,
        reason,
        format_db_datetime(expires_at) if expires_at is not None else None,
        1 if expires_at is None else 0,
    )


async def list_active_admin_warnings(
    conn: aiosqlite.Connection, admin_id: int
) -> list[aiosqlite.Row]:
    """Активные предупреждения админа (перманентные или с expires_at в будущем)."""
    now = format_db_datetime(moderation_now())
    return await _fetchall(
        conn,
        """
        SELECT * FROM warnings
        WHERE admin_id = ? AND (expires_at IS NULL OR expires_at > ?)
        ORDER BY created_at ASC, id ASC
        """,
        admin_id,
        now,
    )


async def count_active_admin_warnings(conn: aiosqlite.Connection, admin_id: int) -> int:
    """Число активных предупреждений админа."""
    return len(await list_active_admin_warnings(conn, admin_id))


async def clear_admin_warning(conn: aiosqlite.Connection, warning_id: int) -> bool:
    """Снимает одно предупреждение (expires_at уходит в прошлое), не удаляя историю."""
    cursor = await conn.execute(
        "UPDATE warnings SET expires_at = ? WHERE id = ?",
        (format_db_datetime(moderation_now()), warning_id),
    )
    await conn.commit()
    return cursor.rowcount > 0


# --- Публичные варны пользователей (/warn /unwarn в группах) ---


async def issue_user_warning(
    conn: aiosqlite.Connection,
    *,
    user_id: int,
    admin_id: int,
    reason: str,
    expires_at: int | None = None,
) -> aiosqlite.Row:
    """Создаёт публичное предупреждение пользователя (таблица user_warnings)."""
    if expires_at is not None:
        return await _fetchone(
            conn,
            """
            INSERT INTO user_warnings (user_id, admin_id, reason, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?)
            RETURNING *
            """,
            int(user_id),
            int(admin_id),
            reason,
            int(expires_at),
            int(time.time()),
        )
    return await _fetchone(
        conn,
        """
        INSERT INTO user_warnings (user_id, admin_id, reason, created_at)
        VALUES (?, ?, ?, ?)
        RETURNING *
        """,
        int(user_id),
        int(admin_id),
        reason,
        int(time.time()),
    )


async def list_user_warnings(conn: aiosqlite.Connection, user_id: int) -> list[aiosqlite.Row]:
    """Все варны пользователя, свежие первыми."""
    return await _fetchall(
        conn,
        "SELECT * FROM user_warnings WHERE user_id = ? ORDER BY created_at DESC, id DESC",
        int(user_id),
    )


async def count_user_warnings(conn: aiosqlite.Connection, user_id: int) -> int:
    """Число варнов пользователя (для счётчика X/3)."""
    value = await _fetchval(
        conn, "SELECT COUNT(*) FROM user_warnings WHERE user_id = ?", int(user_id)
    )
    return int(value or 0)


async def clear_last_user_warning(conn: aiosqlite.Connection, user_id: int) -> bool:
    """Удаляет самый свежий варн пользователя. False — варнов нет."""
    cursor = await conn.execute(
            "DELETE FROM user_warnings WHERE id = ("
            " SELECT id FROM user_warnings WHERE user_id = ?"
            " ORDER BY id DESC LIMIT 1"
            ")",
            (int(user_id),),
        )
    await conn.commit()
    return cursor.rowcount > 0


async def list_all_active_warnings(conn: aiosqlite.Connection) -> list[Any]:
    """Все активные предупреждения с тегами цели и выдавшего — для панели владельца."""
    now = format_db_datetime(moderation_now())
    return await _fetchall(
        conn,
        """
        SELECT w.*, a.display_tag AS target_tag, a.tg_user_id AS target_tg_id,
               b.display_tag AS issuer_tag
        FROM warnings AS w
        JOIN admins AS a ON a.id = w.admin_id
        LEFT JOIN admins AS b ON b.id = w.issued_by_admin_id
        WHERE w.expires_at IS NULL OR w.expires_at > ?
        ORDER BY w.created_at ASC, w.id ASC
        """,
        now,
    )


# --- Брак: создание, принятие, отклонение, расторжение ---


async def create_marriage(
    conn: aiosqlite.Connection,
    user_a: int,
    user_b: int,
    *,
    request_chat_id: int | None = None,
    request_message_id: int | None = None,
) -> aiosqlite.Row:
    return await _fetchone(
        conn,
        """
        INSERT INTO marriages (user_a, user_b, status, request_chat_id, request_message_id)
        VALUES (?, ?, 'pending', ?, ?)
        RETURNING *
        """,
        user_a,
        user_b,
        request_chat_id,
        request_message_id,
    )


async def get_marriage_by_id(conn: aiosqlite.Connection, marriage_id: int) -> aiosqlite.Row | None:
    return await _fetchone(conn, "SELECT * FROM marriages WHERE id = ?", marriage_id)


async def get_marriage_between(
    conn: aiosqlite.Connection,
    admin_a: int,
    admin_b: int,
    *,
    statuses: tuple[str, ...] = ("pending", "active"),
) -> aiosqlite.Row | None:
    placeholders = ", ".join("?" for _ in statuses)
    return await _fetchone(
        conn,
        f"""
        SELECT * FROM marriages
        WHERE ((user_a = ? AND user_b = ?) OR (user_a = ? AND user_b = ?))
          AND status IN ({placeholders})
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        admin_a,
        admin_b,
        admin_b,
        admin_a,
        *statuses,
    )


async def list_marriages_for_admin(conn: aiosqlite.Connection, admin_id: int) -> list[Any]:
    return await _fetchall(
        conn,
               """
        SELECT * FROM marriages
        WHERE user_a = ? OR user_b = ?
        ORDER BY created_at DESC, id DESC
        """,
        admin_id,
        admin_id,
    )


async def accept_marriage(
    conn: aiosqlite.Connection, marriage_id: int, user_b: int
) -> aiosqlite.Row | None:
    return await _fetchone(
        conn,
        """
        UPDATE marriages
        SET status = 'active', created_at = CURRENT_TIMESTAMP, ended_at = NULL
        WHERE id = ? AND user_b = ? AND status = 'pending'
        RETURNING *
        """,
        marriage_id,
        user_b,
    )


async def decline_marriage(
    conn: aiosqlite.Connection, marriage_id: int, user_b: int
) -> aiosqlite.Row | None:
    return await _fetchone(
        conn,
        """
        UPDATE marriages
        SET status = 'ended', ended_at = CURRENT_TIMESTAMP
        WHERE id = ? AND user_b = ? AND status = 'pending'
        RETURNING *
        """,
        marriage_id,
        user_b,
    )


async def end_marriage(
    conn: aiosqlite.Connection, marriage_id: int
) -> aiosqlite.Row | None:
    return await _fetchone(
        conn,
        """
        UPDATE marriages
        SET status = 'ended', ended_at = CURRENT_TIMESTAMP
        WHERE id = ? AND status = 'active'
        RETURNING *
        """,
        marriage_id,
    )


# ---------------------------------------------------------------------------
# Реестр отдыхающих (Rest Registry)
# ---------------------------------------------------------------------------

REST_ACTIVE_ROLES = ("owner", "co_owner", "admin")
REST_PANEL_ROLES = ("owner", "co_owner")
REST_MAX_ATTEMPTS = 5
REST_REASON_MAX_LENGTH = 200
REST_NAME_MAX_LENGTH = 64
REST_LIST_REASON_MAX_LENGTH = 100
REST_TERM_MAX_ATTEMPTS = 3
REST_FSM_TIMEOUT_SECONDS = 5 * 60
REST_PAGE_SIZE = 5
REST_PAGE_SIZE_MAX = 10
REST_TEXT_SOFT_LIMIT = 3500
REST_TEXT_HARD_LIMIT = 4096
REST_DUE_BATCH = 15
REST_RETENTION_NOTIFIED_SECONDS = 24 * 60 * 60
REST_RETENTION_FAILED_SECONDS = 7 * 24 * 60 * 60

_REST_MONTHS = {
    "январю": 1,
    "января": 1,
    "январь": 1,
    "февралю": 2,
    "февраля": 2,
    "февраль": 2,
    "марту": 3,
    "марта": 3,
    "март": 3,
    "апрелю": 4,
    "апреля": 4,
    "апрель": 4,
    "маю": 5,
    "мая": 5,
    "май": 5,
    "июню": 6,
    "июня": 6,
    "июнь": 6,
    "июли": 7,
    "июля": 7,
    "июль": 7,
    "августу": 8,
    "августа": 8,
    "август": 8,
    "сентябрю": 9,
    "сентября": 9,
    "сентябрь": 9,
    "октябрю": 10,
    "октября": 10,
    "октябрь": 10,
    "ноябрю": 11,
    "ноября": 11,
    "ноябрь": 11,
    "декабрю": 12,
    "декабря": 12,
    "декабрь": 12,
}

_REST_RELATIVE_RE = re.compile(
    r"^(?:через\s+)?(\d+)\s*(час|часа|часов|день|дня|дней|сутки|суток)$",
    re.IGNORECASE,
)
_REST_TOMORROW_RE = re.compile(
    r"^(завтра|послезавтра)(?:\s+(?:в\s+)?(\d{1,2}):(\d{2}))?$",
    re.IGNORECASE,
)
_REST_DATETIME_DMY_RE = re.compile(
    r"^(\d{1,2})[.,](\d{1,2}),?\s+(?:в\s+)?(\d{1,2}):(\d{2})$"
)
_REST_DATE_DMY_RE = re.compile(r"^(\d{1,2})[.,](\d{1,2})$")
_REST_DATETIME_DMON_RE = re.compile(
    r"^(\d{1,2})\s+([а-яё]+)\s+(?:в\s+)?(\d{1,2}):(\d{2})$"
)
_REST_DATE_DMON_RE = re.compile(r"^(\d{1,2})\s+([а-яё]+)$")


def _rest_msk_tz():
    """Возвращает tzinfo для Europe/Moscow (фикс. UTC+3, как у Москвы)."""
    try:
        return ZoneInfo(OWNER_TIMEZONE)
    except Exception:  # pragma: no cover - только если нет tzdata в системе
        return timezone(timedelta(hours=3))


def _rest_escape(value: Any) -> str:
    """HTML-экранирование для Telegram parse_mode=HTML."""
    return html.escape(str(value or ""), quote=False)


def _rest_truncate(value: Any, limit: int) -> str:
    """Обрезает текст до limit символов (до экранирования) и добавляет «…»."""
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


async def _rest_plain_admin_name(
    conn: aiosqlite.Connection, tg_user_id: int, cached_name: Any = None
) -> str:
    """Человеческое имя без HTML-экранирования: @username или #тег."""
    admin = await get_admin_by_tg_id(conn, int(tg_user_id))
    if admin is not None:
        username = _field(admin, "telegram_username")
        if username and str(username).strip():
            return "@" + str(username).strip().lstrip("@")
        tag = _field(admin, "display_tag")
        return "#" + str(tag or "").strip().lstrip("#")
    cached = str(cached_name or "").strip()
    return cached or "Админ"


async def format_rest_admin_name(
    conn: aiosqlite.Connection, tg_user_id: int, cached_name: Any = None
) -> str:
    """Имя для реестра: актуальный username/тег из admins, фолбэк на кэш.

    Обрезка до 64 символов и HTML-экранирование выполняются до вывода.
    """
    raw = await _rest_plain_admin_name(conn, tg_user_id, cached_name)
    if raw.startswith("@"):
        raw = "@" + raw[1:][:REST_NAME_MAX_LENGTH]
    elif raw.startswith("#"):
        raw = "#" + raw[1:][:REST_NAME_MAX_LENGTH]
    else:
        raw = raw[:REST_NAME_MAX_LENGTH]
    return _rest_escape(raw)


def format_rest_time_of_day(timestamp: int | None) -> str:
    """ЧЧ:ММ в Europe/Moscow для текста пользователя."""
    if not timestamp:
        return "—"
    moment = datetime.fromtimestamp(int(timestamp), tz=timezone.utc).astimezone(_rest_msk_tz())
    return moment.strftime("%H:%M")


def format_rest_msk(timestamp: int | None) -> str:
    """ДД.ММ ЧЧ:ММ в Europe/Moscow."""
    if not timestamp:
        return "—"
    moment = datetime.fromtimestamp(int(timestamp), tz=timezone.utc).astimezone(_rest_msk_tz())
    return moment.strftime("%d.%m %H:%M")


def format_rest_reason_preview(reason: Any) -> str:
    """Причина для списка: обрезка до 100 символов (до экранирования) с «…»."""
    return _rest_escape(_rest_truncate(reason, REST_LIST_REASON_MAX_LENGTH))


def format_rest_reason_text(reason: Any) -> str:
    """Причина для уведомления (HTML-экранированная, без обрезки до 100)."""
    return _rest_escape(reason)


def format_rest_full_reason(reason: Any) -> str:
    """Полная причина (до 200 символов) для редактирования."""
    return _rest_escape(_rest_truncate(reason, REST_REASON_MAX_LENGTH))


def format_rest_error_preview(error: Any) -> str:
    """Текст ошибки доставки: обрезка до 100 символов с «…»."""
    return _rest_escape(_rest_truncate(error, REST_LIST_REASON_MAX_LENGTH))


def parse_rest_return_at(
    text: str,
    *,
    now: int | None = None,
    allow_past: bool = False,
) -> int:
    """Парсит срок возврата и возвращает unix-время в UTC.

    Поддерживает относительные сроки («2 часа», «3 дня», «1 сутки»),
    «завтра»/«послезавтра» (по умолчанию 18:00 MSK) и явные даты/время
    в MSK («завтра 10:00», «12.12 18:00», «12 декабря 18:00»).

    Raises:
        ValueError: пользовательская ошибка ввода (включая 0 и прошедшую дату).
    """
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("Введите срок возврата")
    current = int(now if now is not None else time.time())
    normalized = raw.lower()
    msk = _rest_msk_tz()
    now_msk = datetime.fromtimestamp(current, tz=timezone.utc).astimezone(msk)

    def to_ts(moment: datetime) -> int:
        return int(moment.timestamp())

    def check_future(timestamp: int) -> int:
        if not allow_past and timestamp <= current:
            raise ValueError("Дата уже прошла. Укажите будущий срок.")
        return timestamp

    relative = _REST_RELATIVE_RE.match(normalized)
    if relative:
        amount = int(relative.group(1))
        if amount <= 0:
            raise ValueError("Укажите положительное значение")
        unit = relative.group(2)
        seconds = {
            "час": 3600,
            "часа": 3600,
            "часов": 3600,
            "день": 86400,
            "дня": 86400,
            "дней": 86400,
            "сутки": 86400,
            "суток": 86400,
        }[unit]
        return current + amount * seconds

    tomorrow = _REST_TOMORROW_RE.match(normalized)
    if tomorrow:
        day_offset = 1 if tomorrow.group(1) == "завтра" else 2
        hour = int(tomorrow.group(2) or 18)
        minute = int(tomorrow.group(3) or 0)
        target_date = now_msk.date() + timedelta(days=day_offset)
        moment = datetime.combine(target_date, datetime.min.time().replace(hour=hour, minute=minute), tzinfo=msk)
        return check_future(to_ts(moment))

    dmy_time = _REST_DATETIME_DMY_RE.match(normalized)
    if dmy_time:
        day, month, hour, minute = (int(part) for part in dmy_time.groups())
        try:
            moment = datetime(now_msk.year, month, day, hour, minute, tzinfo=msk)
        except ValueError as exc:
            raise ValueError("Некорректная дата или время") from exc
        return check_future(to_ts(moment))

    dmy_date = _REST_DATE_DMY_RE.match(normalized)
    if dmy_date:
        day, month = (int(part) for part in dmy_date.groups())
        try:
            moment = datetime(now_msk.year, month, day, 18, 0, tzinfo=msk)
        except ValueError as exc:
            raise ValueError("Некорректная дата") from exc
        return check_future(to_ts(moment))

    dmon_time = _REST_DATETIME_DMON_RE.match(normalized)
    if dmon_time:
        day = int(dmon_time.group(1))
        month = _REST_MONTHS.get(dmon_time.group(2))
        hour = int(dmon_time.group(3))
        minute = int(dmon_time.group(4))
        if month is None:
            raise ValueError("Неизвестный месяц в дате")
        try:
            moment = datetime(now_msk.year, month, day, hour, minute, tzinfo=msk)
        except ValueError as exc:
            raise ValueError("Некорректная дата или время") from exc
        return check_future(to_ts(moment))

    dmon_date = _REST_DATE_DMON_RE.match(normalized)
    if dmon_date:
        day = int(dmon_date.group(1))
        month = _REST_MONTHS.get(dmon_date.group(2))
        if month is None:
            raise ValueError("Неизвестный месяц в дате")
        try:
            moment = datetime(now_msk.year, month, day, 18, 0, tzinfo=msk)
        except ValueError as exc:
            raise ValueError("Некорректная дата") from exc
        return check_future(to_ts(moment))

    raise ValueError("Не понял срок. Примеры: «2 часа», «завтра 18:00», «12.12 18:00»")


async def can_access_rest_registry(conn: aiosqlite.Connection, tg_user_id: int) -> bool:
    """Реестр видят активные owner/co_owner из БД и все OWNER_IDS из env."""
    admin = await get_admin_by_tg_id(conn, int(tg_user_id))
    if admin is not None:
        if _field(admin, "role") in REST_PANEL_ROLES and _field(admin, "is_active", 1):
            return True
    return int(tg_user_id) in settings.owner_ids


async def list_rest_active_admins(
    conn: aiosqlite.Connection, limit: int | None = None, offset: int = 0
) -> list[Any]:
    """Активные админы для выбора в реестре (все роли, is_active = 1)."""
    query = """
        SELECT id, tg_user_id, display_tag, telegram_username, role
        FROM admins
        WHERE is_active = 1 AND role IN ('owner', 'co_owner', 'admin')
        ORDER BY CASE role WHEN 'owner' THEN 0 WHEN 'co_owner' THEN 1 ELSE 2 END,
                 display_tag COLLATE NOCASE
        """
    params: list[Any] = []
    if limit is None:
        # SQLite не допускает OFFSET без LIMIT; -1 означает «без ограничения».
        query += " LIMIT -1 OFFSET ?"
        params.append(int(offset))
    else:
        query += " LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
    return await _fetchall(conn, query, *params)


async def get_rest_record(conn: aiosqlite.Connection, record_id: int) -> Any | None:
    """Запись реестра по id."""
    return await _fetchone(conn, "SELECT * FROM rest_registry WHERE id = ?", int(record_id))


async def get_rest_by_admin(conn: aiosqlite.Connection, tg_user_id: int) -> Any | None:
    """Активная (недоставленная) запись админа, если есть."""
    return await _fetchone(
        conn,
        """
        SELECT * FROM rest_registry
        WHERE admin_id = ? AND notified = 0
        ORDER BY id DESC
        LIMIT 1
        """,
        int(tg_user_id),
    )


async def count_rest_resting(conn: aiosqlite.Connection) -> int:
    """Y: активные записи отдыха с не менее чем 5 попытками не считаются."""
    return int(
        await _fetchval(
            conn,
            """
            SELECT COUNT(*) FROM rest_registry r
            WHERE r.notified = 0 AND r.attempts < 5
              AND EXISTS (
                  SELECT 1 FROM admins a
                  WHERE a.tg_user_id = r.admin_id AND a.is_active = 1 AND a.role IN ('owner', 'co_owner', 'admin')
              )
            """,
        )
        or 0
    )


async def count_rest_failed(conn: aiosqlite.Connection) -> int:
    """Z: записи с исчерпанными попытками доставки."""
    return int(
        await _fetchval(
            conn,
            """
            SELECT COUNT(*) FROM rest_registry r
            WHERE r.notified = 0 AND r.attempts >= 5
              AND EXISTS (
                  SELECT 1 FROM admins a
                  WHERE a.tg_user_id = r.admin_id AND a.is_active = 1 AND a.role IN ('owner', 'co_owner', 'admin')
              )
            """,
        )
        or 0
    )


async def count_active_admins(conn: aiosqlite.Connection) -> int:
    """Все активные админы (owner/co_owner/admin), для баланса X."""
    return int(
        await _fetchval(
            conn,
            """
            SELECT COUNT(*) FROM admins
            WHERE is_active = 1 AND role IN ('owner', 'co_owner', 'admin')
            """,
        )
        or 0
    )


async def count_open_tickets(conn: aiosqlite.Connection) -> int:
    """Не закрытые тикеты (open/in_progress/waiting_user)."""
    return int(
        await _fetchval(
            conn,
            "SELECT COUNT(*) FROM tickets "
            "WHERE status IS NOT NULL AND status != 'closed'",
        )
        or 0
    )


async def count_critical_open_tickets(conn: aiosqlite.Connection) -> int:
    """Не закрытые тикеты приоритета 2 (🔴 критический)."""
    return int(
        await _fetchval(
            conn,
            """
            SELECT COUNT(*) FROM tickets
            WHERE status IS NOT NULL AND status != 'closed' AND priority = 2
            """,
        )
        or 0
    )


async def last_admin_activity_at(conn: aiosqlite.Connection) -> str | None:
    """Метка времени последнего действия админа в логе активности."""
    return await _fetchval(conn, "SELECT MAX(created_at) FROM admin_activity_log")


async def list_rest_active(
    conn: aiosqlite.Connection, limit: int, offset: int
) -> list[Any]:
    """Активные записи отдыха для основного списка (строго attempts < 5)."""
    return await _fetchall(
        conn,
        """
        SELECT r.* FROM rest_registry r
        WHERE r.notified = 0
          AND r.attempts < 5
          AND EXISTS (SELECT 1 FROM admins a WHERE a.tg_user_id = r.admin_id AND a.is_active = 1 AND a.role IN ('owner', 'co_owner', 'admin'))
        ORDER BY r.return_at ASC, r.id ASC
        LIMIT ? OFFSET ?
        """,
        int(limit),
        int(offset),
    )


async def list_rest_failed(
    conn: aiosqlite.Connection, limit: int, offset: int
) -> list[Any]:
    """Записи с ошибкой доставки (attempts >= 5)."""
    return await _fetchall(
        conn,
        """
        SELECT r.* FROM rest_registry r
        WHERE r.notified = 0
          AND r.attempts >= 5
          AND EXISTS (SELECT 1 FROM admins a WHERE a.tg_user_id = r.admin_id AND a.is_active = 1 AND a.role IN ('owner', 'co_owner', 'admin'))
        ORDER BY r.return_at ASC, r.id ASC
        LIMIT ? OFFSET ?
        """,
        int(limit),
        int(offset),
    )


async def get_rest_today_returns(
    conn: aiosqlite.Connection,
    now: int,
    limit: int = 100,
) -> list[int]:
    """Возвраты, которые сегодня по MSK, среди активных записей."""
    msk = _rest_msk_tz()
    now_msk = datetime.fromtimestamp(int(now), tz=timezone.utc).astimezone(msk)
    start_msk = now_msk.replace(hour=0, minute=0, second=0, microsecond=0)
    end_msk = start_msk + timedelta(days=1)
    start_utc = int(start_msk.timestamp())
    end_utc = int(end_msk.timestamp())
    rows = await _fetchall(
        conn,
        """
        SELECT r.return_at FROM rest_registry r
        WHERE r.notified = 0 AND r.attempts < 5
          AND r.return_at >= ? AND r.return_at < ?
          AND EXISTS (SELECT 1 FROM admins a WHERE a.tg_user_id = r.admin_id AND a.is_active = 1 AND a.role IN ('owner', 'co_owner', 'admin'))
        ORDER BY r.return_at ASC
        LIMIT ?
        """,
        start_utc,
        end_utc,
        int(limit),
    )
    return [int(row[0]) for row in rows]


async def add_rest_record(
    conn: aiosqlite.Connection,
    *,
    admin_id: int,
    admin_name: str,
    reason: str,
    return_at: int,
    created_at: int | None = None,
) -> Any:
    """Создаёт запись реестра. Дубли активной записи -> sqlite3.IntegrityError."""
    return await _fetchone(
        conn,
        """
        INSERT INTO rest_registry
            (admin_id, admin_name, reason, return_at, created_at)
        VALUES (?, ?, ?, ?, ?)
        RETURNING *
        """,
        int(admin_id),
        str(admin_name),
        str(reason),
        int(return_at),
        int(created_at if created_at is not None else time.time()),
    )


async def edit_rest_record(
    conn: aiosqlite.Connection,
    record_id: int,
    *,
    reason: str | None = None,
    return_at: int | None = None,
) -> Any | None:
    """Обновляет причина/срок и сбрасывает попытки доставки."""
    sets = ["attempts = 0", "last_error = NULL"]
    params: list[Any] = []
    if reason is not None:
        sets.append("reason = ?")
        params.append(str(reason))
    if return_at is not None:
        sets.append("return_at = ?")
        params.append(int(return_at))
    params.append(int(record_id))
    return await _fetchone(
        conn,
        f"UPDATE rest_registry SET {', '.join(sets)} WHERE id = ? RETURNING *",
        *params,
    )


async def retry_rest_record(conn: aiosqlite.Connection, record_id: int) -> Any | None:
    """Возвращает запись в очередь автозадачи: сбрасывает попытки и ошибку."""
    return await _fetchone(
        conn,
        """
        UPDATE rest_registry
        SET attempts = 0, last_error = NULL
        WHERE id = ?
        RETURNING *
        """,
        int(record_id),
    )


async def delete_rest_record(conn: aiosqlite.Connection, record_id: int) -> bool:
    """Удаляет запись реестра."""
    cursor = await conn.execute("DELETE FROM rest_registry WHERE id = ?", (int(record_id),))
    await conn.commit()
    return cursor.rowcount > 0


async def bump_rest_attempt(
    conn: aiosqlite.Connection, record_id: int, error_text: str
) -> int:
    """Инкрементирует попытки и сохраняет ошибку; возвращает новый счётчик."""
    row = await _fetchone(
        conn,
        """
        UPDATE rest_registry
        SET attempts = attempts + 1, last_error = ?
        WHERE id = ?
        RETURNING attempts
        """,
        str(error_text),
        int(record_id),
    )
    return int(row[0]) if row is not None else 0


async def mark_rest_notified(conn: aiosqlite.Connection, record_id: int, now: int) -> bool:
    """Помечает запись доставленной (called после успешной отправки)."""
    row = await _fetchone(
        conn,
        """
        UPDATE rest_registry
        SET notified = 1, notified_at = ?, last_error = NULL
        WHERE id = ?
        RETURNING id
        """,
        int(now),
        int(record_id),
    )
    return row is not None


async def delete_rest_inactive_admin_records(conn: aiosqlite.Connection) -> int:
    """Чистит записи админов, которые стали неактивными (включая ошибки доставки)."""
    cursor = await conn.execute(
        """
        DELETE FROM rest_registry
        WHERE notified = 0
          AND NOT EXISTS (
              SELECT 1 FROM admins a
              WHERE a.tg_user_id = rest_registry.admin_id AND a.is_active = 1
          )
        """
    )
    await conn.commit()
    return cursor.rowcount


async def cleanup_old_rest_records(conn: aiosqlite.Connection, now: int) -> int:
    """Удаляет уведомлённых старше 24 ч и не доставленных старше 7 дней."""
    cursor = await conn.execute(
        """
        DELETE FROM rest_registry
        WHERE (notified = 1 AND notified_at IS NOT NULL AND notified_at <= ? - 86400)
           OR (notified = 0 AND attempts >= 5 AND return_at <= ? - 604800)
        """,
        (int(now), int(now)),
    )
    await conn.commit()
    return cursor.rowcount


async def fetch_due_rest_records(
    conn: aiosqlite.Connection, now: int, limit: int = REST_DUE_BATCH
) -> list[Any]:
    """Записи, по которым настало время уведомить о возврате."""
    return await _fetchall(
        conn,
        """
        SELECT r.* FROM rest_registry r
        WHERE r.notified = 0
          AND r.return_at <= ?
          AND r.attempts < 5
          AND EXISTS (
              SELECT 1 FROM admins a
              WHERE a.tg_user_id = r.admin_id AND a.is_active = 1 AND a.role IN ('owner', 'co_owner', 'admin')
          )
        ORDER BY r.return_at ASC
        LIMIT ?
        """,
        int(now),
        int(limit),
    )


async def get_rest_recipients(conn: aiosqlite.Connection) -> list[int]:
    """Активные owner/co_owner из БД ∪ settings.owner_ids (объединение всегда)."""
    rows = await _fetchall(
        conn,
        """
        SELECT tg_user_id FROM admins
        WHERE role IN ('owner', 'co_owner') AND is_active = 1
        """,
    )
    recipients = {int(row[0]) for row in rows}
    recipients.update(int(value) for value in settings.owner_ids)
    return sorted(recipients)


async def mark_overdue_active_as_notified(conn: aiosqlite.Connection, now: int) -> int:
    """Когда нет получателей: помечает просроченные активные записи (компромисс)."""
    cursor = await conn.execute(
        """
        UPDATE rest_registry
        SET notified = 1, notified_at = ?
        WHERE notified = 0
          AND return_at <= ?
          AND attempts < 5
          AND EXISTS (
              SELECT 1 FROM admins a
              WHERE a.tg_user_id = rest_registry.admin_id AND a.is_active = 1 AND a.role IN ('owner', 'co_owner', 'admin')
          )
        """,
        (int(now), int(now)),
    )
    await conn.commit()
    return cursor.rowcount


# --- Shadow Mode: наблюдатели тикетов ---


async def resolve_shadow_ticket(
    conn: aiosqlite.Connection, ref_or_id: str | int
) -> Any | None:
    """Находит тикет по public_ref (с # или без) или числовому id."""
    raw = str(ref_or_id or "").strip()
    if not raw:
        return None
    candidate = raw.lstrip("#").strip()
    if not candidate:
        return None
    if candidate.isdigit():
        return await get_ticket_details(conn, int(candidate))
    ticket = await get_ticket_by_public_ref(conn, candidate)
    if ticket is None:
        return None
    return await get_ticket_details(conn, int(ticket["id"]))


async def add_shadow_watcher(
    conn: aiosqlite.Connection, ticket_id: int, watcher_tg_id: int
) -> bool:
    """Добавляет подписку; возвращает True, если запись только что создана."""
    row = await _fetchone(
        conn,
        """
        INSERT OR IGNORE INTO ticket_shadow_watchers
            (ticket_id, watcher_tg_id, created_at)
        VALUES (?, ?, ?)
        RETURNING id
        """,
        int(ticket_id),
        int(watcher_tg_id),
        int(time.time()),
    )
    return row is not None


async def list_shadow_watchers(
    conn: aiosqlite.Connection, ticket_id: int
) -> list[int]:
    """Возвращает Telegram ID наблюдателей тикета в порядке создания."""
    rows = await _fetchall(
        conn,
        """
        SELECT watcher_tg_id
        FROM ticket_shadow_watchers
        WHERE ticket_id = ?
        ORDER BY id ASC
        """,
        int(ticket_id),
    )
    return [int(row[0]) for row in rows]


async def delete_shadow_watcher(
    conn: aiosqlite.Connection, ticket_id: int, watcher_tg_id: int
) -> bool:
    """Удаляет одну подписку; True, если строка была удалена."""
    row = await _fetchone(
        conn,
        """
        DELETE FROM ticket_shadow_watchers
        WHERE ticket_id = ? AND watcher_tg_id = ?
        RETURNING id
        """,
        int(ticket_id),
        int(watcher_tg_id),
    )
    return row is not None


async def delete_shadow_watchers_for_ticket(
    conn: aiosqlite.Connection, ticket_id: int
) -> int:
    """Удаляет все подписки тикета и возвращает количество удалённых."""
    async with db_lock():
        cursor = await conn.execute(
            "DELETE FROM ticket_shadow_watchers WHERE ticket_id = ?",
            (int(ticket_id),),
        )
        deleted = int(cursor.rowcount or 0)
        await conn.commit()
        return deleted


async def delete_all_shadow_watchers_for_watcher(
    conn: aiosqlite.Connection, watcher_tg_id: int
) -> int:
    """Удаляет все подписки наблюдателя и возвращает количество."""
    async with db_lock():
        cursor = await conn.execute(
            "DELETE FROM ticket_shadow_watchers WHERE watcher_tg_id = ?",
            (int(watcher_tg_id),),
        )
        deleted = int(cursor.rowcount or 0)
        await conn.commit()
        return deleted


async def has_shadow_watchers(
    conn: aiosqlite.Connection, watcher_tg_id: int
) -> bool:
    """Есть ли у пользователя хотя бы одна активная подписка наблюдения."""
    value = await _fetchval(
        conn,
        """
        SELECT 1
        FROM ticket_shadow_watchers
        WHERE watcher_tg_id = ?
        LIMIT 1
        """,
        int(watcher_tg_id),
    )
    return value is not None


async def get_shadow_ticket_messages(
    conn: aiosqlite.Connection, ticket_id: int
) -> list[Any]:
    """История тикета с тегом админа для подписи в Shadow Mode."""
    return await _fetchall(
        conn,
        """
        SELECT
            m.*,
            a.display_tag AS sender_admin_tag
        FROM messages AS m
        LEFT JOIN admins AS a ON a.id = m.sender_admin_id
        WHERE m.ticket_id = ?
        ORDER BY m.created_at ASC, m.id ASC
        """,
        int(ticket_id),
    )


# 17. Режим совещаний (/meeting): активные админы, ростер, отметки, сроки.
def _dt_str(value: datetime | str) -> str:
    """Приводит время к строке SQLite 'YYYY-MM-DD HH:MM:SS' (сравниваемо лексикографически)."""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


async def get_active_admins(conn: aiosqlite.Connection) -> list[Any]:
    """Все активные админы без учёта DND, отпуска и занятости (для /meeting).

    Ростер строится по is_active = 1: статусы дежурства и отпуска на состав
    совещания не влияют — это ключевое отличие от /call.
    """
    return await _fetchall(
        conn,
        """
        SELECT id, tg_user_id, display_tag, role, telegram_username
        FROM admins
        WHERE COALESCE(is_active, 1) = 1
        ORDER BY CASE role WHEN 'owner' THEN 0 WHEN 'co_owner' THEN 1 ELSE 2 END,
                 display_tag COLLATE NOCASE
        """,
    )


async def create_meeting(
    conn: aiosqlite.Connection,
    *,
    chat_id: int,
    initiated_by_admin_id: int,
    topic: str,
    started_at: datetime,
    ends_at: datetime,
) -> Any:
    """Создаёт совещание со статусом active и возвращает строку."""
    meeting_id = await _fetchval(
        conn,
        """
        INSERT INTO meetings
            (chat_id, initiated_by_admin_id, topic, status, started_at, ends_at)
        VALUES (?, ?, ?, 'active', ?, ?)
        RETURNING id
        """,
        int(chat_id),
        int(initiated_by_admin_id),
        topic,
        _dt_str(started_at),
        _dt_str(ends_at),
    )
    return await get_meeting(conn, int(meeting_id))


async def insert_meeting_attendees(
    conn: aiosqlite.Connection, meeting_id: int, admins: list[Any]
) -> int:
    """Пишет ростер совещания (все отметки по умолчанию absent). Возвращает число строк."""
    inserted = 0
    for admin in admins or []:
        await _execute(
            conn,
            """
            INSERT INTO meeting_attendance (meeting_id, admin_id, tg_user_id, status)
            VALUES (?, ?, ?, 'absent')
            ON CONFLICT (meeting_id, admin_id) DO NOTHING
            """,
            int(meeting_id),
            int(_field(admin, "id")),
            int(_field(admin, "tg_user_id")),
        )
        inserted += 1
    return inserted


async def get_meeting(conn: aiosqlite.Connection, meeting_id: int) -> Any:
    return await _fetchone(conn, "SELECT * FROM meetings WHERE id = ?", int(meeting_id))


async def get_meeting_attendance(conn: aiosqlite.Connection, meeting_id: int) -> list[Any]:
    """Ростер с тегами: присутствуют сначала, затем owner/co_owner/admin по тегу."""
    return await _fetchall(
        conn,
        """
        SELECT
            ma.admin_id,
            ma.tg_user_id,
            ma.status,
            ma.marked_at,
            a.display_tag,
            a.role
        FROM meeting_attendance AS ma
        JOIN admins AS a ON a.id = ma.admin_id
        WHERE ma.meeting_id = ?
        ORDER BY CASE ma.status WHEN 'present' THEN 0 ELSE 1 END,
                 CASE a.role WHEN 'owner' THEN 0 WHEN 'co_owner' THEN 1 ELSE 2 END,
                 a.display_tag COLLATE NOCASE
        """,
        int(meeting_id),
    )


async def mark_meeting_present(
    conn: aiosqlite.Connection,
    meeting_id: int,
    admin_id: int,
    marked_at: datetime,
) -> Any | None:
    """Атомарно ставит absent -> present. Возвращает строку или None, если уже помечено."""
    return await _fetchone(
        conn,
        """
        UPDATE meeting_attendance
        SET status = 'present', marked_at = ?
        WHERE meeting_id = ? AND admin_id = ? AND status = 'absent'
        RETURNING admin_id, status, marked_at
        """,
        _dt_str(marked_at),
        int(meeting_id),
        int(admin_id),
    )


async def complete_meeting(
    conn: aiosqlite.Connection, meeting_id: int, finished_at: datetime
) -> Any | None:
    """Закрывает активное совещание. Возвращает строку или None, если уже закрыто."""
    return await _fetchone(
        conn,
        """
        UPDATE meetings
        SET status = 'completed', finished_at = ?
        WHERE id = ? AND status = 'active'
        RETURNING id, status, finished_at
        """,
        _dt_str(finished_at),
        int(meeting_id),
    )


async def set_meeting_message(conn: aiosqlite.Connection, meeting_id: int, message_id: int) -> None:
    await _execute(
        conn,
        "UPDATE meetings SET message_id = ? WHERE id = ?",
        int(message_id),
        int(meeting_id),
    )


async def get_active_meeting(conn: aiosqlite.Connection, chat_id: int) -> Any | None:
    return await _fetchone(
        conn,
        """
        SELECT * FROM meetings
        WHERE chat_id = ? AND status = 'active'
        ORDER BY id DESC
        LIMIT 1
        """,
        int(chat_id),
    )


async def list_due_meetings(conn: aiosqlite.Connection, now: datetime | str) -> list[Any]:
    """Активные совещания с истёкшим сроком (для фонового worker)."""
    return await _fetchall(
        conn,
        """
        SELECT * FROM meetings
        WHERE status = 'active' AND ends_at <= ?
        ORDER BY ends_at ASC, id ASC
        """,
        _dt_str(now),
    )


async def get_meeting_activity(
    conn: aiosqlite.Connection,
    *,
    chat_id: int,
    started_at: str,
    finished_at: str,
    limit: int,
) -> list[Any]:
    """Последние сообщения группы за окно совещания (без системных уведомлений)."""
    return await _fetchall(
        conn,
        """
        SELECT sender_type, sender_tag_snapshot, text, caption, kind, created_at, ticket_id
                FROM messages
                WHERE tg_chat_id = ?
                  AND created_at >= ?
                  AND created_at <= ?
                  AND sender_type IN ('user', 'admin')
                  AND COALESCE(is_deleted, 0) = 0
                ORDER BY created_at DESC, id DESC
                LIMIT ?
        """,
        int(chat_id),
        started_at,
        finished_at,
        int(limit),
    )


async def count_meeting_activity(
    conn: aiosqlite.Connection, *, chat_id: int, started_at: str, finished_at: str
) -> int:
    """Всего отфильтрованных сообщений в окне (для строки «и ещё N»)."""
    return await _fetchval(
        conn,
        """
        SELECT COUNT(*)
        FROM messages
        WHERE tg_chat_id = ?
          AND created_at >= ?
          AND created_at <= ?
          AND sender_type IN ('user', 'admin')
          AND COALESCE(is_deleted, 0) = 0
        """,
        int(chat_id),
        started_at,
        finished_at,
    ) or 0


async def log_meeting_message(
    conn: aiosqlite.Connection,
    *,
    meeting_id: int,
    tg_message_id: int,
    sender_tg_id: int,
    kind: str,
    text: str | None,
    caption: str | None,
    created_at: str,
) -> None:
    """Сохраняет сообщение из админ-группы в лог конкретного совещания."""
    await _execute(
        conn,
        """
        INSERT INTO meeting_messages
            (meeting_id, tg_message_id, sender_tg_id, kind, text, caption, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (meeting_id, tg_message_id) DO NOTHING
        """,
        int(meeting_id),
        int(tg_message_id),
        int(sender_tg_id),
        kind or "text",
        text,
        caption,
        created_at,
    )


async def get_meeting_transcript(
    conn: aiosqlite.Connection, meeting_id: int, *, limit: int = 5000
) -> list[Any]:
    """Полный лог совещания по порядку: теги админов и время сообщений."""
    return await _fetchall(
        conn,
        """
        SELECT
            m.tg_message_id,
            m.sender_tg_id,
            m.kind,
            m.text,
            m.caption,
            m.created_at,
            a.display_tag,
            a.role
        FROM meeting_messages AS m
        LEFT JOIN admins AS a ON a.tg_user_id = m.sender_tg_id
        WHERE m.meeting_id = ?
        ORDER BY m.created_at ASC, m.id ASC
        LIMIT ?
        """,
        int(meeting_id),
        int(limit),
    )


async def fetch_closed_tickets_with_shadow_watchers(
    conn: aiosqlite.Connection, limit: int = 100
) -> list[Any]:
    """Закрытые тикеты, у которых ещё остались подписки наблюдения."""
    return await _fetchall(
        conn,
        """
        SELECT
            t.id,
            t.public_ref,
            COUNT(w.id) AS watcher_count
        FROM tickets AS t
        JOIN ticket_shadow_watchers AS w ON w.ticket_id = t.id
        WHERE t.status = 'closed'
        GROUP BY t.id, t.public_ref
                ORDER BY t.id ASC
        LIMIT ?
        """,
        int(limit),
    )


async def random_active_bond(conn: aiosqlite.Connection) -> Any | None:
    """Случайная активная связь с тегами участников."""
    rows = await _fetchall(
        conn,
        """
        SELECT
            b.id,
            b.user_a,
            b.user_b,
            b.created_at,
            CAST(julianday('now') - julianday(b.created_at) AS INTEGER) AS days,
            a1.display_tag AS tag_a,
            a2.display_tag AS tag_b
        FROM bonds AS b
        JOIN admins AS a1 ON a1.id = b.user_a
        JOIN admins AS a2 ON a2.id = b.user_b
        WHERE b.status = 'active'
        ORDER BY RANDOM()
        LIMIT 1
        """,
    )
    return rows[0] if rows else None


async def update_user_block_status(
    conn: aiosqlite.Connection, tg_user_id: int, is_blocked: bool = True
) -> None:
    """Помечает пользователя заблокировавшим бота (он исключается из рассылок)."""
    await _execute(
        conn,
        "UPDATE users SET is_bot_blocked = ? WHERE tg_user_id = ?",
        1 if is_blocked else 0,
        tg_user_id,
    )


async def count_clean_users(conn: aiosqlite.Connection) -> int:
    """Число пользователей, не заблокировавших бота."""
    value = await _fetchval(
        conn, "SELECT COUNT(*) FROM users WHERE COALESCE(is_bot_blocked, 0) = 0"
    )
    return int(value or 0)


async def get_bot_statistics(conn: aiosqlite.Connection) -> dict[str, int]:
    """Сводка по проекту: пользователи и сообщения.

    Все цифры считаются через COUNT(*), строки не выгружаются в память.
    Заблокированные считаются по точному флагу users.is_bot_blocked, который
    выставляется при ошибке отправки рассылки. Активные — примерно
    (всего минус заблокированные). Сообщения: входящие от пользователей и
    исходящие админов/бота; системные записи не входят в «обработанные».
    """
    row = await _fetchone(
        conn,
        """
        SELECT
            (SELECT COUNT(*) FROM users) AS total_users,
            (
                SELECT COUNT(*)
                FROM users
                WHERE COALESCE(is_bot_blocked, 0) = 1
            ) AS blocked_users,
            (
                SELECT COUNT(*)
                FROM messages
                WHERE sender_type = 'user'
            ) AS incoming_messages,
            (
                SELECT COUNT(*)
                FROM messages
                WHERE sender_type IN ('admin', 'bot')
            ) AS outgoing_messages
        """,
    )
    if row is None:
        return {
            "total_users": 0,
            "blocked_users": 0,
            "active_users": 0,
            "total_messages": 0,
            "incoming_messages": 0,
            "outgoing_messages": 0,
        }
    total_users = int(row["total_users"] or 0)
    blocked_users = int(row["blocked_users"] or 0)
    incoming_messages = int(row["incoming_messages"] or 0)
    outgoing_messages = int(row["outgoing_messages"] or 0)
    return {
        "total_users": total_users,
        "blocked_users": blocked_users,
        "active_users": max(total_users - blocked_users, 0),
        "total_messages": incoming_messages + outgoing_messages,
        "incoming_messages": incoming_messages,
        "outgoing_messages": outgoing_messages,
    }


async def get_period_statistics(
    conn: aiosqlite.Connection,
    start: datetime,
    end: datetime,
) -> dict[str, Any]:
    """Статистика за период [start, end) в naive UTC.

    Используется текстовой командой «статистика»: новые/закрытые тикеты,
    среднее время первого ответа админа, число админов, ответивших по логу
    активности, и количество варнов/мутов/банов. Таблицы не создаются:
    user_warnings, moderation_logs, admin_activity_log, tickets, messages.
    """
    start_utc = _to_utc_naive(start)
    end_utc = _to_utc_naive(end)
    start_text = start_utc.strftime("%Y-%m-%d %H:%M:%S")
    end_text = end_utc.strftime("%Y-%m-%d %H:%M:%S")
    start_ts = int(start_utc.replace(tzinfo=timezone.utc).timestamp())
    end_ts = int(end_utc.replace(tzinfo=timezone.utc).timestamp())

    new_tickets = int(
        await _fetchval(
            conn,
            "SELECT COUNT(*) FROM tickets WHERE created_at >= ? AND created_at < ?",
            start_text,
            end_text,
        )
        or 0
    )
    closed_tickets = int(
        await _fetchval(
            conn,
            "SELECT COUNT(*) FROM tickets "
            "WHERE closed_at IS NOT NULL AND closed_at >= ? AND closed_at < ?",
            start_text,
            end_text,
        )
        or 0
    )

    reply_rows = await _fetchall(
        conn,
        """
        SELECT t.created_at AS ticket_created, MIN(m.created_at) AS first_reply
        FROM messages AS m
        JOIN tickets AS t ON t.id = m.ticket_id
        WHERE m.sender_type = 'admin'
          AND m.created_at >= ? AND m.created_at < ?
        GROUP BY t.id
        """,
        start_text,
        end_text,
    )
    deltas: list[float] = []
    for row in reply_rows:
        ticket_created = _parse_db_datetime(row["ticket_created"])
        first_reply = _parse_db_datetime(row["first_reply"])
        if ticket_created is None or first_reply is None:
            continue
        seconds = (first_reply - ticket_created).total_seconds()
        if seconds > 0:
            deltas.append(seconds)
    avg_response_minutes = (
        round(sum(deltas) / len(deltas) / 60, 1) if deltas else None
    )

    active_admins = int(
        await _fetchval(
            conn,
            "SELECT COUNT(DISTINCT admin_id) FROM admin_activity_log "
            "WHERE action_type = 'reply' AND created_at >= ? AND created_at < ?",
            start_text,
            end_text,
        )
        or 0
    )
    warnings = int(
        await _fetchval(
            conn,
            "SELECT COUNT(*) FROM user_warnings "
            "WHERE created_at >= ? AND created_at < ?",
            start_ts,
            end_ts,
        )
        or 0
    )
    mutes = int(
        await _fetchval(
            conn,
            "SELECT COUNT(*) FROM moderation_logs "
            "WHERE action = 'mute' AND created_at >= ? AND created_at < ?",
            start_text,
            end_text,
        )
        or 0
    )
    bans = int(
        await _fetchval(
            conn,
            "SELECT COUNT(*) FROM moderation_logs "
            "WHERE action = 'ban' AND created_at >= ? AND created_at < ?",
            start_text,
            end_text,
        )
        or 0
    )

    return {
        "new_tickets": new_tickets,
        "closed_tickets": closed_tickets,
        "avg_response_minutes": avg_response_minutes,
        "active_admins": active_admins,
        "warnings": warnings,
        "mutes": mutes,
        "bans": bans,
    }


async def list_clean_user_tg_ids(conn: aiosqlite.Connection) -> list[int]:
    """Telegram ID чистых пользователей для рассылки."""
    rows = await _fetchall(
        conn,
        "SELECT tg_user_id FROM users WHERE COALESCE(is_bot_blocked, 0) = 0 ORDER BY id ASC",
    )
    return [int(row[0]) for row in rows]


async def create_broadcast_campaign(
    conn: aiosqlite.Connection,
    *,
    owner_id: int,
    total_targets: int,
    is_silent: bool,
    payload: dict[str, Any],
    status: str = "running",
) -> aiosqlite.Row:
    """Создаёт кампанию рассылки с JSON-payload."""
    return await _fetchone(
        conn,
        """
        INSERT INTO broadcast_campaigns (owner_id, total_targets, sent_count, blocked_count, error_count, status, is_silent, message_payload)
        VALUES (?, ?, 0, 0, 0, ?, ?, ?)
        RETURNING *
        """,
        owner_id,
        total_targets,
        status,
        1 if is_silent else 0,
        json.dumps(payload, ensure_ascii=False),
    )


async def get_broadcast_campaign_by_id(
    conn: aiosqlite.Connection, campaign_id: int
) -> aiosqlite.Row | None:
    """Возвращает кампанию по id."""
    return await _fetchone(conn, "SELECT * FROM broadcast_campaigns WHERE id = ?", campaign_id)


async def list_broadcast_campaigns(
    conn: aiosqlite.Connection, limit: int = 10
) -> list[Any]:
    """Последние кампании рассылки для истории."""
    return await _fetchall(
        conn,
        "SELECT * FROM broadcast_campaigns ORDER BY created_at DESC, id DESC LIMIT ?",
        limit,
    )


async def finish_broadcast_campaign(
    conn: aiosqlite.Connection,
    campaign_id: int,
    *,
    sent: int,
    blocked: int,
    errors: int,
    status: str = "completed",
) -> aiosqlite.Row | None:
    """Завершает кампанию и записывает итоговые счётчики."""
    return await _fetchone(
        conn,
        """
        UPDATE broadcast_campaigns
        SET sent_count = ?, blocked_count = ?, error_count = ?, status = ?, finished_at = CURRENT_TIMESTAMP
        WHERE id = ?
        RETURNING *
        """,
        sent,
        blocked,
        errors,
        status,
        campaign_id,
    )


async def save_campaign_stats_image(
    conn: aiosqlite.Connection, campaign_id: int, stats_image_file_id: str
) -> None:
    """Сохраняет file_id сгенерированного PNG-графика кампании."""
    await _execute(
        conn,
        "UPDATE broadcast_campaigns SET stats_image_file_id = ? WHERE id = ?",
        stats_image_file_id,
        campaign_id,
    )


def _utc_timestamp_text(offset_seconds: float = 0) -> str:
    """Текущее UTC-время в формате SQLite CURRENT_TIMESTAMP (+ опциональный сдвиг)."""
    moment = datetime.now(timezone.utc) + timedelta(seconds=float(offset_seconds))
    return moment.strftime("%Y-%m-%d %H:%M:%S")


async def enqueue_broadcast_recipients(
    conn: aiosqlite.Connection, broadcast_id: int, recipient_tg_ids: list[int]
) -> int:
    """Ставит получателей в persistent-очередь кампании (идемпотентно)."""
    inserted = 0
    for tg_id in recipient_tg_ids:
        cursor = await conn.execute(
            "INSERT OR IGNORE INTO broadcast_recipients (broadcast_id, recipient_tg_id) VALUES (?, ?)",
            (int(broadcast_id), int(tg_id)),
        )
        if cursor.rowcount and int(cursor.rowcount) > 0:
            inserted += 1
    await conn.commit()
    return inserted


async def list_due_broadcast_recipients(
    conn: aiosqlite.Connection, broadcast_id: int, limit: int = 100
) -> list[Any]:
    """Готовые к обработке получатели: queued и retry_scheduled с наступившим сроком."""
    return await _fetchall(
        conn,
        """
        SELECT * FROM broadcast_recipients
        WHERE broadcast_id = ?
          AND status IN ('queued', 'retry_scheduled')
          AND (retry_after_at IS NULL OR retry_after_at <= CURRENT_TIMESTAMP)
        ORDER BY id ASC
        LIMIT ?
        """,
        int(broadcast_id),
        int(limit),
    )


async def claim_broadcast_recipient(
    conn: aiosqlite.Connection, broadcast_id: int, recipient_tg_id: int
) -> Any | None:
    """Атомарно переводит получателя queued/retry -> sending. None, если уже занят/готов."""
    return await _fetchone(
        conn,
        """
        UPDATE broadcast_recipients
        SET status = 'sending', started_at = CURRENT_TIMESTAMP, attempts = attempts + 1
        WHERE broadcast_id = ?
          AND recipient_tg_id = ?
          AND status IN ('queued', 'retry_scheduled')
          AND (retry_after_at IS NULL OR retry_after_at <= CURRENT_TIMESTAMP)
        RETURNING *
        """,
        int(broadcast_id),
        int(recipient_tg_id),
    )


async def mark_broadcast_recipient_sent(
    conn: aiosqlite.Connection, recipient_row_id: int, tg_message_id: int | None
) -> None:
    """Отмечает успешную доставку и сохраняет id сообщения у получателя."""
    await _execute(
        conn,
        """
        UPDATE broadcast_recipients
        SET status = 'sent', sent_at = CURRENT_TIMESTAMP, tg_message_id = ?, last_error = NULL, retry_after_at = NULL
        WHERE id = ?
        """,
        tg_message_id,
        recipient_row_id,
    )


async def mark_broadcast_recipient_blocked(
    conn: aiosqlite.Connection, recipient_row_id: int, error: str | None = None
) -> None:
    """Отмечает получателя как заблокированного."""
    await _execute(
        conn,
        "UPDATE broadcast_recipients SET status = 'blocked', last_error = ? WHERE id = ?",
        (error or "bot blocked")[:500],
        int(recipient_row_id),
    )


async def mark_broadcast_recipient_failed(
    conn: aiosqlite.Connection, recipient_row_id: int, error: str | None = None
) -> None:
    """Отмечает получателя как окончательно недоставленного."""
    await _execute(
        conn,
        "UPDATE broadcast_recipients SET status = 'failed', last_error = ? WHERE id = ?",
        (error or "failed")[:500],
        int(recipient_row_id),
    )


async def mark_broadcast_recipient_skipped(
    conn: aiosqlite.Connection,
    recipient_row_id: int,
    tg_message_id: int | None = None,
    error: str | None = None,
) -> None:
    """Отмечает пропуск оригинала (доставлена заглушка «[Медиа недоступно]»)."""
    await _execute(
        conn,
        """
        UPDATE broadcast_recipients
        SET status = 'skipped', tg_message_id = ?, last_error = ?, retry_after_at = NULL
        WHERE id = ?
        """,
        int(tg_message_id) if tg_message_id is not None else None,
        (error or "media unavailable")[:500],
        int(recipient_row_id),
    )


async def get_broadcast_campaign_stats(
    conn: aiosqlite.Connection, campaign_id: int
) -> dict[str, int]:
    """Статистика кампании: общее число, успешно доставлено, заблокировано, ошибки."""
    row = await _fetchone(
        conn,
        """
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS sent,
            SUM(CASE WHEN status = 'blocked' THEN 1 ELSE 0 END) AS blocked,
            SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS errors
        FROM broadcast_recipients
        WHERE broadcast_id = ?
        """,
        campaign_id,
    )
    if row is None:
        return {"total": 0, "sent": 0, "blocked": 0, "errors": 0}
    return {
        "total": row[0] or 0,
        "sent": row[1] or 0,
        "blocked": row[2] or 0,
        "errors": row[3] or 0,
    }


async def get_broadcast_recipient_status(
    conn: aiosqlite.Connection, recipient_id: int
) -> dict[str, Any] | None:
    """Статус конкретного получателя рассылки."""
    return await _fetchone(
        conn,
        """
        SELECT br.*, a.display_tag
        FROM broadcast_recipients br
        LEFT JOIN admins a ON a.tg_user_id = br.recipient_tg_id
        WHERE br.id = ?
        """,
        recipient_id,
    )


async def get_broadcast_campaign_status(
    conn: aiosqlite.Connection, campaign_id: int
) -> str | None:
    """Статус кампании по id."""
    row = await _fetchone(
        conn, "SELECT status FROM broadcast_campaigns WHERE id = ?", campaign_id
    )
    return row["status"] if row is not None else None


async def set_broadcast_recipient_retry(
    conn: aiosqlite.Connection, recipient_row_id: int, delay_seconds: int
) -> None:
    """Переводит получателя в статус ожидания с новой задержкой."""
    await _execute(
        conn,
        """
        UPDATE broadcast_recipients
        SET status = 'retry_scheduled', retry_after_at = CURRENT_TIMESTAMP + ?
        WHERE id = ?
        """,
        delay_seconds,
        recipient_row_id,
    )


async def set_broadcast_recipient_queued(
    conn: aiosqlite.Connection, recipient_row_id: int
) -> None:
    """Ставит получателя в очередь на повторную попытку."""
    await _execute(
        conn,
        """
        UPDATE broadcast_recipients
        SET status = 'queued', retry_after_at = NULL
        WHERE id = ?
        """,
        recipient_row_id,
    )


async def set_broadcast_campaign_running(
    conn: aiosqlite.Connection, campaign_id: int
) -> None:
    """Помечает кампанию как запущенную (status = 'running')."""
    await _execute(
        conn,
        """
        UPDATE broadcast_campaigns
        SET status = 'running'
        WHERE id = ?
        """,
        campaign_id,
    )


async def set_broadcast_campaign_paused(
    conn: aiosqlite.Connection, campaign_id: int
) -> None:
    """Приостанавливает кампанию (status = 'paused')."""
    await _execute(
        conn,
        """
        UPDATE broadcast_campaigns
        SET status = 'paused'
        WHERE id = ?
        """,
        campaign_id,
    )


async def set_broadcast_campaign_resumed(
    conn: aiosqlite.Connection, campaign_id: int
) -> None:
    """Возобновляет кампанию (status = 'running')."""
    await _execute(
        conn,
        """
        UPDATE broadcast_campaigns
        SET status = 'running'
        WHERE id = ?
        """,
        campaign_id,
    )


async def set_broadcast_campaign_completed(
    conn: aiosqlite.Connection, campaign_id: int
) -> None:
    """Закрывает кампанию (status = 'completed')."""
    await _execute(
        conn,
        """
        UPDATE broadcast_campaigns
        SET status = 'completed'
        WHERE id = ?
        """,
        campaign_id,
    )


async def set_broadcast_campaign_failed(
    conn: aiosqlite.Connection, campaign_id: int
) -> None:
    """Помечает кампанию как завершившуюся с ошибкой (status = 'failed')."""
    await _execute(
        conn,
        """
        UPDATE broadcast_campaigns
        SET status = 'failed'
        WHERE id = ?
        """,
        campaign_id,
    )


async def set_broadcast_campaign_cancelled(
    conn: aiosqlite.Connection, campaign_id: int
) -> None:
    """Отменяет кампанию (status = 'cancelled')."""
    await _execute(
        conn,
        """
        UPDATE broadcast_campaigns
        SET status = 'cancelled'
        WHERE id = ?
        """,
        campaign_id,
    )


async def get_broadcast_campaign_recipients(
    conn: aiosqlite.Connection, campaign_id: int
) -> list[Any]:
    """Все получатели кампании с текущим статусом."""
    return await _fetchall(
        conn,
        """
        SELECT br.*, a.display_tag
        FROM broadcast_recipients br
        LEFT JOIN admins a ON a.tg_user_id = br.recipient_tg_id
        WHERE br.broadcast_id = ?
        ORDER BY br.id ASC
        """,
        campaign_id,
    )


async def get_broadcast_recipient_error(
    conn: aiosqlite.Connection, recipient_id: int
) -> str | None:
    """Текст последней ошибки доставки получателю."""
    row = await _fetchone(
        conn,
        """
        SELECT last_error
        FROM broadcast_recipients
        WHERE id = ?
        """,
        recipient_id,
    )
    return row["last_error"] if row is not None else None


async def get_broadcast_campaign_stats_image(
    conn: aiosqlite.Connection, campaign_id: int
) -> str | None:
    """file_id графика кампании."""
    row = await _fetchone(
        conn,
        """
        SELECT stats_image_file_id
        FROM broadcast_campaigns
        WHERE id = ?
        """,
        campaign_id,
    )
    return row["stats_image_file_id"] if row is not None else None


async def get_ticket_details(conn: aiosqlite.Connection, ticket_id: int) -> aiosqlite.Row | None:
    """Возвращает карточку тикета вместе с категорией и назначенным админом."""
    return await _fetchone(
        conn,
        """
        SELECT
            t.*,
            c.name AS category_name,
            c.slug AS category_slug,
            u.tg_user_id AS user_tg_id,
                        u.username AS user_username,
                        u.first_name AS user_first_name,
                        u.last_name AS user_last_name,
            a.tg_user_id AS assigned_tg_id,
                        a.display_tag AS assigned_tag,
                        a.display_tag AS assigned_admin_tag
        FROM tickets t
        JOIN categories c ON c.id = t.category_id
        JOIN users u ON u.id = t.user_id
        LEFT JOIN admins a ON a.id = t.assigned_admin_id
        WHERE t.id = ?
        """,
        int(ticket_id),
    )


async def get_ticket_by_public_ref(
    conn: aiosqlite.Connection,
    public_ref: str,
    *,
    user_id: int | None = None,
) -> aiosqlite.Row | None:
    """Находит тикет по public_ref с необязательной проверкой владельца."""
    ref = str(public_ref or "").strip().lstrip("#")
    if not ref:
        return None
    if user_id is not None:
        return await _fetchone(
            conn,
            "SELECT * FROM tickets WHERE public_ref = ? AND user_id = ?",
            ref,
            int(user_id),
        )
    return await _fetchone(
        conn,
        "SELECT * FROM tickets WHERE public_ref = ?",
        ref,
    )

# --- Восстановлено из HEAD: функции основного ядра (тикеты, связи, мутсы, архив) ---

async def get_active_panel_owners(conn: aiosqlite.Connection) -> list[Any]:
    """Активные owner/co_owner для эскалации третьего уровня (без админов в DND)."""
    rows = await _fetchall(
        conn,
        """
        SELECT * FROM admins
        WHERE role IN ('owner', 'co_owner') AND COALESCE(is_active, 1) != 0
        ORDER BY id ASC
        """,
    )
    dnd_ids = {int(row["id"]) for row in await fetch_active_dnd_admins(conn)}
    return [row for row in rows if int(row["id"]) not in dnd_ids]


async def update_user_profile(
    conn: aiosqlite.Connection,
    tg_user_id: int,
    *,
    username: str | None = None,
    language: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
) -> aiosqlite.Row:
    """Создаёт/обновляет профиль пользователя (username, язык, имя)."""
    normalized_username = _normalize_username(username)
    normalized_language = str(language).strip() if language else None
    normalized_first = " ".join(str(first_name or "").split())[:64] or None
    normalized_last = " ".join(str(last_name or "").split())[:64] or None
    return await _fetchone(
        conn,
        """
        INSERT INTO users (tg_user_id, username, language, first_name, last_name)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (tg_user_id) DO UPDATE SET
            username = COALESCE(EXCLUDED.username, users.username),
            language = COALESCE(EXCLUDED.language, users.language),
            first_name = COALESCE(EXCLUDED.first_name, users.first_name),
            last_name = COALESCE(EXCLUDED.last_name, users.last_name)
        RETURNING *
        """,
        tg_user_id,
        normalized_username,
        normalized_language,
        normalized_first,
        normalized_last,
    )


async def count_recent_rp_actions(
    conn: aiosqlite.Connection, actor_id: int, seconds: int = 60
) -> int:
    """Число инициированных RP-действий админа за окно (для антифлуда)."""
    value = await _fetchval(
        conn,
        f"""
        SELECT COUNT(*) FROM rp_actions
        WHERE actor_id = ? AND status IN ('pending', 'done')
          AND created_at >= datetime('now', '-{int(seconds)} seconds')
        """,
        actor_id,
    )
    return int(value or 0)


async def create_rp_action(
    conn: aiosqlite.Connection,
    *,
    actor_id: int,
    target_id: int,
    action: str,
    chat_id: int,
    tg_message_id: int | None = None,
    bond_id: int | None = None,
    status: str = "done",
) -> aiosqlite.Row:
    """Сохраняет RP-действие (done сразу или pending до согласия)."""
    return await _fetchone(
        conn,
        """
        INSERT INTO rp_actions (actor_id, target_id, action, chat_id, tg_message_id, bond_id, status)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        RETURNING *
        """,
        actor_id,
        target_id,
        action,
        chat_id,
        tg_message_id,
        bond_id,
        status,
    )


async def update_rp_action_status(
    conn: aiosqlite.Connection,
    rp_action_id: int,
    status: str,
    *,
    tg_message_id: int | None = None,
) -> aiosqlite.Row | None:
    """Обновляет статус RP-действия (consent-pending → done/declined)."""
    return await _fetchone(
        conn,
        """
        UPDATE rp_actions
        SET status = ?, tg_message_id = COALESCE(?, tg_message_id)
        WHERE id = ?
        RETURNING *
        """,
        status,
        tg_message_id,
        rp_action_id,
    )


async def create_bond(
    conn: aiosqlite.Connection,
    user_a: int,
    user_b: int,
    *,
    request_chat_id: int | None = None,
    request_message_id: int | None = None,
) -> aiosqlite.Row:
    """Создаёт pending-связь от инициатора user_a к целевому участнику user_b."""
    return await _fetchone(
        conn,
        """
        INSERT INTO bonds (user_a, user_b, status, request_chat_id, request_message_id)
        VALUES (?, ?, 'pending', ?, ?)
        RETURNING *
        """,
        user_a,
        user_b,
        request_chat_id,
        request_message_id,
    )


async def get_bond_by_id(conn: aiosqlite.Connection, bond_id: int) -> aiosqlite.Row | None:
    """Возвращает связь по id."""
    return await _fetchone(conn, "SELECT * FROM bonds WHERE id = ?", bond_id)


async def get_bond_between(
    conn: aiosqlite.Connection,
    admin_a: int,
    admin_b: int,
    *,
    statuses: tuple[str, ...] = ("pending", "active"),
) -> aiosqlite.Row | None:
    """Последняя связь пары в заданных статусах, независимо от порядка участников."""
    placeholders = ", ".join("?" for _ in statuses)
    return await _fetchone(
        conn,
        f"""
        SELECT * FROM bonds
        WHERE ((user_a = ? AND user_b = ?) OR (user_a = ? AND user_b = ?))
          AND status IN ({placeholders})
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        admin_a,
        admin_b,
        admin_b,
        admin_a,
        *statuses,
    )


async def get_active_bond_between(
    conn: aiosqlite.Connection, admin_a: int, admin_b: int
) -> aiosqlite.Row | None:
    """Активная связь пары, если есть."""
    return await get_bond_between(conn, admin_a, admin_b, statuses=("active",))


async def list_bonds_for_admin(
    conn: aiosqlite.Connection, admin_id: int, *, status: str | None = None
) -> list[Any]:
    """Связи админа (все или в одном статусе), сначала основная и свежие."""
    if status is None:
        return await _fetchall(
            conn,
            """
            SELECT * FROM bonds
            WHERE user_a = ? OR user_b = ?
            ORDER BY is_main DESC, created_at DESC, id DESC
            """,
            admin_id,
            admin_id,
        )
    return await _fetchall(
        conn,
        """
        SELECT * FROM bonds
        WHERE (user_a = ? OR user_b = ?) AND status = ?
        ORDER BY is_main DESC, created_at DESC, id DESC
        """,
        admin_id,
        admin_id,
        status,
    )


async def accept_bond(
    conn: aiosqlite.Connection, bond_id: int, user_b: int
) -> aiosqlite.Row | None:
    """Принимает pending-связь целевым участником; дата начала — момент принятия."""
    return await _fetchone(
        conn,
        """
        UPDATE bonds
        SET status = 'active', created_at = CURRENT_TIMESTAMP, ended_at = NULL
        WHERE id = ? AND user_b = ? AND status = 'pending'
        RETURNING *
        """,
        bond_id,
        user_b,
    )


async def decline_bond(
    conn: aiosqlite.Connection, bond_id: int, user_b: int
) -> aiosqlite.Row | None:
    """Отклоняет pending-связь целевым участником."""
    return await _fetchone(
        conn,
        """
        UPDATE bonds
        SET status = 'ended', ended_at = CURRENT_TIMESTAMP
        WHERE id = ? AND user_b = ? AND status = 'pending'
        RETURNING *
        """,
        bond_id,
        user_b,
    )


async def end_bond(conn: aiosqlite.Connection, bond_id: int) -> aiosqlite.Row | None:
    """Завершает активную связь и снимает признак основной."""
    return await _fetchone(
        conn,
        """
        UPDATE bonds
        SET status = 'ended', ended_at = CURRENT_TIMESTAMP, is_main = 0
        WHERE id = ? AND status = 'active'
        RETURNING *
        """,
        bond_id,
    )


async def set_main_bond(
    conn: aiosqlite.Connection, bond_id: int, admin_id: int
) -> dict[str, Any] | None:
    """Делает активную связь основной для админа (остальные активные сбрасывает)."""
    try:
        await conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        pass
    try:
        await conn.execute(
            "UPDATE bonds SET is_main = 0 WHERE (user_a = ? OR user_b = ?) AND status = 'active'",
            (admin_id, admin_id),
        )
        cursor = await conn.execute(
            """
            UPDATE bonds SET is_main = 1
            WHERE id = ? AND status = 'active' AND (user_a = ? OR user_b = ?)
            RETURNING id
            """,
            (bond_id, admin_id, admin_id),
        )
        row = await cursor.fetchone()
        if row is None:
            await conn.rollback()
            return None
        data = dict(row)
        await conn.commit()
        return data
    except Exception:
        await conn.rollback()
        raise


async def add_bond_event(
    conn: aiosqlite.Connection, bond_id: int, actor_id: int, event: str
) -> int:
    """Добавляет событие в историю связи."""
    return await _fetchval(
        conn,
        "INSERT INTO bond_events (bond_id, actor_id, event) VALUES (?, ?, ?) RETURNING id",
        bond_id,
        actor_id,
        event,
    )


async def list_bond_events(conn: aiosqlite.Connection, bond_id: int) -> list[Any]:
    """История событий связи по возрастанию."""
    return await _fetchall(
        conn,
        "SELECT * FROM bond_events WHERE bond_id = ? ORDER BY created_at ASC, id ASC",
        bond_id,
    )


async def count_recent_bond_requests(
    conn: aiosqlite.Connection, actor_id: int, seconds: int = 600
) -> int:
    """Число заявок на связь от админа за окно (антифлуд)."""
    value = await _fetchval(
        conn,
        f"""
        SELECT COUNT(*) FROM bond_events
        WHERE actor_id = ? AND event = 'requested'
          AND created_at >= datetime('now', '-{int(seconds)} seconds')
        """,
        actor_id,
    )
    return int(value or 0)


async def bond_stats(conn: aiosqlite.Connection) -> dict[str, int]:
    """Общая статистика связей по статусам."""
    result = {"total": 0, "pending": 0, "active": 0, "ended": 0}
    rows = await _fetchall(conn, "SELECT status, COUNT(*) AS n FROM bonds GROUP BY status")
    for row in rows:
        result["total"] += int(row["n"] or 0)
        result[str(row["status"])] = int(row["n"] or 0)
    return result


async def top_bonds(conn: aiosqlite.Connection, limit: int = 10) -> list[Any]:
    """Активные связи с тегами участников, сначала самые длительные."""
    return await _fetchall(
        conn,
        """
        SELECT
            b.id,
            b.user_a,
            b.user_b,
            b.created_at,
            CAST(julianday('now') - julianday(b.created_at) AS INTEGER) AS days,
            a1.display_tag AS tag_a,
            a2.display_tag AS tag_b
        FROM bonds AS b
        JOIN admins AS a1 ON a1.id = b.user_a
        JOIN admins AS a2 ON a2.id = b.user_b
        WHERE b.status = 'active'
        ORDER BY b.created_at ASC, b.id ASC
        LIMIT ?
        """,
        limit,
    )


async def schedule_broadcast_recipient_retry(
    conn: aiosqlite.Connection,
    recipient_row_id: int,
    *,
    retry_after_seconds: float,
    error: str | None = None,
) -> None:
    """Ставит получателя в retry_scheduled с моментом следующей попытки."""
    await _execute(
        conn,
        """
        UPDATE broadcast_recipients
        SET status = 'retry_scheduled', retry_after_at = ?, last_error = ?
        WHERE id = ?
        """,
        _utc_timestamp_text(float(retry_after_seconds)),
        (error or "retry scheduled")[:500],
        int(recipient_row_id),
    )


async def recover_stuck_broadcast_recipients(
    conn: aiosqlite.Connection, broadcast_id: int, older_than_minutes: int = 5
) -> int:
    """Возвращает зависшие sending-записи старше порога обратно в queued."""
    cursor = await conn.execute(
        """
        UPDATE broadcast_recipients
        SET status = 'queued', started_at = NULL
        WHERE broadcast_id = ?
          AND status = 'sending'
          AND started_at IS NOT NULL
          AND started_at <= datetime('now', ?)
        """,
        (int(broadcast_id), f"-{int(older_than_minutes)} minutes"),
    )
    await conn.commit()
    return int(cursor.rowcount or 0)


async def count_broadcast_recipients_by_status(
    conn: aiosqlite.Connection, broadcast_id: int
) -> dict[str, int]:
    """Счётчики получателей кампании по статусам."""
    rows = await _fetchall(
        conn,
        """
        SELECT status, COUNT(*) FROM broadcast_recipients
        WHERE broadcast_id = ?
        GROUP BY status
        """,
        int(broadcast_id),
    )
    return {str(row[0]): int(row[1] or 0) for row in rows}


async def get_next_broadcast_retry_at(
    conn: aiosqlite.Connection, broadcast_id: int
) -> str | None:
    """Ближайший момент retry_scheduled-получателя кампании (или None)."""
    value = await _fetchval(
        conn,
        """
        SELECT MIN(retry_after_at) FROM broadcast_recipients
        WHERE broadcast_id = ? AND status = 'retry_scheduled' AND retry_after_at IS NOT NULL
        """,
        int(broadcast_id),
    )
    return str(value) if value else None


async def archive_old_tickets(conn: aiosqlite.Connection, days: int) -> int:
    """Переносит закрытые тикеты старше N дней в tickets_archive. Возвращает число.

    Атомарно (BEGIN IMMEDIATE): INSERT ... SELECT в архив, затем DELETE из
    активной таблицы. `messages` и прочие таблицы со ссылками на ticket_id НЕ
    трогаем: на время DELETE соединение временно переводится в
    PRAGMA foreign_keys=OFF (вне транзакции — иначе pragma внутри транзакции
    не действует), чтобы ON DELETE CASCADE не снёс историю. FK включается
    обратно в finally. Тикеты без closed_at не архивируются.
    """
    days_int = int(days)
    if days_int <= 0:
        return 0

    ticket_cursor = await conn.execute("PRAGMA table_info(tickets)")
    ticket_rows = await ticket_cursor.fetchall()
    if not ticket_rows:
        return 0
    ticket_columns = [str(row[1]) for row in ticket_rows]
    ticket_types = {str(row[1]): str(row[2] or "TEXT") for row in ticket_rows}

    archive_cursor = await conn.execute("PRAGMA table_info(tickets_archive)")
    archive_rows = await archive_cursor.fetchall()
    if not archive_rows:
        raise RuntimeError("tickets_archive отсутствует: выполните миграции (create_tables)")
    archive_column_names = {str(row[1]) for row in archive_rows}
    for column_name in ticket_columns:
        if column_name not in archive_column_names:
            await conn.execute(
                f'ALTER TABLE tickets_archive ADD COLUMN "{column_name}" '
                f"{ticket_types.get(column_name, 'TEXT')}"
            )
    await conn.commit()

    columns_sql = ", ".join(f'"{column_name}"' for column_name in ticket_columns)
    cutoff = _utc_timestamp_text(-days_int * 86400)
    where_sql = "status = 'closed' AND closed_at IS NOT NULL AND closed_at < ?"

    await conn.commit()
    async with db_lock():
        await conn.execute("PRAGMA foreign_keys = OFF")
        try:
            await conn.execute("BEGIN IMMEDIATE")
            cursor = await conn.execute(
                f"INSERT INTO tickets_archive ({columns_sql}, archived_at) "
                f"SELECT {columns_sql}, CURRENT_TIMESTAMP FROM tickets WHERE {where_sql}",
                (cutoff,),
            )
            moved = int(cursor.rowcount or 0)
            await conn.execute(f"DELETE FROM tickets WHERE {where_sql}", (cutoff,))
            await conn.commit()
            return moved
        except BaseException:
            await conn.rollback()
            raise
        finally:
            await conn.execute("PRAGMA foreign_keys = ON")


async def create_mention_trigger(
    conn: aiosqlite.Connection, tag: str, admin_internal_id: int
) -> Any:
    """Создаёт триггер-упоминание (тег без #, админ — внутренний admins.id)."""
    return await _fetchone(
        conn,
        """
        INSERT INTO mention_triggers (tag, admin_internal_id)
        VALUES (?, ?)
        RETURNING *
        """,
        str(tag),
        int(admin_internal_id),
    )


async def list_mention_triggers(conn: aiosqlite.Connection) -> list[Any]:
    """Все триггеры с данными админа для панели владельца."""
    return await _fetchall(
        conn,
        """
        SELECT t.id, t.tag, t.admin_internal_id, t.is_active, t.created_at,
               a.display_tag, a.tg_user_id, a.is_active AS admin_is_active
        FROM mention_triggers t
        JOIN admins a ON a.id = t.admin_internal_id
        ORDER BY t.id ASC
        """
    )


async def list_active_mention_triggers(conn: aiosqlite.Connection) -> list[Any]:
    """Активные триггеры для кэша уведомлений (статус админа не учитывается)."""
    return await _fetchall(
        conn,
        """
        SELECT t.tag, t.admin_internal_id, a.tg_user_id
        FROM mention_triggers t
        JOIN admins a ON a.id = t.admin_internal_id
        WHERE t.is_active = 1
        ORDER BY t.id ASC
        """
    )


async def find_mention_trigger_by_tag_ci(conn: aiosqlite.Connection, tag: str) -> Any | None:
    """Триггер по тегу без учёта регистра (SQLite lower() не знает кириллицу)."""
    wanted = str(tag).casefold()
    rows = await _fetchall(conn, "SELECT * FROM mention_triggers")
    for row in rows:
        if str(row["tag"]).casefold() == wanted:
            return row
    return None


async def set_mention_trigger_active(
    conn: aiosqlite.Connection, trigger_id: int, is_active: bool
) -> None:
    """Включает/выключает триггер."""
    await _execute(
        conn,
        "UPDATE mention_triggers SET is_active = ? WHERE id = ?",
        1 if is_active else 0,
        int(trigger_id),
    )


async def delete_mention_trigger(conn: aiosqlite.Connection, trigger_id: int) -> None:
    """Удаляет триггер."""
    await _execute(
        conn, "DELETE FROM mention_triggers WHERE id = ?", int(trigger_id)
    )


async def create_admin_trigger(
    conn: aiosqlite.Connection,
    word: str,
    target_tg_id: int,
    target_username: str | None = None,
    *,
    trigger_type: str = "call_admin",
) -> Any:
    """Создаёт триггер вызова админа: слово → пользователь."""
    return await _fetchone(
        conn,
        """
        INSERT INTO admin_triggers
            (word, trigger_type, target_tg_id, target_username)
        VALUES (?, ?, ?, ?)
        RETURNING *
        """,
        str(word),
        trigger_type,
        int(target_tg_id),
        target_username,
    )


async def list_admin_triggers(conn: aiosqlite.Connection) -> list[Any]:
    """Все триггеры вызова админов (для панели)."""
    return await _fetchall(
        conn,
        """
        SELECT id, word, trigger_type, target_tg_id, target_username,
               is_active, created_at
        FROM admin_triggers
        ORDER BY id ASC
        """,
    )


async def list_active_admin_triggers(conn: aiosqlite.Connection) -> list[Any]:
    """Активные триггеры для глобальной проверки сообщений."""
    return await _fetchall(
        conn,
        """
        SELECT id, word, trigger_type, target_tg_id, target_username
        FROM admin_triggers
        WHERE is_active = 1
        ORDER BY id ASC
        """,
    )


async def get_admin_trigger(
    conn: aiosqlite.Connection, trigger_id: int
) -> Any | None:
    """Один триггер по id."""
    return await _fetchone(
        conn,
        """
        SELECT id, word, trigger_type, target_tg_id, target_username,
               is_active, created_at
        FROM admin_triggers
        WHERE id = ?
        """,
        int(trigger_id),
    )


async def find_admin_trigger_by_word_ci(
    conn: aiosqlite.Connection, word: str
) -> Any | None:
    """Триггер по слову без учёта регистра (SQLite lower() не знает кириллицу)."""
    wanted = str(word).casefold()
    rows = await _fetchall(conn, "SELECT * FROM admin_triggers")
    for row in rows:
        if str(row["word"]).casefold() == wanted:
            return row
    return None


async def set_admin_trigger_active(
    conn: aiosqlite.Connection, trigger_id: int, is_active: bool
) -> None:
    """Включает/выключает триггер."""
    await _execute(
        conn,
        "UPDATE admin_triggers SET is_active = ? WHERE id = ?",
        1 if is_active else 0,
        int(trigger_id),
    )


async def delete_admin_trigger(conn: aiosqlite.Connection, trigger_id: int) -> None:
    """Удаляет триггер."""
    await _execute(
        conn, "DELETE FROM admin_triggers WHERE id = ?", int(trigger_id)
    )


async def create_ticket(
    conn: aiosqlite.Connection,
    *,
    user_id: int,
    category_id: int,
    public_ref: str | None = None,
) -> aiosqlite.Row:
    """Создаёт тикет; при коллизии public_ref пробует новый slug."""
    for _attempt in range(5):
        ref = public_ref or make_public_ref()
        try:
            return await _fetchone(conn, 
                """
                INSERT INTO tickets (public_ref, user_id, category_id)
                VALUES (?, ?, ?)
                RETURNING *
                """,
                ref,
                user_id,
                category_id,
            )
        except sqlite3.IntegrityError as exc:
            await conn.rollback()
            if "tickets.public_ref" not in str(exc):
                raise
            public_ref = None
            continue
    raise RuntimeError("Не удалось сгенерировать уникальный public_ref тикета")


async def get_latest_open_ticket_id_for_user(conn: aiosqlite.Connection, user_id: int) -> int | None:
    """Возвращает ID самого свежего незакрытого тикета пользователя."""
    return await _fetchval(conn, 
        """
        SELECT id
        FROM tickets
        WHERE user_id = ? AND status <> 'closed'
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        user_id,
    )


async def get_latest_open_ticket_for_user(
    conn: aiosqlite.Connection, user_id: int
) -> aiosqlite.Row | None:
    """Возвращает самую свежую незакрытую строку тикета пользователя (или None).

    Нужна для динамического меню /start: даёт public_ref и id активного
    тикета без второго запроса за деталями.
    """
    return await _fetchone(
        conn,
        """
        SELECT *
        FROM tickets
        WHERE user_id = ? AND status <> 'closed'
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        user_id,
    )


async def list_user_tickets(
    conn: aiosqlite.Connection, user_id: int, *, limit: int = 10
) -> list[aiosqlite.Row]:
    """Последние обращения пользователя (любой статус) для «Мои диалоги»."""
    return await _fetchall(
        conn,
        """
        SELECT id, public_ref, status, created_at, closed_at
        FROM tickets
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """,
        user_id,
        max(1, int(limit)),
    )


async def get_latest_ticket_id_for_user(conn: aiosqlite.Connection, user_id: int) -> int | None:
    """Возвращает ID самого свежего тикета пользователя любого статуса."""
    return await _fetchval(conn, 
        """
        SELECT id
        FROM tickets
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        user_id,
    )


async def assign_ticket(
    conn: aiosqlite.Connection, ticket_id: int, admin_id: int
) -> aiosqlite.Row | None:
    """Атомарно назначает свободный тикет админу; занятый тикет не меняет владельца.

    Повторное назначение (в т.ч. тем же админом) возвращает None, чтобы вызывающий
    код мог отличить первый успешный захват от повторного нажатия.
    """
    if await is_dnd_admin(conn, admin_id):
        return None
    return await _fetchone(conn,
        """
        UPDATE tickets
        SET assigned_admin_id = ?,
            status = 'in_progress'
        WHERE id = ?
          AND status <> 'closed'
          AND assigned_admin_id IS NULL
        RETURNING *
        """,
        admin_id,
        ticket_id,
    )


async def reassign_ticket(
    conn: aiosqlite.Connection,
    ticket_id: int,
    new_admin_id: int,
) -> tuple[aiosqlite.Row | None, aiosqlite.Row | None]:
    """Переводит открытый тикет к другому администратору.

    Возвращает (updated, old); если тикет закрыт или уже у этого админа —
    (old, old) без изменений. Вызывающий код решает, писать ли историю.
    """
    old = await get_ticket_details(conn, ticket_id)
    if old is None or str(_field(old, "status")) == "closed":
        return None, old
    if int(_field(old, "assigned_admin_id") or 0) == int(new_admin_id):
        return old, old
    updated = await _fetchone(
        conn,
        """
        UPDATE tickets
        SET assigned_admin_id = ?, status = 'in_progress'
        WHERE id = ? AND status <> 'closed'
        RETURNING *
        """,
        new_admin_id,
        ticket_id,
    )
    return updated, old


async def close_ticket(conn: aiosqlite.Connection, ticket_id: int) -> aiosqlite.Row | None:
    """Закрывает тикет и проставляет closed_at."""
    return await _fetchone(conn, 
        """
        UPDATE tickets
        SET status = 'closed',
            closed_at = CURRENT_TIMESTAMP
        WHERE id = ? AND status <> 'closed'
        RETURNING *
        """,
        ticket_id,
    )


async def close_ticket_with_reason(
    conn: aiosqlite.Connection, ticket_id: int, reason: str | None
) -> aiosqlite.Row | None:
    """Закрывает тикет, сохраняя причину закрытия (история messages не удаляется)."""
    return await _fetchone(
        conn,
        """
        UPDATE tickets
        SET status = 'closed',
            closed_at = CURRENT_TIMESTAMP,
            closed_reason = ?
        WHERE id = ? AND status <> 'closed'
        RETURNING *
        """,
        reason,
        ticket_id,
    )


def unix_ts_to_db_text(timestamp: int) -> str:
    """Unix UTC -> 'YYYY-MM-DD HH:MM:SS' (формат DATETIME в SQLite)."""
    return datetime.fromtimestamp(int(timestamp), timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


async def list_active_owner_tg_ids(conn: aiosqlite.Connection) -> list[int]:
    """Telegram ID активных владельцев и совладельцев (без env-дополнения)."""
    rows = await _fetchall(
        conn,
        """
        SELECT tg_user_id
        FROM admins
        WHERE role IN ('owner', 'co_owner')
          AND COALESCE(is_active, 1) != 0
        ORDER BY tg_user_id ASC
        """,
    )
    return [int(row["tg_user_id"]) for row in rows]


async def fetch_inactive_tickets_for_prompt(
    conn: aiosqlite.Connection, now_ts: int, days: int
) -> list[aiosqlite.Row]:
    """Тикеты, где последним ответил админ >= N дней назад, а пользователь молчит."""
    cutoff_text = unix_ts_to_db_text(int(now_ts) - int(days) * 86400)
    return await _fetchall(
        conn,
        """
        SELECT
            t.*,
            u.tg_user_id AS user_tg_id,
            c.name AS category_name,
            c.slug AS category_slug,
            a.display_tag AS assigned_admin_tag,
            last_msg.created_at AS last_message_at,
            last_msg.sender_type AS last_sender_type
        FROM tickets AS t
        JOIN users AS u ON u.id = t.user_id
        JOIN categories AS c ON c.id = t.category_id
        LEFT JOIN admins AS a ON a.id = t.assigned_admin_id
        JOIN messages AS last_msg ON last_msg.id = (
            SELECT m2.id
            FROM messages AS m2
            WHERE m2.ticket_id = t.id
              AND m2.sender_type IN ('user', 'admin')
              AND COALESCE(m2.is_deleted, 0) = 0
            ORDER BY m2.created_at DESC, m2.id DESC
            LIMIT 1
        )
        WHERE t.status <> 'closed'
          AND last_msg.sender_type = 'admin'
          AND last_msg.created_at <= ?
          AND t.inactive_prompt_sent_at IS NULL
          AND (t.inactive_snoozed_until IS NULL OR t.inactive_snoozed_until <= ?)
        ORDER BY t.id ASC
        """,
        cutoff_text,
        int(now_ts),
    )


async def fetch_inactive_tickets_due_for_close(
    conn: aiosqlite.Connection, now_ts: int, grace_hours: int
) -> list[aiosqlite.Row]:
    """Тикеты, у которых истёк срок ожидания реакции владельцев."""
    deadline = int(now_ts) - int(grace_hours) * 3600
    return await _fetchall(
        conn,
        """
        SELECT
            t.*,
            u.tg_user_id AS user_tg_id,
            c.name AS category_name,
            c.slug AS category_slug,
            a.display_tag AS assigned_admin_tag
        FROM tickets AS t
        JOIN users AS u ON u.id = t.user_id
        JOIN categories AS c ON c.id = t.category_id
        LEFT JOIN admins AS a ON a.id = t.assigned_admin_id
        WHERE t.status <> 'closed'
          AND t.inactive_prompt_sent_at IS NOT NULL
          AND t.inactive_prompt_sent_at <= ?
        ORDER BY t.id ASC
        """,
        deadline,
    )


async def has_user_message_after(
    conn: aiosqlite.Connection, ticket_id: int, since_ts: int
) -> bool:
    """True, если пользователь писал в тикет после указанного unix-времени."""
    value = await _fetchval(
        conn,
        """
        SELECT 1
        FROM messages
        WHERE ticket_id = ?
          AND sender_type = 'user'
          AND COALESCE(is_deleted, 0) = 0
          AND created_at > ?
        LIMIT 1
        """,
        ticket_id,
        unix_ts_to_db_text(since_ts),
    )
    return value is not None


async def has_admin_message_after(
    conn: aiosqlite.Connection, ticket_id: int, since_ts: int
) -> bool:
    """True, если администратор писал в тикет после указанного unix-времени."""
    value = await _fetchval(
        conn,
        """
        SELECT 1
        FROM messages
        WHERE ticket_id = ?
          AND sender_type = 'admin'
          AND COALESCE(is_deleted, 0) = 0
          AND created_at > ?
        LIMIT 1
        """,
        ticket_id,
        unix_ts_to_db_text(since_ts),
    )
    return value is not None


async def mark_inactive_prompt_sent(
    conn: aiosqlite.Connection, ticket_id: int, sent_at: int
) -> None:
    """Фиксирует отправку запроса владельцам по неактивному тикету."""
    await _execute(
        conn,
        "UPDATE tickets SET inactive_prompt_sent_at = ? WHERE id = ?",
        int(sent_at),
        ticket_id,
    )


async def snooze_inactive_ticket(
    conn: aiosqlite.Connection, ticket_id: int, until_ts: int
) -> None:
    """Откладывает повторную проверку неактивности до указанного unix-времени."""
    await _execute(
        conn,
        """
        UPDATE tickets
        SET inactive_prompt_sent_at = NULL,
            inactive_snoozed_until = ?
        WHERE id = ?
        """,
        int(until_ts),
        ticket_id,
    )


async def reset_inactive_prompt(conn: aiosqlite.Connection, ticket_id: int) -> None:
    """Сбрасывает ожидание ответа владельцев, оставляя snooze как есть."""
    await _execute(
        conn,
        "UPDATE tickets SET inactive_prompt_sent_at = NULL WHERE id = ?",
        ticket_id,
    )


async def clear_inactive_state(conn: aiosqlite.Connection, ticket_id: int) -> None:
    """Полностью очищает состояние неактивности тикета."""
    await _execute(
        conn,
        """
        UPDATE tickets
        SET inactive_prompt_sent_at = NULL,
            inactive_snoozed_until = NULL
        WHERE id = ?
        """,
        ticket_id,
    )


async def add_inactive_prompt_message(
    conn: aiosqlite.Connection, *, ticket_id: int, chat_id: int, message_id: int
) -> None:
    """Запоминает сообщение с кнопками, отправленное владельцу."""
    await _execute(
        conn,
        """
        INSERT INTO inactive_ticket_prompts (ticket_id, chat_id, message_id, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (ticket_id, chat_id) DO UPDATE SET
            message_id = excluded.message_id,
            created_at = excluded.created_at
        """,
        ticket_id,
        int(chat_id),
        int(message_id),
        int(time.time()),
    )


async def list_inactive_prompt_messages(
    conn: aiosqlite.Connection, ticket_id: int
) -> list[aiosqlite.Row]:
    """Все сообщения с кнопками по тикету (для синхронного редактирования)."""
    return await _fetchall(
        conn,
        """
        SELECT ticket_id, chat_id, message_id
        FROM inactive_ticket_prompts
        WHERE ticket_id = ?
        ORDER BY chat_id ASC
        """,
        ticket_id,
    )


async def clear_inactive_prompt_messages(
    conn: aiosqlite.Connection, ticket_id: int
) -> None:
    """Удаляет сохранённые ссылки на сообщения с кнопками."""
    await _execute(
        conn,
        "DELETE FROM inactive_ticket_prompts WHERE ticket_id = ?",
        ticket_id,
    )


async def get_ticket_card_message(
    conn: aiosqlite.Connection, ticket_id: int
) -> aiosqlite.Row | None:
    """Возвращает самое первое сообщение группы по тикету (карточку)."""
    return await _fetchone(
        conn,
        """
        SELECT tg_group_chat_id, tg_group_message_id
        FROM group_message_mapping
        WHERE ticket_id = ?
        ORDER BY id ASC
        LIMIT 1
        """,
        ticket_id,
    )


async def mark_ticket_admin_replied(conn: aiosqlite.Connection, ticket_id: int, admin_id: int) -> None:
    """После ответа админа тикет остаётся/становится in_progress."""
    await _execute(conn, 
        """
        UPDATE tickets
        SET assigned_admin_id = COALESCE(assigned_admin_id, ?),
            status = 'in_progress'
        WHERE id = ? AND status <> 'closed'
        """,
        admin_id,
        ticket_id,
    )


async def mark_ticket_user_followup(conn: aiosqlite.Connection, ticket_id: int) -> None:
    """Новое сообщение пользователя переводит взятый тикет в waiting_user."""
    await _execute(conn, 
        """
        UPDATE tickets
        SET status = CASE WHEN status = 'in_progress' THEN 'waiting_user' ELSE status END
        WHERE id = ? AND status <> 'closed'
        """,
        ticket_id,
    )


async def insert_message(
    conn: aiosqlite.Connection,
    *,
    ticket_id: int,
    sender_type: str,
    tg_chat_id: int,
    tg_message_id: int,
    kind: str,
    sender_admin_id: int | None = None,
    text: str | None = None,
    caption: str | None = None,
    media_file_id: str | None = None,
    sender_tag_snapshot: str | None = None,
) -> int:
    """Сохраняет одну доставленную запись переписки и возвращает её id."""
    return await _fetchval(conn, 
        """
        INSERT INTO messages (
            ticket_id, sender_type, sender_admin_id, sender_tag_snapshot,
            tg_chat_id, tg_message_id, kind, text, caption, media_file_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        ticket_id,
        sender_type,
        sender_admin_id,
        sender_tag_snapshot,
        tg_chat_id,
        tg_message_id,
        kind,
        text,
        caption,
        media_file_id,
    )


async def insert_group_mapping(
    conn: aiosqlite.Connection, *, ticket_id: int, group_chat_id: int, group_message_id: int
) -> None:
    """Сохраняет связь сообщения в админ-группе с тикетом."""
    await _execute(conn, 
        """
        INSERT INTO group_message_mapping (ticket_id, tg_group_chat_id, tg_group_message_id)
        VALUES (?, ?, ?)
        ON CONFLICT (tg_group_chat_id, tg_group_message_id) DO NOTHING
        """,
        ticket_id,
        group_chat_id,
        group_message_id,
    )


async def get_ticket_id_by_group_message(
    conn: aiosqlite.Connection, *, group_chat_id: int, group_message_id: int
) -> int | None:
    """Находит тикет по сообщению админ-группы (для обработки Reply)."""
    return await _fetchval(conn, 
        """
        SELECT ticket_id
        FROM group_message_mapping
        WHERE tg_group_chat_id = ? AND tg_group_message_id = ?
        """,
        group_chat_id,
        group_message_id,
    )


async def try_mark_callback_processed(conn: aiosqlite.Connection, callback_id: str) -> bool:
    """Пропускает callback только один раз (защита от повторной доставки Telegram)."""
    value: Any = await _fetchval(conn, 
        """
        INSERT INTO callback_idempotency (callback_id)
        VALUES (?)
        ON CONFLICT (callback_id) DO NOTHING
        RETURNING callback_id
        """,
        callback_id,
    )
    return value is not None


async def end_admin_mutes(conn: aiosqlite.Connection, admin_id: int) -> int:
    """Завершает активные муты админа (ручное снятие); возвращает число закрытых записей."""
    cursor = await conn.execute(
        "UPDATE admin_mutes SET is_active = 0 WHERE admin_id = ? AND is_active != 0",
        (admin_id,),
    )
    await conn.commit()
    return int(cursor.rowcount or 0)


async def create_admin_mute(
    conn: aiosqlite.Connection,
    *,
    admin_id: int,
    issued_by_admin_id: int,
    reason: str,
    ends_at: datetime,
) -> aiosqlite.Row:
    """Создаёт мут админа; предыдущие активные муты закрываются."""
    await end_admin_mutes(conn, admin_id)
    return await _fetchone(
        conn,
        """
        INSERT INTO admin_mutes (admin_id, issued_by_admin_id, reason, ends_at, is_active)
        VALUES (?, ?, ?, ?, 1)
        RETURNING *
        """,
        admin_id,
        issued_by_admin_id,
        reason or None,
        format_db_datetime(ends_at),
    )


async def get_active_admin_mute(
    conn: aiosqlite.Connection, admin_id: int
) -> aiosqlite.Row | None:
    """Активный мут админа (is_active и ends_at в будущем) или None."""
    now = format_db_datetime(moderation_now())
    return await _fetchone(
        conn,
        """
        SELECT * FROM admin_mutes
        WHERE admin_id = ? AND is_active != 0 AND ends_at > ?
        ORDER BY ends_at DESC, id DESC LIMIT 1
        """,
        admin_id,
        now,
    )


async def is_admin_muted(conn: aiosqlite.Connection, admin_id: int) -> bool:
    """True, если у админа есть активный мут."""
    return await get_active_admin_mute(conn, admin_id) is not None


async def list_all_active_mutes(conn: aiosqlite.Connection) -> list[Any]:
    """Все активные муты с тегами цели и выдавшего — для панели владельца."""
    now = format_db_datetime(moderation_now())
    return await _fetchall(
        conn,
        """
        SELECT m.*, a.display_tag AS target_tag, a.tg_user_id AS target_tg_id,
               b.display_tag AS issuer_tag
        FROM admin_mutes AS m
        JOIN admins AS a ON a.id = m.admin_id
        LEFT JOIN admins AS b ON b.id = m.issued_by_admin_id
        WHERE m.is_active != 0 AND m.ends_at > ?
        ORDER BY m.ends_at ASC, m.id ASC
        """,
        now,
    )


async def log_moderation_action(
    conn: aiosqlite.Connection,
    *,
    actor_admin_id: int | None,
    action: str,
    target_type: str,
    target_admin_id: int | None = None,
    target_tg_user_id: int | None = None,
    reason: str = "",
) -> int:
    """Пишет запись аудита модерации и возвращает id записи."""
    value = await _fetchval(
        conn,
        """
        INSERT INTO moderation_logs
            (actor_admin_id, action, target_type, target_admin_id, target_tg_user_id, reason)
        VALUES (?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        actor_admin_id,
        action,
        target_type,
        target_admin_id,
        target_tg_user_id,
        reason or None,
    )
    return int(value or 0)



# --- Восстановлено из .bak: функция приоритетов и обратной связи ---

async def set_ticket_priority(
    conn: aiosqlite.Connection, ticket_id: int, priority: int
) -> aiosqlite.Row | None:
    """Меняет приоритет тикета. Возвращает строку или None, если тикет не найден."""
    if priority not in PRIORITY_VALUES:
        raise ValueError(f"Недопустимый приоритет: {priority!r}")
    return await _fetchone(
        conn,
        "UPDATE tickets SET priority = ? WHERE id = ? RETURNING *",
        priority,
        ticket_id,
    )


async def get_priority_escalation_candidates(
    conn: aiosqlite.Connection,
    *,
    older_than_seconds: int = 300,
    repeat_after_seconds: int = 300,
    limit: int = 50,
) -> list[Any]:
    """Критические тикеты без админа, которые пора пиновать.

    Учитывается последний пинг: повтор не раньше, чем через repeat_after_seconds.
    """
    return await _fetchall(
        conn,
        """
        SELECT
            t.*,
            u.tg_user_id AS user_tg_id,
            u.first_name AS user_first_name,
            u.last_name AS user_last_name,
            c.name AS category_name,
            p.last_ping_at,
            p.ping_count
        FROM tickets AS t
        JOIN users AS u ON u.id = t.user_id
        JOIN categories AS c ON c.id = t.category_id
        LEFT JOIN ticket_priority_pings AS p ON p.ticket_id = t.id
        WHERE t.priority = 2
          AND t.status = 'open'
          AND t.assigned_admin_id IS NULL
          AND t.created_at <= datetime('now', ?)
          AND (p.last_ping_at IS NULL OR p.last_ping_at <= datetime('now', ?))
        ORDER BY t.created_at ASC, t.id ASC
        LIMIT ?
        """,
        f"-{older_than_seconds} seconds",
        f"-{repeat_after_seconds} seconds",
        limit,
    )


async def get_priority_ping_state(
    conn: aiosqlite.Connection, ticket_id: int
) -> aiosqlite.Row | None:
    """Возвращает состояние последнего пина по тикету (если было)."""
    return await _fetchone(
        conn,
        "SELECT * FROM ticket_priority_pings WHERE ticket_id = ?",
        ticket_id,
    )


async def record_priority_ping(
    conn: aiosqlite.Connection, ticket_id: int
) -> None:
    """Фиксирует факт пинга, чтобы не спамить чаще чем раз в 5 минут."""
    await _execute(
        conn,
        """
        INSERT INTO ticket_priority_pings (ticket_id, last_ping_at, ping_count)
        VALUES (?, CURRENT_TIMESTAMP, 1)
        ON CONFLICT(ticket_id) DO UPDATE SET
            last_ping_at = CURRENT_TIMESTAMP,
            ping_count = ticket_priority_pings.ping_count + 1
        """,
        ticket_id,
    )


async def get_escalation_admins(
    conn: aiosqlite.Connection, *, limit: int = 30, now_ts: int | None = None
) -> list[Any]:
    """Админы для упоминания: активные, на дежурстве, без mute и в отдыхе."""
    if now_ts is None:
        now_ts = int(time.time())
    return await _fetchall(
        conn,
        """
        SELECT a.id, a.tg_user_id, a.display_tag
        FROM admins AS a
        LEFT JOIN admin_duty_states AS d ON d.admin_id = a.id
        WHERE COALESCE(a.is_active, 1) = 1
          AND COALESCE(a.is_on_vacation, 0) = 0
          AND COALESCE(d.status, 'available') = 'available'
          AND (
              d.available_until IS NULL
              OR d.available_until = ''
              OR d.available_until >= CURRENT_TIMESTAMP
          )
          AND NOT EXISTS (
              SELECT 1
              FROM admin_mutes AS m
              WHERE m.admin_id = a.id
                AND m.is_active = 1
                AND m.ends_at > CURRENT_TIMESTAMP
          )
          AND NOT EXISTS (
              SELECT 1
              FROM rest_registry AS r
              WHERE r.admin_id = a.tg_user_id
                AND r.return_at > ?
          )
          AND NOT (
              COALESCE(a.is_dnd_active, 0) = 1
              AND (a.dnd_until IS NULL OR a.dnd_until = '' OR a.dnd_until > CURRENT_TIMESTAMP)
          )
        ORDER BY a.id ASC
        LIMIT ?
        """,
        now_ts,
        limit,
    )


async def add_feedback(
    conn: aiosqlite.Connection,
    ticket_id: int,
    rating: int,
    comment: str | None = None,
) -> aiosqlite.Row | None:
    """Сохраняет отзыв по закрытому тикету.

    Возвращает строку feedback или None, если:
    - оценка не из 1..3;
    - тикет не найден или не закрыт;
    - отзыв по этому тикету уже существует.
    """
    if rating not in FEEDBACK_RATINGS:
        raise ValueError(f"Недопустимая оценка отзыва: {rating!r}")

    ticket = await _fetchone(conn, "SELECT id, status FROM tickets WHERE id = ?", ticket_id)
    if ticket is None or _field(ticket, "status") != "closed":
        return None
    if await _fetchval(conn, "SELECT 1 FROM feedback WHERE ticket_id = ? LIMIT 1", ticket_id):
        return None

    try:
        return await _fetchone(
            conn,
            """
            INSERT INTO feedback (ticket_id, rating, comment)
            VALUES (?, ?, ?)
            RETURNING *
            """,
            ticket_id,
            rating,
            comment,
        )
    except sqlite3.IntegrityError:
        # Дубликат возник параллельно (UNIQUE по ticket_id).
        return None


async def get_feedback_by_ticket(
    conn: aiosqlite.Connection, ticket_id: int
) -> aiosqlite.Row | None:
    """Возвращает отзыв тикета, если он был сохранён."""
    return await _fetchone(conn, "SELECT * FROM feedback WHERE ticket_id = ?", ticket_id)


async def has_feedback_for_ticket(conn: aiosqlite.Connection, ticket_id: int) -> bool:
    """True, если по тикету уже есть отзыв."""
    return (
        await _fetchval(
            conn, "SELECT 1 FROM feedback WHERE ticket_id = ? LIMIT 1", ticket_id
        )
        is not None
    )


async def add_feedback_comment(
    conn: aiosqlite.Connection, ticket_id: int, comment: str
) -> aiosqlite.Row | None:
    """Дописывает комментарий к негативному отзыву (ровно один раз)."""
    text = (comment or "").strip()
    if not text:
        return None
    if len(text) > FEEDBACK_COMMENT_MAX_LENGTH:
        text = text[:FEEDBACK_COMMENT_MAX_LENGTH]

    return await _fetchone(
        conn,
        """
        UPDATE feedback
        SET comment = ?
        WHERE ticket_id = ? AND rating = 1 AND comment IS NULL
        RETURNING *
        """,
        text,
        ticket_id,
    )


async def get_feedback_stats(conn: aiosqlite.Connection) -> dict[str, object]:
    """Возвращает количество отзывов по оценкам и среднюю оценку."""
    rows = await _fetchall(
        conn,
        """
        SELECT rating, COUNT(*) AS cnt
        FROM feedback
        GROUP BY rating
        """,
    )
    counts = {1: 0, 2: 0, 3: 0}
    for row in rows:
        counts[int(_field(row, "rating"))] = int(_field(row, "cnt"))
    total = sum(counts.values())
    average = (
        round(sum(rating * counts[rating] for rating in FEEDBACK_RATINGS) / total, 2)
        if total
        else None
    )
    return {"counts": counts, "total": total, "average": average}


async def list_negative_feedback(
    conn: aiosqlite.Connection, limit: int = 20
) -> list[aiosqlite.Row]:
    """Негативные отзывы с контекстом тикета и пользователя.

    Контекст берётся из tickets/users только для показа владельцу:
    в самой таблице feedback идентификатора пользователя нет.
    """
    return await _fetchall(
        conn,
        """
        SELECT
            f.id,
            f.ticket_id,
            f.rating,
            f.comment,
            f.created_at,
            t.public_ref,
            t.status,
            u.tg_user_id AS user_tg_id,
            u.username,
            u.language
        FROM feedback AS f
        JOIN tickets AS t ON t.id = f.ticket_id
        LEFT JOIN users AS u ON u.id = t.user_id
        WHERE f.rating = 1
        ORDER BY f.created_at DESC, f.id DESC
        LIMIT ?
        """,
        limit,
    )

