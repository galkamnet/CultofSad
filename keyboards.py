"""Inline-клавиатуры пользовательского и админского интерфейсов."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from utils import _field

MENU_CREATE_TICKET_CALLBACK = "menu:create_ticket"
MENU_BECOME_ADMIN_CALLBACK = "menu:become_admin"
MENU_STATUS_CALLBACK = "check_status"
MENU_EXHALE_CALLBACK = "menu:exhale"
MENU_MY_DIALOGS_CALLBACK = "menu:my_dialogs"
MENU_MY_TICKET_CALLBACK = "user:status"
MENU_SETTINGS_CALLBACK = "menu:settings"
MENU_CONTINUE_TICKET_CALLBACK = "menu:continue_ticket"
MENU_CLOSE_TICKET_PREFIX = "menu:close_ticket"
MENU_BACK_CALLBACK = "menu:back"
# Кнопка «Кто на смене?» — пользовательская, данные из admin_duty_states.
MENU_WHO_ON_SHIFT_CALLBACK = "adm:who_on_shift"
# Кнопки админа ведут на существующие callback'и панели (без дублирования логики).
MENU_ADMIN_PANEL_CALLBACK = "dash:menu"
MENU_REST_CALLBACK = "rest:add"
MENU_OWNER_STATS_CALLBACK = "menu:owner_stats"
# Личный пульт админа и вход в админ-панель владельца — разные callback'и.
MENU_ADMIN_SHIFT_CALLBACK = "adm:my_shift"
MENU_OWNER_ADMIN_PANEL_CALLBACK = "adm:panel"


def get_admin_personal_menu() -> InlineKeyboardMarkup:
    """Личный пульт администратора/стажера: только «Моя смена».

    Ни тикетов, ни отдыха, ни статистики — только смена. Доступ к
    управлением тикетами/составом — через отдельную панель/команду, не смешиваем.
    """
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⏱️ Моя смена",
            callback_data=MENU_ADMIN_SHIFT_CALLBACK,
        )
    )
    return builder.as_markup()


def get_owner_administration_panel() -> InlineKeyboardMarkup:
    """Владельческое меню: только вход в раздел «Администрация».

    У владельца нет личного пульта «Моя смена» здесь: смены он управляет
    внутри раздела «Администрация» (Дежурства), а не через личный пульт админа.
    """
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="⚙️ Администрация",
            callback_data=MENU_OWNER_ADMIN_PANEL_CALLBACK,
        )
    )
    return builder.as_markup()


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
    - ``in_ticket`` — есть активный тикет: продолжить + мой тикет + закрыть.
    - ``admin`` — личный пульт администратора/стажера: ТОЛЬКО «⏱️ Моя смена».
    - ``owner`` — владельческое меню: ТОЛЬКО «⚙️ Администрация» (без «Моя смена»).

    Сценарий задаёт полный набор: без URL-кнопок, без «на всякий случай» и
    без лишних строк. Клавиатура собирается целиком, ничего не добавляется
    поверх. Пользовательские сценарии (``new``/``returning``/``in_ticket``)
    содержат «🟢 Кто на смене?» — данные из admin_duty_states.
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
        builder.row(
            InlineKeyboardButton(
                text="🟢 Кто на смене?",
                callback_data=MENU_WHO_ON_SHIFT_CALLBACK,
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
        builder.row(
            InlineKeyboardButton(
                text="🟢 Кто на смене?",
                callback_data=MENU_WHO_ON_SHIFT_CALLBACK,
            )
        )
    elif scenario == "in_ticket":
        ref = str(ticket_ref or "").strip()
        label = f"💬 Продолжить диалог #{ref}" if ref else "💬 Продолжить диалог"
        assert ticket_id is not None, "in_ticket keyboard requires ticket_id"
        builder.row(
            InlineKeyboardButton(
                text=label,
                callback_data=MENU_CONTINUE_TICKET_CALLBACK,
            )
        )
        builder.row(
            InlineKeyboardButton(
                text="📍 Мой тикет",
                callback_data=MENU_MY_TICKET_CALLBACK,
            )
        )
        builder.row(
            InlineKeyboardButton(
                text="✅ Закрыть обращение",
                callback_data=f"{MENU_CLOSE_TICKET_PREFIX}:{int(ticket_id)}",
            )
        )
        builder.row(
            InlineKeyboardButton(
                text="🟢 Кто на смене?",
                callback_data=MENU_WHO_ON_SHIFT_CALLBACK,
            )
        )
    elif scenario == "admin":
        # Личный пульт: только смена. Ни тикетов, ни отдыха, ни статистики.
        return get_admin_personal_menu()
    elif scenario == "owner":
        # Владелец: только вход в админ-панель. «Моя смена» здесь намеренно нет.
        return get_owner_administration_panel()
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
    """Три основные кнопки карточки тикета.

    Свободный тикет: «В работу» + «Завершить» в одном ряду, «Созвать» ниже.
    Уже назначенный: «В работу» убирается — клавиатура в группе общая, и
    кнопка «Мой» врала бы остальным администраторам.
    """
    builder = InlineKeyboardBuilder()
    if taken:
        builder.row(
            InlineKeyboardButton(
                text="🔴 Завершить",
                callback_data=f"ticket:close:{ticket_id}",
            )
        )
    else:
        builder.row(
            InlineKeyboardButton(
                text="🟢 В работу",
                callback_data=f"ticket:take:{ticket_id}",
            ),
            InlineKeyboardButton(
                text="🔴 Завершить",
                callback_data=f"ticket:close:{ticket_id}",
            ),
        )
    builder.row(
        InlineKeyboardButton(
            text="📞 Созвать",
            callback_data=f"summons:create:{ticket_id}",
        )
    )
    return builder.as_markup()


def status_check_keyboard() -> InlineKeyboardMarkup:
    """Кнопка «Проверить статус» для пользовательского чата."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="📍 Проверить статус",
            callback_data=MENU_STATUS_CALLBACK,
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