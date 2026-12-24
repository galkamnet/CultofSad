"""Авто-закрытие неактивных тикетов.

Сценарий: последним в тикете ответил администратор, пользователь молчит
`INACTIVE_TICKET_DAYS` дней. Бот спрашивает активных owner/co_owner, закрывать
ли тикет, и через `INACTIVE_TICKET_GRACE_HOURS` часов закрывает его сам, если
никто не ответил. Фактическое закрытие переводит тикет в closed, сохраняет
историю messages и обновляет карточку в админ-группе.
"""

from __future__ import annotations

import asyncio
import logging
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

import repositories as repo
from config import settings
from database import get_conn
from handlers import _ticket_card_text
from models import format_display_tag
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="inactive_tickets")

OWNER_ROLES = {"owner", "co_owner"}
CHECK_INTERVAL_SECONDS = 15 * 60


def _now_ts() -> int:
    return int(time.time())


def _plural_days(days: int) -> str:
    """Русская форма количества дней: 1 день, 2-4 дня, 5+ дней (11-19 -> дней)."""
    days = int(days)
    if 11 <= days % 100 <= 19:
        return f"{days} дней"
    if days % 10 == 1:
        return f"{days} день"
    if 2 <= days % 10 <= 4:
        return f"{days} дня"
    return f"{days} дней"


def _grace_phrase(hours: int) -> str:
    """Срок ожидания для текстов: 72 часа -> '3 дня', 24 -> '1 день'."""
    hours = int(hours)
    if hours % 24 == 0:
        return _plural_days(hours // 24)
    if 11 <= hours % 100 <= 19:
        return f"{hours} часов"
    if hours % 10 == 1:
        return f"{hours} час"
    if 2 <= hours % 10 <= 4:
        return f"{hours} часа"
    return f"{hours} часов"


def _public_ref(ticket) -> str:
    return str(_field(ticket, "public_ref", "—"))


def _category_name(ticket) -> str:
    return str(
        _field(ticket, "category_name")
        or _field(ticket, "category_slug")
        or "—"
    )


def _assignee(ticket) -> str:
    tag = _field(ticket, "assigned_admin_tag")
    return format_display_tag(tag) if tag else "Не назначен"


async def is_inactive_owner(tg_user_id: int) -> bool:
    """Активный owner/co_owner из БД или Telegram ID из OWNER_IDS."""
    if int(tg_user_id) in {int(owner_id) for owner_id in settings.owner_ids}:
        return True
    try:
        conn = get_conn()
    except RuntimeError:
        return False
    admin = await repo.get_admin_by_tg_id(conn, int(tg_user_id))
    return bool(
        admin is not None
        and _field(admin, "role") in OWNER_ROLES
        and _field(admin, "is_active", 1)
    )


async def get_owner_recipients(conn) -> list[int]:
    """Активные owner/co_owner из БД, дополненные OWNER_IDS из env."""
    recipients = {int(owner_id) for owner_id in settings.owner_ids}
    for owner_tg_id in await repo.list_active_owner_tg_ids(conn):
        recipients.add(int(owner_tg_id))
    return sorted(recipients)


def build_prompt_text(ticket) -> str:
    """Текст запроса владельцам по неактивному тикету."""
    days = settings.inactive_ticket_days
    grace = settings.inactive_ticket_grace_hours
    return (
        f"⏳ Неактивный тикет #{_public_ref(ticket)}\n"
        f"Категория: {_category_name(ticket)}\n"
        f"Ответственный: {_assignee(ticket)}\n\n"
        f"Последний ответ админа был более {_plural_days(days)} назад, пользователь молчит.\n\n"
        f"Закрыть этот тикет? (Если не ответить, он закроется автоматически "
        f"через {_grace_phrase(grace)})."
    )


def build_prompt_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✅ Закрыть сейчас", callback_data=f"inact:close:{int(ticket_id)}"
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="❌ Оставить открытым", callback_data=f"inact:keep:{int(ticket_id)}"
        )
    )
    return builder.as_markup()


def build_user_close_text(ticket) -> str:
    days = settings.inactive_ticket_days
    return (
        f"🕊 Мы не получили от тебя ответа в течение {_plural_days(days)}, поэтому закрыли "
        f"обращение #{_public_ref(ticket)}.\n"
        "Если снова понадобится поддержка — мы всегда рядом, просто создай новое "
        "обращение."
    )


