"""Панель владельца: команды управления администраторами (только ЛС, только OWNER_IDS)."""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, StateFilter
from aiogram.filters.base import Filter as BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import repositories as repo
from config import settings
from database import get_conn
from admin_keyboards import admin_panel_keyboard, admin_shift_button
from keyboards import dynamic_welcome_keyboard
from middleware import IsAdminCommandAllowed
from models import format_display_tag, is_valid_display_tag
from norm_report import run_weekly_norm_report
from states import MentionTriggerStates, OwnerPanel, OwnerStatsMenu, RestFlow
from trigger_handlers import refresh_trigger_cache
from utils import _field, parse_tg_username

logger = logging.getLogger(__name__)

router = Router(name="owner")


class RestTimeoutMiddleware:
    """Таймаут FSM реестра отдыхающих (5 минут без действий).

    Очищает состояние и уведомляет пользователя, чтобы незавершённый ввод
    не «висел» в MemoryStorage бесконечно.
    """

    async def __call__(self, handler, event, data):
        state = data.get("state")
        if state is not None:
            current = await state.get_state()
            if current and str(current).startswith("RestFlow:"):
                state_data = await state.get_data()
                now = int(time.time())
                updated = int(state_data.get("rest_updated_at") or 0)
                deadline = state_data.get("rest_deadline")
                expired = (updated and now - updated > repo.REST_FSM_TIMEOUT_SECONDS) or (
                    deadline and int(deadline) < now
                )
                if expired:
                    await state.clear()
                    text = "⏰ Время на ввод истекло. Начните заново."
                    if isinstance(event, CallbackQuery):
                        await event.answer(text, show_alert=True)
                    else:
                        await event.answer(text)
                    return None
                await state.update_data(rest_updated_at=now)
        return await handler(event, data)


router.message.middleware(RestTimeoutMiddleware())

class IsOwnerFilter(BaseFilter):
    """Панель доступна только активным owner/co_owner из БД (env — только bootstrap-сид)."""

    async def __call__(self, message: Message) -> bool:
        user = getattr(message, "from_user", None)
        if user is None:
            return False
        try:
            conn = get_conn()
        except RuntimeError:
            return False
        admin = await repo.get_admin_by_tg_id(conn, user.id)
        return bool(
            admin is not None
            and _field(admin, "role") in {"owner", "co_owner"}
            and _field(admin, "is_active", 1)
        )


def _is_valid_tag(tag: str) -> bool:
    return is_valid_display_tag(tag)


def _parse_tg_id(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _format_admin_list(rows: Any, all_category_names: Any = None) -> str:
    """Форматирует список админов для /list_admins."""
    all_names = set(all_category_names or [])
    lines: list[str] = []
    for row in rows or []:
        tg_user_id = _field(row, "tg_user_id")
        tag = _field(row, "display_tag")
        role = _field(row, "role")
        names_raw = _field(row, "category_names")
        names = [part.strip() for part in str(names_raw).split(",")] if names_raw else []
        names = [name for name in names if name]
        if _field(row, "role") in {"owner", "co_owner"} and all_names and set(names) == all_names:
            categories_label = "Все"
        elif names:
            categories_label = ", ".join(names)
        else:
            categories_label = "—"
        inactive_label = "" if _field(row, "is_active", 1) else " • выкл."
        dnd_label = (
            f" • ⏳ до {repo.format_dnd_until_hhmm(_field(row, 'dnd_until'))}"
            if repo.is_dnd_admin_row(row)
            else ""
        )
        lines.append(
            f"👤 ID: {tg_user_id} | Тег: {format_display_tag(tag)} | Роль: {role}"
            f"{inactive_label}{dnd_label} | Кат.: {categories_label}"
        )
    return "\n".join(lines)


PANEL_ROLES = {"owner", "co_owner"}
ALL_ROLES = ("admin", "co_owner", "owner")
SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,30}$")


async def _panel_admin(conn: Any, tg_user_id: int) -> Any | None:
    """Возвращает админа только если он активный owner/co_owner в БД."""
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if admin is None:
        return None
    if _field(admin, "role") not in PANEL_ROLES or not _field(admin, "is_active", 1):
        return None
    return admin


async def _require_panel_message(message: Message, state: FSMContext) -> Any | None:
    """Проверяет владельческие права для сообщения панели; при отказе чистит FSM."""
    if message.from_user is None:
        return None
    try:
        conn = get_conn()
    except RuntimeError:
        await state.clear()
        await message.answer("⛔ Access Denied")
        return None
    admin = await _panel_admin(conn, message.from_user.id)
    if admin is None:
        await state.clear()
        await message.answer("⛔ Access Denied")
    return admin


async def _is_last_panel_owner(conn: Any, admin: Any) -> bool:
    if _field(admin, "role") not in PANEL_ROLES:
        return False
    remaining = await repo.count_active_panel_owners(
        conn, exclude_admin_id=_field(admin, "id")
    )
    return remaining == 0


async def _is_last_owner(conn: Any, admin: Any) -> bool:
    if _field(admin, "role") != "owner":
        return False
    remaining = await repo.count_active_owners(conn, exclude_admin_id=_field(admin, "id"))
    return remaining == 0


async def _blocked_by_owner_protection(
    conn: Any, admin: Any, *, new_role: str | None = None, deactivate: bool = False
) -> bool:
    """Защита env-bootstrap владельцев и последнего активного владельца панели."""
    tg_user_id = _field(admin, "tg_user_id")
    if tg_user_id in settings.owner_ids and (deactivate or new_role == "admin"):
        return True
    if deactivate and await _is_last_panel_owner(conn, admin):
        return True
    if new_role is not None and new_role != "owner" and await _is_last_owner(conn, admin):
        return True
    if new_role == "admin" and await _is_last_panel_owner(conn, admin):
        return True
    return False


