"""Закрытая библиотека ресурсов для администраторов (/resources).

Модуль отвечает за:
- меню категорий и добавление ресурсов (FSM);
- просмотр ресурсов категории;
- отправку ресурса пользователю тикета от имени админа;
- удаление ресурсов с подтверждением.

Права: только активные admin/co_owner/owner из БД. Обычные пользователи
не проходят фильтр IsAdminCommandAllowed, поэтому /resources и кнопки
библиотеки для них не срабатывают.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Sequence
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import repositories as repo
from database import get_conn
from middleware import IsAdminCommandAllowed
from states import ResourcesStates
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="resources")

MAX_RESOURCE_LENGTH = 3500
PREVIEW_LENGTH = 120
ADMIN_ROLES = {"admin", "co_owner", "owner"}


# --- Клавиатуры и тексты ---


def _button(text: str, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def _back_keyboard(callback_data: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("↩️ Отмена", callback_data))
    return builder.as_markup()


def _categories_keyboard(
    categories: Sequence[Any],
    *,
    ticket_id: int,
    action: str,
    with_add: bool = False,
    cancel_back: str | None = None,
) -> InlineKeyboardMarkup:
    """Клавиатура категорий библиотеки.

    action = "cat" — показать ресурсы, "pick" — выбрать категорию для добавления.
    ticket_id = 0 — ресурсы не привязаны к тикету (режим /resources).
    """
    builder = InlineKeyboardBuilder()
    if with_add:
        builder.row(_button("➕ Добавить ресурс", "res:add"))
    for category in categories:
        category_id = _field(category, "id")
        name = _field(category, "name")
        if category_id is None or name is None:
            continue
        if not _field(category, "is_active", 1):
            continue
        builder.row(
            _button(
                f"🌀 {html.escape(str(name), quote=False)}",
                f"res:{action}:{int(category_id)}:{int(ticket_id)}",
            )
        )
    if cancel_back:
        builder.row(_button("↩️ Отмена", cancel_back))
    return builder.as_markup()


def _resources_keyboard(
    resources: Sequence[Any],
    *,
    category_id: int,
    ticket_id: int,
) -> InlineKeyboardMarkup:
    """Кнопки каждого ресурса: копирование текста и удаление."""
    builder = InlineKeyboardBuilder()
    for resource in resources:
        resource_id = _field(resource, "id")
        if resource_id is None:
            continue
        resource_id = int(resource_id)
        builder.row(
            _button(
                "📋 Копировать текст",
                f"res:copy:{resource_id}",
            )
        )
        builder.row(
            _button(
                "🗑️ Удалить",
                f"res:del:{resource_id}:{int(category_id)}:{int(ticket_id)}",
            )
        )
    builder.row(_button("⬅️ К категориям", f"res:cats:{int(ticket_id)}"))
    return builder.as_markup()


def _delete_confirm_keyboard(
    resource_id: int,
    category_id: int,
    ticket_id: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button(
            "🗑️ Удалить",
            f"res:del_confirm:{int(resource_id)}:{int(category_id)}:{int(ticket_id)}",
        )
    )
    builder.row(
        _button(
            "↩️ Отмена",
            f"res:cat:{int(category_id)}:{int(ticket_id)}",
        )
    )
    return builder.as_markup()


def _saved_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("📚 К библиотеке", "res:cats:0"))
    builder.row(_button("➕ Ещё ресурс", "res:add"))
    return builder.as_markup()


def _preview(text: str, limit: int = PREVIEW_LENGTH) -> str:
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def _resource_summary(resources: Sequence[Any]) -> str:
    lines = []
    for resource in list(resources)[:10]:
        content = _field(resource, "content") or ""
        lines.append(f"• {html.escape(_preview(str(content)), quote=False)}")
    remaining = len(resources) - 10
    if remaining > 0:
        lines.append(f"… и ещё {remaining}")
    return "\n".join(lines)


def _categories_text(ticket_id: int, ticket: Any | None) -> str:
    if ticket_id and ticket is not None:
        ref = html.escape(str(_field(ticket, "public_ref", "—")), quote=False)
        return f"📚 <b>Библиотека</b>\nВыберите категорию для тикета <b>{ref}</b>:"
    return "📚 <b>Библиотека ресурсов</b>\nВыберите категорию или добавьте новый ресурс."


def _list_text(category: Any, resources: Sequence[Any], ticket_id: int) -> str:
    name = html.escape(str(_field(category, "name")), quote=False)
    if not resources:
        return f"🌀 <b>{name}</b>\nВ этой категории пока нет ресурсов."
    header = f"🌀 <b>{name}</b>\nРесурсов: {len(resources)}"
    if ticket_id:
        header += "\nОтправьте нужный ресурс в тикет:"
    else:
        header += "\nВыберите ресурс, чтобы удалить:"
    return header + "\n\n" + _resource_summary(resources)


# --- Вспомогательные функции ---


def _callback_parts(callback: CallbackQuery) -> list[str]:
    return str(callback.data or "").split(":")


async def _safe_answer(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug(
            "Не удалось подтвердить callback %s",
            getattr(callback, "id", "?"),
            exc_info=True,
        )


async def _edit_callback(
    callback: CallbackQuery,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
) -> None:
    message = callback.message
    if message is None or not hasattr(message, "edit_text"):
        await _safe_answer(callback, "Сообщение устарело. Откройте /resources заново.")
        return
    try:
        await message.edit_text(text, reply_markup=markup)
    except Exception:
        logger.debug("Не удалось отредактировать сообщение библиотеки", exc_info=True)
        await _safe_answer(callback, "Сообщение устарело. Откройте /resources заново.")


async def _admin_from_callback(callback: CallbackQuery) -> Any | None:
    user = callback.from_user
    if user is None:
        return None
    try:
        conn = get_conn()
    except RuntimeError:
        return None
    admin = await repo.get_admin_by_tg_id(conn, int(user.id))
    if admin is None or not _field(admin, "is_active", 1):
        return None
    if _field(admin, "role") not in ADMIN_ROLES:
        return None
    return admin


async def _admin_from_message(message: Message) -> Any | None:
    user = message.from_user
    if user is None:
        return None
    try:
        conn = get_conn()
    except RuntimeError:
        return None
    admin = await repo.get_admin_by_tg_id(conn, int(user.id))
    if admin is None or not _field(admin, "is_active", 1):
        return None
    if _field(admin, "role") not in ADMIN_ROLES:
        return None
    return admin


async def _load_categories(
    ticket_id: int,
) -> tuple[Any | None, list[Any]]:
    """Возвращает (активный тикет или None, активные категории).

    Для закрытого/несуществующего тикета возвращает (None, []), чтобы вызывающий
    код не показал категории в привязке к неактивному тикету.
    """
    conn = get_conn()
    ticket = None
    if ticket_id:
        ticket = await repo.get_ticket_details(conn, ticket_id)
        if ticket is None or _field(ticket, "status") == "closed":
            return None, []
    categories = await repo.list_resource_categories(conn)
    return ticket, categories


# --- /resources: главное меню ---


@router.message(
    Command("resources"),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def resources_command(message: Message, state: FSMContext) -> None:
    """Открывает закрытую библиотеку. Доступно только админам в ЛС."""
    await state.clear()
    try:
        _, categories = await _load_categories(0)
    except RuntimeError:
        await message.answer("Бот временно не может получить доступ к базе. Попробуйте позже.")
        return
    await message.answer(
        _categories_text(0, None),
        reply_markup=_categories_keyboard(
            categories, ticket_id=0, action="cat", with_add=True
        ),
    )


# --- Добавление ресурса ---


@router.callback_query(F.data == "res:add", IsAdminCommandAllowed())
async def resources_add(callback: CallbackQuery, state: FSMContext) -> None:
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _safe_answer(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    try:
        _, categories = await _load_categories(0)
    except RuntimeError:
        await _safe_answer(callback, "Бот временно недоступен.", show_alert=True)
        return
    if not categories:
        await _safe_answer(
            callback, "Нет доступных категорий. Обратитесь к владельцу.", show_alert=True
        )
        return
    await state.set_state(ResourcesStates.waiting_content)
    await state.set_data({"category_id": None, "category_name": None})
    await _edit_callback(
        callback,
        "➕ <b>Добавление ресурса</b>\nВыберите категорию:",
        _categories_keyboard(
            categories,
            ticket_id=0,
            action="pick",
            cancel_back="res:cats:0",
        ),
    )


@router.callback_query(F.data.startswith("res:pick:"), IsAdminCommandAllowed())
async def resources_pick(callback: CallbackQuery, state: FSMContext) -> None:
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _safe_answer(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    parts = _callback_parts(callback)
    try:
        category_id = int(parts[2])
    except (IndexError, ValueError):
        await _safe_answer(callback, "Некорректная категория.", show_alert=True)
        return
    try:
        conn = get_conn()
        category = await repo.get_resource_category(conn, category_id)
    except RuntimeError:
        await _safe_answer(callback, "Бот временно недоступен.", show_alert=True)
        return
    if category is None or not _field(category, "is_active", 1):
        await state.clear()
        await _safe_answer(callback, "Категория недоступна.", show_alert=True)
        return
    await state.set_data(
        {"category_id": category_id, "category_name": _field(category, "name")}
    )
    await state.set_state(ResourcesStates.waiting_content)
    await _edit_callback(
        callback,
        f"✅ Категория: <b>{html.escape(str(_field(category, 'name')), quote=False)}</b>\n\n"
        f"Пришлите текст или ссылку ресурса следующим сообщением.\n"
        f"До {MAX_RESOURCE_LENGTH} символов. /cancel — отмена.",
        _back_keyboard("res:cats:0"),
    )


@router.message(
    Command("cancel"),
    StateFilter(ResourcesStates.waiting_content),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def resources_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    try:
        _, categories = await _load_categories(0)
    except RuntimeError:
        await message.answer("Бот временно недоступен.")
        return
    await message.answer(
        "Отмена.\n\n" + _categories_text(0, None),
        reply_markup=_categories_keyboard(
            categories, ticket_id=0, action="cat", with_add=True
        ),
    )


@router.message(
    StateFilter(ResourcesStates.waiting_content),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def resources_waiting_content(message: Message, state: FSMContext) -> None:
    admin = await _admin_from_message(message)
    if admin is None:
        await state.clear()
        return
    if message.text is None:
        await message.answer("Пришлите текст или ссылку ресурса сообщением.")
        return
    text = message.text.strip()
    if not text:
        await message.answer("Пустой ресурс не сохраняется. Пришлите текст.")
        return
    if text.startswith("/"):
        await state.clear()
        await message.answer("Отправка отменена. Команды не сохраняются как ресурсы.")
        return
    if len(text) > MAX_RESOURCE_LENGTH:
        await message.answer(
            f"Слишком длинный ресурс: {len(text)} символов. "
            f"Максимум {MAX_RESOURCE_LENGTH}. Отправьте текст заново."
        )
        return
    data = await state.get_data()
    try:
        category_id = int(data.get("category_id"))
    except (TypeError, ValueError):
        await state.clear()
        await message.answer("Категория не выбрана. Начните заново через /resources.")
        return
    try:
        conn = get_conn()
        category = await repo.get_resource_category(conn, category_id)
    except RuntimeError:
        await message.answer("Бот временно недоступен. Попробуйте позже.")
        return
    if category is None or not _field(category, "is_active", 1):
        await state.clear()
        await message.answer("Категория больше недоступна. Начните заново через /resources.")
        return
    resource = await repo.add_resource(
        conn,
        category=str(_field(category, "name")),
        content=text,
    )
    await state.clear()
    await message.answer(
        f"✅ Ресурс сохранён в категорию "
        f"«{html.escape(str(_field(category, 'name')), quote=False)}».\n"
        f"ID: {int(_field(resource, 'id'))}",
        reply_markup=_saved_keyboard(),
    )


# --- Списки категорий и ресурсов ---


@router.callback_query(F.data.startswith("res:cats:"), IsAdminCommandAllowed())
async def resources_categories(callback: CallbackQuery, state: FSMContext) -> None:
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _safe_answer(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    parts = _callback_parts(callback)
    try:
        ticket_id = int(parts[2])
    except (IndexError, ValueError):
        await _safe_answer(callback, "Некорректный тикет.", show_alert=True)
        return
    try:
        ticket, categories = await _load_categories(ticket_id)
    except RuntimeError:
        await _safe_answer(callback, "Бот временно недоступен.", show_alert=True)
        return
    if ticket_id and ticket is None:
        await _safe_answer(callback, "Тикет не найден или закрыт.", show_alert=True)
        return
    if ticket_id == 0:
        await state.clear()
    await _edit_callback(
        callback,
        _categories_text(ticket_id, ticket),
        _categories_keyboard(
            categories,
            ticket_id=ticket_id,
            action="cat",
            with_add=True,
        ),
    )


@router.callback_query(F.data.startswith("res:cat:"), IsAdminCommandAllowed())
async def resources_category(callback: CallbackQuery) -> None:
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _safe_answer(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    parts = _callback_parts(callback)
    try:
        category_id = int(parts[2])
        ticket_id = int(parts[3])
    except (IndexError, ValueError):
        await _safe_answer(callback, "Некорректный запрос.", show_alert=True)
        return
    try:
        conn = get_conn()
        category = await repo.get_resource_category(conn, category_id)
        if category is None or not _field(category, "is_active", 1):
            await _safe_answer(callback, "Категория недоступна.", show_alert=True)
            return
        ticket = None
        if ticket_id:
            ticket = await repo.get_ticket_details(conn, ticket_id)
            if ticket is None or _field(ticket, "status") == "closed":
                await _safe_answer(
                    callback, "Тикет не найден или закрыт.", show_alert=True
                )
                return
        resources = await repo.list_resources(
            conn, str(_field(category, "name"))
        )
    except RuntimeError:
        await _safe_answer(callback, "Бот временно недоступен.", show_alert=True)
        return
    await _edit_callback(
        callback,
        _list_text(category, resources, ticket_id),
        _resources_keyboard(
            resources, category_id=category_id, ticket_id=ticket_id
        ),
    )


# --- Копирование ресурса ---


@router.callback_query(F.data.startswith("res:copy:"), IsAdminCommandAllowed())
async def resources_copy(callback: CallbackQuery, bot: Bot) -> None:
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _safe_answer(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    parts = _callback_parts(callback)
    try:
        resource_id = int(parts[2])
    except (IndexError, ValueError):
        await _safe_answer(callback, "Некорректный запрос.", show_alert=True)
        return
    try:
        conn = get_conn()
        if not await repo.try_mark_callback_processed(conn, callback.id):
            await _safe_answer(callback, "Уже отправляю…")
            return
        resource = await repo.get_resource(conn, resource_id)
    except RuntimeError:
        await _safe_answer(callback, "Бот временно недоступен.", show_alert=True)
        return
    if resource is None:
        await _safe_answer(
            callback, "Ресурс не найден (возможно, его удалили).", show_alert=True
        )
        return

    text = (
        "📋 Текст скопирован из библиотеки. "
        "Ты можешь использовать его как основу для ответа.\n\n"
        f"{_field(resource, 'content')}"
    )
    try:
        await bot.send_message(chat_id=callback.from_user.id, text=text)
    except Exception:
        logger.exception(
            "Не удалось отправить ресурс в ЛС admin_id=%s resource_id=%s",
            int(_field(admin, "id")),
            resource_id,
        )
        await _safe_answer(
            callback,
            "Не удалось отправить в личные сообщения. "
            "Напишите боту в ЛС и попробуйте снова.",
            show_alert=True,
        )
        return
    await _safe_answer(callback, "Отправил текст в личные сообщения.")


# --- Удаление ресурсов ---


@router.callback_query(F.data.startswith("res:del:"), IsAdminCommandAllowed())
async def resources_delete_prompt(callback: CallbackQuery) -> None:
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _safe_answer(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    parts = _callback_parts(callback)
    try:
        resource_id = int(parts[2])
        category_id = int(parts[3])
        ticket_id = int(parts[4])
    except (IndexError, ValueError):
        await _safe_answer(callback, "Некорректный запрос.", show_alert=True)
        return
    try:
        conn = get_conn()
        resource = await repo.get_resource(conn, resource_id)
    except RuntimeError:
        await _safe_answer(callback, "Бот временно недоступен.", show_alert=True)
        return
    if resource is None:
        await _safe_answer(callback, "Ресурс уже удалён.", show_alert=True)
        return
    await _edit_callback(
        callback,
        "🗑️ <b>Удалить ресурс?</b>\n\n"
        f"{html.escape(_preview(str(_field(resource, 'content') or '')), quote=False)}",
        _delete_confirm_keyboard(resource_id, category_id, ticket_id),
    )


@router.callback_query(F.data.startswith("res:del_confirm:"), IsAdminCommandAllowed())
async def resources_delete_exec(callback: CallbackQuery) -> None:
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _safe_answer(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    parts = _callback_parts(callback)
    try:
        resource_id = int(parts[2])
        category_id = int(parts[3])
        ticket_id = int(parts[4])
    except (IndexError, ValueError):
        await _safe_answer(callback, "Некорректный запрос.", show_alert=True)
        return
    try:
        conn = get_conn()
        if not await repo.try_mark_callback_processed(conn, callback.id):
            await _safe_answer(callback, "Уже обрабатывается…")
            return
        deleted = await repo.delete_resource(conn, resource_id)
        if not deleted:
            await _safe_answer(callback, "Ресурс уже удалён.")
            return
        category = await repo.get_resource_category(conn, category_id)
        if category is None:
            await _safe_answer(callback, "Категория не найдена.", show_alert=True)
            return
        resources = await repo.list_resources(
            conn, str(_field(category, "name"))
        )
    except RuntimeError:
        await _safe_answer(callback, "Бот временно недоступен.", show_alert=True)
        return
    await _edit_callback(
        callback,
        _list_text(category, resources, ticket_id),
        _resources_keyboard(
            resources, category_id=category_id, ticket_id=ticket_id
        ),
    )


# --- Кнопка [📚 Библиотека] на карточке тикета ---


@router.callback_query(F.data.startswith("ticket:lib:"), IsAdminCommandAllowed())
async def ticket_library(callback: CallbackQuery) -> None:
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _safe_answer(callback, "⛔ Доступ запрещён.", show_alert=True)
        return
    parts = _callback_parts(callback)
    try:
        ticket_id = int(parts[2])
    except (IndexError, ValueError):
        await _safe_answer(callback, "Некорректный тикет.", show_alert=True)
        return
    try:
        conn = get_conn()
        ticket = await repo.get_ticket_details(conn, ticket_id)
        if ticket is None or _field(ticket, "status") == "closed":
            await _safe_answer(
                callback, "Тикет не найден или закрыт.", show_alert=True
            )
            return
        categories = await repo.list_resource_categories(conn)
    except RuntimeError:
        await _safe_answer(callback, "Бот временно недоступен.", show_alert=True)
        return
    message = callback.message
    if message is None or not hasattr(message, "answer"):
        await _safe_answer(
            callback, "Не удалось открыть библиотеку. Откройте тикет снова."
        )
        return
    try:
        await message.answer(
            f"📚 <b>Библиотека</b>\n"
            f"Тикет <b>{html.escape(str(_field(ticket, 'public_ref')), quote=False)}</b>.\n"
            "Выберите категорию:",
            reply_markup=_categories_keyboard(
                categories, ticket_id=ticket_id, action="cat"
            ),
        )
    except Exception:
        logger.exception("Не удалось открыть библиотеку для тикета %s", ticket_id)
        await _safe_answer(
            callback,
            "Не удалось открыть библиотеку. Проверьте права бота в группе.",
            show_alert=True,
        )
        return
    await _safe_answer(callback)