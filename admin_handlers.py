"""Панель обычного администратора и публичная (для админов) команда /whois."""

from __future__ import annotations

import hashlib
import logging
import time
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, StateFilter
from aiogram.filters.base import Filter as BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardMarkup,
    Message,
)

import repositories as repo
from feedback_trigger import schedule_feedback_request
from shadow_handlers import finalize_shadow_closed_ticket
from admin_keyboards import (
    ADMIN_TICKETS_PAGE_SIZE,
    STATS_METRIC_LABELS,
    STATS_PERIOD_LABELS,
    admin_main_keyboard,
    admin_stats_keyboard,
    back_keyboard,
    confirm_close_keyboard,
    profile_keyboard,
    stats_period_keyboard,
    ticket_detail_keyboard,
    tickets_keyboard,
)
from chart_style import CHART_CACHE_VERSION, generate_chart_png
from config import BASE_DIR, settings
from database import get_conn
from training import registry as training_registry
from middleware import IsAdminCommandAllowed
from models import format_display_tag, normalize_tag_for_storage
from norm_report import build_my_norm
from owner_handlers import _format_datetime, format_admin_card
from rewards import format_earned_rewards_block
from states import AdminPanelStates
from utils import _field
from ticket_format import ticket_headline

logger = logging.getLogger(__name__)

router = Router(name="admin_panel")

WHOIS_RATE_LIMIT_SECONDS = 15
_WHOIS_LAST_CALL: dict[int, float] = {}
CHART_CACHE_TTL_SECONDS = 3600

_TICKET_STATUS_LABELS = {
    "open": "Открыт",
    "in_progress": "В работе",
    "waiting_user": "Ждёт ответа пользователя",
    "closed": "Закрыт",
}


async def _current_admin(conn: Any, tg_user_id: int) -> Any | None:
    """Возвращает активного админа любой роли (admin/co_owner/owner) или None."""
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if admin is None or not _field(admin, "is_active", 1):
        return None
    return admin


async def check_admin_permission(user_id: int) -> Any | None:
    """Проверка прав панели админа по БД (используется обработчиками и тестами)."""
    try:
        conn = get_conn()
    except RuntimeError:
        return None
    return await _current_admin(conn, user_id)


def _check_whois_rate_limit(user_id: int, *, now: float | None = None) -> bool:
    """True, если запрос разрешён; фиксирует время разрешённого запроса."""
    current = time.monotonic() if now is None else now
    last = _WHOIS_LAST_CALL.get(user_id)
    if last is not None and current - last < WHOIS_RATE_LIMIT_SECONDS:
        return False
    _WHOIS_LAST_CALL[user_id] = current
    return True


def parse_who_am_i(message: Any) -> bool:
    """True только для точной текстовой команды «кто я»."""
    text = getattr(message, "text", None)
    return bool(text and str(text).strip().casefold() == "кто я")


def parse_who_are_you(message: Any) -> tuple[bool, str | None]:
    """Распознаёт «кто ты» с необязательным аргументом @username или #тег."""
    text = getattr(message, "text", None)
    if not text:
        return False, None
    cleaned = str(text).strip()
    lower = cleaned.casefold()
    trigger = "кто ты"
    if lower == trigger:
        return True, None
    if lower.startswith(trigger + " "):
        rest = cleaned[len(trigger):].strip()
        return True, (rest.split()[0] if rest else None)
    return False, None


class WhoAreYouFilter(BaseFilter):
    """Матчит только фразы «кто ты» / «кто ты @...» / «кто ты #...»."""

    async def __call__(self, message: Message) -> bool:
        matched, _query = parse_who_are_you(message)
        return matched


async def _resolve_whois_target(conn: Any, message: Message, query: str | None) -> Any | None:
    if query:
        token = query.strip()
        if token.startswith("@"):
            return await repo.get_admin_by_telegram_username(conn, token)
        if token.startswith("#"):
            return await repo.get_admin_by_display_tag(conn, token)
        return await repo.get_admin_by_display_tag(conn, token) or await repo.get_admin_by_telegram_username(conn, token)

    reply = getattr(message, "reply_to_message", None)
    reply_author = getattr(reply, "from_user", None) if reply is not None else None
    if reply_author is not None:
        return await repo.get_admin_by_tg_id(conn, reply_author.id)
    if message.from_user is not None:
        return await repo.get_admin_by_tg_id(conn, message.from_user.id)
    return None


