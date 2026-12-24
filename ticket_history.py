"""Контекстная справка по истории обращений пользователя.

Кнопка «ℹ️ История» в карточке тикета показывает админу:
количество обращений, даты первого/последнего, прошлые темы и выдержку
из последнего закрытого тикета. Данные читаются из SQLite на момент нажатия.
"""

from __future__ import annotations

import html
from datetime import datetime
from typing import Any

import aiosqlite

PREVIOUS_TICKETS_LIMIT = 6
PREVIOUS_TOPICS_LIMIT = 3
QUOTE_MESSAGE_LIMIT = 3
QUOTE_TEXT_LIMIT = 200
QUOTE_TOTAL_LIMIT = 200


def _parse_datetime(value: Any) -> datetime | None:
    """Парсит DATETIME из SQLite (строка или datetime) в naive UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _format_date(value: Any) -> str:
    """Дата в формате ДД.ММ.ГГГГ; пустые/битые значения — «—»."""
    parsed = _parse_datetime(value)
    return parsed.strftime("%d.%m.%Y") if parsed is not None else "—"


def _shorten(text: str, limit: int = QUOTE_TEXT_LIMIT) -> str:
    """Схлопывает переводы строк и обрезает длинное сообщение по лимиту."""
    cleaned = " ".join(str(text).split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(limit - 1, 0)].rstrip() + "…"


def _escape(value: Any) -> str:
    return html.escape(str(value), quote=False)


async def collect_user_history(
    conn: aiosqlite.Connection, user_id: int, current_ticket_id: int
) -> dict[str, Any]:
    """Собирает статистику, прошлые темы и выдержку для одного пользователя.

    Возвращает словарь:
      total — все тикеты пользователя (включая текущий),
      first_at/last_at — границы по created_at,
      topics — не более PREVIOUS_TOPICS_LIMIT последних категорий,
      last_closed — последний закрытый тикет (или None),
      quotes — последние до 3 текстовых сообщений из last_closed в хронологии.
    """
    cursor = await conn.execute(
        "SELECT COUNT(*) AS total, MIN(created_at) AS first_at, MAX(created_at) AS last_at "
        "FROM tickets WHERE user_id = ?",
        (user_id,),
    )
    stats = await cursor.fetchone()
    await cursor.close()

    cursor = await conn.execute(
        """
        SELECT t.id, t.created_at, t.status, c.name AS category_name
        FROM tickets AS t
        JOIN categories AS c ON c.id = t.category_id
        WHERE t.user_id = ? AND t.id <> ?
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ?
        """,
        (user_id, current_ticket_id, PREVIOUS_TICKETS_LIMIT),
    )
    previous = await cursor.fetchall()
    await cursor.close()

    topics: list[str] = []
    for row in previous:
        name = str(row["category_name"] or "").strip()
        if name and name not in topics:
            topics.append(name)
        if len(topics) >= PREVIOUS_TOPICS_LIMIT:
            break

    cursor = await conn.execute(
        """
        SELECT id, public_ref, closed_at
        FROM tickets
        WHERE user_id = ? AND id <> ? AND status = 'closed'
        ORDER BY closed_at DESC, id DESC
        LIMIT 1
        """,
        (user_id, current_ticket_id),
    )
    last_closed = await cursor.fetchone()
    await cursor.close()

    quotes: list[str] = []
    if last_closed is not None:
        cursor = await conn.execute(
            """
            SELECT text
            FROM messages
            WHERE ticket_id = ?
              AND is_deleted = 0
              AND sender_type IN ('user', 'admin')
              AND text IS NOT NULL
              AND TRIM(text) <> ''
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (last_closed["id"], QUOTE_MESSAGE_LIMIT),
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
        # До 3 сообщений, но вся выдержка — не больше QUOTE_TOTAL_LIMIT символов.
        quotes: list[str] = []
        used = 0
        for row in reversed(rows):
            text = _shorten(row["text"], QUOTE_TEXT_LIMIT)
            additional = len(text) + (1 if quotes else 0)
            if used + additional > QUOTE_TOTAL_LIMIT:
                break
            quotes.append(text)
            used += additional

    return {
        "total": int(stats["total"] or 0) if stats is not None else 0,
        "first_at": stats["first_at"] if stats is not None else None,
        "last_at": stats["last_at"] if stats is not None else None,
        "topics": topics,
        "last_closed": last_closed,
        "quotes": quotes,
    }


def format_history_block(history: dict[str, Any]) -> str:
    """Формирует HTML-блок «Контекст пользователя» для карточки тикета."""
    total = int(history.get("total") or 0)
    lines = [
        "🧾 <b>Контекст пользователя</b>",
        "",
        "📌 <b>Статистика</b>",
        f"Всего обращений: {total} (включая текущее)",
        f"Первое обращение: {_format_date(history.get('first_at'))}",
        f"Последнее: {_format_date(history.get('last_at'))}",
    ]

    topics = list(history.get("topics") or [])
    if not topics:
        lines.extend(
            [
                "",
                "💬 <b>Выдержка из прошлого</b>",
                "История пуста, это первое обращение",
            ]
        )
        return "\n".join(lines)

    lines.extend(
        [
            "",
            "🏷 <b>Прошлые темы</b>",
            ", ".join(_escape(topic) for topic in topics),
            "",
            "💬 <b>Выдержка из прошлого</b>",
        ]
    )

    last_closed = history.get("last_closed")
    quotes = [str(quote) for quote in (history.get("quotes") or [])]
    if last_closed is None:
        lines.append("Предыдущих закрытых тикетов пока нет")
        return "\n".join(lines)

    ref = _escape(last_closed["public_ref"])
    closed_at = _format_date(last_closed["closed_at"])
    lines.append(f"Из тикета {ref} (закрыт {closed_at}):")
    if not quotes:
        lines.append("В тикете нет сохранённых текстовых сообщений")
    else:
        lines.extend(f"> {_escape(quote)}" for quote in quotes)
    return "\n".join(lines)