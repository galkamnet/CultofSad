"""Публичные команды модерации в группах: /warn, /unwarn, /mute, /unmute, /ban, /unban.

Эстетика: Закон Пространства — строгий, но живой формат.
Варны хранятся в user_warnings: столбец expires_at хранит unix-timestamp
окончания действия. Бан при 3/3 не выдается автоматически — решает только
Владелец вручную.

Поддерживаемые синонимы (с слэшем):
  /warn  /варн /пред /предупреждение
  /mute  /мут /заткнуть
  /ban   /бан /изгнать /кик
  /unwarn /убрать варн /снять варн
  /unmute /размут /размутить
  /unban /разбан /разбанить

Естественные команды (БЕЗ слэша, только в группе, с упоминанием цели):
  варн @username причина            -> /warn
  мут @username 5м причина          -> /mute (5 минут; без срока — 24 часа)
  бан @username причина             -> /ban
  размут @username                  -> /unmute
  разбан @username                  -> /unban
  убрать варн @username             -> /unwarn
  снять варн @username              -> /unwarn

Реплей (ответом на сообщение) тоже поддерживается: «мут 2ч причина»,
«бан нарушение правил», «варн оскорбление» — цель берётся из ответа.

Иерархия:
  Владелец/Совладелец -> полный доступ.
  Обычный админ (is_trainee=0) -> полный доступ.
  Стажёр (is_trainee=1) -> отказ "⛔️ Нет прав".
  Обычный пользователь -> молчание (модерация не отвечает).
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from aiogram import Bot, Router
from aiogram.enums import ChatType
from aiogram.filters import BaseFilter, Command
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatPermissions, Message

import repositories as repo
from database import get_conn
from middleware import (
    ADMIN_ROLES,
    HasModerationRights,
    IsAdminCommandAllowed,
    IsModerator,
    LacksModerationRights,
)
from owner_handlers import IsOwnerFilter
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="moderation_commands")

MAX_REASON_LEN = 200
WARN_LIMIT = 3
DENIED_TEXT = "⛔️ Эта команда доступна только владельцу и совладельцам"
NO_RIGHTS_TEXT = "⛔️ Нет прав"

_USAGE_WARN = (
    "Использование: /warn @username [срок] причина\n"
    "Срок: 7д / 12ч / 1д (по умолчанию — без срока, навсегда).\n"
    "Пример: /warn @user777 7д Реклама в чате\n"
    "Ответом на сообщение: /warn Реклама"
)
_USAGE_UNWARN = (
    "Использование: /unwarn @username\n"
    "Снимает последний (самый свежий) варн.\n"
    "Пример: /unwarn @user777"
)
_USAGE_MUTE = (
    "Использование: /mute @username [срок] причина\n"
    "Срок: 2, 2ч, 24ч, 1д (по умолчанию 24 часа).\n"
    "Пример: /mute @user777 2 Чат-спам\n"
    "Ответом на сообщение: /mute 2 Чат-спам"
)
_USAGE_UNMUTE = (
    "Использование: /unmute @username\n"
    "Пример: /unmute @user777"
)
_USAGE_BAN = (
    "Использование: /ban @username причина\n"
    "Пример: /ban @user777 Спам и реклама"
)
_USAGE_UNBAN = (
    "Использование: /unban @username\n"
    "Пример: /unban @user777"
)

_NEED_REASON = "Укажите причину модерации."
_ERROR_TARGET = "Не удалось найти участника. Проверьте @username, #тег или tg_id."
_ERROR_NO_RIGHTS = (
    "Не удалось выполнить действие: проверьте права бота в чате "
    "и что бот является администратором."
)
_ERROR_BAD_DURATION = (
    "❌ Некорректный срок в часах. Укажите, например: 2, 2ч, 24ч, 1д."
)


# ──────────────────────────────────────────────────────────
# Парсер времени
# ──────────────────────────────────────────────────────────

_DURATION_RE = re.compile(r"^(\d+)\s*([A-Za-zА-Яа-я]*)$")

_DURATION_UNITS: dict[str, str] = {
    # минуты
    "м": "min",
    "мн": "min",
    "min": "min",
    "mins": "min",
    "minute": "min",
    "minutes": "min",
    # часы
    "ч": "hour",
    "h": "hour",
    "hr": "hour",
    "hrs": "hour",
    "hour": "hour",
    "hours": "hour",
    # дни
    "д": "day",
    "d": "day",
    "day": "day",
    "days": "day",
}

_DURATION_WORDS = {
    "минута",
    "минуты",
    "минуту",
    "минут",
    "мин",
    "minute",
    "minutes",
    "час",
    "часа",
    "часов",
    "ч",
    "hour",
    "hours",
    "день",
    "дня",
    "дней",
    "д",
    "day",
    "days",
}


def _parse_duration(token: str, default_unit: str = "hour") -> tuple[int, str] | None:
    """Разбирает токен срока: '5м', '2ч', '1д', '30', '2h', '2d'.

    Возвращает (минуты, метка_единицы) или None, если токен не является сроком.
    default_unit: 'min' | 'hour' | 'day' — единица для записи без суффикса.
    """
    if not token:
        return None
    match = _DURATION_RE.fullmatch(token.strip())
    if match is None:
        return None
    value = int(match.group(1))
    raw_unit = match.group(2).lower()
    if raw_unit == "":
        unit = default_unit
    else:
        unit = _DURATION_UNITS.get(raw_unit)
    if unit is None:
        return None
    if unit == "min":
        return value, "мин"
    if unit == "hour":
        return value * 60, "ч"
    return value * 24 * 60, "д"


_HOUR_SEPARATE_UNITS = {"ч", "h", "hr", "hrs", "hour", "hours"}
_MINUTE_SEPARATE_UNITS = {"м", "мн", "min", "mins", "minute", "minutes"}


def _split_hours(tokens: list[str]) -> tuple[int | float | None, list[str]]:
    """Выделяет срок в часах из начала аргументов.

    '2', '2h', '2ч', '2' + 'ч' -> (2, остаток).
    '5м' -> (5/60, остаток) — дробные часы допустимы.
    Возвращает (None, все_токены), если срока нет.
    """
    if not tokens:
        return None, []

    first = tokens[0]
    # Запись «2» + «ч» + причина: отдельным токеном единица.
    if re.fullmatch(r"\d+", first) and len(tokens) > 1:
        unit = tokens[1].lower()
        if unit in _HOUR_SEPARATE_UNITS or unit in _MINUTE_SEPARATE_UNITS:
            value = int(first)
            if unit in _MINUTE_SEPARATE_UNITS:
                hours: int | float = value / 60
            else:
                hours = value
            if float(hours).is_integer():
                hours = int(hours)
            return hours, tokens[2:]

    parsed = _parse_duration(first, default_unit="hour")
    if parsed is None:
        return None, tokens
    minutes, _label = parsed
    if minutes == 0:
        return 0, tokens[1:]
    hours = minutes / 60
    if float(hours).is_integer():
        hours = int(hours)
    return hours, tokens[1:]


def _looks_like_duration_attempt(token: str) -> bool:
    """True, если токен похож на срок, но не разбирается (например «минута»)."""
    value = token.strip().lower().strip(".")
    if value in _DURATION_WORDS:
        return True
    match = re.fullmatch(r"(\d+)\s*([a-zа-я]+)", value)
    if match is None:
        return False
    suffix = match.group(2)
    return suffix in {
        "м",
        "мн",
        "min",
        "mins",
        "minute",
        "minutes",
        "ч",
        "h",
        "hr",
        "hrs",
        "hour",
        "hours",
        "д",
        "d",
        "day",
        "days",
    }


def _format_minutes(minutes: int) -> str:
    """Короткое человеческое представление длительности."""
    if minutes <= 0:
        return "сразу"
    days, remainder = divmod(int(minutes), 24 * 60)
    hours, mins = divmod(remainder, 60)
    parts: list[str] = []
    if days:
        parts.append("1 д" if days == 1 else f"{days} дн.")
    if hours and not days:
        parts.append("1 ч" if hours == 1 else f"{hours} ч")
    if mins and not days and not hours:
        parts.append("1 мин" if mins == 1 else f"{mins} мин")
    return " ".join(parts) if parts else "сразу"


# ──────────────────────────────────────────────────────────
# Естественные команды (без слэша)
# ──────────────────────────────────────────────────────────

_NATURAL_CMD_RE = re.compile(
    r"^(варн|пред|предупреждение|мут|заткнуть|бан|изгнать|кик|размут|размутить|разбан|разбанить|убрать варн|снять варн)\b",
    re.IGNORECASE,
)

_WARN_KEYWORDS = {"варн", "пред", "предупреждение"}
_MUTE_KEYWORDS = {"мут", "заткнуть"}
_BAN_KEYWORDS = {"бан", "изгнать", "кик"}
_UNMUTE_KEYWORDS = {"размут", "размутить"}
_UNBAN_KEYWORDS = {"разбан", "разбанить"}
_UNWARN_KEYWORDS = {"убрать варн", "снять варн"}


def _parse_natural(text: str | None) -> tuple[str, list[str]] | None:
    """Разбирает естественную команду без слэша.

    Возвращает (ключевое_слово, аргументы) или None.
    """
    if not text:
        return None
    stripped = text.strip()
    if stripped.startswith("/"):
        return None
    match = _NATURAL_CMD_RE.match(stripped)
    if match is None:
        return None
    keyword = match.group(1).lower()
    rest = stripped[match.end() :].strip().split()
    return keyword, rest


def _looks_like_target_token(token: str) -> bool:
    """True для @username, #тега или числового tg_id."""
    token = token.strip()
    if not token:
        return False
    return token.startswith("@") or token.startswith("#") or token.lstrip("-").isdigit()