async def _get_chart_png(
    conn: Any,
    admin_id: int,
    period: str,
    metric: str,
    *,
    cache_dir: Path | None = None,
) -> bytes:
    """Возвращает PNG графика из кэша (TTL 1 час) или генерирует новый."""
    granularity = "day"
    metric_hash = hashlib.sha1(metric.encode("utf-8")).hexdigest()[:8]
    directory = Path(cache_dir or (BASE_DIR / "data" / "charts_cache"))
    directory.mkdir(parents=True, exist_ok=True)
    cache_path = directory / f"{admin_id}_{period}_{metric_hash}_{CHART_CACHE_VERSION}.png"
    if cache_path.exists() and time.time() - cache_path.stat().st_mtime < CHART_CACHE_TTL_SECONDS:
        return cache_path.read_bytes()

    data = await repo.get_chart_data(conn, admin_id, metric, period, granularity)
    png = generate_chart_png(data, title=f"{STATS_METRIC_LABELS.get(metric, metric)} • {STATS_PERIOD_LABELS.get(period, period)}")
    cache_path.write_bytes(png)
    return png


def format_stats_text(breakdown: dict[str, Any]) -> str:
    """Текст статистики по четырём периодам без метрики действий."""
    periods_map = {
        "day": "За день",
        "week": "За неделю",
        "month": "За месяц",
        "all_time": "Всё время",
    }
    lines = ["📊 Статистика активности:", "───────────────────────"]
    for key in ["day", "week", "month", "all_time"]:
        data = breakdown.get(key, {}) if isinstance(breakdown, dict) else {}
        msg_count = int(data.get("messages", data.get("messages_count", 0)) or 0)
        ticket_count = int(data.get("tickets_taken", 0) or 0)
        label = f"{periods_map[key]}:"
        lines.append(f"{label:<12} Сообщений: {msg_count:>3} | Тикетов: {ticket_count:>3}")
    return "\n".join(lines)


def _whois_card_text(admin: Any, breakdown: dict[str, Any]) -> str:
    lines = [f"👤 Администратор: {format_display_tag(_field(admin, 'display_tag'))}"]
    username = _field(admin, "telegram_username")
    if username:
        lines.append(f"@{str(username).lstrip('@')}")
    lines.extend(
        [
            "",
            f"Роль: {_field(admin, 'role')}",
            f"Статус: {'active' if _field(admin, 'is_active', 1) else 'inactive'}",
            f"Добавлен: {_format_datetime(_field(admin, 'created_at'))}",
            f"Неактивность: {_field(admin, 'inactive_count', 0) or 'Нет данных'}",
            "",
        ]
    )
    lines.extend(format_stats_text(breakdown).splitlines())
    return "\n".join(lines)


# УСТАРЕВШИЙ ВХОД: /panel_admin (ЛС) заменён на /dashboard в админ-группе.
# Хендлер закомментирован, чтобы не конфликтовать с «одним живым сообщением».
# Старые callback-данные ap:* продолжат работать только для уже открытых
# сообщений; для входа используйте /dashboard.
#
# @router.message(Command("panel_admin"), F.chat.type == ChatType.PRIVATE, IsAdminCommandAllowed())
# async def cmd_panel_admin(message: Message, state: FSMContext) -> None:
#     """ /panel_admin — вход в панель администратора (только для ролей из БД). """
#     await state.clear()
#     if message.from_user is None:
#         return
#     try:
#         conn = get_conn()
#     except RuntimeError:
#         await message.answer("⛔ Access denied")
#         return
#     admin = await _current_admin(conn, message.from_user.id)
#     if admin is None:
#         await message.answer("⛔ Access denied")
#         return
#     await message.answer(
#         "◼ Панель администратора\nВыберите раздел:",
#         reply_markup=admin_main_keyboard(),
#     )


