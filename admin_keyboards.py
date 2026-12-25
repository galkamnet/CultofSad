"""Inline-клавиатуры панели обычного администратора."""

from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from utils import _field
from ticket_format import ticket_user_name
from priority import priority_emoji
from models import format_display_tag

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


def _role_label(role: Any, *, is_trainee: bool = False) -> str:
    if is_trainee:
        return "Стажер"
    labels = {"owner": "Владелец", "co_owner": "Совладелец", "admin": "Админ"}
    return labels.get(str(role), str(role))


def admin_main_keyboard() -> InlineKeyboardMarkup:
    """Главное меню панели администратора."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("📋 Мои тикеты", "ap:tickets:0"))
    builder.row(_button("⏱️ Моя смена", "adm:my_shift"))
    builder.row(_button("📊 Статистика", "ap:stats:week"))
    builder.row(_button("👤 Мой профиль", "ap:profile"))
    builder.row(_button("🔙 Выход", "ap:exit"))
    return builder.as_markup()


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
    admin_id: int | None,
    *,
    period: str,
    metric: str | None = None,
    back_data: str = "adm:panel",
) -> InlineKeyboardMarkup:
    """Кнопки периодов статистики. Метрика больше не выбирается: экран показывает полный набор."""
    builder = InlineKeyboardBuilder()
    buttons = [
        _button(
            f"✓ {label}" if value == period else label,
            f"ap:stats_admin:{admin_id}:{value}" if admin_id is not None else f"ap:stats:{value}",
        )
        for value, label in STATS_PERIOD_LABELS.items()
    ]
    builder.row(*buttons)
    back_label = "⬅️ В панель" if admin_id is None else "⬅️ Назад"
    builder.row(_button(back_label, back_data))
    return builder.as_markup()


def profile_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("📊 Статистика", "ap:stats:week"))
    builder.row(_button("⬅️ В меню", "ap:menu"))
    return builder.as_markup()


def back_keyboard(back_data: str = "ap:menu") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("⬅️ Назад", back_data))
    return builder.as_markup()


# ============================================================
# Администрирование (владелец / совладелец)
# ============================================================

def admin_shift_button() -> InlineKeyboardButton:
    """Кнопка личного пульта «Моя смена».

    ``adm:my_shift`` — status-aware: если уже на смене показывает меню/статус,
    если нет — запускает старт (тег → длительность). Это тот же обработчик,
    что и в личном меню админа.
    """
    return _button("⏱️ Моя смена", "adm:my_shift")


def admin_panel_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура команды /panel для обычного админа."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("📊 Статистика", "ap:stats"))
    builder.row(_button("📋 Тикеты", "dash:menu"))
    builder.row(admin_shift_button())
    builder.row(_button("🔄 Обновить", "dash:group:refresh"))
    return builder.as_markup()


def administration_panel_keyboard() -> InlineKeyboardMarkup:
    """Главное меню раздела «Администрация»."""
    builder = InlineKeyboardBuilder()
    builder.row(admin_shift_button())
    builder.row(_button("🟢 Дежурства", "adm:shifts"))
    builder.row(_button("👥 Состав команды", "adm:team"))
    builder.row(_button("📊 Статистика", "adm:stats"))
    builder.row(_button("⬅️ Назад", "owner:menu"))
    return builder.as_markup()


# ============================================================
# Дежурства (смены)
# ============================================================

def shift_management_keyboard(is_on_shift: bool, remaining: str | None = None) -> InlineKeyboardMarkup:
    """Клавиатура управления сменой.

    Статус выводится в тексте сообщения, кнопка-«статус» не нужна: она не
    выполняла действие и только заслоняла реальные кнопки.
    """
    builder = InlineKeyboardBuilder()
    if is_on_shift:
        builder.row(_button("🔴 Завершить смену", "adm:shift_end"))
    else:
        builder.row(_button("⏱️ Встать на смену", "adm:shift_start"))
    builder.row(_button("📋 Моя статистика", "adm:my_stats"))
    builder.row(_button("⬅️ Назад", "adm:panel"))
    return builder.as_markup()


def shift_duration_keyboard() -> InlineKeyboardMarkup:
    """Выбор длительности смены."""
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("2 ч", "adm:shift_duration:2"),
        _button("4 ч", "adm:shift_duration:4"),
    )
    builder.row(
        _button("8 ч", "adm:shift_duration:8"),
        _button("Бессрочно", "adm:shift_duration:0"),
    )
    builder.row(_button("❌ Отмена", "adm:shift_cancel"))
    return builder.as_markup()


def shift_end_reason_keyboard() -> InlineKeyboardMarkup:
    """Выбор причины завершения смены."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("🛌 Отдых", "adm:shift_reason:rest"))
    builder.row(_button("💼 Дело", "adm:shift_reason:business"))
    builder.row(_button("🏁 Конец смены", "adm:shift_reason:end"))
    builder.row(_button("❌ Отмена", "adm:shift_cancel"))
    return builder.as_markup()


