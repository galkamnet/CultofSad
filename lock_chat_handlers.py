"""Блокировка чата для обычных админов: /lock_chat и /unlock_chat.

Пока чат закрыт, любое сообщение в админ-группе от кого-то, кроме owner/co_owner,
удаляется молча: без ответов, уведомлений и ЛС. Состояние хранится в bot_state,
чтобы пережило рестарт. ID предупреждающего сообщения тоже сохраняется, чтобы
/unlock_chat мог его удалить.
"""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot, F, Router
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.filters import Command
from aiogram.types import Message

import repositories as repo
from config import settings
from database import get_conn
from middleware import IsAdminCommandAllowed
from owner_handlers import IsOwnerFilter
from utils import _field

logger = logging.getLogger("lock_chat")

router = Router(name="lock_chat")

LOCK_KEY = "chat_locked"
LOCK_MESSAGE_KEY = "chat_lock_message_id"
LOCK_CHAT_KEY = "chat_lock_chat_id"
LOCK_TEXT = (
    "🔒 ЧАТ ЗАКРЫТ ВЛАДЕЛЬЦЕМ\n"
    "Обычные админы не могут писать. Пишут только Owner и Co-owner."
)
OWNER_ROLES = {"owner", "co_owner"}


async def _is_locked() -> bool:
    try:
        value = await repo.get_bot_state(get_conn(), LOCK_KEY)
    except Exception:
        logger.exception("Не удалось прочитать флаг блокировки чата")
        return False
    return value == "1"


async def _set_locked(
    locked: bool,
    message_id: int | None = None,
    chat_id: int | None = None,
) -> None:
    conn = get_conn()
    await repo.set_bot_state(conn, LOCK_KEY, "1" if locked else "0")
    if message_id is None:
        await repo.set_bot_state(conn, LOCK_MESSAGE_KEY, "")
        await repo.set_bot_state(conn, LOCK_CHAT_KEY, "")
    else:
        await repo.set_bot_state(conn, LOCK_MESSAGE_KEY, str(int(message_id)))
        if chat_id is not None:
            await repo.set_bot_state(conn, LOCK_CHAT_KEY, str(int(chat_id)))


async def _admin_by_user(user_id: int) -> Any | None:
    try:
        return await repo.get_admin_by_tg_id(get_conn(), int(user_id))
    except Exception:
        logger.exception("Не удалось получить запись админа tg_id=%s", user_id)
        return None


class LockBlockMiddleware(BaseMiddleware):
    """Удаляет сообщения обычных админов в закрытом чате до политики триггеров.

    Отдельная обёртка нужна, потому что TriggerMentionMiddleware намеренно
    отбрасывает обычные сообщения админ-группы до хендлеров. Здесь мы решаем
    вопрос раньше: закрытый чат + не owner/co_owner = удаление и полный тишина.
    """

    async def __call__(self, handler, event, data):
        if not isinstance(event, Message) or event.chat is None:
            return await handler(event, data)
        if int(event.chat.id) != int(settings.admin_group_id):
            return await handler(event, data)
        user = event.from_user
        if user is None or user.is_bot:
            return await handler(event, data)
        if not await _is_locked():
            return await handler(event, data)
        admin = await _admin_by_user(user.id)
        if admin is not None and str(_field(admin, "role")) in OWNER_ROLES:
            return await handler(event, data)

        bot = data.get("bot")
        if bot is not None:
            try:
                await bot.delete_message(
                    chat_id=int(event.chat.id), message_id=int(event.message_id)
                )
            except Exception:
                logger.debug(
                    "Не удалось удалить сообщение chat=%s message=%s",
                    event.chat.id,
                    event.message_id,
                    exc_info=True,
                )
        # None без вызова handler останавливает цепочку: сообщение не доходит
        # до триггеров/хендлеров и не порождает ответов.
        return None


@router.message(
    Command("lock_chat"),
    F.chat.id == settings.admin_group_id,
    IsOwnerFilter(),
    IsAdminCommandAllowed(),
)
async def cmd_lock_chat(message: Message, bot: Bot) -> None:
    if message.from_user is None:
        return
    if await _is_locked():
        await message.reply("Чат уже закрыт владельцем.")
        return

    try:
        sent = await bot.send_message(
            chat_id=int(settings.admin_group_id),
            text=LOCK_TEXT,
        )
    except Exception:
        logger.exception("Не удалось отправить предупреждение о блокировке чата")
        await message.reply("Не удалось закрыть чат: проверьте права бота в группе.")
        return

    try:
        await _set_locked(True, int(sent.message_id), int(settings.admin_group_id))
    except Exception:
        logger.exception("Не удалось сохранить флаг блокировки чата")
        try:
            await bot.delete_message(
                chat_id=int(settings.admin_group_id),
                message_id=int(sent.message_id),
            )
        except Exception:
            pass
        await message.reply("Не удалось закрыть чат: состояние не сохранилось.")
        return

    admin = await _admin_by_user(message.from_user.id)
    if admin is not None:
        try:
            await repo.log_admin_activity(
                get_conn(), int(_field(admin, "id")), "lock_chat"
            )
        except Exception:
            logger.debug("Не удалось залогировать /lock_chat", exc_info=True)


@router.message(
    Command("unlock_chat"),
    F.chat.id == settings.admin_group_id,
    IsOwnerFilter(),
    IsAdminCommandAllowed(),
)
async def cmd_unlock_chat(message: Message, bot: Bot) -> None:
    if message.from_user is None:
        return
    if not await _is_locked():
        await message.reply("Чат не закрыт.")
        return

    conn = get_conn()
    locked_message_id = await repo.get_bot_state(conn, LOCK_MESSAGE_KEY)
    locked_chat_id = await repo.get_bot_state(conn, LOCK_CHAT_KEY)
    await _set_locked(False)

    if locked_message_id and str(locked_message_id).isdigit():
        try:
            locked_chat_id = str(locked_chat_id or "")
            delete_chat_id = (
                int(locked_chat_id)
                if locked_chat_id.isdigit()
                else int(settings.admin_group_id)
            )
            await bot.delete_message(
                chat_id=delete_chat_id,
                message_id=int(locked_message_id),
            )
        except Exception:
            # Сообщение могло исчезнуть само; это не ошибка для пользователя.
            logger.debug(
                "Не удалось удалить предупреждение о блокировке chat=%s message=%s",
                settings.admin_group_id,
                locked_message_id,
                exc_info=True,
            )

    admin = await _admin_by_user(message.from_user.id)
    if admin is not None:
        try:
            await repo.log_admin_activity(
                get_conn(), int(_field(admin, "id")), "unlock_chat"
            )
        except Exception:
            logger.debug("Не удалось залогировать /unlock_chat", exc_info=True)