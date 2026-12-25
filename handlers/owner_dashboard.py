"""Единая панель управления (Dashboard) для админ-группы.

Паттерн «одно живое сообщение»: все разделы и навигация — edit_message_text /
edit_message_reply_markup одного сообщения на администратора. Данные вводятся
Reply-ом на это сообщение; FSM-хранилище ключуется (chat_id, user_id), поэтому
два админа в одной группе работают в разных сессиях. Сбой редактирования не
создаёт новое сообщение — панель остаётся той же.

Вход: /dashboard в админ-группе. Старый /panel_admin закомментирован;
/panel в ЛС — отдельная приватная панель владельца и на групповую панель
не влияет.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from aiogram.enums import ChatType
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.filters.base import Filter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from anti_spam import apply_spam_limits
import repositories as repo
import runtime
import security
from config import OWNER_TIMEZONE, settings
from dashboard_service import get_dashboard_data
from database import get_conn
from dnd_handlers import parse_dnd_duration
from rewards import format_earned_rewards_block, format_reward_date
from schedule_routing import (
    DAY_KEYS,
    DAY_LABELS,
    ScheduleError,
    format_schedule,
    format_schedule_human,
    parse_intervals_text,
    parse_schedule,
)
from models import is_valid_display_tag
from states import DashboardStates
from utils import _field, parse_tg_username

logger = logging.getLogger("dashboard")
router = Router(name="dashboard")


def deprecated(message: str):
    """Помечает функцию/объект как устаревший, не удаляя код.

    Используется для старых обработчиков, которые остаются ради
    совместимости в течение ~2 недель после релиза.
    """

    def decorator(func):
        func.__deprecated__ = message  # type: ignore[attr-defined]
        return func

    return decorator

INPUT_TIMEOUT_SECONDS = 5 * 60
PAGE_SIZE = 5
OWNER_NOTES_PAGE_SIZE = 5
OWNER_NOTE_PREVIEW_LIMIT = 160
TEAM_PAGE_SIZE = 3
AUDIT_PAGE_SIZE = 10
MAX_TEXT = 4000

INPUT_STATES = (
    DashboardStates.hotkey_new_trigger,
    DashboardStates.hotkey_new_content,
    DashboardStates.hotkey_edit_trigger,
    DashboardStates.hotkey_edit_content,
    DashboardStates.schedule_intervals,
    DashboardStates.admin_add_username,
    DashboardStates.admin_role,
    DashboardStates.settings_value,
    DashboardStates.trigger_new_word,
    DashboardStates.trigger_new_type,
    DashboardStates.trigger_new_target,
    DashboardStates.notes_new,
)

PANEL_KEYS = (
    "admin_id",
    "tg_user_id",
    "panel_chat_id",
    "panel_message_id",
    "panel_private",
)

# Актуальный id сообщения панели для (chat_id, user_id). Нужен фильтру Reply,
# чтобы принимать ответ только на свою панель и не перехватывать ответы на карточки.
_PANELS: dict[tuple[int, int], int] = {}

_PERIOD_SQL = {
    "day": "datetime('now','start of day')",
    "week": "datetime('now','-6 days','start of day')",
    "month": "datetime('now','start of month')",
    "all_time": "1=1",
}
_PERIOD_LABELS = {
    "day": "День",
    "week": "Неделя",
    "month": "Месяц",
    "all_time": "Весь период",
}
_ROLE_LABELS = {"owner": "Владелец", "co_owner": "Совладелец", "admin": "Администратор"}

# Глобальные настройки, которые могут менять владелец из панели.
# Значения хранятся в bot_state и применяются к работающему анти-спаму без рестарта.
SETTING_SPECS: dict[str, dict[str, Any]] = {
    "spam_max_tickets": {
        "label": "Лимит тикетов",
        "hint": "1–20",
        "minimum": 1,
        "maximum": 20,
        "unit": "шт.",
    },
    "spam_window_minutes": {
        "label": "Окно учёта",
        "hint": "1–1440",
        "minimum": 1,
        "maximum": 1440,
        "unit": "мин",
    },
    "spam_block_minutes": {
        "label": "Блокировка",
        "hint": "1–1440",
        "minimum": 1,
        "maximum": 1440,
        "unit": "мин",
    },
}
SETTING_BOT_KEYS = {key: f"dash:setting:{key}" for key in SETTING_SPECS}
SETTING_DEFAULTS = {
    "spam_max_tickets": settings.spam_max_tickets,
    "spam_window_minutes": settings.spam_window_minutes,
    "spam_block_minutes": settings.spam_block_duration_minutes,
}


# --- Утилиты ----------------------------------------------------------------


def _button(text: str, callback_data: str) -> InlineKeyboardButton:
    """Кнопка с ограничениями Telegram: 30 символов текста, 64 байта data."""
    return InlineKeyboardButton(
        text=text[:30] or "•",
        callback_data=callback_data[:64],
    )


def _input_cancel_keyboard() -> InlineKeyboardMarkup:
    """Кнопка отмены в шагах ввода Reply (все подразделы обязаны иметь «Назад»)."""
    builder = InlineKeyboardBuilder()
    builder.row(_button("✖️ Отмена", "dash:menu"))
    return builder.as_markup()


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    value = str(text)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _conn():
    return get_conn()


def _role_label(role: str | None) -> str:
    return _ROLE_LABELS.get(str(role), str(role or "—"))


def _is_owner(admin: Any) -> bool:
    """Владелец: роль owner в БД либо tg-id из OWNER_IDS (env-bootstrap)."""
    if admin is None:
        return False
    try:
        tg_id = int(_field(admin, "tg_user_id"))
    except (TypeError, ValueError):
        return False
    if tg_id in {int(x) for x in settings.owner_ids}:
        return True
    return str(_field(admin, "role")) == "owner"


def _msk_hhmm(value: Any) -> str:
    """HH:MM по Москве из UTC-строки БД (naive)."""
    if not value:
        return "—"
    text = str(value).strip()
    try:
        parsed = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text[:16]
    return (parsed + timedelta(hours=3)).strftime("%H:%M")


def _relative_time(value: Any) -> str:
    """Сколько времени назад случилось действие (БД хранит UTC-наивные строки)."""
    if not value:
        return "нет данных"
    text = str(value).strip()
    try:
        parsed = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text[:16]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    seconds = int((now - parsed).total_seconds())
    if seconds < 60:
        return "только что"
    if seconds < 3600:
        return f"{seconds // 60} мин назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч назад"
    return f"{seconds // 86400} д назад"


async def _system_stats(conn: Any) -> dict[str, Any]:
    """Снимок цифр для корня панели: состав команды и очередь тикетов."""
    active = await repo.count_active_admins(conn)
    resting = await repo.count_rest_resting(conn)
    dnd = await repo.count_dnd_active(conn)
    return {
        "in_service": max(0, active - resting - dnd),
        "active": active,
        "resting": resting,
        "dnd": dnd,
        "open_tickets": await repo.count_open_tickets(conn),
        "critical_tickets": await repo.count_critical_open_tickets(conn),
        "last_activity": await repo.last_admin_activity_at(conn),
    }


async def _delete_message(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        logger.debug("Не удалось удалить сообщение %s", getattr(message, "message_id", "?"))


async def _delete_message_id(bot: Bot, chat_id: int, message_id: int) -> None:
    """Best-effort удаление сообщения (например, Reply-админа после сохранения)."""
    try:
        await bot.delete_message(chat_id=int(chat_id), message_id=int(message_id))
    except Exception:
        logger.debug("Не удалось удалить сообщение %s в chat=%s", message_id, chat_id)


async def _delete_reply(message: Message) -> None:
    """Убирает Reply-админа из чата после успешного сохранения (best-effort)."""
    bot = getattr(message, "bot", None)
    if bot is not None:
        await _delete_message_id(bot, message.chat.id, message.message_id)
    else:
        await _delete_message(message)


async def _reply_actor(state: FSMContext, message: Message) -> Any | None:
    """Возвращает админа, которому принадлежит FSM-состояние, и только ему.

    Reply-обработчики не полагаются на то, что отправитель «выглядит как админ»:
    состояние хранит admin_id, а сверяется tg_user_id отправителя и активность.
    """
    data = await state.get_data()
    if message.from_user is None:
        return None
    admin_id = data.get("admin_id")
    if not admin_id:
        return None
    admin = await repo.get_admin_by_id(_conn(), int(admin_id))
    if admin is None or not _field(admin, "is_active", 1):
        return None
    if int(admin["tg_user_id"]) != int(message.from_user.id):
        return None
    return admin


async def _edit_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
) -> int | None:
    """Редактирует панель; при невозможности — отправляет новое сообщение.

    Возвращает id актуального сообщения панели или None, если не удалось.
    """
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=_clip(text),
            reply_markup=keyboard,
        )
        return int(message_id)
    except TelegramAPIError as exc:
        if "message is not modified" in str(exc).lower():
            return int(message_id)
        logger.warning(
            "Не удалось обновить панель %s/%s (новое сообщение не создаём): %s",
            chat_id,
            message_id,
            exc,
        )
        return None
    except Exception:
        logger.exception("Не удалось обновить панель %s/%s", chat_id, message_id)
        return None


def _panel_only(data: dict[str, Any]) -> dict[str, Any]:
    return {key: data[key] for key in PANEL_KEYS if key in data}


async def _render(
    state: FSMContext,
    bot: Bot,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
) -> None:
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    message_id = data.get("panel_message_id")
    if not chat_id or not message_id:
        logger.warning("Панель без panel_message_id: пропускаю рендер")
        return
    new_id = await _edit_message(
        bot, int(chat_id), int(message_id), text, keyboard
    )
    if new_id and new_id != int(message_id):
        if data.get("tg_user_id"):
            _PANELS[(int(chat_id), int(data["tg_user_id"]))] = int(new_id)
        await state.update_data(panel_message_id=new_id)


async def _arm(state: FSMContext, **fields: Any) -> None:
    """Включает состояние ожидания с таймаутом 5 минут."""
    data = await state.get_data()
    data.update(fields)
    data["deadline"] = time.time() + INPUT_TIMEOUT_SECONDS
    await state.set_data(data)


async def _alive(
    state: FSMContext, bot: Bot, *, chat_id: int
) -> bool:
    """True, если таймаута нет; иначе сбрасывает панель в главное меню."""
    data = await state.get_data()
    deadline = data.get("deadline")
    if deadline is None or time.time() < float(deadline):
        return True
    admin = None
    if data.get("admin_id"):
        admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.main)
    if admin is not None:
        text, keyboard = await render_owner_dashboard(
            ChatType.PRIVATE if data.get("panel_private") else "group",
            admin,
            notice="⏱ Время ввода истекло. Начните действие заново.",
        )
        await _render(state, bot, text, keyboard)
    logger.info(
        "[DASHBOARD] таймаут chat=%s user=%s", chat_id, data.get("admin_id")
    )
    return False


async def _open_main(
    state: FSMContext, bot: Bot, *, notice: str | None = None
) -> None:
    data = await state.get_data()
    admin = None
    if data.get("admin_id"):
        admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if admin is None:
        await state.clear()
        return
    await state.set_state(DashboardStates.main)
    await state.set_data(_panel_only(data))
    text, keyboard = await render_owner_dashboard(
        ChatType.PRIVATE if data.get("panel_private") else "group",
        admin,
        notice=notice,
    )
    await _render(state, bot, text, keyboard)


async def _render_main(
    state: FSMContext,
    bot: Bot,
    admin: Any,
    *,
    notice: str | None = None,
    private: bool = False,
) -> None:
    text, keyboard = await render_owner_dashboard(
        ChatType.PRIVATE if private else "group",
        admin,
        notice=notice,
    )
    await _render(state, bot, text, keyboard)


async def _cb_prepared(
    callback: CallbackQuery, state: FSMContext
) -> tuple[Any, dict[str, Any]] | None:
    """Проверяет админа и что колбэк относится к его текущей панели."""
    if callback.from_user is None:
        return None
    admin = await repo.get_admin_by_tg_id(_conn(), callback.from_user.id)
    if admin is None or not _field(admin, "is_active", 1):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return None
    data = await state.get_data()
    message = callback.message
    if message is None:
        await callback.answer("Панель устарела. Откройте /dashboard.", show_alert=True)
        return None
    if int(data.get("panel_chat_id") or 0) != int(message.chat.id) or int(
        data.get("panel_message_id") or 0
    ) != int(message.message_id):
        await callback.answer("Панель устарела. Откройте /dashboard.", show_alert=True)
        await state.clear()
        return None
    # Групповое /dashboard не всегда пишет admin_id в состояние; без этого
    # reply-триггеры не могут определить, кому принадлежит сессия.
    await state.update_data(
        admin_id=int(admin["id"]), tg_user_id=int(admin["tg_user_id"])
    )
    data = await state.get_data()
    return admin, data


class PanelReply(Filter):
    """Ответ именно на текущее сообщение панели вызывающего (не на карточку)."""

    async def __call__(self, message: Message) -> bool:
        if message.from_user is None or message.reply_to_message is None:
            return False
        panel_id = _PANELS.get((int(message.chat.id), int(message.from_user.id)))
        if not panel_id:
            return False
        return int(message.reply_to_message.message_id) == int(panel_id)


class DashboardTimeoutMiddleware(BaseMiddleware):
    """Сбрасывает ожидание Reply, если не было действий дольше 5 минут.

    Проверяем на любом апдейте роутера (Reply, кнопка, команда), а не только
    в обработчиках ввода: иначе «простаивающая» панель жила бы бесконечно.
    /dashboard и /cancel пропускаем — они должны явно перезапустить/закрыть поток.
    """

    async def __call__(self, handler, event, data):
        state = data.get("state")
        bot = data.get("bot")
        if not isinstance(state, FSMContext) or not isinstance(bot, Bot):
            return await handler(event, data)
        try:
            if await state.get_state() not in INPUT_STATES:
                return await handler(event, data)

            fsm_data = await state.get_data()
            deadline = fsm_data.get("deadline")
            if deadline is None or time.time() < float(deadline):
                return await handler(event, data)

            text = getattr(event, "text", None) or ""
            if isinstance(event, Message) and (
                text.startswith("/cancel") or text.startswith("/dashboard")
            ):
                return await handler(event, data)

            admin_id = fsm_data.get("admin_id")
            admin = (
                await repo.get_admin_by_id(_conn(), int(admin_id))
                if admin_id
                else None
            )
            chat_id = fsm_data.get("panel_chat_id")
            message_id = fsm_data.get("panel_message_id")

            await state.set_data(_panel_only(fsm_data))
            await state.set_state(DashboardStates.main)
            if admin is not None and chat_id and message_id:
                text, keyboard = await render_owner_dashboard(
                    ChatType.PRIVATE
                    if fsm_data.get("panel_private")
                    else "group",
                    admin,
                    notice="⏱ Время ввода истекло. Начните действие заново.",
                )
                await _render(state, bot, text, keyboard)

            if isinstance(event, CallbackQuery):
                try:
                    await event.answer("⏱ Время ввода истекло.")
                except Exception:
                    pass
            elif isinstance(event, Message):
                reply = event.reply_to_message
                if (
                    reply is not None
                    and chat_id
                    and message_id
                    and int(reply.message_id) == int(message_id)
                ):
                    await _delete_message_id(
                        bot, int(chat_id), int(reply.message_id)
                    )
            logger.info(
                "[DASHBOARD] таймаут chat=%s user=%s",
                chat_id,
                fsm_data.get("tg_user_id"),
            )
            return None
        except Exception:
            logger.exception("[DASHBOARD] middleware timeout failed")
            return await handler(event, data)


router.message.outer_middleware(DashboardTimeoutMiddleware())
router.callback_query.outer_middleware(DashboardTimeoutMiddleware())


class PanelScopeMiddleware(BaseMiddleware):
    """Серверная проверка области: /panel и управление — только ЛС владельцу.

    Админы (в т.ч. совладельцы) не должны открывать панель управления в ЛС
    или на старых групповых сообщениях: /dashboard в группе — read-only.
    """

    async def __call__(self, handler, event, data):
        callback = event if isinstance(event, CallbackQuery) else None
        if callback is None or callback.from_user is None:
            return await handler(event, data)
        callback_data = callback.data or ""
        # Панель/дашборд — только dash:/owner_note; групповое дашборд — dash:group:.
        # Остальные модули (RP, help, тикеты, триггеры) не должны блокироваться
        # проверкой прав панели: они обслуживают свои роутеры.
        if callback_data.startswith("dash:group:"):
            return await handler(event, data)
        if not (callback_data.startswith("dash:") or callback_data.startswith("owner_note")):
            return await handler(event, data)
        admin = await repo.get_admin_by_tg_id(_conn(), callback.from_user.id)
        if admin is None or not _field(admin, "is_active", 1):
            await callback.answer("⛔ Доступ запрещён.", show_alert=True)
            return None
        if not _is_owner(admin):
            await callback.answer("Используйте /dashboard в группе.", show_alert=True)
            return None
        if callback.message is not None and callback.message.chat.type != ChatType.PRIVATE:
            await callback.answer(
                "Управление доступно в ЛС: откройте /panel.", show_alert=True
            )
            return None
        return await handler(event, data)


router.callback_query.outer_middleware(PanelScopeMiddleware())


# --- Тексты ----------------------------------------------------------------


def _private_cabinet_text(admin: Any, *, notice: str | None = None) -> str:
    """Личный кабинет в ЛС: у владельца — безопасность, у админа — инструменты."""
    owner = _is_owner(admin)
    dnd_active = bool(_field(admin, "is_dnd_active", 0)) and bool(
        _field(admin, "dnd_until")
    )
    title = (
        "👑 ЛИЧНЫЙ КАБИНЕТ ВЛАДЕЛЬЦА"
        if owner
        else "⚙️ ЛИЧНЫЙ КАБИНЕТ АДМИНА"
    )
    header = (
        "🛡️ БЕЗОПАСНОСТЬ И УПРАВЛЕНИЕ:"
        if owner
        else "🧰 РАБОЧИЕ ИНСТРУМЕНТЫ:"
    )
    lines = [title, ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append(f"👤 {_display_mention(admin)} | {'🟠 В DND' if dnd_active else '🟢 Активен'}")
    lines.append(
        f"🤖 Бот: {'⏸ Пауза (тех. работы)' if runtime.is_paused() else '🟢 Активен'}"
    )
    lines.append("")
    lines.append(header)
    lines.append("Выберите действие:")
    return "\n".join(lines)


def _private_keyboard(admin: Any) -> InlineKeyboardMarkup:
    """Клавиатура личного кабинета: без групповой статистики и управления командой."""
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("💾 Создать бэкап", "dash:security:backup"),
        _button("📜 Логи входов", "dash:security:logs"),
    )
    builder.row(
        _button("🚨 SOS / Тишина", "owner:sos_stop"),
        _button("▶️ Запустить", "owner:sos_start"),
    )
    builder.row(
        _button("🏷️ Сменить мой тег", "owner:my_tag"),
        _button("👥 Добавить админа", "dash:mgmt:add"),
    )
    if _is_owner(admin):
        builder.row(
            _button("📒 Мои заметки", "owner_notes"),
            _button("ℹ️ О боте", "owner:about"),
        )
    else:
        builder.row(_button("ℹ️ О боте", "owner:about"))
    builder.row(
        _button("📝 Шаблоны", "dash:hk:list:0"),
        _button("⚡️ Триггеры", "owner:triggers"),
    )
    return builder.as_markup()


def _private_owner_panel_text(
    data: Any, admin: Any, *, notice: str | None = None
) -> str:
    """Расширенная панель владельца в ЛС: сводка, реестр, заметки, настройки."""
    import html as _html
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    def esc(value: object) -> str:
        return _html.escape(str(value if value is not None else ""), quote=False)

    def rest_ms(value: object) -> str:
        if not value:
            return "—"
        try:
            moment = datetime.fromtimestamp(int(value), tz=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return "—"
        return moment.astimezone(ZoneInfo(OWNER_TIMEZONE)).strftime("%d.%m %H:%M")

    lines = ["👑 <b>ПАНЕЛЬ ВЛАДЕЛЬЦА</b>", ""]
    if notice:
        lines.extend([f"✅ {esc(notice)}", ""])
    lines.append(
        f"👤 {_display_mention(admin)} | Роль: Владелец | "
        f"{_dnd_toggle_label(admin)} | "
        f"🤖 Бот: {'⏸ Пауза (тех. работы)' if runtime.is_paused() else '🟢 Активен'}"
    )
    lines.extend(
        [
            "",
            "📊 <b>Сводка:</b>",
            f"• Открытых тикетов: {data.stats.get('open_tickets', 0)} "
            f"({data.stats.get('critical_tickets', 0)} 🔴)",
            f"• Админов в строю: {data.stats.get('in_service', 0)} "
            f"(отдыхают {data.stats.get('resting', 0)}, DND {data.stats.get('dnd', 0)})",
            f"• Мои активные тикеты: {data.my_active_tickets}",
            f"• Заметок: {data.notes_total}",
            "",
            "🛌 <b>Реестр отдыха:</b>",
            f"• Отдыхают: {len(data.rest_records)}",
        ]
    )
    for entry in data.rest_records[:10]:
        reason = esc(entry.reason)[:200]
        lines.append(
            f"• @{esc(entry.admin_name)} — до {rest_ms(entry.return_at)} MSK [{reason}]"
        )
    if len(data.rest_records) > 10:
        lines.append(f"• …и ещё {len(data.rest_records) - 10}")
    lines.extend(
        [
            "",
            "🧰 <b>Настройки:</b> "
            f"антиспам {settings.spam_max_tickets} тикетов / "
            f"{settings.spam_window_minutes} мин · "
            f"блокировка {settings.spam_block_duration_minutes} мин",
            "",
            "Выберите раздел:",
        ]
    )
    return "\n".join(lines)


def _private_owner_panel_keyboard(admin: Any) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("🛌 Отдыхающие", "rest:list:0"),
        _button("📒 Мои заметки", "owner_notes"),
    )
    builder.row(
        _button("⚙️ Настройки", "dash:mgmt:settings"),
        _button("📈 Статистика", "dash:project:stats"),
    )
    builder.row(_button("📊 Статистика админов", "dash:stats"))
    builder.row(
        _button("🔒 Безопасность", "dash:security"),
        _button("💾 Создать бэкап", "dash:security:backup"),
    )
    builder.row(
        _button("📜 Логи входов", "dash:security:logs"),
        _button("🏷️ Сменить мой тег", "owner:my_tag"),
    )
    builder.row(
        _button("🚨 SOS / Тишина", "owner:sos_stop"),
        _button("▶️ Запустить", "owner:sos_start"),
    )
    builder.row(
        _button("👥 Добавить админа", "dash:mgmt:add"),
        _button("📝 Шаблоны", "dash:hk:list:0"),
    )
    builder.row(
        _button("⚡️ Триггеры", "owner:triggers"),
        _button("ℹ️ О боте", "owner:about"),
    )
    builder.row(_button("🔄 Обновить", "dash:menu"))
    return builder.as_markup()


async def render_owner_dashboard(
    chat_type: str, admin: Any, *, notice: str | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    """Единый адаптивный рендер панели.

    ЛС + владелец -> расширенная панель (сводка, реестр, заметки, настройки).
    ЛС + админ -> устаревший личный кабинет (совместимость, deprecated).
    Группа -> системная панель (для старого /dashboard; новая группа — group_dashboard).
    """
    if chat_type == ChatType.PRIVATE:
        if _is_owner(admin):
            data = await get_dashboard_data(int(admin["tg_user_id"]), "private")
            return (
                _private_owner_panel_text(data, admin, notice=notice),
                _private_owner_panel_keyboard(admin),
            )
        return _private_cabinet_text(admin, notice=notice), _private_keyboard(admin)
    stats = await _system_stats(get_conn())
    return _group_text(admin, notice=notice, stats=stats), _main_keyboard(admin, private=False)


def _group_text(
    admin: Any,
    *,
    notice: str | None = None,
    stats: dict[str, Any] | None = None,
) -> str:
    owner = _is_owner(admin)
    dnd_active = bool(_field(admin, "is_dnd_active", 0)) and bool(
        _field(admin, "dnd_until")
    )
    title = (
        "👑 ЦЕНТР УПРАВЛЕНИЯ ВЛАДЕЛЬЦА"
        if owner
        else "⚙️ ЦЕНТР УПРАВЛЕНИЯ АДМИНА"
    )
    lines = [title, ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    role = "Owner" if owner else _role_label(_field(admin, "role"))
    lines.append(f"👤 {_display_mention(admin)} | Роль: {role}")
    lines.append(
        f"{'🟠 В DND' if dnd_active else '🟢 В строю'} | "
        f"🤖 Бот: {'⏸ Пауза (тех. работы)' if runtime.is_paused() else '🟢 Активен'}"
    )

    if stats is None:
        stats = {}
    lines.append("")
    lines.append("📊 Система:")
    lines.append(f"• Админы: {int(stats.get('active', 0))} | DND: {int(stats.get('dnd', 0))}")
    ticket_line = f"• Тикетов: {int(stats.get('open_tickets', 0))}"
    critical = int(stats.get("critical_tickets") or 0)
    if critical:
        ticket_line += f" ({critical} 🔴)"
    lines.append(ticket_line)
    lines.append(f"• Активность: {_relative_time(stats.get('last_activity'))}")
    lines.append("")
    lines.append("Выберите раздел:")
    return "\n".join(lines)


def _log_login(message: Message, *, success: bool, detail: str = "/dashboard") -> None:
    """Пишет вход в панель в logs/security.log (успех/ошибка)."""
    user = message.from_user
    if user is None:
        return
    security.log_security_event(
        "login",
        success,
        user_id=int(user.id),
        username=getattr(user, "username", None),
        detail=detail,
    )


def _display_mention(admin: Any) -> str:
    username = _field(admin, "telegram_username")
    tag = _field(admin, "display_tag")
    if username:
        return f"@{str(username).lstrip('@')}"
    return f"#{tag}" if tag else "админ"


def _status_text(admin: Any, *, notice: str | None = None) -> str:
    dnd_active = bool(_field(admin, "is_dnd_active", 0)) and bool(
        _field(admin, "dnd_until")
    )
    lines = ["🟢 СТАТУС / DND", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append(f"Сейчас: {'В DND' if dnd_active else 'В строю'}")
    if dnd_active:
        lines.append(f"DND до: {_msk_hhmm(_field(admin, 'dnd_until'))} (МСК)")
    lines.append("")
    lines.append("Выберите срок DND:")
    return "\n".join(lines)


def _schedule_text(admin: Any, *, notice: str | None = None) -> str:
    raw = _field(admin, "work_schedule")
    try:
        days = parse_schedule(raw)
    except ScheduleError:
        days = None
    lines = ["📅 РАСПИСАНИЕ", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append("Текущее расписание:")
    lines.append(format_schedule_human(days))
    lines.append("")
    lines.append("Изменения применяются к назначению новых тикетов.")
    return "\n".join(lines)


def _hotkey_preview(content: str, limit: int = 48) -> str:
    value = " ".join(str(content).split())
    if len(value) > limit:
        value = value[: limit - 1] + "…"
    return value


def _hotkeys_text(
    hotkeys: list[Any], page: int, total_pages: int, *, notice: str | None = None
) -> str:
    lines = ["📝 ШАБЛОНЫ (ХОТКЕИ)", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append(f"Всего: {len(hotkeys)} · страница {page + 1}/{total_pages}")
    lines.append("")
    if not hotkeys:
        lines.append("Шаблонов пока нет. Нажмите «+ Добавить шаблон», чтобы создать")
        lines.append("шаблон через Reply на это сообщение.")
        return "\n".join(lines)
    for offset, hotkey in enumerate(hotkeys, start=1):
        trigger = str(_field(hotkey, "trigger"))
        preview = _hotkey_preview(str(_field(hotkey, "content")))
        lines.append(f"{offset}. {trigger} — {preview}")
    return "\n".join(lines)


def _hotkeys_keyboard(
    hotkeys: list[Any], page: int, total_pages: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    start = page * PAGE_SIZE
    for hotkey in hotkeys[start : start + PAGE_SIZE]:
        hk_id = int(_field(hotkey, "id"))
        trigger = str(_field(hotkey, "trigger"))
        builder.row(
            _button(f"✏️ {trigger}", f"dash:hk:edit:{hk_id}"),
            _button(f"🗑 {trigger}", f"dash:hk:del:{hk_id}"),
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(_button("◀️", f"dash:hk:list:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(_button("▶️", f"dash:hk:list:{page + 1}"))
    if nav:
        builder.row(*nav)
    builder.row(_button("+ Добавить шаблон", "dash:hk:new"))
    builder.row(_button("⬅️ Назад", "dash:menu"))
    return builder.as_markup()


def _hk_new_text(error: str | None = None) -> str:
    lines = ["✏️ ВВЕДИТЕ ТРИГГЕР · шаг 1/2", ""]
    if error:
        lines.extend([f"❌ {error}", ""])
    lines.append("Ответьте (Reply) на это сообщение триггером, например !помощь.")
    lines.append("Требования: начинается с «!», один термин, 2–64 символа.")
    lines.append("/cancel — отмена")
    return "\n".join(lines)


def _hk_content_text(trigger: str, error: str | None = None) -> str:
    lines = ["✅ Триггер принят: " + trigger, "Шаг 2/2 — отметьте текст ответа.", ""]
    if error:
        lines.extend([f"❌ {error}", ""])
    lines.append("Ответьте (Reply) на это сообщение текстом шаблона (до 4000 символов).")
    lines.append("/cancel — отмена")
    return "\n".join(lines)


def _schedule_days_text(draft: dict[str, list[list[str]]], *, error: str | None = None) -> str:
    lines = ["🗓 РАСПИСАНИЕ · выбор дня", ""]
    if error:
        lines.extend([f"❌ {error}", ""])
    lines.append("Нажмите день, чтобы отредактировать интервалы.")
    lines.append("Текущие значения показаны в скобках.")
    lines.append("/cancel — отмена")
    return "\n".join(lines)


def _schedule_intervals_text(
    day: str,
    intervals: list[list[str]],
    *,
    error: str | None = None,
) -> str:
    lines = [f"🗓 {DAY_LABELS.get(day, day.upper())}", ""]
    if error:
        lines.extend([f"❌ {error}", ""])
    if intervals:
        lines.append("Текущие интервалы: " + ", ".join(f"{a}-{b}" for a, b in intervals))
    else:
        lines.append("Текущих интервалов нет — день будет доступен по введённым временам.")
    lines.append("")
    lines.append("Отправьте интервалы для этого дня (заменят текущие).")
    lines.append("Формат: 18:00-22:00, 10:00-14:00")
    lines.append("/cancel — отмена")
    return "\n".join(lines)


def _schedule_summary_text(
    day: str, intervals: list[list[str]], *, error: str | None = None
) -> str:
    lines = [f"✅ День: {DAY_LABELS.get(day, day.upper())}", ""]
    if error:
        lines.extend([f"❌ {error}", ""])
    if intervals:
        lines.append("Интервалы: " + ", ".join(f"{a}-{b}" for a, b in intervals))
    else:
        lines.append("Интервалов: нет (день будет пустым после сохранения)")
    lines.append("")
    lines.append("Нажмите «💾 Сохранить», чтобы применить расписание.")
    return "\n".join(lines)


def _period_label(period: str) -> str:
    return _PERIOD_LABELS.get(period, period)


def _fmt_minutes(value: float | None) -> str:
    if value is None:
        return "н/д"
    minutes = int(round(value))
    if minutes < 1:
        return "<1 мин"
    return f"{minutes} мин"


def _stats_text(
    stats: dict[str, Any],
    closed: int,
    average: float | None,
    *,
    period: str,
    notice: str | None = None,
    reward_count: int = 0,
    recent_rewards: list[Any] | None = None,
) -> str:
    lines = ["📊 СТАТИСТИКА", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append(f"Период: {_period_label(period)}")
    lines.append("")
    lines.append(f"Сообщений: {int(stats.get('messages_count', 0))}")
    lines.append(f"Действий: {int(stats.get('actions_count', 0))}")
    lines.append(f"Взято тикетов: {int(stats.get('tickets_taken', 0))}")
    lines.append(f"Закрыто тикетов: {int(closed)}")
    lines.append(f"Средний первый ответ: {_fmt_minutes(average)}")
    lines.append("")
    lines.append(format_earned_rewards_block(reward_count, recent_rewards or []))
    return "\n".join(lines)


def _stats_keyboard(admin: Any, period: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    buttons = [
        _button(
            f"✓ {_period_label(value)}" if value == period else _period_label(value),
            f"dash:stats:{value}",
        )
        for value in ("day", "week", "month", "all_time")
    ]
    builder.row(*buttons)
    nav: list[InlineKeyboardButton] = []
    if _is_owner(admin):
        nav.append(_button("📊 Команда", "dash:team:0"))
    nav.append(_button("⬅️ Назад", "dash:menu"))
    builder.row(*nav)
    return builder.as_markup()


def _project_stats_text(stats: dict[str, int], *, notice: str | None = None) -> str:
    def fmt(value: int) -> str:
        return f"{int(value):,}"

    lines = ["📊 СТАТИСТИКА ПРОЕКТА", "━━━━━━━━━━━━━━━━━━"]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append("👥 ПОЛЬЗОВАТЕЛИ:")
    lines.append(f"• Всего в базе: {fmt(stats.get('total_users', 0))}")
    lines.append(f"• Заблокировали бот: {fmt(stats.get('blocked_users', 0))} ⚠️")
    lines.append(f"• Активных (примерно): {fmt(stats.get('active_users', 0))}")
    lines.append("")
    lines.append("💬 СООБЩЕНИЯ:")
    lines.append(f"• Всего обработано: {fmt(stats.get('total_messages', 0))}")
    lines.append(f"• Входящих (от людей): {fmt(stats.get('incoming_messages', 0))}")
    lines.append(f"• Ответов (от нас): {fmt(stats.get('outgoing_messages', 0))}")
    return "\n".join(lines)


def _project_stats_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button("🔄 Обновить данные", "dash:project:stats:refresh"),
        _button("⬅️ Назад", "dash:menu"),
    )
    return builder.as_markup()


def _stats_role_label(admin: Any) -> str:
    return {
        "owner": "Owner",
        "co_owner": "Co-owner",
        "admin": "Admin",
    }.get(str(_field(admin, "role")), str(_field(admin, "role") or "—"))


def _admin_in_service(admin: Any) -> str:
    if not bool(_field(admin, "is_active", 1)):
        return "Нет · деактивирован"
    if bool(_field(admin, "is_on_vacation", 0)):
        return "Нет · отпуск"
    if bool(_field(admin, "is_dnd_active", 0)) and _field(admin, "dnd_until"):
        return f"Нет · DND до {_msk_hhmm(_field(admin, 'dnd_until'))}"
    return "Да"


def _team_sort_key(
    admin: Any,
    stats_map: dict[int, dict[str, Any]] | None,
    norm_map: dict[int, int] | None,
) -> tuple[int, int, int]:
    """Кто не догнал норму — сверху; в green — по убыванию сообщений."""
    admin_id = int(_field(admin, "id"))
    stats = (stats_map or {}).get(admin_id, {})
    messages = int(stats.get("messages_count", 0) or 0)
    norm = int((norm_map or {}).get(admin_id, 0))
    if messages < norm:
        return (0, messages, admin_id)
    return (1, -messages, admin_id)


def _ordered_team_admins(
    rows: list[Any],
    stats_map: dict[int, dict[str, Any]] | None,
    norm_map: dict[int, int] | None,
) -> list[Any]:
    return sorted(rows, key=lambda admin: _team_sort_key(admin, stats_map, norm_map))


def _team_text(
    rows: list[Any],
    closed_map: dict[int, int],
    rewards_map: dict[int, int],
    page: int,
    total_pages: int,
    total_active: int,
    *,
    stats_map: dict[int, dict[str, Any]] | None = None,
    norm_map: dict[int, int] | None = None,
    notice: str | None = None,
) -> str:
    lines = ["📊 СТАТИСТИКА КОМАНДЫ", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append("Период: Неделя (Пн–Вс МСК)")
    lines.append(f"Активных админов: {int(total_active)} · страница {page + 1}/{total_pages}")
    lines.append("")
    if not rows:
        lines.append("Нет активных админов.")
        return "\n".join(lines)
    limit = int(settings.admin_weekly_message_norm)
    ordered = _ordered_team_admins(rows, stats_map, norm_map)
    done = 0
    for admin in ordered:
        admin_id = int(_field(admin, "id"))
        stats = (stats_map or {}).get(admin_id, {})
        messages = int(stats.get("messages_count", 0) or 0)
        norm = int((norm_map or {}).get(admin_id, 0))
        emoji = "🟢" if messages >= norm else "🔴"
        if messages >= norm:
            done += 1
        closed = int(stats.get("tickets_closed", 0) or 0)
        average = _fmt_minutes(stats.get("avg_first_response"))
        rating = stats.get("feedback_rating")
        rating_text = f"{float(rating):.1f}" if rating is not None else "—"
        tag = str(_field(admin, "display_tag") or "—").lstrip("#@")
        lines.append(
            f"{emoji} {tag} — {messages}/{norm} | "
            f"Закрыто: {closed} | Ср. время: {average} | Рейтинг: {rating_text}"
        )
    lines.append("")
    lines.append(f"Норму выполнили: {done} из {int(total_active)}")
    return "\n".join(lines).rstrip()


def _team_keyboard(
    rows: list[Any], page: int, total_pages: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for admin in rows:
        admin_id = int(_field(admin, "id"))
        builder.row(_button("📈 Подробнее", f"dash:admin_stats:{admin_id}:{page}"))
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(_button("◀️", f"dash:team:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(_button("▶️", f"dash:team:{page + 1}"))
    if nav:
        builder.row(*nav)
    builder.row(_button("⬅️ В меню", "dash:menu"))
    return builder.as_markup()


def _admin_stats_text(
    admin: Any,
    *,
    reward_count: int,
    last_reward: Any | None,
    closed_tickets: int,
    rating_average: float | None,
    notice: str | None = None,
) -> str:
    lines = [f"📈 СТАТИСТИКА: {_display_mention(admin)}", "━━━━━━━━━━━━━━━━━━"]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append("🎖 Награды:")
    if reward_count:
        lines.append(f"• Выдал пользователям: {int(reward_count)} шт.")
        if last_reward is None:
            lines.append("• Последняя награда: —")
        else:
            name = str(_field(last_reward, "reward_name") or "—")
            issued = format_reward_date(_field(last_reward, "issued_at"))
            lines.append(f'• Последняя награда: "{name}" ({issued or "—"})')
    else:
        lines.append("• Выдано наград: 0")
        lines.append("• Последняя награда: —")
    lines.append("💬 Активность:")
    lines.append(f"• Закрыто тикетов: {int(closed_tickets)}")
    if rating_average is None:
        lines.append("• Средний рейтинг: —")
    else:
        lines.append(f"• Средний рейтинг: ⭐ {float(rating_average):.2f} / 3")
    lines.append(f"• В строю: {_admin_in_service(admin)}")
    return "\n".join(lines)


def _admin_stats_keyboard(page: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("⬅️ Назад к списку", f"dash:team:{page}"))
    return builder.as_markup()


def _mgmt_text(admin: Any, *, notice: str | None = None) -> str:
    lines = ["🔒 УПРАВЛЕНИЕ · только владелец", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append("Доступно: состав админов, роли, деактивация и аудит действий.")
    lines.append("")
    lines.append("Выберите раздел:")
    return "\n".join(lines)


def _mgmt_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("👥 Админы", "dash:mgmt:admins:0"))
    builder.row(_button("📊 Статистика админов", "dash:team:0"))
    builder.row(_button("➕ Добавить админа", "dash:mgmt:add"))
    builder.row(_button("⚙️ Глобальные настройки", "dash:mgmt:settings"))
    builder.row(_button("📜 Аудит", "dash:mgmt:audit:0"))
    builder.row(_button("⬅️ Назад", "dash:menu"))
    return builder.as_markup()


def _admins_text(
    rows: list[Any], page: int, total_pages: int, *, notice: str | None = None
) -> str:
    lines = ["👥 АДМИНИСТРАЦИЯ", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append(f"Всего: {len(rows)} · страница {page + 1}/{total_pages}")
    lines.append("")
    for offset, admin in enumerate(rows, start=1):
        active = bool(_field(admin, "is_active", 1))
        flags = []
        if not active:
            flags.append("деактивирован")
        if _field(admin, "is_on_vacation", 0):
            flags.append("отпуск")
        if _field(admin, "is_dnd_active", 0):
            flags.append("DND")
        suffix = f" · {', '.join(flags)}" if flags else ""
        lines.append(
            f"{offset}. 👤 {_field(admin, 'display_tag')} — "
            f"{_role_label(_field(admin, 'role'))}{suffix}"
        )
    return "\n".join(lines)


def _admins_keyboard(rows: list[Any], page: int, total_pages: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    start = page * TEAM_PAGE_SIZE
    for admin in rows[start : start + TEAM_PAGE_SIZE]:
        admin_id = int(_field(admin, "id"))
        tag = str(_field(admin, "display_tag"))
        builder.row(
            _button(f"👤 {tag}", f"dash:mgmt:admin:{admin_id}"),
            _button("📈 Стат", f"dash:admin_stats:{admin_id}:{page}"),
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(_button("◀️", f"dash:mgmt:admins:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(_button("▶️", f"dash:mgmt:admins:{page + 1}"))
    if nav:
        builder.row(*nav)
    builder.row(_button("➕ Добавить", "dash:mgmt:add"))
    builder.row(_button("📜 Аудит", "dash:mgmt:audit:0"))
    builder.row(_button("⬅️ Назад", "dash:mgmt"))
    return builder.as_markup()


def _admin_detail_text(admin: Any, categories: str) -> str:
    active = bool(_field(admin, "is_active", 1))
    flags = []
    if _field(admin, "is_on_vacation", 0):
        flags.append("отпуск")
    if _field(admin, "is_dnd_active", 0) and _field(admin, "dnd_until"):
        flags.append(f"DND до {_msk_hhmm(_field(admin, 'dnd_until'))} (МСК)")
    status = "активен" if active else "деактивирован"
    if flags:
        status += " · " + " · ".join(flags)
    lines = [
        f"👤 {_field(admin, 'display_tag')}",
        f"Роль: {_role_label(_field(admin, 'role'))}",
        f"Статус: {status}",
        f"Категории: {categories or 'не заданы'}",
        f"Telegram ID: {int(_field(admin, 'tg_user_id'))}",
    ]
    return "\n".join(lines)


def _admin_detail_keyboard(admin: Any, actor_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    admin_id = int(_field(admin, "id"))
    builder.row(_button("📝 Сменить роль", f"dash:mgmt:role:{admin_id}"))
    builder.row(_button("🛌 Деактивировать", f"dash:mgmt:deactivate:{admin_id}"))
    can_delete = (
        str(_field(admin, "role")) == "admin"
        and admin_id != int(actor_id)
        and int(_field(admin, "tg_user_id")) not in {int(x) for x in settings.owner_ids}
    )
    if can_delete:
        builder.row(_button("🗑️ Удалить", f"dash:mgmt:delete:{admin_id}"))
    builder.row(_button("⬅️ К списку", "dash:mgmt:admins:0"))
    return builder.as_markup()


def _audit_text(
    rows: list[tuple[str, str, str, int | None]],
    page: int,
    total_pages: int,
    *,
    notice: str | None = None,
) -> str:
    lines = ["📜 АУДИТ ДЕЙСТВИЙ", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append(f"Страница {page + 1}/{total_pages} (последние записи)")
    lines.append("")
    if not rows:
        lines.append("Записей пока нет.")
        return "\n".join(lines)
    for created_at, tag, action, ticket_id in rows:
        ticket = f" · тикет #{ticket_id}" if ticket_id else ""
        lines.append(f"{str(created_at)[:16]} · {tag} · {action}{ticket}")
    return "\n".join(lines)


def _audit_keyboard(page: int, total_pages: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(_button("◀️", f"dash:mgmt:audit:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(_button("▶️", f"dash:mgmt:audit:{page + 1}"))
    if nav:
        builder.row(*nav)
    builder.row(_button("⬅️ В меню", "dash:menu"))
    return builder.as_markup()


def _schedule_days_keyboard(draft: dict[str, list[list[str]]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    row: list[InlineKeyboardButton] = []
    for day in DAY_KEYS:
        count = len(draft.get(day) or [])
        label = f"{DAY_LABELS[day]} ({count})" if count else DAY_LABELS[day]
        row.append(_button(label, f"dash:sc:day:{day}"))
        if len(row) == 4:
            builder.row(*row)
            row = []
    if row:
        builder.row(*row)
    builder.row(_button("⬅️ Назад к расписанию", "dash:sc"))
    return builder.as_markup()


def _schedule_summary_keyboard(day: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("💾 Сохранить", "dash:sc:save"))
    builder.row(_button("🗑 Очистить день", f"dash:sc:clear_day:{day}"))
    builder.row(_button("➕ Другой день", "dash:sc:other_day"))
    builder.row(_button("⬅️ Назад", "dash:sc"))
    return builder.as_markup()


# --- Рендеры разделов ------------------------------------------------------


async def _render_hotkeys(
    state: FSMContext, bot: Bot, *, notice: str | None = None, page: int | None = None
) -> None:
    data = await state.get_data()
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    hotkeys = await repo.list_hotkeys(_conn(), int(admin["id"]))
    total_pages = max(1, math.ceil(len(hotkeys) / PAGE_SIZE))
    if page is None:
        page = int(data.get("hk_page") or 0)
    page = max(0, min(page, total_pages - 1))
    await state.set_state(DashboardStates.hotkey_list)
    await state.update_data(hk_page=page)
    await _render(
        state,
        bot,
        _hotkeys_text(hotkeys, page, total_pages, notice=notice),
        _hotkeys_keyboard(hotkeys, page, total_pages),
    )


async def _render_status(state: FSMContext, bot: Bot, *, notice: str | None = None) -> None:
    data = await state.get_data()
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    await _render(state, bot, _status_text(admin, notice=notice), _status_keyboard(admin))


def _status_keyboard(admin: Any) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    dnd_active = bool(_field(admin, "is_dnd_active", 0)) and bool(_field(admin, "dnd_until"))
    if dnd_active:
        builder.row(_button("⏹ Выключить DND", "dash:status:off"))
    else:
        builder.row(
            _button("30 мин", "dash:status:30m"),
            _button("1 час", "dash:status:1h"),
        )
        builder.row(_button("2 часа", "dash:status:2h"), _button("Выкл", "dash:status:off"))
    builder.row(_button("⬅️ Назад", "dash:menu"))
    return builder.as_markup()


async def _render_schedule(
    state: FSMContext, bot: Bot, *, notice: str | None = None
) -> None:
    data = await state.get_data()
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    await state.set_state(DashboardStates.main)
    await _render(state, bot, _schedule_text(admin, notice=notice), _schedule_menu_keyboard(admin))


def _schedule_menu_keyboard(admin: Any) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("✏️ Изменить", "dash:sc:edit"))
    builder.row(_button("⬅️ Назад", "dash:menu"))
    return builder.as_markup()


async def _render_stats(
    state: FSMContext,
    bot: Bot,
    *,
    period: str = "all_time",
    notice: str | None = None,
) -> None:
    data = await state.get_data()
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    conn = _conn()
    stats = await repo.get_admin_stats(conn, int(admin["id"]), period)
    closed = await _count_closed(int(admin["id"]), period)
    average = await _avg_first_response(int(admin["id"]), period)
    reward_count = await repo.count_user_rewards_by_admin(conn, int(admin["id"]))
    recent_rewards = await repo.list_user_rewards_by_admin(
        conn, int(admin["id"]), limit=5
    )
    await _render(
        state,
        bot,
        _stats_text(
            stats,
            closed,
            average,
            period=period,
            notice=notice,
            reward_count=reward_count,
            recent_rewards=recent_rewards,
        ),
        _stats_keyboard(admin, period),
    )


async def _render_project_stats(
    state: FSMContext,
    bot: Bot,
    *,
    notice: str | None = None,
) -> None:
    data = await state.get_data()
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if admin is None or not _is_owner(admin):
        await _render(
            state,
            bot,
            "⛔ Раздел «Статистика проекта» доступен только владельцу.",
            _main_keyboard(admin, private=bool(data.get("panel_private")))
            if admin is not None
            else None,
        )
        return
    stats = await repo.get_bot_statistics(_conn())
    await _render(
        state,
        bot,
        _project_stats_text(stats, notice=notice),
        _project_stats_keyboard(),
    )


async def _render_admin_stats_list(
    state: FSMContext, bot: Bot, *, page: int = 0, notice: str | None = None
) -> bool:
    data = await state.get_data()
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if not _is_owner(admin):
        return False
    conn = _conn()
    rows = await repo.list_admins_with_categories(conn)
    active_rows = [row for row in rows if bool(_field(row, "is_active", 1))]
    closed_map = await repo.get_closed_tickets_counts_by_admin(conn)
    rewards_map = {
        int(row["id"]): await repo.count_user_rewards_by_admin(conn, int(row["id"]))
        for row in active_rows
    }
    stats_map: dict[int, dict[str, Any]] = {}
    norm_map: dict[int, int] = {}
    for row in active_rows:
        admin_id = int(_field(row, "id"))
        stats_map[admin_id] = await repo.get_admin_stats(conn, admin_id, "week")
        norm_map[admin_id] = await repo.get_admin_norm_count(conn, admin_id)
    ordered_rows = _ordered_team_admins(active_rows, stats_map, norm_map)
    total_pages = max(1, math.ceil(len(ordered_rows) / TEAM_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    page_rows = ordered_rows[page * TEAM_PAGE_SIZE : (page + 1) * TEAM_PAGE_SIZE]
    await state.set_state(DashboardStates.main)
    await _render(
        state,
        bot,
        _team_text(
            page_rows,
            closed_map,
            rewards_map,
            page,
            total_pages,
            len(active_rows),
            stats_map=stats_map,
            norm_map=norm_map,
            notice=notice,
        ),
        _team_keyboard(page_rows, page, total_pages),
    )
    return True


async def _render_team(state: FSMContext, bot: Bot, *, page: int = 0) -> bool:
    return await _render_admin_stats_list(state, bot, page=page)


async def _render_admin_stats_detail(
    state: FSMContext,
    bot: Bot,
    *,
    admin_id: int,
    page: int = 0,
    notice: str | None = None,
) -> bool:
    data = await state.get_data()
    actor = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if not _is_owner(actor):
        return False
    conn = _conn()
    admin = await repo.get_admin_by_id(conn, admin_id)
    if admin is None:
        await _render_admin_stats_list(state, bot, page=page, notice="Администратор не найден.")
        return True
    reward_count = await repo.count_user_rewards_by_admin(conn, admin_id)
    last_rewards = await repo.list_user_rewards_by_admin(conn, admin_id, limit=1)
    closed_tickets = await repo.count_closed_tickets_by_admin(conn, admin_id)
    rating = await repo.get_admin_feedback_rating(conn, admin_id)
    await _render(
        state,
        bot,
        _admin_stats_text(
            admin,
            reward_count=reward_count,
            last_reward=last_rewards[0] if last_rewards else None,
            closed_tickets=closed_tickets,
            rating_average=rating["average"],
            notice=notice,
        ),
        _admin_stats_keyboard(page),
    )
    return True


async def _render_mgmt(
    state: FSMContext, bot: Bot, *, notice: str | None = None
) -> bool:
    data = await state.get_data()
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if not _is_owner(admin):
        return False
    await _render(state, bot, _mgmt_text(admin, notice=notice), _mgmt_keyboard())
    return True


async def _render_admins(
    state: FSMContext, bot: Bot, *, page: int = 0, notice: str | None = None
) -> bool:
    data = await state.get_data()
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if not _is_owner(admin):
        return False
    rows = await repo.list_admins_with_categories(_conn())
    total_pages = max(1, math.ceil(len(rows) / TEAM_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    await _render(
        state,
        bot,
        _admins_text(rows, page, total_pages, notice=notice),
        _admins_keyboard(rows, page, total_pages),
    )
    return True


async def _render_admin_detail(
    state: FSMContext, bot: Bot, *, admin_id: int, notice: str | None = None
) -> bool:
    data = await state.get_data()
    actor = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if not _is_owner(actor):
        return False
    target = None
    for row in await repo.list_admins_with_categories(_conn()):
        if int(_field(row, "id")) == admin_id:
            target = row
            break
    if target is None:
        await _render_admins(state, bot, notice="Администратор не найден.")
        return True
    categories = str(_field(target, "category_names") or "")
    await _render(
        state,
        bot,
        _admin_detail_text(target, categories),
        _admin_detail_keyboard(target, int(data["admin_id"])),
    )
    return True


async def _render_audit(
    state: FSMContext, bot: Bot, *, page: int = 0, notice: str | None = None
) -> bool:
    data = await state.get_data()
    actor = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if not _is_owner(actor):
        return False
    rows = await _audit_rows(page)
    total_pages = max(1, math.ceil(max(1, await _audit_total()) / AUDIT_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    await _render(
        state,
        bot,
        _audit_text(rows, page, total_pages, notice=notice),
        _audit_keyboard(page, total_pages),
    )
    return True


async def _audit_rows(page: int) -> list[tuple[str, str, str, int | None]]:
    cursor = await _conn().execute(
        """
        SELECT l.created_at, a.display_tag, l.action_type, l.ticket_id
        FROM admin_activity_log AS l
        JOIN admins AS a ON a.id = l.admin_id
        ORDER BY l.id DESC
        LIMIT ? OFFSET ?
        """,
        (AUDIT_PAGE_SIZE, page * AUDIT_PAGE_SIZE),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        (str(row["created_at"]), str(row["display_tag"]), str(row["action_type"]),
         int(row["ticket_id"]) if row["ticket_id"] is not None else None)
        for row in rows
    ]


async def _audit_total() -> int:
    cursor = await _conn().execute("SELECT COUNT(*) AS total FROM admin_activity_log")
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["total"]) if row else 0


async def _count_closed(admin_id: int, period: str) -> int:
    cursor = await _conn().execute(
        f"SELECT COUNT(*) AS closed FROM tickets "
        f"WHERE status = 'closed' AND assigned_admin_id = ? AND created_at >= {_PERIOD_SQL[period]}",
        (admin_id,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["closed"]) if row else 0


async def _closed_counts(period: str) -> dict[int, int]:
    cursor = await _conn().execute(
        f"SELECT assigned_admin_id AS admin_id, COUNT(*) AS closed FROM tickets "
        f"WHERE status = 'closed' AND assigned_admin_id IS NOT NULL "
        f"AND created_at >= {_PERIOD_SQL[period]} GROUP BY assigned_admin_id"
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return {int(row["admin_id"]): int(row["closed"]) for row in rows}


async def _avg_first_response(admin_id: int, period: str) -> float | None:
    cursor = await _conn().execute(
        f"""
        SELECT AVG(minutes) AS avg_minutes FROM (
            SELECT (julianday(MIN(m.created_at)) - julianday(t.created_at)) * 1440 AS minutes
            FROM tickets AS t
            JOIN messages AS m
              ON m.ticket_id = t.id
             AND m.sender_type = 'admin'
             AND m.sender_admin_id = ?
            WHERE t.status = 'closed'
              AND t.assigned_admin_id = ?
              AND t.created_at >= {_PERIOD_SQL[period]}
            GROUP BY t.id
        )
        """,
        (admin_id, admin_id),
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row is None or row["avg_minutes"] is None:
        return None
    return float(row["avg_minutes"])


# --- /dashboard и навигация --------------------------------------------------


@router.message(Command("panel"))
async def cmd_panel(message: Message, state: FSMContext, bot: Bot) -> None:
    """/panel — только ЛС владельца. Админ в ЛС получает подсказку /dashboard.

    Старая логика /panel (личный кабинет) помечена @deprecated и остаётся
    в коде как fallback; новый вход использует расширенную панель.
    """
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Эта команда доступна только в личных сообщениях.")
        return

    admin = await repo.get_admin_by_tg_id(_conn(), message.from_user.id)
    if admin is None or not _field(admin, "is_active", 1):
        _log_login(message, success=False, detail="/panel")
        await message.answer("Эта команда доступна только администратору.")
        return
    if not _is_owner(admin):
        # Админ в ЛС получает тот же экран личной статистики и нормы,
        # что и кнопка «📊 Статистика» в групповом /dashboard.
        _log_login(message, success=True, detail="/panel admin")
        from admin_handlers import send_admin_stats

        await send_admin_stats(message, int(admin["id"]), "all_time")
        return

    logger.info(
        "[PANEL] deprecated /panel: extended owner panel, admin_id=%s", admin["id"]
    )
    await _delete_message(message)
    await _start_panel(message, state, bot, admin)


async def _start_panel(
    message: Message, state: FSMContext, bot: Bot, admin: Any
) -> None:
    data = await state.get_data()
    chat_id = int(message.chat.id)
    chat_type = message.chat.type
    text, keyboard = await render_owner_dashboard(chat_type, admin)
    old_id = data.get("panel_message_id")
    old_chat = int(data.get("panel_chat_id") or 0)
    if old_id and old_chat == chat_id:
        new_id = await _edit_message(bot, chat_id, int(old_id), text, keyboard)
        if new_id:
            await state.set_data(
                {
                    "admin_id": int(admin["id"]),
                    "tg_user_id": int(admin["tg_user_id"]),
                    "panel_chat_id": chat_id,
                    "panel_message_id": new_id,
                    "panel_private": message.chat.type == ChatType.PRIVATE,
                }
            )
            _PANELS[(chat_id, int(admin["tg_user_id"]))] = int(new_id)
            await state.set_state(DashboardStates.main)
            _log_login(message, success=True)
            return
    try:
        sent = await message.answer(text, reply_markup=keyboard)
    except Exception:
        logger.exception("Не удалось отправить панель в chat=%s", chat_id)
        return
    await state.set_data(
        {
            "admin_id": int(admin["id"]),
            "tg_user_id": int(admin["tg_user_id"]),
            "panel_chat_id": chat_id,
            "panel_message_id": int(sent.message_id),
            "panel_private": message.chat.type == ChatType.PRIVATE,
        }
    )
    _PANELS[(chat_id, int(admin["tg_user_id"]))] = int(sent.message_id)
    await state.set_state(DashboardStates.main)
    _log_login(message, success=True)


def _dnd_toggle_label(admin: Any) -> str:
    active = bool(_field(admin, "is_dnd_active", 0)) and bool(
        _field(admin, "dnd_until")
    )
    if active:
        return f"🟢 DND: Вкл · {_msk_hhmm(_field(admin, 'dnd_until'))}"
    return "🟢 DND: Выкл"


def _main_keyboard(admin: Any, *, private: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        _button(_dnd_toggle_label(admin), "dash:dnd:toggle"),
        _button("📝 Шаблоны", "dash:hk:list:0"),
    )
    if _is_owner(admin) and private:
        # Личный блокнот доступен только в ЛС и только владельцу.
        builder.row(_button("📒 Мои заметки", "owner_notes"))
    builder.row(
        _button("⚡️ Триггеры", "owner:triggers"),
        _button(
            "📈 Статистика",
            "dash:project:stats" if _is_owner(admin) else "dash:stats",
        ),
    )
    if _is_owner(admin):
        builder.row(_button("📊 Статистика админов", "dash:stats"))
        if runtime.is_running():
            builder.row(_button("🚨 SOS / Стоп", "owner:sos_stop"))
        else:
            builder.row(_button("▶️ Запустить бота", "owner:sos_start"))
        builder.row(
            _button("👥 Управление командой", "dash:mgmt:admins:0"),
            _button("⚙️ Глобальные настройки", "dash:mgmt:settings"),
        )
        builder.row(_button("🔒 Безопасность", "dash:security"))
    return builder.as_markup()


@router.callback_query(F.data == "dash:menu", )
async def cb_menu(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    _, data = prepared
    await callback.answer()
    await state.set_data(_panel_only(data))
    await _open_main(state, bot, notice="⬅️ Вернулось в главное меню")


SOS_STOP_TEXT = (
    "🛑 Режим технических работ активирован. Бот отвечает только владельцу."
)
SOS_START_TEXT = "✅ Бот восстановлен."


async def _notify_admin_group(bot: Bot, text: str) -> bool:
    """Синхронное уведомление в админ-группу (best-effort, с таймаутом)."""
    try:
        await asyncio.wait_for(
            bot.send_message(settings.admin_group_id, text), timeout=10
        )
        return True
    except Exception:
        logger.exception("Не удалось отправить уведомление в ADMIN_GROUP_ID")
        return False


@router.callback_query(F.data == "owner:sos_stop")
async def cb_owner_sos_stop(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    """Владелец: немедленно переводит бота в технический режим.

    Останавливается polling и фоновые воркеры, но процесс не завершается:
    кнопка «▶️ Запустить бота» вернёт бота в том же процессе.
    """
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    if not runtime.request_stop():
        await callback.answer("Бот уже остановлен.", show_alert=True)
        return

    await callback.answer("Бот остановлен.")
    notified = await _notify_admin_group(bot, SOS_STOP_TEXT)
    security.log_security_event(
        "sos_stop",
        True,
        user_id=int(admin["tg_user_id"]),
        username=_field(admin, "telegram_username"),
        detail=(
            f"admin_group_notified={notified} "
            f"panel_message_id={data.get('panel_message_id')}"
        ),
    )
    fresh = await repo.get_admin_by_id(_conn(), int(admin["id"])) or admin
    await state.set_data(_panel_only(data))
    await _render_main(
        state,
        bot,
        fresh,
        notice=(
            "Бот остановлен. Пользователи не получают ответы. "
            "Владелец может запустить бота кнопкой «▶️ Запустить бота»."
        ),
        private=bool(data.get("panel_private")),
    )


@router.callback_query(F.data == "owner:sos_start")
async def cb_owner_sos_start(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    """Владелец: возвращает бота в рабочий режим в том же процессе."""
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    if not runtime.request_resume():
        await callback.answer("Бот уже запущен.", show_alert=True)
        return

    await callback.answer("Бот запущен.")
    notified = await _notify_admin_group(bot, SOS_START_TEXT)
    security.log_security_event(
        "sos_start",
        True,
        user_id=int(admin["tg_user_id"]),
        username=_field(admin, "telegram_username"),
        detail=(
            f"admin_group_notified={notified} "
            f"panel_message_id={data.get('panel_message_id')}"
        ),
    )
    fresh = await repo.get_admin_by_id(_conn(), int(admin["id"])) or admin
    await state.set_data(_panel_only(data))
    await _render_main(
        state,
        bot,
        fresh,
        notice="Бот запущен. Работаем в штатном режиме.",
        private=bool(data.get("panel_private")),
    )


# --- Статус / DND -----------------------------------------------------------


@router.callback_query(F.data == "dash:status_menu", )
async def cb_status_menu(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    await callback.answer()
    await state.set_state(DashboardStates.main)
    await _render(state, bot, _status_text(admin), _status_keyboard(admin))


async def _set_dnd(
    callback: CallbackQuery, state: FSMContext, bot: Bot, *, key: str, notice: str
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    await callback.answer()
    if key == "off":
        updated = await repo.clear_dnd_mode(_conn(), int(admin["id"]))
    else:
        delta = parse_dnd_duration(key)
        if delta is None:
            await callback.answer("Некорректный срок.", show_alert=True)
            return
        until = datetime.now(timezone.utc).replace(tzinfo=None) + delta
        updated = await repo.set_dnd_mode(_conn(), int(admin["id"]), until)
    if updated is None:
        await callback.answer("Не удалось обновить статус.", show_alert=True)
        return
    await repo.log_admin_activity(_conn(), int(admin["id"]), "other")
    fresh = updated
    await state.set_data(_panel_only(data))
    await _render(state, bot, _status_text(fresh, notice=notice), _status_keyboard(fresh))


@router.callback_query(F.data.startswith("dash:status:"), )
async def cb_status(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    key = (callback.data or "").split(":")[-1]
    labels = {"30m": "30 минут", "1h": "1 час", "2h": "2 часа"}
    if key == "off":
        await _set_dnd(callback, state, bot, key="off", notice="DND выключен.")
        return
    if key in labels:
        await _set_dnd(
            callback, state, bot, key=key, notice=f"DND включён: {labels[key]}."
        )
        return
    await callback.answer("Неизвестный срок.", show_alert=True)


# --- Быстрое переключение DND из корня панели --------------------------------


@router.callback_query(F.data == "dash:dnd:toggle")
async def cb_dnd_toggle(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    """Включает/выключает DND одним нажатием и перерисовывает корень панели."""
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    await callback.answer()
    conn = _conn()
    if bool(_field(admin, "is_dnd_active", 0)) and bool(_field(admin, "dnd_until")):
        updated = await repo.clear_dnd_mode(conn, int(admin["id"]))
        notice = "DND выключен."
    else:
        until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
        updated = await repo.set_dnd_mode(conn, int(admin["id"]), until)
        notice = "DND включён на 1 час."
    if updated is None:
        await callback.answer("Не удалось обновить статус.", show_alert=True)
        return
    await repo.log_admin_activity(conn, int(admin["id"]), "other")
    await state.set_data(_panel_only(data))
    await _render_main(
        state,
        bot,
        updated,
        notice=notice,
        private=bool(data.get("panel_private")),
    )


# --- Шаблоны (хоткеи) --------------------------------------------------------


@router.callback_query(F.data.startswith("dash:hk:list:"), )
async def cb_hotkeys_list(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    _, data = prepared
    await callback.answer()
    page = int((callback.data or "").rsplit(":", 1)[-1] or 0)
    await state.set_data(_panel_only(data))
    await _render_hotkeys(state, bot, page=page)


@router.callback_query(F.data == "dash:hk:new", )
async def cb_hotkey_new(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    _, data = prepared
    await callback.answer()
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.hotkey_new_trigger)
    await _arm(state)
    await _render(state, bot, _hk_new_text(), None)


@router.callback_query(F.data.startswith("dash:hk:edit:"), )
async def cb_hotkey_edit(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    await callback.answer()
    try:
        hotkey_id = int((callback.data or "").split(":")[-1])
    except ValueError:
        await callback.answer("Некорректный хоткей.", show_alert=True)
        return
    hotkey = await repo.get_hotkey(_conn(), hotkey_id, int(admin["id"]))
    if hotkey is None:
        await state.set_data(_panel_only(data))
        await _render_hotkeys(state, bot, notice="Хоткей не найден.")
        return
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.hotkey_edit_trigger)
    await _arm(state, hotkey_id=hotkey_id)
    await _render(
        state,
        bot,
        "\n".join(
            [
                "✏️ СМЕНА ТРИГГЕРА · шаг 1/2",
                "",
                f"Текущий триггер: {_field(hotkey, 'trigger')}",
                "",
                "Ответьте (Reply) на это сообщение новым триггером.",
                "Требования: «!», один термин, 2–64 символа.",
                "/cancel — отмена",
            ]
        ),
        None,
    )


@router.callback_query(F.data.startswith("dash:hk:del:"), )
async def cb_hotkey_delete(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    try:
        hotkey_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный хоткей.", show_alert=True)
        return
    hotkey = await repo.get_hotkey(_conn(), hotkey_id, int(admin["id"]))
    if hotkey is None:
        await callback.answer("Хоткей не найден.", show_alert=True)
        return
    await callback.answer()
    await state.set_data(_panel_only(data))
    await _render(
        state,
        bot,
        "\n".join(
            [
                "🗑 УДАЛИТЬ ХОТКЕЙ?",
                "",
                f"Триггер: {_field(hotkey, 'trigger')}",
                f"Текст: {_hotkey_preview(str(_field(hotkey, 'content')), 120)}",
                "",
                "Действие необратимо.",
            ]
        ),
        _hotkey_delete_confirm_keyboard(hotkey_id),
    )


def _hotkey_delete_confirm_keyboard(hotkey_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("✅ Удалить", f"dash:hk:delconfirm:{hotkey_id}"))
    builder.row(_button("↩️ Отмена", "dash:hk:list:0"))
    return builder.as_markup()


@router.callback_query(F.data.startswith("dash:hk:delconfirm:"), )
async def cb_hotkey_delete_confirm(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    try:
        hotkey_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный хоткей.", show_alert=True)
        return
    await callback.answer()
    deleted = await repo.delete_hotkey(_conn(), hotkey_id, int(admin["id"]))
    await state.set_data(_panel_only(data))
    if deleted:
        await repo.log_admin_activity(_conn(), int(admin["id"]), "other")
        await _render_hotkeys(state, bot, notice="Хоткей удалён.")
    else:
        await _render_hotkeys(state, bot, notice="Хоткей не найден.")


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.hotkey_new_trigger),
    ~F.text.startswith("/cancel"),
)
async def hk_new_trigger(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    raw = (message.text or "").strip()
    try:
        trigger = repo.normalize_hotkey_trigger(raw)
    except ValueError as exc:
        await _render(state, bot, _hk_new_text(error=str(exc)), _input_cancel_keyboard())
        return
    admin = await _reply_actor(state, message)
    if admin is None:
        await state.clear()
        return
    if await repo.get_hotkey_by_trigger(_conn(), int(admin["id"]), trigger) is not None:
        await _render(
            state, bot, _hk_new_text(error="Триггер уже существует."), _input_cancel_keyboard()
        )
        return
    await state.set_state(DashboardStates.hotkey_new_content)
    await _arm(state, trigger=trigger)
    await state.update_data(trigger_reply_id=message.message_id)
    await _render(state, bot, _hk_content_text(trigger), _input_cancel_keyboard())


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.hotkey_new_content),
    ~F.text.startswith("/cancel"),
)
async def hk_new_content(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    trigger = str(data.get("trigger") or "")
    content = (message.text or "").strip()
    if not trigger:
        await state.set_state(DashboardStates.hotkey_new_trigger)
        await _render(
            state,
            bot,
            _hk_new_text(error="Триггер не был принят."),
            _input_cancel_keyboard(),
        )
        return
    if not content:
        await _render(
            state,
            bot,
            _hk_content_text(trigger, error="Текст не может быть пустым."),
            _input_cancel_keyboard(),
        )
        return
    admin = await _reply_actor(state, message)
    if admin is None:
        await state.clear()
        return
    try:
        await repo.add_hotkey(
            _conn(),
            admin_id=int(admin["id"]),
            trigger=trigger,
            content=content,
        )
    except Exception:
        logger.exception("Не удалось создать хоткей")
        await _render(
            state,
            bot,
            _hk_content_text(trigger, error="Не удалось сохранить хоткей."),
            _input_cancel_keyboard(),
        )
        return
    await repo.log_admin_activity(_conn(), int(admin["id"]), "other")
    await _delete_reply(message)
    if data.get("trigger_reply_id"):
        await _delete_message_id(bot, message.chat.id, int(data["trigger_reply_id"]))
    clean = _panel_only(data)
    await state.set_data(clean)
    await state.set_state(DashboardStates.hotkey_list)
    await _render_hotkeys(state, bot, notice=f"Хоткей {trigger} создан.")


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.hotkey_edit_trigger),
    ~F.text.startswith("/cancel"),
)
async def hk_edit_trigger(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    hotkey_id = int(data.get("hotkey_id") or 0)
    admin = await _reply_actor(state, message)
    if admin is None:
        await state.clear()
        return
    hotkey = await repo.get_hotkey(_conn(), hotkey_id, int(admin["id"]))
    if hotkey is None:
        await state.set_data(_panel_only(data))
        await _render_hotkeys(state, bot, notice="Хоткей не найден.")
        return
    raw = (message.text or "").strip()
    try:
        trigger = repo.normalize_hotkey_trigger(raw)
    except ValueError as exc:
        await _render(
            state,
            bot,
            "\n".join(
                [
                    "✏️ СМЕНА ТРИГГЕРА · шаг 1/2",
                    "",
                    f"Текущий триггер: {_field(hotkey, 'trigger')}",
                    "",
                    f"❌ {exc}",
                    "",
                    "Ответьте новым триггером или /cancel.",
                ]
            ),
            _input_cancel_keyboard(),
        )
        return
    existing = await repo.get_hotkey_by_trigger(_conn(), int(admin["id"]), trigger)
    if existing is not None and int(existing["id"]) != hotkey_id:
        await _render(
            state,
            bot,
            "\n".join(
                [
                    "✏️ СМЕНА ТРИГГЕРА · шаг 1/2",
                    "",
                    f"Текущий триггер: {_field(hotkey, 'trigger')}",
                    "",
                    "❌ Триггер уже существует.",
                    "",
                    "Ответьте новым триггером или /cancel.",
                ]
            ),
            _input_cancel_keyboard(),
        )
        return
    await state.set_state(DashboardStates.hotkey_edit_content)
    await _arm(state, hotkey_id=hotkey_id, trigger=trigger)
    await state.update_data(trigger_reply_id=message.message_id)
    await _render(
        state,
        bot,
        "\n".join(
            [
                f"✅ Триггер будет: {trigger}",
                "Шаг 2/2 — отметьте новый текст ответа.",
                "",
                "Ответьте (Reply) на это сообщение текстом (до 4000 символов).",
                "/cancel — отмена",
            ]
        ),
        _input_cancel_keyboard(),
    )


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.hotkey_edit_content),
    ~F.text.startswith("/cancel"),
)
async def hk_edit_content(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    hotkey_id = int(data.get("hotkey_id") or 0)
    trigger = str(data.get("trigger") or "")
    content = (message.text or "").strip()
    admin = await _reply_actor(state, message)
    if admin is None:
        await state.clear()
        return
    hotkey = await repo.get_hotkey(_conn(), hotkey_id, int(admin["id"]))
    if hotkey is None:
        await state.set_data(_panel_only(data))
        await _render_hotkeys(state, bot, notice="Хоткей не найден.")
        return
    if not content:
        await _render(
            state,
            bot,
            "\n".join(
                [
                    f"✅ Триггер будет: {trigger}",
                    "Шаг 2/2 — отметьте новый текст ответа.",
                    "",
                    "❌ Текст не может быть пустым.",
                    "",
                    "Ответьте текстом или /cancel.",
                ]
            ),
            _input_cancel_keyboard(),
        )
        return
    ok = await repo.update_hotkey_trigger(
        _conn(), hotkey_id, int(admin["id"]), trigger
    )
    if not ok:
        await _render(
            state,
            bot,
            "\n".join(
                [
                    f"Текущий триггер: {_field(hotkey, 'trigger')}",
                    "",
                    "❌ Триггер только что занят. Попробуйте другой.",
                ]
            ),
            _input_cancel_keyboard(),
        )
        return
    ok = await repo.update_hotkey_content(
        _conn(), hotkey_id, int(admin["id"]), content
    )
    if not ok:
        await _render(
            state,
            bot,
            "\n".join(
                [
                    f"Триггер: {trigger}",
                    "",
                    "❌ Не удалось обновить текст хоткея.",
                ]
            ),
            _input_cancel_keyboard(),
        )
        return
    await repo.log_admin_activity(_conn(), int(admin["id"]), "other")
    await _delete_reply(message)
    if data.get("trigger_reply_id"):
        await _delete_message_id(bot, message.chat.id, int(data["trigger_reply_id"]))
    clean = _panel_only(data)
    await state.set_data(clean)
    await _render_hotkeys(state, bot, notice=f"Хоткей обновлён: {trigger}.")


# --- Расписание --------------------------------------------------------------


def _draft_from_admin(admin: Any) -> dict[str, list[list[str]]]:
    try:
        days = parse_schedule(_field(admin, "work_schedule"))
    except ScheduleError:
        days = None
    draft: dict[str, list[list[str]]] = {}
    for day in DAY_KEYS:
        intervals = (days or {}).get(day) or []
        if intervals:
            draft[day] = [
                [start.strftime("%H:%M"), end.strftime("%H:%M")]
                for start, end in intervals
            ]
    return draft


@router.callback_query(F.data == "dash:sc", )
async def cb_schedule(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    await callback.answer()
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.main)
    await _render(state, bot, _schedule_text(admin), _schedule_menu_keyboard(admin))


@router.callback_query(F.data == "dash:sc:edit", )
async def cb_schedule_edit(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    await callback.answer()
    draft = _draft_from_admin(admin)
    await state.set_data({**_panel_only(data), "draft": draft, "draft_day": None})
    await state.set_state(DashboardStates.schedule_days)
    await _render(
        state, bot, _schedule_days_text(draft), _schedule_days_keyboard(draft)
    )


@router.callback_query(F.data.startswith("dash:sc:day:"), )
async def cb_schedule_day(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    day = (callback.data or "").rsplit(":", 1)[-1]
    if day not in DAY_KEYS:
        await callback.answer("Некорректный день.", show_alert=True)
        return
    draft = dict(data.get("draft") or _draft_from_admin(admin))
    intervals = draft.get(day) or []
    await callback.answer()
    await state.set_data({**_panel_only(data), "draft": draft, "draft_day": day})
    await state.set_state(DashboardStates.schedule_intervals)
    await _arm(state, draft_day=day, draft=draft)
    await _render(
        state,
        bot,
        _schedule_intervals_text(day, intervals),
        None,
    )


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.schedule_intervals),
)
async def sc_intervals(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    day = str(data.get("draft_day") or "")
    if day not in DAY_KEYS:
        await state.set_state(DashboardStates.schedule_days)
        await _render(state, bot, _schedule_days_text({}), _schedule_days_keyboard({}))
        return
    draft = dict(data.get("draft") or {})
    try:
        intervals = parse_intervals_text(message.text or "")
    except ScheduleError as exc:
        await _render(
            state,
            bot,
            _schedule_intervals_text(
                day, draft.get(day) or [], error=str(exc)
            ),
            _input_cancel_keyboard(),
        )
        return
    draft[day] = [
        [start.strftime("%H:%M"), end.strftime("%H:%M")]
        for start, end in intervals
    ]
    await state.set_data({**_panel_only(data), "draft": draft, "draft_day": day})
    await _render(
        state,
        bot,
        _schedule_summary_text(
            day,
            [
                [a.strftime("%H:%M"), b.strftime("%H:%M")]
                for a, b in intervals
            ],
        ),
        _schedule_summary_keyboard(day),
    )


@router.callback_query(F.data == "dash:sc:save", )
async def cb_schedule_save(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    await callback.answer()
    draft = data.get("draft") or {}
    payload = format_schedule(draft)
    updated = await repo.set_admin_work_schedule(
        _conn(), int(admin["id"]), payload
    )
    if updated is None:
        await callback.answer("Не удалось сохранить расписание.", show_alert=True)
        return
    await repo.log_admin_activity(_conn(), int(admin["id"]), "other")
    fresh = updated
    clean = _panel_only(data)
    await state.set_data(clean)
    await state.set_state(DashboardStates.main)
    await _render(
        state,
        bot,
        _schedule_text(fresh, notice="Расписание сохранено."),
        _schedule_menu_keyboard(fresh),
    )


@router.callback_query(F.data.startswith("dash:sc:clear_day:"), )
async def cb_schedule_clear_day(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    day = (callback.data or "").rsplit(":", 1)[-1]
    if day not in DAY_KEYS:
        await callback.answer("Некорректный день.", show_alert=True)
        return
    draft = dict(data.get("draft") or {})
    draft.pop(day, None)
    await callback.answer()
    await state.set_data({**_panel_only(data), "draft": draft, "draft_day": day})
    await _render(
        state,
        bot,
        _schedule_summary_text(day, []),
        _schedule_summary_keyboard(day),
    )


@router.callback_query(F.data == "dash:sc:other_day", )
async def cb_schedule_other_day(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    draft = dict(data.get("draft") or _draft_from_admin(admin))
    await callback.answer()
    await state.set_data({**_panel_only(data), "draft": draft, "draft_day": None})
    await state.set_state(DashboardStates.schedule_days)
    await _render(
        state, bot, _schedule_days_text(draft), _schedule_days_keyboard(draft)
    )


# --- Статистика --------------------------------------------------------------


@router.callback_query(F.data == "dash:stats", )
async def cb_stats(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    await callback.answer()
    await _render_stats(state, bot, period="all_time")


@router.callback_query(F.data.startswith("dash:stats:"), )
async def cb_stats_period(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    period = (callback.data or "").rsplit(":", 1)[-1]
    if period not in _PERIOD_SQL:
        await callback.answer("Неизвестный период.", show_alert=True)
        return
    await callback.answer()
    await _render_stats(state, bot, period=period)


@router.callback_query(F.data == "dash:project:stats")
async def cb_project_stats(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    await callback.answer()
    await _render_project_stats(state, bot)


@router.callback_query(F.data == "dash:project:stats:refresh")
async def cb_project_stats_refresh(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    await callback.answer("Обновляем…")
    await _render_project_stats(state, bot, notice="Данные обновлены")


async def _render_team_direct(
    callback: CallbackQuery,
    bot: Bot,
    *,
    page: int = 0,
) -> bool:
    """Командная таблица без FSM (для старых панелей /panel)."""
    conn = _conn()
    rows = await repo.list_admins_with_categories(conn)
    active_rows = [row for row in rows if bool(_field(row, "is_active", 1))]
    closed_map = await repo.get_closed_tickets_counts_by_admin(conn)
    rewards_map = {
        int(row["id"]): await repo.count_user_rewards_by_admin(conn, int(row["id"]))
        for row in active_rows
    }
    stats_map: dict[int, dict[str, Any]] = {}
    norm_map: dict[int, int] = {}
    for row in active_rows:
        admin_id = int(_field(row, "id"))
        stats_map[admin_id] = await repo.get_admin_stats(conn, admin_id, "week")
        norm_map[admin_id] = await repo.get_admin_norm_count(conn, admin_id)
    ordered_rows = _ordered_team_admins(active_rows, stats_map, norm_map)
    total_pages = max(1, math.ceil(len(ordered_rows) / TEAM_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    page_rows = ordered_rows[page * TEAM_PAGE_SIZE : (page + 1) * TEAM_PAGE_SIZE]
    text = _team_text(
        page_rows,
        closed_map,
        rewards_map,
        page,
        total_pages,
        len(active_rows),
        stats_map=stats_map,
        norm_map=norm_map,
    )
    builder = _team_keyboard(page_rows, page, total_pages)
    builder.row(_button("⬅️ В панель", "adm:panel"))
    if callback.message is not None:
        try:
            await callback.message.edit_text(text, reply_markup=builder.as_markup())
        except Exception:
            logger.exception("Не удалось обновить команду в старой панели")
    await callback.answer()
    return True


async def _render_admin_stats_direct(
    callback: CallbackQuery,
    admin_id: int,
    page: int,
) -> bool:
    """Детали статистики админа без FSM (для старых панелей /panel)."""
    conn = _conn()
    admin = await repo.get_admin_by_id(conn, admin_id)
    if admin is None:
        await callback.answer("Администратор не найден.", show_alert=True)
        return False
    reward_count = await repo.count_user_rewards_by_admin(conn, admin_id)
    last_rewards = await repo.list_user_rewards_by_admin(conn, admin_id, limit=1)
    closed_tickets = await repo.count_closed_tickets_by_admin(conn, admin_id)
    rating = await repo.get_admin_feedback_rating(conn, admin_id)
    text = _admin_stats_text(
        admin,
        reward_count=reward_count,
        last_reward=last_rewards[0] if last_rewards else None,
        closed_tickets=closed_tickets,
        rating_average=rating["average"],
    )
    if callback.message is not None:
        try:
            await callback.message.edit_text(
                text, reply_markup=_admin_stats_keyboard(page)
            )
        except Exception:
            logger.exception("Не удалось обновить статистику админа в старой панели")
    await callback.answer()
    return True


@router.callback_query(F.data.startswith("dash:team:"), )
async def cb_team(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is not None:
        admin, _ = prepared
        if not _is_owner(admin):
            await callback.answer("⛔ Только для владельца.", show_alert=True)
            return
        await callback.answer()
        try:
            page = int((callback.data or "").rsplit(":", 1)[-1])
        except ValueError:
            page = 0
        if not await _render_team(state, bot, page=page):
            await callback.answer("⛔ Только для владельца.", show_alert=True)
        return

    # Старые панели /panel не имеют FSM-состояния дашборда.
    if (callback.data or "").startswith("dash:team:"):
        admin = await repo.get_admin_by_tg_id(_conn(), callback.from_user.id)
        if admin is not None and _is_owner(admin):
            try:
                page = int((callback.data or "").rsplit(":", 1)[-1])
            except ValueError:
                page = 0
            if await _render_team_direct(callback, bot, page=page):
                return
    await callback.answer("Панель устарела. Откройте /dashboard.", show_alert=True)


@router.callback_query(F.data.startswith("dash:admin_stats:"))
async def cb_admin_stats(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    try:
        _, _, admin_id_text, page_text = (callback.data or "").split(":")
        admin_id = int(admin_id_text)
        page = int(page_text)
    except ValueError:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    if prepared is None:
        admin = await repo.get_admin_by_id(_conn(), admin_id)
        if admin is not None and _is_owner(admin):
            if await _render_admin_stats_direct(callback, admin_id, page):
                return
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return

    admin, _ = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    await callback.answer()
    if not await _render_admin_stats_detail(
        state, bot, admin_id=admin_id, page=page
    ):
        await callback.answer("⛔ Только для владельца.", show_alert=True)


# --- Управление (только владелец) --------------------------------------------


@router.callback_query(F.data == "dash:mgmt", )
async def cb_mgmt(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    await callback.answer()
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.main)
    if not _is_owner(admin):
        await callback.answer("⛔ Раздел «Управление» доступен только владельцу.", show_alert=True)
        return
    if not await _render_mgmt(state, bot):
        await callback.answer("⛔ Раздел «Управление» доступен только владельцу.", show_alert=True)


@router.callback_query(F.data.startswith("dash:mgmt:admins:"), )
async def cb_mgmt_admins(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    await callback.answer()
    try:
        page = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        page = 0
    if not await _render_admins(state, bot, page=page):
        await callback.answer("⛔ Только для владельца.", show_alert=True)


@router.callback_query(F.data.startswith("dash:mgmt:admin:"), )
async def cb_mgmt_admin(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    try:
        admin_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный админ.", show_alert=True)
        return
    await callback.answer()
    if not await _render_admin_detail(state, bot, admin_id=admin_id):
        await callback.answer("⛔ Только для владельца.", show_alert=True)


@router.callback_query(F.data.startswith("dash:mgmt:audit:"))
async def cb_mgmt_audit(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    try:
        page = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        page = 0
    await callback.answer()
    if not await _render_audit(state, bot, page=page):
        await callback.answer("⛔ Только для владельца.", show_alert=True)


# --- Безопасность и данные ------------------------------------------------

SECURITY_DENIED_TEXT = "⛔ Раздел «Безопасность» доступен только владельцу."


async def _require_owner_callback(callback: CallbackQuery, admin: Any) -> bool:
    """Owner-only гард: пишет отказ в security-лог и уведомляет клиента."""
    if _is_owner(admin):
        return True
    security.log_security_event(
        "security:deny",
        False,
        user_id=int(admin["tg_user_id"]),
        username=_field(admin, "telegram_username"),
        detail="owner-only section",
    )
    await callback.answer(SECURITY_DENIED_TEXT, show_alert=True)
    return False


def _security_text(
    info: dict[str, Any] | None = None, *, notice: str | None = None
) -> str:
    if info is None:
        info = {}
    lines = ["🔒 СИСТЕМНЫЙ МОНИТОР", ""]
    if info.get("ok"):
        lines.append("📊 Статус БД: 🟢 OK (Целостность проверена)")
    else:
        lines.append("📊 Статус БД: 🔴 Требует внимания")
        if info.get("error"):
            lines.append(f"   ⚠️ {info['error']}")
    lines.append(f"💾 Размер базы: {security.format_size(info.get('size_bytes'))}")
    lines.append(
        f"📅 Последний бэкап: {info.get('last_backup_label') or 'бэкапов пока нет'}"
    )
    lines.append(f"👥 Активных сессий: {int(info.get('active_sessions') or 0)}")
    lines.append(
        f"🗂 Бэкапов на диске: {int(info.get('backups_count') or 0)} "
        f"(остаются последние {security.BACKUP_KEEP})"
    )
    if notice:
        lines.extend(["", notice])
    lines.extend(["", f"🕐 Проверка: {security.now_label()}", "", "⚡ ДЕЙСТВИЯ:"])
    return "\n".join(lines)


async def _security_view(*, notice: str | None = None) -> str:
    """Текст монитора; сбой проверки не должен падать обработчик."""
    try:
        info = await security.check_db_health()
    except Exception as exc:  # noqa: BLE001 — панель не должна ломаться
        logger.exception("[SECURITY] check_db_health failed")
        return (
            "🔒 СИСТЕМНЫЙ МОНИТОР\n\n"
            f"🔴 Не удалось получить состояние БД: {exc}\n\n"
            "⬅️ В меню"
        )
    return _security_text(info, notice=notice)


def _security_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("💾 Создать бэкап сейчас", "dash:security:backup"))
    builder.row(_button("📜 Логи входов", "dash:security:logs"))
    builder.row(_button("🚫 Экстренный стоп", "dash:security:stop"))
    builder.row(_button("⬅️ В меню", "dash:menu"))
    return builder.as_markup()


def _security_stop_text() -> str:
    return "\n".join(
        [
            "🛑 ЭКСТРЕННЫЙ СТОП",
            "",
            "Вы уверены? Бот остановит прием сообщений.",
            "Фоновые задачи тоже встанут на паузу.",
            "",
            "Это действие необратимо до нажатия «Запустить бота».",
        ]
    )


def _security_stop_confirm_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("✅ Да, стоп", "dash:security:stop:confirm"))
    builder.row(_button("❌ Отмена", "dash:security:stop:cancel"))
    builder.row(_button("⬅️ В меню", "dash:menu"))
    return builder.as_markup()


def _security_stopped_text(notice: str | None = None) -> str:
    lines = ["🛑 БОТ ОСТАНОВЛЕН", ""]
    lines.append("Прием сообщений остановлен, фоновые задачи на паузе.")
    if notice:
        lines.extend(["", notice])
    lines.extend(["", "▶️ Запуск — кнопкой ниже; состояние сохранится в том же процессе.", "", "⬅️ В меню"])
    return "\n".join(lines)


def _security_stopped_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("▶️ Запустить бота", "dash:security:start"))
    builder.row(_button("⬅️ В меню", "dash:menu"))
    return builder.as_markup()


def _security_logins_text(entries: list[dict[str, Any]]) -> str:
    lines = ["📜 ЛОГИ ВХОДОВ (последние 5)", ""]
    logins = [entry for entry in entries if entry.get("event") == "login"][-5:]
    if not logins:
        lines.append("Попыток входа пока не было.")
    for entry in reversed(logins):
        stamp = entry["ts"].strftime("%d.%m.%Y %H:%M:%S")
        status = "✅ УСПЕХ" if entry["success"] else "❌ ОШИБКА"
        lines.append(f"[{stamp}] {entry['who']} - {status}")
        if entry.get("detail"):
            lines.append(f"    {str(entry['detail'])[:200]}")
    lines.extend(
        ["", "Полный лог: logs/security.log", "", "⬅️ К монитору", ""]
    )
    return "\n".join(lines)


def _security_logs_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("⬅️ К монитору", "dash:security"))
    builder.row(_button("⬅️ В меню", "dash:menu"))
    return builder.as_markup()


async def _notify_admins(bot: Bot, text: str) -> int:
    """Рассылает текст всем активным админам (best-effort, без падения бота)."""
    recipients = await repo.get_active_admins(_conn())
    sent = 0
    for admin in recipients:
        try:
            await bot.send_message(chat_id=int(admin["tg_user_id"]), text=text)
            sent += 1
        except Exception:
            logger.warning(
                "[SECURITY] не удалось уведомить админа %s", admin["tg_user_id"]
            )
    return sent


@router.callback_query(F.data == "dash:security")
async def cb_security(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    if not await _require_owner_callback(callback, admin):
        return
    await callback.answer()
    security.log_security_event(
        "security:open",
        True,
        user_id=int(admin["tg_user_id"]),
        username=_field(admin, "telegram_username"),
        detail="dash:security",
    )
    await _render(state, bot, await _security_view(), _security_keyboard())


@router.callback_query(F.data == "dash:security:backup")
async def cb_security_backup(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    if not await _require_owner_callback(callback, admin):
        return
    await callback.answer("Создаю бэкап…")
    user_id = int(admin["tg_user_id"])
    username = _field(admin, "telegram_username")
    try:
        path = await security.create_backup()
    except Exception as exc:  # noqa: BLE001 — показываем причину, не роняем бота
        logger.exception("[SECURITY] бэкап не удался")
        security.log_security_event(
            "security:backup",
            False,
            user_id=user_id,
            username=username,
            detail=str(exc)[:300],
        )
        await _render(
            state,
            bot,
            await _security_view(notice=f"❌ Не удалось создать бэкап: {exc}"),
            _security_keyboard(),
        )
        return
    security.log_security_event(
        "security:backup",
        True,
        user_id=user_id,
        username=username,
        detail=path.name,
    )
    await _render(
        state,
        bot,
        await _security_view(notice=f"✅ Бэкап создан: {path.name}"),
        _security_keyboard(),
    )


@router.callback_query(F.data == "dash:security:logs")
async def cb_security_logs(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    if not await _require_owner_callback(callback, admin):
        return
    await callback.answer()
    await _render(
        state, bot, _security_logins_text(security.read_security_log(limit=200)),
        _security_logs_keyboard(),
    )


@router.callback_query(F.data == "dash:security:stop")
async def cb_security_stop(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    if not await _require_owner_callback(callback, admin):
        return
    await callback.answer()
    await _render(state, bot, _security_stop_text(), _security_stop_confirm_keyboard())


@router.callback_query(F.data == "dash:security:stop:cancel")
async def cb_security_stop_cancel(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    if not await _require_owner_callback(callback, admin):
        return
    await callback.answer("Отменено")
    await _render(
        state,
        bot,
        await _security_view(notice="⏹ Отмена: бот продолжает работу."),
        _security_keyboard(),
    )


@router.callback_query(F.data == "dash:security:stop:confirm")
async def cb_security_stop_confirm(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    if not await _require_owner_callback(callback, admin):
        return
    user_id = int(admin["tg_user_id"])
    username = _field(admin, "telegram_username")
    if not runtime.request_stop():
        security.log_security_event(
            "security:stop",
            False,
            user_id=user_id,
            username=username,
            detail="already stopped",
        )
        await callback.answer("Бот уже остановлен.", show_alert=True)
        return
    await callback.answer("Останавливаю бота…")
    security.log_security_event(
        "security:stop", True, user_id=user_id, username=username, detail="confirmed"
    )
    sent = await _notify_admins(
        bot, "⚠️ Технические работы. Бот временно остановлен владельцем."
    )
    runtime.request_stop()
    await _render(
        state,
        bot,
        _security_stopped_text(notice=f"Уведомлено админов: {sent}."),
        _security_stopped_keyboard(),
    )


@router.callback_query(F.data == "dash:security:start")
async def cb_security_start(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    if not await _require_owner_callback(callback, admin):
        return
    if not runtime.request_resume():
        await callback.answer("Бот уже запущен.", show_alert=True)
        return
    security.log_security_event(
        "security:start",
        True,
        user_id=int(admin["tg_user_id"]),
        username=_field(admin, "telegram_username"),
        detail="resume",
    )
    await callback.answer("Запускаю…")
    await _open_main(state, bot, notice="▶️ Бот запущен")


@router.callback_query(F.data.startswith("dash:mgmt:role:"), )
async def cb_mgmt_role_start(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    try:
        target_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный админ.", show_alert=True)
        return
    target = await repo.get_admin_by_id(_conn(), target_id)
    if target is None:
        await callback.answer("Админ не найден.", show_alert=True)
        return
    await callback.answer()
    await state.set_data({**_panel_only(data), "target_admin_id": target_id})
    await state.set_state(DashboardStates.admin_role)
    await _arm(state, target_admin_id=target_id)
    await _render(
        state,
        bot,
        "\n".join(
            [
                "📝 СМЕНА РОЛИ",
                "",
                f"Админ: {_field(target, 'display_tag')} "
                f"(сейчас: {_role_label(_field(target, 'role'))})",
                "",
                "Ответьте (Reply) новой ролью: admin, co_owner или owner.",
                "/cancel — отмена",
            ]
        ),
        _input_cancel_keyboard(),
    )


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.admin_role),
    ~F.text.startswith("/cancel"),
)
async def mgmt_role(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    target_id = int(data.get("target_admin_id") or 0)
    role = (message.text or "").strip().lower()
    if role not in {"admin", "co_owner", "owner"}:
        await _render(
            state,
            bot,
            "❌ Некорректная роль. Доступные: admin, co_owner, owner.\n\nОтветьте снова или /cancel.",
            _input_cancel_keyboard(),
        )
        return
    actor = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if actor is None:
        await state.clear()
        return
    if target_id:
        target = await repo.get_admin_by_id(_conn(), target_id)
        if target is None:
            await state.set_data(_panel_only(data))
            await _render_admins(state, bot, notice="Админ не найден.")
            return
        problem = await _protection_problem(target, new_role=role)
        if problem is not None:
            await _render(
                state, bot, f"❌ {problem}\n\nОтветьте новой ролью или /cancel.", _input_cancel_keyboard()
            )
            return
        updated = await repo.update_admin_role(_conn(), target_id, role)
        if updated is None:
            await _render(
                state, bot, "❌ Не удалось сменить роль.", _input_cancel_keyboard()
            )
            return
        await repo.log_admin_activity(_conn(), int(actor["id"]), "other")
        await _delete_reply(message)
        clean = _panel_only(data)
        await state.set_data(clean)
        await _render_admins(
            state,
            bot,
            notice=f"Роль {_field(target, 'display_tag')} → {_role_label(role)}.",
        )
        return
    await state.set_data(_panel_only(data))
    await _render_admins(state, bot, notice="Не выбран админ. Начните заново.")


@router.callback_query(F.data.startswith("dash:mgmt:deactivate:"), )
async def cb_mgmt_deactivate_start(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    try:
        target_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный админ.", show_alert=True)
        return
    target = await repo.get_admin_by_id(_conn(), target_id)
    if target is None:
        await callback.answer("Админ не найден.", show_alert=True)
        return
    await callback.answer()
    await state.set_data({**_panel_only(data), "target_admin_id": target_id})
    await _render(
        state,
        bot,
        "\n".join(
            [
                "🛌 ДЕАКТИВИРОВАТЬ АДМИНА?",
                "",
                f"Админ: {_field(target, 'display_tag')} "
                f"({_role_label(_field(target, 'role'))})",
                "",
                "Деактивация мягкая: запись сохраняется, доступ теряется.",
                "Возвратить можно будет позже.",
                "",
                "Действие необратимо в рамках этой панели.",
            ]
        ),
        _deactivate_confirm_keyboard(target_id),
    )


def _deactivate_confirm_keyboard(admin_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("🛌 Да, деактивировать", f"dash:mgmt:deactivate:confirm:{admin_id}"))
    builder.row(_button("↩️ Отмена", "dash:mgmt:admins:0"))
    return builder.as_markup()


@router.callback_query(
    F.data.startswith("dash:mgmt:deactivate:confirm:"), 
)
async def cb_mgmt_deactivate_confirm(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    actor, data = prepared
    if not _is_owner(actor):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    try:
        target_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный админ.", show_alert=True)
        return
    target = await repo.get_admin_by_id(_conn(), target_id)
    if target is None:
        await callback.answer("Админ не найден.", show_alert=True)
        return
    problem = await _protection_problem(target, deactivate=True)
    if problem is not None:
        await callback.answer(problem, show_alert=True)
        return
    await callback.answer()
    updated = await repo.set_admin_active(_conn(), target_id, False)
    if updated is None:
        await callback.answer("Не удалось деактивировать.", show_alert=True)
        return
    await repo.log_admin_activity(_conn(), int(actor["id"]), "other")
    clean = _panel_only(data)
    await state.set_data(clean)
    await _render_admins(
        state, bot, notice=f"{_field(target, 'display_tag')} деактивирован."
    )


ADMIN_ADD_USERNAME_HINT = (
    "Пожалуйста, укажите именно @username (например, @ivan_petrov).\n"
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


@router.callback_query(F.data == "dash:mgmt:add", )
async def cb_mgmt_add(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    await callback.answer()
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.admin_add_username)
    await _arm(state)
    await _render(
        state,
        bot,
        _admin_add_prompt(),
        _input_cancel_keyboard(),
    )


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.admin_add_username),
    ~F.text.startswith("/cancel"),
)
async def mgmt_add_username(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    username = parse_tg_username(message.text)
    if username is None:
        await _render(
            state,
            bot,
            f"{ADMIN_ADD_USERNAME_HINT}\n\n{_admin_add_prompt()}",
            _input_cancel_keyboard(),
        )
        return
    admin, error = await repo.create_admin_by_username(_conn(), username)
    if error == "not_found":
        await _render(
            state,
            bot,
            _admin_add_not_found(username),
            _input_cancel_keyboard(),
        )
        return
    if error == "duplicate":
        user = await repo.get_user_by_telegram_username(_conn(), username)
        existing = (
            await repo.get_admin_by_tg_id(
                _conn(), int(_field(user, "tg_user_id"))
            )
            if user is not None
            else None
        )
        label = _field(existing, "display_tag") if existing is not None else "этот пользователь"
        await _render(
            state,
            bot,
            f"❌ @{username} уже администратор ({label}).\n\n"
            "Выберите другого пользователя или /cancel.",
            _input_cancel_keyboard(),
        )
        return
    if error is not None or admin is None:
        await _render(
            state,
            bot,
            f"{ADMIN_ADD_USERNAME_HINT}\n\n{_admin_add_prompt()}",
            _input_cancel_keyboard(),
        )
        return

    data = await state.get_data()
    await repo.log_admin_activity(_conn(), int(data["admin_id"]), "other")
    await _delete_reply(message)
    clean = _panel_only(data)
    await state.set_data(clean)
    await state.set_state(DashboardStates.main)
    await _render_admins(
        state, bot, notice=f"@{username} успешно добавлен как администратор."
    )


async def _protection_problem(
    target: Any, *, new_role: str | None = None, deactivate: bool = False
) -> str | None:
    """Защита env-владельцев и последнего активного владельца/совладельца."""
    if target is None:
        return "Администратор не найден."
    tg_id = int(_field(target, "tg_user_id"))
    if tg_id in {int(x) for x in settings.owner_ids} and (
        deactivate or (new_role is not None and new_role != "owner")
    ):
        return "Нельзя изменить владельца из OWNER_IDS."
    target_id = int(_field(target, "id"))
    role = str(_field(target, "role"))
    if deactivate:
        if role in {"owner", "co_owner"}:
            remaining = await repo.count_active_panel_owners(
                _conn(), exclude_admin_id=target_id
            )
            if remaining == 0:
                return "Нельзя деактивировать последнего владельца панели."
    if new_role is not None and new_role != "owner" and role == "owner":
        remaining = await repo.count_active_owners(_conn(), exclude_admin_id=target_id)
        if remaining == 0:
            return "Нельзя понизить последнего владельца."
    return None


# --- Глобальные настройки (только владелец) --------------------------------


async def _setting_value(conn, key: str) -> int:
    spec = SETTING_SPECS[key]
    raw = await repo.get_bot_state(conn, SETTING_BOT_KEYS[key])
    try:
        value = int(raw) if raw is not None else int(SETTING_DEFAULTS[key])
    except (TypeError, ValueError):
        value = int(SETTING_DEFAULTS[key])
    return max(spec["minimum"], min(spec["maximum"], value))


def _settings_text(values: dict[str, int], *, notice: str | None = None) -> str:
    lines = ["⚙️ ГЛОБАЛЬНЫЕ НАСТРОЙКИ", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append("Параметры, которые применяются без рестарта бота:")
    lines.append("")
    for key, spec in SETTING_SPECS.items():
        lines.append(f"• {spec['label']}: {values[key]} {spec['unit']}")
    lines.append("")
    lines.append("Выберите параметр и ответьте (Reply) новым значением.")
    lines.append("/cancel — отмена")
    return "\n".join(lines)


def _settings_keyboard(values: dict[str, int]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for key, spec in SETTING_SPECS.items():
        builder.row(
            _button(
                f"{spec['label']}: {values[key]} {spec['unit']}",
                f"dash:mgmt:settings:value:{key}",
            )
        )
    builder.row(_button("↩️ Назад", "dash:mgmt"))
    return builder.as_markup()


def _setting_prompt(key: str, values: dict[str, int]) -> str:
    spec = SETTING_SPECS[key]
    return "\n".join(
        [
            f"⚙️ ИЗМЕНЕНИЕ: {spec['label'].upper()}",
            "",
            f"Сейчас: {values[key]} {spec['unit']}",
            f"Допустимо: {spec['minimum']}–{spec['maximum']} {spec['unit']}",
            "",
            "Введите новое значение ответом (Reply) на это сообщение.",
            "/cancel — отмена",
        ]
    )


async def _render_settings(
    state: FSMContext, bot: Bot, *, notice: str | None = None
) -> bool:
    data = await state.get_data()
    actor = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if not _is_owner(actor):
        return False
    conn = _conn()
    values = {key: await _setting_value(conn, key) for key in SETTING_SPECS}
    await _render(
        state,
        bot,
        _settings_text(values, notice=notice),
        _settings_keyboard(values),
    )
    return True


async def _apply_spam_settings(conn) -> None:
    apply_spam_limits(
        max_tickets=await _setting_value(conn, "spam_max_tickets"),
        window_minutes=await _setting_value(conn, "spam_window_minutes"),
        block_minutes=await _setting_value(conn, "spam_block_minutes"),
    )


@router.callback_query(F.data == "dash:mgmt:settings")
async def cb_mgmt_settings(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    await callback.answer()
    if not await _render_settings(state, bot):
        await callback.answer("⛔ Только для владельца.", show_alert=True)


@router.callback_query(F.data.startswith("dash:mgmt:settings:value:"))
async def cb_mgmt_settings_value(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 5 or parts[3] != "value":
        await callback.answer("Некорректный запрос.", show_alert=True)
        return
    key = parts[4]
    if key not in SETTING_SPECS:
        await callback.answer("Неизвестный параметр.", show_alert=True)
        return
    await callback.answer()
    conn = _conn()
    values = {key_name: await _setting_value(conn, key_name) for key_name in SETTING_SPECS}
    await state.set_data({**_panel_only(data), "settings_key": key})
    await state.set_state(DashboardStates.settings_value)
    await _arm(state, settings_key=key)
    await _render(state, bot, _setting_prompt(key, values), None)


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.settings_value),
    ~F.text.startswith("/cancel"),
)
async def mgmt_setting_value(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    admin = await _reply_actor(state, message)
    if admin is None:
        await state.clear()
        return
    key = str(data.get("settings_key") or "")
    if key not in SETTING_SPECS:
        await state.set_data(_panel_only(data))
        await state.set_state(DashboardStates.main)
        actor = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
        if actor is not None:
            await _render_main(
                state,
                bot,
                actor,
                private=bool(data.get("panel_private")),
            )
        return
    spec = SETTING_SPECS[key]
    conn = _conn()
    values = {name: await _setting_value(conn, name) for name in SETTING_SPECS}
    raw = (message.text or "").strip()
    try:
        value = int(raw)
    except ValueError:
        await _render(
            state,
            bot,
            f"❌ Значение должно быть целым числом.\n\n{_setting_prompt(key, values)}",
            _input_cancel_keyboard(),
        )
        return
    if not spec["minimum"] <= value <= spec["maximum"]:
        await _render(
            state,
            bot,
            f"❌ Допустимо: {spec['minimum']}–{spec['maximum']} {spec['unit']}.\n\n"
            "Ответьте новым значением или /cancel.",
            _input_cancel_keyboard(),
        )
        return
    await repo.set_bot_state(conn, SETTING_BOT_KEYS[key], str(value))
    await _apply_spam_settings(conn)
    await repo.log_admin_activity(_conn(), int(admin["id"]), "other")
    await _delete_reply(message)
    clean = _panel_only(data)
    await state.set_data(clean)
    await _render_settings(
        state, bot, notice=f"{spec['label']} → {value} {spec['unit']}."
    )


# --- Удаление админа (только владелец, без истории) --------------------------


def _delete_confirm_keyboard(admin_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("🗑️ Да, удалить", f"dash:mgmt:delete:confirm:{admin_id}"))
    builder.row(_button("↩️ Отмена", "dash:mgmt:admins:0"))
    return builder.as_markup()


async def _deletion_problem(actor: Any, target: Any) -> str | None:
    if target is None:
        return "Администратор не найден."
    target_id = int(_field(target, "id"))
    if target_id == int(actor["id"]):
        return "Нельзя удалить самого себя."
    if str(_field(target, "role")) in {"owner", "co_owner"}:
        return "Нельзя удалить владельца/совладельца — используйте деактивацию."
    if int(_field(target, "tg_user_id")) in {int(x) for x in settings.owner_ids}:
        return "Владелец из OWNER_IDS нельзя удалить."
    references = await repo.count_admin_references(_conn(), target_id)
    if references:
        return f"Нельзя удалить: есть связанные записи ({references}). Используйте деактивацию."
    cursor = await _conn().execute(
        "SELECT COUNT(*) FROM admin_activity_log WHERE admin_id = ?", (target_id,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row and int(row[0]):
        return "Нельзя удалить: есть записи в аудите. Используйте деактивацию."
    return None


@router.callback_query(F.data.startswith("dash:mgmt:delete:confirm:"))
async def cb_mgmt_delete_confirm(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    actor, data = prepared
    if not _is_owner(actor):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    try:
        target_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный админ.", show_alert=True)
        return
    target = await repo.get_admin_by_id(_conn(), target_id)
    problem = await _deletion_problem(actor, target)
    if problem is not None:
        await callback.answer(problem, show_alert=True)
        return
    await callback.answer()
    await repo.log_admin_activity(_conn(), int(actor["id"]), "other")
    deleted = await repo.delete_admin_by_id(_conn(), target_id)
    clean = _panel_only(data)
    await state.set_data(clean)
    if deleted:
        await _render_admins(
            state, bot, notice=f"{_field(target, 'display_tag')} удалён."
        )
    else:
        await _render_admins(state, bot, notice="Не удалось удалить администратора.")


@router.callback_query(F.data.startswith("dash:mgmt:delete:"))
async def cb_mgmt_delete_start(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Только для владельца.", show_alert=True)
        return
    try:
        target_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректный админ.", show_alert=True)
        return
    target = await repo.get_admin_by_id(_conn(), target_id)
    if target is None:
        await callback.answer("Админ не найден.", show_alert=True)
        return
    await callback.answer()
    await _render(
        state,
        bot,
        "\n".join(
            [
                "🗑️ УДАЛИТЬ АДМИНА?",
                "",
                f"Админ: {_field(target, 'display_tag')} "
                f"({_role_label(_field(target, 'role'))}, "
                f"ID {int(_field(target, 'tg_user_id'))})",
                "",
                "Действие необратимо: доступ и запись в админской таблице удаляются.",
                "История тикетов не удаляется, но админ потеряет доступ.",
                "",
                "Если на админа есть связанные записи, удаление будет заблокировано.",
                "",
                "/cancel — отмена",
            ]
        ),
        _delete_confirm_keyboard(target_id),
    )


# --- Личный блокнот владельца (только ЛС) -----------------------------------


def _note_created_label(value: Any) -> str:
    """DD.MM по Москве из UTC-строки БД (created_at)."""
    text = str(value or "").strip()
    try:
        parsed = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""
    try:
        local = parsed.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(OWNER_TIMEZONE))
    except Exception:
        local = parsed
    return local.strftime("%d.%m")


def _note_preview(content: Any, limit: int = OWNER_NOTE_PREVIEW_LIMIT) -> str:
    value = " ".join(str(content or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _notes_text(
    notes: list[Any],
    page: int,
    total_pages: int,
    *,
    notice: str | None = None,
) -> str:
    lines = ["📒 МОИ ЗАМЕТКИ", ""]
    if notice:
        lines.extend([f"✅ {notice}", ""])
    lines.append(f"Всего: {len(notes)} · страница {page + 1}/{total_pages}")
    lines.append("")
    if not notes:
        lines.append("Заметок пока нет.")
        lines.append("Нажмите «➕ Новая заметка», чтобы создать первую.")
        return "\n".join(lines)
    start = page * OWNER_NOTES_PAGE_SIZE
    for note in notes[start : start + OWNER_NOTES_PAGE_SIZE]:
        done = bool(note["is_done"])
        mark = "x" if done else " "
        suffix = " ✅" if done else ""
        lines.append(
            f"• [{mark}] {_note_preview(note['content'])} "
            f"(создано: {_note_created_label(note['created_at'])}){suffix}"
        )
    return "\n".join(lines)


def _notes_keyboard(
    notes: list[Any], page: int, total_pages: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    start = page * OWNER_NOTES_PAGE_SIZE
    for note in notes[start : start + OWNER_NOTES_PAGE_SIZE]:
        note_id = int(note["id"])
        toggle = "↩️" if bool(note["is_done"]) else "✓"
        builder.row(
            _button(toggle, f"owner_note_toggle:{note_id}"),
            _button("🗑️", f"owner_note_delete:{note_id}"),
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(_button("◀️", f"owner_notes_page:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(_button("▶️", f"owner_notes_page:{page + 1}"))
    if nav:
        builder.row(*nav)
    builder.row(_button("➕ Новая заметка", "owner_notes_new"))
    builder.row(_button("⬅️ Назад", "owner_notes_back"))
    return builder.as_markup()


def _notes_input_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("✖️ Отмена", "owner_notes_cancel"))
    return builder.as_markup()


async def _owner_notes_guard(
    callback: CallbackQuery, state: FSMContext
) -> tuple[Any, dict[str, Any]] | None:
    """Проверяет владельца, личный чат и актуальность его панели."""
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return None
    admin, data = prepared
    if not _is_owner(admin):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return None
    if callback.message is None or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer(
            "Раздел доступен только в личных сообщениях.", show_alert=True
        )
        return None
    return admin, data


async def _render_notes(
    state: FSMContext,
    bot: Bot,
    *,
    page: int | None = None,
    notice: str | None = None,
) -> None:
    data = await state.get_data()
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if admin is None or not _is_owner(admin):
        await state.clear()
        return
    notes = await repo.list_owner_notes(_conn(), int(admin["tg_user_id"]))
    total_pages = max(1, math.ceil(len(notes) / OWNER_NOTES_PAGE_SIZE))
    if page is None:
        page = int(data.get("notes_page") or 0)
    page = max(0, min(page, total_pages - 1))
    await state.set_state(DashboardStates.notes_list)
    await state.update_data(notes_page=page)
    await _render(
        state,
        bot,
        _notes_text(notes, page, total_pages, notice=notice),
        _notes_keyboard(notes, page, total_pages),
    )


@router.callback_query(F.data == "owner_notes")
async def cb_owner_notes(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    prepared = await _owner_notes_guard(callback, state)
    if prepared is None:
        return
    await callback.answer()
    await _render_notes(state, bot, page=0)


@router.callback_query(F.data.startswith("owner_notes_page:"))
async def cb_owner_notes_page(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _owner_notes_guard(callback, state)
    if prepared is None:
        return
    try:
        page = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректная страница.", show_alert=True)
        return
    await callback.answer()
    await _render_notes(state, bot, page=page)


@router.callback_query(F.data == "owner_notes_new")
async def cb_owner_notes_new(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _owner_notes_guard(callback, state)
    if prepared is None:
        return
    _, data = prepared
    await callback.answer()
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.notes_new)
    await _arm(state)
    await _render(
        state,
        bot,
        "📒 НОВАЯ ЗАМЕТКА\n\n"
        "Ответьте (Reply) на это сообщение текстом заметки (до 4000 символов).\n"
        "Пустой текст не сохраняется. /cancel — отмена.",
        _notes_input_keyboard(),
    )


@router.callback_query(F.data.startswith("owner_note_toggle:"))
async def cb_owner_note_toggle(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _owner_notes_guard(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    try:
        note_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректная заметка.", show_alert=True)
        return
    updated = await repo.toggle_owner_note(
        _conn(), note_id, int(admin["tg_user_id"])
    )
    if updated is None:
        await callback.answer("Заметка не найдена.", show_alert=True)
        return
    await callback.answer("Отмечено ✅" if bool(updated["is_done"]) else "Отменено ↩️")
    await _render_notes(state, bot, notice="Статус заметки обновлён.")


@router.callback_query(F.data.startswith("owner_note_delete:"))
async def cb_owner_note_delete(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _owner_notes_guard(callback, state)
    if prepared is None:
        return
    admin, _ = prepared
    try:
        note_id = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("Некорректная заметка.", show_alert=True)
        return
    deleted = await repo.delete_owner_note(
        _conn(), note_id, int(admin["tg_user_id"])
    )
    if deleted:
        await callback.answer("Заметка удалена.")
        await _render_notes(state, bot, notice="Заметка удалена.")
    else:
        await callback.answer("Заметка не найдена.", show_alert=True)
        await _render_notes(state, bot, notice="Заметка не найдена.")


@router.callback_query(F.data == "owner_notes_back")
async def cb_owner_notes_back(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _owner_notes_guard(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    await callback.answer()
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.main)
    await _render_main(
        state,
        bot,
        admin,
        private=bool(data.get("panel_private")),
    )


@router.callback_query(F.data == "owner_notes_cancel")
async def cb_owner_notes_cancel(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if not _is_owner(admin) or callback.message is None or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.main)
    await _render_main(
        state,
        bot,
        admin,
        notice="Ввод отменён.",
        private=bool(data.get("panel_private")),
    )


# --- Свой тег и информация о боте ------------------------------------------

def _my_tag_text(admin: Any, *, error: str | None = None) -> str:
    lines = ["🏷️ СМЕНА МОЕГО ТЕГА", ""]
    if error:
        lines.extend([f"❌ {error}", ""])
    lines.append(f"Текущий тег: #{_field(admin, 'display_tag')}")
    lines.append("")
    lines.append("Введите новый тег (1–30 символов: буквы, цифры, _ - .).")
    lines.append("/cancel — отмена")
    return "\n".join(lines)


def _about_text() -> str:
    return "\n".join(
        [
            "ℹ️ О БОТЕ",
            "",
            "CULT OF THE SAD — анонимная поддержка.",
            "Технологии: aiogram 3.x, PostgreSQL/SQLite.",
            "Панель: /dashboard или /panel (и в группе, и в ЛС).",
            "",
            "⬅️ В личный кабинет",
        ]
    )


def _about_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_button("⬅️ В личный кабинет", "dash:menu"))
    return builder.as_markup()


@router.callback_query(F.data == "owner:my_tag")
async def cb_owner_my_tag(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if (
        not _is_owner(admin)
        or callback.message is None
        or callback.message.chat.type != ChatType.PRIVATE
    ):
        await callback.answer(
            "🏷️ Раздел доступен только в личных сообщениях.", show_alert=True
        )
        return
    await callback.answer()
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.my_tag_new)
    await _arm(state)
    await _render(state, bot, _my_tag_text(admin), _input_cancel_keyboard())


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.my_tag_new),
    ~F.text.startswith("/cancel"),
)
async def my_tag_input(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    data = await state.get_data()
    admin = await _reply_actor(state, message)
    if admin is None:
        await state.clear()
        return
    raw = (message.text or "").strip()
    if not is_valid_display_tag(raw):
        await _render(
            state,
            bot,
            _my_tag_text(
                admin,
                error="Некорректный тег. Разрешены буквы, цифры, «_», «-», «.».",
            ),
            _input_cancel_keyboard(),
        )
        return
    existing = await repo.get_admin_by_display_tag(_conn(), raw)
    if existing is not None and int(existing["id"]) != int(admin["id"]):
        await _render(
            state,
            bot,
            _my_tag_text(admin, error=f"Тег #{raw} уже занят."),
            _input_cancel_keyboard(),
        )
        return
    updated = await repo.update_admin_display_tag(_conn(), int(admin["id"]), raw)
    if updated is None:
        await _render(
            state,
            bot,
            _my_tag_text(admin, error="Не удалось изменить тег."),
            _input_cancel_keyboard(),
        )
        return
    await repo.log_admin_activity(_conn(), int(admin["id"]), "change_tag")
    await _delete_reply(message)
    clean = _panel_only(data)
    await state.set_data(clean)
    await state.set_state(DashboardStates.main)
    await _render_main(
        state, bot, updated, notice=f"Тег изменён на #{raw}.", private=True
    )


@router.callback_query(F.data == "owner:about")
async def cb_owner_about(
    callback: CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    prepared = await _cb_prepared(callback, state)
    if prepared is None:
        return
    admin, data = prepared
    if (
        not _is_owner(admin)
        or callback.message is None
        or callback.message.chat.type != ChatType.PRIVATE
    ):
        await callback.answer(
            "ℹ️ Раздел доступен только в личных сообщениях.", show_alert=True
        )
        return
    await callback.answer()
    await state.set_data(_panel_only(data))
    await _render(state, bot, _about_text(), _about_keyboard())


@router.message(
    PanelReply(),
    StateFilter(DashboardStates.notes_new),
    ~F.text.startswith("/cancel"),
)
async def notes_new_input(message: Message, state: FSMContext, bot: Bot) -> None:
    if not await _alive(state, bot, chat_id=int(message.chat.id)):
        return
    if message.chat.type != ChatType.PRIVATE:
        await state.clear()
        return
    data = await state.get_data()
    admin = await _reply_actor(state, message)
    if admin is None or not _is_owner(admin):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if not raw:
        await _render(
            state,
            bot,
            "❌ Текст заметки не может быть пустым.\n\n"
            "Ответьте новым текстом или /cancel.",
            _notes_input_keyboard(),
        )
        return
    if len(raw) > repo.OWNER_NOTE_MAX_LENGTH:
        await _render(
            state,
            bot,
            f"❌ Слишком длинный текст (максимум "
            f"{repo.OWNER_NOTE_MAX_LENGTH} символов).\n\n"
            "Ответьте новым текстом или /cancel.",
            _notes_input_keyboard(),
        )
        return
    try:
        await repo.add_owner_note(_conn(), int(admin["tg_user_id"]), raw)
    except Exception:
        # Текст заметки не попадает в лог.
        logger.exception("Не удалось сохранить заметку")
        await _render(
            state,
            bot,
            "❌ Не удалось сохранить заметку. Попробуйте ещё раз.\n\n"
            "/cancel — отмена.",
            _notes_input_keyboard(),
        )
        return
    await _delete_reply(message)
    clean = _panel_only(data)
    await state.set_data(clean)
    await _render_notes(state, bot, notice="Заметка добавлена.")


# --- Отмена ------------------------------------------------------------------


@router.message(
    Command("cancel"),
    StateFilter(*INPUT_STATES),
)
async def dashboard_cancel(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user is None or message.chat is None:
        return
    data = await state.get_data()
    if not data.get("admin_id"):
        return
    await state.set_data(_panel_only(data))
    await state.set_state(DashboardStates.main)
    admin = await repo.get_admin_by_id(_conn(), int(data["admin_id"]))
    if admin is None:
        await state.clear()
        return
    await _delete_reply(message)
    await _render_main(
        state,
        bot,
        admin,
        notice="Отменено. Главное меню.",
        private=message.chat.type == ChatType.PRIVATE,
    )