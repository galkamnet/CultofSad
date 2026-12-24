"""Форматирование тикетов для админской группы.

Заголовок карточки строится из человеческих данных: имя пользователя и
категория. Технический public_ref (t_xxxxxxxx) в текст карточки не попадает —
он нужен только в callback_data, deep links и логах.
"""

from __future__ import annotations

import html as html_lib
from typing import Any, Mapping, Sequence

from priority import priority_label, priority_emoji
from models import format_display_tag
from utils import _field

STATUS_MARKERS = {
    "open": "🟢",
    "in_progress": "🔵",
    "waiting_user": "🟡",
    "closed": "⚪",
}

STATUS_LABELS = {
    "open": "Открыт",
    "in_progress": "В работе",
    "waiting_user": "Ждёт ответа пользователя",
    "closed": "Закрыт",
}

NAME_LIMIT = 20


def _clean_name(
    value: Any,
    limit: int = NAME_LIMIT,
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
    """Возвращает человеческий ярлык тикета: имя, либо username, либо фолбэк.

    Приоритет: явный user_name -> first_name + last_name -> username ->
    «Пользователь». Имя обрезается до 20 символов с многоточием.
    """
    if user_name and str(user_name).strip():
        return _clean_name(user_name, escape_html=escape_html)

    first = _field(ticket, "user_first_name")
    last = _field(ticket, "user_last_name")
    full_name = " ".join(
        part.strip() for part in (first, last) if part and str(part).strip()
    )
    if full_name:
        return _clean_name(full_name, escape_html=escape_html)

    username = _field(ticket, "user_username")
    if username:
        handle = str(username).lstrip("@").strip()
        if handle:
            return _clean_name(handle, escape_html=escape_html)

    return "Пользователь"


def ticket_headline(
    ticket: Mapping[str, Any] | Any,
    *,
    user_name: str | None = None,
    category_name: str | None = None,
    html: bool = True,
) -> str:
    """Заголовок карточки/уведомления: 👤 Имя | Категория.

    При html=True добавляется <b> вокруг имени и экранируется категория;
    для plain-text сообщений передайте html=False.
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
    category_name: str | None = None,
    access_tags: Sequence[str] | None = None,
    user_name: str | None = None,
) -> str:
    """Полный текст карточки тикета в админ-группе (HTML).

    public_ref намеренно не выводится: он остаётся в callback_data кнопок и
    в БД/логах, но не бросается в глаза админу.
    """
    try:
        priority = int(_field(ticket, "priority", 0) or 0)
    except (TypeError, ValueError):
        priority = 0

    lines = [ticket_headline(ticket, user_name=user_name, category_name=category_name)]

    status_value = str(_field(ticket, "status", "open") or "open")
    marker = STATUS_MARKERS.get(status_value, "⚪")
    label = STATUS_LABELS.get(status_value, status_value)
    lines.append(f"Статус: {marker} {label}")

    if priority != 0:
        lines.append(f"Приоритет: {priority_emoji(priority)} {priority_label(priority)}")

    if access_tags is not None:
        tags = [
            html_lib.escape(format_display_tag(tag), quote=False)
            for tag in access_tags
            if str(tag).strip()
        ]
        lines.append(f"Доступ: {', '.join(tags) if tags else '—'}")

    assigned_tag = _field(ticket, "assigned_admin_tag") or _field(ticket, "assigned_tag")
    if assigned_tag:
        lines.append(
            "Взял в работу: "
            f"{html_lib.escape(format_display_tag(assigned_tag), quote=False)}"
        )

    if status_value != "closed":
        lines.append("Ответьте Reply на это сообщение или на сообщение пользователя ниже.")

    return "\n".join(lines)