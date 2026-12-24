"""Интерактивное расписание дежурств: /set_schedule и /clear_schedule.

Поток в ЛС:
/sет_schedule -> выбор дня -> ввод интервалов (несколько сообщений) -> Сохранить.
/clear_schedule -> подтверждение -> NULL (админ доступен всегда).

Состояния FSM: ScheduleSetup.choosing_day / ScheduleSetup.waiting_intervals.
Команды доступны всем активным администраторам (admin/co_owner/owner).
"""

from __future__ import annotations

import logging
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import repositories as repo
from database import get_conn
from middleware import IsAdminCommandAllowed
from schedule_routing import (
    DAY_KEYS,
    DAY_LABELS,
    MAX_INTERVALS_PER_DAY,
    ScheduleError,
    _coerce_intervals,
    _merge_intervals,
    format_schedule,
    format_schedule_human,
    parse_schedule,
    parse_intervals_text,
)
from states import ScheduleSetup
from utils import _field

logger = logging.getLogger(__name__)
router = Router(name="schedule")

FORMAT_HINT = (
    "Формат: 18:00-22:00, 10:00-14:00. "
    "Можно несколько интервалов через запятую или новой строки."
)


# --- мелкие помощники -----------------------------------------------------------


def _is_private(message: Message) -> bool:
    return message.chat is not None and message.chat.type == "private"


async def _admin_for_message(message: Message) -> Any | None:
    if message.from_user is None:
        return None
    conn = get_conn()
    admin = await repo.get_admin_by_tg_id(conn, int(message.from_user.id))
    if admin is None or not _field(admin, "is_active", 1):
        return None
    return admin


async def _admin_for_callback(callback: CallbackQuery) -> Any | None:
    if callback.from_user is None:
        return None
    conn = get_conn()
    admin = await repo.get_admin_by_tg_id(conn, int(callback.from_user.id))
    if admin is None or not _field(admin, "is_active", 1):
        return None
    return admin


async def _answer(callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("Не удалось ответить на callback %s", getattr(callback, "id", "?"))


async def _edit_callback(
    callback: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    message = callback.message
    if message is not None and hasattr(message, "edit_text"):
        try:
            await message.edit_text(text, reply_markup=reply_markup)
            return
        except Exception:
            logger.debug("Не удалось отредактировать сообщение расписания", exc_info=True)
    if message is not None and hasattr(message, "answer"):
        try:
            await message.answer(text, reply_markup=reply_markup)
        except Exception:
            logger.debug("Не удалось ответить на callback расписания", exc_info=True)


def _intervals_to_pairs(
    intervals: list[tuple[object, object]],
) -> list[list[str]]:
    return [
        [start.strftime("%H:%M"), end.strftime("%H:%M")]
        for start, end in intervals
    ]


def _remember_draft_day(
    base_days: dict[str, list[list[str]]] | None,
    day: str | None,
    intervals: list,
    day_cleared: bool,
) -> dict[str, list[list[str]]]:
    """Сохраняет черновик дня: интервалы добавляют, очистка — удаляет день."""
    base = dict(base_days or {})
    if day:
        if intervals:
            base[str(day)] = intervals
        elif day_cleared:
            base.pop(str(day), None)
    return {key: value for key, value in base.items() if value}


def _render_intervals(intervals: list[tuple[object, object]]) -> str:
    if not intervals:
        return "нет"
    return ", ".join(f"{start:%H:%M}-{end:%H:%M}" for start, end in intervals)


def _day_keyboard(base_days: dict[str, list[list[str]]] | None = None) -> InlineKeyboardMarkup:
    base_days = base_days or {}
    builder_rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for day in DAY_KEYS:
        count = len(base_days.get(day) or [])
        label = f"{DAY_LABELS[day]} ({count})" if count else DAY_LABELS[day]
        row.append(
            InlineKeyboardButton(
                text=label,
                callback_data=f"sched_day:{day}",
            )
        )
        if len(row) == 2:
            builder_rows.append(row)
            row = []
    if row:
        builder_rows.append(row)
    builder_rows.append(
        [InlineKeyboardButton(text="⬅️ Отмена", callback_data="sched_cancel_flow")]
    )
    return InlineKeyboardMarkup(inline_keyboard=builder_rows)


def _input_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💾 Сохранить", callback_data="sched_save"),
                InlineKeyboardButton(text="🗑 Очистить день", callback_data="sched_clear_day"),
            ],
            [
                InlineKeyboardButton(text="➕ Другой день", callback_data="sched_other_day"),
                InlineKeyboardButton(text="⬅️ Назад", callback_data="sched_back"),
            ],
        ]
    )


