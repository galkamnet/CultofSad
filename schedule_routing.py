"""Времяное распределение тикетов по расписанию администраторов.

Правило:
1. Среди доступных админов категории первым берём того, у кого текущее время
   попадает в его work_schedule (Приоритет 1).
2. Если таких нет — берём админа без расписания (NULL/{}), он считается
   доступным всегда (Приоритет 2).
3. Если нет никого — тикет остаётся unassigned и уходит в общую очередь,
   владельцы получают уведомление.

Расписание хранится в admins.work_schedule как JSON:
    {"mon": [["18:00", "22:00"]], "wed": [["10:00", "14:00"], ["18:00", "22:00"]]}
NULL или {} — расписание не задано (доступен всегда). Пустой список дня
не хранится: день без интервалов отсутствует в объекте, то есть админ
в этот день недоступен.

Часовой пояс — Europe/Moscow (UTC+3, перехода на летнее время нет). Если
tzdata недоступна (Windows по умолчанию), используется фиксированный UTC+3.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from config import OWNER_TIMEZONE, settings
from models import format_display_tag
import repositories as repo
from utils import _field
from ticket_format import ticket_headline

try:  # pragma: no cover - Windows без tzdata падает в фиксированный пояс
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo(OWNER_TIMEZONE)
except Exception:  # noqa: BLE001 - любая проблема с tzdata -> UTC+3
    TZ = timezone(timedelta(hours=3))

logger = logging.getLogger(__name__)

ROUTING_LOG = Path(__file__).resolve().parent / "logs" / "routing.log"
SCHEDULE_LOG = Path(__file__).resolve().parent / "logs" / "schedule.log"

DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_LABELS = {
    "mon": "Пн",
    "tue": "Вт",
    "wed": "Ср",
    "thu": "Чт",
    "fri": "Пт",
    "sat": "Сб",
    "sun": "Вс",
}

MAX_INTERVALS_PER_DAY = 5
DEFAULT_MAX_ACTIVE_TICKETS_PER_ADMIN = 2

_PRIORITY_LABELS = {
    0: "🟢 Обычный",
    1: "🟡 Повышенный",
    2: "🔴 Критический",
}

_INTERVAL_RE = re.compile(
    r"^(\d{1,2})(?::(\d{2}))?\s*[-–—]\s*(\d{1,2})(?::(\d{2}))?$"
)
_SPLIT_RE = re.compile(r"[,;\n]+|\s+(?=\d{1,2}(?::\d{2})?\s*[-–—])")


class ScheduleError(ValueError):
    """Ошибка в расписании или в пользовательском вводе интервалов."""


@dataclass(frozen=True)
class RoutingChoice:
    admin: Any
    reason: str  # "schedule_match" | "no_schedule"
    intervals: list[tuple[time, time]]
    now: datetime  # awareness Europe/Moscow


@dataclass(frozen=True)
class RoutingResult:
    ticket: Any | None
    admin: Any | None
    reason: str


# --- парсинг и формат расписания ----------------------------------------------


def parse_time_value(value: Any) -> time:
    """Парсит 18 / "18" / "18:00" / "18:00:00" / time в time."""
    if isinstance(value, time):
        return value
    if isinstance(value, bool):
        raise ScheduleError(f"Некорректное время: {value!r}")
    if isinstance(value, int):
        hours, minutes = value, 0
    elif isinstance(value, str):
        match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?", value.strip())
        if match is None:
            raise ScheduleError(f"Некорректное время: {value!r}")
        hours = int(match.group(1))
        minutes = int(match.group(2) or 0)
        if match.group(3) is not None and int(match.group(3)) != 0:
            raise ScheduleError(f"Секунды не поддерживаются: {value!r}")
    else:
        raise ScheduleError(f"Некорректное время: {value!r}")
    if not 0 <= hours <= 23 or not 0 <= minutes <= 59:
        raise ScheduleError(f"Время вне диапазона 00:00-23:59: {value!r}")
    return time(hours, minutes)


def parse_interval(start_raw: Any, end_raw: Any) -> tuple[time, time]:
    """Парсит интервал [start, end]; start < end, переход через midnight не поддерживается."""
    start = parse_time_value(start_raw)
    end = parse_time_value(end_raw)
    if start >= end:
        raise ScheduleError(
            f"Начало должно быть раньше конца: {start:%H:%M}-{end:%H:%M}"
        )
    return start, end


def _merge_intervals(
    intervals: list[tuple[time, time]],
) -> list[tuple[time, time]]:
    """Сортирует и сливает пересекающие/смежные интервалы."""
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _coerce_intervals(value: Any) -> list[tuple[time, time]]:
    """Приводит список пар/строк к нормализованным интервалам."""
    if value is None:
        return []
    if isinstance(value, str):
        return parse_intervals_text(value)
    if not isinstance(value, (list, tuple)):
        raise ScheduleError(f"Ожидался список интервалов, получено: {value!r}")
    intervals: list[tuple[time, time]] = []
    for item in value:
        if isinstance(item, str):
            parsed = parse_intervals_text(item)
            if len(parsed) != 1:
                raise ScheduleError(f"Некорректный интервал: {item!r}")
            intervals.append(parsed[0])
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            intervals.append(parse_interval(item[0], item[1]))
        else:
            raise ScheduleError(f"Некорректный интервал: {item!r}")
    return _merge_intervals(intervals)


def parse_intervals_text(text: str) -> list[tuple[time, time]]:
    """Парсит "18:00-22:00, 10:00-14:00" (запятая/точка с запятой/новая строка)."""
    chunks = [chunk.strip() for chunk in _SPLIT_RE.split(str(text or "")) if chunk.strip()]
    if not chunks:
        raise ScheduleError("Не введены интервалы.")
    intervals: list[tuple[time, time]] = []
    for chunk in chunks:
        match = _INTERVAL_RE.fullmatch(chunk)
        if match is None:
            raise ScheduleError(f"Не понял интервал: {chunk}")
        start_raw = (
            f"{match.group(1)}:{match.group(2)}"
            if match.group(2) is not None
            else match.group(1)
        )
        end_raw = (
            f"{match.group(3)}:{match.group(4)}"
            if match.group(4) is not None
            else match.group(3)
        )
        intervals.append(parse_interval(start_raw, end_raw))
    if len(intervals) > MAX_INTERVALS_PER_DAY:
        raise ScheduleError(
            f"Слишком много интервалов: максимум {MAX_INTERVALS_PER_DAY} в день."
        )
    return _merge_intervals(intervals)


def parse_schedule(raw: str | None) -> dict[str, list[tuple[time, time]]] | None:
    """Парсит JSON из БД. None/пусто/{} -> None (доступен всегда).

    Raises ScheduleError при повреждённых данных.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text == "{}":
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ScheduleError(f"Некорректный JSON расписания: {exc}") from exc
    if not isinstance(data, dict):
        raise ScheduleError("Расписание должно быть JSON-объектом.")

    result: dict[str, list[tuple[time, time]]] = {}
    for raw_day, raw_value in data.items():
        day = str(raw_day).strip().casefold()
        if day not in DAY_KEYS:
            raise ScheduleError(f"Неверный день недели: {raw_day!r}")
        if raw_value is None:
            continue
        if not isinstance(raw_value, list):
            raise ScheduleError(f"Интервалы дня {day} должны быть списком.")
        intervals: list[tuple[time, time]] = []
        for item in raw_value:
            if isinstance(item, str):
                parsed = parse_intervals_text(item)
                if len(parsed) != 1:
                    raise ScheduleError(f"Некорректный интервал дня {day}: {item!r}")
                intervals.append(parsed[0])
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                intervals.append(parse_interval(item[0], item[1]))
            else:
                raise ScheduleError(f"Некорректный интервал дня {day}: {item!r}")
        merged = _merge_intervals(intervals)
        if merged:
            result[day] = merged
    return result or None


