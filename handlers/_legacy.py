"""Хендлеры ядра: пользователь в ЛС бота <-> админы в группе reply-сообщениями."""

from __future__ import annotations

import html
import logging
import re
import secrets
import string
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, cast

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import BaseFilter, Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import repositories as repo
from feedback_trigger import schedule_feedback_request
from shadow_handlers import finalize_shadow_closed_ticket, relay_shadow_message
from summons_handlers import _initiate_summons
from schedule_routing import (
    notify_assigned_admin,
    notify_owners_on_fallback,
    route_new_ticket,
)
from config import settings
from database import get_conn
from keyboards import (
    MENU_BACK_CALLBACK,
    MENU_CLOSE_TICKET_PREFIX,
    MENU_CONTINUE_TICKET_CALLBACK,
    MENU_EXHALE_CALLBACK,
    MENU_MY_DIALOGS_CALLBACK,
    MENU_MY_TICKET_CALLBACK,
    MENU_OWNER_STATS_CALLBACK,
    MENU_SETTINGS_CALLBACK,
    MENU_STATUS_CALLBACK,
    categories_keyboard,
    dynamic_welcome_keyboard,
    status_check_keyboard,
    ticket_card_keyboard,
)
from ticket_history import collect_user_history, format_history_block
from ticket_format import ticket_card_text as _ticket_card_text_impl
from ticket_format import ticket_headline
from anti_spam import (
    EMERGENCY_ALERT_TEMPLATE,
    SPAM_ALERT_TEMPLATE,
    alert_admins,
    is_emergency_text,
    is_spam_exempt,
    ticket_spam,
    wait_message,
)
from content import MessageContent, extract_message_content, send_content as _send_content
from handlers.mention_notifier import schedule_mention_notifications
from hotkeys import log_hotkey_usage, match_reply_hotkey
from training import handle_trainee_reply, registry as training_registry
from validation import (
    BLOCKED_MESSAGE_TEXT,
    log_validation_blocked,
    validate_message_text,
)
from middleware import HasReplyTo, IsAdminCommandAllowed
from models import format_display_tag, normalize_tag_for_storage
from priority import format_priority, log_priority_change
from states import TicketCreation, TransferFlow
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

# Понятные пользователю статусы вместо технических значений из БД.
_USER_TICKET_STATUS_PHRASES = {
    "open": "🔍 Поиск свободного специалиста",
    "in_progress": "💬 Специалист уже с тобой",
    "waiting_user": "💬 Специалист уже с тобой",
    "closed": "✅ Обращение завершено",
}

STATUS_TEXT_TEMPLATE = (
    "📋 <b>СТАТУС ТВОЕГО ОБРАЩЕНИЯ</b>\n"
    "• Тема: {category}\n"
    "• Этап: {phrase}\n"
    "• Админ: {admin}\n\n"
    "<i>Если хочешь дополнить — просто напиши сообщение сюда.</i>"
)


def _user_status_phrase(status: str | None) -> str:
    """Переводит технический статус тикета в фразу для пользователя."""
    key = str(status or "open").strip().lower() or "open"
    return _USER_TICKET_STATUS_PHRASES.get(key, _USER_TICKET_STATUS_PHRASES["open"])


async def _status_text_for_tg_user(conn: Any, tg_user_id: int) -> str | None:
    """Текст статуса по Telegram id; внутренний id users.id резолвится здесь."""
    user = await repo.get_user_by_tg_id(conn, tg_user_id)
    if user is None:
        return None
    return await _status_text_for_user(conn, _field(user, "id"))


async def _status_text_for_user(conn: Any, user_id: int) -> str | None:
    """Текст статуса для пользователя: открытый тикет, иначе последний закрытый.

    Возвращает None, если у пользователя нет ни одного тикета.
    """
    ticket_id = await repo.get_latest_open_ticket_id_for_user(conn, user_id)
    if ticket_id is None:
        # Кнопка скрыта без открытого тикета, но /status остаётся рабочим:
        # пользователь видит, что обращение завершено.
        ticket_id = await repo.get_latest_ticket_id_for_user(conn, user_id)
    if ticket_id is None:
        return None
    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None:
        return None
    category = html.escape(str(_field(ticket, "category_name") or "—"), quote=False)
    assigned_tag = _field(ticket, "assigned_admin_tag") or _field(ticket, "assigned_tag")
    admin = format_display_tag(assigned_tag) if assigned_tag else "Пока не назначен"
    return STATUS_TEXT_TEMPLATE.format(
        category=category,
        phrase=_user_status_phrase(_field(ticket, "status")),
        admin=html.escape(str(admin), quote=False),
    )


def make_public_ref() -> str:
    """Генерирует публичный slug тикета вида t_xYzAbC12."""
    alphabet = string.ascii_letters + string.digits
    return "t_" + "".join(secrets.choice(alphabet) for _ in range(8))


def _sanitize_display_tag(value: str | None, fallback: str) -> str:
    """Приводит ник/фолбэк к разрешённому схемой формату тега (1-30 символов)."""
    cleaned = re.sub(r"[^a-zA-Zа-яА-ЯёЁ0-9_.-]", "_", value or "").strip("._-")
    return (cleaned or fallback)[:30]


def _display_name(message: Message) -> str:
    """Только имя пользователя; без username/id и без last_name."""
    first_name = (message.from_user.first_name or "").strip() if message.from_user else ""
    return " ".join(first_name.split()) or "Пользователь"


def _display_full_name(user: Any) -> str:
    """Имя + фамилия для заголовка карточки; без username/id."""
    parts = [
        getattr(user, "first_name", None),
        getattr(user, "last_name", None),
    ]
    full = " ".join(str(part).strip() for part in parts if part and str(part).strip())
    return full or "Пользователь"


def _card_display_name(user: Any) -> str:
    """Только first_name для заголовка карточки; иначе «Аноним»."""
    first = " ".join(str(getattr(user, "first_name", "") or "").split())
    return first or "Аноним"


async def _ensure_user_from_message(conn: Any, user: Any) -> Any:
    """Создаёт/обновляет профиль, сохраняя имя и фамилию из Telegram."""
    return await repo.ensure_user(
        conn,
        int(user.id),
        first_name=getattr(user, "first_name", None),
        last_name=getattr(user, "last_name", None),
    )


def _user_name_prefix(message: Message) -> str:
    return f"{_display_name(message)}\n"


def _is_file_too_big(exc: BaseException) -> bool:
    text = f"{getattr(exc, 'message', '')} {exc}".lower()
    return "file is too big" in text or "file too big" in text or "file_too_big" in text


async def _delete_admin_message(
    bot: Bot, chat_id: int, message_id: int | None
) -> None:
    """Best-effort уборка сообщения в админ-группе при ошибке отправки."""
    if message_id is None:
        return
    delete = getattr(bot, "delete_message", None)
    if delete is None:
        return
    try:
        await delete(chat_id=chat_id, message_id=int(message_id))
    except Exception:
        logger.debug("Не удалось удалить сообщение %s в группе %s", message_id, chat_id)


async def _resolve_admin(conn: Any, tg_user_id: int, username: str | None) -> Any | None:
    """Находит активного админа в БД. Приоритет: роль в БД > owner_ids из .env.

    Логика:
    1. Сначала пробуем найти существующего админа в БД.
    2. Если админ есть и активен — сохраняем его роль (owner/co_owner или admin).
    3. Если админ есть, но неактивен — проверяем owner_ids: только env-owner пересоздаём запись.
    4. Если админа нет — создаём запись в зависимости от наличия в owner_ids.
    Это гарантирует, что админы с role='admin' в БД не будут перенаправлены в панель владельца.
    """
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if admin is not None:
        # Админ существует в БД — проверяем активность и роль
        if _field(admin, "is_active", 1):
            # Админ активен — возвращаем с сохранением его роли
            if username and _field(admin, "telegram_username") != str(username).strip().lstrip("@"):
                updated = await repo.update_admin_username(conn, _field(admin, "id"), username)
                return updated or admin
            return admin
        # Админ неактивен — только owner из env может пересоздаваться
        if tg_user_id not in settings.owner_ids:
            return None
        return await repo.ensure_owner_admin(
            conn,
            tg_user_id,
            str(_field(admin, "display_tag") or f"owner_{tg_user_id}"),
            telegram_username=username,
        )
    # Админа нет в БД — создаём только если пользователь из owner_ids
    if tg_user_id not in settings.owner_ids:
        return None
    # Пользователь из owner_ids — создаём запись с рольом owner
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
    *,
    preview: str | None = None,
    user_name: str | None = None,
) -> str:
    """Текст карточки тикета в админ-группе (HTML, без персональных данных).

    Обёртка над ticket_format.ticket_card_text, чтобы сохранить сигнатуру
    для вызывающего кода и тестов. В заголовке — только first_name;
    public_ref не выводится.
    """
    return _ticket_card_text_impl(
        ticket,
        preview=preview,
        user_name=user_name,
    )


