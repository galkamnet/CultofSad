"""Inline-клавиатуры пользовательского и админского интерфейсов."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder


def _field(item: Any, name: str, default: Any = None) -> Any:
    """Достаёт поле из dict/Record/объекта без жёсткой привязки к типу."""
    if item is None:
        return default
    if isinstance(item, Mapping):
        return item.get(name, default)
    try:
        return item[name]
    except (KeyError, IndexError, TypeError):
        return getattr(item, name, default)


def categories_keyboard(categories: Sequence[Any]) -> InlineKeyboardMarkup:
    """Клавиатура выбора категории обращения."""
    builder = InlineKeyboardBuilder()
    for category in categories:
        slug = _field(category, "slug")
        name = _field(category, "name")
        if slug is None or name is None:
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
    builder.adjust(1 if taken else 2)
    return builder.as_markup()