def is_natural_moderation_command(text: str | None, *, has_reply: bool = False) -> bool:
    """True, если текст — естественная модерационная команда без слэша.

    Без reply цель должна быть явной (@/#/tg_id): «варн» без цели — это чат,
    а не команда. С reply целью служит автор ответа, поэтому «варн» там valid.
    Нужна внешним middleware/роутерам, чтобы не отбрасывать естественные
    команды как обычный чат и не отвечать на простое сообщение.
    """
    parsed = _parse_natural(text)
    if parsed is None:
        return False
    _, args = parsed
    if has_reply:
        return True
    return bool(args) and _looks_like_target_token(args[0])


class IsNaturalModeration(BaseFilter):
    """Сообщение — естественная модерационная команда без слэша."""

    async def __call__(self, message: Message):
        return is_natural_moderation_command(message.text)


class HasNaturalTarget(BaseFilter):
    """У естественной команды есть явная цель: @username/#тег/числовой tg_id.

    Для реплея без явной цели возвращает False: такое сообщение должно дойти
    до natural_moderation, где цель — автор ответа. Иначе обработчик модерации
    вернул бы UNHANDLED-эмуляцию (None) и перехватил бы сообщение раньше.
    """

    async def __call__(self, message: Message) -> bool:
        parsed = _parse_natural(message.text)
        if parsed is None:
            return False
        args = parsed[1]
        return bool(args) and _looks_like_target_token(args[0])