def build_manual_closed_text(ticket) -> str:
    return f"✅ Тикет #{_public_ref(ticket)} закрыт по неактивности."


def build_already_closed_text(ticket) -> str:
    return f"ℹ️ Тикет #{_public_ref(ticket)} уже закрыт."


def build_auto_closed_text(ticket) -> str:
    hours = settings.inactive_ticket_grace_hours
    return (
        f"⏰ Тикет #{_public_ref(ticket)} закрыт автоматически "
        f"по истечении {_grace_phrase(hours)}."
    )


def build_kept_text(ticket) -> str:
    days = settings.inactive_ticket_days
    return (
        f"❌ Тикет #{_public_ref(ticket)} оставлен открытым "
        f"(повторная проверка через {_plural_days(days)})."
    )


def build_resumed_text(ticket) -> str:
    return f"✅ Тикет #{_public_ref(ticket)} снова активен: пользователь ответил."


def build_resumed_admin_text(ticket) -> str:
    return f"✅ Тикет #{_public_ref(ticket)} снова активен: администратор ответил."


async def _safe_callback_answer(
    callback: CallbackQuery, text: str, *, show_alert: bool = False
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("[INACTIVE] callback answer failed", exc_info=True)


async def send_owner_prompts(
    bot: Bot, conn, ticket, recipients: list[int], now_ts: int
) -> int:
    """Отправляет запрос всем владельцам; фиксирует факт отправки даже без получателей."""
    ticket_id = int(_field(ticket, "id"))
    text = build_prompt_text(ticket)
    markup = build_prompt_keyboard(ticket_id)
    delivered = 0
    for chat_id in recipients:
        try:
            sent = await bot.send_message(
                chat_id=int(chat_id), text=text, reply_markup=markup
            )
        except TelegramAPIError:
            logger.warning(
                "[INACTIVE] prompt delivery failed ticket=%s chat=%s",
                ticket_id,
                chat_id,
                exc_info=True,
            )
            continue
        await repo.add_inactive_prompt_message(
            conn,
            ticket_id=ticket_id,
            chat_id=int(chat_id),
            message_id=int(sent.message_id),
        )
        delivered += 1
    if delivered == 0:
        logger.warning(
            "[INACTIVE] нет получателей для тикета %s: автозакрытие через %s ч",
            ticket_id,
            settings.inactive_ticket_grace_hours,
        )
    await repo.mark_inactive_prompt_sent(conn, ticket_id, now_ts)
    logger.info(
        "[INACTIVE] prompt sent ticket=%s recipients=%s/%s",
        ticket_id,
        delivered,
        len(recipients),
    )
    return delivered


async def edit_prompt_messages(bot: Bot, conn, ticket_id: int, text: str) -> None:
    """Синхронно обновляет сообщения с кнопками у всех владельцев."""
    rows = await repo.list_inactive_prompt_messages(conn, ticket_id)
    for row in rows:
        chat_id = int(_field(row, "chat_id"))
        message_id = int(_field(row, "message_id"))
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=None,
            )
        except TelegramAPIError:
            logger.debug(
                "[INACTIVE] prompt edit failed ticket=%s chat=%s message=%s",
                ticket_id,
                chat_id,
                message_id,
                exc_info=True,
            )
    await repo.clear_inactive_prompt_messages(conn, ticket_id)


async def resume_inactive_state(bot: Bot, conn, ticket, text: str | None = None) -> None:
    """Сбрасывает ожидание по тикету и убирает кнопки из старых запросов."""
    ticket_id = int(_field(ticket, "id"))
    await repo.clear_inactive_state(conn, ticket_id)
    await edit_prompt_messages(
        bot, conn, ticket_id, text or build_resumed_text(ticket)
    )


