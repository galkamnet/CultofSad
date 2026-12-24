"""Нормализация вложений и отправка content-объектов.

Вынесено из handlers.py, чтобы обычная пересылка и режим обучения
использовали один и тот же формат (text/caption/file_id) и лимиты Telegram.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024


@dataclass(frozen=True)
class MessageContent:
    """Нормализованное содержимое Telegram-сообщения для пересылки и БД."""

    kind: str
    text: str | None = None
    caption: str | None = None
    media_file_id: str | None = None


def extract_message_content(message: Any) -> MessageContent | None:
    """Вынимает из Telegram-сообщения текст/подпись и file_id медиа."""
    photo = getattr(message, "photo", None)
    if photo:
        return MessageContent(
            kind="photo",
            caption=getattr(message, "caption", None),
            media_file_id=photo[-1].file_id,
        )

    video = getattr(message, "video", None)
    if video is not None:
        return MessageContent(
            kind="video",
            caption=getattr(message, "caption", None),
            media_file_id=video.file_id,
        )

    video_note = getattr(message, "video_note", None)
    if video_note is not None:
        return MessageContent(
            kind="video_note",
            caption=getattr(message, "caption", None),
            media_file_id=video_note.file_id,
        )

    animation = getattr(message, "animation", None)
    if animation is not None:
        return MessageContent(
            kind="animation",
            caption=getattr(message, "caption", None),
            media_file_id=animation.file_id,
        )

    voice = getattr(message, "voice", None)
    if voice is not None:
        return MessageContent(
            kind="voice",
            caption=getattr(message, "caption", None),
            media_file_id=voice.file_id,
        )

    sticker = getattr(message, "sticker", None)
    if sticker is not None:
        return MessageContent(
            kind="sticker",
            caption=getattr(message, "caption", None),
            media_file_id=sticker.file_id,
        )

    document = getattr(message, "document", None)
    if document is not None:
        return MessageContent(
            kind="document",
            caption=getattr(message, "caption", None),
            media_file_id=document.file_id,
        )

    text = getattr(message, "text", None)
    if text is not None:
        return MessageContent(kind="text", text=text)

    return None


def with_prefix(prefix: str, text: str | None, limit: int) -> str:
    return (f"{prefix}{text or ''}")[:limit]


async def send_content(
    bot: Any,
    chat_id: int,
    content: MessageContent,
    *,
    prefix: str = "",
) -> Any:
    """Отправляет текст/медиа в указанный чат и возвращает отправленное сообщение."""
    if content.kind == "text":
        return await bot.send_message(
            chat_id=chat_id,
            text=with_prefix(prefix, content.text, TEXT_LIMIT),
        )
    if content.media_file_id is None:
        raise ValueError(f"Для медиа-сообщения отсутствует file_id: {content.kind}")
    caption = with_prefix(prefix, content.caption, CAPTION_LIMIT)
    if content.kind == "photo":
        return await bot.send_photo(chat_id=chat_id, photo=content.media_file_id, caption=caption)
    if content.kind == "video":
        return await bot.send_video(chat_id=chat_id, video=content.media_file_id, caption=caption)
    if content.kind == "video_note":
        if content.caption:
            await bot.send_message(
                chat_id=chat_id,
                text=with_prefix(prefix, content.caption, TEXT_LIMIT),
            )
        return await bot.send_video_note(
            chat_id=chat_id, video_note=content.media_file_id
        )
    if content.kind == "animation":
        return await bot.send_animation(
            chat_id=chat_id, animation=content.media_file_id, caption=caption
        )
    if content.kind == "voice":
        return await bot.send_voice(
            chat_id=chat_id, voice=content.media_file_id, caption=caption
        )
    if content.kind == "sticker":
        if content.caption:
            await bot.send_message(
                chat_id=chat_id,
                text=with_prefix(prefix, content.caption, TEXT_LIMIT),
            )
        return await bot.send_sticker(chat_id=chat_id, sticker=content.media_file_id)
    if content.kind == "document":
        return await bot.send_document(
            chat_id=chat_id, document=content.media_file_id, caption=caption
        )
    raise ValueError(f"Неподдерживаемый тип сообщения: {content.kind}")