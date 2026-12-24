"""Режим совещаний: /meeting, кнопка присутствия и завершение.

Сценарий по спецификации:
1. В ЛС инициатор (owner/co_owner) запускает /meeting, бот спрашивает тему и время.
2. В админ-группе публикуется анонс со списком вызванных и кнопками «Я на месте»
   и «Завершить» (вторая защищена проверкой, что нажал инициатор).
3. Нажатие «Я на месте» переносит админа из «Вызваны» в «Присутствуют».
4. По кнопке инициатора (или по истечении времени) собирается полная переписка
   группы за период совещания из meeting_messages и отправляется отсутствующим в ЛС.

Отличие от /call: ростер — все активные админы (is_active = 1), без учёта
DND, отпуска и занятости.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import repositories as repo
from config import settings
from database import get_conn
from models import format_display_tag
from states import MeetingSetup
from utils import _field

logger = logging.getLogger("meeting")

router = Router(name="meeting")

DEFAULT_MEETING_MINUTES = 5
MIN_MEETING_MINUTES = 1
MAX_MEETING_MINUTES = 1440
DEFAULT_MEETING_TOPIC = "Общее обсуждение"
MAX_TOPIC_LENGTH = 200
TRANSCRIPT_CHUNK_CHARS = 3000
MAX_TRANSCRIPT_MESSAGES = 5000

_KIND_LABELS = {
    "photo": "[фото]",
    "video": "[видео]",
    "document": "[документ]",
    "voice": "[голосовое]",
    "sticker": "[стикер]",
    "animation": "[GIF]",
    "video_note": "[видео-сообщение]",
    "text": "",
}

_COMMAND_RE = re.compile(r"^/[A-Za-z0-9_]+(@\w+)?(\s|$)")


def _configure_logger() -> logging.Logger:
    """Пишет события совещаний в logs/meeting.log (без дублей при переимпорте)."""
    log = logging.getLogger("meeting")
    path = Path(__file__).resolve().parent / "logs" / "meeting.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    for handler in log.handlers:
        if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename) == path:
            return log
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    return log


_configure_logger()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _dt_str(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _conn_or_none():
    try:
        return get_conn()
    except RuntimeError:
        return None


async def _is_owner(conn: Any, tg_user_id: int) -> bool:
    admin = await repo.get_admin_by_tg_id(conn, int(tg_user_id))
    return bool(
        admin is not None
        and _field(admin, "is_active", 1)
        and _field(admin, "role") in {"owner", "co_owner"}
    )


def _join_tags(tags: list[str], limit: int = 20) -> str:
    if not tags:
        return "—"
    if len(tags) <= limit:
        return ", ".join(tags)
    return ", ".join(tags[:limit]) + f" и ещё {len(tags) - limit}"


def _tag(row: Any) -> str:
    return format_display_tag(_field(row, "display_tag"))


def _render_meeting(
    meeting: Any,
    attendance: list[Any],
    initiator_tag: str,
    *,
    final: bool = False,
    minutes: int | None = None,
    summary_sent: bool | None = None,
    failed: int = 0,
) -> str:
    """Текст анонса/прогресса или финального отчёта совещания."""
    topic = html.escape(str(_field(meeting, "topic") or DEFAULT_MEETING_TOPIC))
    present = [row for row in attendance if str(_field(row, "status")) == "present"]
    absent = [row for row in attendance if str(_field(row, "status")) != "present"]
    present_tags = [_tag(row) for row in present]
    absent_tags = [_tag(row) for row in absent]

    lines: list[str] = []
    if final:
        lines.append("📢 СОВЕЩАНИЕ ЗАВЕРШЕНО")
        lines.append(f"👤 Инициатор: {html.escape(initiator_tag)}")
        lines.append(f"📝 Тема: {topic}")
        if minutes is not None:
            lines.append(f"⏳ Длительность: {minutes} мин")
        lines.append("")
        lines.append(f"✅ Присутствовали ({len(present)}): {_join_tags(present_tags)}")
        lines.append(f"⏳ Отсутствовали ({len(absent)}): {_join_tags(absent_tags)}")
        if not absent:
            lines.append("Полная переписка отсутствующим не требовалась.")
        elif summary_sent is False:
            lines.append(f"Полная переписка отправлена частично (ошибок: {failed}).")
        else:
            lines.append("Полная переписка отправлена отсутствующим в ЛС: да.")
        return "\n".join(lines)

    lines.append("📢 СОВЕЩАНИЕ НАЧАЛОСЬ")
    lines.append(f"👤 Инициатор: {html.escape(initiator_tag)}")
    lines.append(f"📝 Тема: {topic}")
    ends_at = _parse_dt(_field(meeting, "ends_at"))
    if ends_at is not None:
        lines.append(f"⏳ Ждем участников до: {ends_at.strftime('%d.%m.%Y %H:%M UTC')}")
    lines.append("")
    if not present:
        lines.append(f"👥 Вызваны ({len(absent)}): {_join_tags(absent_tags)}")
    else:
        lines.append(f"✅ Присутствуют ({len(present)}): {_join_tags(present_tags)}")
        lines.append(f"⏳ Ожидают ({len(absent)}): {_join_tags(absent_tags)}")
    lines.append("")
    lines.append("Нажмите «✅ Я на месте», чтобы подтвердить присутствие.")
    lines.append("«🏁 Завершить» доступен только инициатору.")
    return "\n".join(lines)


def meeting_keyboard(meeting_id: int, initiator_tg_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Я на месте / Ознакомлен",
                    callback_data=f"meeting:presence:{int(meeting_id)}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🏁 Завершить",
                    callback_data=(
                        f"meeting:finish:{int(meeting_id)}:{int(initiator_tg_id)}"
                    ),
                )
            ],
        ]
    )


def _render_transcript(rows: list[Any]) -> str:
    """Полный лог совещания в формате «время #тег: текст»."""
    if not rows:
        return "Сообщений за время совещания нет."
    lines: list[str] = []
    for row in rows:
        tag = _field(row, "display_tag")
        sender = format_display_tag(tag) if tag else f"id:{_field(row, 'sender_tg_id')}"
        created = str(_field(row, "created_at") or "")
        time_part = created[11:16] if len(created) >= 16 else created
        raw = _field(row, "text") or _field(row, "caption") or ""
        kind = str(_field(row, "kind") or "text")
        if not str(raw).strip():
            raw = _KIND_LABELS.get(kind, "[медиа]")
        clean = " ".join(str(raw).split())
        lines.append(f"{time_part} {sender}: {clean}")
    return "\n".join(lines)