_SLASH_MODERATION_COMMANDS = {
    "warn",
    "unwarn",
    "mute",
    "unmute",
    "ban",
    "unban",
    "warnhistory",
    "история",
}


def _has_target_or_reply(message: Message) -> bool:
    """Есть ли явная цель (@/#/tg_id) или сообщение — ответ."""
    if message.reply_to_message is not None:
        return True
    text = (message.text or "").strip()
    if not text:
        return False
    if text.startswith("/"):
        parts = text.split()
        return len(parts) > 1 and _looks_like_target_token(parts[1])
    parsed = _parse_natural(text)
    if parsed is None:
        return False
    args = parsed[1]
    return bool(args) and _looks_like_target_token(args[0])


def _is_slash_moderation_command(text: str | None) -> bool:
    if not text:
        return False
    stripped = text.strip()
    if not stripped.startswith("/"):
        return False
    head = stripped.split(maxsplit=1)[0]
    token = head[1:].split("@", 1)[0].casefold()
    return token in _SLASH_MODERATION_COMMANDS


def is_moderation_command_message(message: Message) -> bool:
    """Команда модерации (slash/естественная) с целью или reply.

    Используется в _deny/fallback'ах: простой текст никогда не получает отказ.
    """
    if message.from_user is None:
        return False
    text = message.text or ""
    if not text.strip():
        return False
    if text.lstrip().startswith("/"):
        return _is_slash_moderation_command(text) and _has_target_or_reply(message)
    return (
        is_natural_moderation_command(text, has_reply=message.reply_to_message is not None)
        and _has_target_or_reply(message)
    )


# ──────────────────────────────────────────────────────────
# Цели и помощники
# ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Target:
    user_id: int
    username: str | None = None


def _reply_user_id(message: Message) -> int | None:
    reply = message.reply_to_message
    if reply is None or reply.from_user is None:
        return None
    return int(reply.from_user.id)


def _split_target(
    args: list[str],
    reply_user_id: int | None,
    *,
    numeric_target: bool | None = None,
) -> tuple[str | None, list[str]]:
    """Делит аргументы на цель и остаток.

    Цель — @username, #тег или числовой tg_id. Если цели нет, а есть ответ,
    целью становится автор ответа, а все аргументы — причина/срок.
    """
    if not args:
        return (str(reply_user_id) if reply_user_id is not None else None), []

    first = args[0]
    if first.startswith("@") or first.startswith("#"):
        return first, args[1:]

    if numeric_target is None:
        numeric_target = reply_user_id is None
    if first.lstrip("-").isdigit() and numeric_target:
        return first, args[1:]

    if reply_user_id is not None:
        return str(reply_user_id), args
    return None, args


def _target_label(target: Target) -> str:
    return f"@{target.username}" if target.username else str(target.user_id)


async def _safe_username(bot: Bot, user_id: int) -> str | None:
    try:
        chat = await bot.get_chat(user_id)
    except Exception:
        logger.debug("Не удалось получить username для %s", user_id, exc_info=True)
        return None
    return getattr(chat, "username", None)


async def _resolve_target(message: Message, token: str, bot: Bot) -> Target | None:
    """Резолвит цель: @username -> #тег -> числовой tg_id -> Bot API."""
    token = (token or "").strip()
    if not token:
        return None

    if token.startswith("@"):
        username = token.lstrip("@")
        admin = await repo.get_admin_by_telegram_username(get_conn(), username)
        if admin is not None:
            tg_user_id = _field(admin, "tg_user_id")
            if tg_user_id is not None:
                return Target(user_id=int(tg_user_id), username=username)
        try:
            chat = await bot.get_chat(token)
        except Exception:
            logger.info("Не удалось разрешить @%s через Telegram API", username, exc_info=True)
            return None
        user_id = getattr(chat, "id", None)
        if not isinstance(user_id, int):
            return None
        return Target(
            user_id=user_id,
            username=getattr(chat, "username", None) or username,
        )

    if token.startswith("#"):
        display_tag = token.lstrip("#")
        admin = await repo.get_admin_by_display_tag(get_conn(), display_tag)
        if admin is None:
            return None
        tg_user_id = _field(admin, "tg_user_id")
        if tg_user_id is None:
            return None
        return Target(
            user_id=int(tg_user_id),
            username=_field(admin, "telegram_username"),
        )

    if token.lstrip("-").isdigit():
        user_id = int(token)
        return Target(user_id=user_id, username=await _safe_username(bot, user_id))

    # Голый username без '@' — пробуем через Bot API.
    try:
        chat = await bot.get_chat(f"@{token}")
    except Exception:
        logger.info("Не удалось резолвести цель %s", token, exc_info=True)
        return None
    user_id = getattr(chat, "id", None)
    if not isinstance(user_id, int):
        return None
    return Target(user_id=user_id, username=getattr(chat, "username", None) or token)


