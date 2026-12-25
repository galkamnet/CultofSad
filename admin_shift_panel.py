"""Панель администрирования: дежурства и состав команды.

Все действия выполняются ТОЛЬКО через InlineKeyboard — слэш-команд управления
сменами у бота нет. Панель и состав открывают owner/co_owner; добавление и
удаление администраторов — только owner.
"""

from __future__ import annotations

import html
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from config import OWNER_TIMEZONE

import repositories as repo
from admin_keyboards import (
    add_admin_cancel_keyboard,
    add_admin_confirm_keyboard,
    add_admin_role_keyboard,
    admin_detail_keyboard,
    administration_panel_keyboard,
    delete_admin_confirm_keyboard,
    shift_duration_keyboard,
    shift_end_reason_keyboard,
    shift_management_keyboard,
    shift_tag_cancel_keyboard,
    team_composition_keyboard,
)
from database import get_conn
from middleware import IsAdminCommandAllowed
from models import format_display_tag
from states import AddAdminFlow, ShiftFlow
from utils import _field, parse_tg_username

logger = logging.getLogger(__name__)

router = Router(name="admin_shift_panel")

# ============================================================
# Константы и вспомогательные функции
# ============================================================

DURATION_MINUTES = {"2": 120, "4": 240, "8": 480, "0": None}
END_REASONS = {"rest": "Отдых", "business": "Дело", "end": "Конец смены"}
ROLE_LABELS = {"owner": "Владелец", "co_owner": "Совладелец", "admin": "Админ"}
ROLE_ORDER = ("owner", "co_owner", "admin")
TAG_PATTERN = re.compile(r"^[A-Za-z0-9_А-Яа-яЁё-]{2,30}$")
TZ = ZoneInfo(OWNER_TIMEZONE)
TAG_PROMPT = (
    "✏️ <b>Ваш тег не установлен</b>\n\n"
    "Введите уникальный тег для отображения в списке дежурных.\n"
    "Без '@', 2–30 символов: буквы, цифры, '_', '-'."
)


