"""Форматирование карточек тикетов для админской группы.

Карточка минимальна и анонимна: только имя (first_name), суть обращения,
статус и возраст тикета. Username и ID тикета в текст не попадают —
public_ref нужен только в callback_data, deep links и логах.
"""

from __future__ import annotations

import html
import html as html_lib
from datetime import datetime, timezone
from typing import Any, Mapping

from utils import _field

CARD_PREVIEW_LIMIT = 60
CARD_NAME_LIMIT = 64  # Telegram: first_name не длиннее 64 символов

CARD_STATUS_MARKERS = {
    "open": "🟢",
    "in_progress": "🔵",
    "waiting_user": "🟡",
    "closed": "⚪",
}

CARD_STATUS_LABELS = {
    "open": "Новый",
    "in_progress": "В работе",
    "waiting_user": "В ожидании",
    "closed": "Закрыт",
}


def _clean_name(
    value: Any,
    limit: int = CARD_NAME_LIMIT,
    *,
    escape_html: bool = True,
) -> str:
    """Схлопывает пробелы, обрезает длинное имя и опционально экранирует для HTML."""
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return html_lib.escape(text, quote=False) if escape_html else text


def ticket_user_name(
    ticket: Mapping[str, Any] | Any,
    *,
    user_name: str | None = None,
    escape_html: bool = True,
) -> str:
    """Возвращает только имя пользователя: first_name, иначе "Аноним".

    Username и last_name намеренно не используются: карточка не должна
    раскрывать никаких данных, кроме имени, которое сам пользователь
    указал в Telegram.
    """
    if user_name and str(user_name).strip():
        return _clean_name(user_name, escape_html=escape_html)

    first = _field(ticket, "user_first_name")
    if first and str(first).strip():
        return _clean_name(first, escape_html=escape_html)

    return "Аноним"


def ticket_card_header(
    ticket: Mapping[str, Any] | Any,
    *,
    user_name: str | None = None,
    html: bool = True,
) -> str:
    """Заголовок карточки: 🆕 Новое обращение | Поддержка (ID не выводляется)."""
    name = ticket_user_name(ticket, user_name=user_name, escape_html=bool(html))
    if html:
        return "🆕 Новое обращение | Поддержка"
    return "🆕 Новое обращение | Поддержка"


def _parse_db_datetime(value: Any) -> datetime | None:
    """Парсит DATETIME из SQLite (строка без tz — это UTC) в aware UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace(" ", "T"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _relative_age(value: Any, *, now: datetime | None = None) -> str:
    """Человеческий возраст записи: "12 мин назад", "3 дн назад", "24.12"."""
    parsed = _parse_db_datetime(value)
    if parsed is None:
        return ""
    current = now or datetime.now(timezone.utc)
    delta = int((current - parsed).total_seconds())
    if delta < 60:
        return "только что"
    if delta < 3600:
        return f"{delta // 60} мин назад"
    if delta < 86400:
        return f"{delta // 3600} ч назад"
    days = delta // 86400
    if days < 7:
        return f"{days} дн назад"
    return parsed.strftime("%d.%m")


def _clip_preview(value: Any, limit: int = CARD_PREVIEW_LIMIT) -> str:
    """Первые limit символов текста сжатием пробелов и HTML-экранированием."""
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return html_lib.escape(text, quote=False)


def ticket_headline(
    ticket: Mapping[str, Any] | Any,
    *,
    user_name: str | None = None,
    category_name: str | None = None,
    html: bool = True,
) -> str:
    """Заголовок уведомления: 👤 Имя | Категория.

    Используется в уведомлениях/эскалациях, не в карточке: там категория
    полезна, но username и ID по-прежнему не выводятся.
    """
    name = ticket_user_name(ticket, user_name=user_name, escape_html=bool(html))
    category = (
        category_name
        or _field(ticket, "category_name")
        or _field(ticket, "category_slug")
        or "—"
    )
    category_text = str(category)
    if html:
        return f"👤 <b>{name}</b> | {html_lib.escape(category_text, quote=False)}"
    return f"👤 {name} | {category_text}"


def ticket_card_text(
    ticket: Mapping[str, Any] | Any,
    *,
    user_name: str | None = None,
    preview: str | None = None,
) -> str:
    """Компактная карточка тикета для админ-группы (HTML).

    🆕 Новое обращение | Поддержка
    👤 Имя: {name}
    📝 Суть: первые 60 символов первого сообщения пользователя
    ⚖️ Статус: маркер • возраст

    public_ref, username, приоритет, ответственный и служебные подсказки
    в текст не попадают — это шум для глаза и лишние персональные данные.
    """
    name = ticket_user_name(ticket, user_name=user_name, escape_html=False)
    lines = [
        "🆕 Новое обращение | Поддержка",
        f"👤 <b>Имя:</b> {name}",
    ]

    summary = _clip_preview(preview)
    if summary:
        lines.append(f"📝 <b>Суть:</b> {summary}")

    status_value = str(_field(ticket, "status") or "open")
    marker = CARD_STATUS_MARKERS.get(status_value, "⚪")
    label = CARD_STATUS_LABELS.get(status_value, status_value)
    age = _relative_age(_field(ticket, "created_at"))
    timing = f" • {age}" if age else ""
    lines.append(f"⚖️ <b>Статус:</b> {marker} {label}{timing}")

    return "\n".join(lines)