def format_schedule(
    days: dict[str, list[tuple[time, time]] | list[list[Any]]],
) -> str | None:
    """Сериализует расписание в компактный JSON; None -> NULL в БД."""
    payload: dict[str, list[list[str]]] = {}
    for day in DAY_KEYS:
        intervals = _coerce_intervals(days.get(day))
        if not intervals:
            continue
        payload[day] = [
            [start.strftime("%H:%M"), end.strftime("%H:%M")]
            for start, end in intervals
        ]
    if not payload:
        return None
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def format_schedule_human(
    days: dict[str, list[tuple[time, time]]] | None,
) -> str:
    """Человеческая карта расписания для ответов админу."""
    if not days:
        return "не задано — админ доступен всегда"
    lines: list[str] = []
    for day in DAY_KEYS:
        intervals = days.get(day) or []
        if not intervals:
            continue
        rendered = ", ".join(f"{start:%H:%M}-{end:%H:%M}" for start, end in intervals)
        lines.append(f"{DAY_LABELS[day]}: {rendered}")
    return "\n".join(lines) if lines else "не задано — админ доступен всегда"


def schedule_contains(
    days: dict[str, list[tuple[time, time]]] | None, now: datetime
) -> bool:
    """Попадает ли now (aware MSK) в расписание. None -> всегда True."""
    if days is None:
        return True
    day = DAY_KEYS[now.weekday()]
    intervals = days.get(day) or []
    if not intervals:
        return False
    current = now.time()
    return any(start <= current < end for start, end in intervals)