async def update_ticket_card(bot: Bot, conn, ticket) -> None:
    """Обновляет карточку в админ-группе: статус «Закрыт» без активных кнопок."""
    ticket_id = int(_field(ticket, "id"))
    card = await repo.get_ticket_card_message(conn, ticket_id)
    if card is None:
        logger.warning("[INACTIVE] card mapping not found ticket=%s", ticket_id)
        return
    access_tags = None
    category_id = _field(ticket, "category_id")
    if category_id is not None:
        admins = await repo.get_admins_by_category(
            conn, int(category_id), include_universal=True
        )
        access_tags = [
            _field(admin, "display_tag")
            for admin in admins
            if _field(admin, "is_active", 1)
        ]
    card_text = _ticket_card_text(
        ticket,
        category_name=_field(ticket, "category_name"),
        access_tags=access_tags,
    )
    try:
        await bot.edit_message_text(
            chat_id=int(_field(card, "tg_group_chat_id")),
            message_id=int(_field(card, "tg_group_message_id")),
            text=card_text,
            reply_markup=None,
            parse_mode="HTML",
        )
    except TelegramAPIError:
        logger.warning(
            "[INACTIVE] card update failed ticket=%s", ticket_id, exc_info=True
        )


async def close_inactive_ticket(
    bot: Bot, conn, ticket, result_text: str | None = None
) -> bool:
    """Единое закрытие по неактивности: БД, уведомление, карточка, сообщения владельцам."""
    ticket_id = int(_field(ticket, "id"))
    closed = await repo.close_ticket_with_reason(conn, ticket_id, "inactive_timeout")
    if closed is None:
        return False

    details = await repo.get_ticket_details(conn, ticket_id) or ticket
    user_tg_id = _field(details, "user_tg_id")
    if user_tg_id is not None:
        try:
            sent = await bot.send_message(
                chat_id=int(user_tg_id), text=build_user_close_text(details)
            )
        except TelegramAPIError:
            logger.warning(
                "[INACTIVE] user notify failed ticket=%s user=%s",
                ticket_id,
                user_tg_id,
                exc_info=True,
            )
        else:
            try:
                await repo.insert_message(
                    conn,
                    ticket_id=ticket_id,
                    sender_type="system",
                    tg_chat_id=int(user_tg_id),
                    tg_message_id=int(sent.message_id),
                    kind="text",
                    text="Тикет закрыт по неактивности.",
                )
            except Exception:
                logger.warning(
                    "[INACTIVE] history write failed ticket=%s", ticket_id, exc_info=True
                )

    await update_ticket_card(bot, conn, details)
    # Правки сообщений владельцам делаем до сброса состояния: таблица
    # inactive_ticket_prompts — единственный источник ссылок на эти сообщения.
    try:
        await edit_prompt_messages(
            bot,
            conn,
            ticket_id,
            result_text or build_manual_closed_text(ticket),
        )
    except Exception:
        logger.exception(
            "[INACTIVE] prompt edit failed ticket=%s", ticket_id
        )
    await repo.clear_inactive_prompt_messages(conn, ticket_id)
    await repo.clear_inactive_state(conn, ticket_id)
    logger.info("[INACTIVE] ticket closed ticket=%s", ticket_id)
    return True


async def run_inactive_ticket_cycle(bot: Bot, *, now_ts: int | None = None) -> dict:
    """Один цикл: автозакрытие просроченных и новые запросы владельцам."""
    conn = get_conn()
    now = _now_ts() if now_ts is None else int(now_ts)
    recipients = await get_owner_recipients(conn)

    auto_closed = 0
    resumed = 0
    due = await repo.fetch_inactive_tickets_due_for_close(
        conn, now, settings.inactive_ticket_grace_hours
    )
    for ticket in due:
        ticket_id = int(_field(ticket, "id"))
        prompt_at = int(_field(ticket, "inactive_prompt_sent_at") or 0)
        user_replied = (
            await repo.has_user_message_after(conn, ticket_id, prompt_at)
            if prompt_at
            else False
        )
        admin_replied = (
            await repo.has_admin_message_after(conn, ticket_id, prompt_at)
            if prompt_at
            else False
        )
        if prompt_at and (user_replied or admin_replied):
            await repo.reset_inactive_prompt(conn, ticket_id)
            text = (
                build_resumed_text(ticket)
                if user_replied
                else build_resumed_admin_text(ticket)
            )
            await edit_prompt_messages(bot, conn, ticket_id, text)
            resumed += 1
            continue
        if await close_inactive_ticket(
            bot, conn, ticket, build_auto_closed_text(ticket)
        ):
            auto_closed += 1
        else:
            await repo.clear_inactive_state(conn, ticket_id)
            await edit_prompt_messages(
                bot, conn, ticket_id, build_already_closed_text(ticket)
            )

    prompted = 0
    candidates = await repo.fetch_inactive_tickets_for_prompt(
        conn, now, settings.inactive_ticket_days
    )
    for ticket in candidates:
        await send_owner_prompts(bot, conn, ticket, recipients, now)
        prompted += 1

    if prompted or auto_closed or resumed:
        logger.info(
            "[INACTIVE] cycle done prompted=%s auto_closed=%s resumed=%s",
            prompted,
            auto_closed,
            resumed,
        )
    return {"prompted": prompted, "auto_closed": auto_closed, "resumed": resumed}


