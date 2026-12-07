"""Сервис срочных созывов: создание, атомарный захват, эскалации и retry-очередь."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import repositories as repo
from database import get_conn
from models import format_display_tag
from utils import _field

logger = logging.getLogger(__name__)

SUMMONS_RECIPIENT_LIMIT = 25
SUMMONS_SEND_DELAY_SECONDS = 0.35
SUMMONS_COOLDOWN_SECONDS = 120
SUMMONS_EXPIRES_SECONDS = 900
ESCALATION_THRESHOLDS = {1: 180, 2: 300, 3: 420}
ESCALATION_SEND_DELAY_SECONDS = 0.05

# (due_monotonic, summons_id, admin_id) — retry только для TelegramRetryAfter.
_RETRY_QUEUE: list[tuple[float, int, int]] = []


@dataclass
class SummonsResult:
    ok: bool
    message: str
    summons: Any | None = None
    sent_count: int = 0


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _format_time(value: Any) -> str:
    parsed = _parse_dt(value)
    return parsed.strftime("%H:%M") if parsed else str(value or "—")


def summons_keyboard(summons_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Принять вызов", callback_data=f"summons:accept:{summons_id}"),
                InlineKeyboardButton(text="Отказаться", callback_data=f"summons:decline:{summons_id}"),
            ]
        ]
    )


def _summons_card_text(summons: Any, ticket: Any) -> str:
    public_ref = _field(ticket, "public_ref") or _field(summons, "ticket_id")
    category = (
        _field(ticket, "category_name")
        or _field(ticket, "category_slug")
        or _field(summons, "category_id")
        or "—"
    )
    reason = _field(summons, "reason") or "не указана"
    priority = _field(summons, "priority", "high") or "high"
    return (
        "🚨 <b>Срочный созыв</b>\n\n"
        f"Тикет: <code>{html.escape(str(public_ref))}</code>\n"
        f"Категория: {html.escape(str(category))}\n"
        f"Приоритет: {html.escape(str(priority))}\n"
        f"Причина: {html.escape(str(reason))}\n"
        f"Отклик до: {_format_time(_field(summons, 'expires_at'))}"
    )


def accepted_text(display_tag: Any) -> str:
    return f"✅ Созыв принят <code>{html.escape(format_display_tag(display_tag))}</code>"


def declined_text() -> str:
    return "❌ Ты отказался от созыва."


def expired_text() -> str:
    return "⏰ Созыв завершён: никто не принял вызов."


def cancelled_text() -> str:
    return "❌ Созыв отменён."


async def _send_summons_card(
    bot: Bot,
    conn: Any,
    *,
    summons: Any,
    ticket: Any,
    recipient_admin: Any,
    recipient_row: Any,
) -> str:
    """Отправляет карточку одному получателю; возвращает sent/failed/retry."""
    recipient_id = int(_field(recipient_row, "id"))
    tg_chat_id = int(_field(recipient_admin, "tg_user_id") or _field(recipient_row, "tg_chat_id"))
    try:
        sent = await bot.send_message(
            chat_id=tg_chat_id,
            text=_summons_card_text(summons, ticket),
            parse_mode="HTML",
            reply_markup=summons_keyboard(int(_field(summons, "id"))),
        )
    except TelegramRetryAfter as exc:
        retry_after = float(getattr(exc, "retry_after", 0) or 0)
        _RETRY_QUEUE.append(
            (time.monotonic() + retry_after, int(_field(summons, "id")), int(_field(recipient_admin, "id")))
        )
        logger.info(
            "[SUMMONS] retry queued summons_id=%s admin_id=%s retry_after=%s",
            _field(summons, "id"),
            _field(recipient_admin, "id"),
            retry_after,
        )
        return "retry"
    except Exception:
        logger.warning(
            "Не удалось отправить созыв %s админу %s",
            _field(summons, "id"),
            _field(recipient_admin, "id"),
            exc_info=True,
        )
        await repo.set_recipient_failed(conn, recipient_id)
        return "failed"

    await repo.set_recipient_sent(conn, recipient_id, int(sent.message_id))
    return "sent"


async def edit_summons_cards(bot: Bot, conn: Any, summons_id: int, text: str) -> None:
    """Редактирует карточки всех получателей с известным сообщением (без MM/ID пользователя)."""
    for recipient in await repo.get_summons_recipients(conn, summons_id):
        tg_message_id = _field(recipient, "tg_message_id")
        if tg_message_id is None:
            continue
        try:
            await bot.edit_message_text(
                text=text,
                chat_id=int(_field(recipient, "tg_chat_id")),
                message_id=int(tg_message_id),
                reply_markup=None,
            )
        except Exception:
            logger.debug(
                "Не удалось обновить карточку созыва %s у получателя %s",
                summons_id,
                _field(recipient, "admin_id"),
                exc_info=True,
            )


async def create_summons(
    conn: Any,
    bot: Bot,
    *,
    initiator_admin: Any,
    ticket: Any,
    reason: str | None = None,
    recipient_limit: int = SUMMONS_RECIPIENT_LIMIT,
    send_delay: float = SUMMONS_SEND_DELAY_SECONDS,
) -> SummonsResult:
    """Создаёт созыв и последовательно рассылает карточки доступным админам."""
    ticket_id = int(_field(ticket, "id"))
    category_id = _field(ticket, "category_id")
    if str(_field(ticket, "status", "open")) == "closed":
        return SummonsResult(False, "Тикет уже закрыт.")

    active = await repo.get_active_summons_for_ticket(conn, ticket_id)
    if active is not None:
        return SummonsResult(False, f"Для тикета уже есть активный созыв #{_field(active, 'id')}.")

    latest = await repo.get_latest_summons_for_ticket(conn, ticket_id)
    if latest is not None:
        created_at = _parse_dt(_field(latest, "created_at"))
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if created_at is not None and (now - created_at).total_seconds() < SUMMONS_COOLDOWN_SECONDS:
            return SummonsResult(False, "Созыв по этому тикету уже был недавно. Подождите немного.")

    initiator_id = int(_field(initiator_admin, "id"))
    candidates = await repo.get_summons_candidates(
        conn,
        int(category_id),
        exclude_admin_id=initiator_id,
        limit=recipient_limit,
    )
    expires_at = (
        datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=SUMMONS_EXPIRES_SECONDS)
    ).strftime("%Y-%m-%d %H:%M:%S")
    summons = await repo.create_summons(
        conn,
        ticket_id=ticket_id,
        category_id=int(category_id) if category_id is not None else None,
        initiated_by_admin_id=initiator_id,
        reason=reason,
        expires_at=expires_at,
    )
    summons_id = int(_field(summons, "id"))

    sent_count = 0
    for index, candidate in enumerate(candidates):
        recipient = await repo.insert_summons_recipient(
            conn, summons_id, int(_field(candidate, "id")), int(_field(candidate, "tg_user_id"))
        )
        status = await _send_summons_card(
            bot,
            conn,
            summons=summons,
            ticket=ticket,
            recipient_admin=candidate,
            recipient_row=recipient,
        )
        if status == "sent":
            sent_count += 1
        if send_delay > 0 and index < len(candidates) - 1:
            await asyncio.sleep(send_delay)

    return SummonsResult(
        True,
        f"Созыв создан: отправлено {sent_count} из {len(candidates)}.",
        summons=summons,
        sent_count=sent_count,
    )


async def process_summons_retries(conn: Any, bot: Bot) -> int:
    """Повторно отправляет карточки из retry-очереди TelegramRetryAfter."""
    now = time.monotonic()
    due = [entry for entry in _RETRY_QUEUE if entry[0] <= now]
    if not due:
        return 0
    _RETRY_QUEUE[:] = [entry for entry in _RETRY_QUEUE if entry[0] > now]

    sent = 0
    for _due, summons_id, admin_id in due:
        summons = await repo.get_summons_by_id(conn, summons_id)
        recipient_admin = await repo.get_admin_by_id(conn, admin_id)
        recipient = await repo.get_summons_recipient(conn, summons_id, admin_id)
        if summons is None or recipient_admin is None or recipient is None:
            continue
        if str(_field(summons, "status")) != "pending":
            continue
        ticket = await repo.get_ticket_details(conn, int(_field(summons, "ticket_id")))
        if ticket is None:
            continue
        status = await _send_summons_card(
            bot,
            conn,
            summons=summons,
            ticket=ticket,
            recipient_admin=recipient_admin,
            recipient_row=recipient,
        )
        if status == "sent":
            sent += 1
    return sent


async def _notify_recipients(
    bot: Bot,
    conn: Any,
    summons: Any,
    ticket: Any,
    admins: Any,
    *,
    delay: float = ESCALATION_SEND_DELAY_SECONDS,
) -> int:
    summons_id = int(_field(summons, "id"))
    sent_name = 0
    for index, admin in enumerate(admins):
        recipient = await repo.insert_summons_recipient(
            conn, summons_id, int(_field(admin, "id")), int(_field(admin, "tg_user_id"))
        )
        status = await _send_summons_card(
            bot,
            conn,
            summons=summons,
            ticket=ticket,
            recipient_admin=admin,
            recipient_row=recipient,
        )
        if status == "sent":
            sent_name += 1
        if delay > 0 and index < len(admins) - 1:
            await asyncio.sleep(delay)
    return sent_name


async def process_due_summons(conn: Any, bot: Bot) -> dict[str, int]:
    """Одна безопасная итерация эскалаций/истечения pending-созывов."""
    counts = {"retries_sent": await process_summons_retries(conn, bot), "escalated": 0, "expired": 0}
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    for summons in await repo.list_pending_summons(conn):
        summons_id = int(_field(summons, "id"))
        created_at = _parse_dt(_field(summons, "created_at")) or now
        expires_at = _parse_dt(_field(summons, "expires_at")) or (created_at + timedelta(seconds=SUMMONS_EXPIRES_SECONDS))

        if now >= expires_at:
            if await repo.expire_summons(conn, summons_id) is not None:
                counts["expired"] += 1
                await edit_summons_cards(bot, conn, summons_id, expired_text())
            continue

        ticket = await repo.get_ticket_details(conn, int(_field(summons, "ticket_id")))
        if ticket is None:
            continue
        elapsed = (now - created_at).total_seconds()
        due_level = 3 if elapsed >= ESCALATION_THRESHOLDS[3] else 2 if elapsed >= ESCALATION_THRESHOLDS[2] else 1 if elapsed >= ESCALATION_THRESHOLDS[1] else 0
        current_level = int(_field(summons, "escalation_level", 0) or 0)

        for level in range(current_level + 1, due_level + 1):
            if not await repo.mark_escalation_level(conn, summons_id, level):
                break
            counts["escalated"] += 1
            fresh_summons = await repo.get_summons_by_id(conn, summons_id) or summons
            existing_ids = {
                int(_field(recipient, "admin_id"))
                for recipient in await repo.get_summons_recipients(conn, summons_id)
            }
            if level == 1:
                recipients = await repo.get_summons_recipients(conn, summons_id)
                pending_admins = []
                for recipient in recipients:
                    if str(_field(recipient, "status")) not in {"sent", "failed"}:
                        continue
                    admin = await repo.get_admin_by_id(conn, int(_field(recipient, "admin_id")))
                    if admin is not None:
                        pending_admins.append((admin, recipient))
                for index, (admin, recipient) in enumerate(pending_admins):
                    await _send_summons_card(
                        bot, conn, summons=fresh_summons, ticket=ticket, recipient_admin=admin, recipient_row=recipient
                    )
                    if ESCALATION_SEND_DELAY_SECONDS > 0 and index < len(pending_admins) - 1:
                        await asyncio.sleep(ESCALATION_SEND_DELAY_SECONDS)
            elif level == 2:
                universal = await repo.get_category_by_slug(conn, "universal")
                if universal is not None:
                    candidates = [
                        admin
                        for admin in await repo.get_admins_by_category(conn, int(_field(universal, "id")))
                        if int(_field(admin, "id")) not in existing_ids
                        and int(_field(admin, "id")) != int(_field(fresh_summons, "initiated_by_admin_id"))
                        and await repo.get_admin_duty_status(conn, int(_field(admin, "id"))) == "available"
                    ]
                    await _notify_recipients(bot, conn, fresh_summons, ticket, candidates, delay=ESCALATION_SEND_DELAY_SECONDS)
            elif level == 3:
                owners = [
                    admin
                    for admin in await repo.get_active_panel_owners(conn)
                    if int(_field(admin, "id")) not in existing_ids
                    and int(_field(admin, "id")) != int(_field(fresh_summons, "initiated_by_admin_id"))
                ]
                await _notify_recipients(bot, conn, fresh_summons, ticket, owners, delay=ESCALATION_SEND_DELAY_SECONDS)

    return counts


async def summons_worker(bot: Bot, *, interval_seconds: float = 30.0) -> None:
    """Периодическая безопасная задача эскалаций (переживает рестарт через состояние БД)."""
    while True:
        try:
            await process_due_summons(get_conn(), bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[SUMMONS] worker iteration failed")
        await asyncio.sleep(interval_seconds)
