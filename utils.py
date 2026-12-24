"""Общие утилиты бота."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# Правила Telegram-username: 5–32 символа, латинские буквы/цифры/_,
# начинается с буквы, не заканчивается на "_".
TELEGRAM_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]$")


def parse_tg_username(raw: str | None) -> str | None:
    """Возвращает username без '@' или None, если это не username.

    Отсекает пустое значение, числовой ID, имена с пробелами/кириллицей и
    неверные по правилам Telegram ники. Поддерживает ввод с '@' и без.
    """
    if not raw:
        return None
    value = str(raw).strip()
    if value.startswith("@"):
        value = value[1:]
    if not TELEGRAM_USERNAME_RE.fullmatch(value):
        return None
    return value


def _field(item: Any, name: str, default: Any = None) -> Any:
    """Достаёт поле из dict/sqlite3.Row/объекта без жёсткой привязки к типу."""
    if item is None:
        return default
    if isinstance(item, Mapping):
        return item.get(name, default)
    try:
        return item[name]
    except (KeyError, IndexError, TypeError):
        return getattr(item, name, default)
