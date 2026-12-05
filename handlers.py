"""Хендлеры ядра: пользователь в ЛС бота <-> админы в группе reply-сообщениями."""

from __future__ import annotations

import logging
import re
import secrets
import string
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

import repositories as repo
from config import settings
from database import get_conn
from keyboards import categories_keyboard, ticket_card_keyboard
from models import format_display_tag, normalize_tag_for_storage
from states import TicketCreation

logger = logging.getLogger(__name__)

user_router = Router(name="user")
admin_router = Router(name="admin")

_TICKET_STATUS_LABELS = {
    "open": "Открыт",
    "in_progress": "В работе",
    "waiting_user": "Ждёт ответа пользователя",
    "closed": "Закрыт",
}


@dataclass(frozen=True)
class MessageContent:
    """Нормализованное содержимое Telegram-сообщения для пересылки и БД."""

    kind: str
    text: str | None = None
    caption: str | None = None
    media_file_id: str | None = None


def _field(item: Any, name: str, default: Any = None) -> Any:
    """Достаёт поле из dict/sqlite3.Row/объекта."""
    if item is None:
        return default
    if isinstance(item, Mapping):
        return item.get(name, default)
    try:
        return item[name]
    except (KeyError, IndexError, TypeError):
        return getattr(item, name, default)


def make_public_ref() -> str:
    """Генерирует публичный slug тикета вида t_xYzAbC12."""
    alphabet = string.ascii_letters + string.digits
    return "t_" + "".join(secrets.choice(alphabet) for _ in range(8))


def _sanitize_display_tag(value: str | None, fallback: str) -> str:
    """Приводит ник/фолбэк к разрешённому схемой формату тега (1-30 символов)."""
    cleaned = re.sub(r"[^a-zA-Zа-яА-ЯёЁ0-9_.-]", "_", value or "").strip("._-")
    return (cleaned or fallback)[:30]


def extract_message_content(message: Any) -> MessageContent | None:
    """Вынимает из Telegram-сообщения текст/подпись и file_id медиа."""
    photo = getattr(message, "photo", None)
    if photo:
        return MessageContent(
            kind="photo",
            caption=getattr(message, "caption", None),
            media_file_id=photo[-1].file_id,
        )

    video = getattr(message, "video", None)
    if video is not None:
        return MessageContent(
            kind="video",
            caption=getattr(message, "caption", None),
            media_file_id=video.file_id,
        )

    document = getattr(message, "document", None)
    if document is not None:
        return MessageContent(
            kind="document",
            caption=getattr(message, "caption", None),
            media_file_id=document.file_id,
        )

    text = getattr(message, "text", None)
    if text is not None:
        return MessageContent(kind="text", text=text)

    return None


def _with_prefix(prefix: str, text: str | None, limit: int) -> str:
    return f"{prefix}{text or ''}"[:limit]


async def _send_content(
    bot: Bot, chat_id: int, content: MessageContent, *, prefix: str = ""
) -> Any:
    """Отправляет текст/медиа в указанный чат и возвращает отправленное сообщение."""
    if content.kind == "text":
        return await bot.send_message(
            chat_id=chat_id,
            text=_with_prefix(prefix, content.text, 4096),
        )
    if content.media_file_id is None:
        raise ValueError(f"Для медиа-сообщения отсутствует file_id: {content.kind}")
    caption = _with_prefix(prefix, content.caption, 1024)
    if content.kind == "photo":
        return await bot.send_photo(chat_id=chat_id, photo=content.media_file_id, caption=caption)
    if content.kind == "video":
        return await bot.send_video(chat_id=chat_id, video=content.media_file_id, caption=caption)
    if content.kind == "document":
        return await bot.send_document(
            chat_id=chat_id, document=content.media_file_id, caption=caption
        )
    raise ValueError(f"Неподдерживаемый тип сообщения: {content.kind}")


async def _resolve_admin(conn: Any, tg_user_id: int, username: str | None) -> Any | None:
    """Находит активного админа в БД; для OWNER_IDS из .env создаёт запись владельца."""
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if admin is not None:
        if _field(admin, "is_active", 1):
            return admin
        if tg_user_id not in settings.owner_ids:
            return None
        return await repo.ensure_owner_admin(
            conn, tg_user_id, str(_field(admin, "display_tag") or f"owner_{tg_user_id}")
        )
    if tg_user_id not in settings.owner_ids:
        return None
    base_tag = _sanitize_display_tag(username, f"owner_{tg_user_id}")
    tag = base_tag
    counter = 1
    while await repo.get_admin_by_display_tag(conn, tag) is not None:
        suffix = f"_{tg_user_id}" if counter == 1 else f"_{tg_user_id}_{counter}"
        tag = (base_tag[: 30 - len(suffix)].rstrip("._-") or "owner") + suffix
        counter += 1
    return await repo.ensure_owner_admin(conn, tg_user_id, tag)