async def _ticket_preview(conn: Any, ticket_id: int) -> str:
    """Первый текст пользователя для строки «Суть» (best-effort)."""
    try:
        return await repo.get_ticket_preview(conn, int(ticket_id))
    except Exception:
        logger.warning(
            "Не удалось прочитать превью тикета %s", ticket_id, exc_info=True
        )
        return ""


def _part_int(parts: list[str], index: int) -> int | None:
    try:
        return int(parts[index])
    except (IndexError, ValueError):
        return None


async def _safe_callback_answer(
    callback: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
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

# Тексты приветствия для динамического меню /start (по сценарию).
# Все приветственные тексты теперь только текстом (без кнопок).
WELCOME_NEW_TEXT = "👋 Привет! Я бот поддержки Cult of Sad.\n\nЯ помогу решить твои вопросы быстро и анонимно.\n\n🛠 **Доступные команды:**\n/status — проверить статус твоего тикета\n\n/close — закрыть обращение, если всё решено\n\n💬 **Чтобы создать обращение:** Просто напиши свою проблему текстом прямо сюда.\n\nВыбери команду выше или опиши вопрос словами."

WELCOME_RETURNING_TEXT = "👋 Привет! Я бот поддержки Cult of Sad.\n\nЯ помоги решить твои вопросы быстро и анонимно.\n\n🛠 **Доступные команды:**\n/status — проверить статус твоего тикета\n\n/close — закрыть обращение, если всё решено\n\n💬 **Чтобы создать обращение:** Просто напиши свою проблему текстом прямо сюда.\n\nВыбери команду выше или опиши вопрос словами."

WELCOME_IN_TICKET_TEXT = "👋 Привет! Я бот поддержки Cult of Sad.\n\n🛠 **Доступные команды:**\n/status — проверить статус твоего тикета\n\n/close — закрыть обращение, если всё решено\n\n💬 **Чтобы создать обращение:** Просто напиши свою проблему текстом прямо сюда.\n\nВыбери команду выше или опиши вопрос словами. Твой диалог #{ref} активен."

WELCOME_ADMIN_TEXT = "Панель управления. Выбери раздел:"
WELCOME_OWNER_TEXT = "Панель владельца. Выбери раздел:"


async def _welcome_menu_for_user(
    conn: Any, user_row: Any
) -> tuple[str, Any, bool]:
    """Возвращает (текст, клавиатура, есть ли активный тикет) для пользователя."""
    ticket = None
    if user_row is not None:
        ticket = await repo.get_latest_open_ticket_for_user(conn, _field(user_row, "id"))
    if ticket is not None:
        ref = str(_field(ticket, "public_ref") or "")
        return (
            WELCOME_IN_TICKET_TEXT.format(ref=ref),
            dynamic_welcome_keyboard(
                scenario="in_ticket",
                ticket_ref=ref,
                ticket_id=int(_field(ticket, "id")),
            ),
            True,
        )
    return WELCOME_RETURNING_TEXT, dynamic_welcome_keyboard(scenario="returning"), False


async def _reply_to_callback(callback: CallbackQuery, text: str) -> None:
    """Отвечает на callback новым сообщением, оставляя меню под сообщением на месте."""
    message = callback.message
    if message is not None and hasattr(message, "answer"):
        await message.answer(text, parse_mode="HTML")
    else:
        await _edit_or_answer_callback(callback, text)
    await _safe_callback_answer(callback)


EXHALE_TEXT = (
    "🤫 Просто выдохнуть\n\n"
    "Можно ничего не делать. Вспомни, что дышать — уже достаточно.\n\n"
    "Когда захочется поговорить, нажми «💬 Начать разговор» в меню выше."
)

SETTINGS_TEXT = (
    "⚙️ <b>Настройки</b>\n\n"
    "• Язык интерфейса: русский\n"
    "• Уведомления: на все сообщения\n\n"
    "<i>Других личных настроек пока нет.</i>"
)


async def _my_dialogs_text(conn: Any, user_id: int) -> str:
    tickets = await repo.list_user_tickets(conn, user_id, limit=10)
    if not tickets:
        return (
            "📝 <b>Твои обращения</b>\n\n"
            "Пока нет обращений. Нажми «💬 Начать разговор», когда захочешь начать."
        )
    lines = ["📝 <b>Твои обращения</b>", ""]
    for ticket in tickets:
        ref = html.escape(str(_field(ticket, "public_ref") or "—"), quote=False)
        status = _user_status_phrase(_field(ticket, "status"))
        marker = "⚪" if str(_field(ticket, "status")) == "closed" else "🟢"
        lines.append(f"{marker} <b>#{ref}</b> — {status}")
    if len(tickets) >= 10:
        lines.append("\n<i>Показаны последние 10 обращений.</i>")
    return "\n".join(lines)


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


# Deep-link navigation payloads: /start <payload> из справки не открывает тикет.
_NAVIGATION_START_PAYLOADS = frozenset({"help_group"})


@user_router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """/start: регистрирует пользователя и показывает приветствие (текст только)."""
    if message.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, message.from_user.id):
        return
    existing_user = await repo.get_user_by_tg_id(conn, message.from_user.id)
    is_new = existing_user is None
    user = await _ensure_user_from_message(conn, message.from_user)

    payload = (message.text or "").partition(" ")[2].strip()

    text = await _welcome_for_user(
        conn,
        message.from_user.id,
        username=getattr(message.from_user, "username", None),
        user_row=user,
        is_new=is_new,
    )

    await message.answer(text)

    # Deep-link навигация из справки (/start help_group) не создаёт тикет
    # и не входит в ожидание сообщения. Сюда добавляются новые навигационные
    # payload'ы; обычные /start и t_<ref> идут ниже.
    if payload.lower() in _NAVIGATION_START_PAYLOADS:
        await message.answer(
            "Привет! Вы перешли из группы админов. Здесь вы можете "
            "использовать внутренние команды.\n\n"
            "Для полной справки отправьте /help."
        )
        return

    if payload.startswith("t_"):
        ticket = await repo.get_ticket_by_public_ref(conn, payload, user_id=_field(user, "id"))
        if ticket is not None:
            status = _user_status_phrase(_field(ticket, "status"))
            await message.answer(
                f"Тикет {payload}\nСтатус: {status}\n"
                "Чтобы написать ещё, просто отправьте сюда сообщение или /start."
            )
            return

    # Welcome message already sent above. No duplicate send.


async def _welcome_for_user(
    conn: Any,
    tg_user_id: int,
    *,
    username: str | None,
    user_row: Any,
    is_new: bool,
) -> str:
    """Возвращает текст приветствия для /start (клавиатура не используется)."""

    active_ticket = await repo.get_latest_open_ticket_for_user(
        conn, _field(user_row, "id")
    )
    if active_ticket is not None:
        ref = str(_field(active_ticket, "public_ref") or "")
        return WELCOME_IN_TICKET_TEXT.format(ref=ref)

    if is_new:
        return WELCOME_NEW_TEXT
    return WELCOME_RETURNING_TEXT


@user_router.message(Command("status"), F.chat.type != ChatType.PRIVATE)
async def cmd_status(message: Message) -> None:
    """Для совместимости: то же, что кнопка «📊 Статус обращения»."""
    if message.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, message.from_user.id):
        return
    text = await _status_text_for_tg_user(conn, message.from_user.id)
    if text is None:
        await message.answer(
            "У вас пока нет обращения. Нажмите /start, чтобы создать новое."
        )
        return
    await message.answer(text, parse_mode="HTML")


@user_router.message(Command("status"), F.chat.type == ChatType.PRIVATE)
async def cmd_status_private(message: Message) -> None:
    """В ЛС /status — тот же понятный формат, что и /myticket."""
    await cmd_myticket(message)


