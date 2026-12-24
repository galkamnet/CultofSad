"""Единичное объявление всем админам в ЛС: /announce.

Сценарий:
1. owner/co_owner запускает /announce в ЛС или в группе.
2. Бот переходит в AnnouncementFlow.waiting_announce_text и просит текст.
3. Бот рассылает текст в ЛС каждому активному админу (is_active = 1),
   сохраняя форматирование исходного сообщения (жирный, курсив и т.п.).
4. Инициатору приходит отчёт: «✅ Объявление отправлено N админам».

Не создаёт событий в группе и не затрагивает /call и /meeting.
"""

from __future__ import annotations

import html
import logging
from pathlib import Path
from typing import Any

from aiogram import Bot, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

import repositories as repo
from database import get_conn
from models import format_display_tag
from states import AnnouncementFlow
from utils import _field

logger = logging.getLogger("announce")


def _configure_logger() -> logging.Logger:
    """Дописывает события в logs/announce.log (без дублей при переимпорте)."""
    log = logging.getLogger("announce")
    path = Path(__file__).resolve().parent / "logs" / "announce.log"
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

router = Router(name="announce")

MAX_MESSAGE_CHARS = 4096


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


def _mention(admin: Any) -> str:
    """Публичное упоминание админа: @username, иначе его тег #tag."""
    username = _field(admin, "telegram_username")
    if username:
        return f"@{html.escape(str(username), quote=True)}"
    return format_display_tag(_field(admin, "display_tag"))


def _build_header(initiator: Any) -> str:
    return f"📢 <b>ОБЪЯВЛЕНИЕ ОТ {_mention(initiator)}</b>\n\n"


def _split_announcement(header: str, text: str) -> list[str]:
    """Режет объявление на части не длиннее 4096 символов.

    Первая часть содержит заголовок, последующие — только текст. Если текст
    помещается в одно сообщение, возвращается ровно один элемент.
    """
    if len(header) + len(text) <= MAX_MESSAGE_CHARS:
        return [header + text]

    chunks: list[str] = []
    remaining = text
    first = True
    while remaining:
        limit = MAX_MESSAGE_CHARS - (len(header) + 1 if first else 0)
        if limit <= 0:
            # Заголовок сам не помещается в лимит — не должно случаться,
            # но защищаемся от бесконечного цикла.
            raise ValueError("заголовок объявления слишком длинный")
        if len(remaining) <= limit:
            chunks.append((header if first else "") + remaining)
            break
        chunk = remaining[:limit]
        newline = chunk.rfind("\n")
        if newline > limit * 0.6:
            chunk = remaining[: newline + 1]
        chunks.append((header if first else "") + chunk)
        remaining = remaining[len(chunk):]
        first = False
    return chunks or [header + text]


@router.message(Command("announce"))
async def announce_start(message: Message, state: FSMContext) -> None:
    """Шаг 1: запрос текста объявления (ЛС или группа)."""
    if message.from_user is None:
        return
    if message.chat.type not in (
        ChatType.PRIVATE,
        ChatType.GROUP,
        ChatType.SUPERGROUP,
    ):
        await message.answer(
            "Запускайте /announce в личных сообщениях боту или в группе."
        )
        return
    conn = _conn_or_none()
    if conn is None or not await _is_owner(conn, message.from_user.id):
        await message.answer("⛔ Команда доступна только владельцу и со-владельцу.")
        return
    await state.set_state(AnnouncementFlow.waiting_announce_text)
    await state.update_data(announce_initiator=int(message.from_user.id))
    await message.answer(
        "Введите текст объявления для рассылки всем активным админам"
    )


@router.message(Command("cancel"), AnnouncementFlow.waiting_announce_text)
async def announce_cancel(message: Message, state: FSMContext) -> None:
    """Отмена ввода текста объявления."""
    await state.clear()
    await message.answer("Объявление отменено.")


@router.message(AnnouncementFlow.waiting_announce_text)
async def announce_send(message: Message, state: FSMContext, bot: Bot) -> None:
    """Шаг 2: рассылка текста каждому активному админу в ЛС."""
    if message.from_user is None:
        await state.clear()
        return

    data = await state.get_data()
    if data.get("announce_initiator") != int(message.from_user.id):
        await state.clear()
        await message.answer("⛔ Команда доступна только владельцу и со-владельцу.")
        return

    text = (message.text or "").strip()
    if not text:
        await message.answer("Текст не может быть пустым. Введите текст объявления:")
        return

    conn = _conn_or_none()
    if conn is None:
        await state.clear()
        await message.answer("Современная база недоступна. Попробуйте позже.")
        return

    # Право проверяем повторно: инициатор мог быть понижен или деактивирован
    # между /announce и вводом текста.
    if not await _is_owner(conn, message.from_user.id):
        await state.clear()
        await message.answer("⛔ Команда доступна только владельцу и со-владельцу.")
        return

    admins = await repo.get_active_admins(conn)
    if not admins:
        await state.clear()
        await message.answer("Нет активных админов для рассылки.")
        return

    initiator = await repo.get_admin_by_tg_id(conn, int(message.from_user.id))
    if initiator is None:
        await state.clear()
        await message.answer("⛔ Команда доступна только владельцу и со-владельцу.")
        return

    # html_text сохраняет entities (bold/italic/underline/code/pre/link) и
    # экранирует лишние HTML-символы, поэтому получатели видят то же форматирование.
    body = message.html_text or text
    chunks = _split_announcement(_build_header(initiator), body)

    sent = 0
    failed = 0
    for admin in admins:
        delivered = True
        for index, chunk in enumerate(chunks, start=1):
            try:
                await bot.send_message(
                    chat_id=int(_field(admin, "tg_user_id")),
                    text=chunk,
                    parse_mode="HTML",
                )
            except Exception as exc:
                delivered = False
                suffix = f" (часть {index}/{len(chunks)})" if len(chunks) > 1 else ""
                logger.warning(
                    "Не удалось доставить объявление пользователю %s%s: %s",
                    _mention(admin),
                    suffix,
                    exc,
                )
                break
        if delivered:
            sent += 1
        else:
            failed += 1

    await state.clear()
    if sent == 0:
        report = f"⚠️ Объявление не доставлено ни одному админу. Не удалось: {failed}"
    else:
        report = f"✅ Объявление отправлено {sent} админам"
        if failed:
            report += f"\n⚠️ Не удалось доставить: {failed}"
    await message.answer(report)
    logger.info(
        "ANNOUNCE from=%s chat=%s sent=%d failed=%d",
        _mention(initiator),
        int(message.chat.id),
        sent,
        failed,
    )