async def _answer_callback(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("Не удалось подтвердить owner-callback %s", callback.id, exc_info=True)


def _button(text: str, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def _main_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("🛌 Отдыхающие", "rest:list:0"))
    builder.row(_button("👥 Администрация", "owner:admins"))
    builder.row(_button("🎭 Роли и права", "owner:roles"))
    builder.row(_button("🏷 Теги", "owner:tags"))
    builder.row(_button("📂 Категории", "owner:cats"))
    builder.row(_button("🔐 Доступы к категориям", "owner:access"))
    builder.row(_button("📢 Рассылки", "broadcast:start"))
    builder.row(_button("🔔 Триггеры", "triggers:menu"))
    builder.row(_button("🛡 Модерация", "owner:moderation"))
    builder.row(_button("🛡 Безопасность", "owner:security"))
    builder.row(_button("🔄 Обновить", "owner:menu"))
    return builder.as_markup()


async def _main_keyboard_dynamic(conn: Any) -> InlineKeyboardMarkup:
    """Главная клавиатура панели; кнопка ошибок доставки — только при Z > 0."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("🛌 Отдыхающие", "rest:list:0"))
    failed = await repo.count_rest_failed(conn)
    if failed > 0:
        builder.row(_button(f"⚠️ Не доставлено ({failed})", "rest:failed:0"))
    builder.row(_button("👥 Администрация", "owner:admins"))
    builder.row(_button("⚙️ Администрация", "adm:panel"))
    builder.row(_button("🎭 Роли и права", "owner:roles"))
    builder.row(_button("🏷 Теги", "owner:tags"))
    builder.row(_button("📂 Категории", "owner:cats"))
    builder.row(_button("🔐 Доступы к категориям", "owner:access"))
    builder.row(_button("📢 Рассылки", "broadcast:start"))
    builder.row(_button("🔔 Триггеры", "triggers:menu"))
    builder.row(_button("🛡 Модерация", "owner:moderation"))
    builder.row(_button("🛡 Безопасность", "owner:security"))
    builder.row(_button("🔄 Обновить", "owner:menu"))
    return builder.as_markup()


def _back_keyboard(back_data: str = "owner:menu") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("⬅️ Назад", back_data))
    return builder.as_markup()


def _admins_keyboard(rows: Any) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for row in rows or []:
        admin_id = _field(row, "id")
        label = f"{format_display_tag(_field(row, 'display_tag'))} • {_field(row, 'role')}"
        if not _field(row, "is_active", 1):
            label += " • выкл."
        builder.row(_button(label, f"owner:admin:{admin_id}"))
    builder.row(_button("➕ Добавить администратора", "owner:add_admin"))
    builder.row(_button("⬅️ В Администрацию", "owner:admins"))
    return builder.as_markup()


def _admin_detail_keyboard(admin: Any, *, can_delete: bool = False) -> InlineKeyboardMarkup:
    admin_id = _field(admin, "id")
    active = bool(_field(admin, "is_active", 1))
    builder = InlineKeyboardBuilder()
    builder.row(_button("🎭 Роль", f"owner:admin_roles:{admin_id}"))
    builder.row(_button("🏷 Сменить тег", f"owner:tag:{admin_id}"))
    builder.row(_button("📂 Категории", f"owner:admin_cats:{admin_id}"))
    builder.row(
        _button(
            "✅ Активировать" if not active else "⏸ Деактивировать",
            f"owner:toggle_active:{admin_id}",
        )
    )
    if can_delete:
        builder.row(_button("🗑 Удалить", f"owner:delete_admin:{admin_id}"))
    builder.row(_button("⬅️ К списку", "owner:admin_list"))
    return builder.as_markup()


def _roles_keyboard(admin_id: int | None = None, *, current_role: str | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for role in ALL_ROLES:
        label = f"✓ {role}" if role == current_role else role
        data = f"owner:add_role:{role}" if admin_id is None else f"owner:set_role:{admin_id}:{role}"
        builder.row(_button(label, data))
    builder.row(_button("⬅️ Назад", "owner:menu" if admin_id is None else f"owner:admin:{admin_id}"))
    return builder.as_markup()


def _confirm_keyboard(confirm_data: str, cancel_data: str = "owner:menu") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("✅ Подтвердить", confirm_data))
    builder.row(_button("↩️ Отмена", cancel_data))
    return builder.as_markup()


def _management_categories_keyboard(categories: Any) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for category in categories or []:
        active = bool(_field(category, "is_active", 1))
        suffix = "" if active else " • выключена"
        builder.row(
            _button(
                f"{_field(category, 'name')} ({_field(category, 'slug')}){suffix}",
                f"owner:cat:{_field(category, 'id')}",
            )
        )
    builder.row(_button("➕ Добавить категорию", "owner:cat_add"))
    builder.row(_button("⬅️ В главное меню", "owner:menu"))
    return builder.as_markup()


def _admin_categories_keyboard(
    categories: Any, admin_id: int, selected_ids: Any
) -> InlineKeyboardMarkup:
    selected = set(selected_ids or [])
    builder = InlineKeyboardBuilder()
    for category in categories or []:
        category_id = _field(category, "id")
        mark = "✅" if category_id in selected else "⬜"
        builder.row(
            _button(
                f"{mark} {_field(category, 'name')} ({_field(category, 'slug')})",
                f"owner:admin_cat:{admin_id}:{category_id}",
            )
        )
    builder.row(_button("⬅️ К администратору", f"owner:admin:{admin_id}"))
    return builder.as_markup()


def _category_keyboard(category: Any) -> InlineKeyboardMarkup:
    category_id = _field(category, "id")
    active = bool(_field(category, "is_active", 1))
    builder = InlineKeyboardBuilder()
    builder.row(_button("✏️ Переименовать", f"owner:cat_rename:{category_id}"))
    builder.row(
        _button(
            "✅ Активировать" if not active else "⏸ Деактивировать",
            f"owner:cat_toggle:{category_id}",
        )
    )
    builder.row(_button("⬅️ К категориям", "owner:cats"))
    return builder.as_markup()


def _format_datetime(value: Any) -> str:
    if not value:
        return "Нет данных"
    try:
        parsed = datetime.fromisoformat(str(value).replace(" ", "T"))
    except ValueError:
        return str(value)
    return parsed.strftime("%d.%m.%Y %H:%M")


def format_admin_card(admin: Any, category_names: Any = None) -> str:
    """Единый формат карточки администратора в панели владельца."""
    names = [name for name in (category_names or []) if name]
    active = bool(_field(admin, "is_active", 1))
    inactive_count = int(_field(admin, "inactive_count", 0) or 0)
    lines = [f"◼ {format_display_tag(_field(admin, 'display_tag'))}"]
    username = _field(admin, "telegram_username")
    if username:
        lines.append(f"@{str(username).lstrip('@')}")
    lines.append(f"🟧 Роль: {_field(admin, 'role')}")
    lines.append(f"{'✅' if active else '❌'} Статус: {'Активен' if active else 'Деактивирован'}")
    lines.append(f"🟨 Добавлен: {_format_datetime(_field(admin, 'created_at'))}")
    lines.append(
        f"◼ Неактивность: {inactive_count} периодов"
        if inactive_count
        else "◼ Неактивность: Нет данных"
    )
    lines.append(f"ID: {_field(admin, 'tg_user_id')}")
    lines.append(f"На отдыхе: {'да' if _field(admin, 'is_on_vacation') else 'нет'}")
    if repo.is_dnd_admin_row(admin):
        lines.append(
            "Не беспокоить: до "
            f"{repo.format_dnd_until_hhmm(_field(admin, 'dnd_until'))}"
        )
    lines.append(f"Категории: {', '.join(names) if names else '—'}")
    return "\n".join(lines)


def _admin_detail_text(admin: Any, category_names: Any = None) -> str:
    return format_admin_card(admin, category_names)


def _category_detail_text(category: Any, assigned_tags: Any = None) -> str:
    lines = [
        f"📂 {_field(category, 'name')}",
        f"Slug: {_field(category, 'slug')}",
        f"Статус: {'активна' if _field(category, 'is_active', 1) else 'выключена'}",
        f"Системная: {'да' if _field(category, 'is_system_reserved') else 'нет'}",
    ]
    if assigned_tags is not None:
        tags = [format_display_tag(tag) for tag in assigned_tags if str(tag).strip()]
        lines.append(f"Администраторы: {', '.join(tags) if tags else '—'}")
    return "\n".join(lines)


ADMIN_ADD_USERNAME_HINT = (
    "Пожалуйста, укажите именно @username (например, @ivan_petrov). "
    "Числовой ID и обычные имена не принимаются."
)


def _admin_add_prompt() -> str:
    return "\n".join(
        [
            "✏️ ДОБАВЛЕНИЕ АДМИНИСТРАТОРА",
            "",
            "Введите @username нового администратора.",
            "Пример: @ivan_petrov",
            "(ID подставится автоматически)",
            "",
            "/cancel — отмена",
        ]
    )


def _admin_add_not_found(username: str) -> str:
    return "\n".join(
        [
            f"❌ Пользователь @{username} не найден в базе.",
            "",
            "Бот не знает его ID.",
            "",
            "Попросите этого человека написать любое сообщение в админ-группе,",
            "чтобы бот его запомнил. После этого повторите добавление.",
            "",
            "Попробуйте другой @username или /cancel.",
        ]
    )


async def _respond_panel_or_reply(
    message: Message,
    state: FSMContext,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
) -> None:
    """Обновляет сообщение панели, если оно известно, иначе отправляет ответ."""
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    panel_id = data.get("panel_message_id")
    bot = getattr(message, "bot", None)
    if chat_id and panel_id and bot is not None:
        try:
            await bot.edit_message_text(
                chat_id=int(chat_id),
                message_id=int(panel_id),
                text=text,
                reply_markup=keyboard,
            )
            return
        except Exception:
            logger.warning("Не удалось обновить панель добавления админа", exc_info=True)
    await message.answer(text, reply_markup=keyboard)


@router.message(Command("add_admin"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_add_admin(message: Message) -> None:
    """``/add_admin @username`` — добавляет администратора (по умолчанию в universal)."""
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer(
            "Использование: /add_admin @username\n\n" + ADMIN_ADD_USERNAME_HINT
        )
        return
    username = parse_tg_username(parts[1])
    if username is None:
        await message.answer(f"Ошибка: {ADMIN_ADD_USERNAME_HINT}")
        return

    _, error = await repo.create_admin_by_username(get_conn(), username)
    if error == "not_found":
        await message.answer(_admin_add_not_found(username))
        return
    if error == "duplicate":
        user = await repo.get_user_by_telegram_username(get_conn(), username)
        existing = (
            await repo.get_admin_by_tg_id(
                get_conn(), int(_field(user, "tg_user_id"))
            )
            if user is not None
            else None
        )
        label = (
            format_display_tag(_field(existing, "display_tag"))
            if existing is not None
            else "этот пользователь"
        )
        await message.answer(f"@{username} уже администратор ({label}).")
        return
    if error is not None:
        await message.answer(f"Ошибка: {ADMIN_ADD_USERNAME_HINT}")
        return
    await message.answer(f"✅ @{username} успешно добавлен как администратор.")


@router.message(Command("set_cats"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_set_cats(message: Message) -> None:
    """/set_cats <tg_id> <slug1>,<slug2> — заменяет категории админа."""
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) != 3:
        await message.answer("Использование: /set_cats <tg_id> <slug1>,<slug2>")
        return
    tg_user_id = _parse_tg_id(parts[1])
    if tg_user_id is None:
        await message.answer("Ошибка: tg_id должен быть числом.")
        return

    slugs: list[str] = []
    for slug in parts[2].replace(" ", "").split(","):
        if slug and slug not in slugs:
            slugs.append(slug)
    if not slugs:
        await message.answer("Использование: /set_cats <tg_id> <slug1>,<slug2>")
        return

    conn = get_conn()
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if admin is None:
        await message.answer(f"Админ с ID {tg_user_id} не найден.")
        return

    category_ids: list[int] = []
    unknown: list[str] = []
    for slug in slugs:
        category = await repo.get_category_by_slug(conn, slug)
        if category is None:
            unknown.append(slug)
        else:
            category_ids.append(_field(category, "id"))
    if unknown:
        await message.answer(f"Неизвестные категории: {', '.join(unknown)}")
        return

    await repo.set_admin_categories(conn, _field(admin, "id"), category_ids)
    await message.answer(f"✅ Категории обновлены для {format_display_tag(_field(admin, 'display_tag'))}.")


@router.message(Command("list_admins"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_list_admins(message: Message) -> None:
    """/list_admins — список админов с категориями."""
    conn = get_conn()
    rows = await repo.list_admins_with_categories(conn)
    if not rows:
        await message.answer("Админов пока нет.")
        return
    all_names = {_field(row, "name") for row in await repo.list_categories(conn)}
    await message.answer(_format_admin_list(rows, all_names))


@router.message(Command("del_admin"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_del_admin(message: Message) -> None:
    """/del_admin <tg_id> — удаляет админа (владельцев из OWNER_IDS удалить нельзя)."""
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer("Использование: /del_admin <tg_id>")
        return
    tg_user_id = _parse_tg_id(parts[1])
    if tg_user_id is None:
        await message.answer("Ошибка: tg_id должен быть числом.")
        return
    if tg_user_id in settings.owner_ids:
        await message.answer("Нельзя удалить владельца из OWNER_IDS: он будет создан при старте.")
        return

    conn = get_conn()
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if admin is None:
        await message.answer(f"Админ с ID {tg_user_id} не найден.")
        return
    if not _field(admin, "is_active", 1):
        await message.answer("Админ уже деактивирован.")
        return
    if await _blocked_by_owner_protection(conn, admin, deactivate=True):
        await message.answer("Нельзя деактивировать последнего владельца панели.")
        return
    await repo.set_admin_active(conn, _field(admin, "id"), False)
    await message.answer("🗑 Админ деактивирован.")


async def _edit_callback(
    callback: CallbackQuery,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
    *,
    answer_text: str | None = None,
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
        await _answer_callback(callback, answer_text)


async def _render_main(callback: CallbackQuery) -> None:
    conn = get_conn()
    await _edit_callback(
        callback,
        await _owner_main_text(conn),
        await _main_keyboard_dynamic(conn),
    )


async def _render_admins(callback: CallbackQuery, conn: Any) -> None:
    rows = await repo.list_admins_with_categories(conn)
    if not rows:
        await _edit_callback(callback, "Админов пока нет.", _admins_keyboard(rows))
        return
    all_names = {_field(row, "name") for row in await repo.list_categories(conn, include_inactive=True)}
    await _edit_callback(
        callback,
        _format_admin_list(rows, all_names),
        _admins_keyboard(rows),
    )


async def _admin_category_names(conn: Any, admin_id: int) -> list[str]:
    selected = set(await repo.get_admin_category_ids(conn, admin_id))
    categories = await repo.list_categories(conn, include_inactive=True)
    return [
        str(_field(category, "name"))
        for category in categories
        if _field(category, "id") in selected
    ]


async def _render_admin_detail(callback: CallbackQuery, conn: Any, admin_id: int) -> None:
    admin = await repo.get_admin_by_id(conn, admin_id)
    if admin is None:
        await _edit_callback(callback, "Администратор не найден.", _back_keyboard("owner:admin_list"))
        return
    names = await _admin_category_names(conn, admin_id)
    references = await repo.count_admin_references(conn, admin_id)
    await _edit_callback(
        callback,
        _admin_detail_text(admin, names),
        _admin_detail_keyboard(admin, can_delete=references == 0),
    )


async def _render_admin_categories(callback: CallbackQuery, conn: Any, admin_id: int) -> None:
    admin = await repo.get_admin_by_id(conn, admin_id)
    if admin is None:
        await _edit_callback(callback, "Администратор не найден.", _back_keyboard("owner:admin_list"))
        return
    selected = await repo.get_admin_category_ids(conn, admin_id)
    categories = await repo.list_categories(conn)
    await _edit_callback(
        callback,
        f"Категории для {format_display_tag(_field(admin, 'display_tag'))}:\nНажимайте, чтобы включить или выключить.",
        _admin_categories_keyboard(categories, admin_id, selected),
    )


async def _render_categories(callback: CallbackQuery, conn: Any) -> None:
    categories = await repo.list_categories(conn, include_inactive=True)
    if not categories:
        text = "Категорий пока нет."
    else:
        lines = []
        for category in categories:
            status = "активна" if _field(category, "is_active", 1) else "выключена"
            lines.append(f"• {_field(category, 'name')} ({_field(category, 'slug')}) — {status}")
        text = "📂 Категории:\n" + "\n".join(lines)
    await _edit_callback(callback, text, _management_categories_keyboard(categories))


async def _render_category_detail(callback: CallbackQuery, conn: Any, category_id: int) -> None:
    category = await repo.get_category_by_id(conn, category_id)
    if category is None:
        await _edit_callback(callback, "Категория не найдена.", _back_keyboard("owner:cats"))
        return
    assigned = await repo.get_admins_by_category(conn, category_id)
    assigned_tags = [_field(admin, "display_tag") for admin in assigned]
    await _edit_callback(
        callback,
        _category_detail_text(category, assigned_tags),
        _category_keyboard(category),
    )


async def _render_security(callback: CallbackQuery, conn: Any) -> None:
    panel_count = await repo.count_active_panel_owners(conn)
    owner_count = await repo.count_active_owners(conn)
    text = (
        "🔒 Безопасность панели\n\n"
        "Доступ: только активные owner и co_owner из БД.\n"
        f"Активных owner: {owner_count}\n"
        f"Активных owner/co_owner: {panel_count}\n"
        f"Env-bootstrap OWNER_IDS задан: {'да' if settings.owner_ids else 'нет'}\n\n"
        "Последнего владельца панели понизить или деактивировать нельзя. "
        "Опасные действия требуют подтверждения и проверяются при каждом callback."
    )
    await _edit_callback(callback, text, _back_keyboard("owner:menu"))


async def _render_moderation(callback: CallbackQuery, conn: Any) -> None:
    """Раздел «🛡 Модерация»: активные варны, муты и баны со снятием кнопками."""
    from moderation_handlers import format_moderation_datetime

    warnings = await repo.list_all_active_warnings(conn)
    mutes = await repo.list_all_active_mutes(conn)
    banned = await repo.list_banned_users(conn)
    lines = ["🛡 Модерация", ""]
    builder = InlineKeyboardBuilder()

    lines.append(f"⚠️ Предупреждения ({len(warnings)}):")
    if warnings:
        for warning in warnings[:15]:
            lines.append(
                f"• {format_display_tag(_field(warning, 'target_tag'))}: "
                f"{_field(warning, 'reason') or '—'} "
                f"(до {format_moderation_datetime(_field(warning, 'expires_at'))}, "
                f"выдал {format_display_tag(_field(warning, 'issuer_tag'))})"
            )
            builder.row(
                _button(
                    f"Снять варн №{_field(warning, 'id')} {format_display_tag(_field(warning, 'target_tag'))}",
                    f"owner:mod_unwarn:{_field(warning, 'id')}",
                )
            )
    else:
        lines.append("• нет активных")
    lines.append("")

    lines.append(f"🔇 Муты ({len(mutes)}):")
    if mutes:
        for mute in mutes[:15]:
            lines.append(
                f"• {format_display_tag(_field(mute, 'target_tag'))}: "
                f"{_field(mute, 'reason') or '—'} "
                f"(до {format_moderation_datetime(_field(mute, 'ends_at'))})"
            )
            builder.row(
                _button(
                    f"Снять мут {format_display_tag(_field(mute, 'target_tag'))}",
                    f"owner:mod_unmute:{_field(mute, 'admin_id')}",
                )
            )
    else:
        lines.append("• нет активных")
    lines.append("")

    lines.append(f"🚫 Баны пользователей ({len(banned)}):")
    if banned:
        for user in banned[:15]:
            lines.append(
                f"• tg_id {_field(user, 'tg_user_id')}: "
                f"{_field(user, 'ban_reason') or '—'} "
                f"(до {format_moderation_datetime(_field(user, 'ban_expires_at'))})"
            )
            builder.row(
                _button(
                    f"Разбанить {_field(user, 'tg_user_id')}",
                    f"owner:mod_unban:{_field(user, 'tg_user_id')}",
                )
            )
    else:
        lines.append("• нет активных")

    builder.row(_button("⬅️ В главное меню", "owner:menu"))
    await _edit_callback(callback, "\n".join(lines), builder.as_markup())


STATS_PERIOD_LABELS = {
    "day": "День",
    "week": "Неделя",
    "month": "Месяц",
    "all_time": "Весь период",
}


async def _render_administration(callback: CallbackQuery) -> None:
    builder = InlineKeyboardBuilder()
    builder.row(_button("📋 Список администраторов", "owner:admin_list"))
    builder.row(_button("📊 Статистика команды", "dash:team:0"))
    builder.row(_button("⬅️ В главное меню", "owner:menu"))
    await _edit_callback(callback, "◼ 👥 Администрация\nВыберите действие:", builder.as_markup())


async def _render_stats_menu(callback: CallbackQuery, conn: Any, period: str = "all_time") -> None:
    if period not in STATS_PERIOD_LABELS:
        period = "all_time"
    summary = await repo.get_all_admins_summary(conn, period)
    total_actions = sum(int(item["actions_count"]) for item in summary)
    total_messages = sum(int(item["messages_count"]) for item in summary)
    total_taken = sum(int(item["tickets_taken"]) for item in summary)
    lines = [
        "◼ 📊 Статистика администрации",
        f"Период: {STATS_PERIOD_LABELS[period]}",
        f"🟨 Действий всего: {total_actions}",
        f"🟧 Сообщений всего: {total_messages}",
        f"Тикетов взято всего: {total_taken}",
        "",
    ]
    if summary:
        for item in summary:
            lines.append(
                f"• {format_display_tag(item['display_tag'])}: действий {item['actions_count']}, "
                f"сообщений {item['messages_count']}, тикетов {item['tickets_taken']}"
            )
    else:
        lines.append("Активных администраторов пока нет.")

    builder = InlineKeyboardBuilder()
    builder.row(
        *[
            _button(
                f"✓ {label}" if value == period else label,
                f"owner:stats_period:{value}",
            )
            for value, label in STATS_PERIOD_LABELS.items()
        ]
    )
    for item in summary:
        builder.row(
            _button(
                f"{format_display_tag(item['display_tag'])} • действий {item['actions_count']}",
                f"owner:stats_admin:{item['admin_id']}:{period}",
            )
        )
    builder.row(_button("⬅️ В Администрацию", "owner:admins"))
    await _edit_callback(callback, "\n".join(lines), builder.as_markup())


async def _render_admin_stats(
    callback: CallbackQuery, conn: Any, admin_id: int, period: str = "all_time"
) -> None:
    if period not in STATS_PERIOD_LABELS:
        period = "all_time"
    admin = await repo.get_admin_by_id(conn, admin_id)
    if admin is None:
        await _edit_callback(callback, "Администратор не найден.", _back_keyboard("owner:admin_list"))
        return
    stats = await repo.get_admin_stats(conn, admin_id, period)
    chart = await repo.get_chart_data(conn, admin_id, "actions_count", period)
    text = (
        f"◼ Статистика {format_display_tag(_field(admin, 'display_tag'))}\n"
        f"Период: {STATS_PERIOD_LABELS[period]}\n"
        f"🟧 Сообщений: {stats['messages_count']}\n"
        f"🟨 Действий: {stats['actions_count']}\n"
        f"Тикетов взято: {stats['tickets_taken']}\n"
        f"Точек графика: {len(chart['labels'])}"
    )
    builder = InlineKeyboardBuilder()
    builder.row(
        *[
            _button(
                f"✓ {label}" if value == period else label,
                f"owner:stats_admin:{admin_id}:{value}",
            )
            for value, label in STATS_PERIOD_LABELS.items()
        ]
    )
    builder.row(_button("📊 Статистика администрации", f"owner:stats_period:{period}"))
    builder.row(_button("⬅️ К администратору", f"owner:admin:{admin_id}"))
    await _edit_callback(callback, text, builder.as_markup())


OWNER_STATS_PERIOD_LABELS = {
    "week": "📅 Неделя",
    "month": "🗓️ Месяц",
    "all_time": "♾️ Все время",
}
OWNER_STATS_PERIOD_WORDS = {
    "week": "неделю",
    "month": "месяц",
    "all_time": "всё время",
}
OWNER_STATS_CALLBACK_PREFIX = "owner_stats_period:"
OWNER_STATS_TOP_LIMIT = 3


def _format_owner_handle(tag: object) -> str:
    """Форматирует тег админа как @handle без ведущих '#' или '@'."""
    value = str(tag or "").strip()
    value = value.lstrip("#").lstrip("@")
    return f"@{value}" if value else "@"


def _sum_owner_stat(summary: list[dict[str, Any]], key: str) -> int:
    return sum(int(item.get(key) or 0) for item in summary)


def _top_owner_stats(summary: list[dict[str, Any]], limit: int = 3) -> list[dict[str, Any]]:
    """Топ по сообщениям; действия — tie-breaker, id — стабильный порядок."""
    return sorted(
        summary,
        key=lambda item: (
            int(item.get("messages_count") or 0),
            int(item.get("actions_count") or 0),
            int(item.get("admin_id") or 0),
        ),
        reverse=True,
    )[:limit]


def format_owner_stats_report(summary: list[dict[str, Any]], period: str) -> str:
    """Собирает текст сводки из уже посчитанной сводки репозитория."""
    if period not in OWNER_STATS_PERIOD_LABELS:
        period = "all_time"
    total_messages = _sum_owner_stat(summary, "messages_count")
    total_taken = _sum_owner_stat(summary, "tickets_taken")
    total_closed = _sum_owner_stat(summary, "tickets_closed")
    avg_values = [
        float(item["avg_first_response"])
        for item in summary
        if item.get("avg_first_response") is not None
    ]
    avg_text = f"{sum(avg_values) / len(avg_values):.1f} мин" if avg_values else "—"
    top = _top_owner_stats(summary, OWNER_STATS_TOP_LIMIT)
    top_text = ", ".join(
        f"{_format_owner_handle(item.get('display_tag'))} "
        f"({int(item.get('messages_count') or 0)})"
        for item in top
    ) or "—"
    lines = [
        f"📊 Статистика команды за {OWNER_STATS_PERIOD_WORDS.get(period, period)}",
        f"👥 Активных админов: {len(summary)}",
        f"📨 Всего сообщений: {total_messages}",
        f"🎫 Взято тикетов: {total_taken}",
        f"🎫 Закрыто тикетов: {total_closed}",
        # Среднее из средних по админам; для пустой выборки — «—».
        f"⏱️ Ср. время ответа: {avg_text}",
        f"🔝 Топ-3: {top_text}",
    ]
    return "\n".join(lines)


TEAM_STATS_REDIRECT = (
    "📊 Статистика команды\n\n"
    "Канонический экран: /panel → 📊 Статистика команды.\n"
    "Откройте /panel и нажмите кнопку."
)


def _team_stats_redirect_keyboard(back_data: str = "owner:admins") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("⬅️ В Администрацию", back_data))
    return builder.as_markup()


async def _render_team_stats_redirect(callback: CallbackQuery) -> None:
    await _edit_callback(
        callback,
        TEAM_STATS_REDIRECT,
        _team_stats_redirect_keyboard(),
    )


async def _send_team_stats_redirect(message: Message) -> None:
    await message.answer(
        TEAM_STATS_REDIRECT,
        reply_markup=_team_stats_redirect_keyboard(),
    )


def _owner_stats_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        *[
            _button(label, f"{OWNER_STATS_CALLBACK_PREFIX}{value}")
            for value, label in OWNER_STATS_PERIOD_LABELS.items()
        ]
    )
    builder.row(_button("⬅️ В Администрацию", "owner:admins"))
    return builder.as_markup()


async def _render_owner_stats_menu(message: Message) -> None:
    await message.answer(
        "📊 Статистика команды\nВыберите период:",
        reply_markup=_owner_stats_keyboard(),
    )


async def _render_owner_stats_report(
    callback: CallbackQuery, conn: Any, period: str
) -> None:
    if period not in OWNER_STATS_PERIOD_LABELS:
        period = "all_time"
    # Единственный источник данных: существующий метод за выбранный период.
    summary = await repo.get_all_admins_summary(conn, period)
    await _edit_callback(
        callback,
        format_owner_stats_report(summary, period),
        _owner_stats_keyboard(),
    )


@router.message(Command("owner_stats"), IsOwnerFilter())
async def cmd_owner_stats(message: Message, state: FSMContext | None = None) -> None:
    """📊 /owner_stats — перенаправление на канонический экран команды."""
    if state is not None:
        await state.clear()
    await _send_team_stats_redirect(message)


@router.message(Command("team_norm"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter())
async def cmd_team_norm(message: Message, bot: Bot) -> None:
    """📊 /team_norm — ручной вызов отчёта по недельной норме (всем owner/co-owner)."""
    try:
        conn = get_conn()
    except RuntimeError:
        await message.answer("⛔ База данных не инициализирована.")
        return
    sent = await run_weekly_norm_report(bot, conn=conn, force=True)
    if not sent:
        await message.answer(
            "Не удалось отправить отчёт: нет активных владельцев/совладельцев."
        )


@router.callback_query(F.data.startswith(OWNER_STATS_CALLBACK_PREFIX), IsOwnerFilter())
async def owner_stats_period_callback(
    callback: CallbackQuery, state: FSMContext | None = None
) -> None:
    if state is not None:
        await state.clear()
    if callback.from_user is None or callback.data is None:
        return
    period = callback.data.removeprefix(OWNER_STATS_CALLBACK_PREFIX)
    if period not in OWNER_STATS_PERIOD_LABELS:
        await _answer_callback(callback, "Неизвестный период.", show_alert=True)
        return
    try:
        conn = get_conn()
    except RuntimeError:
        await _answer_callback(callback, "⛔ База данных недоступна", show_alert=True)
        return
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _answer_callback(callback, "Уже обрабатывается…")
        return
    await _render_team_stats_redirect(callback)


async def _bind_default_categories(conn: Any, admin: Any, role: str) -> None:
    admin_id = _field(admin, "id")
    if role in PANEL_ROLES:
        categories = await repo.list_categories(conn, include_inactive=True)
        await repo.insert_admin_categories(
            conn, admin_id, [_field(category, "id") for category in categories]
        )
        return
    universal = await repo.get_category_by_slug(conn, "universal")
    if universal is not None:
        await repo.insert_admin_categories(conn, admin_id, [_field(universal, "id")])


async def _create_pending_admin(
    conn: Any, state: FSMContext, role: str
) -> tuple[bool, str, Any | None]:
    data = await state.get_data()
    tg_user_id = data.get("pending_admin_tg_id")
    tag = data.get("pending_admin_tag")
    if not isinstance(tg_user_id, int) or not isinstance(tag, str):
        return False, "Нет данных для создания администратора. Начните добавление заново.", None
    if await repo.get_admin_by_tg_id(conn, tg_user_id) is not None:
        return False, f"Админ с ID {tg_user_id} уже есть в базе.", None
    if await repo.get_admin_by_display_tag(conn, tag) is not None:
        return False, f"Тег {format_display_tag(tag)} уже занят.", None
    try:
        admin = await repo.create_admin(conn, tg_user_id=tg_user_id, display_tag=tag, role=role)
    except sqlite3.IntegrityError:
        await conn.rollback()
        return False, "Не удалось добавить админа: tg_id или тег уже существует.", None
    await _bind_default_categories(conn, admin, role)
    return True, f"✅ Админ {format_display_tag(tag)} (ID: {tg_user_id}) добавлен с ролью {role}.", admin


async def _apply_role_change(conn: Any, admin: Any, new_role: str) -> tuple[bool, str, Any]:
    admin_id = _field(admin, "id")
    if await _blocked_by_owner_protection(conn, admin, new_role=new_role):
        return False, "Нельзя выполнить действие: это последний владелец панели или env-владелец.", admin
    updated = await repo.update_admin_role(conn, admin_id, new_role)
    if updated is None:
        return False, "Администратор не найден.", admin
    if new_role in PANEL_ROLES and not await repo.get_admin_category_ids(conn, admin_id):
        await _bind_default_categories(conn, updated, new_role)
    return True, f"Роль для {format_display_tag(_field(updated, 'display_tag'))} изменена на {new_role}.", updated


def _part_int(parts: list[str], index: int) -> int | None:
    if index >= len(parts):
        return None
    try:
        return int(parts[index])
    except ValueError:
        return None


@router.callback_query(F.data.startswith("owner:"), IsOwnerFilter())
async def owner_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Единая точка inline-панели: права проверяются на каждый callback."""
    if callback.from_user is None or callback.data is None:
        return
    try:
        conn = get_conn()
    except RuntimeError:
        await _answer_callback(callback, "⛔ Access Denied", show_alert=True)
        return

    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _answer_callback(callback, "Уже обрабатывается…")
        return

    panel_admin = await _panel_admin(conn, callback.from_user.id)
    if panel_admin is None:
        await _answer_callback(callback, "⛔ Access Denied", show_alert=True)
        return

    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action not in {"add_role", "confirm"}:
        await state.clear()
    try:
        if action == "menu":
            await state.clear()
            await _render_main(callback)
        elif action == "admins":
            await _render_administration(callback)
        elif action == "admin_list":
            await _render_admins(callback, conn)
        elif action == "add_admin":
            await state.set_data({})
            if callback.message is not None:
                await state.update_data(
                    panel_chat_id=int(callback.message.chat.id),
                    panel_message_id=int(callback.message.message_id),
                )
            await state.set_state(OwnerPanel.waiting_admin_username)
            await _edit_callback(
                callback,
                _admin_add_prompt(),
                _back_keyboard("owner:admin_list"),
            )
        elif action == "add_role":
            role = parts[2] if len(parts) > 2 else ""
            if role not in ALL_ROLES:
                await _answer_callback(callback, "Неизвестная роль.", show_alert=True)
                return
            data = await state.get_data()
            if role == "owner":
                await state.update_data(pending_role=role)
                await _edit_callback(
                    callback,
                    f"Создать владельца {format_display_tag(data.get('pending_admin_tag'))} с ролью owner?",
                    _confirm_keyboard("owner:confirm:add_owner:0", "owner:admins"),
                )
                return
            ok, message_text, _admin = await _create_pending_admin(conn, state, role)
            if not ok:
                await _edit_callback(callback, message_text, _back_keyboard("owner:admin_list"))
                return
            await state.clear()
            await _render_admins(callback, conn)
            await _answer_callback(callback, message_text)
        elif action == "roles":
            rows = await repo.list_admins_with_categories(conn)
            counts = {"owner": 0, "co_owner": 0, "admin": 0}
            for row in rows:
                role = str(_field(row, "role"))
                if role in counts and _field(row, "is_active", 1):
                    counts[role] += 1
            text = (
                "🎭 Роли и права\n\n"
                f"owner: {counts['owner']}\n"
                f"co_owner: {counts['co_owner']}\n"
                f"admin: {counts['admin']}\n\n"
                "Панель владельца доступна только активным owner и co_owner. "
                "Обычный администратор панель открыть не может."
            )
            builder = InlineKeyboardBuilder()
            builder.row(_button("👥 Администрация", "owner:admins"))
            builder.row(_button("⬅️ В главное меню", "owner:menu"))
            await _edit_callback(callback, text, builder.as_markup())
        elif action == "access":
            rows = await repo.list_admins_with_categories(conn)
            if not rows:
                await _edit_callback(callback, "Администраторов пока нет.", _back_keyboard("owner:menu"))
                return
            builder = InlineKeyboardBuilder()
            for row in rows:
                label = f"{format_display_tag(_field(row, 'display_tag'))} • {_field(row, 'role')}"
                if not _field(row, "is_active", 1):
                    label += " • выкл."
                builder.row(_button(label, f"owner:admin_cats:{_field(row, 'id')}"))
            builder.row(_button("⬅️ В главное меню", "owner:menu"))
            await _edit_callback(
                callback,
                "Доступы к категориям:\nВыберите администратора, чтобы включить или выключить категории.",
                builder.as_markup(),
            )
        elif action == "stats_admin" or action == "stats_admin_period":
            admin_id = _part_int(parts, 2)
            period = parts[3] if len(parts) > 3 and parts[3] in STATS_PERIOD_LABELS else "all_time"
            if admin_id is None:
                await _answer_callback(callback, "Некорректный ID.", show_alert=True)
                return
            await state.set_state(OwnerStatsMenu.menu)
            await state.update_data(stats_period=period)
            await _render_admin_stats(callback, conn, admin_id, period)
        elif action == "stats" or action == "stats_period":
            await _render_team_stats_redirect(callback)
        elif action == "admin":
            admin_id = _part_int(parts, 2)
            if admin_id is None:
                await _answer_callback(callback, "Некорректный ID.", show_alert=True)
                return
            await _render_admin_detail(callback, conn, admin_id)
        elif action == "admin_roles":
            admin_id = _part_int(parts, 2)
            admin = await repo.get_admin_by_id(conn, admin_id) if admin_id is not None else None
            if admin is None:
                await _edit_callback(callback, "Администратор не найден.", _back_keyboard("owner:admin_list"))
                return
            await _edit_callback(
                callback,
                f"Роль для {format_display_tag(_field(admin, 'display_tag'))} (сейчас {_field(admin, 'role')}):",
                _roles_keyboard(admin_id, current_role=str(_field(admin, "role"))),
            )
        elif action == "set_role":
            admin_id = _part_int(parts, 2)
            new_role = parts[3] if len(parts) > 3 else ""
            admin = await repo.get_admin_by_id(conn, admin_id) if admin_id is not None else None
            if admin is None or new_role not in ALL_ROLES:
                await _answer_callback(callback, "Не удалось изменить роль.", show_alert=True)
                return
            if _field(admin, "role") == new_role:
                await _answer_callback(callback, "Роль уже установлена.")
                return
            if await _blocked_by_owner_protection(conn, admin, new_role=new_role):
                await _answer_callback(
                    callback,
                    "Нельзя выполнить действие: это последний владелец панели или env-владелец.",
                    show_alert=True,
                )
                await _render_admin_detail(callback, conn, admin_id)
                return
            await _edit_callback(
                callback,
                f"Подтвердить смену роли {format_display_tag(_field(admin, 'display_tag'))} на {new_role}?",
                _confirm_keyboard(
                    f"owner:confirm:set_role:{admin_id}:{new_role}",
                    f"owner:admin:{admin_id}",
                ),
            )
        elif action == "toggle_active":
            admin_id = _part_int(parts, 2)
            admin = await repo.get_admin_by_id(conn, admin_id) if admin_id is not None else None
            if admin is None:
                await _answer_callback(callback, "Администратор не найден.", show_alert=True)
                return
            if not _field(admin, "is_active", 1):
                await repo.set_admin_active(conn, admin_id, True)
                await _render_admin_detail(callback, conn, admin_id)
                await _answer_callback(callback, "Администратор активирован.")
                return
            if await _blocked_by_owner_protection(conn, admin, deactivate=True):
                await _answer_callback(
                    callback,
                    "Нельзя деактивировать последнего владельца панели.",
                    show_alert=True,
                )
                await _render_admin_detail(callback, conn, admin_id)
                return
            await _edit_callback(
                callback,
                f"Деактивировать администратора {format_display_tag(_field(admin, 'display_tag'))}?",
                _confirm_keyboard(
                    f"owner:confirm:deactivate_admin:{admin_id}",
                    f"owner:admin:{admin_id}",
                ),
            )
        elif action == "delete_admin":
            admin_id = _part_int(parts, 2)
            admin = await repo.get_admin_by_id(conn, admin_id) if admin_id is not None else None
            if admin is None:
                await _answer_callback(callback, "Администратор не найден.", show_alert=True)
                return
            if await _blocked_by_owner_protection(conn, admin, deactivate=True):
                await _answer_callback(callback, "Нельзя удалить последнего владельца панели.", show_alert=True)
                await _render_admin_detail(callback, conn, admin_id)
                return
            references = await repo.count_admin_references(conn, admin_id)
            if references > 0:
                await _answer_callback(
                    callback,
                    "Нельзя физически удалить: есть история тикетов/сообщений. Используйте деактивацию.",
                    show_alert=True,
                )
                await _render_admin_detail(callback, conn, admin_id)
                return
            await _edit_callback(
                callback,
                f"Физически удалить администратора {format_display_tag(_field(admin, 'display_tag'))}? Истории у него нет.",
                _confirm_keyboard(
                    f"owner:confirm:delete_admin:{admin_id}",
                    f"owner:admin:{admin_id}",
                ),
            )
        elif action == "tag":
            admin_id = _part_int(parts, 2)
            admin = await repo.get_admin_by_id(conn, admin_id) if admin_id is not None else None
            if admin is None:
                await _edit_callback(callback, "Администратор не найден.", _back_keyboard("owner:tags"))
                return
            await state.set_data({"target_admin_id": admin_id})
            await state.set_state(OwnerPanel.waiting_new_tag)
            await _edit_callback(
                callback,
                f"Введите новый тег для {format_display_tag(_field(admin, 'display_tag'))}:",
                _back_keyboard(f"owner:admin:{admin_id}"),
            )
        elif action == "tags":
            rows = await repo.list_admins_with_categories(conn)
            builder = InlineKeyboardBuilder()
            for row in rows:
                builder.row(
                    _button(
                        f"🏷 {format_display_tag(_field(row, 'display_tag'))} • {_field(row, 'role')}",
                        f"owner:tag:{_field(row, 'id')}",
                    )
                )
            builder.row(_button("⬅️ В главное меню", "owner:menu"))
            text = _format_admin_list(rows) if rows else "Админов пока нет."
            await _edit_callback(callback, f"Управление тегами:\n{text}", builder.as_markup())
        elif action == "admin_cats":
            admin_id = _part_int(parts, 2)
            if admin_id is None:
                await _answer_callback(callback, "Некорректный ID.", show_alert=True)
                return
            await _render_admin_categories(callback, conn, admin_id)
        elif action == "admin_cat":
            admin_id = _part_int(parts, 2)
            category_id = _part_int(parts, 3)
            if admin_id is None or category_id is None:
                await _answer_callback(callback, "Некорректные данные.", show_alert=True)
                return
            selected = await repo.get_admin_category_ids(conn, admin_id)
            if category_id in selected:
                await repo.remove_admin_category(conn, admin_id, category_id)
            else:
                await repo.add_admin_category(conn, admin_id, category_id)
            await _render_admin_categories(callback, conn, admin_id)
        elif action == "cats":
            await _render_categories(callback, conn)
        elif action == "cat_add":
            await state.set_data({})
            await state.set_state(OwnerPanel.waiting_category_name)
            await _edit_callback(
                callback,
                "Введите название новой категории:",
                _back_keyboard("owner:cats"),
            )
        elif action == "cat":
            category_id = _part_int(parts, 2)
            if category_id is None:
                await _answer_callback(callback, "Некорректный ID.", show_alert=True)
                return
            await _render_category_detail(callback, conn, category_id)
        elif action == "cat_rename":
            category_id = _part_int(parts, 2)
            category = await repo.get_category_by_id(conn, category_id) if category_id is not None else None
            if category is None:
                await _edit_callback(callback, "Категория не найдена.", _back_keyboard("owner:cats"))
                return
            await state.set_data({"category_id": category_id})
            await state.set_state(OwnerPanel.waiting_category_rename)
            await _edit_callback(
                callback,
                f"Введите новое название для {_field(category, 'name')}:",
                _back_keyboard(f"owner:cat:{category_id}"),
            )
        elif action == "cat_toggle":
            category_id = _part_int(parts, 2)
            category = await repo.get_category_by_id(conn, category_id) if category_id is not None else None
            if category is None:
                await _answer_callback(callback, "Категория не найдена.", show_alert=True)
                return
            if not _field(category, "is_active", 1):
                await repo.set_category_active(conn, category_id, True)
                await _render_category_detail(callback, conn, category_id)
                await _answer_callback(callback, "Категория активирована.")
                return
            await _edit_callback(
                callback,
                f"Деактивировать категорию {_field(category, 'name')}? История тикетов сохранится.",
                _confirm_keyboard(
                    f"owner:confirm:deactivate_category:{category_id}",
                    f"owner:cat:{category_id}",
                ),
            )
        elif action == "moderation":
            await _render_moderation(callback, conn)
        elif action == "mod_unwarn":
            warning_id = _part_int(parts, 2)
            if warning_id is None or not await repo.clear_admin_warning(conn, warning_id):
                await _answer_callback(callback, "Предупреждение не найдено.", show_alert=True)
                return
            await repo.log_moderation_action(
                conn,
                actor_admin_id=int(_field(panel_admin, "id")),
                action="unwarn",
                target_type="admin",
                reason=f"warning_id={warning_id}",
            )
            await _render_moderation(callback, conn)
            await _answer_callback(callback, "Предупреждение снято.")
        elif action == "mod_unmute":
            admin_id = _part_int(parts, 2)
            if admin_id is None:
                await _answer_callback(callback, "Некорректный ID.", show_alert=True)
                return
            await repo.end_admin_mutes(conn, admin_id)
            await repo.log_moderation_action(
                conn,
                actor_admin_id=int(_field(panel_admin, "id")),
                action="unmute",
                target_type="admin",
                target_admin_id=admin_id,
                reason="panel",
            )
            await _render_moderation(callback, conn)
            await _answer_callback(callback, "Мут снят.")
        elif action == "mod_unban":
            tg_user_id = _part_int(parts, 2)
            if tg_user_id is None:
                await _answer_callback(callback, "Некорректный ID.", show_alert=True)
                return
            await repo.clear_user_ban(conn, tg_user_id)
            await repo.log_moderation_action(
                conn,
                actor_admin_id=int(_field(panel_admin, "id")),
                action="unban_user",
                target_type="user",
                target_tg_user_id=tg_user_id,
                reason="panel",
            )
            await _render_moderation(callback, conn)
            await _answer_callback(callback, "Бан снят.")
        elif action == "security":
            await _render_security(callback, conn)
        elif action == "cancel":
            await state.clear()
            await _render_main(callback)
        elif action == "confirm":
            kind = parts[2] if len(parts) > 2 else ""
            if kind == "add_owner":
                ok, message_text, _admin = await _create_pending_admin(conn, state, "owner")
                if ok:
                    await state.clear()
                await _render_admins(callback, conn)
                await _answer_callback(callback, message_text)
            elif kind == "delete_admin":
                admin_id = _part_int(parts, 3)
                admin = await repo.get_admin_by_id(conn, admin_id) if admin_id is not None else None
                if admin is None:
                    await _answer_callback(callback, "Администратор не найден.", show_alert=True)
                    return
                if await _blocked_by_owner_protection(conn, admin, deactivate=True):
                    await _answer_callback(callback, "Нельзя удалить последнего владельца панели.", show_alert=True)
                    await _render_admin_detail(callback, conn, admin_id)
                    return
                references = await repo.count_admin_references(conn, admin_id)
                if references > 0:
                    await _answer_callback(callback, "Нельзя удалить: появилась история. Используйте деактивацию.", show_alert=True)
                    await _render_admin_detail(callback, conn, admin_id)
                    return
                await repo.delete_admin_by_id(conn, admin_id)
                await _render_admins(callback, conn)
                await _answer_callback(callback, "Администратор удалён.")
            elif kind == "deactivate_admin":
                admin_id = _part_int(parts, 3)
                admin = await repo.get_admin_by_id(conn, admin_id) if admin_id is not None else None
                if admin is None:
                    await _answer_callback(callback, "Администратор не найден.", show_alert=True)
                    return
                if await _blocked_by_owner_protection(conn, admin, deactivate=True):
                    await _answer_callback(callback, "Нельзя деактивировать последнего владельца панели.", show_alert=True)
                    await _render_admin_detail(callback, conn, admin_id)
                    return
                await repo.set_admin_active(conn, admin_id, False)
                await _render_admin_detail(callback, conn, admin_id)
                await _answer_callback(callback, "Администратор деактивирован.")
            elif kind == "set_role":
                admin_id = _part_int(parts, 3)
                new_role = parts[4] if len(parts) > 4 else ""
                admin = await repo.get_admin_by_id(conn, admin_id) if admin_id is not None else None
                if admin is None or new_role not in ALL_ROLES:
                    await _answer_callback(callback, "Не удалось изменить роль.", show_alert=True)
                    return
                ok, message_text, _updated = await _apply_role_change(conn, admin, new_role)
                await _render_admin_detail(callback, conn, admin_id)
                await _answer_callback(callback, message_text, show_alert=not ok)
            elif kind == "deactivate_category":
                category_id = _part_int(parts, 3)
                if category_id is None:
                    await _answer_callback(callback, "Некорректный ID.", show_alert=True)
                    return
                await repo.set_category_active(conn, category_id, False)
                await _render_category_detail(callback, conn, category_id)
                await _answer_callback(callback, "Категория деактивирована.")
            else:
                await _answer_callback(callback, "Неизвестное подтверждение.", show_alert=True)
        else:
            await _answer_callback(callback, "Неизвестное действие панели.", show_alert=True)
    except Exception:
        logger.exception("Ошибка обработки owner-callback %s", callback.data)
        await _answer_callback(callback, "Ошибка. Попробуйте ещё раз.", show_alert=True)


# --- Callback handlers for new /panel features ---

@router.callback_query(F.data == "owner:announce")
async def owner_announce_callback(callback: CallbackQuery) -> None:
    """///owner:announce — запуск сценария объявления (только для owner/co_owner)."""
    from announce import announce_start
    await announce_start(callback.message, callback.fsm)  # type: ignore[attr-defined]


@router.callback_query(F.data == "owner:report_now")
async def owner_report_now_callback(callback: CallbackQuery) -> None:
    """///owner:report_now — ручной вызов еженедельного отчета (только для owner)."""
    from handlers.weekly_report import run_weekly_admin_report
    from config import settings

    if not settings.owner_ids:
        await callback.answer("⛔ Нет настроенных владельцев для рассылки.", show_alert=True)
        return

    conn = get_conn()
    bot = callback.bot
    if bot is None:
        await callback.answer("⛔ Bot instance unavailable.", show_alert=True)
        return

    sent = await run_weekly_admin_report(bot, now=datetime.now())
    if sent:
        await callback.answer("✅ Отчет отправлен владельцу(ам).", show_alert=True)
    else:
        await callback.answer("⚗️ Не удалось отправить отчет.", show_alert=True)


@router.callback_query(F.data == "owner:admin_list")
async def owner_admin_list_callback(callback: CallbackQuery) -> None:
    """///owner:admin_list — управление списком админов (только для owner)."""
    conn = get_conn()
    rows = await repo.list_admins_with_categories(conn)
    if not rows:
        await callback.answer("Админов пока нет.", show_alert=True)
        return
    all_names = {_field(row, "name") for row in await repo.list_categories(conn)}
    text = _format_admin_list(rows, all_names)
    builder = _admins_keyboard(rows)
    await callback.answer()
    await _edit_callback(callback, text, builder)


# --- End of new callback handlers ---

async def _panel_input_conn(message: Message, state: FSMContext) -> Any | None:
    """Проверяет права панели для текстового ввода; обрабатывает отмену по '/'."""
    admin = await _require_panel_message(message, state)
    if admin is None:
        return None
    if message.text is not None and message.text.startswith("/"):
        await state.clear()
        await message.answer("Действие отменено.")
        return None
    return get_conn()


@router.message(StateFilter(OwnerPanel.waiting_admin_username), F.chat.type == ChatType.PRIVATE)
async def owner_add_username_input(message: Message, state: FSMContext) -> None:
    conn = await _panel_input_conn(message, state)
    if conn is None:
        return
    username = parse_tg_username(message.text)
    if username is None:
        await _respond_panel_or_reply(
            message,
            state,
            f"{ADMIN_ADD_USERNAME_HINT}\n\n{_admin_add_prompt()}",
            _back_keyboard("owner:admin_list"),
        )
        return

    _, error = await repo.create_admin_by_username(conn, username)
    if error == "not_found":
        await _respond_panel_or_reply(
            message, state, _admin_add_not_found(username), _back_keyboard("owner:admin_list")
        )
        return
    if error == "duplicate":
        user = await repo.get_user_by_telegram_username(conn, username)
        existing = (
            await repo.get_admin_by_tg_id(conn, int(_field(user, "tg_user_id")))
            if user is not None
            else None
        )
        label = (
            format_display_tag(_field(existing, "display_tag"))
            if existing is not None
            else "этот пользователь"
        )
        await _respond_panel_or_reply(
            message,
            state,
            f"❌ @{username} уже администратор ({label}).\n\n"
            "Выберите другого пользователя или /cancel.",
            _back_keyboard("owner:admin_list"),
        )
        return
    if error is not None:
        await _respond_panel_or_reply(
            message,
            state,
            f"{ADMIN_ADD_USERNAME_HINT}\n\n{_admin_add_prompt()}",
            _back_keyboard("owner:admin_list"),
        )
        return

    rows = await repo.list_admins_with_categories(conn)
    await _respond_panel_or_reply(
        message,
        state,
        f"✅ @{username} успешно добавлен как администратор.",
        _admins_keyboard(rows),
    )
    await state.clear()


@router.message(StateFilter(OwnerPanel.waiting_new_tag), F.chat.type == ChatType.PRIVATE)
async def owner_new_tag_input(message: Message, state: FSMContext) -> None:
    conn = await _panel_input_conn(message, state)
    if conn is None:
        return
    data = await state.get_data()
    admin_id = data.get("target_admin_id")
    admin = await repo.get_admin_by_id(conn, admin_id) if isinstance(admin_id, int) else None
    if admin is None:
        await state.clear()
        await message.answer("Администратор не найден.")
        return
    tag = (message.text or "").strip()
    if not _is_valid_tag(tag):
        await message.answer("Ошибка: тег должен быть 1–30 символов: буквы, цифры и символы _ - .")
        return
    existing = await repo.get_admin_by_display_tag(conn, tag)
    if existing is not None and _field(existing, "id") != admin_id:
        await message.answer(f"Тег {format_display_tag(tag)} уже занят.")
        return
    try:
        updated = await repo.update_admin_display_tag(conn, admin_id, tag)
    except sqlite3.IntegrityError:
        await conn.rollback()
        await message.answer(f"Тег {format_display_tag(tag)} уже занят.")
        return
    if message.from_user is not None:
        actor = await repo.get_admin_by_tg_id(conn, message.from_user.id)
        if actor is not None:
            try:
                await repo.log_admin_activity(conn, _field(actor, "id"), "change_tag")
            except Exception:
                logger.warning("Не удалось записать смену тега в лог активности", exc_info=True)
    await state.clear()
    names = await _admin_category_names(conn, admin_id)
    await message.answer(
        _admin_detail_text(updated, names),
        reply_markup=_admin_detail_keyboard(updated),
    )


@router.message(StateFilter(OwnerPanel.waiting_category_name), F.chat.type == ChatType.PRIVATE)
async def owner_category_name_input(message: Message, state: FSMContext) -> None:
    conn = await _panel_input_conn(message, state)
    if conn is None:
        return
    name = (message.text or "").strip()
    if not name or len(name) > 100:
        await message.answer("Ошибка: название должно быть от 1 до 100 символов.")
        return
    if await repo.get_category_by_name(conn, name) is not None:
        await message.answer(f"Категория с названием {name} уже существует.")
        return
    await state.update_data(category_name=name)
    await state.set_state(OwnerPanel.waiting_category_slug)
    await message.answer("Введите slug категории (латиница, начинается с буквы):")


@router.message(StateFilter(OwnerPanel.waiting_category_slug), F.chat.type == ChatType.PRIVATE)
async def owner_category_slug_input(message: Message, state: FSMContext) -> None:
    conn = await _panel_input_conn(message, state)
    if conn is None:
        return
    slug = (message.text or "").strip().lower()
    if not SLUG_PATTERN.fullmatch(slug):
        await message.answer("Ошибка: slug — латиница, начинается с буквы, до 31 символа.")
        return
    data = await state.get_data()
    name = data.get("category_name")
    if not isinstance(name, str) or not name:
        await state.clear()
        await message.answer("Нет названия категории. Начните добавление заново.")
        return
    if await repo.get_category_by_slug(conn, slug) is not None:
        await message.answer(f"Slug {slug} уже занят.")
        return
    if await repo.get_category_by_name(conn, name) is not None:
        await message.answer(f"Категория с названием {name} уже существует.")
        return
    try:
        category = await repo.create_category(conn, name=name, slug=slug)
    except sqlite3.IntegrityError:
        await conn.rollback()
        await message.answer("Не удалось создать категорию: название или slug уже существуют.")
        return
    await repo.bind_active_panel_owners_to_category(conn, _field(category, "id"))
    await state.clear()
    categories = await repo.list_categories(conn, include_inactive=True)
    await message.answer(
        f"✅ Категория {_field(category, 'name')} ({slug}) создана.",
        reply_markup=_management_categories_keyboard(categories),
    )


@router.message(StateFilter(OwnerPanel.waiting_category_rename), F.chat.type == ChatType.PRIVATE)
async def owner_category_rename_input(message: Message, state: FSMContext) -> None:
    conn = await _panel_input_conn(message, state)
    if conn is None:
        return
    data = await state.get_data()
    category_id = data.get("category_id")
    category = await repo.get_category_by_id(conn, category_id) if isinstance(category_id, int) else None
    if category is None:
        await state.clear()
        await message.answer("Категория не найдена.")
        return
    name = (message.text or "").strip()
    if not name or len(name) > 100:
        await message.answer("Ошибка: название должно быть от 1 до 100 символов.")
        return
    existing = await repo.get_category_by_name(conn, name)
    if existing is not None and _field(existing, "id") != category_id:
        await message.answer(f"Категория с названием {name} уже существует.")
        return
    try:
        updated = await repo.update_category_name(conn, category_id, name)
    except sqlite3.IntegrityError:
        await conn.rollback()
        await message.answer(f"Категория с названием {name} уже существует.")
        return
    await state.clear()
    await message.answer(_category_detail_text(updated), reply_markup=_category_keyboard(updated))


_TRIGGER_TAG_PATTERN = re.compile(r"^[A-Za-zА-Яа-яЁё0-9 ]+$")


def _triggers_keyboard(rows: Any) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for row in rows or []:
        trigger_id = _field(row, "id")
        is_active = _field(row, "is_active", 1)
        builder.row(
            _button("⏸ Выключить" if is_active else "▶ Включить", f"triggers:toggle:{trigger_id}"),
            _button("🗑 Удалить", f"triggers:delete:{trigger_id}"),
        )
    builder.row(_button("➕ Добавить триггер", "triggers:add"))
    builder.row(_button("🔄 Обновить кэш", "triggers:refresh"))
    builder.row(_button("⬅️ В главное меню", "owner:menu"))
    return builder.as_markup()


async def _render_triggers(callback: CallbackQuery, conn: Any) -> None:
    rows = await repo.list_mention_triggers(conn)
    if not rows:
        text = "🔔 Триггеры-упоминания\nПока нет ни одного триггера."
    else:
        lines = ["🔔 Триггеры-упоминания:"]
        for row in rows:
            state_mark = "🟢" if _field(row, "is_active", 1) else "⚫ выкл"
            lines.append(
                f"• {state_mark} «{_field(row, 'tag')}» → {_field(row, 'display_tag')} "
                f"(tg {_field(row, 'tg_user_id')})"
            )
        text = "\n".join(lines)
    await _edit_callback(callback, text, _triggers_keyboard(rows))


def _trigger_admins_keyboard(admins: Any) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for admin in admins or []:
        label = str(_field(admin, "display_tag") or _field(admin, "tg_user_id"))
        builder.row(_button(label, f"triggers:admin:{_field(admin, 'id')}"))
    builder.row(_button("⬅️ К триггерам", "triggers:menu"))
    return builder.as_markup()


@router.callback_query(F.data.startswith("triggers:"), IsOwnerFilter())
async def triggers_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Панель триггеров: список, добавление (FSM), toggle/delete, refresh кэша."""
    if callback.from_user is None or callback.data is None:
        return
    try:
        conn = get_conn()
    except RuntimeError:
        await _answer_callback(callback, "⛔ Access Denied", show_alert=True)
        return
    if not await repo.try_mark_callback_processed(conn, callback.id):
        await _answer_callback(callback, "Уже обрабатывается…")
        return
    if await _panel_admin(conn, callback.from_user.id) is None:
        await _answer_callback(callback, "⛔ Access Denied", show_alert=True)
        return

    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "menu":
        await state.clear()
        await _render_triggers(callback, conn)
        return

    if action == "refresh":
        await refresh_trigger_cache(conn)
        await _render_triggers(callback, conn)
        await _answer_callback(callback, "Кэш обновлён")
        return

    if action == "add":
        await state.set_data({})
        await state.set_state(MentionTriggerStates.waiting_tag)
        await _edit_callback(
            callback,
            "Введите тег триггера без # (только буквы, цифры и пробелы):",
            _back_keyboard("triggers:menu"),
        )
        return

    if action == "admin":
        if await state.get_state() != MentionTriggerStates.choosing_admin.state:
            await _answer_callback(callback, "Сначала введите тег.", show_alert=True)
            return
        try:
            admin_id = int(parts[2])
        except (IndexError, ValueError):
            admin_id = 0
        admin = await repo.get_admin_by_id(conn, admin_id) if admin_id else None
        if admin is None:
            await _answer_callback(callback, "Админ не найден.", show_alert=True)
            return
        data = await state.get_data()
        tag = str(data.get("tag") or "")
        if not tag:
            await _answer_callback(callback, "Сначала введите тег.", show_alert=True)
            return
        await state.update_data(chosen_admin_id=admin_id)
        await state.set_state(MentionTriggerStates.confirming)
        builder = InlineKeyboardBuilder()
        builder.row(
            _button("✅ Добавить", "triggers:confirm"),
            _button("❌ Отмена", "triggers:cancel_add"),
        )
        await _edit_callback(
            callback,
            f"Добавить триггер «{tag}» → {_field(admin, 'display_tag')} (tg {_field(admin, 'tg_user_id')})?",
            builder.as_markup(),
        )
        return

    if action == "confirm":
        if await state.get_state() != MentionTriggerStates.confirming.state:
            await _answer_callback(callback, "Нечего подтверждать.", show_alert=True)
            return
        data = await state.get_data()
        tag = str(data.get("tag") or "")
        admin_id = data.get("chosen_admin_id")
        if not tag or not isinstance(admin_id, int):
            await state.clear()
            await _answer_callback(callback, "Данные устарели.", show_alert=True)
            return
        if await repo.find_mention_trigger_by_tag_ci(conn, tag) is not None:
            await state.clear()
            await _answer_callback(callback, "Такой триггер уже есть.", show_alert=True)
            await _render_triggers(callback, conn)
            return
        await repo.create_mention_trigger(conn, tag, admin_id)
        await refresh_trigger_cache(conn)
        await state.clear()
        await _render_triggers(callback, conn)
        await _answer_callback(callback, "Триггер добавлен")
        return

    if action == "cancel_add":
        await state.clear()
        await _render_triggers(callback, conn)
        return

    if action in ("toggle", "delete"):
        try:
            trigger_id = int(parts[2])
        except (IndexError, ValueError):
            trigger_id = 0
        rows = await repo.list_mention_triggers(conn)
        current = next(
            (row for row in rows if int(_field(row, "id")) == trigger_id), None
        )
        if current is None:
            await _answer_callback(callback, "Триггер не найден.", show_alert=True)
            return
        if action == "toggle":
            await repo.set_mention_trigger_active(
                conn, trigger_id, not bool(_field(current, "is_active", 1))
            )
        else:
            await repo.delete_mention_trigger(conn, trigger_id)
        await refresh_trigger_cache(conn)
        await _render_triggers(callback, conn)
        return

    await _answer_callback(callback, "Неизвестное действие.", show_alert=True)


@router.message(StateFilter(MentionTriggerStates.waiting_tag), IsOwnerFilter())
async def trigger_tag_input(message: Message, state: FSMContext) -> None:
    """Ввод тега триггера: валидация, проверка дубля, затем выбор админа."""
    if await _require_panel_message(message, state) is None:
        return
    tag = (message.text or "").strip()
    if not tag or len(tag) > 64 or not _TRIGGER_TAG_PATTERN.match(tag):
        await message.answer(
            "Ошибка: тег — только буквы, цифры и пробелы (без #), до 64 символов."
        )
        return
    conn = get_conn()
    if await repo.find_mention_trigger_by_tag_ci(conn, tag) is not None:
        await message.answer("Такой триггер уже существует.")
        return
    admins = await repo.list_admins_with_categories(conn)
    if not admins:
        await state.clear()
        await message.answer("Администраторов пока нет — некого назначать.")
        return
    await state.update_data(tag=tag)
    await state.set_state(MentionTriggerStates.choosing_admin)
    await message.answer(
        f"Тег «{tag}» принят. Выберите админа:",
        reply_markup=_trigger_admins_keyboard(admins),
    )


# ---------------------------------------------------------------------------
# Реестр отдыхающих (Rest Registry)
# ---------------------------------------------------------------------------


async def _owner_main_text(conn: Any) -> str:
    """Компактная сводка реестра на главном экране панели владельца."""
    total = await repo.count_active_admins(conn)
    resting = await repo.count_rest_resting(conn)
    failed = await repo.count_rest_failed(conn)
    dnd = await repo.count_dnd_active(conn)
    today = await repo.get_rest_today_returns(conn, int(time.time()))
    lines = ["◼ Панель владельца", "Выберите раздел:", ""]
    if total == 0:
        lines.extend(["🛌 Отдыхающие", "Админов пока нет"])
        return "\n".join(lines)
    lines.append("🛌 Отдыхающие")
    in_service = max(0, total - resting - failed - dnd)
    lines.append(
        f"В строю: {in_service} · Отдыхают: {resting}"
        + (f" · DND: {dnd}" if dnd else "")
    )
    if today:
        times = [repo.format_rest_time_of_day(timestamp) for timestamp in today[:3]]
        if len(today) > 3:
            times.append(f"+{len(today) - 3}")
        lines.append(f"⏰ Сегодня: {len(today)} · {', '.join(times)}")
    if failed > 0:
        lines.append(f"⚠️ Ошибки доставки: {failed}")
    return "\n".join(lines)


def _rest_button(text: str, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def _rest_back_panel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_rest_button("⬅️ В панель", "owner:panel"))
    return builder.as_markup()


def _rest_duplicate_active_keyboard(record_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_rest_button("✏️ Обновить существующую", f"rest:edit:{record_id}"))
    builder.row(_rest_button("❌ Отменить добавление", "rest:cancel_add"))
    return builder.as_markup()


def _rest_duplicate_failed_keyboard(record_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_rest_button("🔄 Повторить", f"rest:retry:{record_id}"))
    builder.row(_rest_button("✏️ Изменить", f"rest:edit:{record_id}"))
    builder.row(_rest_button("🗑️ Удалить", f"rest:delete:{record_id}"))
    builder.row(_rest_button("❌ Отменить добавление", "rest:cancel_add"))
    return builder.as_markup()


def _rest_field_keyboard(record_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_rest_button("✏️ Причина", f"rest:field:{record_id}:reason"))
    builder.row(_rest_button("⏰ Срок", f"rest:field:{record_id}:term"))
    builder.row(_rest_button("✏️⏰ Причина и срок", f"rest:field:{record_id}:both"))
    builder.row(_rest_button("⬅️ Отмена", "rest:cancel_edit"))
    return builder.as_markup()


def _rest_overdue_keyboard(record_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _rest_button(
            "💾 Сохранить как просроченную",
            f"rest:confirm:overdue:{record_id}",
        )
    )
    builder.row(_rest_button("❌ Отменить", "rest:cancel_edit"))
    return builder.as_markup()


def _rest_cancel_edit_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_rest_button("⬅️ Отмена", "rest:cancel_edit"))
    return builder.as_markup()


def _rest_confirm_delete_keyboard(record_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_rest_button("✅ Удалить", f"rest:confirm:delete:{record_id}"))
    builder.row(_rest_button("↩️ Отмена", "rest:cancel_edit"))
    return builder.as_markup()


def _rest_list_keyboard(
    rows: list[Any],
    page: int,
    total_pages: int,
    failed_count: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for row in rows:
        record_id = int(row["id"])
        builder.row(
            _rest_button("✏️ Изменить", f"rest:edit:{record_id}"),
            _rest_button("🗑️ Удалить", f"rest:delete:{record_id}"),
        )
    footer = [_rest_button("➕ Добавить отдых", "rest:add")]
    if failed_count > 0:
        footer.insert(1, _rest_button(f"⚠️ Не доставлено ({failed_count})", "rest:failed:0"))
    footer.append(_rest_button("⬅️ В панель", "owner:panel"))
    builder.row(*footer)
    if total_pages > 1:
        navigation = []
        if page > 0:
            navigation.append(_rest_button("⬅️", f"rest:list:{page - 1}"))
        if page < total_pages - 1:
            navigation.append(_rest_button("➡️", f"rest:list:{page + 1}"))
        if navigation:
            builder.row(*navigation)
    return builder.as_markup()


def _rest_empty_list_keyboard(failed_count: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if failed_count > 0:
        builder.row(_rest_button(f"⚠️ Не доставлено ({failed_count})", "rest:failed:0"))
    builder.row(_rest_button("➕ Добавить отдых", "rest:add"))
    builder.row(_rest_button("⬅️ В панель", "owner:panel"))
    return builder.as_markup()


def _rest_failed_keyboard(
    rows: list[Any],
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for row in rows:
        record_id = int(row["id"])
        builder.row(
            _rest_button("🔄 Повторить", f"rest:retry:{record_id}"),
            _rest_button("✏️ Изменить", f"rest:edit:{record_id}"),
            _rest_button("🗑️ Удалить", f"rest:delete:{record_id}"),
        )
    builder.row(_rest_button("⬅️ В панель", "owner:panel"))
    if total_pages > 1:
        navigation = []
        if page > 0:
            navigation.append(_rest_button("⬅️", f"rest:failed:{page - 1}"))
        if page < total_pages - 1:
            navigation.append(_rest_button("➡️", f"rest:failed:{page + 1}"))
        if navigation:
            builder.row(*navigation)
    return builder.as_markup()


def _rest_failed_empty_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_rest_button("🛌 К списку", "rest:list:0"))
    builder.row(_rest_button("⬅️ В панель", "owner:panel"))
    return builder.as_markup()


async def _rest_admin_pick_keyboard(
    conn: aiosqlite.Connection,
    admins: list[Any],
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for admin in admins:
        name = await repo.format_rest_admin_name(
            conn, int(admin["tg_user_id"]), None
        )
        builder.row(_rest_button(f"👤 {name}", f"rest:pick:{int(admin['tg_user_id'])}"))
    if total_pages > 1:
        navigation = []
        if page > 0:
            navigation.append(_rest_button("⬅️", f"rest:pick_page:{page - 1}"))
        if page < total_pages - 1:
            navigation.append(_rest_button("➡️", f"rest:pick_page:{page + 1}"))
        if navigation:
            builder.row(*navigation)
    builder.row(_rest_button("❌ Отмена", "rest:cancel_add"))
    return builder.as_markup()


async def _build_rest_list_text(
    conn: aiosqlite.Connection, rows: list[Any]
) -> str:
    parts: list[str] = []
    for row in rows:
        name = await repo.format_rest_admin_name(
            conn, int(row["admin_id"]), row["admin_name"]
        )
        when = repo.format_rest_msk(int(row["return_at"]))
        reason = repo.format_rest_reason_preview(row["reason"])
        parts.append(f"🟡 {name} — до {when} MSK\n   {reason}")
    return "\n\n".join(parts)


async def _build_rest_failed_text(
    conn: aiosqlite.Connection, rows: list[Any]
) -> str:
    parts: list[str] = []
    for row in rows:
        name = await repo.format_rest_admin_name(
            conn, int(row["admin_id"]), row["admin_name"]
        )
        when = repo.format_rest_msk(int(row["return_at"]))
        reason = repo.format_rest_reason_preview(row["reason"])
        error = repo.format_rest_error_preview(row["last_error"])
        parts.append(
            f"🟡 {name} — до {when} MSK\n   {reason}\n   ⚠️ Ошибка: {error}"
        )
    return "\n\n".join(parts)


async def _rest_list_payload(
    conn: aiosqlite.Connection, page: int
) -> dict[str, Any]:
    page = max(0, int(page))
    total_admins = await repo.count_active_admins(conn)
    if total_admins == 0:
        return {
            "text": "🛌 Отдыхающие\n\nАдминов пока нет",
            "keyboard": _rest_back_panel_keyboard(),
            "source": "list",
            "page": 0,
        }
    resting = await repo.count_rest_resting(conn)
    failed = await repo.count_rest_failed(conn)
    if resting == 0:
        if failed == 0:
            text = "✅ Все админы в строю."
        else:
            text = f"✅ Активных записей отдыха нет\n⚠️ Ошибки доставки: {failed}"
        return {
            "text": text,
            "keyboard": _rest_empty_list_keyboard(failed),
            "source": "list",
            "page": 0,
        }
    size = repo.REST_PAGE_SIZE_MAX
    probe = await repo.list_rest_active(conn, size, 0)
    text = await _build_rest_list_text(conn, probe)
    if len(text) > repo.REST_TEXT_SOFT_LIMIT:
        size = repo.REST_PAGE_SIZE
    total_pages = max(1, math.ceil(resting / size))
    if page >= total_pages:
        page = total_pages - 1
    rows = await repo.list_rest_active(conn, size, page * size)
    text = await _build_rest_list_text(conn, rows)
    return {
        "text": text,
        "keyboard": _rest_list_keyboard(rows, page, total_pages, failed),
        "source": "list",
        "page": page,
    }


async def _rest_failed_payload(
    conn: aiosqlite.Connection, page: int
) -> dict[str, Any]:
    page = max(0, int(page))
    failed = await repo.count_rest_failed(conn)
    if failed == 0:
        return {
            "text": "Ошибок доставки нет",
            "keyboard": _rest_failed_empty_keyboard(),
            "source": "failed",
            "page": 0,
        }
    size = repo.REST_PAGE_SIZE_MAX
    probe = await repo.list_rest_failed(conn, size, 0)
    text = await _build_rest_failed_text(conn, probe)
    if len(text) > repo.REST_TEXT_SOFT_LIMIT:
        size = repo.REST_PAGE_SIZE
    total_pages = max(1, math.ceil(failed / size))
    if page >= total_pages:
        page = total_pages - 1
    rows = await repo.list_rest_failed(conn, size, page * size)
    text = await _build_rest_failed_text(conn, rows)
    return {
        "text": text,
        "keyboard": _rest_failed_keyboard(rows, page, total_pages),
        "source": "failed",
        "page": page,
    }


async def _rest_present(
    target: CallbackQuery | Message, payload: dict[str, Any]
) -> None:
    if hasattr(target, "edit_text"):
        await _rest_edit_callback(
            target, str(payload["text"]), payload["keyboard"]
        )
        return
    message = getattr(target, "message", None)
    if message is not None and hasattr(message, "edit_text"):
        await _rest_edit_callback(
            target, str(payload["text"]), payload["keyboard"]
        )
        return
    await target.answer(
            str(payload["text"]),
            reply_markup=payload["keyboard"],
            parse_mode="HTML",
        )


async def _rest_present_source(
    target: CallbackQuery | Message, source: str, page: int
) -> None:
    conn = get_conn()
    if source == "failed":
        payload = await _rest_failed_payload(conn, page)
    else:
        payload = await _rest_list_payload(conn, page)
    await _rest_present(target, payload)


async def _rest_edit_callback(
    callback: CallbackQuery,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
    *,
    answer_text: str | None = None,
) -> None:
    message = callback.message
    edited = False
    if message is not None and hasattr(message, "edit_text"):
        try:
            await message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
            edited = True
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                if message is not None and hasattr(message, "answer"):
                    try:
                        await message.answer(
                            text, reply_markup=keyboard, parse_mode="HTML"
                        )
                        edited = True
                    except Exception:
                        edited = False
            else:
                edited = True
    elif message is not None and hasattr(message, "answer"):
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
        edited = True
    if edited:
        await _answer_callback(callback, answer_text)


async def _rest_callback_allowed(callback: CallbackQuery) -> bool:
    user = callback.from_user
    if user is None or callback.message is None:
        return False
    if callback.message.chat.type != ChatType.PRIVATE:
        return False
    try:
        conn = get_conn()
    except RuntimeError:
        return False
    if not await repo.can_access_rest_registry(conn, user.id):
        await _answer_callback(callback, "⛔ Доступ запрещён.", show_alert=True)
        return False
    return True


async def _rest_message_ready(
    message: Message, state: FSMContext
) -> Any | None:
    if message.from_user is None:
        await state.clear()
        await message.answer("⛔ Доступ запрещён.")
        return None
    if message.chat.type != ChatType.PRIVATE:
        await state.clear()
        await message.answer("⛔ Доступ только в личных сообщениях.")
        return None
    try:
        conn = get_conn()
    except RuntimeError:
        await state.clear()
        await message.answer("⏳ База данных не инициализирована.")
        return None
    if not await repo.can_access_rest_registry(conn, message.from_user.id):
        await state.clear()
        await message.answer("⛔ Доступ запрещён.")
        return None
    return conn


def _is_rest_cancel(text: str | None) -> bool:
    value = (text or "").strip().lower()
    return value == "/cancel" or value.startswith("/cancel ")


async def _rest_deadline_ok(message: Message, state: FSMContext) -> bool:
    data = await state.get_data()
    now = int(time.time())
    updated = int(data.get("rest_updated_at") or 0)
    deadline = data.get("rest_deadline")
    expired = (updated and now - updated > repo.REST_FSM_TIMEOUT_SECONDS) or (
        deadline and int(deadline) < now
    )
    if expired:
        await state.clear()
        await message.answer("⏰ Время на ввод истекло. Начните заново.")
        return False
    return True


def _rest_deadline_expired(data: dict[str, Any], now: int) -> bool:
    updated = int(data.get("rest_updated_at") or 0)
    deadline = data.get("rest_deadline")
    return (updated and now - updated > repo.REST_FSM_TIMEOUT_SECONDS) or (
        deadline and int(deadline) < now
    )


async def _rest_deadline_ok_callback(
    callback: CallbackQuery, state: FSMContext
) -> bool:
    data = await state.get_data()
    if _rest_deadline_expired(data, int(time.time())):
        await state.clear()
        await _answer_callback(
            callback,
            "⏰ Время на ввод истекло. Начните заново.",
            show_alert=True,
        )
        return False
    return True


async def _rest_prepare_action(
    conn: aiosqlite.Connection, state: FSMContext, record_id: int
) -> tuple[str, int]:
    """Возвращает экран-источник действия и очищает активный FSM-поток.

    Для flow=add источник всегда list:0 (правило для дублей). Для flow=edit
    сохраняется текущий список/failed-экран и страница. После этого состояние
    очищается, чтобы действия (edit/delete/retry) не продолжали старый ввод.
    """
    data = await state.get_data()
    flow = data.get("rest_flow")
    if flow == "add":
        source, page = "list", 0
    else:
        source = data.get("rest_source")
        try:
            page = max(0, int(data.get("rest_page") or 0))
        except (TypeError, ValueError):
            page = 0
        if source not in ("list", "failed"):
            record = await repo.get_rest_record(conn, record_id)
            if (
                record is not None
                and int(record["attempts"]) >= repo.REST_MAX_ATTEMPTS
            ):
                source, page = "failed", 0
            else:
                source, page = "list", 0
    if flow in ("add", "edit"):
        await state.clear()
    return source, page


async def _rest_current_screen(
    conn: aiosqlite.Connection, state: FSMContext, record_id: int | None = None
) -> tuple[str, int]:
    data = await state.get_data()
    if data.get("rest_flow") == "add":
        return "list", 0
    source = data.get("rest_source")
    page = int(data.get("rest_page") or 0)
    if source in ("list", "failed"):
        return source, max(0, page)
    record = await repo.get_rest_record(conn, record_id) if record_id else None
    if record is not None and int(record["attempts"]) >= repo.REST_MAX_ATTEMPTS:
        return "failed", 0
    return "list", 0


async def _rest_not_actual(
    target: CallbackQuery | Message,
    state: FSMContext,
    text: str = "Запись неактуальна или уже удалена.",
) -> None:
    conn = get_conn()
    data = await state.get_data()
    if data.get("rest_flow") == "add":
        source, page = "list", 0
    else:
        source = data.get("rest_source", "list")
        page = int(data.get("rest_page") or 0)
        if source not in ("list", "failed"):
            source, page = "list", 0
    if isinstance(target, CallbackQuery):
        await _answer_callback(target, text, show_alert=True)
    else:
        await target.answer(text)
    await _rest_present_source(target, source, page)


async def _rest_duplicate_prompt(
    conn: aiosqlite.Connection, existing: Any
) -> tuple[str, InlineKeyboardMarkup]:
    name = await repo.format_rest_admin_name(
        conn, int(existing["admin_id"]), existing["admin_name"]
    )
    when = repo.format_rest_msk(int(existing["return_at"]))
    record_id = int(existing["id"])
    if int(existing["attempts"]) < repo.REST_MAX_ATTEMPTS:
        text = f"У {name} уже есть отдых до {when} MSK. Что сделать?"
        keyboard = _rest_duplicate_active_keyboard(record_id)
    else:
        text = (
            f"У {name} есть запись с недоставленным уведомлением "
            f"(возврат {when} MSK). Что сделать?"
        )
        keyboard = _rest_duplicate_failed_keyboard(record_id)
    return text, keyboard


@router.callback_query(F.data == "rest:add")
async def rest_add_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Запуск FSM добавления отдыха (только ЛС, owner/co_owner)."""
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    await state.clear()
    admins = await repo.list_rest_active_admins(conn)
    if not admins:
        await state.clear()
        await _rest_edit_callback(
            callback, "Админов пока нет — некого отправлять в отдых.", _rest_back_panel_keyboard()
        )
        return
    await state.set_state(RestFlow.choosing_admin)
    await state.update_data(
        rest_flow="add",
        rest_source="list",
        rest_page=0,
        rest_deadline=int(time.time()) + repo.REST_FSM_TIMEOUT_SECONDS,
        rest_updated_at=int(time.time()),
    )
    total_pages = max(1, math.ceil(len(admins) / repo.REST_PAGE_SIZE_MAX))
    page_admins = admins[:repo.REST_PAGE_SIZE_MAX]
    keyboard = await _rest_admin_pick_keyboard(conn, page_admins, 0, total_pages)
    await _rest_edit_callback(callback, "Выберите администратора:", keyboard)


@router.callback_query(F.data.startswith("rest:pick_page:"))
async def rest_pick_page_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    if (await state.get_data()).get("rest_flow") == "add":
        if not await _rest_deadline_ok_callback(callback, state):
            return
    try:
        page = int(callback.data.split(":")[-1])
    except ValueError:
        page = 0
    admins = await repo.list_rest_active_admins(conn)
    total_pages = max(1, math.ceil(len(admins) / repo.REST_PAGE_SIZE_MAX))
    page = max(0, min(page, total_pages - 1))
    page_admins = admins[page * repo.REST_PAGE_SIZE_MAX : (page + 1) * repo.REST_PAGE_SIZE_MAX]
    keyboard = await _rest_admin_pick_keyboard(
        conn, page_admins, page, total_pages
    )
    await _rest_edit_callback(callback, "Выберите администратора:", keyboard)


@router.callback_query(F.data.startswith("rest:pick:"))
async def rest_pick_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    if (await state.get_data()).get("rest_flow") == "add":
        if not await _rest_deadline_ok_callback(callback, state):
            return
    try:
        tg_user_id = int(callback.data.split(":")[-1])
    except ValueError:
        await _answer_callback(callback, "Некорректный админ.", show_alert=True)
        return
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if (
        admin is None
        or not _field(admin, "is_active", 1)
        or _field(admin, "role") not in repo.REST_ACTIVE_ROLES
    ):
        await _answer_callback(callback, "Админ недоступен.", show_alert=True)
        return
    existing = await repo.get_rest_by_admin(conn, tg_user_id)
    if existing is not None:
        text, keyboard = await _rest_duplicate_prompt(conn, existing)
        await state.update_data(
            rest_flow="add",
            rest_admin_tg_id=tg_user_id,
            rest_existing_id=int(existing["id"]),
            rest_source="list",
            rest_page=0,
        )
        await _rest_edit_callback(callback, text, keyboard)
        return
    name = await repo.format_rest_admin_name(conn, tg_user_id)
    await state.update_data(
        rest_flow="add",
        rest_admin_tg_id=tg_user_id,
        rest_reason="",
        rest_term_attempts=0,
        rest_deadline=int(time.time()) + repo.REST_FSM_TIMEOUT_SECONDS,
        rest_updated_at=int(time.time()),
    )
    await state.set_state(RestFlow.waiting_reason)
    await _rest_edit_callback(
        callback,
        f"Причина отдыха для {name}?",
        _rest_cancel_edit_keyboard(),
    )


@router.callback_query(F.data.startswith("rest:list:"))
async def rest_list_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    try:
        page = int(callback.data.split(":")[-1])
    except ValueError:
        page = 0
    data = await state.get_data()
    if data.get("rest_flow") in ("add", "edit"):
        await state.clear()
    payload = await _rest_list_payload(conn, page)
    await state.update_data(rest_source="list", rest_page=payload["page"])
    await _rest_edit_callback(callback, str(payload["text"]), payload["keyboard"])


@router.callback_query(F.data.startswith("rest:failed:"))
async def rest_failed_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    try:
        page = int(callback.data.split(":")[-1])
    except ValueError:
        page = 0
    data = await state.get_data()
    if data.get("rest_flow") in ("add", "edit"):
        await state.clear()
    payload = await _rest_failed_payload(conn, page)
    await state.update_data(rest_source="failed", rest_page=payload["page"])
    await _rest_edit_callback(callback, str(payload["text"]), payload["keyboard"])


@router.callback_query(F.data.startswith("rest:retry:"))
async def rest_retry_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    try:
        record_id = int(callback.data.split(":")[-1])
    except ValueError:
        await _answer_callback(callback, "Некорректная запись.", show_alert=True)
        return
    record = await repo.get_rest_record(conn, record_id)
    if record is None or not await _rest_admin_active(conn, record):
        await _rest_not_actual(callback, state)
        return
    source, page = await _rest_prepare_action(conn, state, record_id)
    await repo.retry_rest_record(conn, record_id)
    await state.clear()
    await _rest_present_source(callback, source, page)


@router.callback_query(F.data.startswith("rest:edit:"))
async def rest_edit_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    try:
        record_id = int(callback.data.split(":")[-1])
    except ValueError:
        await _answer_callback(callback, "Некорректная запись.", show_alert=True)
        return
    record = await repo.get_rest_record(conn, record_id)
    if record is None or not await _rest_admin_active(conn, record):
        await _rest_not_actual(callback, state)
        return
    source, page = await _rest_prepare_action(conn, state, record_id)
    await state.update_data(
        rest_flow="edit",
        rest_record_id=record_id,
        rest_source=source,
        rest_page=page,
        rest_edit_field=None,
        rest_term_attempts=0,
        rest_deadline=int(time.time()) + repo.REST_FSM_TIMEOUT_SECONDS,
    )
    name = await repo.format_rest_admin_name(
        conn, int(record["admin_id"]), record["admin_name"]
    )
    await _rest_edit_callback(
        callback,
        f"Что изменить у {name}?",
        _rest_field_keyboard(record_id),
    )


@router.callback_query(F.data.startswith("rest:field:"))
async def rest_field_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    parts = callback.data.split(":")
    if len(parts) != 4 or parts[3] not in ("reason", "term", "both"):
        await _answer_callback(callback, "Некорректное поле.", show_alert=True)
        return
    conn = get_conn()
    try:
        record_id = int(parts[2])
    except ValueError:
        await _answer_callback(callback, "Некорректная запись.", show_alert=True)
        return
    record = await repo.get_rest_record(conn, record_id)
    if record is None or not await _rest_admin_active(conn, record):
        await _rest_not_actual(callback, state)
        return
    source, page = await _rest_prepare_action(conn, state, record_id)
    field = parts[3]
    await state.update_data(
        rest_flow="edit",
        rest_record_id=record_id,
        rest_source=source,
        rest_page=page,
        rest_edit_field=field,
        rest_term_attempts=0,
        rest_deadline=int(time.time()) + repo.REST_FSM_TIMEOUT_SECONDS,
        rest_updated_at=int(time.time()),
    )
    name = await repo.format_rest_admin_name(
        conn, int(record["admin_id"]), record["admin_name"]
    )
    current_reason = repo.format_rest_full_reason(record["reason"])
    current_term = repo.format_rest_msk(int(record["return_at"]))
    if field == "reason":
        await state.set_state(RestFlow.edit_reason)
        await _rest_edit_callback(
            callback,
            f"Текущая причина: {current_reason}\nНовая причина отдыха для {name}?",
            _rest_cancel_edit_keyboard(),
        )
    elif field == "term":
        await state.set_state(RestFlow.edit_term)
        await _rest_edit_callback(
            callback,
            f"Текущий срок: {current_term} MSK\n"
            f"Новый срок возврата для {name}? "
            "(например «2 часа», «завтра 18:00» или «12.12 18:00»)",
            _rest_cancel_edit_keyboard(),
        )
    else:
        await state.set_state(RestFlow.edit_both_reason)
        await _rest_edit_callback(
            callback,
            f"Текущая причина: {current_reason}\n"
            f"Текущий срок: {current_term} MSK\n"
            f"Новая причина отдыха для {name}?",
            _rest_cancel_edit_keyboard(),
        )


@router.callback_query(F.data == "rest:cancel_add")
async def rest_cancel_add_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    await state.clear()
    await _rest_edit_callback(
        callback,
        "❌ Добавление отменено. Старая запись не изменена.",
        _rest_back_panel_keyboard(),
    )


@router.callback_query(F.data.in_({"rest:cancel_edit", "rest:cancel_action"}))
async def rest_cancel_edit_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    data = await state.get_data()
    if data.get("rest_flow") == "add":
        source, page = "list", 0
    else:
        source = data.get("rest_source", "list")
        page = int(data.get("rest_page") or 0)
        if source not in ("list", "failed"):
            source, page = "list", 0
    await state.clear()
    await _rest_present_source(callback, source, page)


@router.callback_query(F.data.startswith("rest:delete:"))
async def rest_delete_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    try:
        record_id = int(callback.data.split(":")[-1])
    except ValueError:
        await _answer_callback(callback, "Некорректная запись.", show_alert=True)
        return
    record = await repo.get_rest_record(conn, record_id)
    if record is None or not await _rest_admin_active(conn, record):
        await _rest_not_actual(callback, state)
        return
    source, page = await _rest_prepare_action(conn, state, record_id)
    await state.update_data(rest_source=source, rest_page=page)
    name = await repo.format_rest_admin_name(
        conn, int(record["admin_id"]), record["admin_name"]
    )
    when = repo.format_rest_msk(int(record["return_at"]))
    await _rest_edit_callback(
        callback,
        f"Удалить запись для {name} (до {when} MSK)?",
        _rest_confirm_delete_keyboard(record_id),
    )


@router.callback_query(F.data.startswith("rest:confirm:delete:"))
async def rest_confirm_delete_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    try:
        record_id = int(callback.data.split(":")[-1])
    except ValueError:
        await _answer_callback(callback, "Некорректная запись.", show_alert=True)
        return
    record = await repo.get_rest_record(conn, record_id)
    if record is None or not await _rest_admin_active(conn, record):
        await _rest_not_actual(callback, state)
        return
    data = await state.get_data()
    if data.get("rest_flow") == "add":
        source, page = "list", 0
    else:
        source = data.get("rest_source", "list")
        page = int(data.get("rest_page") or 0)
        if source not in ("list", "failed"):
            source, page = "list", 0
    await repo.delete_rest_record(conn, record_id)
    await state.clear()
    await _rest_present_source(callback, source, page)


@router.callback_query(F.data.startswith("rest:confirm:overdue:"))
async def rest_confirm_overdue_callback(
    callback: CallbackQuery, state: FSMContext
) -> None:
    if not await _rest_callback_allowed(callback):
        return
    conn = get_conn()
    try:
        record_id = int(callback.data.split(":")[-1])
    except ValueError:
        await _answer_callback(callback, "Некорректная запись.", show_alert=True)
        return
    record = await repo.get_rest_record(conn, record_id)
    if record is None or not await _rest_admin_active(conn, record):
        await _rest_not_actual(callback, state)
        return
    data = await state.get_data()
    pending_return_at = int(data.get("rest_pending_return_at") or 0)
    if pending_return_at <= 0:
        await _answer_callback(callback, "Срок не выбран.", show_alert=True)
        return
    kwargs: dict[str, Any] = {"return_at": pending_return_at}
    if data.get("rest_edit_field") == "both" and data.get("rest_pending_reason"):
        kwargs["reason"] = str(data["rest_pending_reason"])
    await repo.edit_rest_record(conn, record_id, **kwargs)
    source = data.get("rest_source", "list")
    page = int(data.get("rest_page") or 0)
    if source not in ("list", "failed"):
        source, page = "list", 0
    await state.clear()
    await _rest_present_source(callback, source, page)


async def _rest_admin_active(conn: aiosqlite.Connection, record: Any) -> bool:
    if record is None:
        return False
    if int(record["notified"]) != 0:
        return False
    admin = await repo.get_admin_by_tg_id(conn, int(record["admin_id"]))
    return (
        admin is not None
        and bool(_field(admin, "is_active", 1))
        and _field(admin, "role") in repo.REST_ACTIVE_ROLES
    )


@router.message(StateFilter(RestFlow.choosing_admin), F.chat.type == ChatType.PRIVATE)
async def rest_add_choosing_admin_input(message: Message, state: FSMContext) -> None:
    conn = await _rest_message_ready(message, state)
    if conn is None:
        return
    if _is_rest_cancel(message.text):
        await state.clear()
        await message.answer("❌ Добавление отменено.")
        return
    if not await _rest_deadline_ok(message, state):
        return
    await message.answer("Выберите администратора кнопкой ниже.")


@router.message(StateFilter(RestFlow.waiting_reason), F.chat.type == ChatType.PRIVATE)
async def rest_add_reason_input(message: Message, state: FSMContext) -> None:
    conn = await _rest_message_ready(message, state)
    if conn is None:
        return
    if _is_rest_cancel(message.text):
        await state.clear()
        await message.answer("❌ Добавление отменено.")
        return
    if not await _rest_deadline_ok(message, state):
        return
    reason = (message.text or "").strip()[: repo.REST_REASON_MAX_LENGTH]
    if not reason:
        await message.answer("Введите причину текстом.")
        return
    await state.update_data(
        rest_reason=reason,
        rest_term_attempts=0,
        rest_deadline=int(time.time()) + repo.REST_FSM_TIMEOUT_SECONDS,
    )
    await state.set_state(RestFlow.waiting_term)
    await message.answer(
        "Когда вернётся? Введите срок, например «2 часа», "
        "«завтра 18:00» или «12.12 18:00»."
    )


@router.message(StateFilter(RestFlow.waiting_term), F.chat.type == ChatType.PRIVATE)
async def rest_add_term_input(message: Message, state: FSMContext) -> None:
    conn = await _rest_message_ready(message, state)
    if conn is None:
        return
    if _is_rest_cancel(message.text):
        await state.clear()
        await message.answer("❌ Добавление отменено.")
        return
    if not await _rest_deadline_ok(message, state):
        return
    data = await state.get_data()
    attempts = int(data.get("rest_term_attempts") or 0) + 1
    try:
        return_at = repo.parse_rest_return_at(message.text, allow_past=False)
    except ValueError as exc:
        if attempts >= repo.REST_TERM_MAX_ATTEMPTS:
            await state.clear()
            await message.answer(
                f"❌ {exc} После 3 попыток добавление отменено."
            )
            return
        await state.update_data(rest_term_attempts=attempts)
        remaining = repo.REST_TERM_MAX_ATTEMPTS - attempts
        await message.answer(
            f"{exc} Попробуйте ещё раз (осталось {remaining})."
        )
        return
    admin_tg_id = int(data.get("rest_admin_tg_id") or 0)
    existing = await repo.get_rest_by_admin(conn, admin_tg_id)
    if existing is not None:
        text, keyboard = await _rest_duplicate_prompt(conn, existing)
        await state.update_data(rest_existing_id=int(existing["id"]))
        await message.answer(text, reply_markup=keyboard)
        return
    admin = await repo.get_admin_by_tg_id(conn, admin_tg_id)
    if (
        admin is None
        or not _field(admin, "is_active", 1)
        or _field(admin, "role") not in repo.REST_ACTIVE_ROLES
    ):
        await state.clear()
        await message.answer("Админ недоступен. Добавление отменено.")
        return
    plain_name = await repo._rest_plain_admin_name(conn, admin_tg_id)
    try:
        await repo.add_rest_record(
            conn,
            admin_id=admin_tg_id,
            admin_name=plain_name,
            reason=str(data.get("rest_reason") or ""),
            return_at=return_at,
        )
    except sqlite3.IntegrityError:
        await conn.rollback()
        existing = await repo.get_rest_by_admin(conn, admin_tg_id)
        if existing is not None:
            text, keyboard = await _rest_duplicate_prompt(conn, existing)
            await state.update_data(rest_existing_id=int(existing["id"]))
            await message.answer(text, reply_markup=keyboard)
            return
        await state.clear()
        await message.answer("Не удалось сохранить запись. Попробуйте ещё раз.")
        return
    await state.clear()
    name = await repo.format_rest_admin_name(conn, admin_tg_id, plain_name)
    await message.answer(
        f"✅ Отдых сохранён: {name} — до {repo.format_rest_msk(return_at)} MSK."
    )
    payload = await _rest_list_payload(conn, 0)
    await message.answer(
        str(payload["text"]),
        reply_markup=payload["keyboard"],
        parse_mode="HTML",
    )


async def _rest_edit_common_check(
    message: Message, state: FSMContext
) -> tuple[Any, dict[str, Any], dict[str, Any]] | None:
    conn = await _rest_message_ready(message, state)
    if conn is None:
        return None
    if _is_rest_cancel(message.text):
        await state.clear()
        await message.answer("❌ Редактирование отменено.")
        return None
    if not await _rest_deadline_ok(message, state):
        return None
    data = await state.get_data()
    record_id = data.get("rest_record_id")
    record = (
        await repo.get_rest_record(conn, int(record_id))
        if isinstance(record_id, int)
        else None
    )
    if record is None or not await _rest_admin_active(conn, record):
        data = await state.get_data()
        if data.get("rest_flow") == "add":
            source, page = "list", 0
        else:
            source = data.get("rest_source", "list")
            page = int(data.get("rest_page") or 0)
            if source not in ("list", "failed"):
                source, page = "list", 0
        await state.clear()
        await message.answer("Запись неактуальна или уже удалена.")
        await _rest_present_source(message, source, page)
        return None
    return conn, data, record


@router.message(StateFilter(RestFlow.edit_reason), F.chat.type == ChatType.PRIVATE)
async def rest_edit_reason_input(message: Message, state: FSMContext) -> None:
    checked = await _rest_edit_common_check(message, state)
    if checked is None:
        return
    conn, data, record = checked
    reason = (message.text or "").strip()[: repo.REST_REASON_MAX_LENGTH]
    if not reason:
        await message.answer("Введите причину текстом.")
        return
    await repo.edit_rest_record(conn, int(record["id"]), reason=reason)
    source = data.get("rest_source", "list")
    page = int(data.get("rest_page") or 0)
    if source not in ("list", "failed"):
        source, page = "list", 0
    await state.clear()
    await _rest_present_source(message, source, page)


@router.message(StateFilter(RestFlow.edit_both_reason), F.chat.type == ChatType.PRIVATE)
async def rest_edit_both_reason_input(message: Message, state: FSMContext) -> None:
    checked = await _rest_edit_common_check(message, state)
    if checked is None:
        return
    conn, data, record = checked
    reason = (message.text or "").strip()[: repo.REST_REASON_MAX_LENGTH]
    if not reason:
        await message.answer("Введите причину текстом.")
        return
    await state.update_data(
        rest_pending_reason=reason,
        rest_term_attempts=0,
        rest_deadline=int(time.time()) + repo.REST_FSM_TIMEOUT_SECONDS,
    )
    await state.set_state(RestFlow.edit_both_term)
    await message.answer(
        "Теперь новый срок возврата, например «2 часа» "
        "или «12.12 18:00»."
    )


async def _rest_edit_term_save(
    message: Message,
    state: FSMContext,
    data: dict[str, Any],
    record: Any,
    *,
    pending_reason: str | None,
) -> None:
    conn = get_conn()
    attempts = int(data.get("rest_term_attempts") or 0) + 1
    try:
        return_at = repo.parse_rest_return_at(message.text, allow_past=True)
    except ValueError as exc:
        if attempts >= repo.REST_TERM_MAX_ATTEMPTS:
            await state.clear()
            await message.answer(
                f"❌ {exc} После 3 попыток редактирование отменено."
            )
            return
        await state.update_data(rest_term_attempts=attempts)
        remaining = repo.REST_TERM_MAX_ATTEMPTS - attempts
        await message.answer(
            f"{exc} Попробуйте ещё раз (осталось {remaining})."
        )
        return
    record_id = int(record["id"])
    if return_at > int(time.time()):
        kwargs: dict[str, Any] = {"return_at": return_at}
        if pending_reason is not None:
            kwargs["reason"] = pending_reason
        await repo.edit_rest_record(conn, record_id, **kwargs)
    else:
        await state.update_data(
            rest_pending_return_at=return_at,
            rest_pending_reason=pending_reason,
        )
        await message.answer(
            "⚠️ Указанный срок уже в прошлом. Сохранить как просроченную?",
            reply_markup=_rest_overdue_keyboard(record_id),
        )
        return
    source = data.get("rest_source", "list")
    page = int(data.get("rest_page") or 0)
    if source not in ("list", "failed"):
        source, page = "list", 0
    await state.clear()
    await _rest_present_source(message, source, page)


@router.message(StateFilter(RestFlow.edit_term), F.chat.type == ChatType.PRIVATE)
async def rest_edit_term_input(message: Message, state: FSMContext) -> None:
    checked = await _rest_edit_common_check(message, state)
    if checked is None:
        return
    conn, data, record = checked
    await _rest_edit_term_save(
        message, state, data, record, pending_reason=None
    )


@router.message(StateFilter(RestFlow.edit_both_term), F.chat.type == ChatType.PRIVATE)
async def rest_edit_both_term_input(message: Message, state: FSMContext) -> None:
    checked = await _rest_edit_common_check(message, state)
    if checked is None:
        return
    conn, data, record = checked
    await _rest_edit_term_save(
        message,
        state,
        data,
        record,
        pending_reason=data.get("rest_pending_reason"),
    )


# --- /panel command -----------------------------------------------------------

@router.message(Command("panel"), F.chat.type == ChatType.PRIVATE)
async def cmd_panel(message: Message) -> None:
    """///panel — панель управления в зависимости от роли.

    Только в личных сообщениях с ботом.
    - Владелец (owner/co_owner) — полная панель: Тикеты, Отдых, Статистика,
      Объявления, Отчет, Управление админами.
    - Админ (admin) — упрощенная панель админа (без статистики и управления отдыхом других).
    - Если админа нет в таблице — доступ запрещен.
    """
    print(
        "PANEL HANDLER REACHED",
        "owner_router",
        getattr(message.from_user, "id", None),
        message.chat.type,
    )
    if message.from_user is None:
        return
    conn = get_conn()
    # Локальный импорт: handlers._legacy импортирует summons_handlers -> owner_handlers,
    # поэтому top-level import создаёт циклический импорт.
    from handlers._legacy import _resolve_admin

    admin = await _resolve_admin(conn, message.from_user.id, getattr(message.from_user, "username", None))
    role = str(_field(admin, "role") or "none") if admin else "none"

    print(f"PANEL DEBUG: user_id={message.from_user.id}, role={role}")

    if admin is None or role not in {"owner", "co_owner", "admin"}:
        await message.answer("⛔️ Эта команда доступна только администрации.")
        return

    # Determine panel text and keyboard based on role
    if role in {"owner", "co_owner"}:
        # Owner panel: full panel with tickets, rest, stats, and new features
        ticket = await repo.get_latest_open_ticket_for_user(conn, message.from_user.id)
        if ticket is not None:
            ref = str(_field(ticket, "public_ref") or "")
            panel_text = (
                f"👑 <b>ПАНЕЛЬ ВЛАДЕЛЬЦА</b>\n\n"
                f"💬 <b>Активный тикет:</b> #{ref}\n\n"
                "Выберите раздел ниже:"
            )
            markup = owner_panel_keyboard(has_active_ticket=True)
        else:
            panel_text = (
                f"👑 <b>ПАНЕЛЬ ВЛАДЕЛЬЦА</b>\n\n"
                "Активных тикетов нет. Выберите раздел ниже:"
            )
            markup = owner_panel_keyboard(has_active_ticket=False)
    else:
        # Admin panel: simplified (no statistics, no managing others' rest)
        panel_text = (
            f"⚙️ <b>ПАНЕЛЬ АДМИНА</b>\n\n"
            "Выберите раздел ниже:"
        )
        # Админская панель /panel: тикеты, личный пульт смены, обновление.
        markup = admin_panel_keyboard()

    await message.answer(panel_text, reply_markup=markup, parse_mode="HTML")


def owner_panel_keyboard(*, has_active_ticket: bool = False) -> InlineKeyboardMarkup:
    """Главная клавиатура панели владельца с расширенными разделами."""
    builder = InlineKeyboardBuilder()

    # Личный пульт доступен любому админу/совладельцу, включая стажера.
    builder.row(admin_shift_button())

    # Row 1: Тикеты и Отдых (всегда)
    builder.row(
        InlineKeyboardButton(text="📋 Тикеты", callback_data="owner:admins")
    )
    builder.row(
        InlineKeyboardButton(text="⏸️ Отдых", callback_data="rest:add")
    )

    # Row 2: Статистика и Управление админами (только для owner)
    builder.row(
        InlineKeyboardButton(text="📊 Статистика команды", callback_data="dash:team:0")
    )
    builder.row(
        InlineKeyboardButton(text="👥 Админы", callback_data="owner:admin_list")
    )

    # Row 3: Новые функции (только для owner)
    builder.row(
        InlineKeyboardButton(text="📢 Объявление", callback_data="owner:announce")
    )
    builder.row(
        InlineKeyboardButton(text="📊 Отчет сейчас", callback_data="owner:report_now")
    )

    # Row 4: Навигация
    builder.row(
        InlineKeyboardButton(text="⬅️ Назад", callback_data="owner:menu")
    )

    return builder.as_markup()