def _start_text(current: dict[str, list[tuple[object, object]]] | None) -> str:
    return (
        "🗓 Расписание дежурств\n\n"
        "Выберите день недели, чтобы добавить или изменить интервалы.\n\n"
        f"Текущее расписание:\n{format_schedule_human(current)}\n\n"
        "Изменения применяются сразу. /cancel — отмена."
    )


def _day_choice_text(base_days: dict[str, list[list[str]]]) -> str:
    current = {
        day: _coerce_intervals(pairs) for day, pairs in base_days.items() if pairs
    }
    return (
        "🗓 Расписание дежурств\n\n"
        "Выберите день недели.\n\n"
        f"Текущее расписание:\n{format_schedule_human(current)}"
    )


def _input_text(day: str, intervals: list[tuple[object, object]]) -> str:
    return (
        f"🏷 День: {DAY_LABELS.get(day, day)}\n\n"
        f"Текущие интервалы: {_render_intervals(intervals)}\n\n"
        "Отправьте интервалы для этого дня. Первое сообщение заменит текущие, "
        "последующие добавятся.\n"
        f"{FORMAT_HINT}\n\n/cancel — отмена."
    )


def _summary_text(day: str, intervals: list[tuple[object, object]]) -> str:
    return (
        f"✅ День: {DAY_LABELS.get(day, day)}\n"
        f"Интервалы: {_render_intervals(intervals)}\n"
        f"Всего: {len(intervals)} (максимум {MAX_INTERVALS_PER_DAY})\n\n"
        "Нажмите «💾 Сохранить», чтобы применить к расписанию админа."
    )


def _done_text(schedule: dict[str, list[tuple[object, object]]] | None) -> str:
    return (
        "💾 Расписание сохранено\n\n"
        f"{format_schedule_human(schedule)}\n\n"
        "Изменения уже влияют на назначение новых тикетов."
    )


def _reset_confirm_text(current: dict[str, list[tuple[object, object]]] | None) -> str:
    return (
        "🗑 Сбросить расписание?\n\n"
        f"Сейчас:\n{format_schedule_human(current) or 'не задано — доступен всегда'}\n\n"
        "После сброса админ будет доступен всегда. Действие необратимо."
    )


def _reset_done_text() -> str:
    return (
        "🗑 Расписание сброшено\n\n"
        "Админ доступен всегда (NULL в БД)."
    )


# --- команды -------------------------------------------------------------------


@router.message(Command("set_schedule"), IsAdminCommandAllowed())
async def cmd_set_schedule(message: Message, state: Any) -> None:
    """Запускает интерактивную настройку расписания (только ЛС)."""
    if message.from_user is None:
        return
    if not _is_private(message):
        await message.answer(
            "Настройка расписания доступна в личных сообщениях с ботом. "
            "Напишите боту в ЛС и отправьте /set_schedule."
        )
        return

    admin = await _admin_for_message(message)
    if admin is None:
        await message.answer("⛔ Команда доступна только администраторам.")
        return

    conn = get_conn()
    raw = await repo.get_admin_work_schedule(conn, int(admin["id"]))
    try:
        current = parse_schedule(raw)
    except ScheduleError as exc:
        logger.warning("Повреждённое расписание admin_id=%s: %s", admin["id"], exc)
        current = None

    base = {
        day: [[start.strftime("%H:%M"), end.strftime("%H:%M")] for start, end in intervals]
        for day, intervals in (current or {}).items()
    }
    await state.set_data(
        {
            "base_days": base,
            "day": None,
            "intervals": [],
            "replace_mode": True,
        }
    )
    await state.set_state(ScheduleSetup.choosing_day)
    await message.answer(_start_text(current), reply_markup=_day_keyboard(base))


