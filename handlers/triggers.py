"""Триггеры вызова админов: слово в сообщении → уведомление админу.

Раздел доступен из панели (/dashboard) по кнопке «⚡️ Триггеры»
(callback ``owner:triggers``). Создание — пошаговый FSM:
слово → тип («Вызов админа») → @username / Telegram ID.

Глобальная проверка выполняется отдельным outer-middleware: сообщение не
перехватывается и доходит до обычной логики бота, но активный триггер
дополнительно присылает ЛС целевому админу.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

import repositories as repo
from database import get_conn
from handlers.owner_dashboard import (
    PANEL_KEYS,
    DashboardTimeoutMiddleware,
    _alive,
    _arm,
    _button,
    _cb_prepared,
    _render,
    _reply_actor,
    PanelReply,
)
from states import DashboardStates
from utils import _field, parse_tg_username

logger = logging.getLogger(__name__)
router = Router(name="triggers")

TRIGGER_TYPE_CALL_ADMIN = "call_admin"
WORD_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_]{2,64}$")
PAGE_SIZE = 5

INPUT_STATES_FOR_MIDDLEWARE = (
    DashboardStates.trigger_new_word,
    DashboardStates.trigger_new_type,
    DashboardStates.trigger_new_target,
)


# --- Тексты ----------------------------------------------------------------


def _trigger_word_text(error: str | None = None) -> str:
    lines = ["⚡️ НОВЫЙ ТРИГГЕР · шаг 1/3", ""]
    if error:
        lines.extend([f"❌ {error}", ""])
    lines.append("Введите слово, при появлении которого бот уведомит админа.")
    lines.append("Только буквы, цифры и «_», 2–64 символа, без пробелов.")
    lines.append("/cancel — отмена")
    return "\n".join(lines)


def _trigger_type_text(word: str) -> str:
    return "\n".join(
        [
            "⚡️ НОВЫЙ ТРИГГЕР · шаг 2/3",
            "",
            f"Слово: «{word}»",
            "",
            "Выберите тип вызова:",
            "⚡️ Вызов админа",
            "/cancel — отмена",
        ]
    )


def _trigger_target_text(error: str | None = None) -> str:
    lines = ["⚡️ НОВЫЙ ТРИГГЕР · шаг 3/3", ""]
    if error:
        lines.extend([f"❌ {error}", ""])
    lines.append("Укажите @username или Telegram ID админа, которого нужно вызвать.")
    lines.append("Пример: @admin или 123456789")
    lines.append("/cancel — отмена")
    return "\n".join(lines)


def _trigger_cancel_keyboard() -> Any:
    from aiogram.utils.keyboard import InlineKeyboardBuilder

    builder = InlineKeyboardBuilder()
    builder.row(_button("✖️ Отмена", "trg:menu"))
    return builder.as_markup()


def _trigger_type_keyboard() -> Any:
    from aiogram.utils.keyboard import InlineKeyboardBuilder

    builder = InlineKeyboardBuilder()
    builder.row(_button("⚡️ Вызов админа", "trg:type:call_admin"))
    builder.row(_button("✖️ Отмена", "trg:menu"))
    return builder.as_markup()


def _trigger_target_label(row: Any) -> str:
    username = _field(row, "target_username")
    if username:
        return f"@{str(username).lstrip('@')}"
    return f"ID {_field(row, 'target_tg_id')}"


def _triggers_keyboard(rows: list[Any], page: int, total_pages: int) -> Any:
    from aiogram.utils.keyboard import InlineKeyboardBuilder

    builder = InlineKeyboardBuilder()
    builder.row(_button("+ Добавить триггер", "trg:add"))
    for trigger in rows:
        trigger_id = int(_field(trigger, "id"))
        word = str(_field(trigger, "word"))
        is_active = bool(_field(trigger, "is_active", 1))
        mark = "⏸" if is_active else "▶"
        builder.row(
            _button(f"{mark} {word}", f"trg:toggle:{trigger_id}"),
            _button("🗑", f"trg:delete:{trigger_id}"),
        )
    nav: list[Any] = []
    if page > 0:
        nav.append(_button("◀️", f"trg:list:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(_button("▶️", f"trg:list:{page + 1}"))
    if nav:
        builder.row(*nav)
    builder.row(_button("⬅️ В меню", "dash:menu"))
    return builder.as_markup()


def _delete_confirm_keyboard(trigger_id: int, page: int) -> Any:
    from aiogram.utils.keyboard import InlineKeyboardBuilder

    builder = InlineKeyboardBuilder()
    builder.row(_button("🗑 Удалить", f"trg:delete_ok:{trigger_id}"))
    builder.row(_button("↩️ Отмена", f"trg:list:{page}"))
    return builder.as_markup()


# --- Рендер списка --------------------------------------------------------


async def _render_triggers(
    state: FSMContext,
    bot: Bot,
    *,
    notice: str | None = None,
    page: int | None = None,
) -> None:
    data = await state.get_data()
    triggers = await repo.list_admin_triggers(get_conn())
    total_pages = max(1, (len(triggers) + PAGE_SIZE - 1) // PAGE_SIZE)
    if page is None:
        page = int(data.get("trg_page") or 0)
    page = max(0, min(int(page), total_pages - 1))
    rows = triggers[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    lines = ["⚡️ ТРИГГЕРЫ ВЫЗОВА АДМИНОВ", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append(f"Всего: {len(triggers)} · страница {page + 1}/{total_pages}")
    lines.append("")
    if not rows:
        lines.append("Триггеров пока нет.")
        lines.append("Нажмите «+ Добавить триггер», чтобы создать вызов по слову.")
    else:
        for offset, trigger in enumerate(rows, start=page * PAGE_SIZE + 1):
            mark = "🟢" if bool(_field(trigger, "is_active", 1)) else "⚫"
            lines.append(
                f"{offset}. {mark} «{_field(trigger, 'word')}» → "
                f"{_trigger_target_label(trigger)}"
            )
    lines.append("")
    lines.append("Триггер срабатывает, когда слово встречается в сообщении.")

    await state.set_state(DashboardStates.triggers_list)
    await state.update_data(trg_page=page)
    await _render(
        state,
        bot,
        "\n".join(lines),
        _triggers_keyboard(rows, page, total_pages),
    )


async def _panel_clean(data: dict[str, Any]) -> dict[str, Any]:
    """Сохраняет идентификаторы панели и поля текущего триггера."""
    clean = {key: data[key] for key in PANEL_KEYS if key in data}
    for key in ("trigger_word", "trigger_type", "trg_page"):
        if key in data:
            clean[key] = data[key]
    return clean


# --- Создание --------------------------------------------------------------


def _validate_word(raw: str) -> str:
    word = str(raw or "").strip()
    if not WORD_RE.fullmatch(word):
        raise ValueError(
            "Слово должно быть 2–64 символа: только буквы, цифры и «_», без пробелов."
        )
    return word


async def _resolve_target(
    bot: Bot, raw: str
) -> tuple[int | None, str | None]:
    """Возвращает (telegram_id, username) для @username или числового ID."""
    value = str(raw or "").strip()
    if not value:
        return None, None
    if value.lstrip("@").isdigit():
        return int(value.lstrip("@")), None
    username = parse_tg_username(value)
    if username:
        try:
            chat = await bot.get_chat(f"@{username}")
            return int(chat.id), username
        except Exception:
            logger.debug("get_chat(%s) failed, fallback to admins", username)
    try:
        admin = await repo.get_admin_by_telegram_username(
            get_conn(), value.lstrip("@")
        )
    except Exception:
        admin = None
    if admin is not None:
        return int(admin["tg_user_id"]), _field(admin, "telegram_username")
    return None, None


@router.callback_query(F.data.in_({"owner:triggers", "dash:triggers"}))
async def cb_triggers_open(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    _, data = prepared
    await callback.answer()
    await state.set_data(await _panel_clean(data))
    await _render_triggers(state, bot, page=0)


@router.callback_query(F.data == "trg:add")
async def cb_triggers_add(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    _, data = prepared
    await callback.answer()
    clean = await _panel_clean(data)
    await state.set_data(clean)
    await state.set_state(DashboardStates.trigger_new_word)
    await _arm(state)
    await _render(state, bot, _trigger_word_text(), _trigger_cancel_keyboard())


@router.callback_query(F.data.startswith("trg:type:"))
async def cb_trigger_type(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    _, data = prepared
    if await state.get_state() != DashboardStates.trigger_new_type:
        await callback.answer("Сессия устарела. Откройте раздел снова.", show_alert=True)
        return
    await callback.answer()
    word = str(data.get("trigger_word") or "")
    if not word:
        await state.set_data(await _panel_clean(data))
        await state.set_state(DashboardStates.triggers_list)
        await _render_triggers(state, bot, notice="Сначала введите слово.")
        return
    clean = await _panel_clean(data)
    clean["trigger_word"] = word
    clean["trigger_type"] = TRIGGER_TYPE_CALL_ADMIN
    await state.set_data(clean)
    await state.set_state(DashboardStates.trigger_new_target)
    await _arm(state, trigger_word=word, trigger_type=TRIGGER_TYPE_CALL_ADMIN)
    await _render(state, bot, _trigger_target_text(), _trigger_cancel_keyboard())


@router.callback_query(F.data == "trg:menu")
async def cb_triggers_menu(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    _, data = prepared
    await callback.answer()
    await state.set_data(await _panel_clean(data))
    await _render_triggers(state, bot, page=int(data.get("trg_page") or 0))


@router.callback_query(F.data.startswith("trg:list:"))
async def cb_triggers_list(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    _, data = prepared
    try:
        page = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        page = 0
    await callback.answer()
    await state.set_data(await _panel_clean(data))
    await _render_triggers(state, bot, page=page)


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.trigger_new_word),
    ~F.text.startswith("/cancel"),
)
async def trigger_new_word(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    try:
        word = _validate_word(message.text or "")
    except ValueError as exc:
        await _render(
            state, bot, _trigger_word_text(error=str(exc)), _trigger_cancel_keyboard()
        )
        return
    admin = await _reply_actor(state, message)
    if admin is None:
        await state.clear()
        return
    if await repo.find_admin_trigger_by_word_ci(get_conn(), word) is not None:
        await _render(
            state,
            bot,
            _trigger_word_text(error="Такое слово уже используется."),
            _trigger_cancel_keyboard(),
        )
        return
    clean = await _panel_clean(data)
    clean["trigger_word"] = word
    clean["trigger_type"] = TRIGGER_TYPE_CALL_ADMIN
    await state.set_data(clean)
    await state.set_state(DashboardStates.trigger_new_type)
    await _arm(state, trigger_word=word, trigger_type=TRIGGER_TYPE_CALL_ADMIN)
    await _render(state, bot, _trigger_type_text(word), _trigger_cancel_keyboard())


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.trigger_new_target),
    ~F.text.startswith("/cancel"),
)
async def trigger_new_target(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    word = str(data.get("trigger_word") or "")
    if not word:
        await state.set_data(await _panel_clean(data))
        await state.set_state(DashboardStates.triggers_list)
        await _render_triggers(state, bot, notice="Сначала введите слово.")
        return
    admin = await _reply_actor(state, message)
    if admin is None:
        await state.clear()
        return
    target_tg_id, username = await _resolve_target(bot, message.text or "")
    if target_tg_id is None:
        await _render(
            state,
            bot,
            _trigger_target_text(
                error="Не удалось найти пользователя. Введите @username или числовой Telegram ID."
            ),
            _trigger_cancel_keyboard(),
        )
        return
    try:
        await repo.create_admin_trigger(
            get_conn(),
            word=word,
            target_tg_id=target_tg_id,
            target_username=username,
            trigger_type=TRIGGER_TYPE_CALL_ADMIN,
        )
    except Exception:
        logger.exception("Не удалось создать триггер %s", word)
        await _render(
            state,
            bot,
            _trigger_target_text(error="Не удалось сохранить триггер."),
            _trigger_cancel_keyboard(),
        )
        return
    await repo.log_admin_activity(get_conn(), int(admin["id"]), "other")
    await _delete_reply(message)
    await state.set_data(await _panel_clean(data))
    await state.set_state(DashboardStates.triggers_list)
    await _render_triggers(
        state,
        bot,
        notice=f"Триггер «{word}» → {_trigger_target_label({'target_username': username, 'target_tg_id': target_tg_id})} создан.",
    )


async def _delete_reply(message: Message) -> None:
    bot = getattr(message, "bot", None)
    if bot is not None:
        try:
            await bot.delete_message(
                chat_id=int(message.chat.id), message_id=int(message.message_id)
            )
        except Exception:
            logger.debug("Не удалось удалить Reply-сообщение триггера")


# --- Управление списком ----------------------------------------------------


@router.callback_query(F.data.startswith("trg:toggle:"))
async def cb_trigger_toggle(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    try:
        trigger_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный триггер.", show_alert=True)
        return
    trigger = await repo.get_admin_trigger(get_conn(), trigger_id)
    if trigger is None:
        await callback.answer("Триггер не найден.", show_alert=True)
        return
    await callback.answer()
    await repo.set_admin_trigger_active(
        get_conn(), trigger_id, not bool(_field(trigger, "is_active", 1))
    )
    await repo.log_admin_activity(get_conn(), int(admin["id"]), "other")
    await state.set_data(await _panel_clean(data))
    page = int(data.get("trg_page") or 0)
    await _render_triggers(
        state,
        bot,
        notice="Триггер обновлён.",
        page=page,
    )


@router.callback_query(F.data.startswith("trg:delete:"))
async def cb_trigger_delete(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    _, data = prepared
    try:
        trigger_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный триггер.", show_alert=True)
        return
    trigger = await repo.get_admin_trigger(get_conn(), trigger_id)
    if trigger is None:
        await callback.answer("Триггер не найден.", show_alert=True)
        return
    await callback.answer()
    page = int(data.get("trg_page") or 0)
    await state.set_data(await _panel_clean(data))
    await _render(
        state,
        bot,
        "\n".join(
            [
                "🗑 УДАЛИТЬ ТРИГГЕР?",
                "",
                f"Слово: {_field(trigger, 'word')}",
                f"Админ: {_trigger_target_label(trigger)}",
                "",
                "Действие необратимо.",
            ]
        ),
        _delete_confirm_keyboard(trigger_id, page),
    )


@router.callback_query(F.data.startswith("trg:delete_ok:"))
async def cb_trigger_delete_confirm(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    try:
        trigger_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный триггер.", show_alert=True)
        return
    trigger = await repo.get_admin_trigger(get_conn(), trigger_id)
    if trigger is None:
        await callback.answer("Триггер не найден.", show_alert=True)
        return
    await callback.answer()
    await repo.delete_admin_trigger(get_conn(), trigger_id)
    await repo.log_admin_activity(get_conn(), int(admin["id"]), "other")
    await state.set_data(await _panel_clean(data))
    await _render_triggers(
        state,
        bot,
        notice=f"Триггер «{_field(trigger, 'word')}» удалён.",
        page=int(data.get("trg_page") or 0),
    )


# --- Глобальная проверка сообщений -----------------------------------------


def _word_matches(text: str, word: str) -> bool:
    try:
        return (
            re.search(
                rf"(?<!\w){re.escape(word)}(?!\w)",
                text,
                re.IGNORECASE,
            )
            is not None
        )
    except re.error:
        return word.casefold() in text.casefold()


def _message_link(chat_id: int, message_id: int) -> str | None:
    raw = str(int(chat_id))
    if not raw.startswith("-100"):
        return None
    internal = raw[4:]
    return f"https://t.me/c/{internal}/{int(message_id)}"


async def notify_admin_triggers(message: Message, bot: Bot) -> int:
    """Присылает ЛС по всем активным триггерам, встреченным в сообщении."""
    if message.from_user is None or message.from_user.is_bot:
        return 0
    text = str(message.text or "")
    if not text or text.startswith("/"):
        return 0
    conn = get_conn()
    triggers = await repo.list_active_admin_triggers(conn)
    if not triggers:
        return 0

    author = message.from_user.full_name or message.from_user.username or "пользователь"
    if message.from_user.username:
        author = f"{author} (@{message.from_user.username})"
    excerpt = text[:200]
    link = _message_link(int(message.chat.id), int(message.message_id))
    chat_title = getattr(message.chat, "title", None) or "личный чат"
    sent = 0
    for trigger in triggers:
        word = str(_field(trigger, "word"))
        if not _word_matches(text, word):
            continue
        target_id = int(_field(trigger, "target_tg_id"))
        body = (
            "🔔 Вызов админа по триггеру\n\n"
            f"Слово: «{word}»\n"
            f"Автор: {author}\n"
            f"Чат: {chat_title}\n"
            f"Сообщение: «{excerpt}»\n"
        )
        if link:
            body += f"\nОткрыть сообщение: {link}\n"
        try:
            await bot.send_message(target_id, body)
            sent += 1
        except Exception:
            logger.warning(
                "Не удалось уведомить админа %s по триггеру %s",
                target_id,
                word,
                exc_info=True,
            )
    return sent


class AdminTriggerMiddleware(BaseMiddleware):
    """Outer-middleware: уведомляет по триггерам, но не перехватывает сообщение."""

    async def __call__(self, handler: Any, event: Any, data: dict[str, Any]) -> Any:
        if isinstance(event, Message) and data.get("bot") is not None:
            state = data.get("state")
            try:
                current = await state.get_state() if state is not None else None
            except Exception:
                current = None
            if current not in INPUT_STATES_FOR_MIDDLEWARE:
                try:
                    await notify_admin_triggers(event, data["bot"])
                except Exception:
                    logger.warning("[TRIGGERS] middleware failed", exc_info=True)
        return await handler(event, data)


# Таймаут ввода панели должен работать и в разделе триггеров.
router.message.outer_middleware(DashboardTimeoutMiddleware())
router.callback_query.outer_middleware(DashboardTimeoutMiddleware())