async def _actor_moderator(tg_user_id: int) -> Any | None:
    """Активный админ/совладелец/владелец без стажёрского флага."""
    try:
        conn = get_conn()
    except RuntimeError:
        return None
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if admin is None:
        return None
    if _field(admin, "role") not in ADMIN_ROLES:
        return None
    if _field(admin, "is_trainee", 0):
        return None
    if not _field(admin, "is_active", 1):
        return None
    return admin


async def _actor_label_async(bot: Bot, tg_user_id: int) -> str:
    """'@username' через Bot API, с фолбэком на сохранённый ник и id."""
    try:
        chat = await bot.get_chat(tg_user_id)
        username = getattr(chat, "username", None)
        if username:
            return f"@{username}"
    except Exception:
        logger.debug("Не удалось получить username актора %s", tg_user_id, exc_info=True)
    try:
        admin = await repo.get_admin_by_tg_id(get_conn(), tg_user_id)
    except RuntimeError:
        admin = None
    username = _field(admin, "telegram_username") if admin is not None else None
    if username:
        return f"@{username}"
    return f"id:{tg_user_id}"


def _escape(text: str) -> str:
    return html.escape(str(text), quote=False)


def _mute_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=False,
        can_send_audios=False,
        can_send_documents=False,
        can_send_photos=False,
        can_send_videos=False,
        can_send_video_notes=False,
        can_send_voice_messages=False,
        can_send_polls=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
    )


def _full_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=True,
        can_send_audios=True,
        can_send_documents=True,
        can_send_photos=True,
        can_send_videos=True,
        can_send_video_notes=True,
        can_send_voice_messages=True,
        can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
        can_invite_users=True,
        can_pin_messages=True,
    )


def _command_args(message: Message, command: str) -> str | None:
    """Возвращает аргументы после `/command[@bot] ...` или None, если это не команда."""
    text = (message.text or "").lstrip()
    if not text.startswith("/"):
        return None
    head, sep, rest = text.partition(" ")
    token = head[1:].split("@", 1)[0].casefold()
    if token != command.casefold():
        return None
    return rest.strip() if sep else ""


def _command_args_any(message: Message, commands: tuple[str, ...]) -> str | None:
    for command in commands:
        args = _command_args(message, command)
        if args is not None:
            return args
    return None


# ──────────────────────────────────────────────────────────
# Команды: /warn
# ──────────────────────────────────────────────────────────


async def _cmd_warn(
    message: Message,
    bot: Bot,
    *,
    args: list[str] | None = None,
    reply_mode: bool = False,
) -> None:
    """⚠️ /warn @username [срок] причина — запись варна без автоматических наказаний."""
    if message.from_user is None:
        return
    actor = await _actor_moderator(message.from_user.id)
    if actor is None:
        await message.answer(NO_RIGHTS_TEXT)
        return

    if args is None:
        args_text = _command_args(message, "warn")
        if args_text is None:
            await message.answer(_USAGE_WARN)
            return
        args = args_text.split()

    reply_user_id = _reply_user_id(message)
    if reply_mode:
        if not args:
            await message.answer(_NEED_REASON)
            return
        target_token = str(reply_user_id) if reply_user_id is not None else None
        rest = list(args)
    else:
        target_token, rest = _split_target(
            args, reply_user_id, numeric_target=(reply_user_id is None)
        )
        if target_token is None:
            await message.answer(_USAGE_WARN)
            return
    if target_token is None:
        await message.answer(_ERROR_TARGET)
        return

    target = await _resolve_target(message, target_token, bot)
    if target is None:
        await message.answer(_ERROR_TARGET)
        return

    expires_at: int | None = None
    if rest:
        parsed = _parse_duration(rest[0], default_unit="day")
        if parsed is not None:
            minutes, _label = parsed
            expires_at = int(
                (datetime.now(timezone.utc) + timedelta(minutes=minutes)).timestamp()
            )
            rest = rest[1:]

    reason = " ".join(rest).strip()
    if not reason:
        await message.answer(_NEED_REASON if reply_mode else _USAGE_WARN)
        return
    reason = reason[:MAX_REASON_LEN]

    conn = get_conn()
    await repo.issue_user_warning(
        conn,
        user_id=target.user_id,
        admin_id=int(message.from_user.id),
        reason=reason,
        expires_at=expires_at,
    )
    count = await repo.count_user_warnings(conn, target.user_id)

    if expires_at is None:
        duration_line = "⏳ Срок действия: без срока (навсегда)\n"
    else:
        remaining_minutes = max(
            int(expires_at - int(datetime.now(timezone.utc).timestamp())), 0
        )
        duration_line = f"⏳ Срок действия: {_format_minutes(remaining_minutes)}\n"

    text = (
        "⚠️ ПРЕДУПРЕЖДЕНИЕ\n"
        f"👤 Кому: {_target_label(target)}\n"
        f"{duration_line}"
        f"🔢 Счётчик: {count}/{WARN_LIMIT}\n"
        f"🗣️ Причина: {_escape(reason)}\n"
        f"⚖️ Выдал: {_escape(await _actor_label_async(bot, int(message.from_user.id)))}\n"
    )
    await message.answer(text, parse_mode="HTML")


# ──────────────────────────────────────────────────────────
# Команды: /unwarn
# ──────────────────────────────────────────────────────────


