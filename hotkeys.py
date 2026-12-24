"""Персональные горячие клавиши (шаблоны ответов) администраторов в ЛС.

Модуль реализует команды /hotkeys (меню), /hotkey (интерактивное
создание/обновление в два шага), /del_hotkey (удаление по триггеру) и
добавление/изменение через меню. Использование в админ-группе находится в
handlers.admin_group_reply: там уже есть проверки тикета, доступа и режима
обучения, поэтому матчинг триггера вынесен в hotkeys.match_reply_hotkey,
а доставка и логирование — в существующем пути ответа пользователю.

Права: только активные admin/co_owner/owner из БД
(IsAdminCommandAllowed). Хоткеи строго привязаны к admins.id: чужой хоткей
нельзя открыть, изменить или удалить. Триггеры хранятся в casefold-регистре,
поэтому регистр ввода не важен.
"""

from __future__ import annotations

import html
import logging
from pathlib import Path
from typing import Any, Sequence

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InaccessibleMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import repositories as repo
from config import BASE_DIR, settings
from database import get_conn
from middleware import IsAdminCommandAllowed
from states import HotkeyStates
from utils import _field

logger = logging.getLogger("hotkeys")

_hotkey_file_handler: logging.FileHandler | None = None

router = Router(name="hotkeys")

PAGE_SIZE = 5
_HOTKEY_STATES = (
    HotkeyStates.waiting_trigger,
    HotkeyStates.waiting_content,
    HotkeyStates.editing_content,
    HotkeyStates.editing_trigger,
)


# --- Логирование изменений -------------------------------------------------


def _ensure_hotkey_logger() -> logging.Logger:
    """Добавляет файловый обработчик logs/hotkeys.log один раз."""
    global _hotkey_file_handler
    if _hotkey_file_handler is not None:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    path = Path(BASE_DIR) / "logs" / "hotkeys.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    )
    logger.addHandler(handler)
    _hotkey_file_handler = handler
    return logger


def _log_hotkey_action(
    action: str,
    *,
    admin_id: int,
    tg_id: int,
    trigger: str,
    content_length: int = 0,
    result: str = "ok",
    detail: str = "",
) -> None:
    """Пишет изменение хоткея в logs/hotkeys.log."""
    _ensure_hotkey_logger().info(
        "action=%s admin_id=%s tg_id=%s trigger=%r content_length=%s result=%s%s",
        action,
        int(admin_id),
        int(tg_id),
        trigger,
        int(content_length),
        result,
        f" detail={detail}" if detail else "",
    )


# --- Вспомогательные функции и клавиатуры ----------------------------------


def _button(text: str, callback_data: str) -> InlineKeyboardButton:
    """Кнопка с ограничением длины текста (Telegram: 30 символов)."""
    return InlineKeyboardButton(text=text[:30], callback_data=callback_data)


def _back_keyboard(callback_data: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("↩️ Отмена", callback_data))
    return builder.as_markup()


def _list_number(index: int) -> str:
    """Номер пункта списка: 1️⃣…9️⃣, дальше обычный номер."""
    if 1 <= index <= 9:
        return f"{index}️⃣"
    return f"{index}."


def _hotkey_preview(content: str, limit: int = 100) -> str:
    """Однострочный предпросмотр текста хоткея для списка."""
    flat = " ".join(str(content).split())
    if len(flat) > limit:
        flat = flat[:limit].rstrip() + "…"
    return html.escape(flat, quote=False)


