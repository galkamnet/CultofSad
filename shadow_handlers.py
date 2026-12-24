"""Shadow Mode: наблюдение за тикетом из личных сообщений.

Владелец/совладельец подключается к тикету и получает историю и все новые
сообщения в ЛС. Пользователь тикета и ведущий администратор об этом не
уведомляются; сообщения наблюдателя в ЛС не попадают в тикет.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram import Bot, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import Message

import repositories as repo
from config import settings
from database import get_conn
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="shadow")

OWNER_ROLES = {"owner", "co_owner"}
SHADOW_TEXT_CHUNK = 3500
TELEGRAM_TEXT_LIMIT = 4096
TELEGRAM_CAPTION_LIMIT = 1024
SHADOW_CHECK_INTERVAL_SECONDS = 5


def _owner_ids() -> set[int]:
    result: set[int] = set()
    for value in getattr(settings, "owner_ids", []) or []:
        try:
            result.add(int(value))
        except (TypeError, ValueError):
            continue
    return result


def _is_private(chat: Any) -> bool:
    chat_type = getattr(chat, "type", None)
    if chat_type == ChatType.PRIVATE:
        return True
    return str(chat_type).lower() in {"private", "chattype.private"}


def _command_arg(message: Message) -> str:
    """Возвращает аргумент команды, игнорируя упоминание бота в имени."""
    parts = (message.text or "").strip().split(maxsplit=1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


def _format_tag(tag: Any) -> str:
    value = str(tag or "").strip().lstrip("#")
    return f"#{value}" if value else ""


async def _is_allowed(conn: Any, tg_user_id: int) -> bool:
    if int(tg_user_id) in _owner_ids():
        return True
    admin = await repo.get_admin_by_tg_id(conn, int(tg_user_id))
    if admin is None:
        return False
    role = str(_field(admin, "role") or "")
    active = bool(_field(admin, "is_active", 1))
    return role in OWNER_ROLES and active


def _denied_text() -> str:
    return "Нет доступа: Shadow Mode доступен только активным владельцам и совладельцам."


def _group_hint_text() -> str:
    return (
        "Shadow Mode работает только в личных сообщениях. "
        "Отправьте /shadow <ref_или_id> боту в ЛС."
    )


def _usage_text() -> str:
    return "Использование: /shadow <ref_или_id>"


def _shadow_title(ticket: Any) -> str:
    public_ref = str(_field(ticket, "public_ref", ""))
    category = (
        _field(ticket, "category_name")
        or _field(ticket, "category_slug")
        or "—"
    )
    status = str(_field(ticket, "status", "open") or "open")
    responsible_tag = _field(ticket, "assigned_admin_tag")
    responsible = _format_tag(responsible_tag) if responsible_tag else "Не назначен"
    return (
        f"👁 Shadow Mode включён для тикета #{public_ref}\n"
        f"Категория: {category} | Статус: {status} | Ответственный: {responsible}\n"
        f"(Вы получаете все новые сообщения в реальном времени. "
        f"Отключить: /unshadow {public_ref})"
    )


def _sender_prefix(row: Any) -> str:
    sender_type = str(_field(row, "sender_type", "") or "")
    if sender_type == "user":
        return "👤 Пользователь:"
    if sender_type == "admin":
        tag = _field(row, "sender_tag_snapshot") or _field(row, "sender_admin_tag")
        formatted = _format_tag(tag)
        return f"🛡 {formatted}:" if formatted else "🛡 #Неизвестный:"
    return "🤖 Система:"


def _message_text(row: Any) -> str:
    prefix = _sender_prefix(row)
    text = _field(row, "text") or _field(row, "caption") or ""
    if not text:
        return f"{prefix} (сообщение)"
    return f"{prefix}\n{text}"


def _split_text(text: str, limit: int) -> list[str]:
    """Делит текст на куски не длиннее limit, предпочитая границы строк."""
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit and current:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    return chunks or [text[:limit]]


def _build_history_blocks(
    messages: list[Any],
) -> list[tuple[str, Any]]:
    """Собирает блоки истории: текстовые куски и сообщения с медиа."""
    blocks: list[tuple[str, Any]] = []
    buffer = ""

    def flush() -> None:
        nonlocal buffer
        if buffer.strip():
            for chunk in _split_text(buffer, SHADOW_TEXT_CHUNK):
                blocks.append(("text", chunk))
        buffer = ""

    for row in messages:
        if _field(row, "media_file_id"):
            flush()
            blocks.append(("media", row))
        else:
            buffer += _message_text(row) + "\n"
    flush()
    if not blocks:
        blocks.append(("text", "История сообщений пуста."))
    return blocks


async def _send_shadow_text(
    bot: Bot, chat_id: int, text: str, prefix: str
) -> None:
    body = text or ""
    if len(prefix) + len(body) <= TELEGRAM_TEXT_LIMIT:
        await bot.send_message(chat_id=chat_id, text=prefix + body)
        return
    chunks = _split_text(body, TELEGRAM_TEXT_LIMIT - len(prefix))
    if not chunks:
        chunks = [""]
    await bot.send_message(chat_id=chat_id, text=prefix + chunks[0])
    for chunk in chunks[1:]:
        await bot.send_message(chat_id=chat_id, text=chunk)


async def _send_shadow_media(bot: Bot, chat_id: int, row: Any) -> Any:
    media_file_id = _field(row, "media_file_id")
    if not media_file_id:
        raise ValueError("У сообщения отсутствует media_file_id")
    prefix = _sender_prefix(row) + "\n"
    content = _field(row, "caption") or _field(row, "text") or ""
    caption = (prefix + content)[:TELEGRAM_CAPTION_LIMIT]
    kind = str(_field(row, "kind", "") or "")

    if kind == "photo":
        return await bot.send_photo(
            chat_id=chat_id, photo=media_file_id, caption=caption
        )
    if kind == "video":
        return await bot.send_video(
            chat_id=chat_id, video=media_file_id, caption=caption
        )
    if kind == "video_note":
        if caption.strip():
            await bot.send_message(chat_id=chat_id, text=caption[:TELEGRAM_TEXT_LIMIT])
        return await bot.send_video_note(
            chat_id=chat_id, video_note=media_file_id
        )
    if kind == "animation":
        return await bot.send_animation(
            chat_id=chat_id, animation=media_file_id, caption=caption
        )
    if kind == "document":
        return await bot.send_document(
            chat_id=chat_id, document=media_file_id, caption=caption
        )
    if kind == "sticker":
        if caption.strip():
            await bot.send_message(chat_id=chat_id, text=caption[:TELEGRAM_TEXT_LIMIT])
        return await bot.send_sticker(chat_id=chat_id, sticker=media_file_id)
    if kind == "voice":
        if caption.strip():
            await bot.send_message(chat_id=chat_id, text=caption[:TELEGRAM_TEXT_LIMIT])
        return await bot.send_voice(chat_id=chat_id, voice=media_file_id)
    # Недокументированный/старый тип — считаем документом, чтобы не потерять файл.
    return await bot.send_document(
        chat_id=chat_id, document=media_file_id, caption=caption
    )


async def send_shadow_history(
    bot: Bot,
    watcher_tg_id: int,
    ticket: Any,
    messages: list[Any],
) -> None:
    """Отправляет наблюдателю историю тикета с заголовком и сохраняет порядок."""
    title = _shadow_title(ticket)
    blocks = _build_history_blocks(messages)
    text_only = all(kind == "text" for kind, _ in blocks)
    total_text = sum(len(str(content)) for kind, content in blocks if kind == "text")
    if (
        text_only
        and total_text <= SHADOW_TEXT_CHUNK
        and len(title) + total_text + 1 <= TELEGRAM_TEXT_LIMIT
    ):
        await bot.send_message(
            chat_id=int(watcher_tg_id),
            text=title + "\n" + "\n".join(str(content) for _, content in blocks),
        )
        return

    await bot.send_message(chat_id=int(watcher_tg_id), text=title)
    for kind, content in blocks:
        if kind == "text":
            await bot.send_message(chat_id=int(watcher_tg_id), text=str(content))
        else:
            await _send_shadow_media(bot, int(watcher_tg_id), content)


async def relay_shadow_message(
    bot: Bot,
    conn: Any,
    ticket: Any,
    content: Any,
    sender_type: str,
    admin_tag: str | None = None,
) -> None:
    """Отправляет новое сообщение всем наблюдателям тикета, изолируя ошибки."""
    ticket_id = int(_field(ticket, "id"))
    public_ref = str(_field(ticket, "public_ref", ""))
    watchers = await repo.list_shadow_watchers(conn, ticket_id)
    if not watchers:
        return

    if sender_type == "user":
        prefix = f"👁 [#{public_ref}] 👤 Пользователь:\n"
    elif sender_type == "admin":
        tag = _format_tag(admin_tag or _field(ticket, "assigned_admin_tag"))
        prefix = f"👁 [#{public_ref}] 🛡 {tag}:\n" if tag else f"👁 [#{public_ref}] 🛡 #Неизвестный:\n"
    else:
        prefix = f"👁 [#{public_ref}] 🤖 Система:\n"

    for watcher in watchers:
        try:
            if str(_field(content, "kind", "") or "") == "text":
                await _send_shadow_text(
                    bot,
                    watcher,
                    str(_field(content, "text") or ""),
                    prefix,
                )
            else:
                await _send_shadow_media(
                    bot,
                    watcher,
                    {
                        "sender_type": sender_type,
                        "media_file_id": _field(content, "media_file_id"),
                        "caption": _field(content, "caption"),
                        "text": _field(content, "text"),
                        "kind": _field(content, "kind"),
                    },
                )
        except TelegramForbiddenError:
            await repo.delete_shadow_watcher(conn, ticket_id, watcher)
            logger.info(
                "Shadow: наблюдатель %s заблокировал бота, подписка удалена ticket=%s",
                watcher,
                ticket_id,
            )
        except Exception:
            logger.warning(
                "Shadow: не удалось отправить сообщение watcher=%s ticket=%s",
                watcher,
                ticket_id,
                exc_info=True,
            )


async def finalize_shadow_closed_ticket(bot: Bot, conn: Any, ticket_id: int) -> int:
    """Уведомляет наблюдателей о закрытии и удаляет успешные подписки."""
    ticket = await repo.get_ticket_details(conn, int(ticket_id))
    if ticket is None or str(_field(ticket, "status")) != "closed":
        return 0
    watchers = await repo.list_shadow_watchers(conn, int(ticket_id))
    if not watchers:
        return 0
    public_ref = str(_field(ticket, "public_ref", ""))
    text = (
        f"👁 [#{public_ref}] Тикет закрыт. "
        f"Наблюдение завершено."
    )
    deleted = 0
    for watcher in watchers:
        try:
            await bot.send_message(chat_id=int(watcher), text=text)
        except TelegramForbiddenError:
            await repo.delete_shadow_watcher(conn, int(ticket_id), watcher)
            deleted += 1
            logger.info(
                "Shadow: наблюдатель %s заблокировал бота, подписка удалена ticket=%s",
                watcher,
                ticket_id,
            )
            continue
        except Exception:
            logger.warning(
                "Shadow: не удалось уведомить о закрытии watcher=%s ticket=%s",
                watcher,
                ticket_id,
                exc_info=True,
            )
            # Тикет уже закрыт: подписка больше не нужна, даже если
            # доставка уведомления временно не удалась.
            if await repo.delete_shadow_watcher(conn, int(ticket_id), watcher):
                deleted += 1
            continue
        if await repo.delete_shadow_watcher(conn, int(ticket_id), watcher):
            deleted += 1
    return deleted


async def run_shadow_cycle(bot: Bot) -> None:
    """Раз в SHADOW_CHECK_INTERVAL_SECONDS догоняет закрытие тикетов и чистит подписки."""
    conn = get_conn()
    closed_rows = await repo.fetch_closed_tickets_with_shadow_watchers(conn, limit=100)
    for row in closed_rows:
        await finalize_shadow_closed_ticket(bot, conn, int(row["id"]))


async def shadow_task(bot: Bot) -> None:
    """Фоновая задача: догоняет закрытие тикетов и очистку подписок."""
    while True:
        try:
            await run_shadow_cycle(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[SHADOW] цикл упал")
        await asyncio.sleep(SHADOW_CHECK_INTERVAL_SECONDS)


async def _ensure_private(message: Message) -> bool:
    if _is_private(message.chat):
        return True
    await message.answer(_group_hint_text())
    return False


@router.message(Command("shadow"))
async def shadow_command(message: Message, bot: Bot) -> None:
    """Включает Shadow Mode и отправляет историю тикета наблюдателю."""
    if message.from_user is None:
        return
    if not await _ensure_private(message):
        return
    conn = get_conn()
    watcher_id = int(message.from_user.id)
    if not await _is_allowed(conn, watcher_id):
        await message.answer(_denied_text())
        return

    arg = _command_arg(message)
    if not arg:
        await message.answer(_usage_text())
        return

    ticket = await repo.resolve_shadow_ticket(conn, arg)
    if ticket is None or str(_field(ticket, "status")) == "closed":
        await message.answer("Тикет не найден или уже закрыт.")
        return

    ticket_id = int(_field(ticket, "id"))
    await repo.add_shadow_watcher(conn, ticket_id, watcher_id)
    messages = await repo.get_shadow_ticket_messages(conn, ticket_id)
    try:
        await send_shadow_history(bot, watcher_id, ticket, messages)
    except Exception:
        logger.exception(
            "SHADOW: не удалось отправить историю ticket=%s watcher=%s",
            ticket_id,
            watcher_id,
        )


@router.message(Command("unshadow"))
async def unshadow_command(message: Message, bot: Bot) -> None:
    """Отключает один тикет или все подписки наблюдателя."""
    if message.from_user is None:
        return
    if not await _ensure_private(message):
        return
    conn = get_conn()
    watcher_id = int(message.from_user.id)
    if not await _is_allowed(conn, watcher_id):
        await message.answer(_denied_text())
        return

    arg = _command_arg(message)
    if not arg or arg.lower() == "all":
        deleted = await repo.delete_all_shadow_watchers_for_watcher(conn, watcher_id)
        await message.answer(f"Отключено наблюдений: {deleted}.")
        return

    ticket = await repo.resolve_shadow_ticket(conn, arg)
    if ticket is None:
        await message.answer("Тикет не найден или уже закрыт.")
        return
    ticket_id = int(_field(ticket, "id"))
    await repo.delete_shadow_watcher(conn, ticket_id, watcher_id)
    public_ref = str(_field(ticket, "public_ref", ""))
    await message.answer(
        f"👁 Shadow Mode для тикета #{public_ref} отключён."
    )