async def _cmd_unwarn(
    message: Message,
    bot: Bot,
    *,
    args: list[str] | None = None,
    reply_mode: bool = False,
) -> None:
    """✅ /unwarn @username — снимает самый свежий варн."""
    if message.from_user is None:
        return
    actor = await _actor_moderator(message.from_user.id)
    if actor is None:
        await message.answer(NO_RIGHTS_TEXT)
        return

    if args is None:
        args_text = _command_args(message, "unwarn")
        if args_text is None:
            await message.answer(_USAGE_UNWARN)
            return
        args = args_text.split()

    reply_user_id = _reply_user_id(message)
    if reply_mode:
        target_token = str(reply_user_id) if reply_user_id is not None else None
    else:
        target_token, _rest = _split_target(
            args, reply_user_id, numeric_target=(reply_user_id is None)
        )
    if target_token is None:
        await message.answer(_USAGE_UNWARN)
        return

    target = await _resolve_target(message, target_token, bot)
    if target is None:
        await message.answer(_ERROR_TARGET)
        return

    conn = get_conn()
    now = int(datetime.now(timezone.utc).timestamp())
    warnings = await repo.list_user_warnings(conn, target.user_id)
    active = [
        warning
        for warning in warnings
        if _field(warning, "expires_at") is None
        or int(_field(warning, "expires_at") or 0) > now
    ]
    if not active:
        await message.answer("У пользователя нет активных варнов")
        return

    last_warning = active[0]  # список свежих первыми
    last_admin_id = _field(last_warning, "admin_id")
    last_admin = (
        await repo.get_admin_by_tg_id(conn, int(last_admin_id))
        if last_admin_id
        else None
    )
    last_role = _field(last_admin, "role") if last_admin is not None else None
    actor_role = _field(actor, "role")

    # Нельзя снимать варн, выданный владельцем, не владельцу.
    if last_role in {"owner", "co_owner"} and actor_role not in {"owner", "co_owner"}:
        await message.answer(
            "⛔️ Нельзя отменить решение Вышестоящего. Обратитесь к Владельцу."
        )
        return

    cleared = await repo.clear_last_user_warning(conn, target.user_id)
    if not cleared:
        await message.answer("У пользователя нет активных варнов")
        return

    remaining = await repo.count_user_warnings(conn, target.user_id)
    text = (
        "✅ ВАРН СНЯТ\n"
        f"👤 Кому: {_target_label(target)}\n"
        f"🔄 Осталось: {remaining}/{WARN_LIMIT}\n"
        f"⚖️ Кто снял: {_escape(await _actor_label_async(bot, int(message.from_user.id)))}\n"
    )
    await message.answer(text, parse_mode="HTML")


# ──────────────────────────────────────────────────────────
# Команды: /mute
# ──────────────────────────────────────────────────────────


async def _cmd_mute(
    message: Message,
    bot: Bot,
    *,
    args: list[str] | None = None,
    reply_mode: bool = False,
    default_hours: int = 24,
) -> None:
    """🔇 /mute @username [срок] причина — ограничение на N минут/часов/дней."""
    if message.from_user is None:
        return
    actor = await _actor_moderator(message.from_user.id)
    if actor is None:
        await message.answer(NO_RIGHTS_TEXT)
        return

    if args is None:
        args_text = _command_args(message, "mute")
        if args_text is None:
            await message.answer(_USAGE_MUTE)
            return
        args = args_text.split()

    reply_user_id = _reply_user_id(message)
    if reply_mode:
        if not args:
            await message.answer(_NEED_REASON)
            return
        target_token = str(reply_user_id) if reply_user_id is not None else None
        rest = list(args)
    else:
        target_token, rest = _split_target(
            args, reply_user_id, numeric_target=(reply_user_id is None)
        )
        if target_token is None:
            await message.answer(_USAGE_MUTE)
            return
    if target_token is None:
        await message.answer(_ERROR_TARGET)
        return

    if reply_mode:
        if not rest:
            await message.answer(_NEED_REASON)
            return
        if _parse_duration(rest[0], default_unit="hour") is not None:
            hours, rest = _split_hours(rest)
        else:
            hours = default_hours
    else:
        hours, rest = _split_hours(rest)
        if hours is None:
            if rest and _looks_like_duration_attempt(rest[0]):
                await message.answer(_ERROR_BAD_DURATION)
                return
            hours = default_hours

    if hours is None:
        hours = default_hours
    minutes = int(round(float(hours) * 60))
    if minutes <= 0:
        await message.answer("❌ Срок должен быть больше нуля.")
        return

    reason = " ".join(rest).strip()
    if not reason:
        await message.answer(_NEED_REASON)
        return
    reason = reason[:MAX_REASON_LEN]

    target = await _resolve_target(message, target_token, bot)
    if target is None:
        await message.answer(_ERROR_TARGET)
        return

    until_date = int((datetime.now(timezone.utc) + timedelta(minutes=minutes)).timestamp())
    try:
        await bot.restrict_chat_member(
            chat_id=message.chat.id,
            user_id=target.user_id,
            permissions=_mute_permissions(),
            until_date=until_date,
        )
    except TelegramAPIError:
        logger.exception(
            "Не удалось применить мут user_id=%s chat_id=%s",
            target.user_id,
            message.chat.id,
        )
        await message.answer(_ERROR_NO_RIGHTS)
        return

    try:
        await repo.log_moderation_action(
            get_conn(),
            actor_admin_id=int(_field(actor, "id")),
            action="mute",
            target_type="user",
            target_tg_user_id=target.user_id,
            reason=reason,
        )
    except Exception:
        logger.warning("Не удалось записать мут в аудит", exc_info=True)

    if minutes % 60 == 0:
        display = f"{minutes // 60} ч"
    else:
        display = f"{minutes} мин"

    text = (
        "🚫 МУТ\n"
        f"👤 Кому: {_target_label(target)}\n"
        f"⏳ Срок: {display}\n"
        f"🗣️ Причина: {_escape(reason)}\n"
        f"⚖️ Выдал: {_escape(await _actor_label_async(bot, int(message.from_user.id)))}\n"
    )
    await message.answer(text, parse_mode="HTML")


