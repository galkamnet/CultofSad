"""Команда /health и кнопка обновления для владельцев/совладельцев."""

from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database import get_conn
from health_monitor import build_health_report, is_owner_allowed

logger = logging.getLogger("health_handlers")

router = Router(name="health")


def _refresh_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="health:refresh")]
        ]
    )


def _is_private(chat: object | None) -> bool:
    chat_type = getattr(chat, "type", None)
    return chat_type == "private"


@router.message(Command("health"))
async def health_command(message: Message, bot: Bot) -> None:
    """Показывает отчёт мониторинга только в ЛС и только владельцам."""
    if message.from_user is None:
        return
    if not _is_private(getattr(message, "chat", None)):
        await message.answer("Команда /health доступна только в личных сообщениях.")
        return
    try:
        conn = get_conn()
    except Exception:
        await message.answer("Не удалось прочитать состояние базы данных.")
        return
    if not await is_owner_allowed(conn, int(message.from_user.id)):
        await message.answer(
            "⛔ Команда /health доступна только владельцу и совладельцу."
        )
        return
    text = await build_health_report(conn)
    await message.answer(
        text,
        parse_mode="HTML",
        reply_markup=_refresh_keyboard(),
    )


@router.callback_query(F.data == "health:refresh")
async def health_refresh(callback: CallbackQuery, bot: Bot) -> None:
    """Перерисовывает текущее сообщение /health с актуальными метриками."""
    if callback.from_user is None:
        await callback.answer()
        return
    message = callback.message
    if message is None or not _is_private(getattr(message, "chat", None)):
        await callback.answer("Команда доступна только в личных сообщениях.", show_alert=True)
        return
    try:
        conn = get_conn()
    except Exception:
        await callback.answer("Не удалось прочитать состояние базы данных.", show_alert=True)
        return
    if not await is_owner_allowed(conn, int(callback.from_user.id)):
        await callback.answer("Нет доступа.", show_alert=True)
        return

    text = await build_health_report(conn)
    try:
        await message.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=_refresh_keyboard(),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("Не удалось обновить /health: %s", exc)
            await callback.answer("Не удалось обновить сообщение.", show_alert=True)
            return
    except Exception:
        logger.exception("Не удалось обновить /health")
        await callback.answer("Не удалось обновить сообщение.", show_alert=True)
        return
    await callback.answer("Обновлено")