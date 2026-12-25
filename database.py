"""Локальное подключение к SQLite через aiosqlite и создание схемы."""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path

import aiosqlite

from config import BASE_DIR, settings

logger = logging.getLogger(__name__)

_conn: aiosqlite.Connection | None = None

SCHEMA_SQL = """
-- 1. Пользователи (только факт существования и бан)
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_user_id INTEGER UNIQUE NOT NULL,
    username TEXT,
    language TEXT DEFAULT 'ru',
    is_bot_blocked BOOLEAN DEFAULT 0,
    is_banned BOOLEAN DEFAULT 0,
    ban_reason TEXT,
    ban_expires_at DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 2. Админы (теги, роли, отдых)
CREATE TABLE IF NOT EXISTS admins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_user_id INTEGER UNIQUE NOT NULL,
    display_tag TEXT NOT NULL CHECK (length(display_tag) <= 30),
    role TEXT NOT NULL CHECK (role IN ('owner', 'co_owner', 'admin')),
    is_on_vacation BOOLEAN DEFAULT 0,
    is_active BOOLEAN DEFAULT 1,
    is_trainee BOOLEAN DEFAULT 0,
    approved_count INTEGER DEFAULT 0,
    telegram_username TEXT,
    inactive_count INTEGER DEFAULT 0,
    dnd_until DATETIME,
    is_dnd_active BOOLEAN DEFAULT 0,
    work_schedule TEXT,
    admin_tag TEXT UNIQUE,
    is_on_shift BOOLEAN NOT NULL DEFAULT 0,
    shift_end_time DATETIME,
    added_by_admin_id INTEGER REFERENCES admins(id),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    );

    -- 2e. «Шепоты»: одноразовые личные сообщения в админ-группе.
    -- Запись удаляется сразу после того, как адресат открыл шепот: в чате
    -- исчезает кнопочное сообщение, в БД — строка. message_id заполняется
    -- после отправки сообщения бота (сначала создаём запись, чтобы знать id
    -- для callback_data, затем обновляем её фактическим message_id).
    CREATE TABLE IF NOT EXISTS whispers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id INTEGER,
        chat_id INTEGER NOT NULL,
        sender_id INTEGER NOT NULL,
                target_id INTEGER NOT NULL,
                content TEXT NOT NULL,
                -- unix timestamp (REAL); NULL = удалять никогда. Если запись не
                -- прочитана до этого момента, фоновая задача удаляет её и
                -- кнопочное сообщение в админ-группе.
                expires_at REAL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_whispers_message ON whispers(message_id);

    -- 2b. Реестр отдыхающих (admin_id = admins.tg_user_id)
CREATE TABLE IF NOT EXISTS rest_registry (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id    INTEGER NOT NULL,   -- соответствует admins.tg_user_id
    admin_name  TEXT    NOT NULL,   -- кэш имени на момент создания
    reason      TEXT    NOT NULL,
    return_at   INTEGER NOT NULL,   -- unix seconds, UTC
    created_at  INTEGER NOT NULL,   -- unix seconds, UTC
    notified    INTEGER NOT NULL DEFAULT 0,
    notified_at INTEGER,            -- unix seconds, UTC или NULL
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT
);

-- 2c. Наблюдатели тикетов (Shadow Mode)
CREATE TABLE IF NOT EXISTS ticket_shadow_watchers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     INTEGER NOT NULL,
    watcher_tg_id INTEGER NOT NULL,
    created_at    INTEGER NOT NULL,
    UNIQUE(ticket_id, watcher_tg_id),
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_shadow_ticket ON ticket_shadow_watchers(ticket_id);

-- 2d. Персональные горячие клавиши (шаблоны ответов) админов.
-- trigger хранится в нижнем регистре (casefold) — так обеспечивается
-- регистронезависимая уникальность внутри одного админа.
CREATE TABLE IF NOT EXISTS admin_hotkeys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
    trigger TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (admin_id, trigger)
);
CREATE INDEX IF NOT EXISTS idx_admin_hotkeys_admin ON admin_hotkeys(admin_id);

-- 3. Категории тикетов
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL, -- "Поддержка", "Общение", "Универсал"
    slug TEXT UNIQUE NOT NULL, -- "support", "chat", "universal"
    is_system_reserved BOOLEAN DEFAULT 0,
    is_active BOOLEAN DEFAULT 1
);

-- Начальные данные категорий
INSERT OR IGNORE INTO categories (name, slug, is_system_reserved) VALUES
('Поддержка', 'support', 0),
('Общение', 'chat', 0),
('Универсал', 'universal', 1);

-- 4. Связь Админ <-> Категория
CREATE TABLE IF NOT EXISTS admin_categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    UNIQUE(admin_id, category_id)
);

-- 3b. Категории закрытой библиотеки ресурсов (только админы)
CREATE TABLE IF NOT EXISTS resource_categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    is_active BOOLEAN DEFAULT 1,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Категория по умолчанию
INSERT OR IGNORE INTO resource_categories (name) VALUES ('Тревога');

-- 3c. Ресурсы библиотеки
CREATE TABLE IF NOT EXISTS resources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_resources_category ON resources(category);

-- 5. Тикеты
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    public_ref TEXT UNIQUE NOT NULL, -- Случайный slug для deep link (например, t_xYzAbC)
    user_id INTEGER NOT NULL REFERENCES users(id),
    category_id INTEGER NOT NULL REFERENCES categories(id),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_progress', 'waiting_user', 'closed')),
    assigned_admin_id INTEGER REFERENCES admins(id), -- Кто взял в работу
    priority INTEGER NOT NULL DEFAULT 0, -- 0 обычный, 1 повышенный, 2 критический
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    closed_at DATETIME,
    closed_reason TEXT, -- 'closed_by_moderation' при закрытии модерацией (статус остаётся 'closed')
    inactive_prompt_sent_at INTEGER, -- unix UTC: когда владельцам отправлен запрос по неактивности
    inactive_snoozed_until INTEGER -- unix UTC: до какого момента тикет не проверять повторно
);

-- 5b. Отзывы после закрытия тикета.
-- Намеренно НЕТ user_id: связь с пользователем только через tickets.user_id,
-- чтобы сама таблица отзывов не содержала идентификатора.
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL UNIQUE REFERENCES tickets(id) ON DELETE CASCADE,
    rating INTEGER NOT NULL CHECK (rating IN (1, 2, 3)),
    comment TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_feedback_created_at ON feedback(created_at);

-- 6. Сообщения (История переписки)
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,

    sender_type TEXT NOT NULL CHECK (sender_type IN ('user', 'admin', 'system')),
    sender_admin_id INTEGER REFERENCES admins(id),
    sender_tag_snapshot TEXT,

    tg_chat_id INTEGER NOT NULL,      -- ID чата получателя (юзер или группа)
    tg_message_id INTEGER NOT NULL,   -- ID сообщения в этом чате

    kind TEXT NOT NULL CHECK (kind IN ('text', 'photo', 'video', 'document', 'voice', 'sticker', 'animation', 'video_note')),
    text TEXT,                       -- Актуальный текст
    caption TEXT,                    -- Подпись к медиа
    media_file_id TEXT,              -- file_id для повторной отправки
    media_status TEXT DEFAULT 'available', -- 'available' | 'unavailable'

    original_text TEXT,              -- Текст до первой правки
    is_edited BOOLEAN DEFAULT 0,
    edit_count INTEGER DEFAULT 0,
    edited_at DATETIME,

    is_deleted BOOLEAN DEFAULT 0, -- Мягкое удаление админом
    deleted_at DATETIME,
    deleted_by_admin_id INTEGER REFERENCES admins(id),

    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Индексы для скорости поиска
CREATE INDEX IF NOT EXISTS idx_messages_ticket ON messages(ticket_id);
CREATE INDEX IF NOT EXISTS idx_messages_tg_ref ON messages(tg_chat_id, tg_message_id);

-- 7. Маппинг сообщений ГРУППЫ на Тикеты (Для обработки Reply админа)
CREATE TABLE IF NOT EXISTS group_message_mapping (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    tg_group_chat_id INTEGER NOT NULL,      -- ID группы администрации
    tg_group_message_id INTEGER NOT NULL,   -- ID сообщения-карточки в группе
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(tg_group_chat_id, tg_group_message_id)
);

-- 7.1. Запросы владельцам по неактивным тикетам (куда отправлены кнопки)
CREATE TABLE IF NOT EXISTS inactive_ticket_prompts (
    ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ticket_id, chat_id)
);

-- 8. Варны (Админы) — legacy-таблица для ЛС-команды /warn админов.
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL REFERENCES admins(id),
    issued_by_admin_id INTEGER NOT NULL REFERENCES admins(id),
    reason TEXT NOT NULL,
    expires_at DATETIME, -- NULL если перманентный
    is_permanent BOOLEAN DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 8b. Публичные варны пользователей (/warn /unwarn в группах).
-- Отдельная таблица: warnings занята legacy-предупреждениями админов.
CREATE TABLE IF NOT EXISTS user_warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,       -- Telegram ID пользователя
    admin_id INTEGER NOT NULL,      -- Telegram ID того, кто выдал
    reason TEXT NOT NULL,
    expires_at INTEGER,             -- unix timestamp окончания действия; NULL — навсегда
    created_at INTEGER NOT NULL     -- unix timestamp
);
CREATE INDEX IF NOT EXISTS idx_user_warnings_user_id ON user_warnings(user_id);

-- 9. Награды (Админы)
CREATE TABLE IF NOT EXISTS awards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL REFERENCES admins(id),
    awarded_by_admin_id INTEGER NOT NULL REFERENCES admins(id),
    title TEXT NOT NULL,
    emoji TEXT DEFAULT '🏆',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 9b. Ручные награды, вручённые админами пользователям (полная история).
CREATE TABLE IF NOT EXISTS user_rewards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient_id INTEGER,
    issuer_id INTEGER,
    reward_name TEXT,
    issued_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_user_rewards_recipient ON user_rewards(recipient_id, issued_at DESC);
CREATE INDEX IF NOT EXISTS idx_user_rewards_issuer ON user_rewards(issuer_id, issued_at DESC);

-- 10. Идемпотентность Callbacks (Защита от двойных кликов)
CREATE TABLE IF NOT EXISTS callback_idempotency (
    callback_id TEXT PRIMARY KEY,
    processed_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 11. Лог активности администраторов для статистики
CREATE TABLE IF NOT EXISTS admin_activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL REFERENCES admins(id),
    action_type TEXT NOT NULL CHECK (action_type IN ('take_ticket', 'reply', 'close', 'change_tag', 'other')),
    ticket_id INTEGER REFERENCES tickets(id),
    message_id INTEGER,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_activity_admin_date ON admin_activity_log(admin_id, created_at);
CREATE INDEX IF NOT EXISTS idx_activity_type_date ON admin_activity_log(action_type, created_at);
CREATE INDEX IF NOT EXISTS idx_activity_created_at ON admin_activity_log(created_at);
CREATE INDEX IF NOT EXISTS idx_messages_sender_date ON messages(sender_admin_id, created_at);

-- 12. Дежурные состояния и срочные созывы
CREATE TABLE IF NOT EXISTS admin_duty_states (
    admin_id INTEGER PRIMARY KEY REFERENCES admins(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'available' CHECK (status IN ('available', 'busy', 'off_duty', 'do_not_disturb')),
    available_until DATETIME,
    started_at DATETIME,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS summons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    category_id INTEGER REFERENCES categories(id),
    initiated_by_admin_id INTEGER NOT NULL REFERENCES admins(id),
    reason TEXT,
    priority TEXT NOT NULL DEFAULT 'high',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'claimed', 'expired', 'cancelled')),
    claimed_by_admin_id INTEGER REFERENCES admins(id),
    claimed_at DATETIME,
    expires_at DATETIME NOT NULL,
    escalated_at DATETIME,
    escalation_level INTEGER DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS summons_recipients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    summons_id INTEGER NOT NULL REFERENCES summons(id) ON DELETE CASCADE,
    admin_id INTEGER NOT NULL REFERENCES admins(id),
    status TEXT NOT NULL DEFAULT 'sent' CHECK (status IN ('sent', 'accepted', 'declined', 'failed', 'expired')),
    tg_chat_id INTEGER NOT NULL,
    tg_message_id INTEGER,
    notified_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    responded_at DATETIME,
    UNIQUE(summons_id, admin_id)
);
CREATE TABLE IF NOT EXISTS duty_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL REFERENCES admins(id),
    ticket_id INTEGER REFERENCES tickets(id),
    summons_id INTEGER REFERENCES summons(id),
    started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    ended_at DATETIME,
    end_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_summons_status_expires ON summons(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_summons_recipients_status ON summons_recipients(summons_id, status);
CREATE INDEX IF NOT EXISTS idx_admin_duty_states_status ON admin_duty_states(status);

-- 13b. Режим совещаний (/meeting): активное совещание и отметки присутствия.
CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    initiated_by_admin_id INTEGER NOT NULL REFERENCES admins(id),
    topic TEXT NOT NULL DEFAULT 'Общее обсуждение',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed', 'cancelled')),
    started_at DATETIME NOT NULL,
    ends_at DATETIME NOT NULL,
    finished_at DATETIME,
    message_id INTEGER,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_meetings_chat_status ON meetings(chat_id, status);
CREATE INDEX IF NOT EXISTS idx_meetings_ends_at ON meetings(ends_at);
CREATE TABLE IF NOT EXISTS meeting_attendance (
    meeting_id INTEGER NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    admin_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
    tg_user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'absent' CHECK (status IN ('present', 'absent')),
    marked_at DATETIME,
    PRIMARY KEY (meeting_id, admin_id)
);
CREATE INDEX IF NOT EXISTS idx_meeting_attendance_admin ON meeting_attendance(admin_id);
CREATE TABLE IF NOT EXISTS meeting_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id INTEGER NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    tg_message_id INTEGER NOT NULL,
    sender_tg_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'text',
    text TEXT,
    caption TEXT,
    created_at DATETIME NOT NULL,
    UNIQUE (meeting_id, tg_message_id)
);
CREATE INDEX IF NOT EXISTS idx_meeting_messages_meeting ON meeting_messages(meeting_id, created_at);

-- 14. Кампании массовых рассылок
CREATE TABLE IF NOT EXISTS broadcast_campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL REFERENCES admins(id),
    total_targets INTEGER DEFAULT 0,
    sent_count INTEGER DEFAULT 0,
    blocked_count INTEGER DEFAULT 0,
    error_count INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'completed', 'stopped')),
    is_silent BOOLEAN DEFAULT 0,
    message_payload TEXT,
    stats_image_file_id TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    finished_at DATETIME
);

-- 15. Persistent-очередь получателей рассылки (claim/mark/recover)
CREATE TABLE IF NOT EXISTS broadcast_recipients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcast_id INTEGER NOT NULL REFERENCES broadcast_campaigns(id),
    recipient_tg_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'sending', 'sent', 'failed', 'blocked', 'skipped', 'retry_scheduled')),
    attempts INTEGER DEFAULT 0,
    tg_message_id INTEGER,
    last_error TEXT,
    retry_after_at DATETIME,
    started_at DATETIME,
    sent_at DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (broadcast_id, recipient_tg_id)
);
CREATE INDEX IF NOT EXISTS idx_broadcast_recipients_broadcast_status ON broadcast_recipients(broadcast_id, status);
CREATE INDEX IF NOT EXISTS idx_broadcast_recipients_due ON broadcast_recipients(status, retry_after_at);

-- 16. Триггеры-упоминания в админской группе
CREATE TABLE IF NOT EXISTS mention_triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag TEXT NOT NULL UNIQUE,
    admin_internal_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
    is_active BOOLEAN DEFAULT 1,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_mention_triggers_tag ON mention_triggers(tag);

-- 17. Триггеры вызова админов: слово в чате → уведомление админу
CREATE TABLE IF NOT EXISTS admin_triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    word TEXT NOT NULL UNIQUE,
    trigger_type TEXT NOT NULL DEFAULT 'call_admin'
        CHECK (trigger_type IN ('call_admin')),
    target_tg_id INTEGER NOT NULL,
    target_username TEXT,
    is_active BOOLEAN DEFAULT 1,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_admin_triggers_word ON admin_triggers(word);

-- Индекс idx_users_not_blocked создаётся в run_migrations ПОСЛЕ ALTER TABLE:
-- на старой БД колонки ещё нет, и CREATE INDEX в SCHEMA_SQL падает с
-- "no such column: is_bot_blocked" уже на executescript.

-- 13. RP-действия и отношения между участниками
CREATE TABLE IF NOT EXISTS rp_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER NOT NULL REFERENCES admins(id),
    target_id INTEGER NOT NULL REFERENCES admins(id),
    action TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    tg_message_id INTEGER,
    bond_id INTEGER REFERENCES bonds(id),
    status TEXT NOT NULL DEFAULT 'done' CHECK (status IN ('pending', 'done', 'declined')),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS bonds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_a INTEGER NOT NULL REFERENCES admins(id),
    user_b INTEGER NOT NULL REFERENCES admins(id),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'ended')),
    is_main BOOLEAN DEFAULT 0,
    request_chat_id INTEGER,
    request_message_id INTEGER,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    ended_at DATETIME
);
CREATE TABLE IF NOT EXISTS bond_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bond_id INTEGER NOT NULL REFERENCES bonds(id) ON DELETE CASCADE,
    actor_id INTEGER NOT NULL REFERENCES admins(id),
    event TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS marriages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_a INTEGER NOT NULL REFERENCES admins(id),
    user_b INTEGER NOT NULL REFERENCES admins(id),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'ended')),
    request_chat_id INTEGER,
    request_message_id INTEGER,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    ended_at DATETIME
);
CREATE INDEX IF NOT EXISTS idx_rp_actions_actor_date ON rp_actions(actor_id, created_at);
CREATE INDEX IF NOT EXISTS idx_rp_actions_target_date ON rp_actions(target_id, created_at);
CREATE INDEX IF NOT EXISTS idx_bonds_pair_status ON bonds(user_a, user_b, status);
CREATE INDEX IF NOT EXISTS idx_bond_events_bond_date ON bond_events(bond_id, created_at);

-- 12. Муты администраторов (история; активен: is_active=1 AND ends_at > now)
CREATE TABLE IF NOT EXISTS admin_mutes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
    issued_by_admin_id INTEGER REFERENCES admins(id),
    reason TEXT,
    started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    ends_at DATETIME NOT NULL,
    is_active BOOLEAN DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_mutes_admin_active ON admin_mutes(admin_id, is_active, ends_at);

-- 13. Аудит модерации (warn/mute/ban и снятия)
CREATE TABLE IF NOT EXISTS moderation_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_admin_id INTEGER REFERENCES admins(id),
    action TEXT NOT NULL,
    target_type TEXT NOT NULL CHECK (target_type IN ('admin', 'user')),
    target_admin_id INTEGER REFERENCES admins(id),
    target_tg_user_id INTEGER,
    reason TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_modlogs_created ON moderation_logs(created_at);

-- 17. Служебные флаги бота (ключ-значение). Не статистика: состояние/идемпотентность.
CREATE TABLE IF NOT EXISTS bot_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 18. Кулдаун уведомлений о технических работах (SOS) по каждому пользователю.
-- Хранится в SQLite, чтобы кулдаун переживал перезапуск бота.
CREATE TABLE IF NOT EXISTS sos_cooldowns (
    user_id INTEGER PRIMARY KEY,
    last_notify INTEGER NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_sos_cooldowns_last_notify ON sos_cooldowns(last_notify);

-- 19. Личный блокнот владельца (только ЛС, только owner). Содержимое
-- намеренно не пишется в логи, аудит и экспорты: это личные данные.
CREATE TABLE IF NOT EXISTS owner_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL,
    content TEXT,
    is_done BOOLEAN DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_owner_notes_owner ON owner_notes(owner_id, is_done, id DESC);
"""