def _format_wait_time(created_at: str | None) -> str:
    """Сколько времени назад создан тикет: '15 мин', '2 ч', '3 дн'."""
    if not created_at:
        return "—"
    try:
        raw = str(created_at).strip().replace("Z", "+00:00")
        created = datetime.fromisoformat(raw)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        seconds = max(0, int((datetime.now(timezone.utc) - created).total_seconds()))
    except ValueError:
        return "—"
    minutes = seconds // 60
    if minutes < 1:
        return "меньше минуты"
    if minutes < 60:
        return f"{minutes} мин"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} ч" if minutes % 60 == 0 else f"{hours} ч {minutes % 60} мин"
    days = hours // 24
    return f"{days} дн" if hours % 24 == 0 else f"{days} дн {hours % 24} ч"


_ACTIVE_STAGE_LABELS = {
    "open": "🟢 Новый",
    "in_progress": "🟡 В работе",
    "waiting_user": "🟡 Ожидание ответа",
}


async def _active_user_id(conn: Any, tg_user_id: int) -> int | None:
    user = await repo.get_user_by_tg_id(conn, tg_user_id)
    return int(_field(user, "id")) if user is not None else None


async def _active_ticket_status_text(conn: Any, user_id: int) -> str | None:
    """Формат /myticket: последний активный тикет или None, если активных нет."""
    ticket = await repo.get_latest_open_ticket_for_user(conn, user_id)
    if ticket is None:
        return None
    details = await repo.get_ticket_details(conn, int(_field(ticket, "id"))) or ticket
    ref = html.escape(str(_field(details, "public_ref") or "—"), quote=False)
    category = html.escape(str(_field(details, "category_name") or "—"), quote=False)
    status = str(_field(details, "status") or "open")
    stage = _ACTIVE_STAGE_LABELS.get(status, "🟢 Новый")
    admin_tag = _field(details, "assigned_admin_tag")
    if _field(details, "assigned_admin_id") is None:
        admin_name = "пока не назначен"
    else:
        admin_name = str(admin_tag).lstrip("#") if admin_tag else "неизвестен"
    return (
        f"📋 Статус вашего обращения\n"
        f"Тема: {category}\n"
        f"Этап: {stage}\n"
        f"Админ: {html.escape(admin_name, quote=False)}\n"
        f"Время ожидания: {_format_wait_time(_field(details, 'created_at'))}"
    )


async def _refresh_ticket_card(
    bot: Bot,
    conn: Any,
    ticket_id: int,
    *,
    taken: bool | None = None,
) -> None:
    """Обновляет карточку в админ-группе (текст и, при необходимости, клавиатуру)."""
    card = await repo.get_ticket_card_message(conn, ticket_id)
    if card is None:
        return
    details = await repo.get_ticket_details(conn, ticket_id)
    if details is None:
        return
    markup = None
    if taken is not None:
        markup = ticket_card_keyboard(ticket_id, taken=taken)
    try:
        await bot.edit_message_text(
            chat_id=int(card["tg_group_chat_id"]),
            message_id=int(card["tg_group_message_id"]),
            text=_ticket_card_text(
                details,
                preview=await _ticket_preview(conn, ticket_id),
            ),
            reply_markup=markup,
            parse_mode="HTML",
        )
    except Exception:
        logger.debug("Не удалось обновить карточку тикета %s", ticket_id, exc_info=True)


async def _notify_admins_user_closed(bot: Bot, public_ref: str) -> None:
    try:
        await bot.send_message(
            chat_id=settings.admin_group_id,
            text="🔒 Пользователь закрыл тикет.",
        )
    except Exception:
        logger.warning("Не удалось уведомить админ-группу о закрытии тикета")


@user_router.message(Command("myticket"), F.chat.type == ChatType.PRIVATE)
async def cmd_myticket(message: Message) -> None:
    """/myticket — статус последнего активного обращения (только ЛС)."""
    if message.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, message.from_user.id):
        return
    user_id = await _active_user_id(conn, message.from_user.id)
    if user_id is None:
        await message.answer("У вас сейчас нет открытых обращений.")
        return
    text = await _active_ticket_status_text(conn, user_id)
    if text is None:
        await message.answer("У вас сейчас нет открытых обращений.")
        return
    await message.answer(text)


@user_router.message(Command("close"), F.chat.type == ChatType.PRIVATE)
async def cmd_close(message: Message, bot: Bot) -> None:
    """/close — закрыть активное обращение пользователем (только ЛС)."""
    if message.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, message.from_user.id):
        return
    user_id = await _active_user_id(conn, message.from_user.id)
    if user_id is None:
        await message.answer("У вас сейчас нет открытых обращений.")
        return
    ticket = await repo.get_latest_open_ticket_for_user(conn, user_id)
    if ticket is None:
        await message.answer("У вас сейчас нет открытых обращений.")
        return
    ticket_id = int(_field(ticket, "id"))
    closed = await repo.close_ticket_with_reason(conn, ticket_id, "user_closed")
    if closed is None:
        await message.answer("У вас сейчас нет открытых обращений.")
        return
    await _refresh_ticket_card(bot, conn, ticket_id, taken=None)
    await _notify_admins_user_closed(bot, str(_field(closed, "public_ref")))
    try:
        sent = await message.answer("✅ Обращение закрыто. Спасибо!")
        await repo.insert_message(
            conn,
            ticket_id=ticket_id,
            sender_type="system",
            tg_chat_id=message.chat.id,
            tg_message_id=sent.message_id,
            kind="text",
            text="Обращение закрыто пользователем.",
        )
    except Exception:
        logger.warning(
            "Не удалось уведомить пользователя о закрытии тикета %s",
            ticket_id,
            exc_info=True,
        )


@user_router.callback_query(F.data == MENU_MY_TICKET_CALLBACK)
async def my_ticket_callback(callback: CallbackQuery) -> None:
    """Кнопка «📍 Мой тикет» в меню пользователя."""
    if callback.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    user_id = await _active_user_id(conn, callback.from_user.id)
    if user_id is None:
        await _safe_callback_answer(
            callback,
            "У вас сейчас нет открытых обращений.",
            show_alert=True,
        )
        return
    text = await _active_ticket_status_text(conn, user_id)
    if text is None:
        await _safe_callback_answer(
            callback,
            "У вас сейчас нет открытых обращений.",
            show_alert=True,
        )
        return
    await callback.answer()
    message = callback.message
    if message is not None and hasattr(message, "answer"):
        await message.answer(text)


@user_router.callback_query(F.data.startswith(MENU_CLOSE_TICKET_PREFIX + ":"))
async def close_ticket_callback(callback: CallbackQuery) -> None:
    """Кнопка «✅ Закрыть обращение» в меню пользователя."""
    if callback.from_user is None or callback.data is None:
        return
    parts = callback.data.split(":")
    ticket_id = _part_int(parts, 2)
    if ticket_id is None:
        await _safe_callback_answer(callback, "Некорректный ID тикета.", show_alert=True)
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    ticket = await repo.get_ticket_details(conn, ticket_id)
    user_id = await _active_user_id(conn, callback.from_user.id)
    if ticket is None or user_id is None or int(_field(ticket, "user_id")) != user_id:
        await _safe_callback_answer(
            callback,
            "Это обращение не ваше или уже закрыто.",
            show_alert=True,
        )
        return
    if str(_field(ticket, "status")) == "closed":
        await _safe_callback_answer(callback, "Обращение уже закрыто.")
        return
    closed = await repo.close_ticket_with_reason(conn, ticket_id, "user_closed")
    if closed is None:
        await _safe_callback_answer(callback, "Обращение уже закрыто.")
        return
    bot = cast(Bot, callback.bot)
    await _refresh_ticket_card(bot, conn, ticket_id, taken=None)
    await _notify_admins_user_closed(
        bot,
        str(_field(closed, "public_ref")),
    )
    await _safe_callback_answer(
        callback,
        "✅ Обращение закрыто. Спасибо!",
    )
    message = callback.message
    if message is not None and hasattr(message, "answer"):
        try:
            sent = await message.answer("✅ Обращение закрыто. Спасибо!")
            await repo.insert_message(
                conn,
                ticket_id=ticket_id,
                sender_type="system",
                tg_chat_id=message.chat.id,
                tg_message_id=sent.message_id,
                kind="text",
                text="Обращение закрыто пользователем.",
            )
        except Exception:
            logger.warning(
                "Не удалось уведомить пользователя о закрытии тикета %s",
                ticket_id,
                exc_info=True,
            )


