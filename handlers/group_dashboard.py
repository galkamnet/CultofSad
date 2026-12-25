"""Компактный дашборд группы: /dashboard только в админ-группе.

Единый источник данных — ``dashboard_service.get_dashboard_data``. Рендерер
фильтрует данные под роль: владелец видит полную сводку и реестр отдыха
с именами/причинами, админ — только свои тикеты, свой отдых и общую цифру
нагрузки без имён. Обычный пользователь получает заглушку.

Никакого автообновления: смена данных видна после кнопки «🔄 Обновить».
Все callback'и повторно проверяют роль и что сообщение находится в
админ-группе — скрытие кнопок не заменяет серверную проверку.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import repositories as repo
import security
from config import OWNER_TIMEZONE, settings
from dashboard_service import DashboardData, get_dashboard_data
from database import get_conn
from handlers.owner_dashboard import _PANELS

logger = logging.getLogger("group_dashboard")
router = Router(name="group_dashboard")

MAX_TEXT = 4000
REST_PREVIEW_LIMIT = 8
DND_DELTAS = {
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "2h": timedelta(hours=2),
}


# ---------- Форматирование ----------------------------------------------------


def _esc(value: object) -> str:
    """HTML-экранирование значений из БД."""
    return html.escape(str(value if value is not None else ""), quote=False)


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _msk_hhmm(value: object) -> str:
    """HH:MM по Москве из unix timestamp (UTC)."""
    if not value:
        return "—"
    try:
        moment = datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return "—"
    return moment.astimezone(ZoneInfo(OWNER_TIMEZONE)).strftime("%H:%M")


def _msk_date(value: object) -> str:
    if not value:
        return "—"
    try:
        moment = datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return "—"
    return moment.astimezone(ZoneInfo(OWNER_TIMEZONE)).strftime("%d.%m %H:%M")


def _display(data: DashboardData) -> str:
    tag = _esc(data.display_tag or "админ")
    if data.telegram_username:
        return f"@{_esc(str(data.telegram_username).lstrip('@'))}"
    return f"#{tag}" if tag else "админ"


def _status(data: DashboardData) -> str:
    if data.dnd_active:
        return f"🟠 DND до {_msk_hhmm(_parse_db_time(data.dnd_until))} (МСК)"
    return "🟢 В строю"


def _parse_db_time(value: object) -> int:
    """DB хранит 'YYYY-MM-DD HH:MM:SS' в UTC; возвращает unix timestamp."""
    if not value:
        return 0
    text = str(value).strip()
    try:
        parsed = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 0
    return int(parsed.replace(tzinfo=timezone.utc).timestamp())


def _rest_line(entry: object) -> str:
    """Строка реестра. Для админа в объекте всегда только её собственная запись."""
    admin_id = getattr(entry, "admin_id", 0)
    name = _esc(getattr(entry, "admin_name", "неизвестен"))
    reason = _esc(getattr(entry, "reason", ""))[:200]
    return f"• @{name} — до {_msk_date(getattr(entry, 'return_at', 0))} MSK [{reason}]"


def _rest_summary(data: DashboardData) -> str:
    if data.is_owner:
        records = data.rest_records
        if not records:
            return "📋 Реестр отдыха: 0"
        lines = [f"📋 Реестр отдыха: {len(records)}"]
        for entry in records[:REST_PREVIEW_LIMIT]:
            lines.append(_rest_line(entry))
        if len(records) > REST_PREVIEW_LIMIT:
            lines.append(f"• …и ещё {len(records) - REST_PREVIEW_LIMIT}")
        return "\n".join(lines)
    if data.own_rest is not None:
        return _rest_line(data.own_rest)
    return "✅ В строю"


# ---------- Рендер -------------------------------------------------------------


def render_group_dashboard(data: DashboardData) -> tuple[str, InlineKeyboardMarkup | None]:
    """Возвращает текст и клавиатуру для текущей роли/контекста."""
    if not data.is_admin:
        return "Эта команда не для вас.", None

    if data.is_owner:
        text = "\n".join(
            [
                "👑 ЦЕНТР · <b>ДАШБОРД ВЛАДЕЛЬЦА</b>",
                "",
                f"👤 {_display(data)} | {_status(data)}",
                "🤖 Бот: " + ("⏸ Пауза (тех. работы)" if _bot_paused() else "🟢 Активен"),
                "",
                "📊 <b>Тикеты:</b> "
                f"открытых {data.stats['open_tickets']} "
                f"({data.stats['critical_tickets']} 🔴)",
                "",
                "👥 <b>Команда:</b> "
                f"в строю {data.stats['in_service']} · "
                f"отдыхают {data.stats['resting']} · DND {data.stats['dnd']}",
                "",
                _rest_summary(data),
                "",
                f"📋 <b>Мои тикеты:</b> {data.my_active_tickets}",
                "",
                "🔄 Обновление — по кнопке.",
            ]
        )
        keyboard = _owner_keyboard(data)
    else:
        rest = (
            _rest_line(data.own_rest)
            if data.own_rest is not None
            else "✅ В строю"
        )
        text = "\n".join(
            [
                "⚙️ <b>ДАШБОРД АДМИНА</b>",
                "",
                f"👤 {_display(data)} | {_status(data)}",
                "",
                f"📋 <b>Мои тикеты:</b> {data.my_active_tickets}",
                "",
                f"🛌 <b>Отдых:</b> {rest}",
                "",
                "📊 <b>Общая нагрузка:</b> "
                f"в строю {data.stats['in_service']} · "
                f"открытых тикетов {data.stats['open_tickets']}",
                "",
                "🔄 Обновление — по кнопке.",
            ]
        )
        keyboard = _admin_keyboard(data)

    return _clip(text), keyboard


def _bot_paused() -> bool:
    # Импорт ленивый, чтобы модуль дашборда не зависел от runtime при импорте.
    from runtime import is_paused

    return is_paused()


def _owner_keyboard(data: DashboardData) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button(_dnd_label(data), _dnd_callback(data)),
        _button("🔄 Обновить", "dash:group:refresh"),
    )
    builder.row(_button("📊 Статистика", "dash:group:stats"))
    builder.row(
        _button("🔒 Безопасность", "dash:security"),
        _button("🚨 SOS / Стоп", "owner:sos_stop"),
    )
    return builder.as_markup()


def _admin_keyboard(data: DashboardData) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("✍️ Взять тикет", "dash:admin:take"),
        _button(_dnd_label(data), _dnd_callback(data)),
    )
    builder.row(_button("📊 Статистика", "ap:stats:all_time:actions_count"))
    builder.row(_button("🔄 Обновить", "dash:group:refresh"))
    return builder.as_markup()


def _dnd_label(data: DashboardData) -> str:
    return "🟢 Выйти из DND" if data.dnd_active else "🟠 В DND"


def _dnd_callback(data: DashboardData) -> str:
    return "dash:group:dnd:off" if data.dnd_active else "dash:group:dnd:pick"


def _button(text: str, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text[:30] or "•", callback_data=callback_data[:64])


# ---------- Хендлеры -----------------------------------------------------------


@router.message(Command("dashboard"))
async def cmd_dashboard(message: Message, state: FSMContext) -> None:
    """ /dashboard работает только в админ-группе; в ЛС — подсказка."""
    if message.chat.type != ChatType.SUPERGROUP:
        await message.answer("Используйте эту команду в группе.")
        return
    if int(message.chat.id) != int(settings.admin_group_id):
        await message.answer("Эта команда доступна только в админ-группе.")
        return

    admin = await repo.get_admin_by_tg_id(get_conn(), message.from_user.id)
    if admin is None or not bool(admin["is_active"]):
        await message.answer("Эта команда не для вас.")
        return

    data = await get_dashboard_data(message.from_user.id, "group")
    if not data.is_admin:
        await message.answer("Эта команда не для вас.")
        return

    text, keyboard = render_group_dashboard(data)
    await _show_or_edit(message, state, text, keyboard)
    # Replies to the group dashboard must open the same flow as /panel in DMs.
    panel_data = await state.get_data()
    if panel_data.get("panel_chat_id") == int(message.chat.id) and panel_data.get(
        "panel_message_id"
    ):
        _PANELS[(int(message.chat.id), int(admin["tg_user_id"]))] = int(
            panel_data["panel_message_id"]
        )


async def _show_or_edit(
    message: Message,
    state: FSMContext,
    text: str,
    keyboard: InlineKeyboardMarkup | None,
) -> None:
    """Редактирует панель в этом чате, если она есть, иначе отправляет новую."""
    data = await state.get_data()
    chat_id = int(message.chat.id)
    old_id = data.get("panel_message_id")
    old_chat = int(data.get("panel_chat_id") or 0)
    if old_id and old_chat == chat_id:
        try:
            await message.edit_text(
                text, reply_markup=keyboard, parse_mode="HTML"
            )
            await state.update_data(panel_chat_id=chat_id, panel_message_id=int(old_id))
            return
        except TelegramAPIError:
            logger.warning("Не удалось обновить панель chat=%s", chat_id)

    sent = await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
    await state.update_data(
        panel_chat_id=chat_id, panel_message_id=int(sent.message_id)
    )


async def _callback_admin(
    callback: CallbackQuery,
) -> tuple[object, DashboardData] | None:
    """Единая серверная проверка: админ, группа, актуальные данные."""
    if callback.from_user is None:
        return None
    if callback.message is None:
        await callback.answer("Панель устарела. Откройте /dashboard заново.", show_alert=True)
        return None
    if int(callback.message.chat.id) != int(settings.admin_group_id):
        await callback.answer("Доступ только в админ-группе.", show_alert=True)
        return None

    admin = await repo.get_admin_by_tg_id(get_conn(), callback.from_user.id)
    if admin is None or not bool(admin["is_active"]):
        await callback.answer("Эта команда не для вас.", show_alert=True)
        return None

    data = await get_dashboard_data(callback.from_user.id, "group")
    if not data.is_admin:
        await callback.answer("Эта команда не для вас.", show_alert=True)
        return None
    return admin, data


async def _edit_callback(
    callback: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup | None
) -> None:
    try:
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
    except TelegramAPIError:
        logger.warning("Не удалось обновить панель callback=%s", callback.id)


@router.callback_query(F.data == "dash:security")
async def cb_group_security(callback: CallbackQuery) -> None:
    """Управление безопасностью — только в ЛС через /panel; в группе — отказ."""
    if callback.message is None or callback.message.chat.id != GROUP_ID:
        return
    admin = await repo.get_admin_by_tg_id(get_conn(), callback.from_user.id)
    if (
        admin is not None
        and str(admin["role"]) == "owner"
        and bool(admin["is_active"])
    ):
        await callback.answer("Управление доступно в ЛС: /panel", show_alert=True)
        return
    security.log_security_event(
        "security:deny",
        False,
        user_id=int(callback.from_user.id),
        detail="dash:security",
    )
    await callback.answer("⛔ Управление доступно только в ЛС (/panel).", show_alert=True)


@router.callback_query(F.data == "dash:group:refresh")
async def cb_dashboard_refresh(callback: CallbackQuery) -> None:
    """Перезапрашивает данные и перерисовывает ту же панель."""
    prepared = await _callback_admin(callback)
    if prepared is None:
        return
    _admin, data = prepared
    text, keyboard = render_group_dashboard(data)
    await callback.answer("✅ Данные обновлены.")
    await _edit_callback(callback, text, keyboard)


@router.callback_query(F.data == "dash:group:stats")
async def cb_dashboard_stats(callback: CallbackQuery) -> None:
    """Статистика проекта — только владелец."""
    prepared = await _callback_admin(callback)
    if prepared is None:
        return
    _admin, data = prepared
    if not data.is_owner:
        await callback.answer("Этот раздел доступен только владельцу.", show_alert=True)
        return

    conn = get_conn()
    stats = await repo.get_bot_statistics(conn)
    text = (
        "📊 <b>СТАТИСТИКА ПРОЕКТА</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👥 Пользователи:\n"
        f"• Всего в базе: {int(stats.get('total_users', 0))}\n"
        f"• Заблокировали бот: {int(stats.get('blocked_users', 0))} ⚠️\n"
        f"• Активных (примерно): {int(stats.get('active_users', 0))}\n\n"
        f"💬 Сообщения:\n"
        f"• Всего обработано: {int(stats.get('total_messages', 0))}\n"
        f"• Входящих (от людей): {int(stats.get('incoming_messages', 0))}\n"
        f"• Ответов (от нас): {int(stats.get('outgoing_messages', 0))}"
    )
    keyboard = InlineKeyboardBuilder()
    keyboard.row(
        _button("🔄 Обновить данные", "dash:group:stats:refresh"),
        _button("⬅️ Назад", "dash:group:refresh"),
    )
    await callback.answer()
    await _edit_callback(callback, _clip(text), keyboard.as_markup())


@router.callback_query(F.data == "dash:group:stats:refresh")
async def cb_dashboard_stats_refresh(callback: CallbackQuery) -> None:
    prepared = await _callback_admin(callback)
    if prepared is None:
        return
    _admin, data = prepared
    if not data.is_owner:
        await callback.answer("Только для владельца.", show_alert=True)
        return
    await cb_dashboard_stats(callback)


@router.callback_query(F.data.startswith("dash:group:dnd:"))
async def cb_dashboard_dnd(callback: CallbackQuery) -> None:
    """Включает/выключает DND текущего админа; роль проверяется заново."""
    prepared = await _callback_admin(callback)
    if prepared is None:
        return
    admin, data = prepared

    action = (callback.data or "").rsplit(":", 1)[-1]
    if action == "pick":
        keyboard = InlineKeyboardBuilder()
        keyboard.row(
            _button("30 минут", "dash:group:dnd:30m"),
            _button("1 час", "dash:group:dnd:1h"),
        )
        keyboard.row(
            _button("2 часа", "dash:group:dnd:2h"),
            _button("Выкл", "dash:group:dnd:off"),
        )
        await callback.answer()
        await _edit_callback(
            callback,
            "🟠 <b>DND</b>\nВыберите срок отдыха или выключите.",
            keyboard.as_markup(),
        )
        return

    if action == "off":
        updated = await repo.clear_dnd_mode(get_conn(), int(admin["id"]))
    else:
        delta = DND_DELTAS.get(action)
        if delta is None:
            await callback.answer("Некорректный срок.", show_alert=True)
            return
        until = datetime.now(timezone.utc) + delta
        updated = await repo.set_dnd_mode(get_conn(), int(admin["id"]), until)
    if updated is None:
        await callback.answer("Не удалось обновить статус.", show_alert=True)
        return

    fresh = await get_dashboard_data(callback.from_user.id, "group")
    text, keyboard = render_group_dashboard(fresh)
    await callback.answer("✅ Статус обновлён.")
    await _edit_callback(callback, text, keyboard)


@router.callback_query(F.data == "dash:admin:take")
async def cb_admin_take(callback: CallbackQuery) -> None:
    """Быстрое действие: напоминает, что тикеты берутся с карточек."""
    prepared = await _callback_admin(callback)
    if prepared is None:
        return
    await callback.answer(
        "Тикет берётся с карточки в группе: нажмите «Взять в работу».",
        show_alert=True,
    )


# ---------- Регистрация --------------------------------------------------------


def register(dp: object) -> None:
    """Регистрирует роутер в диспетчере (оставлено для совместимости)."""
    dp.include_router(router)  # type: ignore[attr-defined]