def _admin_reply_prefix(display_tag: str) -> str:
    """Единый формат подписи ответа администратора пользователю."""
    return f"CULT OF THE SAD ➜ {format_display_tag(display_tag)}\n"


def _ticket_card_text(ticket: Any, category_name: str | None = None) -> str:
    """Текст карточки тикета в админ-группе."""
    public_ref = _field(ticket, "public_ref", "—")
    category = category_name or _field(ticket, "category_name") or _field(ticket, "category_slug") or "—"
    return (
        f"🎫 Тикет {public_ref}\n"
        f"Категория: {category}\n"
        f"Статус: Открыт\n"
        "Ответьте Reply на это сообщение или на сообщение пользователя ниже."
    )


async def _safe_callback_answer(callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("Не удалось подтвердить callback %s", getattr(callback, "id", "?"), exc_info=True)


async def _edit_callback_markup(callback: CallbackQuery, markup: Any) -> None:
    message = callback.message
    if message is None or not hasattr(message, "edit_reply_markup"):
        return
    try:
        await message.edit_reply_markup(reply_markup=markup)
    except Exception:
        logger.debug("Не удалось изменить клавиатуру callback %s", callback.id, exc_info=True)


async def _show_categories(message: Message, conn: Any, *, prefix: str | None = None) -> None:
    categories = await repo.list_categories(conn)
    text = prefix or "Выберите категорию обращения:"
    if not categories:
        await message.answer("Категории пока недоступны. Попробуйте позже.")
        return
    await message.answer(text, reply_markup=categories_keyboard(categories))


@user_router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """/start: регистрирует пользователя и показывает меню (или тикет по deep link)."""
    if message.from_user is None:
        return
    conn = get_conn()
    user = await repo.ensure_user(conn, message.from_user.id)
    if _field(user, "is_banned"):
        await message.answer("Вы заблокированы и не можете создавать обращения.")
        return

    payload = (message.text or "").partition(" ")[2].strip()
    if payload.startswith("t_"):
        ticket = await repo.get_ticket_by_public_ref(conn, payload, user_id=_field(user, "id"))
        if ticket is not None:
            status = _TICKET_STATUS_LABELS.get(str(_field(ticket, "status")), str(_field(ticket, "status")))
            await message.answer(
                f"Тикет {payload}\nСтатус: {status}\n"
                "Чтобы написать ещё, просто отправьте сюда сообщение или /start."
            )
            return

    await _show_categories(message, conn)


@user_router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    """Отменяет заполнение нового тикета."""
    await state.clear()
    await message.answer("Создание обращения отменено. /start — начать заново.")


@user_router.callback_query(F.data.startswith("cat:"))
async def category_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    """Пользователь выбрал категорию: переходим в ожидание первого сообщения."""
    if callback.from_user is None or callback.data is None:
        return
    conn = get_conn()
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _safe_callback_answer(callback, "Уже обрабатывается…")
        return

    user = await repo.ensure_user(conn, callback.from_user.id)
    if _field(user, "is_banned"):
        await _safe_callback_answer(callback, "Вы заблокированы.", show_alert=True)
        return

    slug = callback.data.split(":", 1)[1]
    category = await repo.get_category_by_slug(conn, slug)
    if category is None:
        await _safe_callback_answer(callback, "Категория не найдена.", show_alert=True)
        return

    await state.set_data(
        {
            "category_id": _field(category, "id"),
            "category_slug": _field(category, "slug"),
            "category_name": _field(category, "name"),
        }
    )
    await state.set_state(TicketCreation.waiting_message)

    text = "Напишите сообщение. Можно отправить текст, фото, видео или документ."
    edited = False
    if callback.message is not None and hasattr(callback.message, "edit_text"):
        try:
            await callback.message.edit_text(text)
            edited = True
        except Exception:
            logger.debug("Не удалось отредактировать сообщение выбора категории", exc_info=True)
    if not edited and callback.message is not None and hasattr(callback.message, "answer"):
        await callback.message.answer(text)
    await _safe_callback_answer(callback)


@user_router.message(StateFilter(TicketCreation.waiting_message), F.chat.type == ChatType.PRIVATE)
async def user_first_ticket_message(message: Message, state: FSMContext, bot: Bot) -> None:
    """Первое сообщение пользователя создаёт тикет и карточку в админ-группе."""
    if message.from_user is None:
        return
    conn = get_conn()
    user = await repo.ensure_user(conn, message.from_user.id)
    if _field(user, "is_banned"):
        await state.clear()
        await message.answer("Вы заблокированы и не можете создавать обращения.")
        return

    data = await state.get_data()
    category_id = data.get("category_id")
    if category_id is None:
        await state.clear()
        await _show_categories(message, conn, prefix="Выберите категорию обращения:")
        return

    content = extract_message_content(message)
    if content is None:
        await message.answer("Поддерживаются текст, фото, видео и документы.")
        return

    ticket = await repo.create_ticket(
        conn,
        user_id=_field(user, "id"),
        category_id=category_id,
        public_ref=make_public_ref(),
    )
    ticket_id = _field(ticket, "id")
    try:
        card = await bot.send_message(
            chat_id=settings.admin_group_id,
            text=_ticket_card_text(
                {**dict(ticket), "user_tg_id": message.chat.id},
                category_name=data.get("category_name"),
            ),
            reply_markup=ticket_card_keyboard(ticket_id),
        )
        group_content = await _send_content(bot, settings.admin_group_id, content)
    except Exception:
        logger.exception("Не удалось отправить тикет %s в админ-группу", ticket_id)
        await repo.close_ticket(conn, ticket_id)
        await state.clear()
        await message.answer("Не удалось отправить обращение. Попробуйте ещё раз позже.")
        return

    await repo.insert_message(
        conn,
        ticket_id=ticket_id,
        sender_type="user",
        tg_chat_id=settings.admin_group_id,
        tg_message_id=group_content.message_id,
        kind=content.kind,
        text=content.text,
        caption=content.caption,
        media_file_id=content.media_file_id,
    )
    await repo.insert_group_mapping(
        conn, ticket_id=ticket_id, group_chat_id=settings.admin_group_id, group_message_id=card.message_id
    )
    await repo.insert_group_mapping(
        conn,
        ticket_id=ticket_id,
        group_chat_id=settings.admin_group_id,
        group_message_id=group_content.message_id,
    )

    await state.clear()
    await message.answer(f"Обращение { _field(ticket, 'public_ref')} создано. Ответ придёт сюда.")


@user_router.message(F.chat.type == ChatType.PRIVATE)
async def user_followup_message(message: Message, bot: Bot) -> None:
    """Сообщения вне сценария создания идут в самый свежий открытый тикет."""
    if message.from_user is None:
        return
    if message.text is not None and message.text.startswith("/"):
        return

    conn = get_conn()
    user = await repo.ensure_user(conn, message.from_user.id)
    if _field(user, "is_banned"):
        await message.answer("Вы заблокированы.")
        return

    ticket_id = await repo.get_latest_open_ticket_id_for_user(conn, _field(user, "id"))
    if ticket_id is None:
        await _show_categories(message, conn, prefix="У вас нет открытого обращения. Выберите категорию:")
        return

    content = extract_message_content(message)
    if content is None:
        await message.answer("Поддерживаются текст, фото, видео и документы.")
        return

    ticket = await repo.get_ticket_details(conn, ticket_id)
    header = await bot.send_message(
        chat_id=settings.admin_group_id,
        text=f"📩 Новое сообщение по тикету {_field(ticket, 'public_ref', ticket_id)}",
    )
    group_content = await _send_content(bot, settings.admin_group_id, content)
    await repo.insert_message(
        conn,
        ticket_id=ticket_id,
        sender_type="user",
        tg_chat_id=settings.admin_group_id,
        tg_message_id=group_content.message_id,
        kind=content.kind,
        text=content.text,
        caption=content.caption,
        media_file_id=content.media_file_id,
    )
    await repo.insert_group_mapping(
        conn, ticket_id=ticket_id, group_chat_id=settings.admin_group_id, group_message_id=header.message_id
    )
    await repo.insert_group_mapping(
        conn,
        ticket_id=ticket_id,
        group_chat_id=settings.admin_group_id,
        group_message_id=group_content.message_id,
    )
    await repo.mark_ticket_user_followup(conn, ticket_id)
    await message.answer("Сообщение отправлено в ваше обращение.")


@admin_router.message(F.chat.id == settings.admin_group_id)
async def admin_group_reply(message: Message, bot: Bot) -> None:
    """Reply админа на карточку/сообщение тикета уходит пользователю под его тегом."""
    if message.reply_to_message is None or message.from_user is None:
        return

    conn = get_conn()
    admin = await _resolve_admin(conn, message.from_user.id, message.from_user.username)
    if admin is None:
        logger.warning("Reply в админ-группе от пользователя без прав админа: %s", message.from_user.id)
        return
    if _field(admin, "is_on_vacation") and message.from_user.id not in settings.owner_ids:
        logger.info("Админ %s на отдыхе, reply проигнорирован", message.from_user.id)
        return

    ticket_id = await repo.get_ticket_id_by_group_message(
        conn,
        group_chat_id=message.chat.id,
        group_message_id=message.reply_to_message.message_id,
    )
    if ticket_id is None:
        return

    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None:
        return
    if _field(ticket, "status") == "closed":
        await message.reply("Тикет уже закрыт.")
        return

    content = extract_message_content(message)
    if content is None:
        await message.reply("Этот тип сообщения не поддерживается для ответа пользователю.")
        return

    tag = str(_field(admin, "display_tag"))
    user_tg_id = _field(ticket, "user_tg_id")
    try:
        sent = await _send_content(bot, user_tg_id, content, prefix=_admin_reply_prefix(tag))
    except TelegramAPIError:
        logger.warning("Не удалось доставить ответ пользователю %s", user_tg_id, exc_info=True)
        await message.reply("Не удалось доставить ответ: пользователь заблокировал бота или недоступен.")
        return

    await repo.insert_message(
        conn,
        ticket_id=ticket_id,
        sender_type="admin",
        sender_admin_id=_field(admin, "id"),
        sender_tag_snapshot=normalize_tag_for_storage(tag),
        tg_chat_id=user_tg_id,
        tg_message_id=sent.message_id,
        kind=content.kind,
        text=content.text,
        caption=content.caption,
        media_file_id=content.media_file_id,
    )
    await repo.mark_ticket_admin_replied(conn, ticket_id, _field(admin, "id"))


@admin_router.callback_query(F.data.startswith("ticket:"))
async def ticket_callback(callback: CallbackQuery, bot: Bot) -> None:
    """Кнопки карточки: взять в работу / закрыть (с защитой от двойного клика)."""
    if callback.from_user is None or callback.data is None:
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[0] != "ticket" or parts[1] not in {"take", "close"}:
        return
    try:
        ticket_id = int(parts[2])
    except ValueError:
        return

    conn = get_conn()
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _safe_callback_answer(callback, "Уже обработано.")
        return

    admin = await _resolve_admin(conn, callback.from_user.id, callback.from_user.username)
    if admin is None:
        await _safe_callback_answer(callback, "Нет доступа.", show_alert=True)
        return

    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None:
        await _safe_callback_answer(callback, "Тикет не найден.", show_alert=True)
        return

    if parts[1] == "take":
        if _field(ticket, "status") == "closed":
            await _safe_callback_answer(callback, "Тикет уже закрыт.", show_alert=True)
            return
        assigned = await repo.assign_ticket(conn, ticket_id, _field(admin, "id"))
        if assigned is None:
            current = await repo.get_ticket_details(conn, ticket_id)
            current_tag = _field(current, "assigned_admin_tag", "другим администратором")
            await _safe_callback_answer(callback, f"Тикет уже взят: {format_display_tag(current_tag)}", show_alert=True)
            return
        await _safe_callback_answer(callback, "Тикет взят в работу.")
        await _edit_callback_markup(callback, ticket_card_keyboard(ticket_id, taken=True))
        return

    # close
    if _field(ticket, "status") == "closed":
        await _safe_callback_answer(callback, "Тикет уже закрыт.")
        return
    closed = await repo.close_ticket(conn, ticket_id)
    if closed is None:
        await _safe_callback_answer(callback, "Тикет уже закрыт.")
        return

    user_tg_id = _field(ticket, "user_tg_id")
    public_ref = _field(ticket, "public_ref")
    try:
        sent = await bot.send_message(
            chat_id=user_tg_id,
            text=f"Тикет {public_ref} закрыт администратором. Спасибо за обращение!",
        )
        await repo.insert_message(
            conn,
            ticket_id=ticket_id,
            sender_type="system",
            tg_chat_id=user_tg_id,
            tg_message_id=sent.message_id,
            kind="text",
            text="Тикет закрыт администратором.",
        )
    except TelegramAPIError:
        logger.warning("Не удалось уведомить пользователя %s о закрытии тикета %s", user_tg_id, ticket_id)

    await _safe_callback_answer(callback, "Тикет закрыт.")
    await _edit_callback_markup(callback, None)
