"""Режим «Не беспокоить» (/dnd, /dnd_off) и фоновая выдача срока.

DND исключает админа из очередей назначения и созывов: репозиторий фильтрует
таких админов в get_escalation_admins / get_summons_candidates / get_active_panel_owners
и отдаёт off_duty в get_admin_duty_status. Команды доступны только активным
админам (ЛС или админ-группа).

Ограничение архитектуры: тикеты публикуются в админ-группе одним сообщением,
и Telegram не позволяет скрыть его от отдельного участника. DND поэтому
исключает админа из назначения, созывов и упоминаний (включая 🔴), но саму
карточку в общем чате скрыть нельзя — для этого нужны персональные
уведомления в ЛС вместо общих сообщений.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import Message

import repositories as repo
from database import get_conn
from middleware import IsAdminCommandAllowed
from utils import _field

logger = logging.getLogger(__name__)
router = Router(name="dnd")

DND_HINT = "Используй формат: 1h, 30m, 2h"
DND_ON_TEXT = "Режим DND включён до {time}. Ты не будешь получать уведомления"
DND_OFF_TEXT = "Режим DND выключен. Ты снова в строю"
DND_INACTIVE_TEXT = "Режим DND не активен."

DND_CHECK_INTERVAL_SECONDS = 300
_DURATION_RE = re.compile(r"^(\d{1,4})\s*([hm])$", re.IGNORECASE)

_MSK = timezone(timedelta(hours=3))
_LOG_DIR = Path(__file__).resolve().parent / "logs"


def _dnd_logger() -> logging.Logger:
    """Логгер с файлом logs/dnd.log (создаётся лениво, без дублей хендлеров)."""
    log = logging.getLogger("dnd")
    log.setLevel(logging.INFO)
    if not log.handlers:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(_LOG_DIR / "dnd.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.propagate = False
    return log


def _utc_now() -> datetime:
    """Текущий момент в naive UTC (тот же формат, что и dnd_until в БД)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_dnd_duration(raw: str) -> timedelta | None:
    """Разбирает 1h / 30m / 2h (регистр и пробел перед единицей не важны).

    Возвращает None для пустой, нулевой или некорректной длительности.
    """
    match = _DURATION_RE.fullmatch(str(raw or "").strip())
    if match is None:
        return None
    value = int(match.group(1))
    if value <= 0:
        return None
    unit = match.group(2).lower()
    seconds = value * 3600 if unit == "h" else value * 60
    return timedelta(seconds=seconds)


def _format_hhmm(until_utc: datetime) -> str:
    """HH:MM по Москве для UTC-значения (dnd_until хранится в UTC)."""
    local = until_utc.replace(tzinfo=timezone.utc).astimezone(_MSK)
    return local.strftime("%H:%M")


def _log_event(event: str, *, admin_id: int, tg_user_id: int, tag: str, **fields: Any) -> None:
    """Пишет действие в logs/dnd.log; текст/идентификаторы не содержат секретов."""
    parts = [event, f"admin_id={admin_id}", f"tg_id={tg_user_id}", f"tag={tag}"]
    parts.extend(f"{key}={value}" for key, value in fields.items())
    _dnd_logger().info(" ".join(parts))


@router.message(Command("dnd"), IsAdminCommandAllowed())
async def cmd_dnd(message: Message) -> None:
    """Делинкает /dnd <время>: включает DND на срок (1h, 30m, 2h)."""
    if message.from_user is None:
        return
    parts = (message.text or "").split(maxsplit=1)
    raw = parts[1].strip() if len(parts) > 1 else ""
    duration = parse_dnd_duration(raw)
    if duration is None:
        await message.answer(DND_HINT)
        return

    conn = get_conn()
    admin = await repo.get_admin_by_tg_id(conn, message.from_user.id)
    if admin is None or not _field(admin, "is_active", 1):
        await message.answer("⛔ Access denied")
        return

    now = _utc_now()
    until = now + duration
    previous = _field(admin, "dnd_until")
    updated = await repo.set_dnd_mode(conn, int(_field(admin, "id")), until)
    if updated is None:
        await message.answer("Не удалось включить DND. Попробуйте позже.")
        return

    _log_event(
        "DND_ON",
        admin_id=int(_field(updated, "id")),
        tg_user_id=int(_field(updated, "tg_user_id")),
        tag=str(_field(updated, "display_tag")),
        duration=raw,
        until_utc=until.strftime("%Y-%m-%d %H:%M:%S"),
        until_msk=_format_hhmm(until),
        previous_until=previous or "-",
    )
    await message.answer(DND_ON_TEXT.format(time=_format_hhmm(until)))


@router.message(Command("dnd_off"), IsAdminCommandAllowed())
async def cmd_dnd_off(message: Message) -> None:
    """Делинкает /dnd_off: снимает DND досрочно."""
    if message.from_user is None:
        return
    conn = get_conn()
    admin = await repo.get_admin_by_tg_id(conn, message.from_user.id)
    if admin is None or not _field(admin, "is_active", 1):
        await message.answer("⛔ Access denied")
        return
    if not _field(admin, "is_dnd_active", 0):
        await message.answer(DND_INACTIVE_TEXT)
        return

    updated = await repo.clear_dnd_mode(conn, int(_field(admin, "id")))
    if updated is None:
        await message.answer("Не удалось выключить DND. Попробуйте позже.")
        return

    _log_event(
        "DND_OFF",
        admin_id=int(_field(updated, "id")),
        tg_user_id=int(_field(updated, "tg_user_id")),
        tag=str(_field(updated, "display_tag")),
        source="manual",
        previous_until=_field(admin, "dnd_until") or "-",
    )
    await message.answer(DND_OFF_TEXT)


async def run_dnd_expiry_cycle(bot: Bot) -> int:
    """Одна итерация: снимает DND с истёкших админов и пишет им уведомление.

    Возвращает количество админов, чей режим снят. Ошибки отправки логируются,
    но не останавливают обработку остальных админов.
    """
    conn = get_conn()
    expired = await repo.fetch_expired_dnd_admins(conn, _utc_now())
    for admin in expired:
        admin_id = int(_field(admin, "id"))
        updated = await repo.clear_dnd_mode(conn, admin_id)
        if updated is None:
            continue
        _log_event(
            "DND_OFF",
            admin_id=admin_id,
            tg_user_id=int(_field(updated, "tg_user_id")),
            tag=str(_field(updated, "display_tag")),
            source="auto",
            previous_until=_field(admin, "dnd_until") or "-",
        )
        try:
            await bot.send_message(
                chat_id=int(_field(updated, "tg_user_id")),
                text=DND_OFF_TEXT,
            )
        except Exception:
            logger.warning(
                "[DND] не удалось уведомить %s об окончании режима",
                admin_id,
                exc_info=True,
            )
    return len(expired)


async def dnd_expiry_task(bot: Bot) -> None:
    """Фоновая задача: проверка истечения DND каждые 5 минут."""
    while True:
        try:
            await run_dnd_expiry_cycle(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[DND] цикл проверки упал")
        await asyncio.sleep(DND_CHECK_INTERVAL_SECONDS)