"""Панель владельца: команды управления администраторами (только ЛС, только OWNER_IDS)."""

from __future__ import annotations

import logging
import re
import sqlite3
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
from middleware import IsAdminCommandAllowed
from models import format_display_tag, is_valid_display_tag
from norm_report import run_weekly_norm_report
from states import MentionTriggerStates, OwnerPanel, OwnerStatsMenu
from trigger_handlers import refresh_trigger_cache
from utils import _field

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


@router.message(Command("add_admin"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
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


@router.message(Command("panel", "owner"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter(), IsAdminCommandAllowed())
async def cmd_panel(message: Message, state: FSMContext) -> None:
    """/panel — главное меню inline-панели владельца."""
    await state.clear()
    await message.answer("◼ Панель владельца\nВыберите раздел:", reply_markup=_main_keyboard())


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
    await _edit_callback(callback, "◼ Панель владельца\nВыберите раздел:", _main_keyboard())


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
    builder.row(_button("📊 Статистика администрации", "owner:stats"))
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
    # В существующей сводке нет отдельного счётчика закрытых тикетов;
    # tickets_taken — единственный тикетный показатель за период.
    total_tickets = _sum_owner_stat(summary, "tickets_taken")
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
        f"🎫 Закрыто тикетов: {total_tickets}",
        # В существующей статистике не отслеживается время первого ответа,
        # поэтому по требованию не добавляем новые расчёты — показываем «—».
        "⏱️ Ср. время ответа: — мин",
        f"🔝 Топ-3: {top_text}",
    ]
    return "\n".join(lines)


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
    """📊 /owner_stats — сводная статистика команды по выбранному периоду."""
    if state is not None:
        await state.clear()
    await _render_owner_stats_menu(message)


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
    try:
        await _render_owner_stats_report(callback, conn, period)
    except Exception:
        logger.exception("Ошибка сводной статистики команды, period=%s", period)
        await _answer_callback(callback, "Не удалось получить статистику.", show_alert=True)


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
            await state.set_state(OwnerPanel.waiting_admin_tg_id)
            await _edit_callback(
                callback,
                "Введите Telegram ID нового администратора:",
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
            period = parts[2] if len(parts) > 2 and parts[2] in STATS_PERIOD_LABELS else "all_time"
            await state.set_state(OwnerStatsMenu.menu)
            await state.update_data(stats_period=period)
            await _render_stats_menu(callback, conn, period)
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