# ──────────────────────────────────────────────────────────
# Команды: /unmute
# ──────────────────────────────────────────────────────────


async def _cmd_unmute(
    message: Message,
    bot: Bot,
    *,
    args: list[str] | None = None,
    reply_mode: bool = False,
) -> None:
    """🔊 /unmute @username — снимает мут с пользователя."""
    if message.from_user is None:
        return
    actor = await _actor_moderator(message.from_user.id)
    if actor is None:
        await message.answer(NO_RIGHTS_TEXT)
        return

    if args is None:
        args_text = _command_args(message, "unmute")
        if args_text is None:
            await message.answer(_USAGE_UNMUTE)
            return
        args = args_text.split()

    reply_user_id = _reply_user_id(message)
    if reply_mode:
        target_token = str(reply_user_id) if reply_user_id is not None else None
    else:
        target_token, _rest = _split_target(
            args, reply_user_id, numeric_target=(reply_user_id is None)
        )
    if target_token is None:
        await message.answer(_USAGE_UNMUTE)
        return

    target = await _resolve_target(message, target_token, bot)
    if target is None:
        await message.answer(_ERROR_TARGET)
        return

    try:
        await bot.restrict_chat_member(
            chat_id=message.chat.id,
            user_id=target.user_id,
            permissions=_full_permissions(),
        )
    except TelegramAPIError:
        logger.exception(
            "Не удалось снять мут user_id=%s chat_id=%s",
            target.user_id,
            message.chat.id,
        )
        await message.answer(_ERROR_NO_RIGHTS)
        return

    try:
        await repo.log_moderation_action(
            get_conn(),
            actor_admin_id=int(_field(actor, "id")),
            action="unmute",
            target_type="user",
            target_tg_user_id=target.user_id,
            reason="manual unmute",
        )
    except Exception:
        logger.warning("Не удалось записать размут в аудит", exc_info=True)

    text = (
        "✅ ГОЛОС ВОЗВРАЩЁН\n"
        f"👤 Кому: {_target_label(target)}\n"
        f"⚖️ Кто вернул: {_escape(await _actor_label_async(bot, int(message.from_user.id)))}\n"
    )
    await message.answer(text, parse_mode="HTML")


# ──────────────────────────────────────────────────────────
# Команды: /ban
# ──────────────────────────────────────────────────────────


async def _cmd_ban(
    message: Message,
    bot: Bot,
    *,
    args: list[str] | None = None,
    reply_mode: bool = False,
) -> None:
    """🚫 /ban @username Причина — ручной бан (kick) через Bot API."""
    if message.from_user is None:
        return
    actor = await _actor_moderator(message.from_user.id)
    if actor is None:
        await message.answer(NO_RIGHTS_TEXT)
        return

    if args is None:
        args_text = _command_args(message, "ban")
        if args_text is None:
            await message.answer(_USAGE_BAN)
            return
        args = args_text.split()

    reply_user_id = _reply_user_id(message)
    if reply_mode:
        if not args:
            await message.answer(_NEED_REASON)
            return
        target_token = str(reply_user_id) if reply_user_id is not None else None
        rest = list(args)
    else:
        target_token, rest = _split_target(
            args, reply_user_id, numeric_target=(reply_user_id is None)
        )
        if target_token is None:
            await message.answer(_USAGE_BAN)
            return
    if target_token is None:
        await message.answer(_ERROR_TARGET)
        return

    target = await _resolve_target(message, target_token, bot)
    if target is None:
        await message.answer(_ERROR_TARGET)
        return

    reason = " ".join(rest).strip()
    if not reason:
        await message.answer(_NEED_REASON if reply_mode else _USAGE_BAN)
        return
    reason = reason[:MAX_REASON_LEN]

    try:
        await bot.ban_chat_member(chat_id=message.chat.id, user_id=target.user_id)
    except TelegramAPIError:
        logger.exception(
            "Не удалось применить бан user_id=%s chat_id=%s",
            target.user_id,
            message.chat.id,
        )
        await message.answer(_ERROR_NO_RIGHTS)
        return

    try:
        await repo.log_moderation_action(
            get_conn(),
            actor_admin_id=int(_field(actor, "id")),
            action="ban",
            target_type="user",
            target_tg_user_id=target.user_id,
            reason=reason,
        )
    except Exception:
        logger.warning("Не удалось записать бан в аудит", exc_info=True)

    text = (
        "🛑 БАН\n"
        f"👤 Кого: {_target_label(target)}\n"
        f"🗣️ Причина: {_escape(reason)}\n"
        f"⚖️ Решение: {_escape(await _actor_label_async(bot, int(message.from_user.id)))}\n"
    )
    await message.answer(text, parse_mode="HTML")


