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
from shadow_handlers import finalize_shadow_closed_ticket, relay_shadow_message
from config import settings
from database import get_conn
from keyboards import categories_keyboard, ticket_card_keyboard, welcome_menu_keyboard
from anti_spam import (
    EMERGENCY_ALERT_TEMPLATE,
    SPAM_ALERT_TEMPLATE,
    alert_admins,
    is_emergency_text,
    is_spam_exempt,
    ticket_spam,
    wait_message,
)
from middleware import HasReplyTo
from models import format_display_tag, normalize_tag_for_storage
from states import TicketCreation
from utils import _field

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
            if username and _field(admin, "telegram_username") != str(username).strip().lstrip("@"):
                updated = await repo.update_admin_username(conn, _field(admin, "id"), username)
                return updated or admin
            return admin
        if tg_user_id not in settings.owner_ids:
            return None
        return await repo.ensure_owner_admin(
            conn,
            tg_user_id,
            str(_field(admin, "display_tag") or f"owner_{tg_user_id}"),
            telegram_username=username,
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
    created = await repo.ensure_owner_admin(conn, tg_user_id, tag, telegram_username=username)
    categories = await repo.list_categories(conn, include_inactive=True)
    await repo.insert_admin_categories(
        conn,
        _field(created, "id"),
        [_field(category, "id") for category in categories],
    )
    return created


async def _admin_can_access_ticket(conn: Any, admin: Any, ticket: Any) -> bool:
    """Доступ к тикету: назначенная категория или universal."""
    category_id = _field(ticket, "category_id")
    if category_id is None or _field(admin, "id") is None:
        return False
    return await repo.admin_has_category_access(conn, _field(admin, "id"), int(category_id))


async def _log_activity_safely(
    conn: Any,
    admin_id: Any,
    action_type: str,
    *,
    ticket_id: int | None = None,
    message_id: int | None = None,
) -> None:
    """Пишет активность админа; ошибка лога не должна отменять уже выполненное действие."""
    if admin_id is None:
        return
    try:
        await repo.log_admin_activity(
            conn,
            int(admin_id),
            action_type,
            ticket_id=ticket_id,
            message_id=message_id,
        )
    except Exception:
        logger.warning("Не удалось записать активность %s для админа %s", action_type, admin_id, exc_info=True)


def _admin_reply_prefix(display_tag: str) -> str:
    """Единый формат подписи ответа администратора пользователю."""
    return f"CULT OF THE SAD ➜ {format_display_tag(display_tag)}\n"


def _ticket_card_text(
    ticket: Any,
    category_name: str | None = None,
    access_tags: Any = None,
) -> str:
    """Текст карточки тикета в админ-группе (без персональных данных пользователя)."""
    public_ref = _field(ticket, "public_ref", "—")
    category = category_name or _field(ticket, "category_name") or _field(ticket, "category_slug") or "—"
    lines = [
        f"🎫 Тикет {public_ref}",
        f"Категория: {category}",
    ]
    if access_tags is not None:
        tags = [format_display_tag(tag) for tag in access_tags if str(tag).strip()]
        lines.append(f"Доступ: {', '.join(tags) if tags else '—'}")
    assigned_tag = _field(ticket, "assigned_admin_tag") or _field(ticket, "assigned_tag")
    if assigned_tag:
        lines.append(f"Взял в работу: {format_display_tag(assigned_tag)}")
    status_value = str(_field(ticket, "status", "open") or "open")
    lines.append(f"Статус: {_TICKET_STATUS_LABELS.get(status_value, status_value)}")
    if status_value != "closed":
        lines.append("Ответьте Reply на это сообщение или на сообщение пользователя ниже.")
    return "\n".join(lines)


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


WELCOME_TEXT = (
    "🌑 CULT OF THE SAD\n\n"
    "Добро пожаловать. Мы здесь, чтобы слушать и помогать анонимно.\n"
    "Выберите действие ниже:"
)


def _welcome_keyboard() -> Any:
    return welcome_menu_keyboard(
        channel_url=getattr(settings, "channel_url", "https://t.me/CU666LTssaDD"),
        rules_post_url=getattr(settings, "rules_post_url", "https://t.me/CULTOFTHESADER/3"),
    )


async def _show_welcome(message: Message) -> None:
    """Приветственное меню /start вместо прямого выбора категорий."""
    await message.answer(WELCOME_TEXT, reply_markup=_welcome_keyboard())


async def _edit_or_answer_callback(
    callback: CallbackQuery, text: str, reply_markup: Any = None
) -> None:
    """Редактирует сообщение welcome-меню; если нельзя — отправляет новое (паттерн cat:)."""
    edited = False
    if callback.message is not None and hasattr(callback.message, "edit_text"):
        try:
            if reply_markup is None:
                await callback.message.edit_text(text)
            else:
                await callback.message.edit_text(text, reply_markup=reply_markup)
            edited = True
        except Exception:
            logger.debug("Не удалось отредактировать welcome-сообщение", exc_info=True)
    if not edited and callback.message is not None and hasattr(callback.message, "answer"):
        await callback.message.answer(text, reply_markup=reply_markup)


@user_router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """/start: регистрирует пользователя и показывает меню (или тикет по deep link)."""
    if message.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, message.from_user.id):
        return
    user = await repo.ensure_user(conn, message.from_user.id)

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

    await _show_welcome(message)