def _resolve_db_path(db_path: str | Path | None) -> Path:
    path = Path(db_path or settings.database_path)
    if str(path) == ":memory:":
        return path
    if not path.is_absolute():
        path = BASE_DIR / path
    return path


async def init_db(db_path: str | Path | None = None) -> aiosqlite.Connection:
    """Открывает (один раз) соединение с файлом SQLite и возвращает его."""
    global _conn
    if _conn is not None:
        return _conn

    path = _resolve_db_path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)

    _conn = await aiosqlite.connect(path)
    _conn.row_factory = aiosqlite.Row
    await _conn.execute("PRAGMA journal_mode = WAL")
    await _conn.execute("PRAGMA busy_timeout = 5000")
    await _conn.execute("PRAGMA foreign_keys = ON")
    await _conn.commit()
    logger.info("SQLite подключена: %s", path)
    return _conn


async def close_db() -> None:
    """Закрывает соединение, если оно было открыто."""
    global _conn
    if _conn is not None:
        await _conn.close()
        _conn = None
        logger.info("Соединение SQLite закрыто")


def get_conn() -> aiosqlite.Connection:
    """Возвращает текущее соединение или падает, если init_db() не вызывался."""
    if _conn is None:
        raise RuntimeError("Соединение SQLite не инициализировано: вызовите init_db() сначала")
    return _conn