# ──────────────────────────────────────────────────────────
# Команды: /unban
# ──────────────────────────────────────────────────────────


async def _cmd_unban(
    message: Message,
    bot: Bot,
    *,
    args: list[str] | None = None,
    reply_mode: bool = False,
) -> None:
    """🔙 /unban @username — разбанивает пользователя и снимает мут."""
    if message.from_user is None:
        return
    actor = await _actor_moderator(message.from_user.id)
    if actor is None:
        await message.answer(NO_RIGHTS_TEXT)
        return

    if args is None:
        args_text = _command_args(message, "unban")
        if args_text is None:
            await message.answer(_USAGE_UNBAN)
            return
        args = args_text.split()

    reply_user_id = _reply_user_id(message)
    if reply_mode:
        target_token = str(reply_user_id) if reply_user_id is not None else None
    else:
        target_token, _rest = _split_target(
            args, reply_user_id, numeric_target=(reply_user_id is None)
        )
    if target_token is None:
        await message.answer(_USAGE_UNBAN)
        return

    target = await _resolve_target(message, target_token, bot)
    if target is None:
        await message.answer(_ERROR_TARGET)
        return

    try:
        await bot.unban_chat_member(chat_id=message.chat.id, user_id=target.user_id)
    except TelegramAPIError:
        logger.exception(
            "Не удалось разбанить user_id=%s chat_id=%s",
            target.user_id,
            message.chat.id,
        )
        await message.answer(_ERROR_NO_RIGHTS)
        return

    # Unban не снимает ограничения, поэтому явно возвращаем права.
    try:
        await bot.restrict_chat_member(
            chat_id=message.chat.id,
            user_id=target.user_id,
            permissions=_full_permissions(),
        )
    except TelegramAPIError:
        logger.warning(
            "Не удалось снять ограничения после разбана user_id=%s",
            target.user_id,
            exc_info=True,
        )

    try:
        await repo.log_moderation_action(
            get_conn(),
            actor_admin_id=int(_field(actor, "id")),
            action="unban",
            target_type="user",
            target_tg_user_id=target.user_id,
            reason="manual unban",
        )
    except Exception:
        logger.warning("Не удалось записать разбан в аудит", exc_info=True)

    text = (
        "✅ ВОЗВРАЩЕНИЕ В ПРОСТРАНСТВО\n"
        f"👤 Кому: {_target_label(target)}\n"
        f"⚖️ Кто вернул: {_escape(await _actor_label_async(bot, int(message.from_user.id)))}\n"
    )
    await message.answer(text, parse_mode="HTML")


# ──────────────────────────────────────────────────────────
# История варнов
# ──────────────────────────────────────────────────────────


async def _cmd_warn_history(
    message: Message,
    bot: Bot,
    *,
    args: list[str] | None = None,
) -> None:
    """📜 История активных варнов (reply или #тег/@username)."""
    if message.from_user is None:
        return
    actor = await _actor_moderator(message.from_user.id)
    if actor is None:
        await message.answer(NO_RIGHTS_TEXT)
        return

    if args is None:
        args_text = _command_args_any(message, ("warnhistory", "история"))
        if args_text is None:
            await message.answer(_ERROR_TARGET)
            return
        args = args_text.split()

    reply_user_id = _reply_user_id(message)
    target_token, _rest = _split_target(
        args, reply_user_id, numeric_target=(reply_user_id is None)
    )
    if target_token is None:
        await message.answer(_ERROR_TARGET)
        return

    target = await _resolve_target(message, target_token, bot)
    if target is None:
        await message.answer(_ERROR_TARGET)
        return

    conn = get_conn()
    now = int(datetime.now(timezone.utc).timestamp())
    warnings = await repo.list_user_warnings(conn, target.user_id)
    active = [
        warning
        for warning in warnings
        if _field(warning, "expires_at") is None
        or int(_field(warning, "expires_at") or 0) > now
    ]
    if not active:
        await message.answer("📜 История теней: Чист перед тьмой.")
        return

    lines = [f"📜 История теней: {_target_label(target)}"]
    for index, warning in enumerate(active, start=1):
        reason = _escape(_field(warning, "reason", ""))
        admin_id = _field(warning, "admin_id", 0)
        admin = (
            await repo.get_admin_by_tg_id(conn, int(admin_id)) if admin_id else None
        )
        admin_label = (
            _field(admin, "telegram_username")
            or _field(admin, "display_tag")
            or "Админ"
        )
        expires_at = _field(warning, "expires_at", None)
        if expires_at is None:
            expire_str = "навсегда"
        else:
            remaining = max(int(expires_at) - now, 0)
            expire_str = _format_minutes(remaining) if remaining else "скоро"
        lines.append(
            f"🔸 {index}. От {admin_label}: {reason} (Истекает через {expire_str})"
        )

    await message.reply("\n".join(lines), parse_mode="HTML")


# ──────────────────────────────────────────────────────────
# Естественные команды (без слэша) — диспетчер
# ──────────────────────────────────────────────────────────


