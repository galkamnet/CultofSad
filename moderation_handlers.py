"""Модерация: /warn /unwarn /mute /unmute /ban /unban /ban_admin (только owner/co_owner, ЛС).

Команды защищены фильтрами IsOwnerFilter + IsAdminCommandAllowed: обычный
пользователь и обычный admin не проходят фильтры, и сообщение уходит дальше
в пользовательский роутер как обычный текст (изоляция служебных команд).
Повторная проверка роли выполняется внутри каждого хендлера.
/unblock_spam — только активный owner/co_owner (IsOwnerFilter), как и другие
   владельческие команды.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import Message
from aiogram.dispatcher.router import Router as RouterType

import repositories as repo
from config import settings
from database import get_conn
from anti_spam import ticket_spam
from middleware import IsAdminCommandAllowed
from models import format_display_tag
from owner_handlers import IsOwnerFilter, _blocked_by_owner_protection
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="moderation")

PANEL_ROLES = {"owner", "co_owner"}

DEFAULT_WARN_PERIOD_DAYS = 7
DEFAULT_MUTE_PERIOD_HOURS = 24
WARN_DEACTIVATION_THRESHOLD = 3

_DURATION_RE = re.compile(r"^(\d+)([dh])$", re.IGNORECASE)
PERMANENT_TOKENS = {"perm", "permanent"}


def parse_duration_token(token: str) -> tuple[timedelta | None, bool] | None:
    """Разбирает '7d'/'12h'/'perm'.

    Возвращает (timedelta, is_permanent); для 'perm' — (None, True).
    None — токен не является длительностью (считается началом причины).
    """
    value = str(token or "").strip().casefold()
    if value in PERMANENT_TOKENS:
        return (None, True)
    match = _DURATION_RE.fullmatch(value)
    if match is None:
        return None
    amount = int(match.group(1))
    if amount <= 0:
        return None
    if match.group(2) == "d":
        return (timedelta(days=amount), False)
    return (timedelta(hours=amount), False)


def format_moderation_datetime(value: Any) -> str:
    """Форматирует DATETIME из БД в 'дд.мм.гггг чч:мм'; None — 'постоянно'."""
    if not value:
        return "постоянно"
    try:
        parsed = datetime.fromisoformat(str(value).replace(" ", "T"))
    except ValueError:
        return str(value)
    return parsed.strftime("%d.%m.%Y %H:%M")


async def _actor_owner(conn: Any, tg_user_id: int) -> Any | None:
    """Активный owner/co_owner из БД (повторная проверка поверх фильтров роутера)."""
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if admin is None:
        return None
    if _field(admin, "role") not in PANEL_ROLES or not _field(admin, "is_active", 1):
        return None
    return admin


async def _resolve_admin_target(conn: Any, token: str, bot: Any = None) -> Any | None:
    """Цель-админ по @username, #тег, числовому tg_id или голому тегу/username.

    Для '@username': сначала записанный telegram_username, затем тег без '@'
    (админа могли добавить по tg_id без username) и наконец разрешение
    username через Telegram API — при успехе username дописывается в БД.
    """
    token = str(token or "").strip()
    if not token:
        return None
    if token.startswith("@"):
        admin = await repo.get_admin_by_telegram_username(conn, token)
        if admin is not None:
            return admin
        bare = token.lstrip("@")
        admin = await repo.get_admin_by_display_tag(conn, bare)
        if admin is not None:
            logger.info("[MODERATION] target %s resolved by display_tag fallback", token)
            return admin
        if bot is not None:
            try:
                chat = await bot.get_chat(token)
            except Exception:
                logger.warning("[MODERATION] get_chat failed for target %s", token, exc_info=True)
                return None
            tg_user_id = getattr(chat, "id", None)
            if isinstance(tg_user_id, int):
                admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
                if admin is not None:
                    updated = await repo.update_admin_username(conn, int(_field(admin, "id")), bare)
                    logger.info("[MODERATION] target %s resolved via Telegram API, username healed", token)
                    return updated or admin
        return None
    if token.startswith("#"):
        return await repo.get_admin_by_display_tag(conn, token)
    if token.lstrip("-").isdigit():
        return await repo.get_admin_by_tg_id(conn, int(token))
    return await repo.get_admin_by_display_tag(conn, token) or await repo.get_admin_by_telegram_username(
        conn, token
    )


def _parse_target_and_rest(text: str) -> tuple[str, list[str]] | None:
    """Делит '/cmd <target> ...' на цель и оставшиеся токены; None при отсутствии цели."""
    parts = str(text or "").split()
    if len(parts) < 2:
        return None
    return parts[1], parts[2:]


def _parse_period_and_reason(
    rest: list[str], *, default: timedelta
) -> tuple[timedelta | None, bool, str]:
    """Первый токен-длительность (если есть) + причина из остальных слов.

    Возвращает (длительность, is_permanent, причина); без токена-длительности —
    (default, False, вся строка причины).
    """
    if rest:
        parsed = parse_duration_token(rest[0])
        if parsed is not None:
            duration, is_permanent = parsed
            return duration, is_permanent, " ".join(rest[1:]).strip()
    return default, False, " ".join(rest).strip()


async def _notify(bot: Any, tg_user_id: int, text: str) -> bool:
    """DM-уведомление цели; отказ не должен отменять уже применённую санкцию."""
    try:
        await bot.send_message(chat_id=tg_user_id, text=text)
        return True
    except Exception:
        logger.warning("Не удалось уведомить пользователя о санкции", exc_info=True)
        return False


def _target_guard_error(actor: Any, target: Any, *, action: str) -> str | None:
    """Запреты самонаказания и наказания владельцев (роль owner)."""
    if _field(target, "id") == _field(actor, "id"):
        return f"Нельзя применить {action} к самому себе."
    if str(_field(target, "role")) == "owner":
        return "Нельзя применить санкцию к владельцу (owner)."
    return None


@router.message(Command("warn"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_warn(message: Message, bot: Bot) -> None:
    """/warn @username [7d|12h|perm] <причина> — предупреждение админу (причина обязательна)."""
    if message.from_user is None:
        return
    logger.info(
        "[MODERATION] triggered user_id=%s chat_type=%s text=%r",
        message.from_user.id,
        getattr(message.chat, "type", None),
        message.text,
    )
    conn = get_conn()
    actor = await _actor_owner(conn, message.from_user.id)
    if actor is None:
        logger.warning('[MODERATION] actor not confirmed as owner/co_owner: user_id=%s text=%r', message.from_user.id, message.text)
        await message.answer('⛔ Не удалось подтвердить права владельца в базе. Посмотрите логи бота.')
        return
    parsed = _parse_target_and_rest(message.text or "")
    if parsed is None:
        await message.answer(
            "Использование: /warn @username [7d|12h|perm] <причина>\n"
            "Пример: /warn @SupportUser 7d Игнорирование тикетов."
        )
        return
    target_token, rest = parsed
    target = await _resolve_admin_target(conn, target_token, bot=bot)
    if target is None:
        await message.answer(
            f"Администратор {target_token} не найден в базе (искал по username, тегу и Telegram). "
            "Попробуйте указать #тег или числовой tg_id администратора."
        )
        return
    error = _target_guard_error(actor, target, action="предупреждение")
    if error:
        await message.answer(error)
        return
    duration, is_permanent, reason = _parse_period_and_reason(
        rest, default=timedelta(days=DEFAULT_WARN_PERIOD_DAYS)
    )
    if not reason:
        await message.answer("Причина предупреждения обязательна.")
        return

    expires_at = None if is_permanent else repo.moderation_now() + (duration or timedelta(0))
    warning = await repo.issue_admin_warning(
        conn,
        admin_id=int(_field(target, "id")),
        issued_by_admin_id=int(_field(actor, "id")),
        reason=reason,
        expires_at=expires_at,
    )
    await repo.log_moderation_action(
        conn,
        actor_admin_id=int(_field(actor, "id")),
        action="warn",
        target_type="admin",
        target_admin_id=int(_field(target, "id")),
        target_tg_user_id=int(_field(target, "tg_user_id")),
        reason=reason,
    )
    active_count = await repo.count_active_admin_warnings(conn, int(_field(target, "id")))
    tag = format_display_tag(_field(target, "display_tag"))
    lines = [
        f"⚠️ Предупреждение выдано {tag}.",
        f"Причина: {reason}",
        f"Срок: до {format_moderation_datetime(_field(warning, 'expires_at'))}",
        f"Активных предупреждений: {active_count}",
    ]

    notify_text = (
        f"⚠️ Предупреждение от Администрации. Причина: {reason}. "
        f"Срок: до {format_moderation_datetime(_field(warning, 'expires_at'))}"
    )
    await _notify(bot, int(_field(target, "tg_user_id")), notify_text)

    if active_count >= WARN_DEACTIVATION_THRESHOLD and _field(target, "is_active", 1):
        if await _blocked_by_owner_protection(conn, target, deactivate=True):
            lines.append(
                "Деактивация пропущена: это последний владелец панели или env-владелец."
            )
        else:
            await repo.set_admin_active(conn, int(_field(target, "id")), False)
            returned = await repo.return_admin_tickets_to_pool(conn, int(_field(target, "id")))
            await repo.log_moderation_action(
                conn,
                actor_admin_id=int(_field(actor, "id")),
                action="auto_deactivate_after_warnings",
                target_type="admin",
                target_admin_id=int(_field(target, "id")),
                target_tg_user_id=int(_field(target, "tg_user_id")),
                reason=f"active_warnings={active_count}",
            )
            lines.append(
                f"🚫 {tag} автоматически деактивирован: {active_count} активных предупреждений. "
                f"В общий пул возвращено тикетов: {returned}."
            )
            await _notify(
                bot,
                int(_field(target, "tg_user_id")),
                "🚫 Ваша учётная запись администратора деактивирована: "
                f"{active_count} активных предупреждений.",
            )
    await message.answer("\n".join(lines))


@router.message(Command("unwarn"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_unwarn(message: Message, bot: Bot | None = None) -> None:
    """/unwarn @username — снимает все активные предупреждения админа."""
    if message.from_user is None:
        return
    logger.info(
        "[MODERATION] triggered user_id=%s chat_type=%s text=%r",
        message.from_user.id,
        getattr(message.chat, "type", None),
        message.text,
    )
    conn = get_conn()
    actor = await _actor_owner(conn, message.from_user.id)
    if actor is None:
        logger.warning('[MODERATION] actor not confirmed as owner/co_owner: user_id=%s text=%r', message.from_user.id, message.text)
        await message.answer('⛔ Не удалось подтвердить права владельца в базе. Посмотрите логи бота.')
        return
    parsed = _parse_target_and_rest(message.text or "")
    if parsed is None:
        await message.answer("Использование: /unwarn @username")
        return
    target_token, _rest = parsed
    target = await _resolve_admin_target(conn, target_token, bot=bot)
    if target is None:
        await message.answer(
            f"Администратор {target_token} не найден в базе (искал по username, тегу и Telegram). "
            "Попробуйте указать #тег или числовой tg_id администратора."
        )
        return
    cleared = 0
    for warning in await repo.list_active_admin_warnings(conn, int(_field(target, "id"))):
        if await repo.clear_admin_warning(conn, int(_field(warning, "id"))):
            cleared += 1
    await repo.log_moderation_action(
        conn,
        actor_admin_id=int(_field(actor, "id")),
        action="unwarn",
        target_type="admin",
        target_admin_id=int(_field(target, "id")),
        target_tg_user_id=int(_field(target, "tg_user_id")),
        reason=f"cleared={cleared}",
    )
    await message.answer(
        f"✅ Активные предупреждения сняты: {format_display_tag(_field(target, 'display_tag'))} "
        f"(снято: {cleared})."
    )


@router.message(Command("mute"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_mute(message: Message, bot: Bot) -> None:
    """///mute @username [24h|7d] [причина] — мут админа: без взятия тикетов и ответов, его тикеты в пул."""
    # Логирование: отслеживаем, ловит ли старый хендлер команды из группы
    print(f"LEGACY MUTE CAUGHT: chat_type={message.chat.type}, user_id={message.from_user.id if message.from_user else None}")
    if message.from_user is None:
        return
    # Если сообщение не из ЛС — немедленно отдаем управление следующему роутеру
    # (новому moderation_commands), чтобы избежать ошибки «только в LS».
    if message.chat.type != ChatType.PRIVATE:
        return
    logger.info(
        "[MODERATION] triggered user_id=%s chat_type=%s text=%r",
        message.from_user.id,
        getattr(message.chat, "type", None),
        message.text,
    )
    conn = get_conn()
    actor = await _actor_owner(conn, message.from_user.id)
    if actor is None:
        logger.warning('[MODERATION] actor not confirmed as owner/co_owner: user_id=%s text=%r', message.from_user.id, message.text)
        await message.answer('⛔ Не удалось подтвердить права владельца в базе. Посмотрите логи бота.')
        return
    parsed = _parse_target_and_rest(message.text or "")
    if parsed is None:
        await message.answer(
            "Использование: /mute @username [24h|7d] [причина]\nПример: /mute @SupportUser 1h Перегрузка."
        )
        return
    target_token, rest = parsed
    target = await _resolve_admin_target(conn, target_token, bot=bot)
    if target is None:
        await message.answer(
            f"Администратор {target_token} не найден в базе (искал по username, тегу и Telegram). "
            "Попробуйте указать #тег или числовой tg_id администратора."
        )
        return
    error = _target_guard_error(actor, target, action="мут")
    if error:
        await message.answer(error)
        return
    duration, is_permanent, reason = _parse_period_and_reason(
        rest, default=timedelta(hours=DEFAULT_MUTE_PERIOD_HOURS)
    )
    if is_permanent:
        await message.answer("Перманентный мут не поддерживается: укажите срок, например 24h или 7d.")
        return

    ends_at = repo.moderation_now() + (duration or timedelta(0))
    mute = await repo.create_admin_mute(
        conn,
        admin_id=int(_field(target, "id")),
        issued_by_admin_id=int(_field(actor, "id")),
        reason=reason,
        ends_at=ends_at,
    )
    returned = await repo.return_admin_tickets_to_pool(conn, int(_field(target, "id")))
    await repo.log_moderation_action(
        conn,
        actor_admin_id=int(_field(actor, "id")),
        action="mute",
        target_type="admin",
        target_admin_id=int(_field(target, "id")),
        target_tg_user_id=int(_field(target, "tg_user_id")),
        reason=reason,
    )
    tag = format_display_tag(_field(target, "display_tag"))
    text = (
        f"🔇 Мут выдан {tag} до {format_moderation_datetime(_field(mute, 'ends_at'))}.\n"
        f"В общий пул возвращено тикетов: {returned}."
    )
    if reason:
        text += f"\nПричина: {reason}"
    await _notify(
        bot,
        int(_field(target, "tg_user_id")),
        "🔇 Вам выдан мут Администрацией. "
        f"Срок: до {format_moderation_datetime(_field(mute, 'ends_at'))}."
        + (f" Причина: {reason}." if reason else ""),
    )
    await message.answer(text)