def shift_tag_cancel_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура ввода тега с кнопкой отмены."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("❌ Отмена", "adm:shift_cancel"))
    return builder.as_markup()


# ============================================================
# Состав команды
# ============================================================

def team_composition_keyboard(
    admins: list[Any],
    *,
    can_delete: bool = False,
    can_add: bool = False,
    on_shift_ids: set[int] | None = None,
) -> InlineKeyboardMarkup:
    """Список админов: имя/роль в одном ряду с «Удалить» (только owner).

    Публичное имя — admin_tag (анонимный тег); display_tag используется,
    если тег не установлен. on_shift_ids — id админов с активной сменой.
    """
    builder = InlineKeyboardBuilder()
    on_shift_ids = on_shift_ids or set()
    for admin in admins or []:
        admin_id = int(_field(admin, "id"))
        public_tag = _field(admin, "admin_tag") or _field(admin, "display_tag")
        tag = format_display_tag(public_tag)
        role = _role_label(
            _field(admin, "role"), is_trainee=bool(_field(admin, "is_trainee", 0))
        )
        parts = [tag, role]
        if not _field(admin, "admin_tag"):
            parts.append("без тега")
        if not _field(admin, "is_active", 1):
            parts.append("выкл.")
        if admin_id in on_shift_ids:
            parts.append("🟢 на смене")
        label = " • ".join(parts)
        row: list[InlineKeyboardButton] = [_button(label, f"adm:admin_detail:{admin_id}")]
        if can_delete:
            row.append(_button("❌ Удалить", f"adm:delete_confirm:{admin_id}"))
        builder.row(*row)
    if can_add:
        builder.row(_button("➕ Добавить админа", "adm:add_admin"))
    builder.row(_button("⬅️ Назад", "adm:panel"))
    return builder.as_markup()


def add_admin_role_keyboard() -> InlineKeyboardMarkup:
    """Выбор роли для нового администратора (Стажер = admin + is_trainee)."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("👑 Владелец", "adm:add_role:owner"))
    builder.row(_button("🤝 Совладелец", "adm:add_role:co_owner"))
    builder.row(_button("🛡 Админ", "adm:add_role:admin"))
    builder.row(_button("🎓 Стажер", "adm:add_role:trainee"))
    builder.row(_button("❌ Отмена", "adm:team"))
    return builder.as_markup()


def add_admin_cancel_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура сценария добавления с кнопкой отмены."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("❌ Отмена", "adm:add_cancel"))
    return builder.as_markup()


def add_admin_confirm_keyboard(target_id: int) -> InlineKeyboardMarkup:
    """Подтверждение добавления администратора."""
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("✅ Подтвердить", f"adm:add_confirm:{target_id}"),
        _button("❌ Отмена", "adm:add_cancel"),
    )
    return builder.as_markup()


def admin_detail_keyboard(admin_id: int, *, can_delete: bool = False) -> InlineKeyboardMarkup:
    """Клавиатура карточки админа в панели смен (без owner-only действий)."""
    builder = InlineKeyboardBuilder()
    if can_delete:
        builder.row(_button("🗑 Удалить", f"adm:delete_confirm:{admin_id}"))
    builder.row(_button("⬅️ К составу", "adm:team"))
    return builder.as_markup()


def delete_admin_confirm_keyboard(admin_id: int) -> InlineKeyboardMarkup:
    """Подтверждение удаления администратора."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("✅ Да, удалить", f"adm:delete_execute:{admin_id}"))
    builder.row(_button("❌ Отмена", f"adm:admin_detail:{admin_id}"))
    return builder.as_markup()