@user_router.callback_query(F.data == MENU_STATUS_CALLBACK)
async def status_check(callback: CallbackQuery) -> None:
    """Кнопка «📊 Статус обращения»: понятный статус открытого тикета."""
    if callback.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _safe_callback_answer(callback, "Уже обработано.")
        return
    text = await _status_text_for_tg_user(conn, callback.from_user.id)
    if text is None:
        await _safe_callback_answer(
            callback,
            "У вас пока нет обращения. Нажмите /start, чтобы создать новое.",
            show_alert=True,
        )
        return
    await callback.answer()
    message = callback.message
    if message is not None and hasattr(message, "answer"):
        await message.answer(text, parse_mode="HTML")


async def _restore_welcome_menu(
    bot: Bot,
    conn: Any,
    user_id: int,
    *,
    message_id: int | None = None,
    chat_id: int | None = None,
) -> None:
    """Возвращает сообщение меню с актуальной клавиатурой после создания тикета."""
    ticket = await repo.get_latest_open_ticket_for_user(conn, user_id)
    if ticket is not None:
        ref = str(_field(ticket, "public_ref") or "")
        text = WELCOME_IN_TICKET_TEXT.format(ref=ref)
        markup = dynamic_welcome_keyboard(
            scenario="in_ticket",
            ticket_ref=ref,
            ticket_id=int(_field(ticket, "id")),
        )
    else:
        text = WELCOME_RETURNING_TEXT
        markup = dynamic_welcome_keyboard(scenario="returning")
    if message_id is None or chat_id is None:
        return
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=markup,
        )
    except Exception as exc:
        detail = f"{getattr(exc, 'message', '')} {exc}".lower()
        if "message is not modified" in detail:
            # Меню уже в нужном виде — дублировать не нужно.
            return
        logger.debug("Не удалось обновить меню после создания тикета", exc_info=True)
        try:
            await bot.send_message(chat_id=user_id, text=text, reply_markup=markup)
        except Exception:
            logger.debug("Не удалось отправить меню после создания тикета", exc_info=True)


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
    user = await _ensure_user_from_message(conn, callback.from_user)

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
    """Welcome: «Стать админом» -> инструкция + меню для возврата."""
    if callback.from_user is None or callback.data is None:
        return
    conn = get_conn()
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _safe_callback_answer(callback, "Уже обрабатывается…")
        return

    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    user = await _ensure_user_from_message(conn, callback.from_user)
    _, reply_markup, has_active_ticket = await _welcome_menu_for_user(conn, user)

    await state.clear()
    support = getattr(settings, "support_username", "@TEH33helL7bot")
    text = (
        "💬 Стать администратором\n\n"
        "Хотите помогать в CULT OF THE SAD?\n"
        f"Для подачи заявки напишите нашей технической поддержке: {support}\n\n"
    )
    text += (
        "Кнопки ниже ведут в твой активный диалог."
        if has_active_ticket
        else "Кнопки ниже вернут вас в главное меню."
    )
    await _edit_or_answer_callback(callback, text, reply_markup=reply_markup)
    await _safe_callback_answer(callback)


@user_router.callback_query(F.data == MENU_EXHALE_CALLBACK)
async def exhale(callback: CallbackQuery) -> None:
    """«🤫 Просто выдохнуть»: спокойное сообщение, без тикета и записей."""
    if callback.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    await _reply_to_callback(callback, EXHALE_TEXT)


@user_router.callback_query(F.data == MENU_MY_DIALOGS_CALLBACK)
async def my_dialogs(callback: CallbackQuery) -> None:
    """«📝 Мои диалоги»: последние обращения пользователя без лишних деталей."""
    if callback.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    user = await repo.get_user_by_tg_id(conn, callback.from_user.id)
    if user is None:
        await _reply_to_callback(
            callback,
            "Пока нет обращений. Нажми «💬 Начать разговор», когда захочешь начать.",
        )
        return
    await _reply_to_callback(callback, await _my_dialogs_text(conn, int(_field(user, "id"))))


@user_router.callback_query(F.data == MENU_SETTINGS_CALLBACK)
async def menu_settings(callback: CallbackQuery) -> None:
    """«⚙️ Настройки»: текущие личные параметры (их пока минимум)."""
    if callback.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    await _reply_to_callback(callback, SETTINGS_TEXT)


@user_router.callback_query(F.data == MENU_CONTINUE_TICKET_CALLBACK)
async def continue_my_ticket(callback: CallbackQuery) -> None:
    """«💬 Продолжить диалог»: показывает статус активного тикета и просит написать."""
    if callback.from_user is None:
        return
    conn = get_conn()
    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    user = await repo.get_user_by_tg_id(conn, callback.from_user.id)
    if user is None:
        await _reply_to_callback(
            callback,
            "У тебя пока нет обращения. Нажми «💬 Начать разговор», когда захочешь начать.",
        )
        return
    ticket = await repo.get_latest_open_ticket_for_user(conn, int(_field(user, "id")))
    if ticket is None:
        await _reply_to_callback(
            callback,
            "Активного диалога нет. Нажми «💬 Начать разговор», когда захочешь начать.",
        )
        return
    text = await _status_text_for_user(conn, int(_field(user, "id")))
    if text is None:
        text = "Диалог найден, но детали недоступны. Напиши сюда сообщение — продолжим."
    else:
        text += "\n\nЧтобы продолжить — просто напиши сообщение сюда."
    await _reply_to_callback(callback, text)