@router.message(Command("clear_schedule"), IsAdminCommandAllowed())
async def cmd_clear_schedule(message: Message) -> None:
    """Предлагает сброс расписания (только ЛС)."""
    if message.from_user is None:
        return
    if not _is_private(message):
        await message.answer(
            "Сброс расписания доступен в личных сообщениях с ботом."
        )
        return

    admin = await _admin_for_message(message)
    if admin is None:
        await message.answer("⛔ Команда доступна только администраторам.")
        return

    conn = get_conn()
    raw = await repo.get_admin_work_schedule(conn, int(admin["id"]))
    if raw is None:
        await message.answer("Расписание не задано — админ уже доступен всегда.")
        return
    try:
        current = parse_schedule(raw)
    except ScheduleError:
        current = None

    await message.answer(
        _reset_confirm_text(current),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🗑 Да, сбросить",
                        callback_data="sched_clear_confirm",
                    ),
                    InlineKeyboardButton(
                        text="Отмена", callback_data="sched_clear_cancel"
                    ),
                ]
            ]
        ),
    )


# --- выбор дня -----------------------------------------------------------------


@router.callback_query(lambda c: c.data and c.data.startswith("sched_day:"))
async def sched_day_callback(callback: CallbackQuery, state: Any) -> None:
    """Выбор дня: переходим к вводу интервалов."""
    if callback.data is None:
        return
    parts = callback.data.split(":")
    if len(parts) != 2 or parts[0] != "sched_day" or parts[1] not in DAY_KEYS:
        await _answer(callback)
        return
    day = parts[1]

    admin = await _admin_for_callback(callback)
    if admin is None:
        await _answer(callback, "⛔ Доступ только для администраторов.", show_alert=True)
        return
    if (await state.get_state()) != ScheduleSetup.choosing_day.state:
        await _answer(
            callback,
            "Меню устарело. Отправьте /set_schedule.",
            show_alert=True,
        )
        return

    data = await state.get_data()
    base = data.get("base_days") or {}
    existing = base.get(day) or []
    intervals = _merge_intervals(_coerce_intervals(existing))

    await state.set_data(
        {
            **data,
            "base_days": base,
            "day": day,
            "intervals": _intervals_to_pairs(intervals),
            "replace_mode": True,
            "day_cleared": False,
        }
    )
    await state.set_state(ScheduleSetup.waiting_intervals)
    await _edit_callback(
        callback,
        _input_text(day, intervals),
        reply_markup=_input_keyboard(),
    )
    await _answer(callback)


@router.callback_query(lambda c: c.data == "sched_cancel_flow")
async def sched_cancel_flow(callback: CallbackQuery, state: Any) -> None:
    await state.clear()
    await _edit_callback(callback, "Отменено. Расписание не изменено.")
    await _answer(callback)


@router.callback_query(lambda c: c.data == "sched_back")
async def sched_back(callback: CallbackQuery, state: Any) -> None:
    """Возврат к выбору дня, сохраняя черновик текущего дня."""
    data = await state.get_data()
    day = data.get("day")
    intervals = data.get("intervals") or []
    base = _remember_draft_day(
        data.get("base_days"),
        day,
        intervals,
        bool(data.get("day_cleared")),
    )
    await state.set_data(
        {**data, "base_days": base, "day": None, "intervals": [], "replace_mode": True, "day_cleared": False}
    )
    await state.set_state(ScheduleSetup.choosing_day)
    await _edit_callback(
        callback,
        _day_choice_text(base),
        reply_markup=_day_keyboard(base),
    )
    await _answer(callback)


@router.callback_query(lambda c: c.data == "sched_other_day")
async def sched_other_day(callback: CallbackQuery, state: Any) -> None:
    """Добавляет второй день, не теряя уже введённые интервалы."""
    data = await state.get_data()
    day = data.get("day")
    intervals = data.get("intervals") or []
    base = _remember_draft_day(
        data.get("base_days"),
        day,
        intervals,
        bool(data.get("day_cleared")),
    )
    await state.set_data(
        {**data, "base_days": base, "day": None, "intervals": [], "replace_mode": True, "day_cleared": False}
    )
    await state.set_state(ScheduleSetup.choosing_day)
    await _edit_callback(
        callback,
        _day_choice_text(base),
        reply_markup=_day_keyboard(base),
    )
    await _answer(callback)


# --- ввод интервалов -----------------------------------------------------------


