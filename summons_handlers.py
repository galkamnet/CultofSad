"""Хендлеры срочных созывов: команда /call и inline-кнопки карточек созыва."""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

import repositories as repo
import summons as summons_service
from database import get_conn
from middleware import IsAdminCommandAllowed
from models import format_display_tag
from owner_handlers import IsOwnerFilter, _panel_admin
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="summons")


async def _answer_callback(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("Не удалось подтвердить summons-callback %s", callback.id, exc_info=True)


def _part_int(parts: list[str], index: int) -> int | None:
    if index >= len(parts):
        return None
    try:
        return int(parts[index])
    except ValueError:
        return None


async def _summons_status_text(conn: Any, summons: Any) -> str:
    status = str(_field(summons, "status", ""))
    if status == "claimed":
        claimed_by = _field(summons, "claimed_by_admin_id")
        admin = await repo.get_admin_by_id(conn, claimed_by) if claimed_by else None
        tag = _field(admin, "display_tag") if admin is not None else "другим администратором"
        return f"Созыв уже принят {format_display_tag(tag)}"
    if status == "expired":
        return "Созыв истёк и больше недоступен."
    if status == "cancelled":
        return "Созыв отменён."
    return "Созыв недоступен."


async def _initiate_summons(
    bot: Bot,
    conn: Any,
    *,
    initiator_admin: Any,
    ticket: Any,
    reason: str | None,
) -> summons_service.SummonsResult:
    details = await repo.get_ticket_details(conn, int(_field(ticket, "id"))) or ticket
    return await summons_service.create_summons(
        conn,
        bot,
        initiator_admin=initiator_admin,
        ticket=details,
        reason=reason,
    )


@router.message(Command("call"), IsOwnerFilter())
async def call_command(message: Message, bot: Bot) -> None:
    """/call <ticket_public_ref> [причина] — создаёт срочный созыв (owner/co_owner)."""
    if message.from_user is None:
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2:
        await message.answer("Использование: /call <ticket_public_ref> [причина]")
        return
    try:
        conn = get_conn()
    except RuntimeError:
        return
    initiator = await _panel_admin(conn, message.from_user.id)
    if initiator is None:
        return
    ticket = await repo.get_ticket_by_public_ref(conn, parts[1].strip())
    if ticket is None:
        await message.answer("Тикет не найден.")
        return
    reason = parts[2].strip() if len(parts) > 2 else None
    result = await _initiate_summons(
        bot, conn, initiator_admin=initiator, ticket=ticket, reason=reason or None
    )
    await message.answer(result.message)


@router.callback_query(F.data.startswith("summons:create:"), IsOwnerFilter())
async def summons_create_callback(callback: CallbackQuery, bot: Bot) -> None:
    """Кнопка «Созвать дежурных» в карточке тикета (owner/co_owner)."""
    if callback.from_user is None or callback.data is None:
        return
    parts = callback.data.split(":")
    ticket_id = _part_int(parts, 2)
    if ticket_id is None:
        await _answer_callback(callback, "Некорректный ID тикета.", show_alert=True)
        return
    try:
        conn = get_conn()
    except RuntimeError:
        await _answer_callback(callback, "⛔ Access denied", show_alert=True)
        return
    initiator = await _panel_admin(conn, callback.from_user.id)
    if initiator is None:
        return
    if not await repo.try_mark_summons_callback(
        conn,
        callback.id,
        ticket_id=ticket_id,
        action="create",
        admin_id=int(_field(initiator, "id")),
    ):
        await _answer_callback(callback, "Действие уже обработано.")
        return
    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None:
        await _answer_callback(callback, "Тикет не найден.", show_alert=True)
        return
    result = await _initiate_summons(
        bot, conn, initiator_admin=initiator, ticket=ticket, reason=None
    )
    await _answer_callback(callback, result.message, show_alert=not result.ok)


@router.callback_query(F.data.startswith("summons:"), IsAdminCommandAllowed())
async def summons_callback(callback: CallbackQuery, bot: Bot) -> None:
    """Принять / Отказаться / Отменить созыв с идемпотентностью и проверкой получателя."""
    if callback.from_user is None or callback.data is None:
        return
    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    summons_id = _part_int(parts, 2)
    if summons_id is None:
        await _answer_callback(callback, "Некорректный ID созыва.", show_alert=True)
        return

    try:
        conn = get_conn()
    except RuntimeError:
        await _answer_callback(callback, "⛔ Access denied", show_alert=True)
        return
    actor = await repo.get_admin_by_tg_id(conn, callback.from_user.id)
    if actor is None or not _field(actor, "is_active", 1):
        return

    summons = await repo.get_summons_by_id(conn, summons_id)
    if summons is None:
        await _answer_callback(callback, "Созыв не найден.", show_alert=True)
        return

    if action == "create":
        await _answer_callback(
            callback,
            "Создать созыв может только владелец или совладелец.",
            show_alert=True,
        )
        return

    if not await repo.try_mark_summons_callback(
        conn,
        callback.id,
        ticket_id=int(_field(summons, "ticket_id")),
        action=action,
        admin_id=int(_field(actor, "id")),
    ):
        await _answer_callback(callback, "Действие уже обработано.")
        return

    if action == "cancel":
        panel_admin = await _panel_admin(conn, callback.from_user.id)
        if panel_admin is None:
            await _answer_callback(callback, "⛔ Access denied", show_alert=True)
            return
        if str(_field(summons, "status")) != "pending":
            await _answer_callback(callback, await _summons_status_text(conn, summons), show_alert=True)
            return
        cancelled = await repo.cancel_summons(conn, summons_id)
        if cancelled is None:
            await _answer_callback(callback, await _summons_status_text(conn, summons), show_alert=True)
            return
        await summons_service.edit_summons_cards(bot, conn, summons_id, summons_service.cancelled_text())
        await _answer_callback(callback, "Созыв отменён.")
        return

    recipient = await repo.get_summons_recipient(conn, summons_id, int(_field(actor, "id")))
    if recipient is None:
        await _answer_callback(callback, "Этот созыв не адресован вам.", show_alert=True)
        return

    if action == "decline":
        if str(_field(summons, "status")) != "pending":
            await _answer_callback(callback, await _summons_status_text(conn, summons), show_alert=True)
            return
        declined = await repo.decline_summons_recipient(conn, summons_id, int(_field(actor, "id")))
        if declined is None:
            await _answer_callback(callback, "Действие уже обработано.")
            return
        if callback.message is not None and hasattr(callback.message, "edit_text"):
            try:
                await callback.message.edit_text(summons_service.declined_text(), reply_markup=None)
            except Exception:
                logger.debug("Не удалось обновить карточку отказа созыва %s", summons_id, exc_info=True)
        await _answer_callback(callback, "Вы отказались от созыва.")
        return

    if action != "accept":
        await _answer_callback(callback, "Неизвестное действие созыва.", show_alert=True)
        return

    if str(_field(summons, "status")) != "pending":
        await _answer_callback(callback, await _summons_status_text(conn, summons), show_alert=True)
        return
    duty_status = await repo.get_admin_duty_status(conn, int(_field(actor, "id")))
    if duty_status != "available":
        await _answer_callback(callback, "Вы сейчас недоступны для созыва.", show_alert=True)
        return

    claimed = await repo.claim_summons(conn, summons_id, int(_field(actor, "id")))
    if claimed is None:
        fresh = await repo.get_summons_by_id(conn, summons_id)
        if fresh is not None and _field(fresh, "claimed_by_admin_id") == _field(actor, "id"):
            await _answer_callback(callback, "Тикет уже у вас.")
        elif fresh is not None:
            await _answer_callback(callback, await _summons_status_text(conn, fresh), show_alert=True)
        else:
            await _answer_callback(callback, "Созыв недоступен.", show_alert=True)
        return

    ticket_id = int(_field(summons, "ticket_id"))
    try:
        await repo.log_admin_activity(
            conn,
            int(_field(actor, "id")),
            "take_ticket",
            ticket_id=ticket_id,
            message_id=getattr(callback.message, "message_id", None),
        )
    except Exception:
        logger.warning("Не удалось записать активность взятия созыва %s", summons_id, exc_info=True)

    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is not None:
        user_tg_id = _field(ticket, "user_tg_id")
        tag = _field(actor, "display_tag")
        notification_text = (
            f"Ваш тикет взял в работу администратор {format_display_tag(tag)}.\n"
            f"CULT OF THE SAD ➜ {format_display_tag(tag)}"
        )
        try:
            sent = await bot.send_message(chat_id=user_tg_id, text=notification_text)
            await repo.insert_message(
                conn,
                ticket_id=ticket_id,
                sender_type="system",
                tg_chat_id=user_tg_id,
                tg_message_id=sent.message_id,
                kind="text",
                text=notification_text,
            )
        except Exception:
            logger.warning(
                "Не удалось уведомить пользователя о принятии созыва %s; назначение сохранено",
                summons_id,
                exc_info=True,
            )

    await summons_service.edit_summons_cards(
        bot,
        conn,
        summons_id,
        summons_service.accepted_text(_field(actor, "display_tag")),
    )
    await _answer_callback(callback, "Вы приняли вызов.")