@user_router.callback_query(F.data.startswith(MENU_CLOSE_TICKET_PREFIX + ":"))
async def close_my_ticket(callback: CallbackQuery, bot: Bot) -> None:
    """«🛑 Завершить диалог»: закрывает только тикет текущего пользователя."""
    if callback.from_user is None or callback.data is None:
        return
    try:
        ticket_id = int(callback.data.split(":", 2)[2])
    except (IndexError, ValueError):
        await _safe_callback_answer(callback, "Не нашёл этот диалог.")
        return
    conn = get_conn()
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _safe_callback_answer(callback, "Уже обрабатывается…")
        return
    if await repo.is_user_banned(conn, callback.from_user.id):
        await _safe_callback_answer(callback)
        return
    user = await _ensure_user_from_message(conn, callback.from_user)
    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None or int(_field(ticket, "user_id")) != int(_field(user, "id")):
        await _safe_callback_answer(callback, "Не нашёл этот диалог.")
        return
    closed = await repo.close_ticket_with_reason(conn, ticket_id, "closed_by_user")
    if closed is None:
        await _safe_callback_answer(callback, "Диалог уже закрыт.")
        return
    await _safe_callback_answer(callback, "Диалог завершён.")
    message = callback.message
    if message is not None:
        await _restore_welcome_menu(
            bot,
            conn,
            int(_field(user, "id")),
            message_id=getattr(message, "message_id", None),
            chat_id=getattr(getattr(message, "chat", None), "id", None),
        )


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
    user = await _ensure_user_from_message(conn, callback.from_user)

    slug = callback.data.split(":", 1)[1]
    category = await repo.get_category_by_slug(conn, slug)
    if category is None or not _field(category, "is_active", 1):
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
            "welcome_message_id": (
                callback.message.message_id if callback.message is not None else None
            ),
            "welcome_chat_id": (
                callback.message.chat.id if callback.message is not None else None
            ),
        }
    )
    logger.debug(f"DEBUG CREATE TICKET: category_chosen saved category_id={_field(category, 'id')}")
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
    user = await _ensure_user_from_message(conn, message.from_user)

    if await repo.has_shadow_watchers(conn, message.from_user.id):
        await state.clear()
        await message.answer(
            "Вы в режиме наблюдения. Отключите его командой /unshadow, чтобы писать в тикеты."
        )
        return

    # Открытый тикет = продолжение диалога, а не новое обращение:
    # пишем в существующий тикет и не применяем валидацию первого сообщения.
    if await repo.get_latest_open_ticket_id_for_user(conn, _field(user, "id")) is not None:
        await state.clear()
        await user_followup_message(message, bot)
        return

    data = await state.get_data()
    logger.debug(f"DEBUG CREATE TICKET: state data={data}")
    logger.debug(f"DEBUG CREATE TICKET: state data from get_state()")
    welcome_message_id = data.get("welcome_message_id")
    welcome_chat_id = data.get("welcome_chat_id")
    category_id = data.get("category_id")
    logger.debug(f"DEBUG CREATE TICKET: category_id={category_id}, welcome_message_id={welcome_message_id}, welcome_chat_id={welcome_chat_id}")
    if category_id is None:
        await state.clear()
        await _show_categories(message, conn, prefix="Выберите категорию обращения:")
        return

    content = extract_message_content(message)
    if content is None:
        await message.answer(
            "Поддерживаются текст, фото, видео, голосовые, кружочки, документы, стикеры и GIF."
        )
        return

    # Валидация только текста первого сообщения нового диалога.
    # Медиа (фото/голос/стикер) не проверяем: у них нет текстового сообщения.
    if content.kind == "text":
        verdict = validate_message_text(content.text or "")
        if not verdict.is_valid:
            log_validation_blocked(message.from_user.id, verdict.reason or "unknown")
            # Состояние остаётся waiting_message: следующее сообщение
            # снова проверит и, если оно валидно, создаст тикет.
            await message.answer(BLOCKED_MESSAGE_TEXT)
            return

    # Анти-спам: новые тикеты ограничены, владельцы/co-owner не ограничены.
    user_tg_id = int(message.from_user.id)
    exempt = await is_spam_exempt(user_tg_id)
    logger.debug(f"DEBUG CREATE TICKET: category_id from state={data.get('category_id')}")
    logger.debug(f"DEBUG CREATE TICKET: all state data keys={list(data.keys())}")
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
    card = None
    group_content = None
    try:
        card = await bot.send_message(
            chat_id=settings.admin_group_id,
            text=_ticket_card_text(
                dict(ticket),
                preview=content.text or content.caption,
                user_name=_card_display_name(message.from_user),
            ),
            reply_markup=ticket_card_keyboard(ticket_id),
            parse_mode="HTML",
        )
        group_content = await _send_content(
            bot,
            settings.admin_group_id,
            content,
            prefix=_user_name_prefix(message),
        )
    except Exception as exc:
        if _is_file_too_big(exc):
            logger.warning("Файл слишком большой для тикета %s", ticket_id)
        else:
            logger.exception("Не удалось отправить тикет %s в админ-группу", ticket_id)
        if card is not None:
            await _delete_admin_message(
                bot, settings.admin_group_id, getattr(card, "message_id", None)
            )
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
        if _is_file_too_big(exc):
            await message.answer(
                "Извини, этот файл слишком большой для пересылки. "
                "Попробуй отправить что-то поменьше"
            )
        else:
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

    # Упоминания админов по #тегам: отправка в фоне, на тикет не влияет.
    schedule_mention_notifications(
        bot=bot,
        ticket_id=ticket_id,
        group_chat_id=settings.admin_group_id,
        group_message_id=group_content.message_id,
        text=content.text or content.caption,
        user_first_name=message.from_user.first_name
        or _display_full_name(message.from_user),
    )

    try:
        await relay_shadow_message(bot, conn, ticket, content, "user")
    except Exception:
        logger.warning(
            "SHADOW: relay после сообщения пользователя не удался ticket=%s",
            ticket_id,
            exc_info=True,
        )

    # Автоназначение по расписанию: карточка уже опубликована, поэтому при
    # успехе обновляем её (кнопка «Взять в работу» исчезает) и пишем ЛС админу.
    # Если назначить некого — тикет остаётся в общей очереди, владельцы уведомлены.
    try:
        result = await route_new_ticket(conn, ticket)
        if result.admin is not None and result.ticket is not None:
            fresh = result.ticket
            card_text = _ticket_card_text(
                fresh,
                preview=await _ticket_preview(conn, ticket_id),
                user_name=_card_display_name(message.from_user),
            )
            try:
                await card.edit_text(
                    card_text,
                    reply_markup=ticket_card_keyboard(ticket_id, taken=True),
                    parse_mode="HTML",
                )
            except Exception:
                logger.warning(
                    "Не удалось обновить карточку тикета %s после автоназначения",
                    ticket_id,
                    exc_info=True,
                )
            await notify_assigned_admin(
                bot, result.admin, fresh, reason=result.reason
            )
        else:
            await notify_owners_on_fallback(
                bot,
                conn,
                result.ticket or ticket,
                category_name=data.get("category_name"),
            )
    except Exception:
        logger.exception("Автоназначение тикета %s не удалось", ticket_id)

    await state.clear()
    await _restore_welcome_menu(
        bot,
        conn,
        _field(user, "id"),
        message_id=welcome_message_id,
        chat_id=welcome_chat_id,
    )
    await message.answer(
        "✅ <b>Ваш запрос принят!</b>\n\n"
        "Мы передали его администраторам. Обычно отвечаем в течение 15 минут.\n\n"
        "📨 <b>Ответ придет сюда</b>, в этот чат. "
        "Пожалуйста, не удаляйте сообщения, чтобы мы могли вам ответить.",
        parse_mode="HTML",
    )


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
    user = await _ensure_user_from_message(conn, message.from_user)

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
        await message.answer(
            "Поддерживаются текст, фото, видео, голосовые, кружочки, документы, стикеры и GIF."
        )
        return

    ticket = await repo.get_ticket_details(conn, ticket_id)
    header = None
    group_content = None
    try:
        header = await bot.send_message(
            chat_id=settings.admin_group_id,
            text=f"📩 Новое сообщение\n{ticket_headline(ticket, html=False)}",
        )
        group_content = await _send_content(
            bot,
            settings.admin_group_id,
            content,
            prefix=_user_name_prefix(message),
        )
    except Exception as exc:
        if _is_file_too_big(exc):
            logger.warning("Файл слишком большой для тикета %s", ticket_id)
        else:
            logger.exception(
                "Не удалось отправить сообщение по тикету %s в админ-группу",
                ticket_id,
            )
        if header is not None:
            await _delete_admin_message(
                bot, settings.admin_group_id, getattr(header, "message_id", None)
            )
        if _is_file_too_big(exc):
            await message.answer(
                "Извини, этот файл слишком большой для пересылки. "
                "Попробуй отправить что-то поменьше"
            )
        else:
            await message.answer("Не удалось отправить сообщение. Попробуйте ещё раз.")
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
        conn, ticket_id=ticket_id, group_chat_id=settings.admin_group_id, group_message_id=header.message_id
    )
    await repo.insert_group_mapping(
        conn,
        ticket_id=ticket_id,
        group_chat_id=settings.admin_group_id,
        group_message_id=group_content.message_id,
    )

    # Упоминания админов по #тегам: отправка в фоне, на тикет не влияет.
    schedule_mention_notifications(
        bot=bot,
        ticket_id=ticket_id,
        group_chat_id=settings.admin_group_id,
        group_message_id=group_content.message_id,
        text=content.text or content.caption,
        user_first_name=message.from_user.first_name
        or _display_full_name(message.from_user),
    )
    await repo.mark_ticket_user_followup(conn, ticket_id)
    # Статус меняется на «В ожидании» — обновляем карточку, чтобы админ видел актуальный статус.
    fresh = await repo.get_ticket_details(conn, ticket_id)
    card_message = await repo.get_ticket_card_message(conn, ticket_id)
    if fresh is not None and card_message is not None:
        try:
            await bot.edit_message_text(
                chat_id=int(_field(card_message, "tg_group_chat_id")),
                message_id=int(_field(card_message, "tg_group_message_id")),
                text=_ticket_card_text(
                    fresh,
                    preview=await _ticket_preview(conn, ticket_id),
                ),
                parse_mode="HTML",
            )
        except Exception:
            logger.debug(
                "Не удалось обновить карточку после ответа пользователя ticket=%s",
                ticket_id,
                exc_info=True,
            )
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


class NotCommand(BaseFilter):
    """Не пропускать команды: они обрабатываются отдельными роутерами."""

    async def __call__(self, message: Message) -> bool | dict[str, Any]:
        return not (message.text and message.text.lstrip().startswith("/"))


@admin_router.message(
    F.chat.id == settings.admin_group_id,
    HasReplyTo(),
    NotCommand(),
)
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
    if await training_registry.is_trainee(int(message.from_user.id)):
        content = extract_message_content(message)
        if content is None:
            await message.reply("Этот тип сообщения не поддерживается как черновик.")
            return
        await handle_trainee_reply(
            message=message, content=content, bot=bot, admin=admin, ticket=ticket
        )
        return
    if not await _admin_can_access_ticket(conn, admin, ticket):
        await message.reply("Нет доступа к категории этого тикета.")
        return

    # Хоткей: reply + первое слово = триггер; текст берём из БД, а не из сообщения.
    used_hotkey = await match_reply_hotkey(message, admin)
    if used_hotkey is not None:
        content = MessageContent(kind="text", text=str(used_hotkey["content"]))
    else:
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

    if used_hotkey is not None:
        try:
            await message.delete()
            delete_result = "deleted"
        except Exception:
            logger.warning(
                "Не удалось удалить сообщение хоткея %s в группе %s",
                message.message_id,
                message.chat.id if message.chat is not None else None,
                exc_info=True,
            )
            delete_result = "delete_failed"
        log_hotkey_usage(
            admin_id=int(admin["id"]),
            tg_id=int(message.from_user.id),
            trigger=str(used_hotkey["trigger"]),
            ticket_id=ticket_id,
            content_length=len(str(used_hotkey["content"])),
            result=delete_result,
        )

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


