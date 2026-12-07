"""Inline-клавиатуры пользовательского и админского интерфейсов."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from utils import _field

MENU_CREATE_TICKET_CALLBACK = "menu:create_ticket"
MENU_BECOME_ADMIN_CALLBACK = "menu:become_admin"

DEFAULT_CHANNEL_URL = "https://t.me/CU666LTssaDD"
DEFAULT_RULES_POST_URL = "https://t.me/CULTOFTHESADER/3"


def welcome_menu_keyboard(
    channel_url: str = DEFAULT_CHANNEL_URL,
    rules_post_url: str = DEFAULT_RULES_POST_URL,
) -> InlineKeyboardMarkup:
    """Главное приветственное меню /start (URL-кнопки открывает сам Telegram)."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🎫 Создать обращение",
            callback_data=MENU_CREATE_TICKET_CALLBACK,
        )
    )
    builder.row(
        InlineKeyboardButton(text="📜 Правила сервиса", url=rules_post_url),
        InlineKeyboardButton(text="📢 Наш канал", url=channel_url),
    )
    builder.row(
        InlineKeyboardButton(
            text="💬 Стать админом",
            callback_data=MENU_BECOME_ADMIN_CALLBACK,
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
    """Кнопки карточки тикета в админ-группе."""
    builder = InlineKeyboardBuilder()
    if not taken:
        builder.button(text="Взять в работу", callback_data=f"ticket:take:{ticket_id}")
    builder.button(text="Закрыть тикет", callback_data=f"ticket:close:{ticket_id}")
    builder.button(text="🚨 Созвать дежурных", callback_data=f"summons:create:{ticket_id}")
    builder.adjust(2)
    return builder.as_markup()