async def inactive_tickets_task(bot: Bot) -> None:
    """Фоновая задача: проверка неактивных тикетов каждые 15 минут."""
    while True:
        try:
            await run_inactive_ticket_cycle(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[INACTIVE] cycle failed")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


@router.callback_query(F.data.startswith("inact:"))
async def inactive_callback(callback: CallbackQuery, bot: Bot) -> None:
    """Кнопки владельца: закрыть сейчас / оставить открытым."""
    if callback.from_user is None or callback.data is None:
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[0] != "inact" or parts[1] not in {"close", "keep"}:
        return
    try:
        ticket_id = int(parts[2])
    except ValueError:
        return

    if not await is_inactive_owner(callback.from_user.id):
        await _safe_callback_answer(callback, "Нет доступа.", show_alert=True)
        return

    conn = get_conn()
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _safe_callback_answer(callback, "Уже обработано.")
        return

    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None:
        await _safe_callback_answer(callback, "Тикет не найден.", show_alert=True)
        return

    public_ref = _public_ref(ticket)
    if str(_field(ticket, "status")) == "closed":
        await repo.clear_inactive_state(conn, ticket_id)
        text = f"ℹ️ Тикет #{public_ref} уже закрыт."
        await edit_prompt_messages(bot, conn, ticket_id, text)
        await _safe_callback_answer(
            callback, "Тикет уже закрыт или возобновлён.", show_alert=True
        )
        return
    prompt_at = int(_field(ticket, "inactive_prompt_sent_at") or 0)
    if prompt_at == 0:
        text = f"ℹ️ Запрос по тикету #{public_ref} уже неактуален."
        await edit_prompt_messages(bot, conn, ticket_id, text)
        await _safe_callback_answer(callback, text, show_alert=True)
        return
    user_replied = await repo.has_user_message_after(conn, ticket_id, prompt_at)
    admin_replied = await repo.has_admin_message_after(conn, ticket_id, prompt_at)
    if str(_field(ticket, "status")) == "closed" or user_replied or admin_replied:
        if user_replied or admin_replied:
            await repo.reset_inactive_prompt(conn, ticket_id)
            text = (
                build_resumed_text(ticket)
                if user_replied
                else build_resumed_admin_text(ticket)
            )
        else:
            await repo.clear_inactive_state(conn, ticket_id)
            text = f"ℹ️ Тикет #{public_ref} уже закрыт."
        await edit_prompt_messages(bot, conn, ticket_id, text)
        await _safe_callback_answer(
            callback, "Тикет уже закрыт или возобновлён.", show_alert=True
        )
        return

    if parts[1] == "close":
        if not await close_inactive_ticket(
            bot, conn, ticket, build_manual_closed_text(ticket)
        ):
            await repo.clear_inactive_state(conn, ticket_id)
            await edit_prompt_messages(
                bot, conn, ticket_id, build_already_closed_text(ticket)
            )
            await _safe_callback_answer(
                callback, f"Тикет #{public_ref} уже закрыт.", show_alert=True
            )
            return
        await _safe_callback_answer(callback, f"Тикет #{public_ref} закрыт.")
        return

    until = _now_ts() + settings.inactive_ticket_days * 86400
    await repo.snooze_inactive_ticket(conn, ticket_id, until)
    await edit_prompt_messages(bot, conn, ticket_id, build_kept_text(ticket))
    await _safe_callback_answer(
        callback, f"Тикет #{public_ref} оставлен открытым."
    )
