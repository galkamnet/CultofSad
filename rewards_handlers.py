"""Награды пользователей: /award (вручение и FSM-причина) и /rewards_history.

Хендлеры намеренно без IsAdminCommandAllowed: команда должна ответить обычному
пользователю понятным отказом, а не молча уйти в следующий роутер.
Право проверяется повторно и в FSM-шаге (админ мог быть понижен/деактивирован).
"""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

import repositories as repo
from config import settings
from database import get_conn
from rewards import (
    MAX_REWARD_NAME_LENGTH,
    format_rewards_history,
    log_reward,
    parse_award_command,
    reward_card,
    split_command_args,
)
from states import AwardFlow
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="rewards")

HISTORY_LIMIT = 10
HISTORY_FILTERED_LIMIT = 20


def _conn_or_none() -> Any | None:
    try:
        return get_conn()
    except RuntimeError:
        return None


async def _active_admin(conn: Any, tg_user_id: int) -> Any | None:
    """Активный админ любой роли (admin/co_owner/owner) или None."""
    admin = await repo.get_admin_by_tg_id(conn, int(tg_user_id))
    if admin is None or not _field(admin, "is_active", 1):
        return None
    return admin


async def _resolve_recipient(
    conn: Any, token: str | None
) -> tuple[Any | None, str | None]:
    """Разрешает @username, числовой Telegram ID или None с текстом ошибки."""
    if not token:
        return None, "Не указан получатель. Используйте /award @username Причина."
    token = token.strip()
    if token.startswith("@"):
        user = await repo.get_user_by_telegram_username(conn, token)
        if user is not None:
            return user, None
        return None, f"Пользователь {token} не найден в базе users."
    if token.lstrip("-").isdigit():
        tg_id = int(token)
        user = await repo.get_user_by_tg_id(conn, tg_id)
        if user is not None:
            return user, None
        return None, f"Пользователь с ID {tg_id} не найден в базе users."
    return None, "Не понял получателя. Используйте @username или числовой Telegram ID."


async def _send_card(message: Message, card: str) -> None:
    """Подтверждение в чате админа + полная карточка в админ-группе (если другая)."""
    await message.answer(card, parse_mode="HTML")
    if int(message.chat.id) == int(settings.admin_group_id):
        return
    bot = message.bot
    if bot is None:
        return
    try:
        await bot.send_message(settings.admin_group_id, card, parse_mode="HTML")
    except Exception:
        logger.warning(
            "Не удалось отправить награду в админ-группу %s",
            settings.admin_group_id,
            exc_info=True,
        )


async def _issue_reward(
    message: Message,
    state: FSMContext,
    conn: Any,
    admin: Any,
    recipient: Any,
    reward_name: str,
) -> None:
    """Проверяет админа повторно, сохраняет награду и отправляет карточки."""
    reward_name = (reward_name or "").strip()
    if not reward_name:
        await message.answer("Причина награды не может быть пустой.")
        return
    if len(reward_name) > MAX_REWARD_NAME_LENGTH:
        await message.answer(
            f"Слишком длинная награда: максимум {MAX_REWARD_NAME_LENGTH} символов."
        )
        return
    if message.from_user is None:
        await state.clear()
        return

    fresh_admin = await _active_admin(conn, int(message.from_user.id))
    if fresh_admin is None:
        await state.clear()
        await message.answer("⛔ Команда /award доступна только активным администраторам.")
        return

    try:
        row = await repo.create_user_reward(
            conn,
            recipient_id=int(recipient["id"]),
            issuer_id=int(fresh_admin["id"]),
            reward_name=reward_name,
        )
    except Exception:
        logger.exception(
            "Не удалось сохранить награду issuer=%s recipient=%s",
            message.from_user.id,
            _field(recipient, "tg_user_id"),
        )
        log_reward(
            issuer_tg_id=int(message.from_user.id),
            recipient_tg_id=int(_field(recipient, "tg_user_id") or 0),
            reward_name=reward_name,
            chat_id=int(message.chat.id),
            action="failed",
            detail="insert error",
        )
        await state.clear()
        await message.answer("Не удалось выдать награду. Попробуйте позже.")
        return

    await state.clear()
    card = reward_card(
        recipient_username=_field(recipient, "username"),
        recipient_tg_id=_field(recipient, "tg_user_id"),
        issuer_username=_field(fresh_admin, "telegram_username"),
        issuer_display_tag=_field(fresh_admin, "display_tag"),
        reward_name=reward_name,
        issued_at=_field(row, "issued_at"),
    )
    log_reward(
        issuer_tg_id=int(message.from_user.id),
        recipient_tg_id=int(_field(recipient, "tg_user_id") or 0),
        reward_name=reward_name,
        chat_id=int(message.chat.id),
    )
    await _send_card(message, card)


