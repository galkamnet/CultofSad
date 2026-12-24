"""Inline-клавиатуры пользовательского и админского интерфейсов."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from utils import _field
from priority import priority_callback_data

MENU_CREATE_TICKET_CALLBACK = "menu:create_ticket"
MENU_BECOME_ADMIN_CALLBACK = "menu:become_admin"
MENU_STATUS_CALLBACK = "check_status"
MENU_EXHALE_CALLBACK = "menu:exhale"
MENU_MY_DIALOGS_CALLBACK = "menu:my_dialogs"
MENU_SETTINGS_CALLBACK = "menu:settings"
MENU_CONTINUE_TICKET_CALLBACK = "menu:continue_ticket"
MENU_CLOSE_TICKET_PREFIX = "menu:close_ticket"
MENU_BACK_CALLBACK = "menu:back"
# Кнопки админа ведут на существующие callback'и панели (без дублирования логики).
MENU_ADMIN_PANEL_CALLBACK = "dash:menu"
MENU_REST_CALLBACK = "rest:add"
MENU_OWNER_STATS_CALLBACK = "menu:owner_stats"


def dynamic_welcome_keyboard(
    *,
    scenario: str,
    ticket_ref: str | None = None,
    ticket_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Динамическое меню /start: только релевантные кнопки для текущего состояния.

    Сценарии:
    - ``new`` — новый пользователь: начать разговор + просто выдохнуть.
    - ``returning`` — постоянный, без активного тикета: начать + мои диалоги + настройки.
    - ``in_ticket`` — есть активный тикет: продолжить + завершить.
    - ``admin`` / ``owner`` — админ/владелец: панель, отдых, (статистика владельцу).

    Сценарий задаёт полный набор: без URL-кнопок, без «на всякий случай» и
    без лишних строк. Клавиатура собирается целиком, ничего не добавляется
    поверх.
    """
    builder = InlineKeyboardBuilder()
    if scenario == "new":
        builder.row(
            InlineKeyboardButton(
                text="💬 Начать разговор",
                callback_data=MENU_CREATE_TICKET_CALLBACK,
            )
        )
        builder.row(
            InlineKeyboardButton(
                text="🤫 Просто выдохнуть",
                callback_data=MENU_EXHALE_CALLBACK,
            )
        )
    elif scenario == "returning":
        builder.row(
            InlineKeyboardButton(
                text="💬 Начать разговор",
                callback_data=MENU_CREATE_TICKET_CALLBACK,
            )
        )
        builder.row(
            InlineKeyboardButton(
                text="📝 Мои диалоги",
                callback_data=MENU_MY_DIALOGS_CALLBACK,
            )
        )
        builder.row(
            InlineKeyboardButton(
                text="⚙️ Настройки",
                callback_data=MENU_SETTINGS_CALLBACK,
            )
        )
    elif scenario == "in_ticket":
        ref = str(ticket_ref or "").strip()
        label = f"💬 Продолжить диалог #{ref}" if ref else "💬 Продолжить диалог"
        builder.row(
            InlineKeyboardButton(
                text=label,
                callback_data=MENU_CONTINUE_TICKET_CALLBACK,
            )
        )
        builder.row(
            InlineKeyboardButton(
                text="🛑 Завершить диалог",
                callback_data=f"{MENU_CLOSE_TICKET_PREFIX}:{int(ticket_id)}",
            )
        )
    elif scenario == "admin":
        builder.row(
            InlineKeyboardButton(text="📋 Тикеты", callback_data=MENU_ADMIN_PANEL_CALLBACK)
        )
        builder.row(
            InlineKeyboardButton(text="⏸️ Отдых", callback_data=MENU_REST_CALLBACK)
        )
    elif scenario == "owner":
        builder.row(
            InlineKeyboardButton(text="📋 Тикеты", callback_data=MENU_ADMIN_PANEL_CALLBACK)
        )
        builder.row(
            InlineKeyboardButton(text="⏸️ Отдых", callback_data=MENU_REST_CALLBACK)
        )
        builder.row(
            InlineKeyboardButton(
                text="📊 Статистика", callback_data=MENU_OWNER_STATS_CALLBACK
            )
        )
    return builder.as_markup()


def categories_keyboard(categories: Sequence[Any]) -> InlineKeyboardMarkup:
    """Клавиатура выбора категории обращения."""
    builder = InlineKeyboardBuilder()
    for category in categories:
        slug = _field(category, "slug")
        name = _field(category, "name")
        if slug is None or name is None:
            continue
        if not _field(category, "is_active", 1):
            continue
        builder.row(
            InlineKeyboardButton(
                text=str(name),
                callback_data=f"cat:{slug}",
            )
        )
    return builder.as_markup()


def ticket_card_keyboard(ticket_id: int, *, taken: bool = False) -> InlineKeyboardMarkup:
    """Кнопки карточки тикета в админ-группе, включая выбор приоритета."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🟢 Обычный",
            callback_data=priority_callback_data(ticket_id, 0),
        ),
        InlineKeyboardButton(
            text="🟡 Повышенный",
            callback_data=priority_callback_data(ticket_id, 1),
        ),
        InlineKeyboardButton(
            text="🔴 Критический",
            callback_data=priority_callback_data(ticket_id, 2),
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text="📚 Библиотека",
            callback_data=f"ticket:lib:{ticket_id}",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="ℹ️ История",
            callback_data=f"ticket:history:{ticket_id}",
        )
    )
    if taken:
        builder.row(
            InlineKeyboardButton(
                text="Закрыть тикет",
                callback_data=f"ticket:close:{ticket_id}",
            ),
            InlineKeyboardButton(
                text="🚨 Созвать дежурных",
                callback_data=f"summons:create:{ticket_id}",
            ),
        )
    else:
        builder.row(
            InlineKeyboardButton(
                text="Взять в работу",
                callback_data=f"ticket:take:{ticket_id}",
            ),
            InlineKeyboardButton(
                text="Закрыть тикет",
                callback_data=f"ticket:close:{ticket_id}",
            ),
        )
        builder.row(
            InlineKeyboardButton(
                text="🚨 Созвать дежурных",
                callback_data=f"summons:create:{ticket_id}",
            )
        )
    return builder.as_markup()


FEEDBACK_RATING_LABELS = {
    1: "👎 Не помогло",
    2: "🤔 Частично",
    3: "👍 Помогло",
}


def feedback_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    """Клавиатура опроса после закрытия тикета."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=FEEDBACK_RATING_LABELS[3],
            callback_data=f"fb:rating:{ticket_id}:3",
        ),
        InlineKeyboardButton(
            text=FEEDBACK_RATING_LABELS[2],
            callback_data=f"fb:rating:{ticket_id}:2",
        ),
        InlineKeyboardButton(
            text=FEEDBACK_RATING_LABELS[1],
            callback_data=f"fb:rating:{ticket_id}:1",
        ),
    )
    return builder.as_markup()


def feedback_skip_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    """Кнопка пропуска комментария к негативному отзыву."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⏭ Пропустить",
            callback_data=f"fb:skip:{ticket_id}",
        )
    )
    return builder.as_markup()