async def create_tables(conn: aiosqlite.Connection) -> None:
    """Создаёт таблицы, индексы и начальные категории (идемпотентно), затем миграции."""
    await conn.executescript(SCHEMA_SQL)
    await conn.commit()
    await run_migrations(conn)
    logger.info("Схема SQLite проверена/создана")


_ALLOWED_PRAGMA_TABLES = {
    "admins",
    "admin_activity_log",
    "admin_duty_states",
        "admin_hotkeys",
        "admin_mutes",
    "awards",
    "bond_events",
    "bonds",
    "callback_idempotency",
    "categories",
    "admin_categories",
    "duty_sessions",
    "group_message_mapping",
        "inactive_ticket_prompts",
        "messages",
        "rp_actions",
                "rest_registry",
                        "sos_cooldowns",
                        "summons",
        "summons_recipients",
        "tickets",
        "ticket_shadow_watchers",
                "users",
                                "warnings",
                                "user_warnings",
                                "whispers",
            }


async def _table_columns(conn: aiosqlite.Connection, table: str) -> set[str]:
    if table not in _ALLOWED_PRAGMA_TABLES:
        raise ValueError(f"Недопустимое имя таблицы для PRAGMA: {table!r}")
    cursor = await conn.execute(f"PRAGMA table_info({table})")
    rows = await cursor.fetchall()
    return {row[1] for row in rows}