@router.message(StateFilter(ScheduleSetup.waiting_intervals))
async def sched_waiting_intervals(message: Message, state: Any) -> None:
    """Принимает интервалы: первое сообщение заменяет день, следующие — добавляют."""
    if message.text is not None and message.text.strip().casefold() == "/cancel":
        await state.clear()
        await message.answer("Отменено. Расписание не изменено.")
        return
    if message.text is None:
        await message.answer("Пришлите интервалы текстом, например: 18:00-22:00, 10:00-14:00")
        return

    try:
        parsed = parse_intervals_text(message.text)
    except ScheduleError as exc:
        await message.answer(f"⚠️ {exc}\n\n{FORMAT_HINT}")
        return

    data = await state.get_data()
    day = data.get("day")
    if not day:
        await state.clear()
        await message.answer("Меню устарело. Отправьте /set_schedule.")
        return

    existing = data.get("intervals") or []
    if data.get("replace_mode", True):
        merged = parsed
    else:
        merged = _merge_intervals(_coerce_intervals(existing) + parsed)

    if len(merged) > MAX_INTERVALS_PER_DAY:
        await message.answer(
            f"⚠️ Слишком много интервалов: максимум {MAX_INTERVALS_PER_DAY} в день. "
            "Уберите лишние и отправьте снова."
        )
        return

    await state.set_data(
        {
            **data,
            "intervals": _intervals_to_pairs(merged),
            "replace_mode": False,
            "day_cleared": False,
        }
    )
    await message.answer(_summary_text(str(day), merged), reply_markup=_input_keyboard())


@router.callback_query(lambda c: c.data == "sched_clear_day")
async def sched_clear_day(callback: CallbackQuery, state: Any) -> None:
    data = await state.get_data()
    day = data.get("day")
    if not day:
        await _answer(callback, "Меню устарело.", show_alert=True)
        return
    await state.set_data(
        {**data, "intervals": [], "replace_mode": True, "day_cleared": True}
    )
    await _edit_callback(
        callback,
        _input_text(str(day), []),
        reply_markup=_input_keyboard(),
    )
    await _answer(callback, "Интервалы дня очищены. Отправьте новые.")


# --- сохранение ----------------------------------------------------------------


@router.callback_query(lambda c: c.data == "sched_save")
async def sched_save_callback(callback: CallbackQuery, state: Any) -> None:
    admin = await _admin_for_callback(callback)
    if admin is None:
        await _answer(callback, "⛔ Доступ только для администраторов.", show_alert=True)
        return
    if (await state.get_state()) != ScheduleSetup.waiting_intervals.state:
        await _answer(callback, "Меню устарело. Отправьте /set_schedule.", show_alert=True)
        return

    data = await state.get_data()
    day = data.get("day")
    intervals = data.get("intervals") or []
    if not day:
        await _answer(
            callback,
            "Меню устарело. Отправьте /set_schedule.",
            show_alert=True,
        )
        return
    if not intervals and not data.get("day_cleared"):
        await _answer(
            callback,
            "Нет интервалов для сохранения. Отправьте интервалы или очистите день.",
            show_alert=True,
        )
        return

    base = dict(data.get("base_days") or {})
    if intervals:
        base[str(day)] = intervals
    else:
        base.pop(str(day), None)
    base = {key: value for key, value in base.items() if value}
    payload = format_schedule(base)

    conn = get_conn()
    updated = await repo.set_admin_work_schedule(
        conn, int(admin["id"]), payload
    )
    if updated is None:
        await _answer(
            callback,
            "Не удалось сохранить расписание. Попробуйте позже.",
            show_alert=True,
        )
        return

    from schedule_routing import _log_schedule_event

    _log_schedule_event(
        "SET",
        updated,
        schedule_json=payload,
        note=(
            f"day={day} intervals={len(intervals)}"
            + (" cleared_day=1" if not intervals else "")
        ),
    )
    await state.clear()
    try:
        schedule = parse_schedule(payload)
    except ScheduleError:
        schedule = None
    await _edit_callback(
        callback,
        _done_text(schedule),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="➕ Изменить", callback_data="sched_edit"
                    ),
                    InlineKeyboardButton(
                        text="🗑 Сбросить всё", callback_data="sched_reset_prompt"
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ В начало", callback_data="sched_restart"
                    )
                ],
            ]
        ),
    )
    await _answer(callback)


