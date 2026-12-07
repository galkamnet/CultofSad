"""Массовые рассылки владельцем: FSM, запуск кампании и фоновый воркер доставки."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaAnimation, InputMediaAudio, InputMediaDocument, InputMediaPhoto, InputMediaVideo, InputRichMessage, Message, MessageEntity, RichMessage

import repositories as repo
from chart_style import generate_broadcast_stats_chart
from config import settings
from database import get_conn
from media_group_buffer import MediaGroupBuffer
from owner_handlers import IsOwnerFilter, _panel_admin, _require_panel_message
from premium_emoji import remap_entity_dicts, remap_rich_block_ids
from states import BroadcastStates
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="broadcast")

BROADCAST_SEND_DELAY_SECONDS = 0.5
MEDIA_UNAVAILABLE_PLACEHOLDER = "[Медиа недоступно]"
_PROGRESS_NOTIFY_INTERVAL_SECONDS = 12.0
_NETWORK_MAX_ATTEMPTS = 3


def _env_positive_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


BROADCAST_GLOBAL_RATE_PER_SEC = _env_positive_float("BROADCAST_GLOBAL_RATE_PER_SEC", 20.0)
BROADCAST_PER_CHAT_RATE_PER_SEC = _env_positive_float("BROADCAST_PER_CHAT_RATE_PER_SEC", 1.0)


class _BroadcastRateLimiter:
    """Global + per-chat throttle: минимальный интервал между отправками."""

    def __init__(self, global_per_sec: float, per_chat_per_sec: float) -> None:
        self._global_interval = 1.0 / global_per_sec if global_per_sec > 0 else 0.0
        self._per_chat_interval = 1.0 / per_chat_per_sec if per_chat_per_sec > 0 else 0.0
        self._last_global = 0.0
        self._last_by_chat: dict[int, float] = {}

    async def acquire(self, chat_id: int) -> None:
        while True:
            now = time.monotonic()
            wake_at = self._last_global + self._global_interval
            chat_last = self._last_by_chat.get(int(chat_id))
            if chat_last is not None:
                wake_at = max(wake_at, chat_last + self._per_chat_interval)
            delay = wake_at - now
            if delay <= 0:
                break
            await asyncio.sleep(delay)
        stamp = time.monotonic()
        self._last_global = stamp
        self._last_by_chat[int(chat_id)] = stamp

# Сильные ссылки на фоновые кампании: без этого asyncio.create_task может быть
# собран GC посреди рассылки и кампания потеряется молча.
_background_tasks: set[asyncio.Task] = set()


def _button(text: str, callback_data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def _audience_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _button("✅ Да, начать", "broadcast:confirm_audience"),
                _button("❌ Отмена", "broadcast:cancel"),
            ]
        ]
    )


def _preview_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button("🚀 Запустить рассылку", "broadcast:launch")],
            [_button("✏️ Изменить контент", "broadcast:change_content")],
            [_button("❌ Отмена", "broadcast:cancel")],
        ]
    )


def _owner_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[_button("⬅️ В главное меню", "owner:menu")]]
    )


def _history_keyboard(campaigns: Any) -> InlineKeyboardMarkup:
    builder_rows: list[list[InlineKeyboardButton]] = []
    for campaign in campaigns or []:
        # Кнопка графика — только для завершённых кампаний с готовым PNG (ТЗ, часть 5).
        if _field(campaign, "status") != "completed" or not _field(campaign, "stats_image_file_id"):
            continue
        campaign_id = _field(campaign, "id")
        label = f"📊 График #{campaign_id}"
        builder_rows.append([_button(label, f"broadcast:stats:{campaign_id}")])
    builder_rows.append([_button("⬅️ В главное меню", "owner:menu")])
    return InlineKeyboardMarkup(inline_keyboard=builder_rows)


def _composing_text() -> str:
    return (
        "Теперь можете отправить любые объекты (текст, фото, стикеры, документы).\n"
        "Пересланное сообщение подойдёт из любого источника — ЛС, группы или канала: "
        "бот извлечёт его содержимое и отправит от своего имени.\n\n"
        "/silent — включить/выключить режим без звука\n"
        "/cancel — выйти из режима рассылки"
    )


def _entities_as_dicts(entities: Any) -> list[dict[str, Any]]:
    """Сериализует entities/caption_entities в JSON-совместимые словари (Premium emoji)."""
    if not entities:
        return []
    return [entity.model_dump() for entity in entities]


def is_forwarded(message: Any) -> bool:
    """True, если сообщение переслано из любого источника (ЛС, группа, канал)."""
    return bool(
        getattr(message, "forward_origin", None)
        or getattr(message, "forward_from", None)
        or getattr(message, "forward_from_chat", None)
    )


def _message_content_summary(message: Any) -> str:
    """Краткая диагностика пустого сообщения: origin и какие контент-поля заполнены."""
    origin = getattr(message, "forward_origin", None)
    origin_type = str(getattr(origin, "type", None) or "none")
    present = [
        field
        for field in (
            "text", "photo", "video", "animation", "document", "audio", "voice",
            "video_note", "sticker", "paid_media", "live_photo", "rich_message", "caption",
        )
        if getattr(message, field, None)
    ]
    return f"origin={origin_type}; заполнено: {', '.join(present) if present else 'ничего'}"


def _forward_copy_source(message: Any) -> tuple[int, int] | None:
    """(chat_id, message_id) источника для copy_message-фолбэка, если доступен.

    Только у MessageOriginChannel есть chat + message_id оригинала. Для ЛС/групп
    origin не даёт message_id — скопировать оригинал нельзя, но там контент и так
    приходит в самом сообщении (прямое извлечение, см. extract_broadcast_payload).
    """
    origin = getattr(message, "forward_origin", None)
    if origin is None or getattr(origin, "type", None) != "channel":
        return None
    chat = getattr(origin, "chat", None)
    source_message_id = getattr(origin, "message_id", None)
    if chat is None or source_message_id is None:
        return None
    return int(chat.id), int(source_message_id)


def _utf16_fragment(text: str, offset: int, length: int) -> str:
    """Фрагмент по UTF-16 offset/length (Python-срез по code points тут неверен)."""
    try:
        encoded = text.encode("utf-16-le")
        return encoded[int(offset) * 2 : (int(offset) + int(length)) * 2].decode("utf-16-le")
    except Exception:
        return ""


def diagnose_custom_emoji(text: str, entities: Any) -> list[dict[str, Any]]:
    """Диагностика каждого custom_emoji: фрагмент обязан быть ровно fallback-эмодзи."""
    rows: list[dict[str, Any]] = []
    for entity in entities or []:
        if not isinstance(entity, dict) or entity.get("type") != "custom_emoji":
            continue
        offset = int(entity.get("offset") or 0)
        length = int(entity.get("length") or 0)
        fragment = _utf16_fragment(text, offset, length)
        fragment_utf16_length = len(fragment.encode("utf-16-le")) // 2 if fragment else 0
        rows.append(
            {
                "custom_emoji_id": str(entity.get("custom_emoji_id") or ""),
                "offset": offset,
                "length": length,
                "fragment": fragment,
                "fragment_utf16_length": fragment_utf16_length,
                "is_single_unit": bool(fragment)
                and fragment == fragment.strip()
                and fragment_utf16_length == length
                and not any(character.isspace() for character in fragment),
            }
        )
    return rows


def _entities_debug_enabled() -> bool:
    return os.getenv("BROADCAST_DEBUG_ENTITIES", "").strip().lower() in ("1", "true", "yes")


def _log_custom_emoji_debug(text: str, entities: Any, stage: str) -> None:
    """Временный diagnostic-лог (BROADCAST_DEBUG_ENTITIES=1); без tg_user_id."""
    if not _entities_debug_enabled():
        return
    for row in diagnose_custom_emoji(text, entities):
        logger.warning(
            "CUSTOM_EMOJI_DEBUG stage=%s id=%s offset=%s length=%s fragment=%r "
            "fragment_utf16_length=%s single_unit=%s text=%r",
            stage,
            row["custom_emoji_id"],
            row["offset"],
            row["length"],
            row["fragment"],
            row["fragment_utf16_length"],
            row["is_single_unit"],
            text,
        )


def _log_payload_custom_emoji(payload: dict[str, Any], stage: str) -> None:
    """Диагностика обеих пар payload: (text, entities) и (caption, caption_entities)."""
    _log_custom_emoji_debug(
        str(payload.get("text") or payload.get("content") or ""),
        payload.get("entities") or [],
        stage,
    )
    _log_custom_emoji_debug(
        str(payload.get("caption") or ""),
        payload.get("caption_entities") or [],
        stage,
    )


def _rich_segments(node: Any) -> list[tuple[str, dict[str, Any] | None]]:
    """Сегменты (текст, шаблон entity) из RichText-узла любого уровня вложенности."""
    if node is None:
        return []
    if isinstance(node, str):
        return [(node, None)]
    if isinstance(node, (list, tuple)):
        segments: list[tuple[str, dict[str, Any] | None]] = []
        for item in node:
            segments.extend(_rich_segments(item))
        return segments
    if getattr(node, "type", None) == "custom_emoji" or hasattr(node, "custom_emoji_id"):
        alt = str(getattr(node, "alternative_text", None) or "")
        if not alt:
            # Без альтернативного символа сегмент нельзя просто выбросить:
            # позиция эмодзи в тексте потеряется. Ставим нейтральный плейсхолдер,
            # связка offset/length при этом остаётся корректной.
            alt = "❔"
        return [(alt, {"type": "custom_emoji", "custom_emoji_id": str(node.custom_emoji_id)})]
    text = getattr(node, "text", None)
    if isinstance(text, (str, list, tuple)):
        return _rich_segments(text)
    username = getattr(node, "username", None)
    if username:
        return [(f"@{username}", {"type": "mention"})]
    if getattr(node, "type", None) == "text_link" or hasattr(node, "url"):
        url_text = str(getattr(node, "text", None) or getattr(node, "url", None) or "")
        if url_text:
            return [(url_text, {"type": "text_link", "url": str(getattr(node, "url", ""))})]
    return []


def _rich_media_from_blocks(blocks: Any) -> dict[str, Any] | None:
    """Первое медиа из rich-блоков (на случай медиа-поста без текста)."""
    for block in blocks or []:
        block_type = str(getattr(block, "type", None) or "")
        if block_type == "photo":
            photo = getattr(block, "photo", None) or []
            if photo:
                return {"type": "media", "media_type": "photo", "file_id": photo[-1].file_id, "caption": None}
        elif block_type in {"video", "animation", "audio", "document", "voice_note"}:
            media_obj = getattr(block, block_type, None)
            media_type = "video_note" if block_type == "voice_note" else block_type
            if media_obj is not None and getattr(media_obj, "file_id", None):
                return {"type": "media", "media_type": media_type, "file_id": media_obj.file_id, "caption": None}
        nested = getattr(block, "blocks", None)
        if nested:
            found = _rich_media_from_blocks(nested)
            if found:
                return found
        items = getattr(block, "items", None)
        for item in items or []:
            found = _rich_media_from_blocks(getattr(item, "blocks", None))
            if found:
                return found
    return None


def _flatten_rich_message(rich_message: Any) -> tuple[str, list[dict[str, Any]]]:
    """Плоский текст rich-поста + entities (custom emoji и т.п.) с UTF-16-смещениями."""
    segments: list[tuple[str, dict[str, Any] | None]] = []

    def add_separator(sep: str) -> None:
        if segments:
            segments.append((sep, None))

    def walk_block(block: Any) -> None:
        block_type = str(getattr(block, "type", None) or "")
        text = getattr(block, "text", None)
        if isinstance(text, (str, list, tuple)):
            segments.extend(_rich_segments(text))
            return
        items = getattr(block, "items", None)
        if items is not None:
            for index, item in enumerate(items):
                if index:
                    add_separator("\n")
                label = str(getattr(item, "label", None) or "")
                if label:
                    segments.append((label + " ", None))
                for nested in getattr(item, "blocks", None) or []:
                    walk_block(nested)
            return
        cells = getattr(block, "cells", None)
        if cells is not None:
            for row in cells or []:
                segments.extend(_rich_segments(getattr(row, "text", None)))
                segments.append(("\n", None))
            return
        nested_blocks = getattr(block, "blocks", None)
        if nested_blocks is not None:
            for index, nested in enumerate(nested_blocks):
                if index:
                    add_separator("\n\n")
                walk_block(nested)
            return
        caption = getattr(block, "caption", None)
        if caption is not None:
            segments.extend(_rich_segments(getattr(caption, "text", None)))

    blocks = getattr(rich_message, "blocks", None) or []
    for index, block in enumerate(blocks):
        if index:
            add_separator("\n\n")
        walk_block(block)

    # Обрезаем только сегменты-разделители по краям ДО расчёта offset:
    # прежний .strip("\n") после склейки сдвигаровал все entities за
    # срезанным переводом строки (text<->entities рассинхрон).
    while segments and segments[0][1] is None and segments[0][0] and set(segments[0][0]) <= {"\n"}:
        segments.pop(0)
    while (
        segments
        and segments[-1][1] is None
        and segments[-1][0]
        and set(segments[-1][0]) <= {"\n"}
    ):
        segments.pop()

    text_parts: list[str] = []
    entities: list[dict[str, Any]] = []
    offset = 0
    for segment_text, template in segments:
        if template is not None and segment_text:
            entity = dict(template)
            entity["offset"] = offset
            entity["length"] = len(segment_text.encode("utf-16-le")) // 2
            entities.append(entity)
        text_parts.append(segment_text)
        offset += len(segment_text.encode("utf-16-le")) // 2
    return "".join(text_parts), entities


_RICH_MEDIA_BLOCK_TYPES = ("photo", "video", "animation", "audio", "document", "voice_note")


def _convert_rich_block(block: Any) -> Any:
    """RichBlock-словарь -> InputRichBlock-словарь (медиа: список PhotoSize -> media file_id)."""
    if not isinstance(block, dict):
        return block
    converted = dict(block)
    block_type = str(block.get("type") or "")
    if block_type in _RICH_MEDIA_BLOCK_TYPES:
        raw_media = block.get(block_type)
        file_id = None
        if isinstance(raw_media, list):
            for item in reversed(raw_media):
                if isinstance(item, dict) and item.get("file_id"):
                    file_id = item["file_id"]
                    break
        elif isinstance(raw_media, dict):
            file_id = raw_media.get("file_id")
        if file_id:
            converted[block_type] = {"type": block_type, "media": file_id}
    nested_blocks = converted.get("blocks")
    if isinstance(nested_blocks, list):
        converted["blocks"] = [_convert_rich_block(item) for item in nested_blocks]
    items = converted.get("items")
    if isinstance(items, list):
        converted_items: list[Any] = []
        for item in items:
            if isinstance(item, dict):
                item = dict(item)
                if isinstance(item.get("blocks"), list):
                    item["blocks"] = [_convert_rich_block(nested) for nested in item["blocks"]]
            converted_items.append(item)
        converted["items"] = converted_items
    return converted


def _rich_blocks_to_input(blocks: Any) -> InputRichMessage:
    """Входной rich для send_rich_message из блоков полученного RichMessage (JSON-дамп)."""
    converted = [_convert_rich_block(block) for block in blocks or []]
    return InputRichMessage.model_validate({"blocks": converted})


def extract_broadcast_payload(message: Any) -> dict[str, Any] | None:
    """Строит JSON-payload рассылки, сохраняя entities (в т.ч. custom emoji) и file_id медиа.

    Пересланные сообщения любого источника (ЛС/группа/канал) обрабатываются как
    обычный контент: достаём текст/entities или file_id медиа напрямую, подпись
    «Forwarded from …» не сохраняется — получатель видит сообщение от имени бота.
    """

    sticker = getattr(message, "sticker", None)
    if sticker is not None:
        return {"type": "media", "media_type": "sticker", "file_id": sticker.file_id, "caption": None}

    photo = getattr(message, "photo", None)
    if photo:
        return {
            "type": "media",
            "media_type": "photo",
            "file_id": photo[-1].file_id,
            "caption": getattr(message, "caption", None),
            "caption_entities": _entities_as_dicts(getattr(message, "caption_entities", None)),
        }

    animation = getattr(message, "animation", None)
    if animation is not None:
        return {
            "type": "media",
            "media_type": "animation",
            "file_id": animation.file_id,
            "caption": getattr(message, "caption", None),
            "caption_entities": _entities_as_dicts(getattr(message, "caption_entities", None)),
        }

    video = getattr(message, "video", None)
    if video is not None:
        return {
            "type": "media",
            "media_type": "video",
            "file_id": video.file_id,
            "caption": getattr(message, "caption", None),
            "caption_entities": _entities_as_dicts(getattr(message, "caption_entities", None)),
        }

    document = getattr(message, "document", None)
    if document is not None:
        return {
            "type": "media",
            "media_type": "document",
            "file_id": document.file_id,
            "caption": getattr(message, "caption", None),
            "caption_entities": _entities_as_dicts(getattr(message, "caption_entities", None)),
        }

    audio = getattr(message, "audio", None)
    if audio is not None:
        return {
            "type": "media",
            "media_type": "audio",
            "file_id": audio.file_id,
            "caption": getattr(message, "caption", None),
            "caption_entities": _entities_as_dicts(getattr(message, "caption_entities", None)),
        }

    voice = getattr(message, "voice", None)
    if voice is not None:
        return {
            "type": "media",
            "media_type": "voice",
            "file_id": voice.file_id,
            "caption": getattr(message, "caption", None),
            "caption_entities": _entities_as_dicts(getattr(message, "caption_entities", None)),
        }

    video_note = getattr(message, "video_note", None)
    if video_note is not None:
        return {
            "type": "media",
            "media_type": "video_note",
            "file_id": video_note.file_id,
            "caption": None,
        }

    paid_media = getattr(message, "paid_media", None)
    if paid_media is not None:
        for item in getattr(paid_media, "paid_media", None) or []:
            item_type = str(getattr(item, "type", None) or "")
            if item_type == "photo":
                photos = getattr(item, "photo", None) or []
                if photos:
                    return {
                        "type": "media",
                        "media_type": "photo",
                        "file_id": photos[-1].file_id,
                        "caption": getattr(message, "caption", None),
                        "caption_entities": _entities_as_dicts(getattr(message, "caption_entities", None)),
                    }
            elif item_type == "video":
                video = getattr(item, "video", None)
                if video is not None:
                    return {
                        "type": "media",
                        "media_type": "video",
                        "file_id": video.file_id,
                        "caption": getattr(message, "caption", None),
                        "caption_entities": _entities_as_dicts(getattr(message, "caption_entities", None)),
                    }

    live_photo = getattr(message, "live_photo", None)
    if live_photo is not None:
        live_photos = getattr(live_photo, "photo", None) or []
        if live_photos:
            return {
                "type": "media",
                "media_type": "photo",
                "file_id": live_photos[-1].file_id,
                "caption": getattr(message, "caption", None),
                "caption_entities": _entities_as_dicts(getattr(message, "caption_entities", None)),
            }

    rich_message = getattr(message, "rich_message", None)
    if rich_message is not None:
        rich_text, rich_entities = _flatten_rich_message(rich_message)
        if rich_text.strip():
            if rich_entities:
                return {"type": "text_with_entities", "content": rich_text, "entities": rich_entities}
            return {"type": "text", "content": rich_text}
        rich_media = _rich_media_from_blocks(getattr(rich_message, "blocks", None))
        if rich_media is not None:
            return rich_media

    text = getattr(message, "text", None)
    if text:
        entities = getattr(message, "entities", None) or []
        if entities:
            return {
                "type": "text_with_entities",
                "content": text,
                "entities": [entity.model_dump() for entity in entities],
            }
        return {"type": "text", "content": text}

    return None


def _is_entities_parse_error(exc: BaseException) -> bool:
    """Telegram отклонил entities (битые смещения/типы) — нужен plain-фолбэк."""
    return isinstance(exc, TelegramBadRequest) and "can't parse entities" in str(exc)


_MEDIA_GROUP_CLASSES = {
    "photo": InputMediaPhoto,
    "video": InputMediaVideo,
    "animation": InputMediaAnimation,
    "document": InputMediaDocument,
    "audio": InputMediaAudio,
}


async def _send_media_group_items(
    bot: Bot, chat_id: int, items: list[dict[str, Any]], *, is_silent: bool = False
) -> Any:
    """Отправка альбома одним send_media_group; подпись — на первом элементе с caption."""
    caption_index = next((i for i, item in enumerate(items) if item.get("caption")), None)
    caption_objects: list[MessageEntity] = []
    if caption_index is not None:
        remapped = await remap_entity_dicts(bot, items[caption_index].get("caption_entities") or [])
        caption_objects = [MessageEntity(**entity) for entity in remapped]

    def build(with_entities: bool) -> list[Any]:
        built: list[Any] = []
        for index, item in enumerate(items):
            media_class = _MEDIA_GROUP_CLASSES.get(str(item.get("media_type") or "photo"), InputMediaPhoto)
            kwargs: dict[str, Any] = {}
            if index == caption_index:
                kwargs["caption"] = item.get("caption")
                if with_entities and caption_objects:
                    kwargs["caption_entities"] = caption_objects
            built.append(media_class(media=item.get("file_id"), **kwargs))
        return built

    try:
        return await bot.send_media_group(
            chat_id=chat_id, media=build(with_entities=True), disable_notification=is_silent
        )
    except TelegramBadRequest as exc:
        if not _is_entities_parse_error(exc):
            raise
        logger.warning("[BROADCAST] can't parse caption entities в альбоме, повторяю без entities")
        return await bot.send_media_group(
            chat_id=chat_id, media=build(with_entities=False), disable_notification=is_silent
        )


def _payload_kind(payload: dict[str, Any]) -> str:
    """Единый вид контента: message_kind, иначе вывод из type/media_type legacy-payload."""
    kind = payload.get("message_kind")
    if kind:
        return str(kind)
    payload_type = str(payload.get("type") or "")
    if payload_type == "media":
        return str(payload.get("media_type") or "media")
    if payload_type in ("text", "text_with_entities"):
        return "text"
    return payload_type


def _copy_first_payload(message: Any, fallback_payload: dict[str, Any]) -> dict[str, Any]:
    """Payload Copy-First: координаты источника + поля реконструкции + fallback целиком."""
    kind = _payload_kind(fallback_payload)
    payload: dict[str, Any] = {
        "type": "message_copy",
        "strategy": "copy",
        "source_chat_id": int(message.chat.id),
        "source_message_id": int(message.message_id),
        "message_kind": kind,
        "fallback": fallback_payload,
        "caption": fallback_payload.get("caption"),
        "caption_entities": fallback_payload.get("caption_entities") or [],
        "file_id": fallback_payload.get("file_id"),
    }
    if kind == "text":
        payload["text"] = fallback_payload.get("content") or fallback_payload.get("text") or ""
        payload["entities"] = fallback_payload.get("entities") or []
    if kind == "rich_message":
        payload["rich_blocks"] = fallback_payload.get("rich_blocks") or []
    return payload


async def _send_reconstruct(
    bot: Bot, target_chat_id: int, payload: dict[str, Any], *, is_silent: bool = False
) -> Any:
    """Шаг 2 Copy-First: ручная реконструкция из сохранённых полей payload."""
    fallback = payload.get("fallback")
    if payload.get("type") == "message_copy" and isinstance(fallback, dict) and fallback:
        sent, _pause = await _send_payload(bot, target_chat_id, fallback, is_silent=is_silent)
        return sent

    kind = _payload_kind(payload)
    if kind == "text":
        text_value = str(payload.get("text") or payload.get("content") or "")
        entity_dicts = payload.get("entities") or []
        if entity_dicts:
            remapped = await remap_entity_dicts(bot, entity_dicts)
            _log_custom_emoji_debug(text_value, remapped, "reconstruct")
            return await bot.send_message(
                chat_id=target_chat_id,
                text=text_value,
                entities=[MessageEntity(**entity) for entity in remapped],
                disable_notification=is_silent,
            )
        return await bot.send_message(
            chat_id=target_chat_id,
            text=text_value,
            disable_notification=is_silent,
        )
    if kind == "rich_message":
        sent_rich, _pause = await _send_payload(bot, target_chat_id, payload, is_silent=is_silent)
        return sent_rich
    if kind in ("photo", "video", "animation", "document", "audio", "voice", "sticker", "video_note"):
        media_payload = {
            "type": "media",
            "media_type": kind,
            "file_id": payload.get("file_id"),
            "caption": payload.get("caption"),
            "caption_entities": payload.get("caption_entities") or [],
        }
        sent_media, _pause = await _send_payload(bot, target_chat_id, media_payload, is_silent=is_silent)
        return sent_media
    raise ValueError(f"Неизвестный вид контента для реконструкции: {kind!r}")


async def send_premium_safe_message(
    bot: Bot, target_chat_id: int, payload: dict[str, Any], *, is_silent: bool = False
) -> Any:
    """Copy-First цепочка: copy из чата владельца -> reconstruct -> plain text.

    Возвращает отправленное сообщение (для сохранения tg_message_id). RetryAfter
    и Forbidden пробрасываются наверх воркеру; прочая BadRequest от копии —
    переход к реконструкции; непарсируемые entities в реконструкции — plain.
    """
    copy_error: TelegramBadRequest | None = None
    source_chat_id = payload.get("source_chat_id")
    source_message_id = payload.get("source_message_id")
    if source_chat_id and source_message_id:
        try:
            return await bot.copy_message(
                chat_id=target_chat_id,
                from_chat_id=int(source_chat_id),
                message_id=int(source_message_id),
                disable_notification=is_silent,
            )
        except TelegramRetryAfter:
            raise
        except TelegramForbiddenError:
            raise
        except TelegramBadRequest as exc:
            copy_error = exc
            error_msg = str(exc).lower()
            if "protected content" in error_msg or "can't copy" in error_msg:
                pass  # Переходим к fallback-реконструкции.
            else:
                logger.warning("[BROADCAST] Copy failed unexpectedly: %s. Trying reconstruct.", exc)

    kind = _payload_kind(payload)
    reconstructable = kind in (
        "text", "rich_message", "photo", "video", "animation",
        "document", "audio", "voice", "sticker", "video_note",
    ) or (payload.get("type") == "message_copy" and isinstance(payload.get("fallback"), dict))
    if not reconstructable:
        if copy_error is not None:
            raise copy_error
        raise ValueError(f"Неизвестный вид контента: {kind!r}")

    try:
        return await _send_reconstruct(bot, target_chat_id, payload, is_silent=is_silent)
    except TelegramBadRequest as exc:
        if "can't parse entities" not in str(exc).lower():
            raise
        logger.warning("[BROADCAST] Entity parse fail. Sending plain text.")
        if kind == "text":
            plain_text = str(payload.get("text") or payload.get("content") or "[Сообщение недоступно]")
            return await bot.send_message(
                chat_id=target_chat_id,
                text=plain_text,
                disable_notification=is_silent,
            )
        return await bot.send_message(
            chat_id=target_chat_id,
            text=MEDIA_UNAVAILABLE_PLACEHOLDER,
            disable_notification=is_silent,
        )


def _relay_channel_id(settings_override: Any = None) -> int | None:
    """ID relay-канала: явный settings аргумент либо глобальные настройки."""
    source = settings_override if settings_override is not None else settings
    value = getattr(source, "relay_channel_id", None)
    return int(value) if value else None


async def _publish_to_relay_channel(bot: Bot, channel_id: int, payload: dict[str, Any]) -> Any:
    """Публикует контент в relay-канал обычным путём воркера (copy/reconstruct/rich)."""
    publish_payload = payload
    if payload.get("type") == "message_copy":
        fallback = payload.get("fallback")
        if isinstance(fallback, dict) and fallback:
            publish_payload = fallback
    sent, _pause = await _send_payload(bot, int(channel_id), publish_payload, is_silent=False)
    return sent


async def send_broadcast_message(
    bot: Bot,
    chat_id: int,
    payload: dict[str, Any],
    settings: Any = None,
    *,
    is_silent: bool = False,
) -> Any:
    """Отправка через Relay Channel: publish -> forward -> copy -> reconstruct.

    Публикация делается один раз на payload (id кэшируется в самом payload),
    остальные получатели форвардят/копируют тот же пост канала. RetryAfter и
    Forbidden пробрасываются воркеру; Forbidden на публикации (бота нет в
    канале) — откат на прямую реконструкцию, а не блокировка получателя.
    """
    relay_id = _relay_channel_id(settings)
    if not relay_id:
        sent, _pause = await _send_payload(bot, chat_id, payload, is_silent=is_silent)
        return sent

    published_id = payload.get("relay_published_message_id")
    if not published_id:
        try:
            published = await _publish_to_relay_channel(bot, relay_id, payload)
            published_id = _sent_message_id(published)
        except TelegramRetryAfter:
            raise
        except TelegramForbiddenError:
            logger.warning(
                "[RELAY] publish forbidden (bot not in relay channel?); fallback reconstruct",
                exc_info=True,
            )
            published_id = None
        except Exception:
            logger.warning("[RELAY] publish to relay channel failed; fallback reconstruct", exc_info=True)
            published_id = None
        if published_id:
            payload["relay_published_message_id"] = int(published_id)

    if published_id:
        try:
            return await bot.forward_messages(
                chat_id=chat_id,
                from_chat_id=relay_id,
                message_ids=[int(published_id)],
                disable_notification=is_silent,
            )
        except TelegramRetryAfter:
            raise
        except TelegramForbiddenError:
            raise
        except TelegramAPIError as forward_exc:
            logger.warning("[RELAY] forward failed, trying copy from relay: %s", forward_exc)
        try:
            return await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=relay_id,
                message_id=int(published_id),
                disable_notification=is_silent,
            )
        except TelegramRetryAfter:
            raise
        except TelegramForbiddenError:
            raise
        except TelegramAPIError as copy_exc:
            logger.warning("[RELAY] copy from relay failed, fallback reconstruct: %s", copy_exc)

    sent, _pause = await _send_payload(bot, chat_id, payload, is_silent=is_silent)
    return sent


async def _send_payload(
    bot: Bot, chat_id: int, payload: dict[str, Any], *, is_silent: bool = False
) -> tuple[Any, float]:
    """Отправляет payload одному получателю и возвращает (сообщение, паузу)."""
    payload_type = str(payload.get("type") or "")
    if payload_type == "message_copy":
        # Copy-First цепочка в send_premium_safe_message: copy -> reconstruct -> plain.
        sent = await send_premium_safe_message(bot, chat_id, payload, is_silent=is_silent)
        return sent, BROADCAST_SEND_DELAY_SECONDS

    if payload_type == "rich_message":
        # Точная пересборка rich-поста: блоки + custom emoji из пака бота.
        blocks = payload.get("rich_blocks") or []
        try:
            remapped_blocks = await remap_rich_block_ids(bot, blocks)
            input_rich = _rich_blocks_to_input(remapped_blocks)
            sent = await bot.send_rich_message(
                chat_id=chat_id,
                rich_message=input_rich,
                disable_notification=is_silent,
            )
            return sent, BROADCAST_SEND_DELAY_SECONDS
        except Exception:
            # Фолбэк: плоский текст с перемапленными custom emoji (блоки теряются,
            # символы — нет). Если и это не выйдет, исключение уйдёт выше:
            # в превью сработает message_copy-фолбэк, в воркере посчитается ошибкой.
            logger.warning(
                "[BROADCAST] send_rich_message не удался, фолбэк на плоский текст",
                exc_info=True,
            )
            rich_obj = RichMessage.model_validate({"blocks": blocks})
            flat_text, flat_entities = _flatten_rich_message(rich_obj)
            remapped_entities = await remap_entity_dicts(bot, flat_entities)
            _log_custom_emoji_debug(flat_text, remapped_entities, "rich-flatten")
            entities_objects = [MessageEntity(**entity) for entity in remapped_entities]
            try:
                sent = await bot.send_message(
                    chat_id=chat_id,
                    text=flat_text,
                    entities=entities_objects or None,
                    disable_notification=is_silent,
                )
            except TelegramBadRequest as exc:
                if not _is_entities_parse_error(exc):
                    raise
                logger.warning("[BROADCAST] can't parse rich-flatten entities, повторяю plain-текстом")
                sent = await bot.send_message(
                    chat_id=chat_id,
                    text=flat_text,
                    disable_notification=is_silent,
                )
            return sent, BROADCAST_SEND_DELAY_SECONDS

    if payload_type == "text_with_entities":
        remapped = await remap_entity_dicts(bot, payload.get("entities") or [])
        _log_custom_emoji_debug(str(payload.get("content") or ""), remapped, "send")
        entities = [MessageEntity(**entity) for entity in remapped]
        try:
            sent = await bot.send_message(
                chat_id=chat_id,
                text=str(payload.get("content") or ""),
                entities=entities,
                disable_notification=is_silent,
            )
        except TelegramBadRequest as exc:
            if not _is_entities_parse_error(exc):
                raise
            logger.warning("[BROADCAST] can't parse entities, повторяю plain-текстом")
            sent = await bot.send_message(
                chat_id=chat_id,
                text=str(payload.get("content") or ""),
                disable_notification=is_silent,
            )
        return sent, BROADCAST_SEND_DELAY_SECONDS

    if payload_type == "text":
        sent = await bot.send_message(
            chat_id=chat_id,
            text=str(payload.get("content") or ""),
            disable_notification=is_silent,
        )
        return sent, BROADCAST_SEND_DELAY_SECONDS

    if payload_type == "media_group":
        sent = await _send_media_group_items(
            bot, chat_id, payload.get("items") or [], is_silent=is_silent
        )
        return sent, BROADCAST_SEND_DELAY_SECONDS

    if payload_type == "media":
        media_type = str(payload.get("media_type") or "")
        file_id = payload.get("file_id")
        caption = payload.get("caption")
        remapped_caption_entities = await remap_entity_dicts(bot, payload.get("caption_entities") or [])
        caption_entities = [MessageEntity(**entity) for entity in remapped_caption_entities]
        caption_kwargs: dict[str, Any] = {}
        if caption_entities:
            caption_kwargs["caption_entities"] = caption_entities
        async def _dispatch_media(active_caption_kwargs: dict[str, Any]) -> Any:
            if media_type == "sticker":
                return await bot.send_sticker(
                    chat_id=chat_id, sticker=file_id, disable_notification=is_silent
                )
            if media_type == "photo":
                return await bot.send_photo(
                    chat_id=chat_id, photo=file_id, caption=caption, disable_notification=is_silent, **active_caption_kwargs
                )
            if media_type == "video":
                return await bot.send_video(
                    chat_id=chat_id, video=file_id, caption=caption, disable_notification=is_silent, **active_caption_kwargs
                )
            if media_type == "animation":
                return await bot.send_animation(
                    chat_id=chat_id, animation=file_id, caption=caption, disable_notification=is_silent, **active_caption_kwargs
                )
            if media_type == "document":
                return await bot.send_document(
                    chat_id=chat_id, document=file_id, caption=caption, disable_notification=is_silent, **active_caption_kwargs
                )
            if media_type == "audio":
                return await bot.send_audio(
                    chat_id=chat_id, audio=file_id, caption=caption, disable_notification=is_silent, **active_caption_kwargs
                )
            if media_type == "voice":
                return await bot.send_voice(
                    chat_id=chat_id, voice=file_id, caption=caption, disable_notification=is_silent, **active_caption_kwargs
                )
            if media_type == "video_note":
                return await bot.send_video_note(
                    chat_id=chat_id, video_note=file_id, disable_notification=is_silent
                )
            raise ValueError(f"Неподдерживаемый тип медиа рассылки: {media_type}")

        try:
            sent = await _dispatch_media(caption_kwargs)
        except TelegramBadRequest as exc:
            if not _is_entities_parse_error(exc):
                raise
            logger.warning("[BROADCAST] can't parse caption entities, повторяю без entities")
            sent = await _dispatch_media({})
        return sent, BROADCAST_SEND_DELAY_SECONDS

    raise ValueError(f"Неизвестный тип payload рассылки: {payload_type}")


def _sent_message_id(sent: Any) -> int | None:
    items = sent if isinstance(sent, (list, tuple)) else [sent]
    for item in items:
        message_id = getattr(item, "message_id", None)
        if message_id is not None:
            return int(message_id)
    return None


def _seconds_until_sqlite_timestamp(raw: Any) -> float | None:
    try:
        moment = datetime.strptime(str(raw), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return (moment - datetime.now(timezone.utc)).total_seconds()


async def process_broadcast_task(
    bot: Bot,
    campaign_id: int,
    target_ids: list[int],
    payload: dict[str, Any],
    is_silent: bool,
) -> None:
    """Persistent-очередь: claim -> throttle -> send -> mark; рестарт не шлёт дублей."""
    started_mono = time.monotonic()
    logger.info(
        "[BROADCAST] campaign=%s started payload_type=%s targets=%s silent=%s",
        campaign_id,
        payload.get("type"),
        len(target_ids),
        is_silent,
    )
    conn = get_conn()
    await repo.enqueue_broadcast_recipients(conn, campaign_id, [int(t) for t in target_ids])
    recovered = await repo.recover_stuck_broadcast_recipients(conn, campaign_id, older_than_minutes=5)
    if recovered:
        logger.info("[BROADCAST] campaign=%s recovered stuck recipients=%s", campaign_id, recovered)

    limiter = _BroadcastRateLimiter(
        BROADCAST_GLOBAL_RATE_PER_SEC, BROADCAST_PER_CHAT_RATE_PER_SEC
    )
    total_targets = len(target_ids)
    owner_tg_id: int | None = None
    try:
        campaign_row = await repo.get_broadcast_campaign_by_id(conn, campaign_id)
        if campaign_row is not None:
            owner_row = await repo.get_admin_by_id(conn, int(_field(campaign_row, "owner_id")))
            if owner_row is not None:
                owner_tg_id = int(_field(owner_row, "tg_user_id"))
    except Exception:
        logger.warning("[BROADCAST] campaign=%s owner resolve failed", campaign_id, exc_info=True)

    last_progress_mono = started_mono

    async def _maybe_notify_progress() -> None:
        nonlocal last_progress_mono
        if owner_tg_id is None or total_targets < 20:
            return
        now_mono = time.monotonic()
        if now_mono - last_progress_mono < _PROGRESS_NOTIFY_INTERVAL_SECONDS:
            return
        last_progress_mono = now_mono
        try:
            counts = await repo.count_broadcast_recipients_by_status(conn, campaign_id)
            done = sum(counts.get(s, 0) for s in ("sent", "failed", "blocked", "skipped"))
            await bot.send_message(
                owner_tg_id,
                f"📢 Рассылка #{campaign_id}: готово {done}/{total_targets} "
                f"(отправлено {counts.get('sent', 0)}, заблокировано {counts.get('blocked', 0)}, "
                f"ошибок {counts.get('failed', 0)})",
                disable_notification=True,
            )
        except Exception:
            logger.warning("[BROADCAST] progress notify failed campaign=%s", campaign_id, exc_info=True)

    while True:
        due_rows = await repo.list_due_broadcast_recipients(conn, campaign_id, limit=100)
        if not due_rows:
            next_retry_at = await repo.get_next_broadcast_retry_at(conn, campaign_id)
            if next_retry_at is None:
                break
            delay = _seconds_until_sqlite_timestamp(next_retry_at)
            if delay is None:
                break
            await asyncio.sleep(max(0.0, min(delay, 30.0)))
            continue

        for due_row in due_rows:
            recipient_tg_id = int(_field(due_row, "recipient_tg_id"))
            recipient_row_id = int(_field(due_row, "id"))
            pause_seconds = BROADCAST_SEND_DELAY_SECONDS
            for _claim_try in range(6):
                claimed = await repo.claim_broadcast_recipient(
                    conn, campaign_id, recipient_tg_id
                )
                if claimed is None:
                    break
                attempts = int(_field(claimed, "attempts") or 1)
                await limiter.acquire(recipient_tg_id)
                try:
                    sent_message = await send_broadcast_message(
                        bot, recipient_tg_id, payload, settings, is_silent=is_silent
                    )
                    pause_seconds = BROADCAST_SEND_DELAY_SECONDS
                except TelegramForbiddenError:
                    await repo.mark_broadcast_recipient_blocked(
                        conn, recipient_row_id, error="bot blocked"
                    )
                    await repo.update_user_block_status(conn, recipient_tg_id, is_blocked=True)
                    user = await repo.get_user_by_tg_id(conn, recipient_tg_id)
                    logger.info(
                        "[BROADCAST] user_id=%s blocked bot campaign=%s; marked inactive",
                        _field(user, "id") if user is not None else None,
                        campaign_id,
                    )
                    break
                except TelegramRetryAfter as exc:
                    retry_after = max(int(getattr(exc, "retry_after", 1) or 1), 1)
                    await repo.schedule_broadcast_recipient_retry(
                        conn,
                        recipient_row_id,
                        retry_after_seconds=float(retry_after),
                        error=f"flood wait {retry_after}s",
                    )
                    logger.warning(
                        "[BROADCAST] campaign=%s recipient_row=%s flood wait %ss",
                        campaign_id,
                        recipient_row_id,
                        retry_after,
                    )
                    await asyncio.sleep(min(float(retry_after), 60.0))
                    continue
                except TelegramBadRequest as exc:
                    if payload.get("type") in ("text", "text_with_entities"):
                        await repo.mark_broadcast_recipient_failed(
                            conn, recipient_row_id, error=str(exc)
                        )
                        logger.warning(
                            "[BROADCAST] campaign=%s recipient_row=%s bad request (text)",
                            campaign_id,
                            recipient_row_id,
                            exc_info=True,
                        )
                        break
                    try:
                        stub = await bot.send_message(
                            recipient_tg_id,
                            MEDIA_UNAVAILABLE_PLACEHOLDER,
                            disable_notification=is_silent,
                        )
                    except TelegramForbiddenError:
                        await repo.mark_broadcast_recipient_blocked(
                            conn, recipient_row_id, error="bot blocked"
                        )
                        await repo.update_user_block_status(
                            conn, recipient_tg_id, is_blocked=True
                        )
                        break
                    except Exception:
                        await repo.mark_broadcast_recipient_failed(
                            conn, recipient_row_id, error=str(exc)
                        )
                        break
                    await repo.mark_broadcast_recipient_skipped(
                        conn,
                        recipient_row_id,
                        tg_message_id=_sent_message_id(stub),
                        error=str(exc),
                    )
                    logger.warning(
                        "[BROADCAST] campaign=%s recipient_row=%s media unavailable, placeholder sent",
                        campaign_id,
                        recipient_row_id,
                    )
                    break
                except (TelegramNetworkError, asyncio.TimeoutError, ConnectionError, OSError) as exc:
                    if attempts >= _NETWORK_MAX_ATTEMPTS:
                        await repo.mark_broadcast_recipient_failed(
                            conn, recipient_row_id, error=str(exc)
                        )
                        logger.warning(
                            "[BROADCAST] campaign=%s recipient_row=%s network attempts exhausted",
                            campaign_id,
                            recipient_row_id,
                            exc_info=True,
                        )
                        break
                    backoff = 0.5 * (2 ** (attempts - 1))
                    await repo.schedule_broadcast_recipient_retry(
                        conn,
                        recipient_row_id,
                        retry_after_seconds=backoff,
                        error=str(exc),
                    )
                    logger.warning(
                        "[BROADCAST] campaign=%s recipient_row=%s network retry in %.1fs",
                        campaign_id,
                        recipient_row_id,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    continue
                except Exception as exc:
                    await repo.mark_broadcast_recipient_failed(
                        conn, recipient_row_id, error=str(exc)
                    )
                    logger.warning(
                        "[BROADCAST] campaign=%s recipient_row=%s send failed",
                        campaign_id,
                        recipient_row_id,
                        exc_info=True,
                    )
                    break
                await repo.mark_broadcast_recipient_sent(
                    conn, recipient_row_id, _sent_message_id(sent_message)
                )
                break
            await asyncio.sleep(pause_seconds)
            await _maybe_notify_progress()

    counts = await repo.count_broadcast_recipients_by_status(conn, campaign_id)
    sent = counts.get("sent", 0)
    blocked = counts.get("blocked", 0)
    failed = counts.get("failed", 0)
    skipped = counts.get("skipped", 0)
    retry_left = counts.get("retry_scheduled", 0)
    duration = time.monotonic() - started_mono
    success_rate = (sent / total_targets * 100.0) if total_targets else 0.0
    speed = (sent / duration) if duration > 0 else 0.0

    await repo.finish_broadcast_campaign(
        conn, campaign_id, sent=sent, blocked=blocked, errors=failed, status="completed"
    )

    try:
        if owner_tg_id is not None:
            png = generate_broadcast_stats_chart(sent, blocked, failed, skipped=skipped)
            message = await bot.send_photo(
                chat_id=owner_tg_id,
                photo=BufferedInputFile(png, filename="broadcast_stats.png"),
                caption=(
                    "✅ Рассылка завершена.\n"
                    f"Всего: {total_targets}\n"
                    f"Успешно: {sent}\n"
                    f"Заблокировано: {blocked}\n"
                    f"Ошибок: {failed}\n"
                    f"Пропущено: {skipped}\n"
                    f"Повторы в очереди: {retry_left}\n"
                    f"Успешность: {success_rate:.1f}%\n"
                    f"Длительность: {duration:.1f} c\n"
                    f"Скорость: {speed:.1f} сообщ/c"
                ),
            )
            await repo.save_campaign_stats_image(conn, campaign_id, str(message.photo[-1].file_id))
    except Exception:
        logger.exception("[BROADCAST] stats chart/send failed campaign=%s", campaign_id)


async def _answer_callback(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("Не удалось подтвердить broadcast-callback %s", callback.id, exc_info=True)


async def _edit_callback(
    callback: CallbackQuery,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
    *,
    answer_text: str | None = None,
    show_alert: bool = False,
) -> None:
    message = callback.message
    edited = False
    if message is not None and hasattr(message, "edit_text"):
        try:
            await message.edit_text(text, reply_markup=keyboard)
            edited = True
        except Exception as exc:
            if "message is not modified" not in str(exc).lower() and hasattr(message, "answer"):
                await message.answer(text, reply_markup=keyboard)
            edited = True
    elif message is not None and hasattr(message, "answer"):
        await message.answer(text, reply_markup=keyboard)
        edited = True
    if edited:
        await _answer_callback(callback, answer_text, show_alert=show_alert)


@router.callback_query(F.data.startswith("broadcast:"), IsOwnerFilter())
async def broadcast_callback(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    """Inline-ветка рассылки: старт, подтверждение, запуск, история и график."""
    if callback.from_user is None or callback.data is None:
        return
    try:
        conn = get_conn()
    except RuntimeError:
        await _answer_callback(callback, "⛔ Access denied", show_alert=True)
        return
    initiator = await _panel_admin(conn, callback.from_user.id)
    if initiator is None:
        return

    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if not await repo.try_mark_summons_callback(
        conn,
        callback.id,
        action=f"broadcast_{action}",
        admin_id=int(_field(initiator, "id")),
    ):
        await _answer_callback(callback, "Действие уже обработано.")
        return

    if action == "start":
        count = await repo.count_clean_users(conn)
        await state.set_data({"audience_count": count, "is_silent": False})
        await state.set_state(BroadcastStates.confirming_audience)
        await _edit_callback(
            callback,
            "📢 Массовая рассылка\n\n"
            f"Аудитория: Все чистые пользователи ({count} чел.)\n"
            "(Исключены те, кто заблокировал бота)",
            _audience_keyboard(),
        )
        return

    if action == "confirm_audience":
        count = await repo.count_clean_users(conn)
        await state.update_data(audience_count=count)
        await state.set_state(BroadcastStates.composing_content)
        await _edit_callback(callback, _composing_text(), _owner_menu_keyboard())
        return

    if action == "cancel":
        cancel_chat_id = (
            int(callback.message.chat.id)
            if callback.message is not None and getattr(callback.message, "chat", None) is not None
            else int(callback.from_user.id)
        )
        _media_group_buffer.drop(cancel_chat_id)
        await state.clear()
        await _edit_callback(callback, "Рассылка отменена.", _owner_menu_keyboard())
        return

    if action == "change_content":
        await state.set_state(BroadcastStates.composing_content)
        await _edit_callback(callback, _composing_text(), _owner_menu_keyboard())
        return

    if action == "launch":
        data = await state.get_data()
        payload = data.get("payload")
        if not isinstance(payload, dict) or not payload:
            await _answer_callback(callback, "Нет контента для отправки.", show_alert=True)
            return
        is_silent = bool(data.get("is_silent"))
        target_ids = await repo.list_clean_user_tg_ids(conn)
        campaign = await repo.create_broadcast_campaign(
            conn,
            owner_id=int(_field(initiator, "id")),
            total_targets=len(target_ids),
            is_silent=is_silent,
            payload=payload,
            status="running",
        )
        campaign_id = int(_field(campaign, "id"))
        await repo.enqueue_broadcast_recipients(conn, campaign_id, target_ids)
        await state.clear()
        task = asyncio.create_task(
            process_broadcast_task(bot, campaign_id, target_ids, payload, is_silent)
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        await _edit_callback(
            callback,
            "🚀 Рассылка запущена. Статус можно следить в истории.",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [_button("📢 История рассылок", "broadcast:history")],
                    [_button("⬅️ В главное меню", "owner:menu")],
                ]
            ),
        )
        return

    if action == "history":
        campaigns = await repo.list_broadcast_campaigns(conn, limit=10)
        if not campaigns:
            text = "📢 История рассылок\nКампаний пока нет."
        else:
            lines = ["📢 История рассылок:"]
            for campaign in campaigns:
                try:
                    payload_type = json.loads(str(_field(campaign, "message_payload") or "{}")).get("type", "?")
                except Exception:
                    payload_type = "?"
                lines.append(
                    f"• #{_field(campaign, 'id')} — {_field(campaign, 'status')} • "
                    f"отправлено {_field(campaign, 'sent_count', 0)}/{_field(campaign, 'total_targets', 0)} • "
                    f"ошибок {_field(campaign, 'error_count', 0)} • "
                    f"{payload_type} • "
                    f"{_field(campaign, 'created_at') or '—'}"
                )
            text = "\n".join(lines)
        await _edit_callback(callback, text, _history_keyboard(campaigns))
        return

    if action == "stats":
        campaign_id = None
        if len(parts) > 2:
            try:
                campaign_id = int(parts[2])
            except ValueError:
                campaign_id = None
        campaign = (
            await repo.get_broadcast_campaign_by_id(conn, campaign_id)
            if campaign_id is not None
            else None
        )
        if campaign is None:
            await _answer_callback(callback, "Кампания не найдена.", show_alert=True)
            return
        file_id = _field(campaign, "stats_image_file_id")
        if not file_id:
            await _answer_callback(callback, "График ещё не готов.", show_alert=True)
            return
        chat_id = callback.message.chat.id if callback.message is not None else callback.from_user.id
        await bot.send_photo(
            chat_id=chat_id,
            photo=str(file_id),
            caption=(
                f"📊 Рассылка #{campaign_id}\n"
                f"Успешно: {_field(campaign, 'sent_count', 0)}\n"
                f"Заблокировано: {_field(campaign, 'blocked_count', 0)}\n"
                f"Ошибок: {_field(campaign, 'error_count', 0)}"
            ),
        )
        await _answer_callback(callback)
        return

    await _answer_callback(callback, "Неизвестное действие рассылки.", show_alert=True)


@router.message(
    StateFilter(BroadcastStates.composing_content),
    Command("cancel"),
    IsOwnerFilter(),
)
async def broadcast_cancel_command(message: Message, state: FSMContext) -> None:
    """/cancel внутри composing_content — выход без кампании."""
    _media_group_buffer.drop(int(message.chat.id))
    await state.clear()
    await message.answer("Рассылка отменена.", reply_markup=_owner_menu_keyboard())


@router.message(
    StateFilter(BroadcastStates.composing_content),
    Command("silent"),
    IsOwnerFilter(),
)
async def broadcast_silent_command(message: Message, state: FSMContext) -> None:
    """/silent — переключает отправку без звука для текущей кампании."""
    data = await state.get_data()
    is_silent = not bool(data.get("is_silent"))
    await state.update_data(is_silent=is_silent)
    await message.answer(
        "🔇 Режим без звука включён." if is_silent else "🔊 Режим без звука выключен."
    )


async def _finalize_media_group(messages: list[Any], context: Any) -> None:
    """Финализация собранного альбома: payload -> превью -> состояние previewing."""
    if not isinstance(context, dict):
        return
    state = context.get("state")
    bot = context.get("bot")
    if state is None or bot is None or not messages:
        return
    if await state.get_state() != BroadcastStates.composing_content.state:
        return

    items: list[dict[str, Any]] = []
    for album_message in messages:
        extracted = extract_broadcast_payload(album_message)
        if (
            extracted
            and extracted.get("type") == "media"
            and extracted.get("media_type") in ("photo", "video", "animation", "document", "audio")
        ):
            items.append(
                {
                    "media_type": extracted.get("media_type"),
                    "message_kind": extracted.get("media_type"),
                    "file_id": extracted.get("file_id"),
                    "source_chat_id": int(album_message.chat.id),
                    "source_message_id": int(album_message.message_id),
                    "caption": extracted.get("caption"),
                    "caption_entities": extracted.get("caption_entities") or [],
                }
            )

    first = messages[0]
    if not items:
        await first.answer("⚠️ Не удалось собрать альбом: нет поддерживаемых медиа.")
        return

    if len(items) == 1:
        payload: dict[str, Any] = {"type": "media", "strategy": "reconstruct", **items[0]}
    else:
        payload = {"type": "media_group", "strategy": "reconstruct", "items": items}

    try:
        await _send_payload(bot, int(first.chat.id), payload, is_silent=False)
    except Exception:
        if is_forwarded(first):
            logger.warning(
                "[BROADCAST] Предпросмотр альбома не удался; фолбэк message_copy (%s)",
                _message_content_summary(first),
                exc_info=True,
            )
            payload = {
                "type": "message_copy",
                "strategy": "copy",
                "source_chat_id": int(first.chat.id),
                "source_message_id": int(first.message_id),
            }
        else:
            logger.warning("Не удалось показать предпросмотр альбома", exc_info=True)
            await first.answer("Не удалось показать предпросмотр. Попробуйте отправить контент ещё раз.")
            return

    conn = get_conn()
    count = await repo.count_clean_users(conn)
    await state.update_data(payload=payload, audience_count=count)
    await state.set_state(BroadcastStates.previewing)
    await first.answer(
        f"Готово к отправке {count} пользователям?",
        reply_markup=_preview_keyboard(),
    )


_media_group_buffer = MediaGroupBuffer(timeout=1.0, on_complete=_finalize_media_group)


@router.message(StateFilter(BroadcastStates.composing_content), IsOwnerFilter())
async def broadcast_content_input(message: Message, state: FSMContext, bot: Bot) -> None:
    """Принимает контент рассылки, показывает предпросмотр и кнопки запуска."""
    if await _require_panel_message(message, state) is None:
        return
    if message.text is not None and message.text.startswith("/"):
        return
    if getattr(message, "media_group_id", None):
        # Альбом: копим сообщения в буфере, превью покажет финализация по таймеру.
        await _media_group_buffer.add(message, context={"state": state, "bot": bot})
        return
    payload = extract_broadcast_payload(message)
    if payload is not None:
        _log_payload_custom_emoji(payload, "extract")
    copied_preview = False
    rich_message = getattr(message, "rich_message", None)
    if rich_message is not None:
        # Primary path — серверная копия из этого чата; reconstruct (rich с
        # перемаппингом в пак бота) — фолбэк внутри воркера при недоступности копии.
        reconstruct_payload = {
            "type": "rich_message",
            "strategy": "rich",
            "rich_blocks": rich_message.model_dump(mode="json").get("blocks") or [],
        }
        payload = _copy_first_payload(message, reconstruct_payload)
        copied_preview = True  # Само сообщение в чате — предпросмотр.
    elif payload is not None:
        # Обычный контент из этого чата: primary — copy_message, fallback — reconstruct.
        payload = _copy_first_payload(message, payload)
        copied_preview = True
    if payload is None and is_forwarded(message):
        # Фолбэк для «пустого» форварда: серверная копия оригинала в чат владельца.
        # Работает только для каналов, где origin раскрывает message_id и бот имеет доступ;
        # прочесть содержимое копии API не позволяет (нет get_message), поэтому
        # payload хранит ссылку на копию, а воркер рассылает её copy_message.
        source = _forward_copy_source(message)
        if source is not None:
            try:
                copied = await bot.copy_message(
                    chat_id=int(message.chat.id),
                    from_chat_id=source[0],
                    message_id=source[1],
                )
            except Exception:
                logger.warning("copy_message фолбэк не удался для форварда", exc_info=True)
                await message.answer(
                    "⚠️ Не удалось обработать пересылку: бот не имеет доступа к источнику. "
                    "Попробуйте отправить медиа напрямую или переслать из чата, где есть бот."
                )
                return
            payload = {
                "type": "message_copy",
                "source_chat_id": int(message.chat.id),
                "source_message_id": int(copied.message_id),
            }
            copied_preview = True  # Сама копия в чате уже является предпросмотром.
    if payload is None:
        summary = _message_content_summary(message)
        logger.warning("[BROADCAST] payload=None на шаге composing: %s", summary)
        if is_forwarded(message):
            await message.answer(
                "⚠️ Неизвестный тип пересланного контента. Пришлите текст, фото, видео, документ, аудио, голосовое или стикер.\n"
                f"Диагностика для владельца: {summary}"
            )
        else:
            await message.answer("Этот контент нельзя отправить в рассылке. Пришлите текст, фото, видео, документ, аудио, голосовое или стикер.")
        return

    if not copied_preview:
        try:
            await _send_payload(bot, int(message.chat.id), payload, is_silent=False)
        except Exception:
            if is_forwarded(message):
                # Извлечённый payload переслать не вышло (длинная rich-подпись,
                # file_id из чужого источника и т.п.) — фолбэк на серверную копию
                # исходного сообщения в этом чате: воркер разошлёт её copy_message,
                # подпись и разметка сохранятся как есть.
                logger.warning(
                    "[BROADCAST] Предпросмотр извлечённым payload не удался; "
                    "фолбэк message_copy (%s)",
                    _message_content_summary(message),
                    exc_info=True,
                )
                payload = {
                    "type": "message_copy",
                    "source_chat_id": int(message.chat.id),
                    "source_message_id": int(message.message_id),
                }
            else:
                logger.warning("Не удалось показать предпросмотр рассылки", exc_info=True)
                await message.answer("Не удалось показать предпросмотр. Попробуйте отправить контент ещё раз.")
                return

    payload.setdefault(
        "strategy",
        "copy"
        if payload.get("type") == "message_copy"
        else ("rich" if payload.get("type") == "rich_message" else "reconstruct"),
    )
    conn = get_conn()
    count = await repo.count_clean_users(conn)
    await state.update_data(payload=payload, audience_count=count)
    await state.set_state(BroadcastStates.previewing)
    await message.answer(
        f"Готово к отправке {count} пользователям?",
        reply_markup=_preview_keyboard(),
    )


@router.message(StateFilter(BroadcastStates.previewing), IsOwnerFilter())
async def broadcast_preview_hint(message: Message, state: FSMContext) -> None:
    """Подсказка вместо случайной отправки текста на шаге предпросмотра."""
    data = await state.get_data()
    count = int(data.get("audience_count") or 0)
    await message.answer(
        f"Готово к отправке {count} пользователям?\nНажмите «Запустить рассылку», «Изменить контент» или «Отмена».",
        reply_markup=_preview_keyboard(),
    )


@router.message(StateFilter(BroadcastStates.confirming_audience), IsOwnerFilter())
async def broadcast_confirm_hint(message: Message, state: FSMContext) -> None:
    """Подсказка на шаге подтверждения аудитории."""
    await message.answer(
        "Нажмите «Да, начать» или «Отмена».",
        reply_markup=_audience_keyboard(),
    )
