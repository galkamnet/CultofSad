"""Уведомления админов об упоминаниях по внутренним тегам в тикетах.

Триггер: пользователь отправляет сообщение в активный тикет (ЛС боту), и в
тексте/подписи есть тег вида ``#ник``, который есть в таблице ``admins``.
Бот шлёт админу ЛС с ID тикета, именем автора и обрезанной цитатой + прямую
ссылку на сообщение в админ-группе, куда содержимое переслано.

Правила:
* ``@username`` не используется вообще — только тег ``#...``.
* Владельца (``admins.role = 'owner'`` или ``settings.owner_ids``) не уведомляем.
* Неизвестный тег молча игнорируется, пользователю ничего не отвечаем.
* Кулдаун 60 с на пару (тикет, админ). In-memory, сбрасывается при рестарте;
  новых таблиц не создаём.
* Отправка — фоновая задача: обработчик тикета не ждёт Telegram API.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time

import aiosqlite
from aiogram import Bot

import repositories as repo
from config import settings
from database import get_conn
from models import normalize_tag_key
from trigger_handlers import group_message_link

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 60.0
QUOTE_LIMIT = 100

# #ник: начинается с буквы/цифры/подчёркивания, внутри допустимы . и -,
# максимум 30 символов (как DISPLAY_TAG_PATTERN). Не матчим # внутри слова
# и обрезаем хвостовые ./- (они обычно пунктуация фразы).
_TAG_RE = re.compile(
    r"(?<![\w#])#([A-Za-zА-Яа-яЁё0-9_][A-Za-zА-Яа-яЁё0-9_.-]{0,29})"
)

# (ticket_id, admin_tg_id) -> time.monotonic() последней отправки
_cooldowns: dict[tuple[int, int], float] = {}
_cooldown_lock = asyncio.Lock()
_tasks: set[asyncio.Task[int]] = set()


def extract_admin_tags(text: str | None) -> list[str]:
    """Уникальные теги из текста без '#' в порядке появления (регистр не важен)."""
    if not text:
        return []
    seen: set[str] = set()
    tags: list[str] = []
    for raw in _TAG_RE.findall(text):
        tag = raw.rstrip(".-")
        if not tag:
            continue
        key = normalize_tag_key(tag)
        if key in seen:
            continue
        seen.add(key)
        tags.append(tag)
    return tags


def build_mention_notification(
    *,
    ticket_id: int,
    user_first_name: str,
    text: str,
    link: str,
) -> str:
    """Готовый HTML-текст уведомления. Цитата обрезается до 100 символов."""
    quote = text[:QUOTE_LIMIT]
    if len(text) > QUOTE_LIMIT:
        quote += "..."
    return (
        f"🔔 Упоминание в тикете #{int(ticket_id)}\n"
        f"👤 От: {html.escape(user_first_name or 'Пользователь')}\n"
        f"💬 «{html.escape(quote)}»\n\n"
        f"[🔗 Перейти к сообщению]({link})"
    )


def _prune_cooldowns(now: float) -> None:
    """Убирает просроченные записи, только если словарь разрастётся."""
    if len(_cooldowns) <= 512:
        return
    cutoff = now - COOLDOWN_SECONDS
    for key, last in list(_cooldowns.items()):
        if last < cutoff:
            del _cooldowns[key]


async def notify_mentions(
    *,
    bot: Bot,
    ticket_id: int,
    group_chat_id: int,
    group_message_id: int,
    text: str | None,
    user_first_name: str,
) -> int:
    """Отправляет уведомления по всем тегам из текста. Возвращает число отправок.

    Вызов идемпотентен по кулдауну: повторный вызов для того же тикета и админа
    в течение 60 секунд ничего не отправит.
    """
    tags = extract_admin_tags(text)
    if not tags:
        return 0

    conn = get_conn()
    try:
        admins: list[aiosqlite.Row] = []
        seen_tg_ids: set[int] = set()
        for tag in tags:
            row = await repo.get_admin_by_display_tag(conn, tag)
            if row is None:
                # Неизвестный тег: тишина, без ответа пользователю.
                continue
            tg_id = int(row["tg_user_id"])
            if tg_id in seen_tg_ids:
                continue
            seen_tg_ids.add(tg_id)
            admins.append(row)
    except Exception:
        logger.exception("Не удалось найти админов по тегам ticket=%s", ticket_id)
        return 0

    owner_ids = {int(value) for value in (settings.owner_ids or [])}
    recipients: list[aiosqlite.Row] = []
    for row in admins:
        tg_id = int(row["tg_user_id"])
        if tg_id in owner_ids or str(row["role"]) == "owner":
            continue  # владельцу уведомлений не отправляем
        recipients.append(row)

    if not recipients:
        return 0

    link = group_message_link(group_chat_id, group_message_id)
    now = time.monotonic()
    async with _cooldown_lock:
        fresh: list[aiosqlite.Row] = []
        for row in recipients:
            key = (int(ticket_id), int(row["tg_user_id"]))
            last = _cooldowns.get(key)
            if last is not None and now - last < COOLDOWN_SECONDS:
                continue
            _cooldowns[key] = now
            fresh.append(row)
        _prune_cooldowns(now)

    sent = 0
    for row in fresh:
        message = build_mention_notification(
            ticket_id=ticket_id,
            user_first_name=user_first_name,
            text=text or "",
            link=link,
        )
        try:
            await bot.send_message(
                chat_id=int(row["tg_user_id"]),
                text=message,
                parse_mode="HTML",
            )
            sent += 1
        except Exception:
            logger.warning(
                "Не удалось отправить уведомление об упоминании "
                "admin=%s ticket=%s",
                int(row["tg_user_id"]),
                ticket_id,
                exc_info=True,
            )
    return sent


def _consume_task(task: asyncio.Task[int]) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("Уведомление об упоминании завершилось ошибкой", exc_info=exc)


def schedule_mention_notifications(
    *,
    bot: Bot,
    ticket_id: int,
    group_chat_id: int,
    group_message_id: int,
    text: str | None,
    user_first_name: str,
) -> None:
    """Ставит отправку в фон: обработчик тикета не блокируется сетью."""
    if not text or not extract_admin_tags(text):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("Нет running event loop, уведомление об упоминании пропущено")
        return
    task = loop.create_task(
        notify_mentions(
            bot=bot,
            ticket_id=int(ticket_id),
            group_chat_id=int(group_chat_id),
            group_message_id=int(group_message_id),
            text=text,
            user_first_name=user_first_name,
        ),
        name=f"mention-notify:{int(ticket_id)}",
    )
    _tasks.add(task)
    task.add_done_callback(_consume_task)


async def flush_notification_tasks() -> None:
    """Дожидается отложенных уведомлений (полезно в тестах и на shutdown)."""
    pending = list(_tasks)
    if not pending:
        return
    await asyncio.gather(*pending, return_exceptions=True)