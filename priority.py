"""Приоритеты тикетов и автоматическая эскалация критических обращений.

Модуль отвечает за:
- человекочитаемые метки приоритетов;
- запись изменений в logs/priority.log;
- формулировку пинга и фоновую проверку критических тикетов без назначенного админа.
"""

from __future__ import annotations

import asyncio
import html
import logging
from pathlib import Path
from typing import Any

from aiogram import Bot

import repositories as repo
from config import settings
from database import get_conn

logger = logging.getLogger(__name__)

PRIORITY_LABELS = {
    0: "Обычный",
    1: "Повышенный",
    2: "Критический",
}
PRIORITY_EMOJI = {
    0: "🟢",
    1: "🟡",
    2: "🔴",
}
PRIORITY_CALLBACK = "ticket:priority:{ticket_id}:{priority}"

ESCALATION_INTERVAL_SECONDS = 60
ESCALATION_AFTER_SECONDS = 5 * 60
ESCALATION_REPEAT_SECONDS = 5 * 60
ESCALATION_ADMIN_LIMIT = 30

_LOG_DIR = Path(__file__).resolve().parent / "logs"


def _priority_logger() -> logging.Logger:
    """Логгер с файловым хендлером logs/priority.log (создаётся лениво)."""
    log = logging.getLogger("priority")
    log.setLevel(logging.INFO)
    if not log.handlers:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(_LOG_DIR / "priority.log", encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        )
        log.addHandler(handler)
        log.propagate = False
    return log


def priority_label(priority: int | None) -> str:
    """Метка приоритета для текста/логов."""
    if priority is None:
        return "Обычный"
    try:
        return PRIORITY_LABELS.get(int(priority), "Обычный")
    except (TypeError, ValueError):
        return "Обычный"


def priority_emoji(priority: int | None) -> str:
    """Эмодзи приоритета для текста/кнопок."""
    if priority is None:
        return "🟢"
    try:
        return PRIORITY_EMOJI.get(int(priority), "🟢")
    except (TypeError, ValueError):
        return "🟢"


def format_priority(priority: int | None) -> str:
    """Короткое представление: «🔴 Критический»."""
    return f"{priority_emoji(priority)} {priority_label(priority)}"


def priority_callback_data(ticket_id: int, priority: int) -> str:
    """Callback-data кнопки изменения приоритета."""
    return PRIORITY_CALLBACK.format(
        ticket_id=int(ticket_id),
        priority=int(priority),
    )


def log_priority_change(
    *,
    ticket_id: int,
    public_ref: str,
    admin_id: int,
    admin_tag: str,
    old_priority: int,
    new_priority: int,
) -> None:
    """Пишет изменение приоритета в logs/priority.log."""
    _priority_logger().info(
        "PRIORITY_CHANGE ticket_id=%s public_ref=%s admin_id=%s admin_tag=%s "
        "old=%s(%s) new=%s(%s)",
        int(ticket_id),
        public_ref,
        int(admin_id),
        admin_tag,
        int(old_priority),
        priority_label(old_priority),
        int(new_priority),
        priority_label(new_priority),
    )


def format_mention(admin: Any) -> str:
    """HTML-mentioned администратор для parse_mode=HTML."""
    tg_id = int(admin["tg_user_id"])
    tag = html.escape(str(admin["display_tag"]), quote=False)
    return f'<a href="tg://user?id={tg_id}">{tag}</a>'


def build_escalation_message(ticket: Any, mentions: list[str]) -> str:
    """Текст пинга в админ-группе."""
    # Локальный импорт: ticket_format зависит от priority, цикла при top-level нет.
    from ticket_format import ticket_headline

    headline = ticket_headline(ticket, html=False)
    lines = [
        "⚠️ ВНИМАНИЕ! Критический тикет "
        f"{headline} висит без ответа уже 5 минут!"
    ]
    if mentions:
        lines.append(" ".join(mentions))
    return "\n".join(lines)


async def run_priority_escalation_cycle(bot: Bot) -> dict[str, int]:
    """Один цикл проверки: пингует просроченные критические тикеты.

    Возвращает счётчики checked/sent/failed. Ошибки отдельных тикетов не
    останавливают обработку остальных.
    """
    conn = get_conn()
    candidates = await repo.get_priority_escalation_candidates(
        conn,
        older_than_seconds=ESCALATION_AFTER_SECONDS,
        repeat_after_seconds=ESCALATION_REPEAT_SECONDS,
        limit=50,
    )
    if not candidates:
        return {"checked": 0, "sent": 0, "failed": 0}

    admins = await repo.get_escalation_admins(
        conn, limit=ESCALATION_ADMIN_LIMIT
    )
    mentions = [format_mention(admin) for admin in admins]
    if not mentions:
        logger.warning(
            "[PRIORITY] нет доступных админов (DND/отдых/мут) — пинг по %s критическому тикету не отправлен",
            len(candidates),
        )
        return {"checked": len(candidates), "sent": 0, "failed": 0}

    sent = 0
    failed = 0
    for ticket in candidates:
        ticket_id = int(ticket["id"])
        text = build_escalation_message(ticket, mentions)
        try:
            if mentions:
                await bot.send_message(
                    settings.admin_group_id,
                    text,
                    parse_mode="HTML",
                )
            else:
                await bot.send_message(settings.admin_group_id, text)
        except Exception:
            logger.exception(
                "[PRIORITY] не удалось отправить пинг ticket=%s", ticket_id
            )
            failed += 1
            continue

        await repo.record_priority_ping(conn, ticket_id)
        sent += 1
        _priority_logger().info(
            "PRIORITY_PING ticket_id=%s public_ref=%s ping_count=%s admins=%s",
            ticket_id,
            str(ticket["public_ref"]),
            int(ticket["ping_count"] or 0) + 1,
            len(mentions),
        )

    return {"checked": len(candidates), "sent": sent, "failed": failed}


async def priority_escalation_task(bot: Bot) -> None:
    """Фоновая задача: проверка критических тикетов раз в минуту."""
    while True:
        try:
            stats = await run_priority_escalation_cycle(bot)
            if stats["sent"] or stats["failed"]:
                logger.info(
                    "[PRIORITY] checked=%s sent=%s failed=%s",
                    stats["checked"],
                    stats["sent"],
                    stats["failed"],
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[PRIORITY] цикл эскалации упал")
        await asyncio.sleep(ESCALATION_INTERVAL_SECONDS)