@router.message(Command("unmute"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_unmute(message: Message, bot: Bot | None = None) -> None:
    """/unmute @username — снимает активный мут админа."""
    if message.from_user is None:
        return
    logger.info(
        "[MODERATION] triggered user_id=%s chat_type=%s text=%r",
        message.from_user.id,
        getattr(message.chat, "type", None),
        message.text,
    )
    conn = get_conn()
    actor = await _actor_owner(conn, message.from_user.id)
    if actor is None:
        logger.warning('[MODERATION] actor not confirmed as owner/co_owner: user_id=%s text=%r', message.from_user.id, message.text)
        await message.answer('⛔ Не удалось подтвердить права владельца в базе. Посмотрите логи бота.')
        return
    parsed = _parse_target_and_rest(message.text or "")
    if parsed is None:
        await message.answer("Использование: /unmute @username")
        return
    target_token, _rest = parsed
    target = await _resolve_admin_target(conn, target_token, bot=bot)
    if target is None:
        await message.answer(
            f"Администратор {target_token} не найден в базе (искал по username, тегу и Telegram). "
            "Попробуйте указать #тег или числовой tg_id администратора."
        )
        return
    ended = await repo.end_admin_mutes(conn, int(_field(target, "id")))
    await repo.log_moderation_action(
        conn,
        actor_admin_id=int(_field(actor, "id")),
        action="unmute",
        target_type="admin",
        target_admin_id=int(_field(target, "id")),
        target_tg_user_id=int(_field(target, "tg_user_id")),
        reason=f"ended={ended}",
    )
    await message.answer(
        f"✅ Мут снят: {format_display_tag(_field(target, 'display_tag'))} (записей: {ended})."
    )


async def _resolve_user_tg_id(bot: Any, token: str) -> int | None:
    """tg_id обычного пользователя: число напрямую, @username — через разрешение Telegram."""
    token = str(token or "").strip()
    if token.lstrip("-").isdigit():
        return int(token)
    if token.startswith("@") and bot is not None:
        try:
            chat = await bot.get_chat(token)
        except Exception:
            logger.warning("Не удалось разрешить username пользователя %s", token, exc_info=True)
            return None
        chat_id = getattr(chat, "id", None)
        return int(chat_id) if isinstance(chat_id, int) else None
    return None


@router.message(Command("ban"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_ban_user(message: Message, bot: Bot) -> None:
    """/ban <tg_id|@username> [24h|perm] [причина] — бан пользователя: тишина и закрытие его тикетов."""
    if message.from_user is None:
        return
    logger.info(
        "[MODERATION] triggered user_id=%s chat_type=%s text=%r",
        message.from_user.id,
        getattr(message.chat, "type", None),
        message.text,
    )
    conn = get_conn()
    actor = await _actor_owner(conn, message.from_user.id)
    if actor is None:
        logger.warning('[MODERATION] actor not confirmed as owner/co_owner: user_id=%s text=%r', message.from_user.id, message.text)
        await message.answer('⛔ Не удалось подтвердить права владельца в базе. Посмотрите логи бота.')
        return
    parsed = _parse_target_and_rest(message.text or "")
    if parsed is None:
        await message.answer(
            "Использование: /ban <tg_id|@username> [24h|7d|perm] [причина]\n"
            "Пример: /ban 123456789 perm Реклама."
        )
        return
    target_token, rest = parsed
    tg_user_id = await _resolve_user_tg_id(bot, target_token)
    if tg_user_id is None:
        await message.answer(
            f"Пользователь {target_token} не найден. Для пользователей без записи в БД "
            "укажите числовой Telegram ID."
        )
        return
    if tg_user_id == message.from_user.id:
        await message.answer("Нельзя забанить самого себя.")
        return
    if await repo.get_admin_by_tg_id(conn, tg_user_id) is not None:
        await message.answer(
            "Этот Telegram ID принадлежит администратору. Для администраторов используйте /ban_admin."
        )
        return
    duration, is_permanent, reason = _parse_period_and_reason(rest, default=timedelta(0))
    # Без явного срока /ban означает перманентный бан (в т.ч. только причина без длительности).
    if not rest or parse_duration_token(rest[0]) is None:
        is_permanent = True
        duration = None
        reason = " ".join(rest).strip()
    elif is_permanent:
        reason = " ".join(rest[1:]).strip()
    expires_at = None if is_permanent else repo.moderation_now() + (duration or timedelta(0))
    user = await repo.set_user_ban(conn, tg_user_id, reason=reason, expires_at=expires_at)
    closed = await repo.close_open_tickets_by_user(conn, int(_field(user, "id")))
    await repo.log_moderation_action(
        conn,
        actor_admin_id=int(_field(actor, "id")),
        action="ban_user",
        target_type="user",
        target_tg_user_id=tg_user_id,
        reason=reason,
    )
    until = "постоянно" if expires_at is None else format_moderation_datetime(repo.format_db_datetime(expires_at))
    await message.answer(
        f"🚫 Пользователь {tg_user_id} забанен (срок: {until}).\n"
        f"Закрыто его открытых тикетов: {closed}."
        + (f"\nПричина: {reason}" if reason else "")
    )


@router.message(Command("unblock_spam"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter())
async def cmd_unblock_spam(message: Message) -> None:
    """/unblock_spam <tg_id> — снимает блок анти-спама и сбрасывает счётчик тикетов.

    Доступно только активным owner/co_owner из БД (IsOwnerFilter).
    """
    if message.from_user is None:
        return
    conn = get_conn()
    actor = await repo.get_admin_by_tg_id(conn, message.from_user.id)
    if actor is None:
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /unblock_spam <tg_id>")
        return
    target_tg_id = int(parts[1])
    ticket_spam.unblock(target_tg_id)
    await repo.log_moderation_action(
        conn,
        actor_admin_id=int(_field(actor, "id")),
        action="unblock_spam",
        target_type="user",
        target_tg_user_id=target_tg_id,
        reason="manual unlock by admin",
    )
    logger.info(
        "[MODERATION] unblock_spam by admin_id=%s target_tg_id=%s",
        _field(actor, "id"),
        target_tg_id,
    )
    await message.answer(
        f"✅ Блок анти-спама снят для user_id {target_tg_id}. "
        "Счётчик тикетов сброшен, новый тикет разрешён."
    )


@router.message(Command("unban"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_unban_user(message: Message, bot: Bot) -> None:
    """/unban <tg_id|@username> — снимает бан пользователя."""
    if message.from_user is None:
        return
    logger.info(
        "[MODERATION] triggered user_id=%s chat_type=%s text=%r",
        message.from_user.id,
        getattr(message.chat, "type", None),
        message.text,
    )
    conn = get_conn()
    actor = await _actor_owner(conn, message.from_user.id)
    if actor is None:
        logger.warning('[MODERATION] actor not confirmed as owner/co_owner: user_id=%s text=%r', message.from_user.id, message.text)
        await message.answer('⛔ Не удалось подтвердить права владельца в базе. Посмотрите логи бота.')
        return
    parsed = _parse_target_and_rest(message.text or "")
    if parsed is None:
        await message.answer("Использование: /unban <tg_id|@username>")
        return
    target_token, _rest = parsed
    tg_user_id = await _resolve_user_tg_id(bot, target_token)
    if tg_user_id is None:
        await message.answer(f"Пользователь {target_token} не найден.")
        return
    user = await repo.clear_user_ban(conn, tg_user_id)
    if user is None:
        await message.answer(f"Пользователь {target_token} в базе не найден.")
        return
    await repo.log_moderation_action(
        conn,
        actor_admin_id=int(_field(actor, "id")),
        action="unban_user",
        target_type="user",
        target_tg_user_id=tg_user_id,
        reason="",
    )
    await message.answer(f"✅ Бан снят: пользователь {tg_user_id}.")


@router.message(Command("ban_admin"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_ban_admin(message: Message, bot: Bot) -> None:
    """/ban_admin @username [причина] — деактивирует админа (is_active=0), его тикеты возвращаются в пул."""
    if message.from_user is None:
        return
    logger.info(
        "[MODERATION] triggered user_id=%s chat_type=%s text=%r",
        message.from_user.id,
        getattr(message.chat, "type", None),
        message.text,
    )
    conn = get_conn()
    actor = await _actor_owner(conn, message.from_user.id)
    if actor is None:
        logger.warning('[MODERATION] actor not confirmed as owner/co_owner: user_id=%s text=%r', message.from_user.id, message.text)
        await message.answer('⛔ Не удалось подтвердить права владельца в базе. Посмотрите логи бота.')
        return
    parsed = _parse_target_and_rest(message.text or "")
    if parsed is None:
        await message.answer("Использование: /ban_admin @username [причина]")
        return
    target_token, rest = parsed
    reason = " ".join(rest).strip()
    target = await _resolve_admin_target(conn, target_token, bot=bot)
    if target is None:
        await message.answer(
            f"Администратор {target_token} не найден в базе (искал по username, тегу и Telegram). "
            "Попробуйте указать #тег или числовой tg_id администратора."
        )
        return
    error = _target_guard_error(actor, target, action="бан")
    if error:
        await message.answer(error)
        return
    if int(_field(target, "tg_user_id")) in settings.owner_ids:
        await message.answer("Нельзя забанить владельца из OWNER_IDS.")
        return
    if await _blocked_by_owner_protection(conn, target, deactivate=True):
        await message.answer("Нельзя деактивировать последнего владельца панели.")
        return
    admin_id = int(_field(target, "id"))
    await repo.set_admin_active(conn, admin_id, False)
    returned = await repo.return_admin_tickets_to_pool(conn, admin_id)
    await repo.log_moderation_action(
        conn,
        actor_admin_id=int(_field(actor, "id")),
        action="ban_admin",
        target_type="admin",
        target_admin_id=admin_id,
        target_tg_user_id=int(_field(target, "tg_user_id")),
        reason=reason,
    )
    tag = format_display_tag(_field(target, "display_tag"))
    await _notify(
        bot,
        int(_field(target, "tg_user_id")),
        "🚫 Ваша учётная запись администратора деактивирована Администрацией."
        + (f" Причина: {reason}." if reason else ""),
    )
    await message.answer(
        f"🚫 {tag} деактивирован (бан администратора).\n"
        f"В общий пул возвращено тикетов: {returned}."
        + (f"\nПричина: {reason}" if reason else "")
    )


@router.message(Command("warn", "unwarn", "mute", "unmute", "ban", "unban", "ban_admin"))
async def cmd_moderation_wrong_chat(message: Message) -> None:
    """Fallback: команды модерации не прошли owner-фильтры (не ЛС или нет роли owner).

    Регистрируется последним в роутере: срабатывает только если основной
    хендлер отклонён фильтрами. Обычным пользователям — тишина (изоляция),
    владельцу — подсказка вместо молчания.
    """
    if message.from_user is None:
        return
    chat_type = getattr(message.chat, "type", None)
    logger.info(
        "[MODERATION] command rejected by owner filters user_id=%s chat_type=%s text=%r",
        message.from_user.id,
        chat_type,
        message.text,
    )
    try:
        conn = get_conn()
    except RuntimeError:
        return
    actor = await _actor_owner(conn, message.from_user.id)
    if actor is None:
        if message.from_user.id in settings.owner_ids:
            logger.warning(
                "[MODERATION] env-owner %s has no owner record in DB (bot not restarted after seed?)",
                message.from_user.id,
            )
            await message.answer(
                "⛔ Вы указаны в OWNER_IDS, но записи владельца в базе нет. "
                "Перезапустите бота и попробуйте снова."
            )
        return
    # Если сообщение не из ЛС — НЕ отвечаем (уже есть новый роутер moderation_commands
    # для групп, команды будут обработаны им или отклонены правильным способом).
    # Старый хендлер не должен отдавать ответ «только в LS» в группах.
    if chat_type != ChatType.PRIVATE:
        return
    await message.answer(
        "Команды модерации (/warn, /mute, /ban) работают только в личных сообщениях с ботом."
    )