@router.message(Command("cancel"), AwardFlow.waiting_reason)
async def cmd_award_cancel(message: Message, state: FSMContext) -> None:
    """Отмена ввода причины награды."""
    await state.clear()
    await message.answer("Выдача награды отменена.")


@router.message(Command("rewards_history"))
async def cmd_rewards_history(message: Message) -> None:
    """📜 /rewards_history [@username] — последние награды или награды пользователя."""
    if message.from_user is None:
        return
    conn = _conn_or_none()
    if conn is None:
        await message.answer("⛔ База данных не инициализирована.")
        return
    admin = await _active_admin(conn, int(message.from_user.id))
    if admin is None:
        await message.answer("⛔ Команда /rewards_history доступна только администраторам.")
        return

    args = split_command_args(message.text, "rewards_history")
    token = args.split(maxsplit=1)[0] if args else None
    recipient_id: int | None = None
    filtered = False
    if token:
        recipient, error = await _resolve_recipient(conn, token)
        if error:
            await message.answer(error)
            return
        recipient_id = int(recipient["id"])
        filtered = True

    rows = await repo.list_user_rewards(
        conn,
        limit=HISTORY_FILTERED_LIMIT if filtered else HISTORY_LIMIT,
        recipient_id=recipient_id,
    )
    await message.answer(
        format_rewards_history(rows, filtered=filtered),
        parse_mode="HTML",
    )


@router.message(Command("award"))
async def cmd_award_start(message: Message, state: FSMContext) -> None:
    """🏆 /award @username Причина — без причины переходит в FSM."""
    if message.from_user is None:
        return
    conn = _conn_or_none()
    if conn is None:
        await message.answer("⛔ База данных не инициализирована.")
        return

    admin = await _active_admin(conn, int(message.from_user.id))
    if admin is None:
        await state.clear()
        await message.answer("⛔ Команда /award доступна только активным администраторам.")
        return

    # Новый /award начинает новый сценарий: сбрасываем возможный старый ввод.
    await state.clear()

    token, reason = parse_award_command(message.text)
    recipient: Any | None = None

    if token:
        recipient, error = await _resolve_recipient(conn, token)
        if error:
            await message.answer(error)
            return
    elif message.reply_to_message is not None and message.reply_to_message.from_user is not None:
        reply_user = message.reply_to_message.from_user
        recipient = await repo.get_user_by_tg_id(conn, int(reply_user.id))
        if recipient is None:
            await message.answer("⛔ Пользователь из ответа не найден в базе users.")
            return
    else:
        await message.answer(
            "Упомяните получателя: /award @username Причина\n"
            "Или ответьте на сообщение пользователя."
        )
        return

    if not reason:
        await state.set_state(AwardFlow.waiting_reason)
        await state.update_data(
            recipient_id=int(recipient["id"]),
            issuer_tg_id=int(message.from_user.id),
            source_chat_id=int(message.chat.id),
        )
        await message.answer(
            "Введите причину награды следующим сообщением. /cancel — отмена."
        )
        return

    await _issue_reward(message, state, conn, admin, recipient, reason)


@router.message(AwardFlow.waiting_reason)
async def cmd_award_reason(message: Message, state: FSMContext) -> None:
    """Второй шаг /award: текст причины от того же админа в том же чате."""
    if message.from_user is None:
        await state.clear()
        return

    data = await state.get_data()
    if int(data.get("issuer_tg_id", -1)) != int(message.from_user.id):
        await state.clear()
        await message.answer(
            "⛔ Выдача награды принадлежит другому администратору. Начните заново с /award."
        )
        return

    conn = _conn_or_none()
    if conn is None:
        await state.clear()
        await message.answer("⛔ База данных не инициализирована.")
        return

    admin = await _active_admin(conn, int(message.from_user.id))
    if admin is None:
        await state.clear()
        await message.answer("⛔ Команда /award доступна только активным администраторам.")
        return

    recipient = await repo.get_user_by_id(conn, int(data.get("recipient_id", 0)))
    if recipient is None:
        await state.clear()
        await message.answer(
            "⛔ Получатель награды больше не найден в базе. Начните заново с /award."
        )
        return

    reward_name = (message.text or "").strip()
    if not reward_name:
        await message.answer("Причина награды не может быть пустой. Введите текст.")
        return

    await _issue_reward(message, state, conn, admin, recipient, reward_name)