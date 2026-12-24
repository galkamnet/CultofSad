"""Награды: логирование, разбор /award и форматирование сообщений.

Модуль не содержит FSM и хендлеров — только примитивы, которые можно
проверить без Telegram: парсинг аргументов, даты, упоминания и тексты.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from utils import _field

MAX_REWARD_NAME_LENGTH = 1000


def _configure_rewards_logger() -> logging.Logger:
    """Дописывает выдачи в logs/rewards.log (без дублей при переимпорте)."""
    log = logging.getLogger("rewards")
    path = Path(__file__).resolve().parent / "logs" / "rewards.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    for handler in log.handlers:
        if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename) == path:
            return log
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    return log


_rewards_logger = _configure_rewards_logger()


def log_reward(
    *,
    issuer_tg_id: int,
    recipient_tg_id: int,
    reward_name: str,
    chat_id: int,
    action: str = "issued",
    detail: str | None = None,
) -> None:
    """Пишет одну строку о выдаче/ошибке в logs/rewards.log."""
    _rewards_logger.info(
        "%s | issuer_tg_id=%s recipient_tg_id=%s reward=%r chat_id=%s%s",
        action,
        issuer_tg_id,
        recipient_tg_id,
        reward_name,
        chat_id,
        f" | {detail}" if detail else "",
    )


def _strip_command(text: str | None, command: str) -> str:
    """Убирает /command или /command@Bot в начале сообщения."""
    raw = (text or "").strip()
    if not raw:
        return ""
    pattern = rf"^/{re.escape(command)}(?:@[A-Za-z0-9_]+)?(?:\s+|$)"
    return re.sub(pattern, "", raw, count=1, flags=re.IGNORECASE)


def parse_award_command(text: str | None) -> tuple[str | None, str]:
    """Возвращает (упоминание/ID, причину).

    Пустая причина — сигнал перейти в FSM: админ указал только получателя.
    """
    raw = _strip_command(text, "award")
    if not raw:
        return None, ""
    parts = raw.split(maxsplit=1)
    token = parts[0].strip()
    reason = parts[1].strip() if len(parts) > 1 else ""
    return token or None, reason


def split_command_args(text: str | None, command: str) -> str:
    """Возвращает аргументы команды без префикса (/command или /command@Bot)."""
    return _strip_command(text, command).strip()


def _clean_username(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text.lstrip("@")


def format_user_mention(
    *,
    username: Any = None,
    tg_user_id: Any = None,
    fallback: Any = None,
) -> str:
    """@username, а если его нет — id:<telegram_id> (всё равно однозначно)."""
    name = _clean_username(username)
    if name:
        return f"@{html.escape(name, quote=True)}"
    try:
        tg_id = int(tg_user_id)
    except (TypeError, ValueError):
        tg_id = None
    if tg_id:
        return f"id:{tg_id}"
    return str(fallback or "пользователь")


def format_admin_mention(
    *,
    username: Any = None,
    display_tag: Any = None,
) -> str:
    """@username админа, иначе #тег (теги хранятся без '#')."""
    name = _clean_username(username)
    if name:
        return f"@{html.escape(name, quote=True)}"
    tag = str(display_tag or "").strip().lstrip("#")
    return f"#{html.escape(tag, quote=True)}" if tag else "админ"


def format_history_recipient_mention(row: Any) -> str:
    return format_user_mention(
        username=_field(row, "recipient_username"),
        tg_user_id=_field(row, "recipient_tg_id"),
    )


def format_history_issuer_mention(row: Any) -> str:
    return format_admin_mention(
        username=_field(row, "issuer_username"),
        display_tag=_field(row, "issuer_tag"),
    )


def format_reward_date(value: Any, *, with_time: bool = False) -> str:
    """DD.MM.YYYY (или DD.MM.YYYY HH:MM) из хранимой строки/даты."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace(" ", "T"))
    except ValueError:
        return text
    return parsed.strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y")


def _clip(value: Any, limit: int = 200) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def reward_card(
    *,
    recipient_username: Any = None,
    recipient_tg_id: Any = None,
    issuer_username: Any = None,
    issuer_display_tag: Any = None,
    reward_name: str,
    issued_at: Any,
) -> str:
    """Карточка награды ровно в формате из ТЗ."""
    recipient = format_user_mention(
        username=recipient_username, tg_user_id=recipient_tg_id
    )
    issuer = format_admin_mention(
        username=issuer_username, display_tag=issuer_display_tag
    )
    safe_name = html.escape(str(reward_name or ""), quote=True)
    return "\n".join(
        [
            "🏆 НАГРАДА ВРУЧЕНА!",
            f"👤 Получатель: {recipient}",
            f'🎖 Награда: "{safe_name}"',
            f"👑 Вручил: {issuer}",
            f"📅 Дата: {format_reward_date(issued_at, with_time=True)}",
        ]
    )


def format_rewards_history(rows: list[Any], *, filtered: bool = False) -> str:
    """Текст /rewards_history: последние 10 или награды одного пользователя."""
    lines = ["📜 ИСТОРИЯ НАГРАД"]
    if filtered:
        lines.append("Показаны награды выбранного пользователя.")
    lines.append("")
    if not rows:
        lines.append(
            "У этого пользователя нет наград." if filtered else "Наград пока не выдано."
        )
        return "\n".join(lines)
    for row in rows:
        lines.append(
            f"{format_history_recipient_mention(row)} получил "
            f'"{html.escape(_clip(_field(row, "reward_name")), quote=True)}" '
            f"от {format_history_issuer_mention(row)} "
            f"({format_reward_date(_field(row, 'issued_at'))})"
        )
    return "\n".join(lines)


def format_earned_rewards_block(count: int, recent: list[Any]) -> str:
    """Блок «Выданные награды» для статистики админа (всё + последние 5)."""
    lines = [f"🏆 Выданные награды: {int(count)}"]
    if not recent:
        lines.append("Пока нет выданных наград.")
        return "\n".join(lines)
    for row in list(recent)[:5]:
        lines.append(
            f"• {format_history_recipient_mention(row)} — "
            f'"{html.escape(_clip(_field(row, "reward_name"), 120), quote=True)}" '
            f"({format_reward_date(_field(row, 'issued_at'))})"
        )
    return "\n".join(lines)