@router.message(Command("my_norm"), F.chat.type == ChatType.PRIVATE, IsAdminCommandAllowed())
async def cmd_my_norm(message: Message) -> None:
    """📊 /my_norm — личный прогресс по недельной норме сообщений."""
    if message.from_user is None:
        return
    try:
        conn = get_conn()
    except RuntimeError:
        await message.answer("⛔ База данных не инициализирована.")
        return
    admin = await repo.get_admin_by_tg_id(conn, message.from_user.id)
    if admin is None or not _field(admin, "is_active", 1):
        await message.answer("⛔ Access denied")
        return
    count = await repo.get_admin_norm_count(conn, int(_field(admin, "id")))
    text = build_my_norm(
        {"messages_count": count},
        _field(admin, "display_tag"),
        settings.admin_weekly_message_norm,
    )
    reward_count = await repo.count_user_rewards_by_admin(conn, int(_field(admin, "id")))
    recent_rewards = await repo.list_user_rewards_by_admin(
        conn, int(_field(admin, "id")), limit=5
    )
    text = text + "\n\n" + format_earned_rewards_block(reward_count, recent_rewards)
    await message.answer(text[:4096])


async def _answer_callback(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("Не удалось подтвердить admin-callback %s", callback.id, exc_info=True)


async def _edit_callback(
    callback: CallbackQuery,
    text: str,
    keyboard: Any = None,
    *,
    answer_text: str | None = None,
    show_alert: bool = False,
) -> None:
    message = callback.message
    edited = False
    if message is not None and hasattr(message, "edit_text"):
        try:
            await message.edit_text(text, reply_markup=keyboard)
            edited = True
        except Exception as exc:
            if "message is not modified" not in str(exc).lower() and hasattr(message, "answer"):
                await message.answer(text, reply_markup=keyboard)
            edited = True
    elif message is not None and hasattr(message, "answer"):
        await message.answer(text, reply_markup=keyboard)
        edited = True
    if edited:
        await _answer_callback(callback, answer_text, show_alert=show_alert)


async def _require_admin_message(message: Message, state: FSMContext) -> Any | None:
    """Проверяет админа для FSM-сообщений панели; при отказе чистит состояние."""
    if message.from_user is None:
        return None
    try:
        conn = get_conn()
    except RuntimeError:
        await state.clear()
        await message.answer("⛔ Access denied")
        return None
    admin = await _current_admin(conn, message.from_user.id)
    if admin is None:
        await state.clear()
        await message.answer("⛔ Access denied")
    return admin


def _status_marker(status: str) -> str:
    return {"open": "🟢", "in_progress": "🔵", "waiting_user": "🟡", "closed": "⚪"}.get(status, "⚪")


async def _render_tickets(callback: CallbackQuery, conn: Any, admin: Any, page: int) -> None:
    admin_id = _field(admin, "id")
    total = await repo.count_assigned_tickets(conn, admin_id)
    total_pages = max(1, (total + ADMIN_TICKETS_PAGE_SIZE - 1) // ADMIN_TICKETS_PAGE_SIZE)
    page = min(max(page, 0), total_pages - 1)
    rows = await repo.list_assigned_tickets(
        conn,
        admin_id,
        limit=ADMIN_TICKETS_PAGE_SIZE,
        offset=page * ADMIN_TICKETS_PAGE_SIZE,
    )
    if not rows:
        text = "◼ Мои тикеты\nУ вас пока нет назначенных тикетов."
    else:
        lines = [f"◼ Мои тикеты • страница {page + 1}/{total_pages}"]
        for row in rows:
            status = str(_field(row, "status"))
            lines.append(
                f"{_status_marker(status)} {_field(row, 'public_ref')} • {_field(row, 'category_name')} • "
                f"{_TICKET_STATUS_LABELS.get(status, status)} • сообщений: {_field(row, 'messages_count', 0)}"
            )
        text = "\n".join(lines)
    await _edit_callback(
        callback,
        text,
        tickets_keyboard(rows, page=page, total_pages=total_pages),
    )


def _format_ticket_dialog(ticket: Any, messages: Any) -> str:
    assigned_tag = _field(ticket, "assigned_admin_tag")
    lines = [
        f"◼ {ticket_headline(ticket, html=False)}",
        f"Статус: {_TICKET_STATUS_LABELS.get(str(_field(ticket, 'status', 'open')), str(_field(ticket, 'status', 'open')))}",
    ]
    if assigned_tag:
        lines.append(f"Взял в работу: {format_display_tag(assigned_tag)}")
    lines.append("───────────────────────")
    for message in list(messages or [])[-20:]:
        sender_type = str(_field(message, "sender_type", "system"))
        if sender_type == "user":
            label = "Пользователь"
        elif sender_type == "admin":
            snapshot = _field(message, "sender_tag_snapshot")
            label = format_display_tag(snapshot or assigned_tag or "Администратор")
        else:
            label = "Система"
        body = _field(message, "text") or _field(message, "caption") or f"[{_field(message, 'kind', 'сообщение')}]"
        lines.append(f"{label}: {body}")
    text = "\n".join(lines)
    return text[-4000:] if len(text) > 4000 else text


async def _fetch_own_ticket(conn: Any, admin: Any, ticket_id: int) -> Any | None:
    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None or _field(ticket, "assigned_admin_id") != _field(admin, "id"):
        return None
    return ticket


async def _render_ticket_detail(callback: CallbackQuery, conn: Any, admin: Any, ticket_id: int) -> None:
    ticket = await _fetch_own_ticket(conn, admin, ticket_id)
    if ticket is None:
        await _edit_callback(
            callback,
            "Тикет не найден или назначен другому администратору.",
            back_keyboard("ap:tickets:0"),
            show_alert=True,
        )
        return
    messages = await repo.get_ticket_messages(conn, ticket_id)
    await _edit_callback(
        callback,
        _format_ticket_dialog(ticket, messages),
        ticket_detail_keyboard(ticket_id, assigned_to_current=True),
    )


async def build_admin_stats_view(
    conn: Any, admin_id: int, period: str
) -> tuple[str, InlineKeyboardMarkup]:
    """Общая логика экрана личной статистики: текст + периоди.

    Используется и callback'ом ``ap:stats``, и /panel в ЛС, чтобы у админа
    не было двух разных реализаций нормы и метрик.
    """
    if period not in STATS_PERIOD_LABELS:
        period = "all_time"
    stats = await repo.get_admin_stats(conn, admin_id, period)
    norm = int(settings.admin_weekly_message_norm)
    norm_messages = await repo.get_admin_norm_count(conn, admin_id)
    norm_emoji = "🟢" if norm_messages >= norm else "🔴"

    avg = stats["avg_first_response"]
    if avg is None:
        avg_text = "—"
    else:
        avg_text = f"{int(avg)} мин" if avg >= 1 else f"{avg:.1f} мин"
    rating = stats["feedback_rating"]
    rating_text = "—" if rating is None else f"{rating:.1f}"

    text = (
        "📊 <b>Моя статистика</b>\n"
        f"Период: <b>{STATS_PERIOD_LABELS.get(period, period)}</b>\n\n"
        f"📈 <b>Объем:</b> сообщений {stats['messages_count']} | "
        f"взятые тикеты {stats['tickets_taken']}\n"
        f"⭐ <b>Качество:</b> закрыто {stats['tickets_closed']} | "
        f"ср. время {avg_text} | рейтинг {rating_text}\n\n"
        f"🎯 <b>Норма:</b> {norm_messages}/{norm} {norm_emoji}"
    )
    return text, admin_stats_keyboard(period)


async def send_admin_stats(
    message: Message, admin_id: int, period: str = "all_time"
) -> Message:
    """Отправить личную статистику админа в ЛС (для /panel)."""
    conn = get_conn()
    text, keyboard = await build_admin_stats_view(conn, admin_id, period)
    return await message.answer(text, reply_markup=keyboard)


async def _send_admin_stats_text(
    callback: CallbackQuery,
    conn: Any,
    admin_id: int,
    period: str,
    metric: str = "actions_count",
) -> None:
    """Текстовая личная статистика админа: объём, качество, норма."""
    if period not in STATS_PERIOD_LABELS:
        period = "all_time"
    if metric not in STATS_METRIC_LABELS:
        metric = "actions_count"
    text, keyboard = await build_admin_stats_view(conn, admin_id, period)
    await _edit_callback(callback, text, keyboard)


async def _send_stats_photo(
    callback: CallbackQuery,
    bot: Bot,
    conn: Any,
    admin_id: int,
    period: str,
    metric: str,
) -> None:
    if period not in STATS_PERIOD_LABELS:
        period = "all_time"
    if metric not in STATS_METRIC_LABELS:
        metric = "actions_count"
    stats = await repo.get_admin_stats(conn, admin_id, period)
    png = await _get_chart_png(conn, admin_id, period, metric)
    caption = (
        f"📊 {STATS_METRIC_LABELS[metric]}\n"
        f"Период: {STATS_PERIOD_LABELS[period]}\n"
        f"Сообщений: {stats['messages_count']} | Действий: {stats['actions_count']} | Тикетов взято: {stats['tickets_taken']}"
    )[:1024]
    chat_id = callback.message.chat.id if callback.message is not None else callback.from_user.id
    await bot.send_photo(
        chat_id=chat_id,
        photo=BufferedInputFile(png, filename="chart.png"),
        caption=caption,
        reply_markup=stats_period_keyboard(None, period=period, metric=metric),
    )
    await _answer_callback(callback)


def _part_int(parts: list[str], index: int) -> int | None:
    if index >= len(parts):
        return None
    try:
        return int(parts[index])
    except ValueError:
        return None


@router.callback_query(F.data.startswith("ap:"), IsAdminCommandAllowed())
async def admin_panel_callback(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    """Единая точка панели админа: права проверяются на каждый callback."""
    if callback.from_user is None or callback.data is None:
        return
    try:
        conn = get_conn()
    except RuntimeError:
        await _answer_callback(callback, "⛔ Access denied", show_alert=True)
        return

    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _answer_callback(callback, "Уже обрабатывается…")
        return

    admin = await _current_admin(conn, callback.from_user.id)
    if admin is None:
        await state.clear()
        await _answer_callback(callback, "⛔ Access denied", show_alert=True)
        return

    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action != "reply":
        await state.clear()
    try:
        if action == "menu":
            await _edit_callback(
                callback,
                "◼ Панель администратора\nВыберите раздел:",
                admin_main_keyboard(),
            )
        elif action == "exit":
            await _edit_callback(
                callback,
                "Панель закрыта. Для входа используйте /panel_admin.",
                None,
            )
        elif action == "tickets":
            page = _part_int(parts, 2)
            await _render_tickets(callback, conn, admin, page if page is not None else 0)
        elif action == "ticket":
            ticket_id = _part_int(parts, 2)
            if ticket_id is None:
                await _answer_callback(callback, "Некорректный ID тикета.", show_alert=True)
                return
            await _render_ticket_detail(callback, conn, admin, ticket_id)
        elif action == "reply":
            ticket_id = _part_int(parts, 2)
            ticket = await _fetch_own_ticket(conn, admin, ticket_id) if ticket_id is not None else None
            if ticket is None:
                await _answer_callback(callback, "Тикет не найден или назначен другому администратору.", show_alert=True)
                return
            if await repo.is_admin_muted(conn, int(_field(admin, "id"))):
                await _answer_callback(callback, "Вы временно ограничены (мут): отвечать нельзя.", show_alert=True)
                return
            await state.set_data({"ticket_id": ticket_id})
            await state.set_state(AdminPanelStates.waiting_reply_text)
            await _edit_callback(
                callback,
                "Введите текст ответа пользователю:",
                back_keyboard(f"ap:ticket:{ticket_id}"),
            )
        elif action == "close":
            ticket_id = _part_int(parts, 2)
            ticket = await _fetch_own_ticket(conn, admin, ticket_id) if ticket_id is not None else None
            if ticket is None:
                await _answer_callback(callback, "Тикет не найден или назначен другому администратору.", show_alert=True)
                return
            await _edit_callback(
                callback,
                f"Закрыть тикет {_field(ticket, 'public_ref')}?",
                confirm_close_keyboard(ticket_id),
            )
        elif action == "confirm_close":
            ticket_id = _part_int(parts, 2)
            ticket = await _fetch_own_ticket(conn, admin, ticket_id) if ticket_id is not None else None
            if ticket is None:
                await _answer_callback(callback, "Тикет не найден или назначен другому администратору.", show_alert=True)
                return
            closed = await repo.close_ticket(conn, ticket_id)
            if closed is None:
                await _answer_callback(callback, "Тикет уже закрыт.", show_alert=True)
                await _render_ticket_detail(callback, conn, admin, ticket_id)
                return
            try:
                await repo.log_admin_activity(
                    conn,
                    _field(admin, "id"),
                    "close",
                    ticket_id=ticket_id,
                    message_id=getattr(callback.message, "message_id", None),
                )
            except Exception:
                logger.warning("Не удалось записать активность закрытия тикета %s", ticket_id, exc_info=True)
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
            except Exception:
                logger.warning("Не удалось уведомить пользователя о закрытии тикета user_id=%s ticket_id=%s", _field(ticket, "user_id"), ticket_id, exc_info=True)
            schedule_feedback_request(bot, conn, ticket_id)
            await _render_ticket_detail(callback, conn, admin, ticket_id)
            await _answer_callback(callback, "Тикет закрыт.")
        elif action == "stats":
            period = parts[2] if len(parts) > 2 and parts[2] in STATS_PERIOD_LABELS else "all_time"
            metric = parts[3] if len(parts) > 3 and parts[3] in STATS_METRIC_LABELS else "actions_count"
            await _send_admin_stats_text(
                callback, conn, _field(admin, "id"), period, metric
            )
        elif action == "profile":
            categories = await repo.list_categories(conn, include_inactive=True)
            selected = set(await repo.get_admin_category_ids(conn, _field(admin, "id")))
            names = [str(_field(c, "name")) for c in categories if _field(c, "id") in selected]

            await _edit_callback(
                callback,
                format_admin_card(admin, names),
                profile_keyboard(),
            )
        else:
            await _answer_callback(callback, "Неизвестное действие панели.", show_alert=True)
    except Exception:
        logger.exception("Ошибка обработки admin-callback %s", callback.data)
        await _answer_callback(callback, "Ошибка. Попробуйте ещё раз.", show_alert=True)


@router.message(StateFilter(AdminPanelStates.waiting_reply_text), F.chat.type == ChatType.PRIVATE)
async def admin_reply_input(message: Message, state: FSMContext, bot: Bot) -> None:
    """Текстовый ответ из панели: доставка пользователю тем же форматом, что и Reply."""
    admin = await _require_admin_message(message, state)
    if admin is None:
        return
    if message.text is not None and message.text.startswith("/"):
        await state.clear()
        await message.answer("Отправка отменена.")
        return
    if await training_registry.is_trainee(int(_field(admin, "tg_user_id"))):
        await state.clear()
        await message.answer(
            "Стажёр не может отправлять ответы напрямую. "
            "Отправьте черновик в группе тикетов (Reply на сообщение тикета) — "
            "после проверки он дойдёт до пользователя."
        )
        return
    if not message.text:
        await message.answer("Отправьте текстовый ответ.")
        return
    conn = get_conn()
    data = await state.get_data()
    ticket_id = data.get("ticket_id")
    ticket = await _fetch_own_ticket(conn, admin, ticket_id) if isinstance(ticket_id, int) else None
    if ticket is None:
        await state.clear()
        await message.answer("Тикет не найден или назначен другому администратору.")
        return
    if _field(ticket, "status") == "closed":
        await state.clear()
        await message.answer("Тикет уже закрыт.")
        return
    if await repo.is_admin_muted(conn, int(_field(admin, "id"))):
        await state.clear()
        await message.answer("Вы временно ограничены (мут): отвечать нельзя.")
        return

    tag = str(_field(admin, "display_tag"))
    user_tg_id = _field(ticket, "user_tg_id")
    prefix = f"CULT OF THE SAD ➜ {format_display_tag(tag)}\n"
    try:
        sent = await bot.send_message(chat_id=user_tg_id, text=f"{prefix}{message.text}")
    except Exception:
        logger.warning("Не удалось доставить панельный ответ пользователю user_id=%s ticket_id=%s", _field(ticket, "user_id"), ticket_id, exc_info=True)
        await message.answer("Не удалось доставить ответ пользователю.")
        return

    message_db_id = await repo.insert_message(
        conn,
        ticket_id=ticket_id,
        sender_type="admin",
        sender_admin_id=_field(admin, "id"),
        sender_tag_snapshot=normalize_tag_for_storage(tag),
        tg_chat_id=user_tg_id,
        tg_message_id=sent.message_id,
        kind="text",
        text=message.text,
    )
    try:
        await repo.log_admin_activity(
            conn, _field(admin, "id"), "reply", ticket_id=ticket_id, message_id=int(message_db_id)
        )
    except Exception:
        logger.warning("Не удалось записать активность ответа по тикету %s", ticket_id, exc_info=True)
    await repo.mark_ticket_admin_replied(conn, ticket_id, _field(admin, "id"))
    await state.clear()
    await message.answer("Ответ отправлен пользователю.")


async def _send_stats_response(message: Message, bot: Bot, *, mode: str) -> None:
    """Единая отправка карточки + графика; при ошибке графика — текстовая сводка."""
    if message.from_user is None:
        logger.warning("[STATS] triggered without from_user mode=%s", mode)
        return
    logger.info(
        "[STATS] requested actor_id=%s mode=%s chat_type=%s reply_present=%s",
        message.from_user.id,
        mode,
        getattr(message.chat, "type", None),
        getattr(message, "reply_to_message", None) is not None,
    )
    try:
        conn = get_conn()
    except RuntimeError:
        logger.warning("[STATS] DB connection is not initialized mode=%s", mode)
        return
    actor = await _current_admin(conn, message.from_user.id)
    if actor is None:
        logger.info("[STATS] denied actor_id=%s mode=%s (not an active admin)", message.from_user.id, mode)
        return
    if _field(actor, "role") not in {"owner", "co_owner"} and not _check_whois_rate_limit(
        message.from_user.id
    ):
        logger.info("[STATS] rate-limited actor_id=%s mode=%s", message.from_user.id, mode)
        await message.answer("Подождите немного перед следующим запросом.")
        return

    if mode == "self":
        query = None
        target = actor
    else:
        _matched, query = parse_who_are_you(message)
        logger.info("[STATS] target query_present=%s mode=%s", bool(query), mode)
        if not query and getattr(message, "reply_to_message", None) is None:
            logger.info("[STATS] missing target spec actor_id=%s mode=%s", message.from_user.id, mode)
            await message.answer("Используйте формат: 'кто ты @username' или ответьте на сообщение.")
            return
        target = await _resolve_whois_target(conn, message, query)
    if target is None:
        logger.warning(
            "[STATS] target not found actor_id=%s mode=%s query_present=%s reply_present=%s",
            message.from_user.id,
            mode,
            bool(query),
            getattr(message, "reply_to_message", None) is not None,
        )
        await message.answer("Такого администратора не найдено.")
        return
    logger.info(
        "[STATS] resolved actor_id=%s mode=%s target_admin_id=%s tag=%s",
        message.from_user.id,
        mode,
        _field(target, "id"),
        format_display_tag(_field(target, "display_tag")),
    )

    # Если запрос о себе и username известен из профиля Telegram — освежаем его в БД.
    if _field(target, "id") == _field(actor, "id") and message.from_user.username:
        if _field(target, "telegram_username") != str(message.from_user.username).lstrip("@"):
            updated = await repo.update_admin_username(conn, _field(target, "id"), message.from_user.username)
            if updated is not None:
                target = updated

    try:
        breakdown = await repo.get_admin_stats_breakdown(conn, _field(target, "id"))
    except Exception:
        logger.exception("[STATS] breakdown fetch failed target_admin_id=%s", _field(target, "id"))
        breakdown = {
            period: {"messages": 0, "tickets_taken": 0}
            for period in ("day", "week", "month", "all_time")
        }
    logger.info("[STATS] breakdown fetched target_admin_id=%s breakdown=%s", _field(target, "id"), breakdown)

    card_text = _whois_card_text(target, breakdown)
    try:
        png = await _get_chart_png(conn, _field(target, "id"), "all_time", "messages_count")
        logger.info("[STATS] chart ready target_admin_id=%s bytes=%s", _field(target, "id"), len(png))
        await bot.send_photo(
            chat_id=message.chat.id,
            photo=BufferedInputFile(png, filename="chart.png"),
            caption=card_text[:1024],
        )
        logger.info(
            "[STATS] response sent actor_id=%s target_admin_id=%s",
            message.from_user.id,
            _field(target, "id"),
        )
    except Exception:
        logger.exception(
            "[STATS] chart/send failed actor_id=%s target_admin_id=%s; falling back to text",
            message.from_user.id,
            _field(target, "id"),
        )
        try:
            await message.answer(card_text[:4096])
        except Exception:
            logger.exception("[STATS] fallback text also failed actor_id=%s", message.from_user.id)


@router.message(WhoAreYouFilter(), IsAdminCommandAllowed())
async def who_are_you_handler(message: Message, bot: Bot) -> None:
    """«кто ты [@username|#тег]» или reply — карточка и статистика другого админа."""
    await _send_stats_response(message, bot, mode="other")


LIST_GROUP_EMPTY = "😴 Сейчас все заняты или в DND"
LIST_PRIVATE_HEADER = "📋 <b>Статус команды:</b>"
_LIST_TRAINEE_SUFFIX = " (стажер)"


def _admin_mention(admin: Any) -> str:
    """@username из профиля, иначе @тег — чтобы админ можно было упомянуть."""
    username = _field(admin, "telegram_username")
    if username:
        return f"@{str(username).lstrip('@')}"
    return f"@{str(_field(admin, 'display_tag') or 'admin')}"


def _admin_status(admin: Any) -> tuple[str, str, bool]:
    """Возвращает (эмодзи, текст статуса, свободен ли админ).

    Свободен = не в DND, не в отпуске, на дежурстве и без активных тикетов.
    """
    if _field(admin, "is_on_vacation", 0):
        return "🌴", "Отпуск", False
    if repo.is_dnd_admin_row(admin):
        until = repo.format_dnd_until_hhmm(_field(admin, "dnd_until"))
        return "🔕", f"DND до {until}", False
    ticket_ids = admin.get("active_ticket_ids") or []
    if ticket_ids:
        refs = ", ".join(f"#{int(ticket_id)}" for ticket_id in ticket_ids)
        return "🔴", f"В тикете {refs}", False
    if _field(admin, "duty_status", "available") != "available":
        return "🛌", "Не на дежурстве", False
    return "🟢", "Свободен", True


def _format_private_line(admin: Any, emoji: str, status_text: str) -> str:
    suffix = _LIST_TRAINEE_SUFFIX if _field(admin, "is_trainee", 0) else ""
    return f"{emoji} {_admin_mention(admin)} ({status_text}){suffix}"


def _format_group_line(free_admins: list[Any]) -> str:
    if not free_admins:
        return LIST_GROUP_EMPTY
    parts: list[str] = []
    for admin in free_admins:
        mention = _admin_mention(admin)
        if _field(admin, "is_trainee", 0):
            mention += _LIST_TRAINEE_SUFFIX
        parts.append(mention)
    return f"🟢 На линии: {', '.join(parts)}"


@router.message(Command("list"), IsAdminCommandAllowed())
async def cmd_list(message: Message) -> None:
    """📋 /list — статус админов.

    В группе показывает только свободных (не в DND/отпуске/на дежурстве и без
    активных тикетов). В ЛС — полный список со статусами, доступен всем админам,
    включая стажёров.
    """
    if message.from_user is None:
        return
    try:
        conn = get_conn()
    except RuntimeError:
        await message.answer("⛔ База данных не инициализирована.")
        return
    if await _current_admin(conn, message.from_user.id) is None:
        await message.answer("⛔ Access denied")
        return

    admin_rows = await repo.list_admins_with_categories(conn)
    tickets_by_admin = await repo.list_active_tickets_by_admin(conn)
    team: list[dict[str, Any]] = []
    for row in admin_rows:
        admin_id = int(_field(row, "id"))
        if not _field(row, "is_active", 1):
            continue
        team.append(
            {
                "id": admin_id,
                "display_tag": _field(row, "display_tag"),
                "telegram_username": _field(row, "telegram_username"),
                "is_trainee": bool(_field(row, "is_trainee", 0)),
                "is_on_vacation": bool(_field(row, "is_on_vacation", 0)),
                "is_dnd_active": bool(_field(row, "is_dnd_active", 0)),
                "dnd_until": _field(row, "dnd_until"),
                "duty_status": await repo.get_admin_duty_status(conn, admin_id),
                "active_ticket_ids": tickets_by_admin.get(admin_id, []),
            }
        )

    statuses = [(admin, _admin_status(admin)) for admin in team]

    if message.chat.type == ChatType.PRIVATE:
        lines = [LIST_PRIVATE_HEADER]
        lines.extend(
            _format_private_line(admin, emoji, status_text)
            for admin, (emoji, status_text, _free) in statuses
        )
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    free_admins = [admin for admin, (_emoji, _text, free) in statuses if free]
    await message.answer(_format_group_line(free_admins))
