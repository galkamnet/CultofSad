"""Анти-спам защита создания новых тикетов (in-memory, без БД).

Логика:
- на каждого пользователя храним метки времени успешно созданных тикетов
  в окне SPAM_WINDOW_MINUTES;
- если тикетов за окно уже SPAM_MAX_TICKETS, следующий запрос не создаётся:
  пользователю пишем ожидание с остатком минут, блокируем его на
  SPAM_BLOCK_DURATION_MINUTES и один раз уведомляем админов в группе;
- владельцы и co-owner не под лимитом;
- «СРОЧНО …» обходит лимит (с ограничением 1 раз в 10 минут на пользователя)
  и уведомляет админов как срочное обращение.

Данные живут только в памяти: при рестарте счётчики обнуляются. В БД и логи
пишется только user_id, без текстов переписки.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

import repositories as repo
from config import settings
from database import get_conn
from utils import _field

logger = logging.getLogger(__name__)

EMERGENCY_KEYWORD = "СРОЧНО"
EMERGENCY_MIN_INTERVAL_SECONDS = 10 * 60

SPAM_ALERT_TEMPLATE = "🚨 Возможный спам от user_id {user_id}. Лимит превышен."
EMERGENCY_ALERT_TEMPLATE = "🚨 Срочное обращение от user_id {user_id} (обход анти-спама)."

PANEL_EXEMPT_ROLES = {"owner", "co_owner"}


EMERGENCY_RE = re.compile(r"^СРОЧНО\b", re.IGNORECASE)


def is_emergency_text(text: str | None) -> bool:
    """«СРОЧНО», «СРОЧНО: …», «срочно — …» — срочный запрос."""
    return bool(EMERGENCY_RE.match((text or "").strip()))


def wait_message(wait_minutes: int) -> str:
    """Текст ожидания для пользователя (формулировка по ТЗ)."""
    return (
        "⏳ Вы создали слишком много обращений. "
        f"Подождите {wait_minutes} мин. "
        'Если экстренно — напишите "СРОЧНО".'
    )


@dataclass(frozen=True)
class SpamVerdict:
    """Результат проверки перед созданием тикета."""

    allowed: bool
    wait_minutes: int = 0
    block_just_set: bool = False  # блок только что наложен — нужно алертить админов


class TicketSpamGuard:
    """Счётчик тикетов в окне + блокировка нарушителя (в памяти)."""

    def __init__(
        self,
        *,
        max_tickets: int,
        window_seconds: int,
        block_seconds: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_tickets < 1:
            raise ValueError("max_tickets должен быть >= 1")
        if window_seconds < 1:
            raise ValueError("window_seconds должен быть >= 1")
        if block_seconds < 1:
            raise ValueError("block_seconds должен быть >= 1")
        self._max_tickets = max_tickets
        self._window_seconds = window_seconds
        self._block_seconds = block_seconds
        self._clock = clock
        self._hits: dict[int, deque[float]] = {}
        self._blocked_until: dict[int, float] = {}
        self._emergency_at: dict[int, float] = {}

    # --- вспомогательное ---

    def _prune(self, user_id: int, now: float) -> deque[float]:
        hits = self._hits.setdefault(user_id, deque())
        cutoff = now - self._window_seconds
        while hits and hits[0] <= cutoff:
            hits.popleft()
        return hits

    @staticmethod
    def _wait_minutes(now: float, until: float) -> int:
        return max(1, math.ceil(max(0.0, until - now) / 60.0))

    def _maybe_purge(self, now: float) -> None:
        """Сбрасывает мусор, когда в памяти накопилось много пользователей."""
        if len(self._hits) <= 256:
            return
        cutoff = now - self._window_seconds
        for user_id, hits in list(self._hits.items()):
            if not hits or hits[-1] <= cutoff:
                self._hits.pop(user_id, None)
        for user_id, until in list(self._blocked_until.items()):
            if until <= now:
                self._blocked_until.pop(user_id, None)

    # --- публичное API ---

    def check(self, user_id: int) -> SpamVerdict:
        """Проверить, можно ли создать тикет. Если лимит превышен — наложить блок."""
        now = self._clock()
        self._maybe_purge(now)

        until = self._blocked_until.get(user_id)
        if until is not None:
            if now < until:
                return SpamVerdict(False, self._wait_minutes(now, until))
            # Блок истёк — даём пользователю свежее окно, даже если конфиг
            # укоротил блокировку меньше окна подсчёта.
            del self._blocked_until[user_id]
            self._hits.pop(user_id, None)

        hits = self._prune(user_id, now)
        if len(hits) >= self._max_tickets:
            blocked_until = now + self._block_seconds
            self._blocked_until[user_id] = blocked_until
            return SpamVerdict(
                False,
                self._wait_minutes(now, blocked_until),
                block_just_set=True,
            )
        return SpamVerdict(True)

    def register(self, user_id: int) -> None:
        """Зафиксировать успешно созданный тикет."""
        now = self._clock()
        self._prune(user_id, now).append(now)

    def is_blocked(self, user_id: int) -> int:
        """Сколько минут осталось блокировки (0 — не блокирован)."""
        until = self._blocked_until.get(user_id)
        if until is None:
            return 0
        now = self._clock()
        if now >= until:
            del self._blocked_until[user_id]
            self._hits.pop(user_id, None)
            return 0
        return self._wait_minutes(now, until)

    def allow_emergency(self, user_id: int) -> bool:
        """Разрешить «СРОЧНО» (не чаще раза в EMERGENCY_MIN_INTERVAL_SECONDS)."""
        now = self._clock()
        last = self._emergency_at.get(user_id)
        if last is not None and now - last < EMERGENCY_MIN_INTERVAL_SECONDS:
            return False
        self._emergency_at[user_id] = now
        return True

    def unblock(self, user_id: int) -> None:
        """Разблокировать вручную (/unblock_spam) и сбросить счётчик."""
        self._blocked_until.pop(user_id, None)
        self._hits.pop(user_id, None)
        self._emergency_at.pop(user_id, None)

    def reset(self) -> None:
        self._hits.clear()
        self._blocked_until.clear()
        self._emergency_at.clear()

    def update_limits(
        self,
        *,
        max_tickets: int,
        window_seconds: int,
        block_seconds: int,
    ) -> None:
        """Меняет лимиты без рестарта (используется панелью владельца)."""
        if max_tickets < 1:
            raise ValueError("max_tickets должен быть >= 1")
        if window_seconds < 1:
            raise ValueError("window_seconds должен быть >= 1")
        if block_seconds < 1:
            raise ValueError("block_seconds должен быть >= 1")
        self._max_tickets = max_tickets
        self._window_seconds = window_seconds
        self._block_seconds = block_seconds


ticket_spam = TicketSpamGuard(
    max_tickets=settings.spam_max_tickets,
    window_seconds=settings.spam_window_minutes * 60,
    block_seconds=settings.spam_block_duration_minutes * 60,
)


def apply_spam_limits(
    *,
    max_tickets: int,
    window_minutes: int,
    block_minutes: int,
) -> None:
    """Применяет новые лимиты анти-спама к работающему guard-объекту."""
    ticket_spam.update_limits(
        max_tickets=max_tickets,
        window_seconds=max(1, int(window_minutes) * 60),
        block_seconds=max(1, int(block_minutes) * 60),
    )


async def is_spam_exempt(user_id: int) -> bool:
    """Владельцы и co-owner под анти-спамом не попадают."""
    if user_id in settings.owner_ids:
        return True
    try:
        conn = get_conn()
    except RuntimeError:
        return False
    admin = await repo.get_admin_by_tg_id(conn, user_id)
    if admin is None:
        return False
    return _field(admin, "role") in PANEL_EXEMPT_ROLES and _field(admin, "is_active", 1)


async def alert_admins(bot, text: str) -> None:
    """Отправить алерт в админ-группу; сбой алерта не ломает сценарий с тикетом."""
    try:
        await bot.send_message(chat_id=settings.admin_group_id, text=text)
    except Exception:
        logger.warning("[ANTI-SPAM] не удалось отправить алерт в группу", exc_info=True)