def hotkeys_menu_text(
    hotkeys: Sequence[Any], *, page: int = 0
) -> str:
    """Текст панели /hotkeys: список только текущей страницы."""
    total_pages = max(1, (len(hotkeys) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    lines = ["📋 Ваши хоткеи:"]

    if not hotkeys:
        lines.append(
            "У вас пока нет хоткеев. Используйте /hotkey для создания."
        )
        return "\n".join(lines)

    start = page * PAGE_SIZE
    for offset, hotkey in enumerate(hotkeys[start:start + PAGE_SIZE], start=start):
        trigger = str(_field(hotkey, "trigger") or "")
        content = str(_field(hotkey, "content") or "")
        lines.append(
            f"{_list_number(offset + 1)} {html.escape(trigger, quote=False)} — "
            f"{_hotkey_preview(content)}"
        )

    lines.extend(
        [
            "",
            "✏️ — изменить текст, 🗑️ — удалить. /hotkey — создать.",
        ]
    )
    return "\n".join(lines)


def hotkeys_menu_keyboard(
    hotkeys: Sequence[Any], *, page: int = 0
) -> InlineKeyboardMarkup:
    """Клавиатура панели: действие для каждого хоткея и пагинация."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("➕ Добавить хоткей", "hk:add"))

    total_pages = max(1, (len(hotkeys) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE

    for offset, hotkey in enumerate(hotkeys[start:start + PAGE_SIZE], start=start):
        hotkey_id = _field(hotkey, "id")
        if hotkey_id is None:
            continue
        builder.row(
            _button("✏️ Изменить", f"hotkey_edit:{int(hotkey_id)}:{page}"),
            _button("🗑️ Удалить", f"hotkey_del:{int(hotkey_id)}:{page}"),
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(_button("⬅️ Назад", f"hotkey_list:{page - 1}"))
        nav.append(_button(f"{page + 1}/{total_pages}", f"hotkey_list:{page}"))
        if page + 1 < total_pages:
            nav.append(_button("Вперед ➡️", f"hotkey_list:{page + 1}"))
        builder.row(*nav)

    return builder.as_markup()


def _hotkey_card_text(hotkey: Any) -> str:
    """Карточка хоткея с предпросмотром текста (не длиннее 900 символов)."""
    trigger = str(_field(hotkey, "trigger") or "")
    content = str(_field(hotkey, "content") or "")
    preview = content if len(content) <= 900 else content[:900] + "\n…"
    return (
        f"✏️ <b>Хоткей</b> <code>{html.escape(trigger, quote=False)}</code>\n\n"
        f"<b>Текст:</b>\n{html.escape(preview, quote=False)}"
    )


def _hotkey_card_keyboard(hotkey_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("✏️ Текст", f"hk:edit_content:{int(hotkey_id)}"),
        _button("✏️ Триггер", f"hk:edit_trigger:{int(hotkey_id)}"),
    )
    builder.row(_button("🗑️ Удалить", f"hk:del:{int(hotkey_id)}"))
    builder.row(_button("⬅️ В список", "hk:list:0"))
    return builder.as_markup()


def _delete_confirm_keyboard(hotkey_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("🗑️ Удалить", f"hk:del_confirm:{int(hotkey_id)}"),
    )
    builder.row(_button("↩️ Отмена", "hk:list:0"))
    return builder.as_markup()


# --- Мелкие утилиты ---------------------------------------------------------


def _callback_id(data: str | None, index: int = 2) -> int | None:
    """Достаёт числовой id из callback_data вида hk:edit:12."""
    try:
        return int(str(data).split(":")[index])
    except (IndexError, TypeError, ValueError):
        return None


def _callback_page(data: str | None, index: int = 2) -> int:
    """Достаёт номер страницы из callback_data (hk:list:2, hotkey_edit:1:2)."""
    try:
        return max(0, int(str(data).split(":")[index]))
    except (IndexError, TypeError, ValueError):
        return 0


def _validate_content(text: str | None) -> tuple[str | None, str | None]:
    """Проверяет текст хоткея. Возвращает (content, error).

    Текст может начинаться с «/»: это обычный контент шаблона, а не команда.
    """
    if text is None:
        return None, "Нужен текст, а не фото или файл. Пришлите текст хоткея."
    content = text.strip()
    if not content:
        return None, "Пустой текст не сохраняется. Пришлите текст хоткея."
    if len(content) > repo.MAX_HOTKEY_CONTENT_LENGTH:
        return None, (
            f"Слишком длинный текст: {len(content)} символов. "
            f"Максимум {repo.MAX_HOTKEY_CONTENT_LENGTH}. "
            "Отправьте текст заново."
        )
    return content, None


async def _answer_callback(
    callback: CallbackQuery,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("Не удалось ответить на колбэк хоткея", exc_info=True)


async def _edit_callback(
    callback: CallbackQuery,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Редактирует сообщение с кнопками; если нельзя — отправляет новое."""
    message = callback.message
    if message is None:
        return
    if isinstance(message, InaccessibleMessage):
        await message.answer(text, reply_markup=markup)
        return
    try:
        await message.edit_text(text, reply_markup=markup)
    except Exception:
        logger.debug("Не удалось изменить сообщение хоткея", exc_info=True)
        try:
            await message.answer(text, reply_markup=markup)
        except Exception:
            logger.debug("Не удалось ответить сообщением хоткея", exc_info=True)


def _tg_id(message: Message) -> int:
    """Telegram ID отправителя сообщения (в хендлерах он должен быть)."""
    user = message.from_user
    if user is None:
        raise RuntimeError("Сообщение без отправителя")
    return int(user.id)


def _callback_tg_id(callback: CallbackQuery) -> int:
    """Telegram ID автора колбэка (в хендлерах он должен быть)."""
    user = callback.from_user
    if user is None:
        raise RuntimeError("Колбэк без отправителя")
    return int(user.id)


async def _admin_from_message(message: Message) -> Any | None:
    if message.from_user is None:
        return None
    try:
        conn = get_conn()
    except RuntimeError:
        return None
    return await repo.get_admin_by_tg_id(conn, int(message.from_user.id))


async def _admin_from_callback(callback: CallbackQuery) -> Any | None:
    if callback.from_user is None:
        return None
    try:
        conn = get_conn()
    except RuntimeError:
        return None
    return await repo.get_admin_by_tg_id(conn, int(callback.from_user.id))


async def match_reply_hotkey(message: Message, admin: Any) -> Any | None:
    """Возвращает хоткей, если это reply в админ-группе и текст начинается с триггера админа.

    Триггер — первое слово сообщения (например, «!привет» в тексте
    «!привет дополнительный текст»). Без reply, вне админ-группы или без
    совпадения возвращает None, чтобы сообщение прошло как обычный ответ.
    """
    if message.reply_to_message is None or message.text is None:
        return None
    if message.chat is None or int(message.chat.id) != int(settings.admin_group_id):
        return None
    stripped = message.text.strip()
    if not stripped:
        return None
    first_token = stripped.split(maxsplit=1)[0]
    if not first_token.startswith("!"):
        return None
    try:
        return await repo.get_hotkey_by_trigger(
            get_conn(), int(admin["id"]), first_token
        )
    except (RuntimeError, ValueError):
        return None


def log_hotkey_usage(
    *,
    admin_id: int,
    tg_id: int,
    trigger: str,
    ticket_id: int,
    content_length: int,
    result: str = "deleted",
) -> None:
    """Пишет использование хоткея в logs/hotkeys.log."""
    _ensure_hotkey_logger().info(
        "action=use admin_id=%s tg_id=%s trigger=%r ticket_id=%s content_length=%s result=%s",
        int(admin_id),
        int(tg_id),
        trigger,
        int(ticket_id),
        int(content_length),
        result,
    )


# --- /hotkeys: меню --------------------------------------------------------


def _quick_cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("↩️ Отмена", "hk:quick_cancel"))
    return builder.as_markup()


async def _start_hotkey_dialog(message: Message, state: FSMContext) -> None:
    """Запускает интерактивное создание/обновление хоткея (2 шага)."""
    await state.clear()
    await state.set_state(HotkeyStates.waiting_trigger)
    await state.set_data(
        {
            "mode": "quick",
            "hotkey_id": None,
            "trigger": None,
        }
    )
    await message.answer(
        "📝 <b>Создание хоткея</b>\n\n"
        "Введите триггер (например, <code>!привет</code>):\n\n"
        "/cancel — отмена",
        reply_markup=_quick_cancel_keyboard(),
    )


@router.message(
    Command("add_hotkey"),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def add_hotkey_command(message: Message, state: FSMContext) -> None:
    """Короткий алиас: /add_hotkey без аргументов открывает диалог."""
    parts = (message.text or "").strip().split()
    if len(parts) > 1:
        await state.clear()
        await message.answer(
            "Теперь создание интерактивное: отправьте <code>/hotkey</code>. "
            "Бот спросит триггер и текст; текст можно писать многострочно.\n\n"
            "/cancel — отмена."
        )
        return
    await _start_hotkey_dialog(message, state)


@router.message(
    Command("hotkey"),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def hotkey_command(message: Message, state: FSMContext) -> None:
    """Интерактивное создание/обновление хоткея."""
    await _start_hotkey_dialog(message, state)


@router.message(
    Command("add"),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def add_shortcut_command(message: Message, state: FSMContext) -> None:
    """Алиас /hotkey."""
    await _start_hotkey_dialog(message, state)


@router.message(
    Command("del_hotkey"),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def del_hotkey_command(message: Message, state: FSMContext) -> None:
    """Простое удаление хоткея по триггеру: /del_hotkey !trigger."""
    await state.clear()
    parts = (message.text or "").strip().split()
    if len(parts) != 2:
        await message.answer(
            "Использование: <code>/del_hotkey !триггер</code>\n"
            "Пример: <code>/del_hotkey !привет</code>"
        )
        return
    try:
        trigger = repo.normalize_hotkey_trigger(parts[1])
    except ValueError:
        await message.answer(
            "Некорректный триггер. Он должен начинаться с «!», быть одним "
            "словом и длиной 2–64 символа."
        )
        return

    admin = await _admin_from_message(message)
    if admin is None:
        await message.answer("⛔ Доступ запрещён.")
        return

    try:
        existing = await repo.get_hotkey_by_trigger(
            get_conn(), int(admin["id"]), trigger
        )
    except RuntimeError:
        await message.answer("Бот временно недоступен. Попробуйте позже.")
        return

    if existing is None:
        await message.answer(
            f"Хоткей <code>{html.escape(trigger, quote=False)}</code> не найден."
        )
        return

    try:
        deleted = await repo.delete_hotkey(
            get_conn(), int(existing["id"]), int(admin["id"])
        )
    except Exception:
        logger.exception("Не удалось удалить хоткей командой /del_hotkey")
        await message.answer("Не удалось удалить хоткей. Попробуйте ещё раз.")
        return

    if not deleted:
        await message.answer("Хоткей не найден или принадлежит другому администратору.")
        return

    _log_hotkey_action(
        "delete_command",
        admin_id=int(admin["id"]),
        tg_id=_tg_id(message),
        trigger=str(existing["trigger"]),
        content_length=len(str(existing["content"])),
        result="deleted",
        detail="via /del_hotkey",
    )
    await message.answer(
        f"🗑️ Хоткей {html.escape(str(existing['trigger']), quote=False)} удален"
    )


@router.message(
    Command("hotkeys"),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def hotkeys_command(message: Message, state: FSMContext) -> None:
    """Открывает меню персональных хоткеев (только ЛС и только админы)."""
    await state.clear()
    admin = await _admin_from_message(message)
    if admin is None:
        await message.answer("⛔ Доступ запрещён.")
        return
    try:
        hotkeys = await repo.list_hotkeys(get_conn(), int(admin["id"]))
    except RuntimeError:
        await message.answer("Бот временно недоступен. Попробуйте позже.")
        return
    await message.answer(
        hotkeys_menu_text(hotkeys),
        reply_markup=hotkeys_menu_keyboard(hotkeys),
    )


@router.message(
    Command("cancel"),
    StateFilter(*_HOTKEY_STATES),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def hotkeys_cancel(message: Message, state: FSMContext) -> None:
    """Отменяет добавление, изменение или диалог /hotkey."""
    await state.clear()
    await message.answer("Отменено. /hotkeys — открыть меню.")


@router.callback_query(F.data == "hk:quick_cancel", IsAdminCommandAllowed())
async def hotkey_quick_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    """Отменяет диалог быстрого создания /hotkey."""
    await _answer_callback(callback)
    await state.clear()
    await _edit_callback(callback, "Отменено. /hotkeys — открыть меню.")


# --- Колбэки меню --------------------------------------------------------


async def _render_hotkeys_panel(callback: CallbackQuery, page: int) -> None:
    """Рендерит панель текущего админа (колбэк уже answered)."""
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    try:
        hotkeys = await repo.list_hotkeys(get_conn(), int(admin["id"]))
    except RuntimeError:
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    await _edit_callback(
        callback,
        hotkeys_menu_text(hotkeys, page=page),
        hotkeys_menu_keyboard(hotkeys, page=page),
    )


@router.callback_query(F.data.startswith("hk:list:"), IsAdminCommandAllowed())
async def hotkeys_list(callback: CallbackQuery, state: FSMContext) -> None:
    """Показывает страницу списка (совместимо со старыми кнопками)."""
    await _answer_callback(callback)
    await state.clear()
    await _render_hotkeys_panel(callback, _callback_page(callback.data))


@router.callback_query(F.data.startswith("hotkey_list:"), IsAdminCommandAllowed())
async def hotkey_panel(callback: CallbackQuery, state: FSMContext) -> None:
    """Панель хоткеев: показывает страницу списка."""
    await _answer_callback(callback)
    await state.clear()
    await _render_hotkeys_panel(callback, _callback_page(callback.data, 1))


@router.callback_query(F.data.startswith("hotkey_edit:"), IsAdminCommandAllowed())
async def hotkey_edit(callback: CallbackQuery, state: FSMContext) -> None:
    """Панель: начинает диалог изменения текста хоткея."""
    await _answer_callback(callback)
    hotkey_id = _callback_id(callback.data, 1)
    page = _callback_page(callback.data, 2)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await state.clear()
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    if hotkey_id is None:
        await state.clear()
        await _edit_callback(callback, "Некорректный хоткей.")
        return
    try:
        hotkey = await repo.get_hotkey(get_conn(), hotkey_id, int(admin["id"]))
    except RuntimeError:
        await state.clear()
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    if hotkey is None:
        await state.clear()
        await _edit_callback(
            callback, "Хоткей не найден или принадлежит другому администратору."
        )
        return

    trigger = str(hotkey["trigger"])
    await state.set_state(HotkeyStates.editing_content)
    await state.set_data(
        {
            "mode": "edit_content",
            "hotkey_id": hotkey_id,
            "trigger": trigger,
            "panel_page": page,
        }
    )
    await _edit_callback(
        callback,
        f"Введите новый текст для хоткея {html.escape(trigger, quote=False)}\n\n"
        f"Пришлите новый текст (до {repo.MAX_HOTKEY_CONTENT_LENGTH} символов).\n"
        "/cancel — отмена",
        _back_keyboard(f"hotkey_list:{page}"),
    )


@router.callback_query(F.data.startswith("hotkey_del:"), IsAdminCommandAllowed())
async def hotkey_delete_prompt(
    callback: CallbackQuery, state: FSMContext
) -> None:
    """Панель: запрос подтверждения удаления хоткея."""
    await _answer_callback(callback)
    hotkey_id = _callback_id(callback.data, 1)
    page = _callback_page(callback.data, 2)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await state.clear()
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    if hotkey_id is None:
        await state.clear()
        await _edit_callback(callback, "Некорректный хоткей.")
        return
    try:
        hotkey = await repo.get_hotkey(get_conn(), hotkey_id, int(admin["id"]))
    except RuntimeError:
        await state.clear()
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    if hotkey is None:
        await state.clear()
        await _edit_callback(
            callback, "Хоткей не найден или принадлежит другому администратору."
        )
        return

    builder = InlineKeyboardBuilder()
    builder.row(
        _button("Да", f"hotkey_del_confirm:{hotkey_id}:{page}"),
        _button("Нет", f"hotkey_list:{page}"),
    )
    await _edit_callback(
        callback,
        f"Удалить хоткей {html.escape(str(hotkey['trigger']), quote=False)}?\n\n"
        "Текст будет удалён безвозвратно.",
        builder.as_markup(),
    )


@router.callback_query(
    F.data.startswith("hotkey_del_confirm:"), IsAdminCommandAllowed()
)
async def hotkey_delete_confirm(
    callback: CallbackQuery, state: FSMContext
) -> None:
    """Панель: удаляет хоткей после подтверждения [Да]."""
    await _answer_callback(callback)
    hotkey_id = _callback_id(callback.data, 1)
    page = _callback_page(callback.data, 2)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await state.clear()
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    if hotkey_id is None:
        await state.clear()
        await _edit_callback(callback, "Некорректный хоткей.")
        return
    try:
        hotkey = await repo.get_hotkey(get_conn(), hotkey_id, int(admin["id"]))
    except RuntimeError:
        await state.clear()
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    if hotkey is None:
        await state.clear()
        try:
            hotkeys = await repo.list_hotkeys(get_conn(), int(admin["id"]))
        except RuntimeError:
            hotkeys = []
        await _edit_callback(
            callback,
            "Хоткей уже удалён.\n\n" + hotkeys_menu_text(hotkeys, page=page),
            hotkeys_menu_keyboard(hotkeys, page=page),
        )
        return

    try:
        deleted = await repo.delete_hotkey(
            get_conn(), hotkey_id, int(admin["id"])
        )
    except Exception:
        logger.exception("Не удалось удалить хоткей из панели")
        await state.clear()
        await _edit_callback(
            callback, "Не удалось удалить хоткей. Попробуйте ещё раз."
        )
        return
    if not deleted:
        await state.clear()
        await _edit_callback(callback, "Хоткей не найден.")
        return

    await state.clear()
    _log_hotkey_action(
        "delete",
        admin_id=int(admin["id"]),
        tg_id=_callback_tg_id(callback),
        trigger=str(hotkey["trigger"]),
        content_length=len(str(hotkey["content"])),
        result="deleted",
    )
    try:
        hotkeys = await repo.list_hotkeys(get_conn(), int(admin["id"]))
    except RuntimeError:
        hotkeys = []
    await _edit_callback(
        callback,
        "🗑️ Хоткей удалён.\n\n" + hotkeys_menu_text(hotkeys, page=page),
        hotkeys_menu_keyboard(hotkeys, page=page),
    )


@router.callback_query(F.data == "hk:add", IsAdminCommandAllowed())
async def hotkeys_add(callback: CallbackQuery, state: FSMContext) -> None:
    """Начинает добавление хоткея (шаг 1 — триггер)."""
    await _answer_callback(callback)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    await state.clear()
    await state.set_state(HotkeyStates.waiting_trigger)
    await state.set_data({"mode": "menu", "hotkey_id": None, "trigger": None})
    await _edit_callback(
        callback,
        "➕ <b>Новый хоткей</b>\n\n"
        "Шаг 1 из 2. Введите триггер, например <code>!привет</code>.\n"
        "Одно слово, начинается с «!», до 64 символов. Регистр не важен.\n\n"
        "/cancel — отмена",
        _back_keyboard("hk:cancel"),
    )


@router.callback_query(F.data == "hk:cancel", IsAdminCommandAllowed())
async def hotkeys_cancel_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Отменяет ввод и возвращает к меню."""
    await _answer_callback(callback)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    await state.clear()
    try:
        hotkeys = await repo.list_hotkeys(get_conn(), int(admin["id"]))
    except RuntimeError:
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    await _edit_callback(
        callback,
        hotkeys_menu_text(hotkeys),
        hotkeys_menu_keyboard(hotkeys),
    )


@router.callback_query(F.data.startswith("hk:edit:"), IsAdminCommandAllowed())
async def hotkeys_edit_prompt(callback: CallbackQuery, state: FSMContext) -> None:
    """Показывает карточку хоткея с действиями (только владельцу)."""
    await _answer_callback(callback)
    hotkey_id = _callback_id(callback.data, 2)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    if hotkey_id is None:
        await _edit_callback(callback, "Некорректный хоткей.")
        return
    try:
        hotkey = await repo.get_hotkey(
            get_conn(), hotkey_id, int(admin["id"])
        )
    except RuntimeError:
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    if hotkey is None:
        await _edit_callback(callback, "Хоткей не найден или принадлежит другому администратору.")
        return
    await state.clear()
    await _edit_callback(
        callback,
        _hotkey_card_text(hotkey),
        _hotkey_card_keyboard(hotkey_id),
    )


@router.callback_query(
    F.data.startswith("hk:edit_content:"), IsAdminCommandAllowed()
)
async def hotkeys_edit_content(callback: CallbackQuery, state: FSMContext) -> None:
    """Начинает изменение текста хоткея."""
    await _answer_callback(callback)
    hotkey_id = _callback_id(callback.data, 2)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    if hotkey_id is None:
        await _edit_callback(callback, "Некорректный хоткей.")
        return
    try:
        hotkey = await repo.get_hotkey(
            get_conn(), hotkey_id, int(admin["id"])
        )
    except RuntimeError:
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    if hotkey is None:
        await _edit_callback(callback, "Хоткей не найден или недоступен.")
        return
    await state.set_state(HotkeyStates.editing_content)
    await state.set_data(
        {
            "mode": "edit_content",
            "hotkey_id": hotkey_id,
            "trigger": str(hotkey["trigger"]),
        }
    )
    await _edit_callback(
        callback,
        "✏️ <b>Новый текст хоткея</b>\n\n"
        f"Триггер: <code>{html.escape(str(hotkey['trigger']), quote=False)}</code>\n\n"
        f"Пришлите новый текст (до {repo.MAX_HOTKEY_CONTENT_LENGTH} символов).\n"
        "/cancel — отмена",
        _back_keyboard(f"hk:edit:{hotkey_id}"),
    )


@router.callback_query(
    F.data.startswith("hk:edit_trigger:"), IsAdminCommandAllowed()
)
async def hotkeys_edit_trigger(callback: CallbackQuery, state: FSMContext) -> None:
    """Начинает изменение триггера хоткея."""
    await _answer_callback(callback)
    hotkey_id = _callback_id(callback.data, 2)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    if hotkey_id is None:
        await _edit_callback(callback, "Некорректный хоткей.")
        return
    try:
        hotkey = await repo.get_hotkey(
            get_conn(), hotkey_id, int(admin["id"])
        )
    except RuntimeError:
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    if hotkey is None:
        await _edit_callback(callback, "Хоткей не найден или недоступен.")
        return
    await state.set_state(HotkeyStates.editing_trigger)
    await state.set_data(
        {
            "mode": "edit_trigger",
            "hotkey_id": hotkey_id,
            "trigger": str(hotkey["trigger"]),
        }
    )
    await _edit_callback(
        callback,
        "✏️ <b>Новый триггер</b>\n\n"
        "Введите новый триггер, например <code>!thanks</code>.\n"
        "Одно слово, начинается с «!», до 64 символов. Регистр не важен.\n\n"
        "/cancel — отмена",
        _back_keyboard(f"hk:edit:{hotkey_id}"),
    )


@router.callback_query(F.data.startswith("hk:del:"), IsAdminCommandAllowed())
async def hotkeys_delete_prompt(callback: CallbackQuery, state: FSMContext) -> None:
    """Спрашивает подтверждение удаления."""
    await _answer_callback(callback)
    hotkey_id = _callback_id(callback.data, 2)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    if hotkey_id is None:
        await _edit_callback(callback, "Некорректный хоткей.")
        return
    try:
        hotkey = await repo.get_hotkey(
            get_conn(), hotkey_id, int(admin["id"])
        )
    except RuntimeError:
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    if hotkey is None:
        await _edit_callback(callback, "Хоткей не найден или недоступен.")
        return
    trigger = str(hotkey["trigger"])
    await _edit_callback(
        callback,
        "🗑️ <b>Удалить хоткей?</b>\n\n"
        f"Триггер: <code>{html.escape(trigger, quote=False)}</code>\n\n"
        "Сохранённый текст будет удалён безвозвратно.",
        _delete_confirm_keyboard(hotkey_id),
    )


@router.callback_query(
    F.data.startswith("hk:del_confirm:"), IsAdminCommandAllowed()
)
async def hotkeys_delete_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    """Удаляет хоткей владельца."""
    await _answer_callback(callback)
    hotkey_id = _callback_id(callback.data, 2)
    admin = await _admin_from_callback(callback)
    if admin is None:
        await _edit_callback(callback, "⛔ Доступ запрещён.")
        return
    if hotkey_id is None:
        await _edit_callback(callback, "Некорректный хоткей.")
        return
    try:
        hotkey = await repo.get_hotkey(
            get_conn(), hotkey_id, int(admin["id"])
        )
    except RuntimeError:
        await _edit_callback(callback, "Бот временно недоступен. Попробуйте позже.")
        return
    if hotkey is None:
        await state.clear()
        await _edit_callback(callback, "Хоткей уже удалён или недоступен.")
        return
    try:
        deleted = await repo.delete_hotkey(
            get_conn(), hotkey_id, int(admin["id"])
        )
    except Exception:
        logger.exception("Не удалось удалить хоткей")
        await _edit_callback(callback, "Не удалось удалить хоткей. Попробуйте ещё раз.")
        return
    if not deleted:
        await state.clear()
        await _edit_callback(callback, "Хоткей не найден.")
        return
    await state.clear()
    _log_hotkey_action(
        "delete",
        admin_id=int(admin["id"]),
        tg_id=_callback_tg_id(callback),
        trigger=str(hotkey["trigger"]),
        content_length=len(str(hotkey["content"])),
        result="deleted",
    )
    try:
        hotkeys = await repo.list_hotkeys(get_conn(), int(admin["id"]))
    except RuntimeError:
        hotkeys = []
    await _edit_callback(
        callback,
        "🗑️ Хоткей удалён.\n\n" + hotkeys_menu_text(hotkeys),
        hotkeys_menu_keyboard(hotkeys),
    )


# --- Ввод триггера и текста (добавление) --------------------------------


@router.message(
    StateFilter(HotkeyStates.waiting_trigger),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def hotkeys_waiting_trigger(message: Message, state: FSMContext) -> None:
    """Принимает триггер и проверяет его уникальность у админа."""
    if message.text is None:
        await message.answer(
            "Триггер должен быть текстом. Пришлите текстовое сообщение."
        )
        return
    try:
        trigger = repo.normalize_hotkey_trigger(message.text)
    except ValueError:
        await message.answer(
            "Некорректный триггер. Он должен начинаться с «!», быть одним "
            "словом и длиной 2–64 символа. Попробуйте снова."
        )
        return

    admin = await _admin_from_message(message)
    if admin is None:
        await state.clear()
        return
    try:
        existing = await repo.get_hotkey_by_trigger(
            get_conn(), int(admin["id"]), trigger
        )
    except RuntimeError:
        await message.answer("Бот временно недоступен. Попробуйте позже.")
        return

    data = await state.get_data()
    mode = str(data.get("mode") or "menu")
    if existing is not None and mode != "quick":
        await message.answer(
            f"Триггер <code>{html.escape(trigger, quote=False)}</code> уже "
            "используется вами. Выберите другой или измените существующий "
            "хоткей."
        )
        return

    await state.set_data(
        {
            "mode": mode,
            "hotkey_id": data.get("hotkey_id"),
            "trigger": trigger,
        }
    )
    await state.set_state(HotkeyStates.waiting_content)

    if mode == "quick":
        await message.answer(
            f"✅ Триггер: <code>{html.escape(trigger, quote=False)}</code>\n\n"
            "✍️ <b>Теперь введите текст ответа</b>.\n"
            "Можно использовать переносы строк и любой формат.\n"
            "Если триггер уже есть — текст будет обновлён.\n\n"
            "/cancel — отмена",
            reply_markup=_quick_cancel_keyboard(),
        )
    else:
        await message.answer(
            f"✅ Триггер: <code>{html.escape(trigger, quote=False)}</code>\n\n"
            f"Шаг 2 из 2. Введите текст ответа (до "
            f"{repo.MAX_HOTKEY_CONTENT_LENGTH} символов).\n"
            "/cancel — отмена"
        )


@router.message(
    StateFilter(HotkeyStates.waiting_content),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def hotkeys_waiting_content(message: Message, state: FSMContext) -> None:
    """Сохраняет хоткей после ввода текста (создание или обновление)."""
    data = await state.get_data()
    mode = str(data.get("mode") or "menu")
    content, error = _validate_content(message.text)
    if error is not None or content is None:
        await message.answer(error or "Некорректный текст.")
        return

    trigger = data.get("trigger")
    if not trigger:
        await state.clear()
        await message.answer(
            "Состояние потеряно. Начните заново через /hotkeys."
        )
        return

    admin = await _admin_from_message(message)
    if admin is None:
        await state.clear()
        return

    try:
        existing = await repo.get_hotkey_by_trigger(
            get_conn(), int(admin["id"]), str(trigger)
        )
    except RuntimeError:
        await message.answer("Бот временно недоступен. Попробуйте позже.")
        return

    try:
        if existing is not None:
            updated = await repo.update_hotkey_content(
                get_conn(),
                int(existing["id"]),
                int(admin["id"]),
                content,
            )
            if not updated:
                await state.clear()
                await message.answer(
                    "Хоткей не найден или принадлежит другому администратору. "
                    "/hotkeys — меню."
                )
                return
            action = "updated"
            hotkey_id = int(existing["id"])
            saved_trigger = str(existing["trigger"])
        else:
            row = await repo.add_hotkey(
                get_conn(),
                admin_id=int(admin["id"]),
                trigger=str(trigger),
                content=content,
            )
            action = "created"
            hotkey_id = int(row["id"])
            saved_trigger = str(row["trigger"])
    except ValueError:
        await state.clear()
        await message.answer(
            "Некорректные данные хоткея. Начните заново через /hotkeys."
        )
        return
    except Exception:
        logger.exception("Не удалось сохранить хоткей")
        await message.answer(
            "Не удалось сохранить хоткей. Попробуйте ещё раз."
        )
        return

    await state.clear()
    if mode == "quick":
        log_action = "upsert"
    elif action == "created":
        log_action = "add"
    else:
        log_action = "update_content"

    _log_hotkey_action(
        log_action,
        admin_id=int(admin["id"]),
        tg_id=_tg_id(message),
        trigger=saved_trigger,
        content_length=len(content),
        result=action,
        detail=f"hotkey_id={hotkey_id}",
    )

    if mode == "quick":
        suffix = "сохранен" if action == "created" else "обновлен"
        await message.answer(
            f"✅ Хоткей {html.escape(saved_trigger, quote=False)} успешно {suffix}!"
        )
        return

    try:
        hotkeys = await repo.list_hotkeys(get_conn(), int(admin["id"]))
    except RuntimeError:
        hotkeys = []
    await message.answer(
        f"✅ Хоткей <code>{html.escape(saved_trigger, quote=False)}</code> "
        f"{'сохранён' if action == 'created' else 'обновлён'}.",
        reply_markup=hotkeys_menu_keyboard(hotkeys),
    )


# --- Ввод нового текста/триггера (изменение) ---------------------------


@router.message(
    StateFilter(HotkeyStates.editing_content),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def hotkeys_editing_content(message: Message, state: FSMContext) -> None:
    """Обновляет текст существующего хоткея."""
    content, error = _validate_content(message.text)
    if error is not None or content is None:
        await message.answer(error or "Некорректный текст.")
        return

    data = await state.get_data()
    hotkey_id = data.get("hotkey_id")
    old_trigger = str(data.get("trigger") or "")
    panel_page = int(data.get("panel_page") or 0)
    if not isinstance(hotkey_id, int):
        await state.clear()
        await message.answer("Состояние потеряно. Начните заново через /hotkeys.")
        return

    admin = await _admin_from_message(message)
    if admin is None:
        await state.clear()
        return

    try:
        updated = await repo.update_hotkey_content(
            get_conn(), hotkey_id, int(admin["id"]), content
        )
    except ValueError:
        await state.clear()
        await message.answer(
            "Некорректный текст. Начните заново через /hotkeys."
        )
        return
    except Exception:
        logger.exception("Не удалось обновить текст хоткея")
        await message.answer(
            "Не удалось обновить хоткей. Попробуйте ещё раз."
        )
        return

    if not updated:
        await state.clear()
        await message.answer(
            "Хоткей не найден или принадлежит другому администратору. "
            "/hotkeys — меню."
        )
        return

    await state.clear()
    _log_hotkey_action(
        "update_content",
        admin_id=int(admin["id"]),
        tg_id=_tg_id(message),
        trigger=old_trigger,
        content_length=len(content),
        detail=f"hotkey_id={hotkey_id}",
    )
    try:
        hotkeys = await repo.list_hotkeys(get_conn(), int(admin["id"]))
    except RuntimeError:
        hotkeys = []
    await message.answer(
        f"✅ Текст хоткея {html.escape(old_trigger, quote=False)} обновлён.\n\n"
        + hotkeys_menu_text(hotkeys, page=panel_page),
        reply_markup=hotkeys_menu_keyboard(hotkeys, page=panel_page),
    )


@router.message(
    StateFilter(HotkeyStates.editing_trigger),
    F.chat.type == ChatType.PRIVATE,
    IsAdminCommandAllowed(),
)
async def hotkeys_editing_trigger(message: Message, state: FSMContext) -> None:
    """Меняет триггер существующего хоткея."""
    if message.text is None:
        await message.answer(
            "Триггер должен быть текстом. Пришлите текстовое сообщение."
        )
        return
    try:
        trigger = repo.normalize_hotkey_trigger(message.text)
    except ValueError:
        await message.answer(
            "Некорректный триггер. Он должен начинаться с «!», быть одним "
            "словом и длиной 2–64 символа. Попробуйте снова."
        )
        return

    data = await state.get_data()
    hotkey_id = data.get("hotkey_id")
    old_trigger = str(data.get("trigger") or "")
    if not isinstance(hotkey_id, int):
        await state.clear()
        await message.answer("Состояние потеряно. Начните заново через /hotkeys.")
        return

    admin = await _admin_from_message(message)
    if admin is None:
        await state.clear()
        return

    try:
        updated = await repo.update_hotkey_trigger(
            get_conn(), hotkey_id, int(admin["id"]), trigger
        )
    except ValueError:
        await state.clear()
        await message.answer(
            "Некорректный триггер. Начните заново через /hotkeys."
        )
        return
    except Exception:
        logger.exception("Не удалось обновить триггер хоткея")
        await message.answer(
            "Не удалось обновить хоткей. Попробуйте ещё раз."
        )
        return

    if not updated:
        await state.clear()
        await message.answer(
            "Триггер занят или хоткей не найден. Измените другой триггер "
            "или откройте хоткей снова. /hotkeys — меню."
        )
        return

    await state.clear()
    _log_hotkey_action(
        "update_trigger",
        admin_id=int(admin["id"]),
        tg_id=_tg_id(message),
        trigger=trigger,
        detail=f"old={old_trigger} hotkey_id={hotkey_id}",
    )
    try:
        hotkeys = await repo.list_hotkeys(get_conn(), int(admin["id"]))
    except RuntimeError:
        hotkeys = []
    await message.answer(
        f"✅ Триггер обновлён на <code>{html.escape(trigger, quote=False)}</code>.",
        reply_markup=hotkeys_menu_keyboard(hotkeys),
    )