def current_msk(now: datetime | None = None) -> datetime:
    """Текущий момент в Europe/Moscow. Naive считается московским локальным."""
    if now is None:
        return datetime.now(TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=TZ)
    return now.astimezone(TZ)


def _utc_naive(now: datetime | None = None) -> datetime:
    """Naive UTC — формат dnd_until/БД."""
    return current_msk(now).astimezone(timezone.utc).replace(tzinfo=None)


def _utc_ts(now: datetime | None = None) -> int:
    return int(current_msk(now).astimezone(timezone.utc).timestamp())


# --- логирование ---------------------------------------------------------------


def _append_log(path: Path, line: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        logger.exception("Не удалось записать лог %s", path)


def _log_routing(
    ticket_id: int,
    admin: Any | None,
    reason: str,
    *,
    detail: str = "",
) -> None:
    target = (
        "UNASSIGNED"
        if admin is None
        else format_admin_log_target(admin)
    )
    line = (
        f"{datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')} | "
        f"Ticket #{int(ticket_id)} -> {target} (Reason: {reason})"
    )
    if detail:
        line += f" | {detail}"
    _append_log(ROUTING_LOG, line)


def _log_schedule_event(
    action: str,
    admin: Any,
    *,
    schedule_json: str | None = None,
    note: str = "",
) -> None:
    line = (
        f"{datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')} | "
        f"{action} | admin_id={int(admin['id'])} "
        f"tg_id={int(admin['tg_user_id'])} "
        f"tag={format_admin_log_target(admin)}"
    )
    if schedule_json:
        line += f" | schedule={schedule_json}"
    if note:
        line += f" | {note}"
    _append_log(SCHEDULE_LOG, line)


def _format_intervals(intervals: list[tuple[time, time]]) -> str:
    return "; ".join(f"{start:%H:%M}-{end:%H:%M}" for start, end in intervals)


def format_admin_log_target(admin: Any) -> str:
    """Для логов: @username, если есть, иначе проектный #tag."""
    username = _field(admin, "telegram_username")
    if username:
        return f"@{str(username).lstrip('@')}"
    return format_display_tag(admin["display_tag"])


# --- выбор админа ---------------------------------------------------------------


async def select_ticket_admin(
    conn: Any,
    category_id: int,
    *,
    now: datetime | None = None,
    max_active_per_admin: int = DEFAULT_MAX_ACTIVE_TICKETS_PER_ADMIN,
) -> RoutingChoice | None:
    """Выбирает админа по Приоритету 1 (расписание) и 2 (без расписания).

    Возвращает None, если доступных админов нет (DND, отпуск, мут, лимит
    активных тикетов, все вне своего расписания).
    """
    local_now = current_msk(now)
    utc_now = _utc_naive(now)
    admins = await repo.get_admins_by_category(
        conn, int(category_id), include_universal=True
    )
    if not admins:
        return None

    active_counts = await repo.count_active_tickets_by_admin(conn)
    async with conn.execute(
        "SELECT admin_id FROM rest_registry WHERE return_at > ?",
        (_utc_ts(now),),
    ) as cursor:
        rest_rows = await cursor.fetchall()
    rest_ids = {int(row["admin_id"]) for row in rest_rows}

    schedule_matches: list[tuple[Any, list[tuple[time, time]]]] = []
    always_available: list[tuple[Any, list[tuple[time, time]]]] = []

    for admin in admins:
        admin_id = int(admin["id"])
        if not _field(admin, "is_active", 1) or _field(admin, "is_on_vacation", 0):
            continue
        if repo.is_dnd_admin_row(admin, utc_now):
            continue
        if await repo.is_admin_muted(conn, admin_id):
            continue
        if int(_field(admin, "tg_user_id")) in rest_ids:
            continue
        if active_counts.get(admin_id, 0) >= max_active_per_admin:
            continue

        try:
            schedule = parse_schedule(_field(admin, "work_schedule"))
        except ScheduleError as exc:
            logger.error(
                "Некорректное расписание админа id=%s tag=%s: %s",
                admin_id,
                _field(admin, "display_tag"),
                exc,
            )
            continue

        if schedule is None:
            always_available.append((admin, []))
        elif schedule_contains(schedule, local_now):
            day = DAY_KEYS[local_now.weekday()]
            schedule_matches.append((admin, list(schedule.get(day) or [])))

    pool = schedule_matches or always_available
    if not pool:
        return None
    admin, intervals = pool[0]
    reason = "schedule_match" if schedule_matches else "no_schedule"
    return RoutingChoice(admin=admin, reason=reason, intervals=intervals, now=local_now)


async def assign_ticket_to_admin(
    conn: Any,
    ticket_id: int,
    *,
    now: datetime | None = None,
    max_active_per_admin: int = DEFAULT_MAX_ACTIVE_TICKETS_PER_ADMIN,
) -> tuple[Any | None, str]:
    """Назначает тикет по расписанию. Возвращает (ticket, reason)."""
    ticket = await repo.get_ticket_details(conn, int(ticket_id))
    if ticket is None:
        return None, "not_found"
    if _field(ticket, "assigned_admin_id") is not None:
        return ticket, "already_assigned"

    choice = await select_ticket_admin(
        conn,
        int(ticket["category_id"]),
        now=now,
        max_active_per_admin=max_active_per_admin,
    )
    if choice is None:
        _log_routing(int(ticket_id), None, "fallback", detail="no_available_admin")
        return None, "fallback"

    updated = await repo.assign_ticket(
        conn, int(ticket_id), int(choice.admin["id"])
    )
    if updated is None:
        _log_routing(int(ticket_id), None, "fallback", detail="assign_race")
        return None, "fallback"

    if choice.reason == "schedule_match":
        day = DAY_KEYS[choice.now.weekday()]
        detail = f"{day} {_format_intervals(choice.intervals)}"
    else:
        detail = "no_schedule"
    _log_routing(int(ticket_id), choice.admin, choice.reason, detail=detail)

    fresh = await repo.get_ticket_details(conn, int(ticket_id)) or updated
    admin = await repo.get_admin_by_id(conn, int(updated["assigned_admin_id"]))
    return fresh, choice.reason


async def route_new_ticket(
    conn: Any,
    ticket: Any,
    *,
    now: datetime | None = None,
    max_active_per_admin: int = DEFAULT_MAX_ACTIVE_TICKETS_PER_ADMIN,
) -> RoutingResult:
    """Создаёт/обновляет назначение для нового тикета и пишет лог.

    Используется в обработчике создания тикета: карточка уже опубликована,
    поэтому при успехе её можно обновить кнопками и статусом.
    """
    ticket_id = int(ticket["id"])
    current = await repo.get_ticket_details(conn, ticket_id)
    if current is None:
        return RoutingResult(ticket=None, admin=None, reason="not_found")
    if _field(current, "assigned_admin_id") is not None:
        admin = await repo.get_admin_by_id(
            conn, int(current["assigned_admin_id"])
        )
        return RoutingResult(ticket=current, admin=admin, reason="already_assigned")

    choice = await select_ticket_admin(
        conn,
        int(current["category_id"]),
        now=now,
        max_active_per_admin=max_active_per_admin,
    )
    if choice is None:
        _log_routing(ticket_id, None, "fallback", detail="no_available_admin")
        return RoutingResult(ticket=current, admin=None, reason="fallback")

    updated = await repo.assign_ticket(conn, ticket_id, int(choice.admin["id"]))
    if updated is None:
        _log_routing(ticket_id, None, "fallback", detail="assign_race")
        return RoutingResult(ticket=current, admin=None, reason="fallback")

    if choice.reason == "schedule_match":
        day = DAY_KEYS[choice.now.weekday()]
        detail = f"{day} {_format_intervals(choice.intervals)}"
    else:
        detail = "no_schedule"
    _log_routing(ticket_id, choice.admin, choice.reason, detail=detail)

    fresh = await repo.get_ticket_details(conn, ticket_id) or updated
    admin = await repo.get_admin_by_id(conn, int(updated["assigned_admin_id"]))
    return RoutingResult(ticket=fresh, admin=admin, reason=choice.reason)


# --- уведомления ---------------------------------------------------------------


async def notify_assigned_admin(
    bot: Any,
    admin: Any,
    ticket: Any,
    *,
    reason: str,
) -> bool:
    """ЛС-уведомление админу. Возвращает True, если сообщение доставлено."""
    priority = int(_field(ticket, "priority", 0) or 0)
    lines = [
        f"🆕 {ticket_headline(ticket, html=False)}",
        f"Приоритет: {_PRIORITY_LABELS.get(priority, str(priority))}",
    ]
    if reason == "schedule_match":
        lines.append("")
        lines.append("(выбрано по расписанию)")
    lines.extend(
        [
            "",
            "Карточка — в админ-группе. Ответьте Reply на неё, чтобы начать.",
        ]
    )
    text = "\n".join(lines)
    try:
        await bot.send_message(chat_id=int(_field(admin, "tg_user_id")), text=text)
        return True
    except Exception:
        logger.warning(
            "Не удалось уведомить админа id=%s о тикете %s",
            _field(admin, "id"),
            _field(ticket, "id"),
            exc_info=True,
        )
        return False


async def notify_owners_on_fallback(
    bot: Any,
    conn: Any,
    ticket: Any,
    *,
    category_name: str | None = None,
) -> int:
    """Уведомляет владельцев, если тикет остался в общей очереди."""
    owners = await repo.get_active_panel_owners(conn)
    if not owners:
        for owner_id in settings.owner_ids:
            admin = await repo.get_admin_by_tg_id(conn, int(owner_id))
            if admin is not None:
                owners.append(admin)
    unique: dict[int, Any] = {}
    for owner in owners:
        unique[int(owner["id"])] = owner
    if not unique:
        logger.warning(
            "Тикет %s остался unassigned, но нет ни одного владельца для уведомления",
            _field(ticket, "id"),
        )
        return 0

    priority = int(_field(ticket, "priority", 0) or 0)
    text = (
        f"⚠️ {ticket_headline(ticket, category_name=category_name, html=False)} "
        "остался в общей очереди: "
        "все админы категории сейчас в DND, отпуске, мюте или вне расписания.\n"
        f"Приоритет: {_PRIORITY_LABELS.get(priority, str(priority))}. "
        "Проверьте /set_schedule или назначьте тикет вручную."
    )
    sent = 0
    for owner in unique.values():
        try:
            await bot.send_message(
                chat_id=int(_field(owner, "tg_user_id")), text=text
            )
            sent += 1
        except Exception:
            logger.warning(
                "Не удалось уведомить владельца id=%s о тикете %s",
                _field(owner, "id"),
                _field(ticket, "id"),
                exc_info=True,
            )
    return sent