async def _migrate_messages_media_types(conn: aiosqlite.Connection) -> None:
    """Дополняет CHECK messages.kind голосом и стикером, пересоздавая таблицу.

    Старые БД нельзя изменить через ALTER TABLE (CHECK не меняется), поэтому
    таблица пересоздаётся с сохранением всех колонок, данных и индексов.
    """
    cursor = await conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
    )
    row = await cursor.fetchone()
    if row is None:
        return
    old_sql = str(row[0] or "")
    target_check = (
        "CHECK (kind IN ('text', 'photo', 'video', 'document', "
        "'voice', 'sticker', 'animation', 'video_note'))"
    )
    if target_check in old_sql:
        return

    # Поддерживаем и старую схему (только базовые типы), и схему,
    # где уже добавлены voice/sticker, но ещё нет animation/video_note.
    new_sql, replacements = re.subn(
        r"CHECK \(kind IN \([^)]*\)\)",
        target_check,
        old_sql,
        count=1,
    )
    if replacements != 1:
        logger.warning(
            "SHADOW: пропуск расширения messages.kind, неожиданный schema: %s",
            old_sql[:300],
        )
        return

    cursor = await conn.execute(
        "SELECT sql FROM sqlite_master "
        "WHERE type = 'index' AND tbl_name = 'messages' AND sql IS NOT NULL"
    )
    index_sqls = [str(r[0]) for r in await cursor.fetchall()]

    cursor = await conn.execute("PRAGMA table_info(messages)")
    columns = [str(r[1]) for r in await cursor.fetchall()]
    quoted_columns = ", ".join('"' + c.replace('"', '""') + '"' for c in columns)

    await conn.execute("PRAGMA foreign_keys = OFF")
    try:
        await conn.execute("BEGIN")
        messages_new_sql = new_sql.replace(
            'CREATE TABLE "messages"', 'CREATE TABLE "messages_new"', 1
        )
        messages_new_sql = messages_new_sql.replace(
            "CREATE TABLE messages", "CREATE TABLE messages_new", 1
        )
        await conn.execute(messages_new_sql)
        await conn.execute(
            f"INSERT INTO messages_new ({quoted_columns}) "
            f"SELECT {quoted_columns} FROM messages"
        )
        await conn.execute("DROP TABLE messages")
        await conn.execute("ALTER TABLE messages_new RENAME TO messages")
        for index_sql in index_sqls:
            await conn.execute(index_sql)
        cursor = await conn.execute("SELECT MAX(id) FROM messages")
        row = await cursor.fetchone()
        max_id = int(row[0]) if row and row[0] is not None else 0
        await conn.execute(
            "INSERT OR REPLACE INTO sqlite_sequence(name, seq) VALUES ('messages', ?)",
            (max_id,),
        )
        await conn.execute("COMMIT")
        logger.info(
            "SHADOW: messages.kind расширен до voice/sticker/animation/video_note, сохранено сообщений: %s",
            max_id,
        )
    except Exception:
        try:
            await conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        await conn.execute("PRAGMA foreign_keys = ON")


