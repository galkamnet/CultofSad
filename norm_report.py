"""Еженедельный отчёт по норме сообщений администраторов.

Надстройка поверх строгой нормы: данные берутся из
``repositories.get_all_admins_norm_summary`` (активные админы, неделя
Пн-Вс МСК, только сообщения для процента) и
``repositories.get_admin_norm_count`` (личная неделя). Новые таблицы
и логика инкремента счётчиков не добавляются.

Отчёт рассылается всем активным owner/co-owner в личные сообщения.
Флаг ``last_norm_report_sent`` (таблица ``bot_state``) хранит ISO-ключ
недели, чтобы один и тот же отчёт не улетел дважды после рестарта.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Sequence

from aiogram import Bot

import repositories as repo
from config import settings
from database import get_conn

logger = logging.getLogger(__name__)

NORM_STATE_KEY = "last_norm_report_sent"

# Москва: UTC+3 весь год (перехода на летнее время нет), поэтому fixed offset
# не требует tzdata и одинаково работает в Windows/Linux.
REPORT_TZ = timezone(timedelta(hours=3))

Bucket = Literal["green", "red"]

BUCKET_LABELS: dict[Bucket, str] = {
    "green": "Выполнили норму",
    "red": "Отстают",
}
BUCKET_EMOJI: dict[Bucket, str] = {
    "green": "🟢",
    "red": "🔴",
}

NORM_GREEN_FROM = 100  # 200/200 и выше — выполнили; без жёлтого
BAR_WIDTH = 10
BAR_FULL = "█"
BAR_EMPTY = "░"


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _plural_ru(count: int, one: str, few: str, many: str) -> str:
    """Русское число: 1 сообщение / 2 сообщения / 5 сообщений."""
    count = abs(count)
    if count % 100 in (11, 12, 13, 14):
        return many
    if count % 10 == 1:
        return one
    if 2 <= count % 10 <= 4:
        return few
    return many


def progress_percent(messages: int, norm: int) -> int:
    """Процент выполнения, округлённый вниз: 175/200 -> 87%, 245/200 -> 122%.

    Норма 0/отрицательная — защита от деления на ноль: процент 0.
    """
    messages_value = _as_int(messages)
    norm_value = _as_int(norm)
    if norm_value <= 0:
        return 0
    return max(0, messages_value) * 100 // norm_value


def bucket_for_percent(percent: int) -> Bucket:
    """≥100% — 🟢, <100% — 🔴. Жёлтого нет: цвета жёсткие по норме."""
    if percent >= NORM_GREEN_FROM:
        return "green"
    return "red"


def progress_bar(percent: int, width: int = BAR_WIDTH) -> str:
    """Полоса прогресса из блоков; проценты сверх 100% заполняют на всё."""
    if width <= 0:
        return ""
    clamped = max(0, min(width, _as_int(percent) * width // 100))
    return BAR_FULL * clamped + BAR_EMPTY * (width - clamped)


def _handle(display_tag: Any) -> str:
    """@Тег без ведущих '#'/'@' (теги в БД хранятся без '#')."""
    value = str(display_tag or "").strip().lstrip("#@")
    return f"@{value}" if value else "@"


def _admin_line(item: dict[str, Any], norm: int) -> str:
    messages = _as_int(item.get("messages_count"))
    tickets = _as_int(item.get("tickets_taken"))
    percent = progress_percent(messages, norm)
    return (
        f"{_handle(item.get('display_tag'))} — {messages} ({percent}%)"
        f" | {tickets} {_plural_ru(tickets, 'тикет', 'тикета', 'тикетов')}"
    )


def _iso_week_key(moment: datetime) -> str:
    iso_year, iso_week, _ = moment.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def build_norm_report(
    summary: Sequence[dict[str, Any]],
    norm: int,
    *,
    week_number: int | None = None,
    now: datetime | None = None,
) -> str:
    """Собирает текст отчёта из уже посчитанной сводки репозитория.

    Порядок групп: 🟢, 🟡, 🔴; внутри группы — по убыванию сообщений.
    """
    moment = now or datetime.now(REPORT_TZ)
    week = week_number if week_number is not None else moment.isocalendar().week
    norm_value = _as_int(norm)

    groups: dict[Bucket, list[dict[str, Any]]] = {"green": [], "red": []}
    for item in summary:
        percent = progress_percent(item.get("messages_count"), norm_value)
        groups[bucket_for_percent(percent)].append(item)

    def sort_key(item: dict[str, Any]) -> tuple[int, int, int]:
        return (
            -_as_int(item.get("messages_count")),
            -_as_int(item.get("tickets_taken")),
            _as_int(item.get("admin_id")),
        )

    lines = [
        f"📊 Еженедельный отчет по нормам (Неделя {week})",
        f"Норма: {norm_value} {_plural_ru(norm_value, 'сообщение', 'сообщения', 'сообщений')}",
    ]
    for bucket in ("green", "red"):
        members = sorted(groups[bucket], key=sort_key)
        if not members:
            continue
        lines.append(
            f"{BUCKET_EMOJI[bucket]} {BUCKET_LABELS[bucket]}: "
            + "; ".join(_admin_line(item, norm_value) for item in members)
        )
    if not summary:
        lines.append("Администраторы не найдены.")
    lines.append(
        "ℹ️ Владелец, примите решение о мерах воздействия самостоятельно."
    )
    return "\n".join(lines)


def build_my_norm(
    stats: dict[str, Any],
    display_tag: Any,
    norm: int,
    *,
    week_number: int | None = None,
    now: datetime | None = None,
) -> str:
    """Личный прогресс-бар админа за неделю (данные из get_admin_stats)."""
    moment = now or datetime.now(REPORT_TZ)
    week = week_number if week_number is not None else moment.isocalendar().week
    norm_value = _as_int(norm)
    messages = _as_int(stats.get("messages_count"))
    percent = progress_percent(messages, norm_value)
    bucket = bucket_for_percent(percent)
    remaining = max(0, norm_value - messages)
    if messages > norm_value:
        progress = f"Превышение на {messages - norm_value} {_plural_ru(messages - norm_value, 'сообщение', 'сообщения', 'сообщений')}"
    else:
        progress = f"Осталось: {remaining} {_plural_ru(remaining, 'сообщение', 'сообщения', 'сообщений')}"

    return "\n".join(
        [
            f"📊 Моя норма за неделю {week}",
            f"Норма: {norm_value} {_plural_ru(norm_value, 'сообщение', 'сообщения', 'сообщений')}",
            f"Прогресс: {progress_bar(percent)} {percent}%",
            f"Сделано: {messages} из {norm_value} {_plural_ru(norm_value, 'сообщение', 'сообщения', 'сообщений')}",
            progress,
            f"{BUCKET_EMOJI[bucket]} {BUCKET_LABELS[bucket]}",
        ]
    )


def _owner_recipients(summary: Sequence[dict[str, Any]]) -> list[int]:
    """Все активные owner/co-owner из сводки; fallback — OWNER_IDS из env."""
    recipients: list[int] = []
    seen: set[int] = set()
    for item in summary:
        if item.get("role") not in {"owner", "co_owner"}:
            continue
        if not _as_int(item.get("is_active"), 1):
            continue
        tg_id = _as_int(item.get("tg_user_id"))
        if tg_id and tg_id not in seen:
            seen.add(tg_id)
            recipients.append(tg_id)
    if recipients:
        return recipients
    for tg_id in settings.owner_ids:
        if tg_id not in seen:
            seen.add(tg_id)
            recipients.append(tg_id)
    return recipients


async def run_weekly_norm_report(
    bot: Bot,
    *,
    conn: Any | None = None,
    norm: int | None = None,
    week_number: int | None = None,
    force: bool = False,
    now: datetime | None = None,
) -> bool:
    """Готовит и отправляет отчёт по норме.

    Авто-режим (``force=False``): пропускает неделю, если отчёт уже был
    отправлен (флаг в ``bot_state``), и ставит флаг после успешной отправки.
    Ручной режим (``force=True``): отправляет без проверки/становки флага,
    чтобы `/team_norm` работал в любой момент недели.

    Возвращает True, если отчёт доставлен всем получателям (auto-режим)
    или хотя бы одному (ручной /team_norm).
    """
    db_conn = conn if conn is not None else get_conn()
    norm_value = settings.admin_weekly_message_norm if norm is None else _as_int(norm)
    moment = now or datetime.now(REPORT_TZ)
    week = week_number if week_number is not None else moment.isocalendar().week
    week_key = _iso_week_key(moment)

    if not force:
        last_sent = await repo.get_bot_state(db_conn, NORM_STATE_KEY)
        if last_sent == week_key:
            logger.info("[NORM] report for week %s already sent, skipping", week_key)
            return False

    summary = await repo.get_all_admins_norm_summary(db_conn, now=moment)
    recipients = _owner_recipients(summary)
    if not recipients:
        logger.warning("[NORM] no active owner/co-owner recipients; report skipped")
        return False

    text = build_norm_report(summary, norm_value, week_number=week)
    delivered = 0
    for tg_id in recipients:
        try:
            await bot.send_message(tg_id, text)
            delivered += 1
        except Exception:
            logger.exception("[NORM] failed to send report to tg_id=%s", tg_id)

    if force:
        logger.info(
            "[NORM] manual report for week %s sent to %s/%s recipients",
            week,
            delivered,
            len(recipients),
        )
        return delivered > 0

    # Флаг ставим после полного успеха: тогда следующий запуск в эту же
    # неделю не повторит рассылку. При частичной ошибке флаг не ставится,
    # и отчёт будет повторён на следующем запуске.
    if delivered == len(recipients):
        await repo.set_bot_state(db_conn, NORM_STATE_KEY, week_key)
    return delivered == len(recipients)

NORM_NOTIFY_PREFIX = "norm_notified_"


def _msk_now(value: datetime | None) -> datetime:
    moment = value or datetime.now(REPORT_TZ)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=REPORT_TZ)
    return moment.astimezone(REPORT_TZ)


async def check_norm_notifications(
    bot: Bot,
    *,
    conn: Any | None = None,
    norm: int | None = None,
    now: datetime | None = None,
) -> int:
    """Отправляет одно уведомление при достижении нормы и ставит флаг недели.

    Проверка безопасна к повторным запускам: флаг хранится в ``bot_state``
    как ``norm_notified_<admin_id>_<week_key>``. Если отправка не удалась,
    флаг не ставится и повтор произойдёт на следующем цикле.
    """
    db_conn = conn if conn is not None else get_conn()
    norm_value = settings.admin_weekly_message_norm if norm is None else _as_int(norm)
    moment = _msk_now(now)
    week_key = _iso_week_key(moment)
    summary = await repo.get_all_admins_norm_summary(db_conn, now=moment)
    sent = 0
    for item in summary:
        messages = _as_int(item.get("messages_count"))
        if messages < norm_value:
            continue
        tg_id = _as_int(item.get("tg_user_id"))
        if tg_id <= 0:
            continue
        admin_id = _as_int(item.get("admin_id"))
        state_key = f"{NORM_NOTIFY_PREFIX}{admin_id}_{week_key}"
        if await repo.get_bot_state(db_conn, state_key):
            continue
        text = (
            f"✅ Норма выполнена ({messages}/{norm_value}). "
            "Можешь завершить смену или продолжить."
        )
        try:
            await bot.send_message(tg_id, text)
        except Exception:
            logger.exception(
                "[NORM] не удалось отправить уведомление admin_id=%s tg_id=%s",
                admin_id,
                tg_id,
            )
            continue
        await repo.set_bot_state(db_conn, state_key, week_key)
        sent += 1
    return sent


async def norm_notification_task(bot: Bot) -> None:
    """Фоновая задача: проверка нормы раз в 5 минут."""
    while True:
        try:
            sent = await check_norm_notifications(bot)
            if sent:
                logger.info("[NORM] отправил уведомления: %s", sent)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[NORM] проверка нормы упала")
        await asyncio.sleep(300)
