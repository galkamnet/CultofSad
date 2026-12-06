"""Общие утилиты бота."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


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
