"""Pydantic-модели для валидации и правила публичных тегов администраторов."""

import re

from pydantic import BaseModel, ConfigDict

DISPLAY_TAG_PATTERN = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_.-]{1,30}$")


def is_valid_display_tag(tag: object) -> bool:
    """True только для тега 1–30 символов без '#', пробелов и управляющих символов."""
    if not isinstance(tag, str):
        return False
    if tag != tag.strip():
        return False
    return bool(DISPLAY_TAG_PATTERN.fullmatch(tag))


def normalize_tag_for_storage(tag: object) -> str:
    """Нормализует тег для хранения: без пробелов по краям и без ведущих '#'."""
    return str(tag or "").strip().lstrip("#")


def normalize_tag_key(tag: object) -> str:
    """Case-insensitive ключ уникальности тега."""
    return normalize_tag_for_storage(tag).casefold()


def format_display_tag(tag: object) -> str:
    """Отображение тега: всегда ровно один '#', даже если в БД legacy-значение с '#'."""
    value = normalize_tag_for_storage(tag)
    return f"#{value}" if value else "#"


class StrictModel(BaseModel):
    """База для моделей: запрет неизвестных полей на входе."""

    model_config = ConfigDict(extra="forbid")