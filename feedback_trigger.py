"""Отправка опроса обратной связи после закрытия тикета.

Опрос отправляется в ЛС пользователю через 5 секунд после закрытия.
Планируется отдельной задачей, чтобы закрытие тикета в панели не задерживалось.
"""

from __future__ import annotations

import asyncio
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

import repositories as repo
from feedback_logging import get_feedback_logger
from keyboards import feedback_keyboard
from utils import _field

logger = get_feedback_logger()

FEEDBACK_DELAY_SECONDS = 5.0

_pending_tasks: set[asyncio.Task[None]] = set()


def schedule_feedback_request(
    bot: Bot,
    conn: Any,
    ticket_id: int,
    *,
    delay: float = FEEDBACK_DELAY_SECONDS,
) -> asyncio.Task[None] | None:
    """Планирует отправку опроса, не блокируя обработчик закрытия тикета."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("feedback_schedule_no_loop ticket_id=%s", ticket_id)
        return None

    task = loop.create_task(
        send_feedback_request(bot, conn, ticket_id, delay=delay),
        name=f"feedback-{ticket_id}",
    )
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)
    return task


async def send_feedback_request(
    bot: Bot,
    conn: Any,
    ticket_id: int,
    *,
    delay: float = FEEDBACK_DELAY_SECONDS,
) -> None:
    """Шлёт опрос, если тикет закрыт и отзыв по нему ещё не сохранён."""
    try:
        if delay > 0:
            await asyncio.sleep(delay)

        ticket = await repo.get_ticket_details(conn, ticket_id)
        if ticket is None:
            logger.info(
                "feedback_prompt_skipped ticket_id=%s reason=ticket_not_found",
                ticket_id,
            )
            return
        if _field(ticket, "status") != "closed":
            logger.info(
                "feedback_prompt_skipped ticket_id=%s reason=not_closed", ticket_id
            )
            return
        if await repo.has_feedback_for_ticket(conn, ticket_id):
            logger.info(
                "feedback_prompt_skipped ticket_id=%s reason=already_answered",
                ticket_id,
            )
            return

        user_tg_id = _field(ticket, "user_tg_id")
        if not user_tg_id:
            logger.info(
                "feedback_prompt_skipped ticket_id=%s reason=no_user", ticket_id
            )
            return

        text = (
            f"Тикет {_field(ticket, 'public_ref')} закрыт. "
            "Нам важно знать, помогла ли тебе поддержка?"
        )
        await bot.send_message(
            chat_id=user_tg_id,
            text=text,
            reply_markup=feedback_keyboard(ticket_id),
        )
        logger.info("feedback_prompt_sent ticket_id=%s", ticket_id)
    except TelegramAPIError as exc:
        # str(exc) может содержать chat_id пользователя, поэтому не логируем текст.
        logger.warning(
            "feedback_prompt_send_failed ticket_id=%s error_type=%s",
            ticket_id,
            type(exc).__name__,
        )
    except Exception:
        logger.exception("feedback_prompt_failed ticket_id=%s", ticket_id)