async def _handle_ticket_history(callback: CallbackQuery) -> None:
    """Показывает админу контекст пользователя: статистику, темы и выдержку."""
    if callback.from_user is None or callback.data is None:
        return
    try:
        ticket_id = int(callback.data.split(":")[2])
    except (IndexError, ValueError):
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

    history = await collect_user_history(conn, int(_field(ticket, "user_id")), ticket_id)
    card_text = _ticket_card_text(
        ticket,
        preview=await _ticket_preview(conn, ticket_id),
    )
    card_text = f"{card_text}\n\n{format_history_block(history)}"
    markup = ticket_card_keyboard(
        ticket_id,
        taken=_field(ticket, "assigned_admin_id") is not None,
    )

    card_message = callback.message
    edited = False
    already_shown = False
    if card_message is not None and hasattr(card_message, "edit_text"):
        try:
            await cast(Message, card_message).edit_text(
                card_text,
                reply_markup=markup,
                parse_mode="HTML",
            )
            edited = True
        except Exception as exc:
            detail = f"{getattr(exc, 'message', '')} {exc}".lower()
            if "message is not modified" in detail:
                # Второй клик по той же карточке: текст уже содержит историю.
                already_shown = True
            else:
                logger.warning(
                    "Не удалось обновить карточку тикета %s с историей",
                    ticket_id,
                    exc_info=True,
                )
    if not edited and not already_shown and card_message is not None and hasattr(card_message, "answer"):
        try:
            await card_message.answer(card_text, reply_markup=markup, parse_mode="HTML")
            edited = True
        except Exception:
            logger.warning(
                "Не удалось отправить историю тикета %s отдельным сообщением",
                ticket_id,
                exc_info=True,
            )

    if already_shown:
        await _safe_callback_answer(callback, "История уже показана.")
    elif edited:
        await _safe_callback_answer(callback, "История загружена.")
    else:
        await _safe_callback_answer(callback, "Не удалось открыть историю.", show_alert=True)


async def sync_ticket_card_keyboards(bot: Bot, conn: Any, *, limit: int = 200) -> int:
    """Приводит клавиатуры существующих карточек к минимальному набору.

    Выполняется один раз при запуске бота: старые карточки не пересоздаются,
    поэтому их клавиатуру обновляем на месте (текст не трогаем).
    """
    tickets = await repo.list_active_tickets_for_card_sync(conn, limit=limit)
    updated = 0
    skipped = 0
    for ticket in tickets:
        mapping = await repo.get_ticket_card_message(conn, int(_field(ticket, "id")))
        if mapping is None:
            skipped += 1
            continue
        try:
            await bot.edit_message_reply_markup(
                chat_id=int(mapping["tg_group_chat_id"]),
                message_id=int(mapping["tg_group_message_id"]),
                reply_markup=ticket_card_keyboard(
                    int(_field(ticket, "id")),
                    taken=_field(ticket, "assigned_admin_id") is not None,
                ),
            )
            updated += 1
        except Exception as exc:
            detail = f"{getattr(exc, 'message', '')} {exc}".lower()
            if "message is not modified" in detail:
                # Клавиатура уже обновлена (повторный запуск) — это не ошибка.
                updated += 1
                continue
            skipped += 1
            logger.warning(
                "Не удалось обновить клавиатуру карточки тикета %s",
                _field(ticket, "id"),
                exc_info=True,
            )
    logger.info("[HISTORY] Клавиатуры карточек: обновлено %s, пропущено %s", updated, skipped)
    return updated


@admin_router.callback_query(F.data.startswith("ticket:history:"))
async def ticket_history_callback(callback: CallbackQuery, bot: Bot) -> None:
    """История тикета по callback (совместимость со старыми карточками)."""
    await _handle_ticket_history(callback)