async def _dedupe_display_tags(conn: aiosqlite.Connection) -> None:
    """Нормализует теги в БД (без '#') и устраняет дубли без учёта регистра."""
    cursor = await conn.execute("SELECT id, display_tag FROM admins ORDER BY id ASC")
    rows = await cursor.fetchall()
    used_keys: set[str] = set()
    updates: list[tuple[str, int]] = []
    for admin_id, raw_tag in rows:
        normalized = str(raw_tag or "").strip().lstrip("#") or f"admin_{admin_id}"[:30]
        key = normalized.casefold()
        if key not in used_keys:
            used_keys.add(key)
            if normalized != raw_tag:
                updates.append((normalized, admin_id))
            continue
        counter = 1
        while True:
            suffix = f"_{admin_id}" if counter == 1 else f"_{admin_id}_{counter}"
            base = normalized[: 30 - len(suffix)].rstrip("._-") or "admin"
            candidate = base + suffix
            if candidate.casefold() not in used_keys:
                break
            counter += 1
        used_keys.add(candidate.casefold())
        updates.append((candidate, admin_id))
    for candidate, admin_id in updates:
        await conn.execute(
            "UPDATE admins SET display_tag = ? WHERE id = ?", (candidate, admin_id)
        )
    if updates:
        await conn.commit()


async def _ensure_tickets_archive_table(conn: aiosqlite.Connection) -> None:
    """Создаёт tickets_archive с колонками фактической tickets (+archived_at).

    Структура берётся из PRAGMA table_info(tickets) на момент миграции: без
    NOT NULL/UNIQUE/FK (архив — снапшот, не должен падать из-за удалённых
    связанных строк), с PRIMARY KEY на исходном id.
    """
    cursor = await conn.execute("PRAGMA table_info(tickets)")
    rows = await cursor.fetchall()
    if not rows:
        return
    pk_columns = [row for row in rows if row[5]]
    definitions: list[str] = []
    for row in rows:
        column_name = str(row[1])
        column_type = str(row[2] or "TEXT")
        definition = f'"{column_name}" {column_type}'
        if len(pk_columns) == 1 and row[5]:
            definition += " PRIMARY KEY"
        definitions.append(definition)
    definitions.append("archived_at DATETIME DEFAULT CURRENT_TIMESTAMP")
    await conn.execute(
        f"CREATE TABLE IF NOT EXISTS tickets_archive ({', '.join(definitions)})"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tickets_archive_archived_at "
        "ON tickets_archive(archived_at)"
    )


async def _migrate_rest_registry(conn: aiosqlite.Connection) -> None:
    """Аддитивно создаёт rest_registry и добивает недостающие колонки.

    CREATE TABLE IF NOT EXISTS не меняет существующую таблицу, поэтому
    недостающие колонки достраиваются ALTER TABLE, а уникальный индекс
    активной записи создаётся после приведения схемы к целевому виду.
    """
    columns = await _table_columns(conn, "rest_registry")
    if not columns:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rest_registry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                admin_name TEXT NOT NULL,
                reason TEXT NOT NULL,
                return_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                notified INTEGER NOT NULL DEFAULT 0,
                notified_at INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT
            )
            """
        )
        columns = await _table_columns(conn, "rest_registry")
    additions = {
        "admin_id": "INTEGER NOT NULL DEFAULT 0",
        "admin_name": "TEXT NOT NULL DEFAULT ''",
        "reason": "TEXT NOT NULL DEFAULT ''",
        "return_at": "INTEGER NOT NULL DEFAULT 0",
        "created_at": "INTEGER NOT NULL DEFAULT 0",
        "notified": "INTEGER NOT NULL DEFAULT 0",
        "notified_at": "INTEGER",
        "attempts": "INTEGER NOT NULL DEFAULT 0",
        "last_error": "TEXT",
    }
    for name, ddl in additions.items():
        if name not in columns:
            await conn.execute(f"ALTER TABLE rest_registry ADD COLUMN {name} {ddl}")
    try:
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_rest_active "
            "ON rest_registry(admin_id) WHERE notified = 0"
        )
    except sqlite3.IntegrityError:
        logger.warning(
            "Не удалось создать idx_rest_active: в rest_registry есть дубли активных записей"
        )
    await conn.commit()


async def _migrate_shadow_watchers(conn: aiosqlite.Connection) -> None:
    """Аддитивно создаёт ticket_shadow_watchers и добивает недостающие колонки."""
    columns = await _table_columns(conn, "ticket_shadow_watchers")
    if not columns:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ticket_shadow_watchers (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id     INTEGER NOT NULL,
                watcher_tg_id INTEGER NOT NULL,
                created_at    INTEGER NOT NULL,
                UNIQUE(ticket_id, watcher_tg_id),
                FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
            )
            """
        )
        columns = await _table_columns(conn, "ticket_shadow_watchers")
    additions = {
        "ticket_id": "INTEGER NOT NULL DEFAULT 0",
        "watcher_tg_id": "INTEGER NOT NULL DEFAULT 0",
        "created_at": "INTEGER NOT NULL DEFAULT 0",
    }
    for name, ddl in additions.items():
        if name not in columns:
            await conn.execute(f"ALTER TABLE ticket_shadow_watchers ADD COLUMN {name} {ddl}")
    # Устраняем возможные дубли до создания уникального индекса; старые
    # подписки не теряются, сохраняется самая старая запись по каждой паре.
    await conn.execute(
        """
        DELETE FROM ticket_shadow_watchers
        WHERE id NOT IN (
            SELECT MIN(id) FROM ticket_shadow_watchers
            GROUP BY ticket_id, watcher_tg_id
        )
        """
    )
    try:
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_shadow_watcher_unique "
            "ON ticket_shadow_watchers(ticket_id, watcher_tg_id)"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_shadow_ticket "
            "ON ticket_shadow_watchers(ticket_id)"
        )
    except sqlite3.IntegrityError:
        logger.warning(
            "Не удалось создать индексы ticket_shadow_watchers: "
            "возможны дубли или конфликт ограничений"
        )
    await conn.commit()


