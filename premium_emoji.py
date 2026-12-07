"""Перехостинг чужих custom emoji в собственный пак бота.

Telegram показывает custom emoji из чужих (канальных) паков в сообщениях бота
не всегда: клиент может отрисовать их как плейсхолдер «abc». Решение — скачать
документы emoji через getCustomEmojiStickers, добавить их в custom-emoji пак,
принадлежащий боту, и подменять custom_emoji_id на новые при отправке.
Соответствие старый_id -> новый_id кэшируется в data/premium_emoji_map.json.

Важно: официальное правило Bot API — custom emoji в сообщениях бота напрямую
в личные/групповые чаты работают, если у владельца бота есть Telegram Premium
(или бот купил юзернеймы на Fragment). Перехостинг чинит недоступные чужие
документы, но не отменяет это правило.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Iterable

from aiogram.types import InputSticker

logger = logging.getLogger(__name__)

_MAP_PATH = Path(__file__).resolve().parent / "data" / "premium_emoji_map.json"
_PACK_TITLE = "CULT OF THE SAD Premium Emoji"


def _load_map() -> dict[str, str]:
    try:
        data = json.loads(_MAP_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items() if value}


def _save_map(mapping: dict[str, str]) -> None:
    try:
        _MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = _MAP_PATH.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(_MAP_PATH)
    except Exception:
        logger.warning("Не удалось сохранить карту premium emoji", exc_info=True)


def collect_custom_emoji_ids(node: Any) -> list[str]:
    """Все custom_emoji_id из произвольной вложенной структуры (dict/list)."""
    found: list[str] = []
    seen: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            emoji_id = value.get("custom_emoji_id")
            if emoji_id:
                text_id = str(emoji_id)
                if text_id not in seen:
                    seen.add(text_id)
                    found.append(text_id)
            for child in value.values():
                walk(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child)

    walk(node)
    return found


def apply_custom_emoji_mapping(node: Any, mapping: dict[str, str]) -> Any:
    """Глубокая копия структуры с подменой custom_emoji_id по карте."""
    if not mapping:
        return copy.deepcopy(node)

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for key, child in value.items():
                if key == "custom_emoji_id" and child:
                    out[key] = mapping.get(str(child), child)
                else:
                    out[key] = walk(child)
            return out
        if isinstance(value, list):
            return [walk(child) for child in value]
        if isinstance(value, tuple):
            return tuple(walk(child) for child in value)
        return value

    return walk(node)


def _sticker_format(sticker: Any) -> str:
    if getattr(sticker, "is_animated", False):
        return "animated"
    if getattr(sticker, "is_video", False):
        return "video"
    return "static"


def _to_input_sticker(sticker: Any) -> InputSticker:
    emoji_value = getattr(sticker, "emoji", None) or "⭐"
    return InputSticker(
        sticker=str(sticker.file_id),
        format=_sticker_format(sticker),
        emoji_list=[str(emoji_value)],
    )


async def _ensure_packed(bot: Any, stickers: list[Any]) -> dict[str, str]:
    """Добавляет стикеры в пак бота; возвращает {старый_custom_emoji_id: новый}."""
    me = await bot.get_me()
    pack_name = f"cult_sad_by_{str(me.username).lower()}"
    by_unique: dict[str, str] = {}
    existing = None
    try:
        existing = await bot.get_sticker_set(pack_name)
    except Exception:
        existing = None
    if existing is not None:
        by_unique = {
            str(s.file_unique_id): str(s.custom_emoji_id)
            for s in existing.stickers
            if getattr(s, "custom_emoji_id", None)
        }

    new_stickers = [s for s in stickers if str(s.file_unique_id) not in by_unique]
    if new_stickers:
        if existing is None:
            first, rest = new_stickers[0], new_stickers[1:]
            await bot.create_new_sticker_set(
                user_id=int(me.id),
                name=pack_name,
                title=_PACK_TITLE,
                stickers=[_to_input_sticker(first)],
                sticker_type="custom_emoji",
            )
        else:
            rest = new_stickers
        for sticker in rest:
            await bot.add_sticker_to_set(
                user_id=int(me.id),
                name=pack_name,
                sticker=_to_input_sticker(sticker),
            )
        refreshed = await bot.get_sticker_set(pack_name)
        by_unique = {
            str(s.file_unique_id): str(s.custom_emoji_id)
            for s in refreshed.stickers
            if getattr(s, "custom_emoji_id", None)
        }

    mapping: dict[str, str] = {}
    for sticker in stickers:
        new_id = by_unique.get(str(sticker.file_unique_id))
        old_id = getattr(sticker, "custom_emoji_id", None)
        if old_id and new_id:
            mapping[str(old_id)] = new_id
    return mapping


async def resolve_custom_emoji_ids(bot: Any, emoji_ids: Iterable[str]) -> dict[str, str]:
    """Карта старый custom_emoji_id -> новый (из пака бота).

    При любой ошибке возвращает пустую карту: вызывающий код продолжит с
    исходными id (прежнее поведение), рассылка не падает из-за пака.
    """
    wanted: list[str] = []
    seen: set[str] = set()
    for raw_id in emoji_ids:
        text_id = str(raw_id)
        if text_id and text_id not in seen:
            seen.add(text_id)
            wanted.append(text_id)
    if not wanted:
        return {}

    mapping = _load_map()
    missing = [emoji_id for emoji_id in wanted if emoji_id not in mapping]
    if missing:
        try:
            fetched = await bot.get_custom_emoji_stickers(missing)
            by_old_id = {
                str(s.custom_emoji_id): s
                for s in fetched or []
                if getattr(s, "custom_emoji_id", None)
            }
            to_pack = [by_old_id[emoji_id] for emoji_id in missing if emoji_id in by_old_id]
            if to_pack:
                packed = await _ensure_packed(bot, to_pack)
                if packed:
                    mapping.update(packed)
                    _save_map(mapping)
                    logger.info(
                        "[PREMIUM-EMOJI] загружено в пак бота: %s",
                        ", ".join(f"{old}->{new}" for old, new in packed.items()),
                    )
        except Exception:
            logger.warning(
                "Не удалось загрузить premium emoji в пак бота; останутся исходные id",
                exc_info=True,
            )
    return {emoji_id: mapping[emoji_id] for emoji_id in wanted if emoji_id in mapping}


async def remap_rich_block_ids(bot: Any, blocks: Any) -> Any:
    """Копия rich-блоков с перемапленными custom_emoji_id (если пак доступен)."""
    mapping = await resolve_custom_emoji_ids(bot, collect_custom_emoji_ids(blocks))
    return apply_custom_emoji_mapping(blocks, mapping)


async def remap_entity_dicts(bot: Any, entities: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Копии entity-словарей с перемапленными custom_emoji_id."""
    entity_list = list(entities)
    ids = [
        str(entity["custom_emoji_id"])
        for entity in entity_list
        if isinstance(entity, dict) and entity.get("custom_emoji_id")
    ]
    mapping = await resolve_custom_emoji_ids(bot, ids)
    remapped = apply_custom_emoji_mapping(entity_list, mapping)
    return remapped if isinstance(remapped, list) else entity_list