@router.callback_query(lambda c: c.data == "sched_edit")
async def sched_edit(callback: CallbackQuery, state: Any) -> None:
    """Открывает новый флот с текущим расписанием из БД."""
    admin = await _admin_for_callback(callback)
    if admin is None:
        await _answer(callback, "⛔ Доступ только для администраторов.", show_alert=True)
        return
    conn = get_conn()
    raw = await repo.get_admin_work_schedule(conn, int(admin["id"]))
    try:
        current = parse_schedule(raw)
    except ScheduleError:
        current = None
    base = {
        day: [[start.strftime("%H:%M"), end.strftime("%H:%M")] for start, end in intervals]
        for day, intervals in (current or {}).items()
    }
    await state.set_data(
        {
            "base_days": base,
            "day": None,
            "intervals": [],
            "replace_mode": True,
        }
    )
    await state.set_state(ScheduleSetup.choosing_day)
    await _edit_callback(
        callback,
        _start_text(current),
        reply_markup=_day_keyboard(base),
    )
    await _answer(callback)


@router.callback_query(lambda c: c.data == "sched_restart")
async def sched_restart(callback: CallbackQuery, state: Any) -> None:
    await sched_edit(callback, state)


# --- сброс ----------------------------------------------------------------------


@router.callback_query(lambda c: c.data == "sched_reset_prompt")
async def sched_reset_prompt(callback: CallbackQuery, state: Any) -> None:
    admin = await _admin_for_callback(callback)
    if admin is None:
        await _answer(callback, "⛔ Доступ только для администраторов.", show_alert=True)
        return
    conn = get_conn()
    raw = await repo.get_admin_work_schedule(conn, int(admin["id"]))
    try:
        current = parse_schedule(raw)
    except ScheduleError:
        current = None
    await _edit_callback(
        callback,
        _reset_confirm_text(current),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🗑 Да, сбросить",
                        callback_data="sched_reset_confirm",
                    ),
                    InlineKeyboardButton(
                        text="Отмена", callback_data="sched_reset_cancel"
                    ),
                ]
            ]
        ),
    )
    await _answer(callback)


@router.callback_query(lambda c: c.data == "sched_reset_confirm")
async def sched_reset_confirm(callback: CallbackQuery, state: Any) -> None:
    admin = await _admin_for_callback(callback)
    if admin is None:
        await _answer(callback, "⛔ Доступ только для администраторов.", show_alert=True)
        return
    conn = get_conn()
    updated = await repo.set_admin_work_schedule(conn, int(admin["id"]), None)
    if updated is None:
        await _answer(
            callback,
            "Не удалось сбросить расписание. Попробуйте позже.",
            show_alert=True,
        )
        return
    from schedule_routing import _log_schedule_event

    _log_schedule_event("CLEAR_ALL", updated, note="from_menu")
    await state.clear()
    await _edit_callback(
        callback,
        _reset_done_text(),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="➕ Установить новое", callback_data="sched_edit"
                    )
                ]
            ]
        ),
    )
    await _answer(callback)


@router.callback_query(lambda c: c.data == "sched_reset_cancel")
async def sched_reset_cancel(callback: CallbackQuery, state: Any) -> None:
    await _edit_callback(callback, "Отменено. Расписание не изменено.")
    await _answer(callback)


@router.callback_query(lambda c: c.data == "sched_clear_confirm")
async def sched_clear_confirm(callback: CallbackQuery, state: Any) -> None:
    admin = await _admin_for_callback(callback)
    if admin is None:
        await _answer(callback, "⛔ Доступ только для администраторов.", show_alert=True)
        return
    conn = get_conn()
    updated = await repo.set_admin_work_schedule(conn, int(admin["id"]), None)
    if updated is None:
        await _answer(
            callback,
            "Не удалось сбросить расписание. Попробуйте позже.",
            show_alert=True,
        )
        return
    from schedule_routing import _log_schedule_event

    _log_schedule_event("CLEAR", updated, note="from_command")
    await state.clear()
    await _edit_callback(
        callback,
        _reset_done_text(),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="➕ Установить новое", callback_data="sched_edit"
                    )
                ]
            ]
        ),
    )
    await _answer(callback)


@router.callback_query(lambda c: c.data == "sched_clear_cancel")
async def sched_clear_cancel(callback: CallbackQuery, state: Any) -> None:
    await _edit_callback(callback, "Отменено. Расписание не изменено.")
    await _answer(callback)


# --- отмена ввода ---------------------------------------------------------------


# (отмена обрабатывается в sched_waiting_intervals, чтобы не конфликтовать
#  с общим /cancel из user_router)