def _utc_now_naive() -> datetime:
    """Текущий момент в naive UTC (формат БД)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_db_datetime(value: Any) -> datetime | None:
    """Парсит значение БД ('YYYY-MM-DD HH:MM:SS' или ISO с таймзоной)."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _format_remaining(available_until: str | None) -> str | None:
    """Остаток до конца смены: '3ч 15м', 'Бессрочно' или 'Завершилась'."""
    if not available_until:
        return "Бессрочно"
    end = _parse_db_datetime(available_until)
    if end is None:
        return None
    delta = end - _utc_now_naive()
    if delta.total_seconds() <= 0:
        return "Завершилась"
    minutes = int(delta.total_seconds() // 60)
    hours, mins = divmod(minutes, 60)
    if hours > 0:
        return f"{hours}ч {mins}м"
    return f"{mins}м"


def _format_duration(minutes: int) -> str:
    """'45м' / '2ч 15м' / '8ч'."""
    if minutes < 60:
        return f"{minutes}м"
    hours, mins = divmod(minutes, 60)
    return f"{hours}ч {mins}м" if mins else f"{hours}ч"


def _format_elapsed(started_at: str | None) -> str | None:
    """Сколько длится текущая смена с момента started_at."""
    started = _parse_db_datetime(started_at)
    if started is None:
        return None
    minutes = int((_utc_now_naive() - started).total_seconds() // 60)
    if minutes < 0:
        return None
    return _format_duration(minutes)


def _format_started(started_at: str | None) -> str:
    parsed = _parse_db_datetime(started_at)
    return parsed.strftime("%d.%m.%Y %H:%M") if parsed else "—"


def _role_label(role: str, *, is_trainee: bool = False) -> str:
    if is_trainee:
        return "Стажер"
    return ROLE_LABELS.get(str(role), str(role))


async def _get_active_admin(conn: Any, tg_user_id: int) -> Any | None:
    """Активный админ по Telegram ID или None."""
    admin = await repo.get_admin_by_tg_id(conn, int(tg_user_id))
    if admin is None or not _field(admin, "is_active", 1):
        return None
    return admin


async def _is_owner(conn: Any, tg_user_id: int) -> bool:
    admin = await _get_active_admin(conn, tg_user_id)
    return admin is not None and str(_field(admin, "role")) == "owner"


async def _is_owner_or_co_owner(conn: Any, tg_user_id: int) -> bool:
    admin = await _get_active_admin(conn, tg_user_id)
    if admin is None:
        return False
    return str(_field(admin, "role")) in ("owner", "co_owner")


def _format_shift_end(end_dt: datetime | None) -> str:
    """Локальное время окончания смены (TZ бота) или 'бессрочно'."""
    if end_dt is None:
        return "бессрочно"
    local = (
        end_dt.astimezone(TZ)
        if end_dt.tzinfo is not None
        else end_dt.replace(tzinfo=timezone.utc).astimezone(TZ)
    )
    return local.strftime("%H:%M")


def _validate_tag(tag: str) -> str | None:
    """Публичный тег: без '@', '<', '>', пробелов; 2–30 символов."""
    if not tag:
        return "Тег не может быть пустым."
    if len(tag) > 30:
        return "Тег длиннее 30 символов."
    if "@" in tag:
        return "Тег не должен содержать '@'."
    if "<" in tag or ">" in tag:
        return "Тег не должен содержать '<' или '>'."
    if not TAG_PATTERN.fullmatch(tag):
        return "Тег: только буквы, цифры, '_', '-', от 2 до 30 символов."
    return None


async def _tag_identity_error(conn: Any, admin: Any, tag: str) -> str | None:
    """Запрет тегов, равных своему @username или имени/фамилии."""
    lowered = tag.lower()
    username = (_field(admin, "telegram_username") or "").lstrip("@").lower()
    if username and lowered == username:
        return "Не можешь использовать свой @username как тег."
    user = await repo.get_user_by_tg_id(conn, int(_field(admin, "tg_user_id")))
    if user is not None:
        for part in (_field(user, "first_name"), _field(user, "last_name")):
            if part and lowered == str(part).strip().lower():
                return "Не можешь использовать собственное имя как тег."

    # Запрет псевдонимов/юзернеймов других админов: тег не должен быть чужим именем
    cursor = await conn.execute(
        "SELECT display_tag, telegram_username FROM admins WHERE id != ?",
        (int(_field(admin, "id")),),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    for row in rows:
        other_tag = _field(row, "display_tag")
        if other_tag and lowered == str(other_tag).strip().lower():
            return "Тег совпадает с псевдонимом другого админа."
        other_username = _field(row, "telegram_username")
        if other_username and lowered == str(other_username).lstrip("@").lower():
            return "Тег совпадает с @username другого админа."
    return None


def _plural_admins(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return "админ"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return "админа"
    return "админов"


async def _shift_info(conn: Any, admin_id: int) -> tuple[bool, str | None, str | None]:
    """(на смене, started_at, remaining) из полей admins.

    Источник истины — admins.is_on_shift / shift_end_time (публичный список);
    started_at берётся из admin_duty_states для длительности. Протухшая
    смена (shift_end_time в прошлом) автоматически закрывается.
    """
    admin = await repo.get_admin_by_id(conn, int(admin_id))
    if admin is None or not _field(admin, "is_on_shift", 0):
        return False, None, None
    end_raw = _field(admin, "shift_end_time")
    if end_raw:
        end = _parse_db_datetime(end_raw)
        if end is None or end <= _utc_now_naive():
            await repo.set_admin_shift(conn, int(admin_id), on_shift=False)
            return False, None, None
        remaining = _format_remaining(end_raw) or "—"
    else:
        remaining = "Бессрочно"
    duty = await repo.get_admin_duty_state(conn, int(admin_id))
    started_at = _field(duty, "started_at") if duty is not None else None
    return True, started_at, remaining


def _shift_text(
    on_shift: bool,
    started_at: str | None,
    remaining: str | None,
    tag: str | None = None,
) -> str:
    lines = ["⏱ <b>Дежурство</b>", ""]
    lines.append(f"Вы сейчас: {'🟢 НА СМЕНЕ' if on_shift else '⚪ НЕ НА СМЕНЕ'}")
    if tag:
        lines.append(f"Тег: <b>{html.escape(tag)}</b>")
    if on_shift:
        lines.append(f"Начало: {_format_started(started_at)}")
        lines.append(f"Осталось: {remaining}")
    return "\n".join(lines)


def _my_stats_text(
    admin: Any,
    on_shift: bool,
    started_at: str | None,
    remaining: str | None,
) -> str:
    tag = _field(admin, "admin_tag")
    lines = [
        "📋 <b>Моя статистика</b>",
        "",
        f"Админ: {format_display_tag(_field(admin, 'display_tag'))}",
        f"Публичный тег: {html.escape(tag) if tag else 'не установлен'}",
        f"Роль: {_role_label(_field(admin, 'role'), is_trainee=bool(_field(admin, 'is_trainee', 0)))}",
        "",
    ]
    if on_shift:
        lines.append("<b>Текущая смена</b>")
        lines.append(f"Начало: {_format_started(started_at)}")
        lines.append(f"Длительность: {_format_elapsed(started_at) or '—'}")
        lines.append(f"Осталось: {remaining}")
    else:
        lines.append("Сейчас смены нет.")
    return "\n".join(lines)


async def _prepare_shift_start(
    callback: CallbackQuery, admin: Any, state: FSMContext
) -> None:
    """Проверяет тег и переходит к выбору длительности (FSM)."""
    tag = _field(admin, "admin_tag")
    if not tag:
        await state.set_state(ShiftFlow.waiting_tag)
        await _edit_callback(callback, TAG_PROMPT, shift_tag_cancel_keyboard())
        return
    await state.set_state(ShiftFlow.choosing_duration)
    await _edit_callback(
        callback,
        f"⏱ <b>Встать на смену</b>\n\nТег: <b>{html.escape(tag)}</b>\n"
        "Выберите длительность смены:",
        shift_duration_keyboard(),
    )


async def _show_shift_menu(callback: CallbackQuery) -> None:
    """Показывает статус смены и кнопки действий (без запуска процесса)."""
    conn = get_conn()
    admin = await _get_active_admin(conn, callback.from_user.id)
    if admin is None:
        await callback.answer("Вы не являетесь администратором.", show_alert=True)
        return
    on_shift, started_at, remaining = await _shift_info(conn, int(_field(admin, "id")))
    await _edit_callback(
        callback,
        _shift_text(on_shift, started_at, remaining, _field(admin, "admin_tag")),
        shift_management_keyboard(on_shift, remaining if on_shift else None),
    )


async def _on_shift_admin_ids(conn: Any) -> set[int]:
    """ID админов с активной сменой по полям admins (не по duty_states)."""
    rows = await repo.list_admins_with_categories(conn)
    now = _utc_now_naive()
    ids: set[int] = set()
    for admin in rows:
        if not _field(admin, "is_on_shift", 0):
            continue
        end_raw = _field(admin, "shift_end_time")
        if end_raw:
            end = _parse_db_datetime(end_raw)
            if end is None or end <= now:
                continue
        ids.add(int(_field(admin, "id")))
    return ids


# ============================================================
# Вход в панель и раздел «Дежурства»
# ============================================================


@router.callback_query(F.data == "adm:panel", IsAdminCommandAllowed())
async def adm_panel_entry(callback: CallbackQuery) -> None:
    """Раздел «Администрация» — главное меню (owner/co_owner)."""
    conn = get_conn()
    if not await _is_owner_or_co_owner(conn, callback.from_user.id):
        await callback.answer("Доступ только для владельцев и совладельцев.", show_alert=True)
        return
    await _edit_callback(
        callback,
        "⚙️ <b>Администрация</b>\n\nВыберите раздел:",
        administration_panel_keyboard(),
    )


@router.callback_query(F.data == "adm:shifts", IsAdminCommandAllowed())
async def adm_shifts(callback: CallbackQuery) -> None:
    """Раздел «Дежурства»: текущий статус и действия."""
    await _show_shift_menu(callback)


@router.callback_query(F.data == "adm:my_shift", IsAdminCommandAllowed())
async def adm_my_shift(callback: CallbackQuery, state: FSMContext) -> None:
    """«Моя смена»: если не на смене — старт (тег → длительность), если на — меню."""
    conn = get_conn()
    admin = await _get_active_admin(conn, callback.from_user.id)
    if admin is None:
        await callback.answer("Вы не являетесь администратором.", show_alert=True)
        return
    on_shift, _, _ = await _shift_info(conn, int(_field(admin, "id")))
    if on_shift:
        await _show_shift_menu(callback)
        return
    await _prepare_shift_start(callback, admin, state)


@router.callback_query(F.data == "adm:shift_start", IsAdminCommandAllowed())
async def adm_shift_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Начало смены: без тега — запрос тега, иначе выбор длительности."""
    conn = get_conn()
    admin = await _get_active_admin(conn, callback.from_user.id)
    if admin is None:
        await callback.answer("Вы не администратор.", show_alert=True)
        return
    await _prepare_shift_start(callback, admin, state)


@router.message(StateFilter(ShiftFlow.waiting_tag), IsAdminCommandAllowed())
async def adm_shift_waiting_tag(message: Message, state: FSMContext) -> None:
    """Сохраняет публичный тег и переходит к выбору длительности."""
    conn = get_conn()
    admin = await _get_active_admin(conn, message.from_user.id)
    if admin is None:
        await state.clear()
        return
    tag = (message.text or "").strip()
    error = _validate_tag(tag)
    if error:
        await message.answer(f"❌ {error}\n\nВведите тег ещё раз:")
        return
    identity_error = await _tag_identity_error(conn, admin, tag)
    if identity_error:
        await message.answer(f"❌ {identity_error}\n\nВведите другой тег:")
        return
    existing = await repo.get_admin_by_tag(conn, tag)
    if existing is not None and int(_field(existing, "id")) != int(_field(admin, "id")):
        await message.answer("❌ Этот тег уже занят другим админом. Выберите другой:")
        return
    await repo.set_admin_tag(conn, int(_field(admin, "id")), tag)
    await state.update_data(admin_tag=tag)
    await state.set_state(ShiftFlow.choosing_duration)
    await message.answer(
        f"✅ Тег сохранён: <b>{html.escape(tag)}</b>\n"
        "Выберите длительность смены:",
        reply_markup=shift_duration_keyboard(),
    )


@router.callback_query(F.data == "adm:shift_cancel", IsAdminCommandAllowed())
async def adm_shift_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    """Отмена шага смены — возврат в меню дежурств."""
    await state.clear()
    await _show_shift_menu(callback)


@router.callback_query(
    F.data.startswith("adm:shift_duration:"),
    StateFilter(ShiftFlow.choosing_duration),
    IsAdminCommandAllowed(),
)
async def adm_shift_duration(callback: CallbackQuery, state: FSMContext) -> None:
    """Открывает смену на выбранный срок (FSM: choosing_duration)."""
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[2] not in DURATION_MINUTES:
        await callback.answer("Неверная длительность.", show_alert=True)
        return
    conn = get_conn()
    admin = await _get_active_admin(conn, callback.from_user.id)
    if admin is None:
        await state.clear()
        await callback.answer("Вы не администратор.", show_alert=True)
        return
    duration = DURATION_MINUTES[parts[2]]
    admin_id = int(_field(admin, "id"))
    tag = _field(admin, "admin_tag")
    if not tag:
        await state.set_state(ShiftFlow.waiting_tag)
        await _edit_callback(
            callback,
            "✏️ Сначала укажите тег: без '@', 2–30 символов.",
            shift_tag_cancel_keyboard(),
        )
        return
    now = _utc_now_naive()
    end_dt = None if duration is None else now + timedelta(minutes=duration)
    await repo.set_admin_shift(
        conn, admin_id, on_shift=True, shift_end_time=end_dt
    )
    await state.clear()
    on_shift, started_at, remaining = await _shift_info(conn, admin_id)
    if duration is None:
        text = (
            f"✅ Вы на смене бессрочно.\n"
            f"Ваш тег <b>{html.escape(tag)}</b> добавлен в список."
        )
    else:
        text = (
            f"✅ Вы на смене до {_format_shift_end(end_dt)}.\n"
            f"Ваш тег <b>{html.escape(tag)}</b> добавлен в список."
        )
    text += "\n\n" + _shift_text(True, started_at, remaining, tag)
    await _edit_callback(
        callback,
        text,
        shift_management_keyboard(True, remaining),
    )


@router.callback_query(F.data.startswith("adm:shift_duration:"), IsAdminCommandAllowed())
async def adm_shift_duration_stale(callback: CallbackQuery, state: FSMContext) -> None:
    """Кнопка длительности без активного FSM — сеанс истёк."""
    await state.clear()
    await callback.answer("Сеанс истёк. Откройте «Дежурства» заново.", show_alert=True)


@router.callback_query(F.data == "adm:shift_end", IsAdminCommandAllowed())
async def adm_shift_end(callback: CallbackQuery, state: FSMContext) -> None:
    """Завершение смены: выбор причины (FSM)."""
    conn = get_conn()
    admin = await _get_active_admin(conn, callback.from_user.id)
    if admin is None:
        await callback.answer("Вы не администратор.", show_alert=True)
        return
    on_shift, _, _ = await _shift_info(conn, int(_field(admin, "id")))
    if not on_shift:
        await state.clear()
        await _edit_callback(
            callback,
            _shift_text(False, None, None),
            shift_management_keyboard(False, None),
        )
        return
    await state.set_state(ShiftFlow.choosing_end_reason)
    await _edit_callback(
        callback,
        "🔴 <b>Завершить смену</b>\n\nУкажите причину:",
        shift_end_reason_keyboard(),
    )


@router.callback_query(
    F.data.startswith("adm:shift_reason:"),
    StateFilter(ShiftFlow.choosing_end_reason),
    IsAdminCommandAllowed(),
)
async def adm_shift_reason(callback: CallbackQuery, state: FSMContext) -> None:
    """Завершает смену с причиной (FSM: choosing_end_reason)."""
    parts = callback.data.split(":")
    if len(parts) != 3 or parts[2] not in END_REASONS:
        await callback.answer("Неверная причина.", show_alert=True)
        return
    conn = get_conn()
    admin = await _get_active_admin(conn, callback.from_user.id)
    if admin is None:
        await state.clear()
        await callback.answer("Вы не администратор.", show_alert=True)
        return
    admin_id = int(_field(admin, "id"))
    on_shift, started_at, _ = await _shift_info(conn, admin_id)
    if not on_shift:
        await state.clear()
        await _edit_callback(
            callback,
            _shift_text(False, None, None),
            shift_management_keyboard(False, None),
        )
        return
    reason_label = END_REASONS[parts[2]]
    elapsed = _format_elapsed(started_at)
    tag = _field(admin, "admin_tag")
    await repo.set_admin_shift(conn, admin_id, on_shift=False)
    await state.clear()
    text = f"⚪ Смена завершена.\nПричина: {reason_label}."
    if elapsed:
        text += f"\nДлительность: {elapsed}."
    text += "\nВаш тег скрыт из публичного списка."
    text += "\n\n" + _shift_text(False, None, None, tag)
    await _edit_callback(
        callback,
        text,
        shift_management_keyboard(False, None),
    )


@router.callback_query(F.data.startswith("adm:shift_reason:"), IsAdminCommandAllowed())
async def adm_shift_reason_stale(callback: CallbackQuery, state: FSMContext) -> None:
    """Кнопка причины без активного FSM — сеанс истёк."""
    await state.clear()
    await callback.answer("Сеанс истёк. Откройте «Дежурства» заново.", show_alert=True)


# ============================================================
# «Моя статистика» и «Кто на смене?»
# ============================================================


@router.callback_query(F.data == "adm:my_stats", IsAdminCommandAllowed())
async def adm_my_stats(callback: CallbackQuery) -> None:
    """Цифры текущей смены вызывающего (текстом)."""
    conn = get_conn()
    admin = await _get_active_admin(conn, callback.from_user.id)
    if admin is None:
        await callback.answer("Вы не администратор.", show_alert=True)
        return
    on_shift, started_at, remaining = await _shift_info(conn, int(_field(admin, "id")))
    await _edit_callback(
        callback,
        _my_stats_text(admin, on_shift, started_at, remaining),
        shift_management_keyboard(on_shift, remaining if on_shift else None),
    )


@router.callback_query(F.data == "adm:who_on_shift")
async def adm_who_on_shift(callback: CallbackQuery) -> None:
    """Публичный список дежурных: обычное текстовое сообщение, только теги."""
    conn = get_conn()
    tags = await repo.get_on_shift_tags(conn)
    if tags:
        body = "\n".join(f"• {html.escape(tag)}" for tag in tags)
        text = (
            "🟢 <b>Сейчас готовы принимать тикеты:</b>\n\n"
            f"{body}\n\n"
            f"({len(tags)} {_plural_admins(len(tags))} на связи)"
        )
    else:
        text = (
            "😴 Сейчас все админы офлайн. "
            "Оставьте сообщение, мы ответим, когда вернемся."
        )
    message = callback.message
    if message is not None and hasattr(message, "answer"):
        await message.answer(text, parse_mode="HTML")
    else:
        await callback.answer(text, show_alert=True)
        return
    await callback.answer()


# ============================================================
# Состав команды (просмотр — owner/co_owner, удаление — owner)
# ============================================================


@router.callback_query(F.data == "adm:team", IsAdminCommandAllowed())
async def adm_team(callback: CallbackQuery) -> None:
    """Список администраторов с ролями и кнопками удаления."""
    conn = get_conn()
    if not await _is_owner_or_co_owner(conn, callback.from_user.id):
        await callback.answer("Доступ только для владельцев и совладельцев.", show_alert=True)
        return
    admins = await repo.list_admins_with_categories(conn)
    on_shift_ids = await _on_shift_admin_ids(conn)
    can_delete = await _is_owner(conn, callback.from_user.id)
    text = "👥 <b>Состав команды</b>\n\nСписок администраторов:"
    if not can_delete:
        text += "\n\nУдаление и добавление доступны только владельцу."
    await _edit_callback(
        callback,
        text,
        team_composition_keyboard(
            admins,
            can_delete=can_delete,
            can_add=can_delete,
            on_shift_ids=on_shift_ids,
        ),
    )


@router.callback_query(F.data.startswith("adm:admin_detail:"), IsAdminCommandAllowed())
async def adm_admin_detail(callback: CallbackQuery) -> None:
    """Карточка администратора: роль, смена, удаление (owner)."""
    conn = get_conn()
    if not await _is_owner_or_co_owner(conn, callback.from_user.id):
        await callback.answer("Доступ только для владельцев и совладельцев.", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer("Неверный запрос.", show_alert=True)
        return
    admin = await repo.get_admin_by_id(conn, int(parts[2]))
    if admin is None:
        await callback.answer("Администратор не найден.", show_alert=True)
        return
    on_shift, started_at, remaining = await _shift_info(conn, int(_field(admin, "id")))
    role_label = _role_label(
        _field(admin, "role"), is_trainee=bool(_field(admin, "is_trainee", 0))
    )
    public_tag = _field(admin, "admin_tag")
    lines = [
        f"👤 <b>{format_display_tag(_field(admin, 'display_tag'))}</b>",
        f"Публичный тег: {html.escape(public_tag) if public_tag else 'не установлен'}",
        f"Роль: {role_label}",
        f"Статус: {'Активен' if _field(admin, 'is_active', 1) else 'Деактивирован'}",
        f"Дежурство: {'🟢 На смене' if on_shift else '⚪ Не на смене'}",
    ]
    if on_shift:
        lines.append(f"Начало: {_format_started(started_at)}")
        lines.append(f"Осталось: {remaining}")
    can_delete = await _is_owner(conn, callback.from_user.id)
    await _edit_callback(
        callback,
        "\n".join(lines),
        admin_detail_keyboard(int(_field(admin, "id")), can_delete=can_delete),
    )


# ============================================================
# Добавление администратора (только owner, FSM)
# ============================================================


@router.callback_query(F.data == "adm:add_admin", IsAdminCommandAllowed())
async def adm_add_admin(callback: CallbackQuery, state: FSMContext) -> None:
    """Начало добавления администратора (только owner)."""
    conn = get_conn()
    if not await _is_owner(conn, callback.from_user.id):
        await callback.answer("Только владелец может добавлять администраторов.", show_alert=True)
        return
    await state.set_state(AddAdminFlow.waiting_username)
    await _edit_callback(
        callback,
        "➕ <b>Добавить админа</b>\n\n"
        "Перешлите сообщение пользователя или напишите его @username:",
        add_admin_cancel_keyboard(),
    )


@router.callback_query(F.data == "adm:add_cancel", IsAdminCommandAllowed())
async def adm_add_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    """Отмена сценария добавления."""
    conn = get_conn()
    if not await _is_owner(conn, callback.from_user.id):
        await callback.answer("Только владелец может добавлять администраторов.", show_alert=True)
        return
    await state.clear()
    admins = await repo.list_admins_with_categories(conn)
    on_shift_ids = await _on_shift_admin_ids(conn)
    await _edit_callback(
        callback,
        "➕ <b>Добавить админа</b> отменён.\n\nСписок администраторов:",
        team_composition_keyboard(
            admins,
            can_delete=True,
            can_add=True,
            on_shift_ids=on_shift_ids,
        ),
    )


@router.message(
    StateFilter(AddAdminFlow.waiting_username),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def adm_add_admin_username(message: Message, state: FSMContext) -> None:
    """Принимает @username, числовой ID или пересланное сообщение."""
    conn = get_conn()
    if not await _is_owner(conn, message.from_user.id):
        await state.clear()
        return

    target_tg_id: int | None = None
    target_username: str | None = None
    display_name: str | None = None

    forwarded = getattr(message, "forward_from", None)
    if forwarded is not None:
        target_tg_id = int(forwarded.id)
        display_name = " ".join(
            part for part in (forwarded.first_name, forwarded.last_name) if part
        ).strip() or forwarded.username
        target_username = forwarded.username
    else:
        raw = (message.text or "").strip()
        if raw.startswith("@"):
            target_username = parse_tg_username(raw)
        elif raw.isdigit():
            target_tg_id = int(raw)
        else:
            target_username = parse_tg_username(raw)

    user = None
    if target_tg_id is not None:
        user = await repo.get_user_by_tg_id(conn, target_tg_id)
    if user is None and target_username is not None:
        user = await repo.get_user_by_telegram_username(conn, target_username)

    if user is None:
        await message.answer(
            "❌ Пользователь не найден в системе.\n"
            "Пусть он напишет боту /start — тогда он появится в базе. "
            "После этого попробуйте снова."
        )
        return

    existing_admin = await repo.get_admin_by_tg_id(conn, int(_field(user, "tg_user_id")))
    if existing_admin is not None:
        await message.answer(
            f"❌ {_display_user(user)} уже является администратором "
            f"({_role_label(_field(existing_admin, 'role'), is_trainee=bool(_field(existing_admin, 'is_trainee', 0)))})."
        )
        await state.clear()
        return

    await state.update_data(
        target_tg_id=int(_field(user, "tg_user_id")),
        target_username=target_username or _field(user, "username"),
        target_display_name=(
            display_name
            or _field(user, "first_name")
            or target_username
            or str(_field(user, "tg_user_id"))
        ),
    )
    await state.set_state(AddAdminFlow.choosing_role)
    await message.answer(
        f"✅ Пользователь найден: {_display_user(user)}\n\nВыберите роль:",
        reply_markup=add_admin_role_keyboard(),
    )


@router.callback_query(
    F.data.startswith("adm:add_role:"),
    StateFilter(AddAdminFlow.choosing_role),
    IsAdminCommandAllowed(),
)
async def adm_add_role(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор роли нового администратора (FSM: choosing_role)."""
    if not await _is_owner(get_conn(), callback.from_user.id):
        await callback.answer("Только владелец может добавлять администраторов.", show_alert=True)
        return
    parts = callback.data.split(":")
    key = parts[2] if len(parts) >= 3 else ""
    if key == "trainee":
        role, is_trainee = "admin", True
    else:
        role, is_trainee = key, False
        if role not in ROLE_ORDER:
            await callback.answer("Неверная роль.", show_alert=True)
            return
    data = await state.get_data()
    if "target_tg_id" not in data:
        await state.clear()
        await callback.answer("Сеанс истёк. Начните заново.", show_alert=True)
        return
    await state.update_data(new_admin_role=role, new_admin_trainee=is_trainee)
    await state.set_state(AddAdminFlow.confirming)
    name = data.get("target_display_name") or data.get("target_username") or "пользователь"
    target_id = data.get("target_tg_id")
    await _edit_callback(
        callback,
        "➕ <b>Подтверждение добавления</b>\n\n"
        f"Пользователь: {name}\n"
        f"Роль: {_role_label(role, is_trainee=is_trainee)}\n\n"
        "Подтверждаете добавление?",
        add_admin_confirm_keyboard(int(target_id))
        if target_id
        else add_admin_cancel_keyboard(),
    )


@router.callback_query(F.data.startswith("adm:add_role:"), IsAdminCommandAllowed())
async def adm_add_role_stale(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор роли без активного FSM — сеанс истёк."""
    await state.clear()
    await callback.answer("Сеанс истёк. Начните заново.", show_alert=True)


@router.callback_query(F.data == "adm:add_confirm", StateFilter(AddAdminFlow.confirming), IsAdminCommandAllowed())
async def adm_add_admin_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    """Создаёт администратора после подтверждения (FSM: confirming)."""
    conn = get_conn()
    if not await _is_owner(conn, callback.from_user.id):
        await callback.answer("Только владелец может добавлять администраторов.", show_alert=True)
        return
    data = await state.get_data()
    target_tg_id = data.get("target_tg_id")
    role = data.get("new_admin_role", "admin")
    is_trainee = bool(data.get("new_admin_trainee", False))
    if not target_tg_id:
        await state.clear()
        await callback.answer("Сеанс истёк. Начните заново.", show_alert=True)
        return

    user = await repo.get_user_by_tg_id(conn, int(target_tg_id))
    if user is None:
        await state.clear()
        await callback.answer("Пользователь не найден. Начните заново.", show_alert=True)
        return
    if await repo.get_admin_by_tg_id(conn, int(target_tg_id)) is not None:
        await state.clear()
        await callback.answer("Этот пользователь уже администратор.", show_alert=True)
        return

    try:
        tag = await repo.display_tag_for_user(
            conn,
            tg_user_id=int(target_tg_id),
            username=_field(user, "username"),
            first_name=_field(user, "first_name"),
            last_name=_field(user, "last_name"),
        )
        admin = await repo.create_admin(
            conn,
            tg_user_id=int(target_tg_id),
            display_tag=tag,
            role=str(role),
            telegram_username=_field(user, "username"),
        )
        if is_trainee:
            await repo.set_admin_training(
                conn, tg_user_id=int(target_tg_id), is_trainee=True
            )
        universal = await repo.get_category_by_slug(conn, "universal")
        if universal is not None:
            await repo.insert_admin_categories(
                conn, int(_field(admin, "id")), [int(_field(universal, "id"))]
            )
    except sqlite3.IntegrityError:
        await state.clear()
        await callback.answer("Этот пользователь уже администратор.", show_alert=True)
        return

    await state.clear()
    admins = await repo.list_admins_with_categories(conn)
    on_shift_ids = await _on_shift_admin_ids(conn)
    await _edit_callback(
        callback,
        f"✅ Администратор <b>{tag}</b> добавлен.\n"
        f"Роль: {_role_label(str(role), is_trainee=is_trainee)}.",
        team_composition_keyboard(
            admins,
            can_delete=True,
            can_add=True,
            on_shift_ids=on_shift_ids,
        ),
    )


@router.callback_query(F.data == "adm:add_confirm", IsAdminCommandAllowed())
async def adm_add_confirm_stale(callback: CallbackQuery, state: FSMContext) -> None:
    """Подтверждение добавления без активного FSM — сеанс истёк."""
    await state.clear()
    await callback.answer("Сеанс истёк. Начните заново.", show_alert=True)


# ============================================================
# Удаление администратора (только owner)
# ============================================================


@router.callback_query(F.data.startswith("adm:delete_confirm:"), IsAdminCommandAllowed())
async def adm_delete_confirm(callback: CallbackQuery) -> None:
    """Спрашивает подтверждение удаления (только owner)."""
    conn = get_conn()
    if not await _is_owner(conn, callback.from_user.id):
        await callback.answer("Только владелец может удалять администраторов.", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer("Неверный запрос.", show_alert=True)
        return
    admin_id = int(parts[2])
    admin = await repo.get_admin_by_id(conn, admin_id)
    if admin is None:
        await callback.answer("Администратор не найден.", show_alert=True)
        return
    if str(_field(admin, "role")) == "owner" and await repo.count_active_owners(conn) <= 1:
        await callback.answer("Нельзя удалить последнего владельца.", show_alert=True)
        return
    tag = format_display_tag(_field(admin, "display_tag"))
    await _edit_callback(
        callback,
        f"❌ <b>Удалить админа</b>\n\n"
        f"Удалить {tag} из администраторов?\n"
        f"Это действие необратимо.",
        delete_admin_confirm_keyboard(admin_id),
    )


@router.callback_query(F.data.startswith("adm:delete_execute:"), IsAdminCommandAllowed())
async def adm_delete_execute(callback: CallbackQuery) -> None:
    """Выполняет удаление администратора (только owner)."""
    conn = get_conn()
    if not await _is_owner(conn, callback.from_user.id):
        await callback.answer("Только владелец может удалять администраторов.", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer("Неверный запрос.", show_alert=True)
        return
    admin_id = int(parts[2])
    admin = await repo.get_admin_by_id(conn, admin_id)
    if admin is None:
        await callback.answer("Администратор не найден.", show_alert=True)
        return
    if str(_field(admin, "role")) == "owner" and await repo.count_active_owners(conn) <= 1:
        await callback.answer("Нельзя удалить последнего владельца.", show_alert=True)
        return
    try:
        await repo.delete_admin(conn, admin_id)
    except Exception:
        logger.exception("Не удалось удалить администратора %s", admin_id)
        await callback.answer("Не удалось удалить администратора. Попробуйте позже.", show_alert=True)
        return
    admins = await repo.list_admins_with_categories(conn)
    on_shift_ids = await _on_shift_admin_ids(conn)
    await _edit_callback(
        callback,
        "✅ Администратор удалён.",
        team_composition_keyboard(
            admins,
            can_delete=True,
            can_add=True,
            on_shift_ids=on_shift_ids,
        ),
    )


# ============================================================
# Общая статистика (owner/co_owner)
# ============================================================


@router.callback_query(F.data == "adm:stats", IsAdminCommandAllowed())
async def adm_stats(callback: CallbackQuery) -> None:
    """Общая сводка по составу и текущим сменам."""
    conn = get_conn()
    if not await _is_owner_or_co_owner(conn, callback.from_user.id):
        await callback.answer("Доступ только для владельцев и совладельцев.", show_alert=True)
        return
    admins = await repo.list_admins_with_categories(conn)
    on_shift_ids = await _on_shift_admin_ids(conn)
    on_shift = [
        admin for admin in admins if int(_field(admin, "id")) in on_shift_ids
    ]
    owners = [
        admin
        for admin in admins
        if str(_field(admin, "role")) in ("owner", "co_owner")
        and _field(admin, "is_active", 1)
    ]
    lines = [
        "📊 <b>Статистика</b>",
        "",
        f"Всего админов: {len(admins)}",
        f"Владельцев: {len(owners)}",
        f"Сейчас на смене: {len(on_shift)}",
    ]
    if on_shift:
        for admin in on_shift:
            lines.append(f"• {format_display_tag(_field(admin, 'display_tag'))}")
    else:
        lines.append("Никто не на смене.")
    off = [admin for admin in admins if int(_field(admin, "id")) not in on_shift_ids]
    lines.append(f"Не на смене: {len(off)}")
    await _edit_callback(callback, "\n".join(lines), administration_panel_keyboard())


# ============================================================
# Вспомогательные
# ============================================================


def _display_user(user: Any) -> str:
    name = " ".join(
        part for part in (_field(user, "first_name"), _field(user, "last_name")) if part
    ).strip()
    username = _field(user, "username")
    return name or (f"@{username}" if username else str(_field(user, "tg_user_id")))


async def _edit_callback(
    callback: CallbackQuery,
    text: str,
    keyboard: Any | None = None,
) -> None:
    """Редактирует сообщение колбэка или отправляет новое."""
    message = callback.message
    if message is None:
        await callback.answer()
        return
    edited = False
    if hasattr(message, "edit_text"):
        try:
            await message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
            edited = True
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                edited = True
            elif hasattr(message, "answer"):
                await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
                edited = True
    if not edited and hasattr(message, "answer"):
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
    await callback.answer()