"""Публичные триггеры-упоминания в админской группе.

Любой участник группы пишет слово-тег (без #) — бот публично отвечает в группе
и шлёт личное уведомление целевому админу. Кулдаун 60 с на админа (in-memory,
сбрасывается при рестарте). Статусы админов (duty/AFK) не учитываются.
Обработка — outer middleware диспетчера: сообщение после уведомлений уходит
в обычную логику хендлеров, ничего не перехватывает.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from aiogram import BaseMiddleware, Bot
from aiogram.types import Message

import repositories as repo
from config import settings
from database import get_conn
from middleware import HasReplyTo, IsAdminCommandAllowed
from utils import _field

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 60.0

GROUP_CMD_FORBIDDEN_TEXT = "⛔️ У вас нет права использовать команды в этой группе."

# lower(tag) -> [(admin_internal_id, admin_tg_id, original_tag), ...]
_trigger_cache: dict[str, list[tuple[int, int, str]]] = {}
_cache_loaded = False
_cache_lock = asyncio.Lock()
_last_mention_at: dict[int, float] = {}


async def refresh_trigger_cache(conn: Any = None) -> int:
    """Перечитывает активные триггеры из БД в память. Возвращает число тегов."""
    if conn is None:
        conn = get_conn()
    rows = await repo.list_active_mention_triggers(conn)
    new_cache: dict[str, list[tuple[int, int, str]]] = {}
    for row in rows:
        tag = str(_field(row, "tag"))
        entry = (
            int(_field(row, "admin_internal_id")),
            int(_field(row, "tg_user_id")),
            tag,
        )
        new_cache.setdefault(tag.lower(), []).append(entry)
    async with _cache_lock:
        global _trigger_cache, _cache_loaded
        _trigger_cache = new_cache
        _cache_loaded = True
    return sum(len(entries) for entries in new_cache.values())


def find_trigger_matches(
    text: str, cache: dict[str, list[tuple[int, int, str]]] | None = None
) -> list[dict[str, Any]]:
    """Совпадения триггеров по границам слов (регистронезависимо, кириллица тоже)."""
    source = _trigger_cache if cache is None else cache
    matches: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for lower_tag, entries in source.items():
        if not entries:
            continue
        pattern = re.compile(rf"\b{re.escape(entries[0][2])}\b", re.IGNORECASE)
        if not pattern.search(text):
            continue
        for admin_internal_id, admin_tg_id, original_tag in entries:
            key = (admin_internal_id, lower_tag)
            if key in seen:
                continue
            seen.add(key)
            matches.append(
                {
                    "tag": original_tag,
                    "admin_internal_id": admin_internal_id,
                    "admin_tg_id": admin_tg_id,
                }
            )
    return matches


def _cooldown_acquire(
    admin_internal_id: int,
    store: dict[int, float] | None = None,
    *,
    now: float | None = None,
) -> bool:
    """True и фиксирует время, если кулдаун админа прошёл; иначе False."""
    target_store = _last_mention_at if store is None else store
    moment = time.monotonic() if now is None else float(now)
    last = target_store.get(int(admin_internal_id))
    if last is not None and moment - last < COOLDOWN_SECONDS:
        return False
    target_store[int(admin_internal_id)] = moment
    return True


def group_message_link(chat_id: int, message_id: int) -> str:
    """Ссылка на сообщение группы: https://t.me/c/<internal_id>/<message_id>."""
    raw = str(int(chat_id))
    internal = raw[4:] if raw.startswith("-100") else raw.lstrip("-")
    return f"https://t.me/c/{internal}/{int(message_id)}"


async def process_message_triggers(
    message: Message,
    bot: Bot,
    *,
    cache: dict[str, list[tuple[int, int, str]]] | None = None,
    mention_store: dict[int, float] | None = None,
) -> list[int]:
    """Публично отвечает и уведомляет админов в ЛС. Возвращает notified admin_internal_id."""
    if message.chat is None or int(message.chat.id) != int(settings.admin_group_id):
        return []
    text = str(getattr(message, "text", None) or getattr(message, "caption", None) or "")
    if not text:
        return []

    if cache is None and not _cache_loaded:
        try:
            await refresh_trigger_cache()
        except Exception:
            logger.warning("[TRIGGERS] cache load failed", exc_info=True)
            return []

    matches = find_trigger_matches(text, cache)
    if not matches:
        return []

    author = "участник группы"
    if message.from_user is not None:
        author = message.from_user.full_name or message.from_user.username or author
    excerpt = text[:150]
    link = group_message_link(int(message.chat.id), int(message.message_id))

    notified: list[int] = []
    for match in matches:
        if not _cooldown_acquire(match["admin_internal_id"], mention_store):
            continue
        try:
            await message.reply(f"⚡️ {match['tag']} был упомянут.")
        except Exception:
            logger.warning("[TRIGGERS] public reply failed", exc_info=True)
        try:
            await bot.send_message(
                int(match["admin_tg_id"]),
                "🔔 Вас позвали в группе поддержки!\n\n"
                f"Автор: {author}\n"
                f'Сообщение: "{excerpt}"\n\n'
                f"Перейти к сообщению: {link}",
            )
        except Exception:
            logger.warning("[TRIGGERS] DM notify failed", exc_info=True)
            continue
        notified.append(int(match["admin_internal_id"]))
    return notified


class TriggerMentionMiddleware(BaseMiddleware):
    """Outer middleware: триггеры, затем политика админ-группы, затем основная логика.

    Политика: в админской группе обычные сообщения (не команды, не ответы на
    карточки тикетов) не доходят до хендлеров вообще — тикетов из группы
    создать нельзя. Команды пропускаются только админам; остальным — «нет прав».
    Ответы админов на карточки тикетов пропускаются: их обрабатывает
    admin_group_reply. Сообщения вне админ-группы не меняются.
    """

    async def __call__(self, handler: Any, event: Any, data: dict[str, Any]) -> Any:
        bot = data.get("bot")
        if isinstance(event, Message) and bot is not None:
            try:
                await process_message_triggers(event, bot)
            except Exception:
                logger.warning("[TRIGGERS] middleware processing failed", exc_info=True)
            if not await _admin_group_policy(event):
                return None  # сообщение сознательно отбрасывается
        return await handler(event, data)


async def _admin_group_policy(event: Message) -> bool:
    """True — сообщение можно отдавать хендлерам; False — отбросить в тишину."""
    chat = event.chat
    if chat is None or int(chat.id) != int(settings.admin_group_id):
        return True
    text = str(event.text or "")
    if not text.startswith("/"):
        # Только ответы на карточки тикетов (ответы админов пользователям).
        return event.reply_to_message is not None
    if event.from_user is not None and int(event.from_user.id) in settings.owner_ids:
        return True
    try:
        is_admin = bool(await IsAdminCommandAllowed()(event))
    except Exception:
        logger.warning("[GROUP] admin check failed", exc_info=True)
        is_admin = False
    if not is_admin:
        # Неадмин пишет команду в группе: мягкий отказ, тикет/меню не создаём.
        try:
            await event.answer(GROUP_CMD_FORBIDDEN_TEXT)
        except Exception:
            logger.warning("[GROUP] cannot refuse command", exc_info=True)
        return False
    return True
