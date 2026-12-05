"""Запросы к SQLite для основного моста пользователь <-> админы.

Модуль содержит только работу с БД: без Telegram-объектов и бизнес-правил
отправки сообщений. Хендлеры комбинируют эти функции с отправкой через Bot API.
"""

from __future__ import annotations

import secrets
import sqlite3
import string
from typing import Any

import aiosqlite

from models import normalize_tag_for_storage, normalize_tag_key

_PUBLIC_REF_ALPHABET = string.ascii_letters + string.digits


async def _fetchone(conn: aiosqlite.Connection, query: str, *params: Any) -> Any:
    """Выполняет запрос и возвращает первую строку (или None), коммитит запись."""
    cursor = await conn.execute(query, params)
    row = await cursor.fetchone()
    await conn.commit()
    return row


async def _fetchall(conn: aiosqlite.Connection, query: str, *params: Any) -> list[Any]:
    """Выполняет запрос и возвращает все строки."""
    cursor = await conn.execute(query, params)
    return await cursor.fetchall()


async def _fetchval(conn: aiosqlite.Connection, query: str, *params: Any) -> Any:
    """Выполняет запрос и возвращает первую колонку первой строки (или None)."""
    row = await _fetchone(conn, query, *params)
    return row[0] if row is not None else None


async def _execute(conn: aiosqlite.Connection, query: str, *params: Any) -> None:
    """Выполняет запись без возвращаемой строки и коммитит её."""
    await conn.execute(query, params)
    await conn.commit()


def make_public_ref() -> str:
    """Генерирует публичный slug тикета вида t_xYzAbC12."""
    return "t_" + "".join(secrets.choice(_PUBLIC_REF_ALPHABET) for _ in range(8))


async def ensure_user(conn: aiosqlite.Connection, tg_user_id: int) -> aiosqlite.Row:
    """Создаёт пользователя при первом обращении и возвращает его запись."""
    return await _fetchone(conn, 
        """
        INSERT INTO users (tg_user_id)
        VALUES (?)
        ON CONFLICT (tg_user_id) DO UPDATE SET tg_user_id = EXCLUDED.tg_user_id
        RETURNING *
        """,
        tg_user_id,
    )


async def get_user_by_tg_id(conn: aiosqlite.Connection, tg_user_id: int) -> aiosqlite.Row | None:
    """Возвращает пользователя по Telegram ID."""
    return await _fetchone(conn, "SELECT * FROM users WHERE tg_user_id = ?", tg_user_id)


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


async def get_admin_by_tg_id(conn: aiosqlite.Connection, tg_user_id: int) -> aiosqlite.Row | None:
    """Возвращает админа по Telegram ID."""
    return await _fetchone(conn, "SELECT * FROM admins WHERE tg_user_id = ?", tg_user_id)


async def ensure_owner_admin(
    conn: aiosqlite.Connection, tg_user_id: int, display_tag: str
) -> aiosqlite.Row:
    """Создаёт запись владельца из OWNER_IDS, если её ещё нет."""
    display_tag = normalize_tag_for_storage(display_tag)
    return await _fetchone(conn, 
        """
        INSERT INTO admins (tg_user_id, display_tag, role, is_on_vacation, is_active)
        VALUES (?, ?, 'owner', 0, 1)
        ON CONFLICT (tg_user_id) DO UPDATE SET role = 'owner', is_active = 1
        RETURNING *
        """,
        tg_user_id,
        display_tag,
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


async def create_admin(
    conn: aiosqlite.Connection,
    *,
    tg_user_id: int,
    display_tag: str,
    role: str = "admin",
) -> aiosqlite.Row:
    """Создаёт запись админа и возвращает её."""
    display_tag = normalize_tag_for_storage(display_tag)
    return await _fetchone(
        conn,
        """
        INSERT INTO admins (tg_user_id, display_tag, role, is_on_vacation)
        VALUES (?, ?, ?, 0)
        RETURNING *
        """,
        tg_user_id,
        display_tag,
        role,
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
            a.role,
            a.is_on_vacation,
            a.is_active,
            GROUP_CONCAT(c.name, ', ') AS category_names,
            COUNT(c.id) AS categories_count
        FROM admins AS a
        LEFT JOIN admin_categories AS ac ON ac.admin_id = a.id
        LEFT JOIN categories AS c ON c.id = ac.category_id
        GROUP BY a.id, a.tg_user_id, a.display_tag, a.role, a.is_on_vacation, a.is_active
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


async def get_ticket_by_public_ref(
    conn: aiosqlite.Connection, public_ref: str, user_id: int | None = None
) -> aiosqlite.Row | None:
    """Возвращает тикет по публичному slug, опционально ограничивая владельцем."""
    if user_id is None:
        return await _fetchone(conn, 
            "SELECT * FROM tickets WHERE public_ref = ?", public_ref
        )
    return await _fetchone(conn, 
        "SELECT * FROM tickets WHERE public_ref = ? AND user_id = ?",
        public_ref,
        user_id,
    )


async def get_ticket_details(conn: aiosqlite.Connection, ticket_id: int) -> aiosqlite.Row | None:
    """Возвращает тикет вместе с пользователем, категорией и назначенным админом."""
    return await _fetchone(conn, 
        """
        SELECT
            t.*,
            u.tg_user_id AS user_tg_id,
            c.name AS category_name,
            c.slug AS category_slug,
            a.tg_user_id AS assigned_admin_tg_id,
            a.display_tag AS assigned_admin_tag
        FROM tickets AS t
        JOIN users AS u ON u.id = t.user_id
        JOIN categories AS c ON c.id = t.category_id
        LEFT JOIN admins AS a ON a.id = t.assigned_admin_id
        WHERE t.id = ?
        """,
        ticket_id,
    )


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


async def assign_ticket(
    conn: aiosqlite.Connection, ticket_id: int, admin_id: int
) -> aiosqlite.Row | None:
    """Назначает тикет админу, только если он ещё свободен или уже его."""
    return await _fetchone(conn, 
        """
        UPDATE tickets
        SET assigned_admin_id = ?,
            status = 'in_progress'
        WHERE id = ?
          AND status <> 'closed'
          AND (assigned_admin_id IS NULL OR assigned_admin_id = ?)
        RETURNING *
        """,
        admin_id,
        ticket_id,
        admin_id,
    )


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