@user_router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    """Отменяет заполнение нового тикета."""
    if message.from_user is not None:
        try:
            conn = get_conn()
        except RuntimeError:
            conn = None
        if conn is not None and await repo.is_user_banned(conn, message.from_user.id):
            await state.clear()
            return
    await state.clear()
    await message.answer("Создание обращения отменено. /start — начать заново.")


@user_router.callback_query(F.data == "menu:create_ticket")
async def welcome_create_ticket(callback: CallbackQuery, state: FSMContext) -> None:
    """Welcome: «Создать обращение» -> выбор категории (далее стандартный флоу cat:)."""
    if callback.from_user is None or callback.data is None:
        return
    conn = get_conn()
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _safe_callback_answer(callback, "Уже обрабатывается…")
        return

    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    user = await repo.ensure_user(conn, callback.from_user.id)

    await state.set_state(TicketCreation.selecting_category)

    categories = await repo.list_categories(conn)
    if not categories:
        await _edit_or_answer_callback(
            callback, "Категории пока недоступны. Попробуйте позже."
        )
        await _safe_callback_answer(callback)
        return

    await _edit_or_answer_callback(
        callback,
        "Выберите категорию обращения:",
        reply_markup=categories_keyboard(categories),
    )
    await _safe_callback_answer(callback)


@user_router.callback_query(F.data == "menu:become_admin")
async def welcome_become_admin(callback: CallbackQuery, state: FSMContext) -> None:
    """Welcome: «Стать админом» -> инструкция + welcome-клавиатура для возврата."""
    if callback.from_user is None or callback.data is None:
        return
    conn = get_conn()
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _safe_callback_answer(callback, "Уже обрабатывается…")
        return

    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    user = await repo.ensure_user(conn, callback.from_user.id)

    await state.clear()
    support = getattr(settings, "support_username", "@TEH33helL7bot")
    text = (
        "💬 Стать администратором\n\n"
        "Хотите помогать в CULT OF THE SAD?\n"
        f"Для подачи заявки напишите нашей технической поддержке: {support}\n\n"
        "Кнопки ниже вернут вас в главное меню."
    )
    await _edit_or_answer_callback(callback, text, reply_markup=_welcome_keyboard())
    await _safe_callback_answer(callback)


