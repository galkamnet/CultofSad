"""Панель владельца: команды управления администраторами (только ЛС, только OWNER_IDS)."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Mapping
from typing import Any

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, StateFilter
from aiogram.filters.base import Filter as BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import repositories as repo
from config import settings
from database import get_conn
from models import format_display_tag, is_valid_display_tag
from states import OwnerPanel

logger = logging.getLogger(__name__)

router = Router(name="owner")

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
        lines.append(
            f"👤 ID: {tg_user_id} | Тег: {format_display_tag(tag)} | Роль: {role}{inactive_label} | Кат.: {categories_label}"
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
    builder.row(_button("👥 Администрация", "owner:admins"))
    builder.row(_button("🏷 Управление тегами", "owner:tags"))
    builder.row(_button("📂 Категории", "owner:cats"))
    builder.row(_button("🔒 Безопасность", "owner:security"))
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
    builder.row(_button("⬅️ В главное меню", "owner:menu"))
    return builder.as_markup()


def _admin_detail_keyboard(admin: Any) -> InlineKeyboardMarkup:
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
    builder.row(_button("⬅️ К списку", "owner:admins"))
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


def _admin_detail_text(admin: Any, category_names: Any) -> str:
    names = [name for name in (category_names or []) if name]
    return (
        f"👤 Администратор {format_display_tag(_field(admin, 'display_tag'))}\n"
        f"ID: {_field(admin, 'tg_user_id')}\n"
        f"Роль: {_field(admin, 'role')}\n"
        f"Статус: {'активен' if _field(admin, 'is_active', 1) else 'деактивирован'}\n"
        f"На отдыхе: {'да' if _field(admin, 'is_on_vacation') else 'нет'}\n"
        f"Категории: {', '.join(names) if names else '—'}\n"
        f"Создан: {_field(admin, 'created_at') or '—'}"
    )


def _category_detail_text(category: Any) -> str:
    return (
        f"📂 {_field(category, 'name')}\n"
        f"Slug: {_field(category, 'slug')}\n"
        f"Статус: {'активна' if _field(category, 'is_active', 1) else 'выключена'}\n"
        f"Системная: {'да' if _field(category, 'is_system_reserved') else 'нет'}"
    )


@router.message(Command("add_admin"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter())
async def cmd_add_admin(message: Message) -> None:
    """/add_admin <tg_id> <tag> — добавляет администратора (по умолчанию в universal)."""
    parts = (message.text or "").split()
    if len(parts) != 3:
        await message.answer("Использование: /add_admin <tg_id> <tag>")
        return
    tg_user_id = _parse_tg_id(parts[1])
    tag = parts[2]
    if tg_user_id is None:
        await message.answer("Ошибка: tg_id должен быть числом.")
        return
    if not _is_valid_tag(tag):
        await message.answer(
            "Ошибка: тег должен быть 1–30 символов: буквы, цифры и символы _ - ."
        )
        return

    conn = get_conn()
    if await repo.get_admin_by_tg_id(conn, tg_user_id) is not None:
        await message.answer(f"Админ с ID {tg_user_id} уже есть в базе.")
        return
    if await repo.get_admin_by_display_tag(conn, tag) is not None:
        await message.answer(f"Тег {format_display_tag(tag)} уже занят.")
        return

    try:
        admin = await repo.create_admin(conn, tg_user_id=tg_user_id, display_tag=tag, role="admin")
    except sqlite3.IntegrityError:
        await conn.rollback()
        await message.answer("Не удалось добавить админа: запись уже существует.")
        return

    universal = await repo.get_category_by_slug(conn, "universal")
    if universal is not None:
        await repo.insert_admin_categories(conn, _field(admin, "id"), [_field(universal, "id")])

    await message.answer(f"✅ Админ {format_display_tag(tag)} (ID: {tg_user_id}) добавлен.")


@router.message(Command("set_cats"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter())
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


@router.message(Command("list_admins"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter())
async def cmd_list_admins(message: Message) -> None:
    """/list_admins — список админов с категориями."""
    conn = get_conn()
    rows = await repo.list_admins_with_categories(conn)
    if not rows:
        await message.answer("Админов пока нет.")
        return
    all_names = {_field(row, "name") for row in await repo.list_categories(conn)}
    await message.answer(_format_admin_list(rows, all_names))


@router.message(Command("del_admin"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter())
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


@router.message(Command("panel", "owner"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter())
async def cmd_panel(message: Message) -> None:
    """/panel — главное меню inline-панели владельца."""
    await message.answer("Панель владельца\nВыберите раздел:", reply_markup=_main_keyboard())


@router.message(
    Command("add_admin", "set_cats", "list_admins", "del_admin", "panel", "owner"),
    F.chat.type == ChatType.PRIVATE,
)
async def owner_access_denied(message: Message) -> None:
    """Ответ для не-владельцев, пытающихся открыть команды панели."""
    await message.answer("⛔ Access Denied")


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
    await _edit_callback(callback, "Панель владельца\nВыберите раздел:", _main_keyboard())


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
        await _edit_callback(callback, "Администратор не найден.", _back_keyboard("owner:admins"))
        return
    names = await _admin_category_names(conn, admin_id)
    await _edit_callback(
        callback,
        _admin_detail_text(admin, names),
        _admin_detail_keyboard(admin),
    )


async def _render_admin_categories(callback: CallbackQuery, conn: Any, admin_id: int) -> None:
    admin = await repo.get_admin_by_id(conn, admin_id)
    if admin is None:
        await _edit_callback(callback, "Администратор не найден.", _back_keyboard("owner:admins"))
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
    await _edit_callback(
        callback,
        _category_detail_text(category),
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


@router.callback_query(F.data.startswith("owner:"))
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
    try:
        if action == "menu":
            await state.clear()
            await _render_main(callback)
        elif action == "admins":
            await _render_admins(callback, conn)
        elif action == "add_admin":
            await state.set_data({})
            await state.set_state(OwnerPanel.waiting_admin_tg_id)
            await _edit_callback(
                callback,
                "Введите Telegram ID нового администратора:",
                _back_keyboard("owner:admins"),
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
                await _edit_callback(callback, message_text, _back_keyboard("owner:admins"))
                return
            await state.clear()
            await _render_admins(callback, conn)
            await _answer_callback(callback, message_text)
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
                await _edit_callback(callback, "Администратор не найден.", _back_keyboard("owner:admins"))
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


@router.message(StateFilter(OwnerPanel.waiting_admin_tg_id), F.chat.type == ChatType.PRIVATE)
async def owner_add_tg_id_input(message: Message, state: FSMContext) -> None:
    conn = await _panel_input_conn(message, state)
    if conn is None:
        return
    parts = (message.text or "").split()
    tg_user_id = _parse_tg_id(parts[0]) if len(parts) == 1 else None
    if tg_user_id is None:
        await message.answer("Ошибка: введите только Telegram ID числом.")
        return
    if await repo.get_admin_by_tg_id(conn, tg_user_id) is not None:
        await message.answer("Такой администратор уже есть в базе.")
        return
    await state.update_data(pending_admin_tg_id=tg_user_id)
    await state.set_state(OwnerPanel.waiting_admin_tag)
    await message.answer("Введите тег нового администратора:")


@router.message(StateFilter(OwnerPanel.waiting_admin_tag), F.chat.type == ChatType.PRIVATE)
async def owner_add_tag_input(message: Message, state: FSMContext) -> None:
    conn = await _panel_input_conn(message, state)
    if conn is None:
        return
    tag = (message.text or "").strip()
    if not _is_valid_tag(tag):
        await message.answer("Ошибка: тег должен быть 1–30 символов: буквы, цифры и символы _ - .")
        return
    if await repo.get_admin_by_display_tag(conn, tag) is not None:
        await message.answer(f"Тег {format_display_tag(tag)} уже занят.")
        return
    await state.update_data(pending_admin_tag=tag)
    await state.set_state(OwnerPanel.waiting_admin_role)
    await message.answer("Выберите роль:", reply_markup=_roles_keyboard())


@router.message(StateFilter(OwnerPanel.waiting_admin_role), F.chat.type == ChatType.PRIVATE)
async def owner_add_role_input(message: Message, state: FSMContext) -> None:
    if await _panel_input_conn(message, state) is None:
        return
    await message.answer("Выберите роль кнопкой ниже:", reply_markup=_roles_keyboard())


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