async def _migrate_duty_states(conn: aiosqlite.Connection) -> None:
    """Добавляет started_at в admin_duty_states для старых БД.

    CREATE TABLE IF NOT EXISTS не меняет существующую таблицу, поэтому
    колонку достраиваем ALTER TABLE. started_at нужен для длительности
    смены и для «кто на смене» (явная смена, а не дефолтная доступность).
    """
    columns = await _table_columns(conn, "admin_duty_states")
    if "started_at" not in columns:
        await conn.execute("ALTER TABLE admin_duty_states ADD COLUMN started_at DATETIME")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_duty_states_updated ON admin_duty_states(updated_at)"
    )
    await conn.commit()


async def _migrate_admin_tags(conn: aiosqlite.Connection) -> None:
    """Добавляет admin_tag / is_on_shift / shift_end_time в admins.

    Тег уникален без учёта регистра (частичный индекс: NULL-ы не конфликтуют,
    чтобы у админов без публичного тега не было ограничений).
    """
    columns = await _table_columns(conn, "admins")
    additions = {
        "admin_tag": "TEXT",
        "is_on_shift": "BOOLEAN NOT NULL DEFAULT 0",
        "shift_end_time": "DATETIME",
    }
    for name, ddl in additions.items():
        if name not in columns:
            await conn.execute(f"ALTER TABLE admins ADD COLUMN {name} {ddl}")
    try:
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_admins_admin_tag "
            "ON admins(admin_tag COLLATE NOCASE) WHERE admin_tag IS NOT NULL"
        )
    except sqlite3.IntegrityError:
        logger.warning(
            "Не удалось создать уникальный индекс admin_tag: возможны дубли значений"
        )
    await conn.commit()