@admin_router.message(Command("history"))
async def ticket_history_command(message: Message) -> None:
    """История тикета без кнопки: /history <public_ref>."""
    if message.from_user is None:
        return
    parts = (message.text or "").split(maxsplit=1)
    ref = parts[1].strip().lstrip("#") if len(parts) > 1 else ""
    if not ref:
        await message.answer(
            "Использование: /history <ID тикета>, например /history t_ab12cd34"
        )
        return

    conn = get_conn()
    admin = await _resolve_admin(conn, message.from_user.id, message.from_user.username)
    if admin is None:
        await message.answer("Нет доступа.")
        return

    ticket = await repo.get_ticket_by_public_ref(conn, ref)
    if ticket is None:
        await message.answer("Тикет не найден.")
        return

    details = await repo.get_ticket_details(conn, int(_field(ticket, "id")))
    if details is None or not await _admin_can_access_ticket(conn, admin, details):
        await message.answer("Нет доступа к категории тикета.")
        return

    history = await collect_user_history(
        conn, int(_field(details, "user_id")), int(_field(details, "id"))
    )
    text = _ticket_card_text(
        details,
        preview=await _ticket_preview(conn, int(_field(details, "id"))),
    )
    text = f"{text}\n\n{format_history_block(history)}"
    await message.answer(
        text,
        reply_markup=ticket_card_keyboard(
            int(_field(details, "id")),
            taken=_field(details, "assigned_admin_id") is not None,
        ),
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data.startswith("ticket:"))
async def ticket_callback(callback: CallbackQuery, bot: Bot) -> None:
    """Кнопки карточки: взять в работу / закрыть (с защитой от двойного клика)."""
    if callback.from_user is None or callback.data is None:
        return
    parts = callback.data.split(":")
    new_priority = 0
    if len(parts) == 4 and parts[0] == "ticket" and parts[1] == "priority":
        try:
            ticket_id = int(parts[2])
            new_priority = int(parts[3])
        except ValueError:
            return
        if new_priority not in (0, 1, 2):
            return
    elif len(parts) == 3 and parts[0] == "ticket" and parts[1] in {"take", "close"}:
        try:
            ticket_id = int(parts[2])
        except ValueError:
            return
    else:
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

    if parts[1] == "priority":
        if _field(ticket, "status") == "closed":
            await _safe_callback_answer(callback, "Тикет уже закрыт.")
            return
        old_priority = int(_field(ticket, "priority", 0) or 0)
        if old_priority == new_priority:
            await _safe_callback_answer(
                callback, f"Приоритет уже {format_priority(new_priority)}."
            )
            return
        updated = await repo.set_ticket_priority(conn, ticket_id, new_priority)
        if updated is None:
            await _safe_callback_answer(callback, "Тикет не найден.", show_alert=True)
            return
        fresh = await repo.get_ticket_details(conn, ticket_id) or updated
        log_priority_change(
            ticket_id=ticket_id,
            public_ref=str(_field(fresh, "public_ref")),
            admin_id=int(_field(admin, "id")),
            admin_tag=str(_field(admin, "display_tag")),
            old_priority=old_priority,
            new_priority=new_priority,
        )
        await _log_activity_safely(
            conn,
            _field(admin, "id"),
            "other",
            ticket_id=ticket_id,
            message_id=getattr(callback.message, "message_id", None),
        )
        card_text = _ticket_card_text(
            fresh,
            preview=await _ticket_preview(conn, ticket_id),
        )
        taken = _field(fresh, "assigned_admin_id") is not None
        card_message = callback.message
        if card_message is not None and hasattr(card_message, "edit_text"):
            try:
                await cast(Message, card_message).edit_text(
                    card_text,
                    reply_markup=ticket_card_keyboard(ticket_id, taken=taken),
                    parse_mode="HTML",
                )
            except Exception:
                logger.warning(
                    "Не удалось обновить карточку тикета %s после смены приоритета",
                    ticket_id,
                    exc_info=True,
                )
                await _edit_callback_markup(
                    callback, ticket_card_keyboard(ticket_id, taken=taken)
                )
        else:
            await _edit_callback_markup(
                callback, ticket_card_keyboard(ticket_id, taken=taken)
            )
        await _safe_callback_answer(callback, f"Приоритет: {format_priority(new_priority)}.")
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
        if await repo.is_dnd_admin(conn, int(_field(admin, "id"))):
            await _safe_callback_answer(
                callback,
                "Вы в режиме DND: тикет можно взять после /dnd_off.",
                show_alert=True,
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

        details = await repo.get_ticket_details(conn, ticket_id) or updated
        card_text = _ticket_card_text(
            details,
            preview=await _ticket_preview(conn, ticket_id),
        )
        card_message = callback.message
        if card_message is not None and hasattr(card_message, "edit_text"):
            try:
                await cast(Message, card_message).edit_text(
                    card_text,
                    reply_markup=ticket_card_keyboard(ticket_id, taken=True),
                    parse_mode="HTML",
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
    details = await repo.get_ticket_details(conn, ticket_id)
    if details is not None:
        card_text = _ticket_card_text(
            details,
            preview=await _ticket_preview(conn, ticket_id),
        )
        card_message = callback.message
        if card_message is not None and hasattr(card_message, "edit_text"):
            try:
                await cast(Message, card_message).edit_text(card_text, parse_mode="HTML")
            except Exception:
                logger.debug(
                    "Не удалось обновить текст карточки закрытого тикета %s",
                    ticket_id,
                    exc_info=True,
                )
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
            text=(
                "✅ Обращение завершено\n"
                "Спасибо за обращение!"
            ),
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
    schedule_feedback_request(bot, conn, ticket_id)

    await _safe_callback_answer(callback, "Тикет закрыт.")
    await _edit_callback_markup(callback, None)


# --- команды админов: /take, /done, /sos, /transfer ------------------------


async def _ticket_id_from_group_reply(
    conn: Any, message: Message
) -> int | None:
    if message.reply_to_message is None:
        return None
    return await repo.get_ticket_id_by_group_message(
        conn,
        group_chat_id=message.chat.id,
        group_message_id=message.reply_to_message.message_id,
    )


async def _active_assigned_ticket(
    conn: Any, admin_id: int
) -> Any | None:
    tickets = await repo.list_assigned_tickets(conn, admin_id, limit=10)
    for ticket in tickets:
        if str(_field(ticket, "status")) != "closed":
            return ticket
    return None


async def _admin_ticket_from_message(
    conn: Any,
    message: Message,
    admin: Any,
    *,
    allow_assigned_fallback: bool = True,
) -> tuple[Any, int] | None:
    """Тикет по reply или (если разрешено) активный тикет админа."""
    if message.reply_to_message is not None:
        ticket_id = await _ticket_id_from_group_reply(conn, message)
        if ticket_id is None:
            return None
    elif allow_assigned_fallback:
        ticket = await _active_assigned_ticket(conn, int(_field(admin, "id")))
        if ticket is None:
            return None
        ticket_id = int(_field(ticket, "id"))
    else:
        return None
    details = await repo.get_ticket_details(conn, ticket_id)
    if details is None:
        return None
    if not await _admin_can_access_ticket(conn, admin, details):
        return None
    return details, ticket_id


async def _notify_user_taken(
    bot: Bot,
    conn: Any,
    ticket: Any,
    admin: Any,
) -> bool:
    tag = str(_field(admin, "display_tag"))
    text = (
        f"Ваш тикет взял в работу администратор {format_display_tag(tag)}.\n"
        f"CULT OF THE SAD ➜ {format_display_tag(tag)}"
    )
    user_tg_id = int(_field(ticket, "user_tg_id"))
    try:
        sent = await bot.send_message(chat_id=user_tg_id, text=text)
    except Exception:
        logger.warning(
            "Не удалось уведомить пользователя user_id=%s о назначении тикета %s",
            _field(ticket, "user_id"),
            _field(ticket, "id"),
            exc_info=True,
        )
        return False
    try:
        await repo.insert_message(
            conn,
            ticket_id=int(_field(ticket, "id")),
            sender_type="system",
            tg_chat_id=user_tg_id,
            tg_message_id=sent.message_id,
            kind="text",
            text=text,
        )
    except Exception:
        logger.warning(
            "Назначение тикета %s сохранено, но уведомление не записано в историю",
            _field(ticket, "id"),
            exc_info=True,
        )
    return True


async def _execute_transfer(
    conn: Any,
    bot: Bot,
    admin: Any,
    ticket_id: int,
    new_admin: Any,
    reason: str | None,
    *,
    tg_chat_id: int,
    tg_message_id: int,
) -> str:
    old = await repo.get_ticket_details(conn, ticket_id)
    if old is None:
        return "Тикет не найден."
    if str(_field(old, "status")) == "closed":
        return "Тикет уже закрыт."
    new_admin_id = int(_field(new_admin, "id"))
    if int(_field(old, "assigned_admin_id") or 0) == new_admin_id:
        return "Тикет уже назначен этому админу."
    if not _field(new_admin, "is_active", 1):
        return "Админ деактивирован."
    if _field(new_admin, "is_on_vacation") and int(_field(admin, "tg_user_id")) not in settings.owner_ids:
        return "Админ на отдыхе."

    updated, old_row = await repo.reassign_ticket(conn, ticket_id, new_admin_id)
    if updated is None:
        return "Не удалось передать тикет (он мог закрыться)."
    old_tag = _field(old_row, "assigned_admin_tag") or "не назначен"
    new_tag = _field(updated, "assigned_admin_tag") or _field(new_admin, "display_tag")
    history_text = (
        f"Передача тикета: {old_tag} → {new_tag}. "
        f"Причина: {reason or 'не указана'}."
    )
    try:
        await repo.insert_message(
            conn,
            ticket_id=ticket_id,
            sender_type="system",
            tg_chat_id=tg_chat_id,
            tg_message_id=tg_message_id,
            kind="text",
            text=history_text,
        )
    except Exception:
        logger.warning(
            "Не удалось записать историю передачи тикета %s",
            ticket_id,
            exc_info=True,
        )
    ref = str(_field(updated, "public_ref") or "")
    try:
        await bot.send_message(
            chat_id=int(_field(new_admin, "tg_user_id")),
            text=(
                f"Вам передан тикет #{ref}.\n"
                f"Причина: {reason or 'не указана'}."
            ),
        )
    except Exception:
        logger.warning(
            "Не удалось уведомить нового админа о передаче тикета #%s",
            ref,
            exc_info=True,
        )
    await _refresh_ticket_card(bot, conn, ticket_id, taken=True)
    return f"✅ Тикет #{ref} передан {new_tag}."


async def _transfer_target_from_username(
    conn: Any, token: str
) -> Any | None:
    return await repo.get_admin_by_telegram_username(conn, token.strip().lstrip("@"))


def _transfer_target_error(conn: Any, target: Any, admin: Any) -> str | None:
    if not _field(target, "is_active", 1):
        return "Админ деактивирован."
    if _field(target, "is_on_vacation") and int(_field(admin, "tg_user_id")) not in settings.owner_ids:
        return "Админ на отдыхе."
    return None


@admin_router.message(Command("take"), F.chat.id == settings.admin_group_id)
async def admin_take(message: Message, bot: Bot) -> None:
    if message.from_user is None:
        return
    conn = get_conn()
    admin = await _resolve_admin(
        conn, message.from_user.id, message.from_user.username
    )
    if admin is None:
        return
    admin_id = int(_field(admin, "id"))
    if _field(admin, "is_on_vacation") and message.from_user.id not in settings.owner_ids:
        await message.reply("Вы на отдыхе: тикеты не берутся.")
        return
    if await repo.is_admin_muted(conn, admin_id):
        await message.reply("Вы временно ограничены (мут): брать тикеты нельзя.")
        return
    if await repo.is_dnd_admin(conn, admin_id):
        await message.reply("Вы в режиме DND: тикет можно взять после /dnd_off.")
        return
    resolved = await _admin_ticket_from_message(conn, message, admin)
    if resolved is None:
        await message.reply(
            "Не нашёл тикет. Ответьте на сообщение тикета в админ-группе."
        )
        return
    ticket, ticket_id = resolved
    if not await _admin_can_access_ticket(conn, admin, ticket):
        await message.reply("Нет доступа к этому тикету.")
        return
    if str(_field(ticket, "status")) == "closed":
        await message.reply("Тикет уже закрыт.")
        return
    assigned = await repo.assign_ticket(conn, ticket_id, admin_id)
    if assigned is None:
        current = await repo.get_ticket_details(conn, ticket_id)
        if current is not None and int(_field(current, "assigned_admin_id") or 0) == admin_id:
            await message.reply("Тикет уже в работе у вас.")
        else:
            current_tag = (
                _field(current, "assigned_admin_tag")
                if current is not None
                else "другим администратором"
            )
            await message.reply(
                f"Тикет уже взят: {format_display_tag(current_tag)}."
            )
        return
    updated = await repo.get_ticket_details(conn, ticket_id) or assigned
    await _log_activity_safely(
        conn,
        admin_id,
        "take_ticket",
        ticket_id=ticket_id,
        message_id=message.message_id,
    )
    notified = await _notify_user_taken(bot, conn, updated, admin)
    await _refresh_ticket_card(bot, conn, ticket_id, taken=True)
    await message.reply(
        "✅ Тикет взят в работу."
        if notified
        else "Тикет взят в работу, но уведомление пользователю не доставлено."
    )


@admin_router.message(Command("done"), F.chat.id == settings.admin_group_id)
async def admin_done(message: Message, bot: Bot) -> None:
    if message.from_user is None:
        return
    conn = get_conn()
    admin = await _resolve_admin(
        conn, message.from_user.id, message.from_user.username
    )
    if admin is None:
        return
    resolved = await _admin_ticket_from_message(conn, message, admin)
    if resolved is None:
        await message.reply(
            "Не нашёл тикет. Ответьте на сообщение тикета в админ-группе."
        )
        return
    ticket, ticket_id = resolved
    if not await _admin_can_access_ticket(conn, admin, ticket):
        await message.reply("Нет доступа к этому тикету.")
        return
    if str(_field(ticket, "status")) == "closed":
        await message.reply("Тикет уже закрыт.")
        return
    closed = await repo.close_ticket_with_reason(conn, ticket_id, "admin_done")
    if closed is None:
        await message.reply("Тикет уже закрыт.")
        return
    await _log_activity_safely(
        conn,
        int(_field(admin, "id")),
        "close",
        ticket_id=ticket_id,
        message_id=message.message_id,
    )
    try:
        await finalize_shadow_closed_ticket(bot, conn, ticket_id)
    except Exception:
        logger.exception("SHADOW: не удалось уведомить наблюдателей о закрытии #%s", ticket_id)
    user_tg_id = int(_field(ticket, "user_tg_id"))
    ref = str(_field(ticket, "public_ref"))
    try:
        sent = await bot.send_message(
            chat_id=user_tg_id,
            text=(
                "✅ Обращение завершено\n"
                "Спасибо за обращение!"
            ),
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
    except Exception:
        logger.warning(
            "Не удалось уведомить пользователя о закрытии тикета #%s",
            ref,
            exc_info=True,
        )
    schedule_feedback_request(bot, conn, ticket_id)
    await _refresh_ticket_card(bot, conn, ticket_id, taken=None)
    await message.reply(f"✅ Тикет #{ref} закрыт.")


@admin_router.message(Command("sos"), F.chat.id == settings.admin_group_id)
async def admin_sos(message: Message, bot: Bot) -> None:
    if message.from_user is None:
        return
    conn = get_conn()
    admin = await _resolve_admin(
        conn, message.from_user.id, message.from_user.username
    )
    if admin is None:
        return
    resolved = await _admin_ticket_from_message(conn, message, admin)
    if resolved is None:
        await message.reply(
            "Не нашёл тикет. Ответьте на сообщение тикета в админ-группе."
        )
        return
    ticket, _ticket_id = resolved
    if not await _admin_can_access_ticket(conn, admin, ticket):
        await message.reply("Нет доступа к этому тикету.")
        return
    if str(_field(ticket, "status")) == "closed":
        await message.reply("Тикет уже закрыт.")
        return
    result = await _initiate_summons(
        bot,
        conn,
        initiator_admin=admin,
        ticket=ticket,
        reason=None,
    )
    await message.reply(result.message)


@admin_router.message(Command("transfer"), F.chat.id == settings.admin_group_id)
async def admin_transfer_start(
    message: Message, state: FSMContext
) -> None:
    if message.from_user is None:
        return
    conn = get_conn()
    admin = await _resolve_admin(
        conn, message.from_user.id, message.from_user.username
    )
    if admin is None:
        return
    parts = (message.text or "").split(maxsplit=2)
    target_token = parts[1].strip() if len(parts) > 1 else None
    reason = parts[2].strip() if len(parts) > 2 else None
    resolved = await _admin_ticket_from_message(conn, message, admin)
    if resolved is None:
        await message.reply(
            "Не нашёл тикет. Ответьте на сообщение тикета в админ-группе."
        )
        return
    ticket, ticket_id = resolved
    if not await _admin_can_access_ticket(conn, admin, ticket):
        await message.reply("Нет доступа к этому тикету.")
        return
    if str(_field(ticket, "status")) == "closed":
        await message.reply("Тикет уже закрыт.")
        return
    if target_token is None:
        await state.set_state(TransferFlow.waiting_target)
        await state.update_data(ticket_id=ticket_id)
        await message.reply("Кому передать тикет? Ответьте @username.")
        return
    target = await _transfer_target_from_username(conn, target_token)
    if target is None:
        await message.reply("Админ с таким username не найден.")
        return
    error = _transfer_target_error(conn, target, admin)
    if error is not None:
        await message.reply(error)
        return
    if reason is None:
        await state.set_state(TransferFlow.waiting_reason)
        await state.update_data(
            ticket_id=ticket_id,
            target_admin_id=int(_field(target, "id")),
        )
        await message.reply("Причина передачи (можно не указывать):")
        return
    await state.clear()
    text = await _execute_transfer(
        conn,
        cast(Bot, message.bot),
        admin,
        ticket_id,
        target,
        reason,
        tg_chat_id=message.chat.id,
        tg_message_id=message.message_id,
    )
    await message.reply(text)


@admin_router.message(TransferFlow.waiting_target, F.chat.id == settings.admin_group_id)
async def transfer_waiting_target(
    message: Message, state: FSMContext
) -> None:
    if message.from_user is None:
        return
    text = (message.text or "").strip()
    if text.startswith("/cancel"):
        await state.clear()
        await message.reply("Передача отменена.")
        return
    conn = get_conn()
    admin = await _resolve_admin(
        conn, message.from_user.id, message.from_user.username
    )
    if admin is None:
        return
    target = await _transfer_target_from_username(conn, text)
    if target is None:
        await message.reply("Админ не найден. Отправьте @username.")
        return
    error = _transfer_target_error(conn, target, admin)
    if error is not None:
        await message.reply(error)
        return
    data = await state.get_data()
    ticket_id = int(data.get("ticket_id") or 0)
    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None or str(_field(ticket, "status")) == "closed":
        await state.clear()
        await message.reply("Тикет уже закрыт. Передача отменена.")
        return
    if not await _admin_can_access_ticket(conn, admin, ticket):
        await state.clear()
        await message.reply("Нет доступа к тикету.")
        return
    await state.update_data(target_admin_id=int(_field(target, "id")))
    await state.set_state(TransferFlow.waiting_reason)
    await message.reply("Причина передачи (можно не указывать):")


@admin_router.message(TransferFlow.waiting_reason, F.chat.id == settings.admin_group_id)
async def transfer_waiting_reason(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    if message.from_user is None:
        return
    text = (message.text or "").strip()
    if text.startswith("/cancel"):
        await state.clear()
        await message.reply("Передача отменена.")
        return
    conn = get_conn()
    admin = await _resolve_admin(
        conn, message.from_user.id, message.from_user.username
    )
    if admin is None:
        return
    data = await state.get_data()
    ticket_id = int(data.get("ticket_id") or 0)
    target_id = int(data.get("target_admin_id") or 0)
    target = await repo.get_admin_by_id(conn, target_id) if target_id else None
    ticket = await repo.get_ticket_details(conn, ticket_id)
    if target is None or ticket is None:
        await state.clear()
        await message.reply("Данные передачи устарели. Начните заново с /transfer.")
        return
    if str(_field(ticket, "status")) == "closed":
        await state.clear()
        await message.reply("Тикет уже закрыт. Передача отменена.")
        return
    if not await _admin_can_access_ticket(conn, admin, ticket):
        await state.clear()
        await message.reply("Нет доступа к тикету.")
        return
    error = _transfer_target_error(conn, target, admin)
    if error is not None:
        await message.reply(error)
        return
    await state.clear()
    result = await _execute_transfer(
        conn,
        bot,
        admin,
        ticket_id,
        target,
        text or None,
        tg_chat_id=message.chat.id,
        tg_message_id=message.message_id,
    )
    await message.reply(result)


@admin_router.message(Command("cancel"), F.chat.id == settings.admin_group_id)
async def admin_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.reply("Действие отменено.")