def _split_text(text: str, limit: int = TRANSCRIPT_CHUNK_CHARS) -> list[str]:
    """Режет текст на части не длиннее limit, стараясь не рвать строки."""
    text = (text or "").strip()
    if not text:
        return [""]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            if current:
                chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [""]


async def _send_transcript(
    bot: Bot,
    chat_id: int,
    *,
    topic: str,
    present_tags: list[str],
    transcript: str,
) -> None:
    header = (
        f"🔔 Вы пропустили совещание: {topic}\n\n"
        f"Присутствовали: {', '.join(present_tags) or '—'}\n\n"
        f"Полная переписка в группе:\n"
    )
    chunks = _split_text(transcript or "Сообщений за время совещания нет.")
    await bot.send_message(chat_id=chat_id, text=header + chunks[0])
    for index, chunk in enumerate(chunks[1:], start=2):
        await bot.send_message(
            chat_id=chat_id,
            text=f"Продолжение переписки (часть {index}):\n{chunk}",
        )


FINALIZE_LOCK = asyncio.Lock()


async def finalize_meeting(
    conn: Any,
    bot: Bot,
    meeting_id: int,
    *,
    now: datetime | None = None,
    reason: str = "button",
) -> dict[str, Any] | None:
    """Завершает совещание: отправляет переписку отсутствующим и обновляет анонс."""
    async with FINALIZE_LOCK:
        current = now or _utcnow()
        meeting = await repo.get_meeting(conn, int(meeting_id))
        if meeting is None or str(_field(meeting, "status")) != "active":
            return None

        attendance = await repo.get_meeting_attendance(conn, int(meeting_id))
        present = [row for row in attendance if str(_field(row, "status")) == "present"]
        absent = [row for row in attendance if str(_field(row, "status")) != "present"]

        started = _parse_dt(_field(meeting, "started_at")) or current
        finished = current
        minutes = max(1, int((finished - started).total_seconds() // 60))
        topic = str(_field(meeting, "topic") or DEFAULT_MEETING_TOPIC)
        present_tags = [_tag(row) for row in present]

        rows = await repo.get_meeting_transcript(
            conn, int(meeting_id), limit=MAX_TRANSCRIPT_MESSAGES
        )
        transcript = _render_transcript(rows)

        failed = 0
        for row in absent:
            try:
                await _send_transcript(
                    bot,
                    int(_field(row, "tg_user_id")),
                    topic=topic,
                    present_tags=present_tags,
                    transcript=transcript,
                )
            except Exception:
                failed += 1
                logger.warning(
                    "[MEETING] не удалось отправить переписку админу %s (meeting=%s)",
                    _field(row, "tg_user_id"),
                    int(meeting_id),
                    exc_info=True,
                )

        completed = await repo.complete_meeting(conn, int(meeting_id), finished)
        if completed is None:
            return None

        initiator = await repo.get_admin_by_id(
            conn, int(_field(meeting, "initiated_by_admin_id"))
        )
        initiator_tag = (
            format_display_tag(_field(initiator, "display_tag")) if initiator else "—"
        )
        final_text = _render_meeting(
            meeting,
            attendance,
            initiator_tag,
            final=True,
            minutes=minutes,
            summary_sent=failed == 0,
            failed=failed,
        )

        message_id = _field(meeting, "message_id")
        chat_id = int(_field(meeting, "chat_id"))
        announcement_updated = False
        if message_id is not None:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=int(message_id),
                    text=final_text,
                    reply_markup=None,
                    parse_mode="HTML",
                )
                announcement_updated = True
            except Exception:
                logger.warning(
                    "[MEETING] не удалось обновить анонс совещания %s",
                    int(meeting_id),
                    exc_info=True,
                )

        _configure_logger().info(
            "MEETING id=%s topic=%r initiator=%s participants=%s present=%s absent=%s "
            "duration_min=%s reason=%s transcript_messages=%s send_errors=%s updated=%s",
            int(meeting_id),
            topic,
            initiator_tag,
            len(attendance),
            len(present),
            len(absent),
            minutes,
            reason,
            len(rows),
            failed,
            announcement_updated,
        )

        return {
            "meeting": meeting,
            "present": present,
            "absent": absent,
            "failed": failed,
            "final_text": final_text,
            "announcement_updated": announcement_updated,
            "transcript": transcript,
        }


async def finalize_due_meetings(
    conn: Any, bot: Bot, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Завершает активные совещания с истёкшим сроком (идемпотентно)."""
    current = now or _utcnow()
    due = await repo.list_due_meetings(conn, current)
    results: list[dict[str, Any]] = []
    for meeting in due:
        try:
            result = await finalize_meeting(
                conn, bot, int(_field(meeting, "id")), now=current, reason="time"
            )
        except Exception:
            logger.exception(
                "[MEETING] ошибка завершения совещания %s", int(_field(meeting, "id"))
            )
            continue
        if result is not None:
            results.append(result)
    return results


async def meeting_worker(bot: Bot, *, interval_seconds: float = 30.0) -> None:
    """Фоновая задача: по истечении срока закрывает просроченные совещания."""
    while True:
        try:
            await finalize_due_meetings(get_conn(), bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[MEETING] итерация worker не удалась")
        await asyncio.sleep(interval_seconds)


async def _answer_callback(
    callback: CallbackQuery, text: str, *, show_alert: bool = False
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("Не удалось подтвердить callback %s", callback.id)


def _part_int(parts: list[str], index: int) -> int | None:
    if index >= len(parts):
        return None
    try:
        return int(parts[index])
    except ValueError:
        return None


async def _start_meeting(
    message: Message, bot: Bot, *, topic: str, minutes: int
) -> None:
    """Создаёт совещание, публикует анонс в группе и шлёт ЛС-уведомления."""
    conn = _conn_or_none()
    if conn is None or message.from_user is None:
        return
    initiator = await repo.get_admin_by_tg_id(conn, message.from_user.id)
    if initiator is None or not _field(initiator, "is_active", 1):
        await message.answer("⛔ Команда доступна только владельцу и со-владельцу.")
        return

    group_id = int(settings.admin_group_id)
    existing = await repo.get_active_meeting(conn, group_id)
    if existing is not None:
        await message.answer(
            "В админ-группе уже идёт совещание. Дождитесь его завершения."
        )
        return

    now = _utcnow()
    meeting = await repo.create_meeting(
        conn,
        chat_id=group_id,
        initiated_by_admin_id=int(_field(initiator, "id")),
        topic=topic[:MAX_TOPIC_LENGTH],
        started_at=now,
        ends_at=now + timedelta(minutes=minutes),
    )
    admins = await repo.get_active_admins(conn)
    if not admins:
        await repo.complete_meeting(conn, int(_field(meeting, "id")), now)
        await message.answer("Нет активных админов для совещания.")
        return

    await repo.insert_meeting_attendees(conn, int(_field(meeting, "id")), admins)
    attendance = await repo.get_meeting_attendance(conn, int(_field(meeting, "id")))
    initiator_tag = format_display_tag(_field(initiator, "display_tag"))
    text = _render_meeting(meeting, attendance, initiator_tag, final=False)

    sent = await bot.send_message(
        chat_id=group_id,
        text=text,
        reply_markup=meeting_keyboard(
            int(_field(meeting, "id")), int(message.from_user.id)
        ),
        parse_mode="HTML",
    )
    await repo.set_meeting_message(conn, int(_field(meeting, "id")), int(sent.message_id))

    notified = 0
    failed = 0
    for admin in admins:
        try:
            await bot.send_message(
                chat_id=int(_field(admin, "tg_user_id")),
                text=f"Началось совещание в группе. Тема: {topic}",
            )
            notified += 1
        except Exception:
            failed += 1
            logger.warning(
                "[MEETING] не удалось отправить уведомление админу %s",
                _field(admin, "tg_user_id"),
                exc_info=True,
            )

    report = (
        f"Совещание созвано.\n👥 Вызваны: {len(admins)}\n"
        f"✅ Уведомления в ЛС доставлены: {notified}"
    )
    if failed:
        report += f"\n⚠️ Не удалось: {failed}"
    await message.answer(report)


@router.message(Command("meeting"))
async def meeting_start(message: Message, state: FSMContext) -> None:
    """Шаг 1: /meeting в ЛС — запрос темы совещания."""
    if message.chat.type != ChatType.PRIVATE:
        await message.answer(
            "Запускайте /meeting в личных сообщениях боту: бот спросит тему и время, "
            "затем объявит совещание в админ-группе."
        )
        return
    if message.from_user is None:
        return
    conn = _conn_or_none()
    if conn is None or not await _is_owner(conn, message.from_user.id):
        await message.answer("⛔ Команда доступна только владельцу и со-владельцу.")
        return
    await state.set_state(MeetingSetup.waiting_topic)
    await state.update_data(meeting_topic=None)
    await message.answer("Введите тему совещания:")


@router.message(Command("cancel"))
async def meeting_cancel(message: Message, state: FSMContext) -> None:
    """Отмена пошагового ввода параметров совещания."""
    await state.clear()
    await message.answer("Создание совещания отменено.")


@router.message(MeetingSetup.waiting_topic)
async def meeting_topic(message: Message, state: FSMContext) -> None:
    """Шаг 2: получение темы и переход к вводу времени."""
    if message.chat.type != ChatType.PRIVATE:
        await state.clear()
        await message.answer("Продолжите ввод в личных сообщениях боту.")
        return
    topic = (message.text or "").strip()
    if not topic:
        await message.answer("Тема не может быть пустой. Введите тему совещания:")
        return
    await state.update_data(meeting_topic=topic[:MAX_TOPIC_LENGTH])
    await state.set_state(MeetingSetup.waiting_time)
    await message.answer(
        "Сколько минут ждем админов? (Напишите число или Enter для 5 минут)"
    )


@router.message(MeetingSetup.waiting_time)
async def meeting_time(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    """Шаг 3: получение длительности и запуск совещания в группе."""
    if message.chat.type != ChatType.PRIVATE:
        await state.clear()
        await message.answer("Продолжите ввод в личных сообщениях боту.")
        return

    raw = (message.text or "").strip()
    if not raw:
        minutes = DEFAULT_MEETING_MINUTES
    else:
        try:
            minutes = int(raw)
        except ValueError:
            await message.answer(
                "Введите число минут от 1 до 1440 (Enter — 5 минут)."
            )
            return
        if not (MIN_MEETING_MINUTES <= minutes <= MAX_MEETING_MINUTES):
            await message.answer(
                "Введите число минут от 1 до 1440 (Enter — 5 минут)."
            )
            return

    data = await state.get_data()
    topic = str(data.get("meeting_topic") or DEFAULT_MEETING_TOPIC)
    await state.clear()
    await _start_meeting(message, bot, topic=topic, minutes=minutes)


@router.callback_query(F.data.startswith("meeting:presence:"))
async def meeting_presence_callback(callback: CallbackQuery, bot: Bot) -> None:
    """Отмечает присутствие админа; повторное нажатие игнорируется."""
    if callback.from_user is None or callback.data is None:
        return
    parts = callback.data.split(":")
    meeting_id = _part_int(parts, 2)
    if meeting_id is None:
        await _answer_callback(callback, "Некорректный ID совещания.", show_alert=True)
        return

    conn = _conn_or_none()
    if conn is None:
        await _answer_callback(callback, "⛔ Access denied", show_alert=True)
        return

    actor = await repo.get_admin_by_tg_id(conn, callback.from_user.id)
    if actor is None or not _field(actor, "is_active", 1):
        await _answer_callback(
            callback, "Эта кнопка доступна только администраторам.", show_alert=True
        )
        return

    meeting = await repo.get_meeting(conn, meeting_id)
    if meeting is None or str(_field(meeting, "status")) != "active":
        await _answer_callback(callback, "Совещание уже завершено.", show_alert=True)
        return

    attendance = await repo.get_meeting_attendance(conn, meeting_id)
    row = next(
        (
            item
            for item in attendance
            if int(_field(item, "admin_id")) == int(_field(actor, "id"))
        ),
        None,
    )
    if row is None:
        await _answer_callback(
            callback, "Вы не в списке участников этого совещания.", show_alert=True
        )
        return
    if str(_field(row, "status")) == "present":
        await _answer_callback(callback, "Вы уже отмечены как присутствующий.")
        return

    updated = await repo.mark_meeting_present(
        conn, meeting_id, int(_field(actor, "id")), _utcnow()
    )
    if updated is None:
        await _answer_callback(callback, "Действие уже обработано.")
        return

    fresh = await repo.get_meeting_attendance(conn, meeting_id)
    initiator = await repo.get_admin_by_id(
        conn, int(_field(meeting, "initiated_by_admin_id"))
    )
    initiator_tag = (
        format_display_tag(_field(initiator, "display_tag")) if initiator else "—"
    )
    text = _render_meeting(meeting, fresh, initiator_tag, final=False)
    initiator_tg_id = int(_field(initiator, "tg_user_id")) if initiator else 0

    chat_id = int(_field(meeting, "chat_id"))
    message_id = _field(meeting, "message_id")
    if callback.message is not None and message_id is not None:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=int(message_id),
                text=text,
                reply_markup=meeting_keyboard(meeting_id, initiator_tg_id),
                parse_mode="HTML",
            )
        except Exception:
            logger.warning(
                "[MEETING] не удалось обновить сообщение совещания %s",
                meeting_id,
                exc_info=True,
            )
    await _answer_callback(callback, "Отмечен: вы присутствуют.")


@router.callback_query(F.data.startswith("meeting:finish:"))
async def meeting_finish_callback(callback: CallbackQuery, bot: Bot) -> None:
    """Завершает совещание только инициатору; отсутствующим получают переписку."""
    if callback.from_user is None or callback.data is None:
        return
    parts = callback.data.split(":")
    meeting_id = _part_int(parts, 2)
    initiator_tg_id = _part_int(parts, 3) if len(parts) > 3 else None
    if meeting_id is None or initiator_tg_id is None:
        await _answer_callback(callback, "Некорректный ID совещания.", show_alert=True)
        return
    if callback.from_user.id != initiator_tg_id:
        await _answer_callback(
            callback,
            "Завершить совещание может только инициатор.",
            show_alert=True,
        )
        return

    conn = _conn_or_none()
    if conn is None:
        await _answer_callback(callback, "⛔ Access denied", show_alert=True)
        return

    meeting = await repo.get_meeting(conn, meeting_id)
    if meeting is None or str(_field(meeting, "status")) != "active":
        await _answer_callback(callback, "Совещание уже завершено.", show_alert=True)
        return
    if callback.message is not None and int(callback.message.chat.id) != int(
        _field(meeting, "chat_id")
    ):
        await _answer_callback(
            callback, "Совещание относится к другому чату.", show_alert=True
        )
        return

    result = await finalize_meeting(
        conn, bot, meeting_id, now=_utcnow(), reason="button"
    )
    if result is None:
        await _answer_callback(callback, "Совещание уже завершено.", show_alert=True)
        return
    await _answer_callback(callback, "Совещание завершено.")


@router.message(Command("meeting_end"))
async def meeting_end_command(message: Message, bot: Bot) -> None:
    """Досрочно завершает совещание в группе (owner/co_owner)."""
    if message.from_user is None:
        return
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.answer("Команда /meeting_end работает только в группе.")
        return
    conn = _conn_or_none()
    if conn is None or not await _is_owner(conn, message.from_user.id):
        await message.answer("⛔ Команда доступна только владельцу и со-владельцу.")
        return

    meeting = await repo.get_active_meeting(conn, int(message.chat.id))
    if meeting is None:
        await message.answer("Активного совещания в этой группе нет.")
        return
    result = await finalize_meeting(
        conn, bot, int(_field(meeting, "id")), now=_utcnow(), reason="manual"
    )
    if result is None:
        await message.answer("Совещание уже завершено.")
    elif result.get("announcement_updated"):
        await message.answer("Совещание завершено. Отчёт обновлён в сообщении выше.")
    else:
        await message.answer(result["final_text"], parse_mode="HTML")


class MeetingActivityMiddleware(BaseMiddleware):
    """Логирует сообщения людей в админ-группе активного совещания.

    Bot API не умеет читать историю чата, поэтому переписка сохраняется в
    meeting_messages в момент получения. Системные и бот-сообщения пропускаются.
    """

    async def __call__(self, handler, event: Any, data: dict[str, Any]) -> Any:
        message = event
        if (
            isinstance(message, Message)
            and message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
            and int(message.chat.id) == int(settings.admin_group_id)
            and message.from_user is not None
            and not message.from_user.is_bot
        ):
            text = (message.text or "").strip()
            if not _COMMAND_RE.match(text):
                try:
                    conn = _conn_or_none()
                    if conn is not None:
                        meeting = await repo.get_active_meeting(
                            conn, int(message.chat.id)
                        )
                        if meeting is not None:
                            created_at = message.date
                            if created_at.tzinfo is not None:
                                created_at = created_at.astimezone(
                                    timezone.utc
                                ).replace(tzinfo=None)
                            await repo.log_meeting_message(
                                conn,
                                meeting_id=int(_field(meeting, "id")),
                                tg_message_id=int(message.message_id),
                                sender_tg_id=int(message.from_user.id),
                                kind=message.content_type or "text",
                                text=message.text,
                                caption=message.caption,
                                created_at=_dt_str(created_at),
                            )
                except Exception:
                    logger.exception(
                        "[MEETING] не удалось залогировать сообщение %s",
                        getattr(message, "message_id", None),
                    )
        return await handler(event, data)