@user_router.callback_query(F.data.startswith("cat:"))
async def category_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    """Пользователь выбрал категорию: переходим в ожидание первого сообщения."""
    if callback.from_user is None or callback.data is None:
        return
    conn = get_conn()
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _safe_callback_answer(callback, "Уже обрабатывается…")
        return

    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    user = await repo.ensure_user(conn, callback.from_user.id)

    slug = callback.data.split(":", 1)[1]
    category = await repo.get_category_by_slug(conn, slug)
    if category is None or not _field(category, "is_active", 1):
        await state.clear()
        text = "Эта категория временно недоступна. Пожалуйста, выберите другую."
        categories = await repo.list_categories(conn)
        keyboard = categories_keyboard(categories) if categories else None
        edited = False
        if callback.message is not None and hasattr(callback.message, "edit_text"):
            try:
                await callback.message.edit_text(text, reply_markup=keyboard)
                edited = True
            except Exception:
                logger.debug("Не удалось показать активные категории после недоступной категории", exc_info=True)
        if not edited and callback.message is not None and hasattr(callback.message, "answer"):
            await callback.message.answer(text, reply_markup=keyboard)
        await _safe_callback_answer(callback, text, show_alert=True)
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
    if await repo.is_user_banned(conn, message.from_user.id):
        await state.clear()
        return
    user = await repo.ensure_user(conn, message.from_user.id)

    if await repo.has_shadow_watchers(conn, message.from_user.id):
        await state.clear()
        await message.answer(
            "Вы в режиме наблюдения. Отключите его командой /unshadow, чтобы писать в тикеты."
        )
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

    # Анти-спам: новые тикеты ограничены, владельцы/co-owner не ограничены.
    user_tg_id = int(message.from_user.id)
    exempt = await is_spam_exempt(user_tg_id)
    if not exempt:
        is_emergency = is_emergency_text(message.text)
        # allow_emergency фиксирует попытку: срочные запросы не чаще раза в 10 минут.
        emergency_ok = is_emergency and ticket_spam.allow_emergency(user_tg_id)

        verdict = ticket_spam.check(user_tg_id)
        if not verdict.allowed and not emergency_ok:
            if verdict.block_just_set:
                await alert_admins(
                    bot, SPAM_ALERT_TEMPLATE.format(user_id=user_tg_id)
                )
            await message.answer(wait_message(verdict.wait_minutes))
            # Не отдаём сообщение дальше: иначе оно уедет в открытый тикет
            # (user_followup_message), хотя тикет создать нельзя.
            return True

        if emergency_ok:
            await alert_admins(
                bot, EMERGENCY_ALERT_TEMPLATE.format(user_id=user_tg_id)
            )

    ticket = await repo.create_ticket(
        conn,
        user_id=_field(user, "id"),
        category_id=category_id,
        public_ref=make_public_ref(),
    )
    if not exempt:
        ticket_spam.register(user_tg_id)
    ticket_id = _field(ticket, "id")
    access_admins = await repo.get_admins_by_category(
        conn, category_id, include_universal=True
    )
    access_tags = [
        _field(admin, "display_tag")
        for admin in access_admins
        if _field(admin, "is_active", 1)
    ]
    try:
        card = await bot.send_message(
            chat_id=settings.admin_group_id,
            text=_ticket_card_text(
                dict(ticket),
                category_name=data.get("category_name"),
                access_tags=access_tags,
            ),
            reply_markup=ticket_card_keyboard(ticket_id),
        )
        group_content = await _send_content(bot, settings.admin_group_id, content)
    except Exception:
        logger.exception("Не удалось отправить тикет %s в админ-группу", ticket_id)
        await repo.close_ticket(conn, ticket_id)
        try:
            await finalize_shadow_closed_ticket(bot, conn, ticket_id)
        except Exception:
            logger.warning(
                "SHADOW: не удалось уведомить наблюдателей об ошибке ticket=%s",
                ticket_id,
                exc_info=True,
            )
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

    try:
        await relay_shadow_message(bot, conn, ticket, content, "user")
    except Exception:
        logger.warning(
            "SHADOW: relay после сообщения пользователя не удался ticket=%s",
            ticket_id,
            exc_info=True,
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
    if await repo.is_user_banned(conn, message.from_user.id):
        return
    user = await repo.ensure_user(conn, message.from_user.id)

    if await repo.has_shadow_watchers(conn, message.from_user.id):
        await message.answer(
            "Вы в режиме наблюдения. Отключите его командой /unshadow, чтобы писать в тикеты."
        )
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
    try:
        await relay_shadow_message(bot, conn, ticket, content, "user")
    except Exception:
        logger.warning(
            "SHADOW: relay после follow-up не удался ticket=%s",
            ticket_id,
            exc_info=True,
        )
    if _field(ticket, "inactive_prompt_sent_at") or _field(
        ticket, "inactive_snoozed_until"
    ):
        try:
            from inactive_tickets import resume_inactive_state

            await resume_inactive_state(bot, conn, ticket)
        except Exception:
            logger.debug(
                "Не удалось сбросить состояние неактивности ticket=%s",
                ticket_id,
                exc_info=True,
            )
    await message.answer("Сообщение отправлено в ваше обращение.")


@admin_router.message(F.chat.id == settings.admin_group_id, HasReplyTo())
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
    if await repo.is_admin_muted(conn, int(_field(admin, "id"))):
        try:
            await message.reply("Вы временно ограничены (мут): отвечать в тикетах нельзя.")
        except Exception:
            logger.debug("Не удалось сообщить замьюченному админу %s о муте", _field(admin, "id"), exc_info=True)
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
    if not await _admin_can_access_ticket(conn, admin, ticket):
        await message.reply("Нет доступа к категории этого тикета.")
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
        logger.warning("Не удалось доставить ответ пользователю user_id=%s ticket_id=%s", _field(ticket, "user_id"), ticket_id, exc_info=True)
        await message.reply("Не удалось доставить ответ: пользователь заблокировал бота или недоступен.")
        return

    message_db_id = await repo.insert_message(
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
    await _log_activity_safely(
        conn,
        _field(admin, "id"),
        "reply",
        ticket_id=ticket_id,
        message_id=int(message_db_id),
    )
    await repo.mark_ticket_admin_replied(conn, ticket_id, _field(admin, "id"))
    try:
        await relay_shadow_message(
            bot, conn, ticket, content, "admin", admin_tag=tag
        )
    except Exception:
        logger.warning(
            "SHADOW: relay после ответа админа не удался ticket=%s",
            ticket_id,
            exc_info=True,
        )
    if _field(ticket, "inactive_prompt_sent_at") or _field(
        ticket, "inactive_snoozed_until"
    ):
        try:
            from inactive_tickets import build_resumed_admin_text, resume_inactive_state

            await resume_inactive_state(
                bot, conn, ticket, build_resumed_admin_text(ticket)
            )
        except Exception:
            logger.debug(
                "Не удалось сбросить состояние неактивности ticket=%s",
                ticket_id,
                exc_info=True,
            )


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
    if not await _admin_can_access_ticket(conn, admin, ticket):
        await _safe_callback_answer(callback, "Нет доступа к категории тикета.", show_alert=True)
        return

    if parts[1] == "take":
        if _field(ticket, "status") == "closed":
            await _safe_callback_answer(callback, "Тикет уже закрыт.", show_alert=True)
            return
        if await repo.is_admin_muted(conn, int(_field(admin, "id"))):
            await _safe_callback_answer(
                callback, "Вы временно ограничены (мут): брать тикеты нельзя.", show_alert=True
            )
            return
        assigned = await repo.assign_ticket(conn, ticket_id, _field(admin, "id"))
        if assigned is None:
            current = await repo.get_ticket_details(conn, ticket_id)
            if _field(current, "assigned_admin_id") == _field(admin, "id"):
                await _safe_callback_answer(callback, "Тикет уже у вас.")
            else:
                current_tag = _field(current, "assigned_admin_tag", "другим администратором")
                await _safe_callback_answer(
                    callback,
                    f"Тикет уже взят: {format_display_tag(current_tag)}",
                    show_alert=True,
                )
            return

        updated = await repo.get_ticket_details(conn, ticket_id) or ticket
        await _log_activity_safely(
            conn,
            _field(admin, "id"),
            "take_ticket",
            ticket_id=ticket_id,
            message_id=getattr(callback.message, "message_id", None),
        )
        assigned_tag = _field(updated, "assigned_admin_tag") or _field(admin, "display_tag")
        user_tg_id = _field(updated, "user_tg_id")
        notification_text = (
            f"Ваш тикет взял в работу администратор {format_display_tag(assigned_tag)}.\n"
            f"CULT OF THE SAD ➜ {format_display_tag(assigned_tag)}"
        )
        notification_ok = True
        try:
            sent = await bot.send_message(chat_id=user_tg_id, text=notification_text)
        except Exception:
            logger.warning(
                "Не удалось уведомить пользователя user_id=%s о назначении тикета %s",
                _field(updated, "user_id"),
                ticket_id,
                exc_info=True,
            )
            notification_ok = False
        else:
            try:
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
                    "Назначение тикета %s сохранено, но уведомление не записано в историю",
                    ticket_id,
                    exc_info=True,
                )

        access_admins = await repo.get_admins_by_category(
            conn,
            _field(updated, "category_id") or _field(ticket, "category_id"),
            include_universal=True,
        )
        access_tags = [
            _field(access_admin, "display_tag")
            for access_admin in access_admins
            if _field(access_admin, "is_active", 1)
        ]
        card_text = _ticket_card_text(
            updated,
            category_name=_field(updated, "category_name"),
            access_tags=access_tags,
        )
        card_message = callback.message
        if card_message is not None and hasattr(card_message, "edit_text"):
            try:
                await card_message.edit_text(
                    card_text,
                    reply_markup=ticket_card_keyboard(ticket_id, taken=True),
                )
            except Exception:
                logger.debug("Не удалось обновить текст карточки тикета %s", ticket_id, exc_info=True)
                await _edit_callback_markup(callback, ticket_card_keyboard(ticket_id, taken=True))
        else:
            await _edit_callback_markup(callback, ticket_card_keyboard(ticket_id, taken=True))

        await _safe_callback_answer(
            callback,
            "Тикет взят в работу."
            if notification_ok
            else "Тикет взят в работу, но уведомление пользователю не доставлено.",
            show_alert=not notification_ok,
        )
        return

    # close
    if _field(ticket, "status") == "closed":
        await _safe_callback_answer(callback, "Тикет уже закрыт.")
        return
    closed = await repo.close_ticket(conn, ticket_id)
    if closed is None:
        await _safe_callback_answer(callback, "Тикет уже закрыт.")
        return
    await _log_activity_safely(
        conn,
        _field(admin, "id"),
        "close",
        ticket_id=ticket_id,
        message_id=getattr(callback.message, "message_id", None),
    )
    try:
        await finalize_shadow_closed_ticket(bot, conn, ticket_id)
    except Exception:
        logger.exception(
            "SHADOW: не удалось уведомить наблюдателей о закрытии ticket=%s",
            ticket_id,
        )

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
        logger.warning("Не удалось уведомить пользователя о закрытии тикета user_id=%s ticket_id=%s", _field(ticket, "user_id"), ticket_id)

    await _safe_callback_answer(callback, "Тикет закрыт.")
    await _edit_callback_markup(callback, None)
