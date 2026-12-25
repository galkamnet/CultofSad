"""Единый сервис данных дашборда.

Один вызов ``get_dashboard_data`` собирает всё, что нужно любому рендереру:
тикеты (общая нагрузка и личная очередь), реестр отдыхающих, статус DND
и личные заметки владельца. Рендереры только фильтруют данные под роль и
контекст — дублирующих запросов к БД нет.

Таблицы те же, что и раньше: ``tickets``, ``rest_registry``, ``admins``,
``owner_notes``. Новые таблицы не создаются.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import repositories as repo
from config import settings
from database import get_conn


@dataclass(slots=True)
class RestEntry:
    """Запись реестра отдыхающих."""

    id: int
    admin_id: int  # tg_user_id (в rest_registry admin_id — именно tg id)
    admin_name: str
    reason: str
    return_at: int
    notified: int = 0


@dataclass(slots=True)
class DashboardData:
    """Снимок данных для одного вызова дашборда."""

    user_id: int
    role: str | None
    is_owner: bool
    is_admin: bool
    context: str  # "group" | "private"
    display_tag: str = ""
    telegram_username: str | None = None
    dnd_active: bool = False
    dnd_until: str | None = None
    stats: dict[str, int] = field(default_factory=dict)
    my_active_tickets: int = 0
    # Карта internal admin_id -> активные тикеты. Заполняется только владельцу.
    admin_ticket_counts: dict[int, int] | None = None
    # Теги админов, доступных для тикетов (только владелец).
    on_shift_tags: list[str] = field(default_factory=list)
    own_rest: RestEntry | None = None
    # Для владельца — все записи; для админа — только своя (или пусто).
    rest_records: list[RestEntry] = field(default_factory=list)
    # Заметки владельца (только owner). В группе рендерер их не показывает.
    notes: list[dict[str, Any]] = field(default_factory=list)
    notes_total: int = 0
    last_activity: str | None = None


def _field(row: Any, key: str, default: Any = None) -> Any:
    """Безопасно читает поле из dict/aiosqlite.Row/объекта."""
    try:
        if isinstance(row, dict):
            value = row.get(key, default)
        else:
            try:
                value = row[key]
            except (TypeError, KeyError, IndexError):
                value = getattr(row, key, default)
        return default if value is None else value
    except Exception:
        return default


def _is_owner(admin: Any) -> bool:
    if admin is None:
        return False
    tg_id = int(_field(admin, "tg_user_id", 0) or 0)
    if tg_id and tg_id in {int(x) for x in settings.owner_ids}:
        return True
    return str(_field(admin, "role")) == "owner"


def _is_admin(admin: Any) -> bool:
    if admin is None:
        return False
    return str(_field(admin, "role")) in ("admin", "co_owner")


def _rest_entry(row: Any) -> RestEntry:
    return RestEntry(
        id=int(_field(row, "id", 0)),
        admin_id=int(_field(row, "admin_id", 0) or 0),
        admin_name=str(_field(row, "admin_name", "неизвестен")),
        reason=str(_field(row, "reason", "")),
        return_at=int(_field(row, "return_at", 0) or 0),
        notified=int(_field(row, "notified", 0) or 0),
    )


async def get_dashboard_data(user_id: int, context: str) -> DashboardData:
    """Собирает данные дашборда для ``user_id`` в контексте ``group``/``private``.

    Функция ничего не рендерит и не пишет в БД: только читает актуальное
    состояние. Роль определяется по ``admins.role`` и env-bootstrap
    ``OWNER_IDS``; приватные данные (имена/причины отдыха, заметки)
    попадают в объект только для владельца.
    """
    conn = get_conn()
    admin = await repo.get_admin_by_tg_id(conn, int(user_id))
    if admin is None:
        return DashboardData(
            user_id=int(user_id),
            role=None,
            is_owner=False,
            is_admin=False,
            context=context,
        )

    is_owner = _is_owner(admin)
    is_admin = _is_admin(admin)
    admin_internal_id = int(_field(admin, "id", 0) or 0)

    active_admins = await repo.count_active_admins(conn)
    resting = await repo.count_rest_resting(conn)
    dnd = await repo.count_dnd_active(conn)
    open_tickets = await repo.count_open_tickets(conn)
    critical_tickets = await repo.count_critical_open_tickets(conn)
    ticket_counts = await repo.count_active_tickets_by_admin(conn)

    stats = {
        "active_admins": active_admins,
        "resting": resting,
        "dnd": dnd,
        "in_service": max(0, active_admins - resting - dnd),
        "open_tickets": open_tickets,
        "critical_tickets": critical_tickets,
    }

    own_rest_row = await repo.get_rest_by_admin(conn, int(user_id))
    own_rest = _rest_entry(own_rest_row) if own_rest_row is not None else None

    if is_owner:
        rest_rows = await repo.list_dashboard_rest_records(conn, limit=50)
        rest_records = [_rest_entry(row) for row in rest_rows]
        notes_rows = await repo.list_owner_notes(conn, int(user_id), limit=10)
        notes = [dict(row) for row in notes_rows]
        notes_total = await repo.count_owner_notes(conn, int(user_id))
        admin_ticket_counts = dict(ticket_counts)
    else:
        rest_records = [own_rest] if own_rest is not None else []
        notes = []
        notes_total = 0
        admin_ticket_counts = None

    return DashboardData(
        user_id=int(user_id),
        role=str(_field(admin, "role")),
        is_owner=is_owner,
        is_admin=is_admin,
        context=context,
        display_tag=str(_field(admin, "display_tag", "") or ""),
        telegram_username=_field(admin, "telegram_username"),
        dnd_active=bool(_field(admin, "is_dnd_active", 0))
        and bool(_field(admin, "dnd_until")),
        dnd_until=_field(admin, "dnd_until"),
        stats=stats,
        my_active_tickets=int(ticket_counts.get(admin_internal_id, 0)),
        admin_ticket_counts=admin_ticket_counts,
        own_rest=own_rest,
        rest_records=rest_records,
        notes=notes,
        notes_total=notes_total,
        on_shift_tags=await repo.get_available_admin_tags(conn) if is_owner else [],
        last_activity=await repo.last_admin_activity_at(conn),
    )