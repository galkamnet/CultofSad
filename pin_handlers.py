"""Закрепление и открепление сообщений в админ-группе.

Команды доступны только активным владельцу и совладельцу (role IN
('owner', 'co_owner') AND is_active = 1) либо Telegram ID из OWNER_IDS.
Работают как Reply на любое сообщение группы и не связаны с тикетами.
Роутер подключается первым, чтобы `/pin`/`/unpin` не попадали в
admin_group_reply и не уходили пользователю в ЛС.
"""

from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import Message

import repositories as repo
from config import settings
from database import get_conn
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="pins")

PIN_MANAGER_ROLES = {"owner", "co_owner"}
LOUD_ARGS = {"loud", "громко"}

NO_REPLY_PIN_TEXT = "Ответьте командой /pin на сообщение, которое нужно закрепить."
NO_RIGHTS_TEXT = "⛔️ Закреплять и откреплять сообщения могут только владелец и совладелец."
BOT_NO_PIN_RIGHTS_TEXT = (
    "⚠️ У бота нет прав закреплять сообщения в этой группе. "
    'Выдайте право "Закрепление сообщений" в настройках администратора.'
)
PIN_ALREADY_TEXT = "ℹ️ Это сообщение уже закреплено."
PIN_NOT_FOUND_TEXT = "Не удалось закрепить: сообщение не найдено или недоступно."
UNPIN_NOT_FOUND_TEXT = "Закреплённых сообщений не найдено или сообщение уже откреплено."
UNPIN_FAILED_TEXT = "Не удалось открепить сообщение. Попробуйте ещё раз позже."


async def is_pin_manager(tg_user_id: int) -> bool:
    """True для активного owner/co_owner из БД или Telegram ID из OWNER_IDS."""
    if int(tg_user_id) in {int(owner_id) for owner_id in settings.owner_ids}:
        return True
    try:
        conn = get_conn()
    except RuntimeError:
        return False
    admin = await repo.get_admin_by_tg_id(conn, int(tg_user_id))
    return bool(
        admin is not None
        and _field(admin, "role") in PIN_MANAGER_ROLES
        and _field(admin, "is_active", 1)
    )


def command_args(text: str | None, command: str) -> list[str]:
    """Аргументы команды без учёта регистра: '/pin@bot loud' -> ['loud']."""
    raw = str(text or "").strip()
    if not raw.startswith("/"):
        return []
    head, _, rest = raw.partition(" ")
    name = head[1:].split("@", 1)[0].lower()
    if name != command:
        return []
    return [part.lower() for part in rest.split() if part]


def is_loud(text: str | None) -> bool:
    """Громкий режим: /pin loud или /pin громко."""
    return any(arg in LOUD_ARGS for arg in command_args(text, "pin"))


async def safe_delete(message: Message) -> None:
    """Удаляет служебное сообщение с командой; отсутствие прав не критично."""
    try:
        await message.delete()
    except Exception:
        logger.debug("[PINS] cannot delete command message", exc_info=True)


async def safe_answer(message: Message, text: str) -> None:
    try:
        await message.answer(text)
    except Exception:
        logger.warning("[PINS] cannot send response", exc_info=True)


def friendly_error(exc: TelegramAPIError, action: str) -> str:
    """Понятный текст для типовых ошибок Telegram API."""
    raw = str(exc).lower()
    no_rights = (
        "not enough rights",
        "chat_admin_required",
        "have no rights",
        "not enough rights to pin",
    )
    if isinstance(exc, TelegramForbiddenError) or any(part in raw for part in no_rights):
        return BOT_NO_PIN_RIGHTS_TEXT
    if action == "pin":
        if "already" in raw and "pinned" in raw:
            return PIN_ALREADY_TEXT
        return PIN_NOT_FOUND_TEXT
    if "not modified" in raw or "not pinned" in raw or "not found" in raw:
        return UNPIN_NOT_FOUND_TEXT
    return UNPIN_FAILED_TEXT


@router.message(Command("pin"), F.chat.id == settings.admin_group_id)
async def cmd_pin(message: Message, bot: Bot) -> None:
    """/pin (Reply): тихо закрепляет сообщение, /pin loud — с уведомлением."""
    if message.from_user is None:
        return
    if not await is_pin_manager(message.from_user.id):
        await safe_answer(message, NO_RIGHTS_TEXT)
        await safe_delete(message)
        return

    target = message.reply_to_message
    if target is None:
        await safe_answer(message, NO_REPLY_PIN_TEXT)
        await safe_delete(message)
        return

    try:
        await bot.pin_chat_message(
            chat_id=message.chat.id,
            message_id=target.message_id,
            disable_notification=not is_loud(message.text),
        )
    except TelegramAPIError as exc:
        logger.warning(
            "[PINS] pin failed chat=%s message=%s: %s",
            message.chat.id,
            target.message_id,
            exc,
        )
        await safe_answer(message, friendly_error(exc, "pin"))
    else:
        logger.info(
            "[PINS] pinned chat=%s message=%s by tg_id=%s",
            message.chat.id,
            target.message_id,
            message.from_user.id,
        )
    await safe_delete(message)


@router.message(Command("unpin"), F.chat.id == settings.admin_group_id)
async def cmd_unpin(message: Message, bot: Bot) -> None:
    """/unpin (Reply) открепляет сообщение, без Reply — последний закреп."""
    if message.from_user is None:
        return
    if not await is_pin_manager(message.from_user.id):
        await safe_answer(message, NO_RIGHTS_TEXT)
        await safe_delete(message)
        return

    target = message.reply_to_message
    try:
        if target is None:
            await bot.unpin_chat_message(chat_id=message.chat.id)
        else:
            await bot.unpin_chat_message(
                chat_id=message.chat.id, message_id=target.message_id
            )
    except TelegramAPIError as exc:
        logger.warning(
            "[PINS] unpin failed chat=%s message=%s: %s",
            message.chat.id,
            getattr(target, "message_id", None),
            exc,
        )
        await safe_answer(message, friendly_error(exc, "unpin"))
    else:
        logger.info(
            "[PINS] unpinned chat=%s message=%s by tg_id=%s",
            message.chat.id,
            getattr(target, "message_id", None),
            message.from_user.id,
        )
    await safe_delete(message)