async def run_migrations(conn: aiosqlite.Connection) -> None:
    """Аддитивные миграции существующей БД без пересоздания таблиц.

    - admins.is_active / categories.is_active (мягкая деактивация)
    - admins.is_trainee / admins.approved_count (режим обучения)
    - admins.dnd_until / admins.is_dnd_active (режим «Не беспокоить»)
    - messages.sender_tag_snapshot (исторический тег отправителя)
    - расширение messages.kind до voice/sticker/animation/video_note
      пересозданием таблицы с сохранением данных, индексов и последовательности id
    - уникальный индекс на display_tag после безопасной дедупликации
    Старые сообщения не переписываются, кроме одноразового заполнения снимка
    текущим тегом до дедупликации.
    """
    await _migrate_rest_registry(conn)
    await _migrate_shadow_watchers(conn)
    await _migrate_duty_states(conn)
    await _migrate_admin_tags(conn)
    if "is_active" not in await _table_columns(conn, "admins"):
        await conn.execute("ALTER TABLE admins ADD COLUMN is_active BOOLEAN DEFAULT 1")
    if "is_active" not in await _table_columns(conn, "categories"):
        await conn.execute("ALTER TABLE categories ADD COLUMN is_active BOOLEAN DEFAULT 1")
    if "sender_tag_snapshot" not in await _table_columns(conn, "messages"):
        await conn.execute("ALTER TABLE messages ADD COLUMN sender_tag_snapshot TEXT")
    await _migrate_messages_media_types(conn)
    if "telegram_username" not in await _table_columns(conn, "admins"):
        await conn.execute("ALTER TABLE admins ADD COLUMN telegram_username TEXT")
    if "inactive_count" not in await _table_columns(conn, "admins"):
        await conn.execute("ALTER TABLE admins ADD COLUMN inactive_count INTEGER DEFAULT 0")
    admin_columns = await _table_columns(conn, "admins")
    if "is_trainee" not in admin_columns:
        await conn.execute("ALTER TABLE admins ADD COLUMN is_trainee BOOLEAN DEFAULT 0")
    if "approved_count" not in admin_columns:
        await conn.execute("ALTER TABLE admins ADD COLUMN approved_count INTEGER DEFAULT 0")
    if "created_at" not in await _table_columns(conn, "admins"):
        await conn.execute("ALTER TABLE admins ADD COLUMN created_at DATETIME")
    admin_columns = await _table_columns(conn, "admins")
    if "dnd_until" not in admin_columns:
        await conn.execute("ALTER TABLE admins ADD COLUMN dnd_until DATETIME")
    if "is_dnd_active" not in admin_columns:
        await conn.execute("ALTER TABLE admins ADD COLUMN is_dnd_active BOOLEAN DEFAULT 0")
    if "work_schedule" not in admin_columns:
        await conn.execute("ALTER TABLE admins ADD COLUMN work_schedule TEXT")
    # Модерация: срок варна, причина закрытия тикета при бане.
    user_warnings_columns = await _table_columns(conn, "user_warnings")
    if "expires_at" not in user_warnings_columns:
        await conn.execute("ALTER TABLE user_warnings ADD COLUMN expires_at INTEGER")
    users_columns = await _table_columns(conn, "users")
    if users_columns and "ban_expires_at" not in users_columns:
        await conn.execute("ALTER TABLE users ADD COLUMN ban_expires_at DATETIME")
    if users_columns and "first_name" not in users_columns:
        await conn.execute("ALTER TABLE users ADD COLUMN first_name TEXT")
    if users_columns and "last_name" not in users_columns:
        await conn.execute("ALTER TABLE users ADD COLUMN last_name TEXT")
    tickets_columns = await _table_columns(conn, "tickets")
    if tickets_columns and "closed_reason" not in tickets_columns:
        await conn.execute("ALTER TABLE tickets ADD COLUMN closed_reason TEXT")
    if tickets_columns and "inactive_prompt_sent_at" not in tickets_columns:
        await conn.execute("ALTER TABLE tickets ADD COLUMN inactive_prompt_sent_at INTEGER")
    if tickets_columns and "inactive_snoozed_until" not in tickets_columns:
        await conn.execute("ALTER TABLE tickets ADD COLUMN inactive_snoozed_until INTEGER")
    if tickets_columns and "priority" not in tickets_columns:
        await conn.execute("ALTER TABLE tickets ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
    if tickets_columns:
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tickets_priority_escalation "
            "ON tickets(priority, status, assigned_admin_id, created_at)"
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ticket_priority_pings (
                ticket_id INTEGER PRIMARY KEY REFERENCES tickets(id) ON DELETE CASCADE,
                last_ping_at DATETIME,
                ping_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS inactive_ticket_prompts (
            ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (ticket_id, chat_id)
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_inactive_prompts_ticket "
        "ON inactive_ticket_prompts(ticket_id)"
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_mutes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
            issued_by_admin_id INTEGER REFERENCES admins(id),
            reason TEXT,
            started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            ends_at DATETIME NOT NULL,
            is_active BOOLEAN DEFAULT 1
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mutes_admin_active ON admin_mutes(admin_id, is_active, ends_at)"
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS moderation_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_admin_id INTEGER REFERENCES admins(id),
            action TEXT NOT NULL,
            target_type TEXT NOT NULL CHECK (target_type IN ('admin', 'user')),
            target_admin_id INTEGER REFERENCES admins(id),
            target_tg_user_id INTEGER,
            reason TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_modlogs_created ON moderation_logs(created_at)"
    )
    await conn.commit()
    await conn.execute(
        "UPDATE admins SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL"
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL REFERENCES admins(id),
            action_type TEXT NOT NULL CHECK (action_type IN ('take_ticket', 'reply', 'close', 'change_tag', 'other')),
            ticket_id INTEGER REFERENCES tickets(id),
            message_id INTEGER,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_activity_admin_date ON admin_activity_log(admin_id, created_at)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_activity_type_date ON admin_activity_log(action_type, created_at)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_activity_created_at ON admin_activity_log(created_at)"
    )
    message_columns = await _table_columns(conn, "messages")
    if {"sender_admin_id", "created_at"}.issubset(message_columns):
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_sender_date ON messages(sender_admin_id, created_at)"
        )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_duty_states (
            admin_id INTEGER PRIMARY KEY REFERENCES admins(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'available' CHECK (status IN ('available', 'busy', 'off_duty', 'do_not_disturb')),
            available_until DATETIME,
            started_at DATETIME,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS summons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
            category_id INTEGER REFERENCES categories(id),
            initiated_by_admin_id INTEGER NOT NULL REFERENCES admins(id),
            reason TEXT,
            priority TEXT NOT NULL DEFAULT 'high',
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'claimed', 'expired', 'cancelled')),
            claimed_by_admin_id INTEGER REFERENCES admins(id),
            claimed_at DATETIME,
            expires_at DATETIME NOT NULL,
            escalated_at DATETIME,
            escalation_level INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS summons_recipients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            summons_id INTEGER NOT NULL REFERENCES summons(id) ON DELETE CASCADE,
            admin_id INTEGER NOT NULL REFERENCES admins(id),
            status TEXT NOT NULL DEFAULT 'sent' CHECK (status IN ('sent', 'accepted', 'declined', 'failed', 'expired')),
            tg_chat_id INTEGER NOT NULL,
            tg_message_id INTEGER,
            notified_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            responded_at DATETIME,
            UNIQUE(summons_id, admin_id)
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS duty_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL REFERENCES admins(id),
            ticket_id INTEGER REFERENCES tickets(id),
            summons_id INTEGER REFERENCES summons(id),
            started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            ended_at DATETIME,
            end_reason TEXT
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_summons_status_expires ON summons(status, expires_at)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_summons_recipients_status ON summons_recipients(summons_id, status)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_admin_duty_states_status ON admin_duty_states(status)"
    )
    callback_columns = await _table_columns(conn, "callback_idempotency")
    if callback_columns:
        if "ticket_id" not in callback_columns:
            await conn.execute("ALTER TABLE callback_idempotency ADD COLUMN ticket_id INTEGER")
        if "action" not in callback_columns:
            await conn.execute("ALTER TABLE callback_idempotency ADD COLUMN action TEXT")
        if "admin_id" not in callback_columns:
            await conn.execute("ALTER TABLE callback_idempotency ADD COLUMN admin_id INTEGER")
    user_columns = await _table_columns(conn, "users")
    if user_columns:
        if "username" not in user_columns:
            await conn.execute("ALTER TABLE users ADD COLUMN username TEXT")
        if "language" not in user_columns:
            await conn.execute("ALTER TABLE users ADD COLUMN language TEXT DEFAULT 'ru'")
        if "is_bot_blocked" not in user_columns:
            await conn.execute("ALTER TABLE users ADD COLUMN is_bot_blocked BOOLEAN DEFAULT 0")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_not_blocked ON users(is_bot_blocked)"
        )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS broadcast_campaigns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL REFERENCES admins(id),
            total_targets INTEGER DEFAULT 0,
            sent_count INTEGER DEFAULT 0,
            blocked_count INTEGER DEFAULT 0,
            error_count INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'completed', 'stopped')),
            is_silent BOOLEAN DEFAULT 0,
            message_payload TEXT,
            stats_image_file_id TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            finished_at DATETIME
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS broadcast_recipients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            broadcast_id INTEGER NOT NULL REFERENCES broadcast_campaigns(id),
            recipient_tg_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'sending', 'sent', 'failed', 'blocked', 'skipped', 'retry_scheduled')),
            attempts INTEGER DEFAULT 0,
            tg_message_id INTEGER,
            last_error TEXT,
            retry_after_at DATETIME,
            started_at DATETIME,
            sent_at DATETIME,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (broadcast_id, recipient_tg_id)
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_broadcast_recipients_broadcast_status "
        "ON broadcast_recipients(broadcast_id, status)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_broadcast_recipients_due "
        "ON broadcast_recipients(status, retry_after_at)"
    )
    await _ensure_tickets_archive_table(conn)
    # 2f. «Шепоты» с TTL: аддитивная колонка для существующих записей.
    # CREATE TABLE IF NOT EXISTS в SCHEMA_SQL не меняет живую таблицу.
    whisper_columns = await _table_columns(conn, "whispers")
    if whisper_columns and "expires_at" not in whisper_columns:
        await conn.execute("ALTER TABLE whispers ADD COLUMN expires_at REAL")
    if whisper_columns:
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_whispers_expires ON whispers(expires_at)"
        )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mention_triggers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag TEXT NOT NULL UNIQUE,
            admin_internal_id INTEGER NOT NULL REFERENCES admins(id) ON DELETE CASCADE,
            is_active BOOLEAN DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mention_triggers_tag ON mention_triggers(tag)"
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_triggers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            word TEXT NOT NULL UNIQUE,
            trigger_type TEXT NOT NULL DEFAULT 'call_admin'
                CHECK (trigger_type IN ('call_admin')),
            target_tg_id INTEGER NOT NULL,
            target_username TEXT,
            is_active BOOLEAN DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_admin_triggers_word ON admin_triggers(word)"
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bonds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_a INTEGER NOT NULL REFERENCES admins(id),
            user_b INTEGER NOT NULL REFERENCES admins(id),
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'ended')),
            is_main BOOLEAN DEFAULT 0,
            request_chat_id INTEGER,
            request_message_id INTEGER,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            ended_at DATETIME
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rp_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id INTEGER NOT NULL REFERENCES admins(id),
            target_id INTEGER NOT NULL REFERENCES admins(id),
            action TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            tg_message_id INTEGER,
            bond_id INTEGER REFERENCES bonds(id),
            status TEXT NOT NULL DEFAULT 'done' CHECK (status IN ('pending', 'done', 'declined')),
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bond_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bond_id INTEGER NOT NULL REFERENCES bonds(id) ON DELETE CASCADE,
            actor_id INTEGER NOT NULL REFERENCES admins(id),
            event TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS marriages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_a INTEGER NOT NULL REFERENCES admins(id),
            user_b INTEGER NOT NULL REFERENCES admins(id),
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'ended')),
            request_chat_id INTEGER,
            request_message_id INTEGER,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            ended_at DATETIME
        )
        """
    )
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_rp_actions_actor_date ON rp_actions(actor_id, created_at)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_rp_actions_target_date ON rp_actions(target_id, created_at)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_bonds_pair_status ON bonds(user_a, user_b, status)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_bond_events_bond_date ON bond_events(bond_id, created_at)")
    await conn.commit()
    await conn.execute(
        """
        UPDATE messages
        SET sender_tag_snapshot = (
            SELECT display_tag FROM admins WHERE admins.id = messages.sender_admin_id
        )
        WHERE sender_type = 'admin' AND sender_tag_snapshot IS NULL
        """
    )
    await conn.commit()

    await _dedupe_display_tags(conn)
    await conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_admins_display_tag_unique ON admins(display_tag)"
    )
    await conn.commit()


async def seed_default_data(conn: aiosqlite.Connection) -> list[int]:
    """Автоматически создаёт владельцев из OWNER_IDS и привязывает их ко всем категориям.

    Операция идемпотентна: при перезапуске записи не дублируются.
    """
    cursor = await conn.execute("SELECT display_tag FROM admins")
    used_tag_keys: set[str] = {
        str(row[0]).strip().lstrip("#").casefold() for row in await cursor.fetchall()
    }

    for tg_user_id in settings.owner_ids:
        cursor = await conn.execute(
            "SELECT id, display_tag FROM admins WHERE tg_user_id = ?", (tg_user_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            candidate = "Владелец"
            if candidate.casefold() in used_tag_keys:
                candidate = f"Владелец_{tg_user_id}"[:30]
            counter = 2
            while candidate.casefold() in used_tag_keys:
                suffix = f"_{tg_user_id}_{counter}"
                candidate = ("Владелец" + suffix)[:30]
                counter += 1
            await conn.execute(
                """
                INSERT INTO admins (tg_user_id, display_tag, role, is_on_vacation, is_active, created_at)
                VALUES (?, ?, 'owner', 0, 1, CURRENT_TIMESTAMP)
                """,
                (tg_user_id, candidate),
            )
            used_tag_keys.add(candidate.casefold())
            cursor = await conn.execute(
                "SELECT id FROM admins WHERE tg_user_id = ?", (tg_user_id,)
            )
            row = await cursor.fetchone()

        await conn.execute(
            "UPDATE admins SET role = 'owner', is_on_vacation = 0, is_active = 1 WHERE tg_user_id = ?",
            (tg_user_id,),
        )
        if row is not None:
            await conn.execute(
                """
                INSERT OR IGNORE INTO admin_categories (admin_id, category_id)
                SELECT ?, id FROM categories
                """,
                (row[0],),
            )
    await conn.commit()
    logger.info("Initialized owner(s): %s", settings.owner_ids)
    return list(settings.owner_ids)