"""Фильтры доступа для служебных команд бота."""

from __future__ import annotations

from typing import Union

from aiogram.filters.base import Filter as BaseFilter
from aiogram.types import CallbackQuery, Message

import repositories as repo
from database import get_conn
from utils import _field

ADMIN_ROLES = {"admin", "co_owner", "owner"}


class HasReplyTo(BaseFilter):
    """True, если сообщение — ответ на другое сообщение (в т.ч. на карточку тикета)."""

    async def __call__(self, event: Union[Message, CallbackQuery]) -> bool:
        return getattr(event, "reply_to_message", None) is not None


class IsAdminCommandAllowed(BaseFilter):
    """Пропускает событие только active admin/co_owner/owner из БД.

    Для обычных пользователей возвращает False: aiogram переходит к следующему
    подходящему хендлеру (обычно пользовательскому тикетному флоу), поэтому
    служебные слова в сообщениях клиентов не триггерят системные команды.
    """

    async def __call__(self, event: Union[Message, CallbackQuery]) -> bool:
        user = getattr(event, "from_user", None)
        if user is None:
            return False
        try:
            conn = get_conn()
        except RuntimeError:
            return False
        admin = await repo.get_admin_by_tg_id(conn, user.id)
        return bool(
            admin is not None
            and _field(admin, "role") in ADMIN_ROLES
            and _field(admin, "is_active", 1)
        )


class IsModerator(IsAdminCommandAllowed):
    """Активный админ/совладелец/владелец (включая стажёра)."""


class HasModerationRights(IsModerator):
    """Админ без стажёрского флага — может выполнять модерацию."""

    async def __call__(self, event: Union[Message, CallbackQuery]) -> bool:
        if not await super().__call__(event):
            return False
        user = getattr(event, "from_user", None)
        if user is None:
            return False
        try:
            conn = get_conn()
        except RuntimeError:
            return False
        admin = await repo.get_admin_by_tg_id(conn, user.id)
        return bool(admin is not None and not _field(admin, "is_trainee", 0))


class LacksModerationRights(IsModerator):
    """Стажёр (is_trainee=1) — получает отказ, но не выполняет модерацию."""

    async def __call__(self, event: Union[Message, CallbackQuery]) -> bool:
        if not await super().__call__(event):
            return False
        user = getattr(event, "from_user", None)
        if user is None:
            return False
        try:
            conn = get_conn()
        except RuntimeError:
            return False
        admin = await repo.get_admin_by_tg_id(conn, user.id)
        return bool(admin is not None and _field(admin, "is_trainee", 0))
