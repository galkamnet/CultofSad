"""Периоды статистики и нормы в Москве (MSK, UTC+3, без перехода на летнее время).

SQLite хранит временные метки в UTC как текст ``YYYY-MM-DD HH:MM:SS``.
Все границы возвращаются как naive UTC, чтобы их можно было передать в SQL
без преобразований на стороне БД.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Literal

Period = Literal["day", "week", "month", "all_time"]

# Москва: UTC+3 весь год (перехода на летнее время нет).
MSK = timezone(timedelta(hours=3))


def _utc_naive(moment: datetime | None) -> datetime:
    """Возвращает naive UTC. Naive-вход считается UTC (как в существующем коде)."""
    if moment is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def _msk_from_utc(utc_naive: datetime) -> datetime:
    return utc_naive.replace(tzinfo=timezone.utc).astimezone(MSK)


def _msk_bounds(start_msk: datetime, end_msk: datetime) -> tuple[datetime, datetime]:
    """Границы в MSK -> naive UTC (конец исключительный)."""
    return (
        start_msk.astimezone(timezone.utc).replace(tzinfo=None),
        end_msk.astimezone(timezone.utc).replace(tzinfo=None),
    )


def msk_week_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Границы текущей недели Пн 00:00 — Вс 23:59:59.999 МСК.

    Возвращает naive UTC ``(start, end)``, где ``end`` — следующий Пн 00:00 МСК
    (исключительный). Поэтому сообщение в Вс 23:59:59.999 МСК попадает в неделю,
    а в Пн 00:00:00 — уже в следующую.
    """
    local = _msk_from_utc(_utc_naive(now))
    monday = (local - timedelta(days=local.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start_msk = monday.replace(tzinfo=MSK)
    end_msk = (monday + timedelta(days=7)).replace(tzinfo=MSK)
    return _msk_bounds(start_msk, end_msk)


def msk_period_bounds(
    period: str, now: datetime | None = None
) -> tuple[datetime | None, datetime | None]:
    """Границы периода в naive UTC: ``(start, end)``, end исключительный.

    ``day`` — сегодня 00:00 МСК; ``week`` — Пн 00:00 МСК; ``month`` —
    первое число месяца 00:00 МСК; ``all_time`` — ``(None, None)``.
    """
    if period == "all_time":
        return None, None
    if period not in {"day", "week", "month"}:
        raise ValueError(f"Unknown stats period: {period}")

    local = _msk_from_utc(_utc_naive(now))
    if period == "day":
        start_msk = local.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=MSK)
        end_msk = start_msk + timedelta(days=1)
    elif period == "week":
        monday = (local - timedelta(days=local.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0, tzinfo=MSK
        )
        start_msk = monday
        end_msk = monday + timedelta(days=7)
    else:  # month
        start_msk = local.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=MSK
        )
        if local.month == 12:
            end_msk = datetime(local.year + 1, 1, 1, tzinfo=MSK)
        else:
            end_msk = datetime(local.year, local.month + 1, 1, tzinfo=MSK)

    return _msk_bounds(start_msk, end_msk)


def msk_date(utc_naive: datetime) -> date:
    """Дата в МСК для naive UTC (удобно для подписей графиков)."""
    return _msk_from_utc(utc_naive).date()