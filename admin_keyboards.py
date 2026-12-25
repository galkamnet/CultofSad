"""Inline-клавиатуры панели обычного администратора."""

from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from utils import _field
from ticket_format import ticket_user_name
from priority import priority_emoji

ADMIN_TICKETS_PAGE_SIZE = 5
STATS_PERIODS = ("day", "week", "month", "all_time")
STATS_PERIOD_LABELS = {
    "day": "День",
    "week": "Неделя",
    "month": "Месяц",
    "all_time": "Весь период",
}
STATS_METRICS = ("actions_count", "messages_count", "tickets_taken")
STATS_METRIC_LABELS = {
    "actions_count": "Активность",
    "messages_count": "Сообщения",
    "tickets_taken": "Взятые тикеты",
}


def _button(text: str, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def admin_main_keyboard() -> InlineKeyboardMarkup:
    """Главное меню панели администратора."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("📋 Мои тикеты", "ap:tickets:0"))
    builder.row(_button("📊 Моя статистика", "ap:stats:all_time:actions_count"))
    builder.row(_button("👤 Мой профиль", "ap:profile"))
    builder.row(_button("🔙 Выход", "ap:exit"))
    return builder.as_markup()


def admin_panel_keyboard() -> InlineKeyboardMarkup:
    """Панель администратора: статистика отдельно от нормы и смены."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("📊 Статистика", "ap:stats:all_time:actions_count"))
    builder.row(_button("📈 Норма", "adm:norm"))
    builder.row(_button("🕐 Смена", "adm:shift"))
    builder.row(_button("⬅️ В меню", "ap:menu"))
    return builder.as_markup()


def administration_panel_keyboard() -> InlineKeyboardMarkup:
    """Совместимость со старой кнопкой панели (новая — admin_panel_keyboard)."""
    return admin_panel_keyboard()


def admin_shift_button() -> InlineKeyboardButton:
    """Кнопка смены для старых панелей."""
    return _button("🕐 Смена", "adm:shift")


def tickets_keyboard(rows: Any, *, page: int, total_pages: int) -> InlineKeyboardMarkup:
    """Список назначенных тикетов с пагинацией."""
    builder = InlineKeyboardBuilder()
    markers = {
        "open": "🟢",
        "in_progress": "🔵",
        "waiting_user": "🟡",
        "closed": "⚪",
    }
    for row in rows or []:
        status = str(_field(row, "status", "open"))
        date_value = _field(row, "last_message_at") or _field(row, "created_at") or "—"
        try:
            priority = int(_field(row, "priority", 0) or 0)
        except (TypeError, ValueError):
            priority = 0
        label = (
            f"{priority_emoji(priority)} {markers.get(status, '⚪')} "
            f"{ticket_user_name(row)} • {_field(row, 'category_name')} • "
            f"{str(date_value)[:10]}"
        )
        builder.row(_button(label, f"ap:ticket:{_field(row, 'id')}"))
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(_button("⬅️ Назад", f"ap:tickets:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(_button("➡️ Вперёд", f"ap:tickets:{page + 1}"))
    if nav:
        builder.row(*nav)
    builder.row(_button("⬅️ В меню", "ap:menu"))
    return builder.as_markup()


def ticket_detail_keyboard(ticket_id: int, *, assigned_to_current: bool) -> InlineKeyboardMarkup:
    """Кнопки диалога тикета: ответ, закрытие только для назначенного админа."""
    builder = InlineKeyboardBuilder()
    if assigned_to_current:
        builder.row(_button("✍️ Ответить", f"ap:reply:{ticket_id}"))
        builder.row(_button("✅ Закрыть тикет", f"ap:close:{ticket_id}"))
    builder.row(_button("🔙 Назад к списку", "ap:tickets:0"))
    builder.row(_button("⬅️ В меню", "ap:menu"))
    return builder.as_markup()


def confirm_close_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("✅ Подтвердить закрытие", f"ap:confirm_close:{ticket_id}"))
    builder.row(_button("↩️ Отмена", f"ap:ticket:{ticket_id}"))
    return builder.as_markup()


def stats_period_keyboard(
    admin_id: int | None, *, period: str, metric: str
) -> InlineKeyboardMarkup:
    """Кнопки периода и метрики статистики (admin_id=None — своя статистика вызывающего)."""
    builder = InlineKeyboardBuilder()
    period_buttons = [
        _button(
            f"✓ {label}" if value == period else label,
            f"ap:stats_admin:{admin_id}:{value}:{metric}" if admin_id is not None else f"ap:stats:{value}:{metric}",
        )
        for value, label in STATS_PERIOD_LABELS.items()
    ]
    builder.row(*period_buttons)
    metric_buttons = [
        _button(
            f"✓ {label}" if value == metric else label,
            f"ap:stats_admin:{admin_id}:{period}:{value}" if admin_id is not None else f"ap:stats:{period}:{value}",
        )
        for value, label in STATS_METRIC_LABELS.items()
    ]
    builder.row(*metric_buttons)
    builder.row(_button("⬅️ В меню", "ap:menu"))
    return builder.as_markup()


def admin_stats_keyboard(period: str) -> InlineKeyboardMarkup:
    """Клавиатура выбора периода личной статистики."""
    builder = InlineKeyboardBuilder()
    builder.row(
        *[
            _button(
                f"✓ {label}" if value == period else label,
                f"ap:stats:{value}:actions_count",
            )
            for value, label in STATS_PERIOD_LABELS.items()
        ]
    )
    builder.row(_button("⬅️ В меню", "ap:menu"))
    return builder.as_markup()


def profile_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("📊 Моя статистика", "ap:stats:all_time:actions_count"))
    builder.row(_button("⬅️ В меню", "ap:menu"))
    return builder.as_markup()


def back_keyboard(back_data: str = "ap:menu") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("⬅️ Назад", back_data))
    return builder.as_markup()