async def _natural_moderation_handler(
    message: Message,
    bot: Bot,
) -> bool | None:
    """Диспетчер естественных команд без слэша (только в группе)."""
    parsed = _parse_natural(message.text)
    if parsed is None:
        return
    keyword, args = parsed

    # Реплей без явной цели обрабатывает natural_moderation (там свои правила
    # и дефолт 24ч). Здесь — только команды с явной целью, иначе рискуем
    # двумя срабатываниями на одно сообщение.
    if not args:
        return
    first = args[0]
    has_explicit_target = first.startswith("@") or first.startswith("#")
    if not has_explicit_target and message.reply_to_message is None:
        has_explicit_target = first.lstrip("-").isdigit()
    if not has_explicit_target:
        return

    if keyword in _WARN_KEYWORDS:
        await _cmd_warn(message, bot, args=args, reply_mode=False)
    elif keyword in _MUTE_KEYWORDS:
        await _cmd_mute(message, bot, args=args, reply_mode=False)
    elif keyword in _BAN_KEYWORDS:
        await _cmd_ban(message, bot, args=args, reply_mode=False)
    elif keyword in _UNMUTE_KEYWORDS:
        await _cmd_unmute(message, bot, args=args, reply_mode=False)
    elif keyword in _UNBAN_KEYWORDS:
        await _cmd_unban(message, bot, args=args, reply_mode=False)
    elif keyword in _UNWARN_KEYWORDS:
        await _cmd_unwarn(message, bot, args=args, reply_mode=False)

    # Не даём следующим роутерам (например, natural_moderation) обработать
    # то же сообщение повторно.
    return True


# ──────────────────────────────────────────────────────────
# Фильтры
# ──────────────────────────────────────────────────────────


class IsGroupChat(BaseFilter):
    """Только групповые и супергрупповые чаты (не ЛС)."""

    async def __call__(self, message: Message) -> bool:
        chat_type = getattr(message.chat, "type", None)
        return chat_type in (ChatType.GROUP, ChatType.SUPERGROUP)


class IsOrdinaryAdmin(IsAdminCommandAllowed):
    """Активный admin (роль admin), но не owner/co_owner."""

    async def __call__(self, event: Message) -> bool:
        if not await super().__call__(event):
            return False
        if not isinstance(event, Message) or event.from_user is None:
            return False
        admin = await repo.get_admin_by_tg_id(get_conn(), event.from_user.id)
        return bool(
            admin is not None
            and _field(admin, "role") == "admin"
            and _field(admin, "is_active", 1)
        )


# ──────────────────────────────────────────────────────────
# Регистрация маршрутизации
# ──────────────────────────────────────────────────────────

_SYNONYMS = {
    "warn": ["варн", "пред", "предупреждение"],
    "mute": ["мут", "заткнуть"],
    "ban": ["бан", "изгнать", "кик"],
    "unwarn": ["убрать варн", "снять варн"],
    "unmute": ["размут", "размутить"],
    "unban": ["разбан", "разбанить"],
}


def _register_command_group(target_router: Router, command: str, handler) -> None:
    """Регистрирует команду и синонимы: стажёр — отказ, остальные админы — выполнение."""
    target_router.message.register(
        _deny,
        Command(command),
        IsGroupChat(),
        LacksModerationRights(),
    )
    target_router.message.register(
        handler,
        Command(command),
        IsGroupChat(),
        HasModerationRights(),
    )

    for synonym in _SYNONYMS.get(command, []):
        target_router.message.register(
            _deny,
            Command(synonym),
            IsGroupChat(),
            LacksModerationRights(),
        )
        target_router.message.register(
            handler,
            Command(synonym),
            IsGroupChat(),
            HasModerationRights(),
        )


async def _deny(message: Message, bot: Bot) -> None:
    if message.from_user is None:
        return
    # Отказ только для реальной команды модерации с целью/reply.
    # Простое сообщение ("привет", "Сюдаааа") молча игнорируется.
    if not is_moderation_command_message(message):
        return
    await message.answer(NO_RIGHTS_TEXT)


def register_commands(target_router: Router) -> None:
    """Регистрирует все публичные модерационные команды (слэш и без слэша)."""
    # Slash-команды
    for command, handler in [
        ("warn", _cmd_warn),
        ("unwarn", _cmd_unwarn),
        ("mute", _cmd_mute),
        ("unmute", _cmd_unmute),
        ("ban", _cmd_ban),
        ("unban", _cmd_unban),
    ]:
        _register_command_group(target_router, command, handler)

    # История варнов
    for command in ("warnhistory", "история"):
        target_router.message.register(
            _deny,
            Command(command),
            IsGroupChat(),
            LacksModerationRights(),
        )
        target_router.message.register(
            _cmd_warn_history,
            Command(command),
            IsGroupChat(),
            HasModerationRights(),
        )

    # Естественные команды (без слэша, только в группе, только без ответа —
    # реплей обрабатывает natural_moderation, чтобы не дублировать действие).
    # Стажёр получает "Нет прав", обычный админ/владелец выполняет,
    # обычный пользователь не попадает ни в один хендлер -> молчание.
    target_router.message.register(
        _natural_moderation_handler,
        IsNaturalModeration(),
        HasNaturalTarget(),
        IsGroupChat(),
        HasModerationRights(),
    )
    target_router.message.register(
        _deny,
        IsNaturalModeration(),
        HasNaturalTarget(),
        IsGroupChat(),
        LacksModerationRights(),
    )