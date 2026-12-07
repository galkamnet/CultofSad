"""Буфер медиагрупп (альбомов) для пошагового сбора контента рассылки.

Альбом приходит отдельными сообщениями с общим media_group_id. Буфер копит
их с дебаунсом: каждое новое сообщение альбома сбрасывает таймер, финализация
срабатывает через timeout после последнего сообщения группы.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

OnComplete = Callable[[list[Any], Any], Awaitable[None]]


class MediaGroupBuffer:
    """Дебаунс-буфер сообщений одного media_group_id в одном чате."""

    def __init__(self, timeout: float = 1.0, on_complete: OnComplete | None = None) -> None:
        self.timeout = timeout
        self.on_complete = on_complete
        self.groups: dict[str, list[Any]] = defaultdict(list)
        self.contexts: dict[str, Any] = {}
        self.tasks: dict[str, asyncio.Task] = {}

    @staticmethod
    def _key(message: Any) -> str:
        return f"{int(message.chat.id)}:{message.media_group_id}"

    async def add(self, message: Any, context: Any = None) -> bool:
        """Добавляет сообщение в группу; True, если сообщение — часть альбома."""
        if not getattr(message, "media_group_id", None):
            return False
        key = self._key(message)
        self.groups[key].append(message)
        if context is not None:
            self.contexts[key] = context
        previous = self.tasks.pop(key, None)
        if previous is not None:
            previous.cancel()
        self.tasks[key] = asyncio.create_task(self._finalize(key))
        return True

    async def _finalize(self, key: str) -> None:
        try:
            await asyncio.sleep(self.timeout)
        except asyncio.CancelledError:
            return
        messages = self.groups.pop(key, [])
        context = self.contexts.pop(key, None)
        self.tasks.pop(key, None)
        if not messages:
            return
        messages.sort(key=lambda item: int(getattr(item, "message_id", 0) or 0))
        if self.on_complete is None:
            logger.warning("[MEDIA-GROUP] группа %s собрана (%s сообщ.), но on_complete не задан", key, len(messages))
            return
        try:
            await self.on_complete(messages, context)
        except Exception:
            logger.warning("[MEDIA-GROUP] финализация группы %s не удалась", key, exc_info=True)

    def drop(self, chat_id: int) -> None:
        """Отменяет все pending-группы чата (например, при /cancel)."""
        prefix = f"{int(chat_id)}:"
        for key in [key for key in self.groups if key.startswith(prefix)]:
            self.groups.pop(key, None)
            self.contexts.pop(key, None)
            task = self.tasks.pop(key, None)
            if task is not None:
                task.cancel()
