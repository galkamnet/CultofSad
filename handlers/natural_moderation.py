"""Реплей-модерация естественным языком и текстовая статистика по периодам.

Новый модуль: owner_handlers.py не трогается. Модерационные действия
вызывают существующие _cmd_mute/_cmd_ban/_cmd_warn из
handlers.moderation_commands — там же права, публичный ответ и запись в БД,
здесь только распознают реплей и передают параметры (без дублирования логики).

Правила:
- срабатывает только на ответ (reply) в группе/супергруппе;
- ключевое слово (мут/бан/варн) ищется как отдельное слово, может быть не
  первым; всё после него — параметры (срок + причина);
- для мута срок по умолчанию 24ч, для бана/варна срок игнорируется;
- стажёр получает «⛔️ Нет прав», обычный админ/owner/co_owner выполняет,
  обычный пользователь молчит;
- команды со слэшем (/mute, /ban, /warn) не перехватываются.

Статистика: команда «статистика [период]» в группе, только текст (без кнопок).
Периоды: день (24ч), неделя (7д), месяц (30д); без периода — день.
Права те же: owner/co_owner выполняют, обычному админу — заглушка.
Данные — repositories.get_period_statistics, новых таблиц нет. FSM не используется.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Router
from aiogram.types import CallbackQuery, Message

import repositories as repo
from database import get_conn
from middleware import HasReplyTo, HasModerationRights, LacksModerationRights
from owner_handlers import IsOwnerFilter

from .moderation_commands import (
    NO_RIGHTS_TEXT,
    IsGroupChat,
    IsOrdinaryAdmin,
    _cmd_ban,
    _cmd_mute,
    _cmd_warn,
)

logger = logging.getLogger(__name__)

router = Router(name="natural_moderation")

STATS_DENIED_TEXT = "📊 Статистика доступна только владельцу и совладельцам"
STATS_UNKNOWN_PERIOD = (
    "❓ Неизвестный период. Используйте: статистика за день / за неделю / за месяц"
)

# Ключевое слово — отдельное слово: не внутри «иммунитет», «банк», «мутить».
_KEYWORD_RE = re.compile(r"(?<!\w)(мут|бан|варн)(?!\w)", re.IGNORECASE)
# Хвост после ключевого слова: срезаем лишние разделители («мут: 2ч…»).
_LEADING_SEPARATORS_RE = re.compile(r"^[\s,:;\-–—]+")
_STATS_COMMAND_RE = re.compile(r"статистика\b(.*)$", re.IGNORECASE | re.DOTALL)

_PERIOD_ALIASES = {
    "день": ("day", "день"),
    "за день": ("day", "день"),
    "неделя": ("week", "неделю"),
    "за неделю": ("week", "неделю"),
    "месяц": ("month", "месяц"),
    "за месяц": ("month", "месяц"),
}


def parse_natural_command(text: str | None) -> tuple[str, list[str]] | None:
    """Возвращает (ключевое слово, параметры) для реплея-модерации.

    None, если это не модерационная реплика: нет текста, это команда
    со слэшем, или ключевое слово встроено в другое слово.
    """
    if not text:
        return None
    if text.lstrip().startswith("/"):
        return None
    match = _KEYWORD_RE.search(text)
    if match is None:
        return None
    params = _LEADING_SEPARATORS_RE.sub("", text[match.end():]).split()
    return match.group(1).casefold(), params


def parse_stats_command(text: str | None) -> str | None:
    """Возвращает часть после «статистика» (или None, если команды нет).

    Допускает ведущий слэш (/статистика ...), чтобы команда работала и так.
    """
    if not text:
        return None
    stripped = text.strip()
    if stripped.startswith("/"):
        stripped = stripped[1:].lstrip()
    match = _STATS_COMMAND_RE.match(stripped)
    if match is None:
        return None
    return match.group(1).strip()


def parse_period(raw: str) -> tuple[str, str] | None:
    """Возвращает (key, label) для периода; None — неизвестный период.

    Пустая строка — «день» (в выводе «за день», значение по умолчанию).
    """
    normalized = " ".join(raw.lower().split())
    if normalized == "":
        return "day", "день"
    return _PERIOD_ALIASES.get(normalized)


async def has_natural_moderation(event: Message | CallbackQuery) -> bool:
    """Фильтр: в тексте есть модерационное ключевое слово как отдельное слово."""
    if not isinstance(event, Message):
        return False
    return parse_natural_command(event.text) is not None


async def has_stats_command(event: Message | CallbackQuery) -> bool:
    """Фильтр: сообщение начинается с «статистика»."""
    if not isinstance(event, Message):
        return False
    return parse_stats_command(event.text) is not None


def _reply_is_bot(message: Message, bot: Bot) -> bool:
    """Не модерацию на самого бота (ответ на его же сообщение)."""
    reply = message.reply_to_message
    return (
        reply is not None
        and reply.from_user is not None
        and bool(reply.from_user.is_bot)
    )


def register(target: Router) -> None:
    @target.message(
        IsGroupChat(),
        HasReplyTo(),
        LacksModerationRights(),
        has_natural_moderation,
    )
    async def natural_deny(message: Message, bot: Bot) -> None:
        if _reply_is_bot(message, bot):
            return
        await message.answer(NO_RIGHTS_TEXT)

    @target.message(
        IsGroupChat(),
        HasReplyTo(),
        HasModerationRights(),
        has_natural_moderation,
    )
    async def natural_execute(message: Message, bot: Bot) -> None:
        if _reply_is_bot(message, bot):
            return
        parsed = parse_natural_command(message.text)
        if parsed is None:
            return
        keyword, params = parsed
        if keyword == "мут":
            await _cmd_mute(
                message,
                bot,
                args=params,
                reply_mode=True,
                default_hours=24,
            )
        elif keyword == "бан":
            await _cmd_ban(message, bot, args=params, reply_mode=True)
        else:
            await _cmd_warn(message, bot, args=params, reply_mode=True)

    @target.message(IsGroupChat(), IsOrdinaryAdmin(), has_stats_command)
    async def stats_deny(message: Message) -> None:
        await message.answer(STATS_DENIED_TEXT)

    @target.message(IsGroupChat(), IsOwnerFilter(), has_stats_command)
    async def stats_execute(message: Message, bot: Bot) -> None:
        raw = parse_stats_command(message.text) or ""
        period = parse_period(raw)
        if period is None:
            await message.answer(STATS_UNKNOWN_PERIOD)
            return
        period_key, period_label = period
        now = datetime.now(timezone.utc)
        if period_key == "week":
            start = now - timedelta(days=7)
        elif period_key == "month":
            start = now - timedelta(days=30)
        else:
            start = now - timedelta(hours=24)
        # Верхняя граница включает текущую секунду: записи в БД имеют
        # секундную точность, и действие в той же секунде не должно
        # выпадать из периода.
        stats = await repo.get_period_statistics(get_conn(), start, now + timedelta(seconds=1))
        avg = stats["avg_response_minutes"]
        avg_text = "—" if avg is None else f"{avg:.1f}".rstrip("0").rstrip(".") + " мин"
        await message.answer(
            f"📊 Статистика за {period_label}\n"
            f"🎫 Тикеты: +{stats['new_tickets']} новых, "
            f"{stats['closed_tickets']} закрыто\n"
            f"⏱️ Ср. время ответа: {avg_text}\n"
            f"👥 Активность: {stats['active_admins']} админов ответили\n"
            f"⚠️ Модерация: {stats['warnings']} варнов, "
            f"{stats['mutes']} мутов, {stats['bans']} банов"
        )



register(router)