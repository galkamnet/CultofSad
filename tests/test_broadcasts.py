"""Тесты массовых рассылок: payload, воркер самоочистки, график и FSM-флоу."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")
# Тесты идут прямым путём: relay включается точечно патчем settings в relay-тестах.
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter  # noqa: E402
from aiogram.methods import CopyMessage, ForwardMessages, SendMessage  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, MessageOriginChannel, MessageOriginUser, PhotoSize, RichMessage, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from admin_handlers import router as admin_panel_router  # noqa: E402
import broadcast_handlers as bh  # noqa: E402
from broadcast_handlers import _BroadcastRateLimiter, _forward_copy_source, _log_custom_emoji_debug, _message_content_summary, _rich_blocks_to_input, diagnose_custom_emoji, extract_broadcast_payload, is_forwarded, process_broadcast_task, send_broadcast_message, send_premium_safe_message  # noqa: E402
from premium_emoji import apply_custom_emoji_mapping, collect_custom_emoji_ids  # noqa: E402
from config import _relay_channel_id_from_env  # noqa: E402
from media_group_buffer import MediaGroupBuffer  # noqa: E402
from chart_style import generate_broadcast_stats_chart  # noqa: E402
from handlers import admin_router, user_router  # noqa: E402
from main import build_dispatcher  # noqa: E402
from moderation_handlers import router as moderation_router  # noqa: E402
from owner_handlers import router as owner_router  # noqa: E402
from rp_handlers import router as rp_router  # noqa: E402
from summons_handlers import router as summons_router  # noqa: E402

OWNER = 111
USER_A = 1001
USER_B = 1002
USER_C = 1003


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.photos: list[tuple[int, str]] = []
        self.photo_kwargs: list[dict[str, object]] = []
        self.audio_sent: list[tuple[int, str, dict[str, object]]] = []
        self.voice_sent: list[tuple[int, str, dict[str, object]]] = []
        self.video_note_sent: list[tuple[int, str, dict[str, object]]] = []
        self.rich_sent: list[tuple[int, object]] = []
        self.media_group_sent: list[tuple[int, list[str], dict[str, object]]] = []
        self.parse_fail_ids: set[str] = set()
        self.copy_fail = False
        self.forward_calls: list[dict[str, object]] = []
        self.forward_fail = False
        self.delete_calls: list[tuple[int, int]] = []
        self.copy_calls: list[dict[str, object]] = []
        self.last_send_kwargs: dict[str, object] = {}
        self.copy_fail_message = "Bad Request: message to be copied not found"
        self.retry_after_once_for: set[int] = set()
        self.network_fail_remaining: dict[int, int] = {}
        self.forbidden_for: set[int] = set()
        self.next_id = 3000

    async def send_message(self, chat_id: int, text: str = "", **kwargs: object) -> SimpleNamespace:
        entities = kwargs.get("entities") or []
        for entity in entities:  # type: ignore[union-attr]
            if str(getattr(entity, "custom_emoji_id", "") or "") in self.parse_fail_ids:
                raise TelegramBadRequest(
                    method=SendMessage(chat_id=chat_id, text=text),
                    message="Bad Request: can't parse entities: unsupported custom_emoji",
                )
        if chat_id in self.forbidden_for:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=chat_id, text=text),
                message="bot was blocked by the user",
            )
        if chat_id in self.retry_after_once_for:
            self.retry_after_once_for.discard(chat_id)
            raise TelegramRetryAfter(
                method=SendMessage(chat_id=chat_id, text=text),
                message="flood wait",
                retry_after=1,
            )
        if self.network_fail_remaining.get(chat_id, 0) > 0:
            self.network_fail_remaining[chat_id] -= 1
            raise TelegramNetworkError(
                method=SendMessage(chat_id=chat_id, text=text),
                message="network boom",
            )
        self.next_id += 1
        self.last_send_kwargs = dict(kwargs)
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=self.next_id)

    async def copy_message(self, **kwargs: object) -> SimpleNamespace:
        if self.copy_fail:
            raise TelegramBadRequest(
                method=CopyMessage(
                    chat_id=int(kwargs.get("chat_id", 0) or 0),
                    from_chat_id=int(kwargs.get("from_chat_id", 0) or 0),
                    message_id=int(kwargs.get("message_id", 0) or 0),
                ),
                message=self.copy_fail_message,
            )
        self.copy_calls.append(dict(kwargs))
        self.next_id += 1
        return SimpleNamespace(message_id=self.next_id)

    async def forward_messages(self, chat_id: int = 0, from_chat_id: int = 0, message_ids: object = None, **kwargs: object) -> list:
        if self.forward_fail:
            raise TelegramBadRequest(
                method=ForwardMessages(
                    chat_id=int(chat_id), from_chat_id=int(from_chat_id), message_ids=list(message_ids or [])  # type: ignore[arg-type]
                ),
                message="Bad Request: can't forward this type of message",
            )
        self.forward_calls.append(
            {"chat_id": int(chat_id), "from_chat_id": int(from_chat_id), "message_ids": list(message_ids or [])}  # type: ignore[arg-type]
        )
        return [SimpleNamespace(message_id=int(mid) + 1000) for mid in (message_ids or [])]  # type: ignore[union-attr]

    async def delete_message(self, chat_id: int = 0, message_id: int = 0, **kwargs: object) -> bool:
        self.delete_calls.append((int(chat_id), int(message_id)))
        return True

    async def send_photo(self, chat_id: int, photo: object = None, **kwargs: object) -> SimpleNamespace:
        self.next_id += 1
        self.photo_kwargs.append(dict(kwargs))
        if isinstance(photo, (bytes, bytearray)):
            self.photos.append((int(chat_id), "BYTES"))
        else:
            self.photos.append((int(chat_id), str(photo)))
        return SimpleNamespace(
            message_id=self.next_id,
            photo=[SimpleNamespace(file_id="chart-file-id")],
        )

    async def send_sticker(self, **kwargs: object) -> SimpleNamespace:
        self.next_id += 1
        return SimpleNamespace(message_id=self.next_id)

    async def send_audio(self, chat_id: int, audio: object = None, **kwargs: object) -> SimpleNamespace:
        self.next_id += 1
        self.audio_sent.append((int(chat_id), str(audio), dict(kwargs)))
        return SimpleNamespace(message_id=self.next_id)

    async def send_voice(self, chat_id: int, voice: object = None, **kwargs: object) -> SimpleNamespace:
        self.next_id += 1
        self.voice_sent.append((int(chat_id), str(voice), dict(kwargs)))
        return SimpleNamespace(message_id=self.next_id)

    async def send_video_note(self, chat_id: int, video_note: object = None, **kwargs: object) -> SimpleNamespace:
        self.next_id += 1
        self.video_note_sent.append((int(chat_id), str(video_note), dict(kwargs)))
        return SimpleNamespace(message_id=self.next_id)

    async def send_rich_message(self, chat_id: int, rich_message: object = None, **kwargs: object) -> SimpleNamespace:
        self.next_id += 1
        self.rich_sent.append((int(chat_id), rich_message))
        return SimpleNamespace(message_id=self.next_id)

    async def get_custom_emoji_stickers(self, custom_emoji_ids: object = None, **kwargs: object) -> list:
        return []

    async def send_media_group(self, chat_id: int, media: object = None, **kwargs: object) -> list:
        self.next_id += 1
        media_list = list(media or [])  # type: ignore[arg-type]
        self.media_group_sent.append(
            (int(chat_id), [str(getattr(item, "media", "")) for item in media_list], dict(kwargs))
        )
        return [SimpleNamespace(message_id=self.next_id + offset) for offset in range(len(media_list))]


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 4000

    def clear(self) -> None:
        self.calls.clear()

    async def make_request(self, bot_instance: object, method: object, timeout: float = 5, **kwargs: object) -> object:
        self.calls.append(method)
        name = method.__class__.__name__
        if name == "SendPhoto":
            if str(getattr(method, "photo", "")) == "badfile":
                raise TelegramBadRequest(
                    method=method, message="Bad Request: wrong file identifier or caption is too long"
                )
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id, photo=[SimpleNamespace(file_id="chart123")])
        if name == "SendMediaGroup":
            self.next_id += 1
            return [SimpleNamespace(message_id=self.next_id + offset) for offset in range(2)]
        if name in {"SendMessage", "EditMessageText", "EditMessageReplyMarkup", "SendSticker", "CopyMessage", "SendRichMessage"}:
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(self, bot_instance: object, method: object, timeout: float = 5, chunk_size: int = 1024, **kwargs: object) -> None:
        return None

    async def close(self) -> None:
        pass

    def texts(self) -> list[str]:
        return [getattr(m, "text", None) or getattr(m, "caption", None) or "" for m in self.calls]

    def callback_datas(self) -> list[str]:
        out: list[str] = []
        for m in self.calls:
            markup = getattr(m, "reply_markup", None)
            if markup is not None:
                for row in markup.inline_keyboard:
                    for btn in row:
                        if btn.callback_data:
                            out.append(btn.callback_data)
        return out

    def photos(self) -> list[object]:
        return [m for m in self.calls if m.__class__.__name__ == "SendPhoto"]


class TestBroadcastPayload(unittest.TestCase):
    def test_extract_text_with_entities_and_media(self) -> None:
        entity = MessageEntity(type="custom_emoji", offset=0, length=1, custom_emoji_id="12345")
        text_msg = SimpleNamespace(
            text="Привет", entities=[entity], photo=None, video=None, document=None,
            sticker=None, animation=None, forward_from_chat=None, message_id=10,
        )
        payload = extract_broadcast_payload(text_msg)
        self.assertEqual(payload["type"], "text_with_entities")
        self.assertEqual(payload["entities"][0]["custom_emoji_id"], "12345")

        sticker_msg = SimpleNamespace(
            text=None, entities=None, photo=None, video=None, document=None,
            sticker=SimpleNamespace(file_id="sticker123"), animation=None,
            forward_from_chat=None, message_id=11,
        )
        sticker_payload = extract_broadcast_payload(sticker_msg)
        self.assertEqual(sticker_payload["media_type"], "sticker")
        self.assertEqual(sticker_payload["file_id"], "sticker123")

        # Форвард из канала: контент извлекается вручную, channel_copy больше нет.
        forward_msg = SimpleNamespace(
            text=None, entities=None, caption="Канал", caption_entities=[],
            photo=[SimpleNamespace(file_id="chanphoto1")], video=None, document=None, sticker=None,
            animation=None, message_id=55,
            forward_from_chat=SimpleNamespace(type="channel", id=-1001234567890),
            forward_from=None, forward_origin=SimpleNamespace(type="channel"),
        )
        self.assertTrue(is_forwarded(forward_msg))
        forward_payload = extract_broadcast_payload(forward_msg)
        self.assertEqual(forward_payload["type"], "media")
        self.assertEqual(forward_payload["media_type"], "photo")
        self.assertEqual(forward_payload["file_id"], "chanphoto1")
        self.assertEqual(forward_payload["caption"], "Канал")

        # Форвард из ЛС: текст и premium-эмодзи сохраняются, источник игнорируется.
        private_entity = MessageEntity(type="custom_emoji", offset=0, length=1, custom_emoji_id="999")
        private_msg = SimpleNamespace(
            text="Секрет из ЛС", entities=[private_entity], photo=None, video=None, document=None,
            sticker=None, animation=None, caption=None, caption_entities=None, message_id=56,
            forward_from=SimpleNamespace(id=777001), forward_from_chat=None,
            forward_origin=SimpleNamespace(type="user"),
        )
        self.assertTrue(is_forwarded(private_msg))
        private_payload = extract_broadcast_payload(private_msg)
        self.assertEqual(private_payload["type"], "text_with_entities")
        self.assertEqual(private_payload["content"], "Секрет из ЛС")
        self.assertEqual(private_payload["entities"][0]["custom_emoji_id"], "999")

        # Аудио и голосовое из форварда.
        audio_msg = SimpleNamespace(
            text=None, entities=None, caption=None, caption_entities=None,
            photo=None, video=None, document=None, sticker=None, animation=None,
            audio=SimpleNamespace(file_id="audio1"), voice=None, message_id=57,
            forward_from=SimpleNamespace(id=777001), forward_from_chat=None, forward_origin=None,
        )
        audio_payload = extract_broadcast_payload(audio_msg)
        self.assertEqual(audio_payload["media_type"], "audio")
        self.assertEqual(audio_payload["file_id"], "audio1")

        voice_msg = SimpleNamespace(
            text=None, entities=None, caption=None, caption_entities=None,
            photo=None, video=None, document=None, sticker=None, animation=None,
            audio=None, voice=SimpleNamespace(file_id="voice1"), message_id=58,
            forward_from=SimpleNamespace(id=777001), forward_from_chat=None, forward_origin=None,
        )
        voice_payload = extract_broadcast_payload(voice_msg)
        self.assertEqual(voice_payload["media_type"], "voice")
        self.assertEqual(voice_payload["file_id"], "voice1")

    def test_extract_media_caption_entities(self) -> None:
        caption_entity = MessageEntity(type="custom_emoji", offset=0, length=1, custom_emoji_id="4242")
        photo_msg = SimpleNamespace(
            text=None, entities=None, caption="Подпись", caption_entities=[caption_entity],
            photo=[SimpleNamespace(file_id="photo123")], video=None, document=None,
            sticker=None, animation=None, forward_from_chat=None, message_id=12,
        )
        payload = extract_broadcast_payload(photo_msg)
        self.assertEqual(payload["media_type"], "photo")
        self.assertEqual(payload["caption"], "Подпись")
        self.assertEqual(payload["caption_entities"][0]["custom_emoji_id"], "4242")

    def test_forward_copy_source_only_for_channels(self) -> None:
        channel_msg = Message(
            message_id=1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=OWNER, type="private"),
            from_user=User(id=OWNER, is_bot=False, first_name="Owner"),
            forward_origin=MessageOriginChannel(
                type="channel", date=datetime.now(timezone.utc),
                chat=Chat(id=-1001234567890, type="channel"), message_id=42,
            ),
        )
        self.assertEqual(_forward_copy_source(channel_msg), (-1001234567890, 42))

        user_msg = Message(
            message_id=2,
            date=datetime.now(timezone.utc),
            chat=Chat(id=OWNER, type="private"),
            from_user=User(id=OWNER, is_bot=False, first_name="Owner"),
            forward_origin=MessageOriginUser(
                type="user", date=datetime.now(timezone.utc),
                sender_user=User(id=777001, is_bot=False, first_name="Src"),
            ),
        )
        self.assertIsNone(_forward_copy_source(user_msg))

        plain_msg = Message(
            message_id=3,
            date=datetime.now(timezone.utc),
            chat=Chat(id=OWNER, type="private"),
            from_user=User(id=OWNER, is_bot=False, first_name="Owner"),
            text="без форварда",
        )
        self.assertIsNone(_forward_copy_source(plain_msg))

    def test_extract_rich_paid_video_note_and_summary(self) -> None:
        rich = RichMessage.model_validate({"blocks": [
            {"type": "paragraph", "text": [
                "Hello ",
                {"type": "custom_emoji", "custom_emoji_id": "777", "alternative_text": "\U0001f525"},
                {"type": "bold", "text": "world"},
            ]},
            {"type": "list", "items": [
                {"label": "-", "blocks": [{"type": "paragraph", "text": "item one"}], "type": "list_item"},
            ]},
            {"type": "blockquote", "blocks": [{"type": "paragraph", "text": "quoted"}]},
        ]})
        rich_msg = SimpleNamespace(
            rich_message=rich, text=None, photo=None, video=None, document=None, sticker=None,
            animation=None, audio=None, voice=None, video_note=None, paid_media=None,
            live_photo=None, caption=None, caption_entities=None, entities=None, message_id=60,
        )
        payload = extract_broadcast_payload(rich_msg)
        self.assertEqual(payload["type"], "text_with_entities")
        self.assertEqual(payload["content"], "Hello \U0001f525world\n\n- item one\n\nquoted")
        self.assertEqual(payload["entities"][0]["custom_emoji_id"], "777")
        self.assertEqual(payload["entities"][0]["offset"], 6)
        self.assertEqual(payload["entities"][0]["length"], 2)

        paid_msg = SimpleNamespace(
            rich_message=None, text=None, photo=None, video=None, document=None, sticker=None,
            animation=None, audio=None, voice=None, video_note=None,
            paid_media=SimpleNamespace(paid_media=[
                SimpleNamespace(type="photo", photo=[SimpleNamespace(file_id="paidphoto1")]),
            ]),
            live_photo=None, caption="платное", caption_entities=None, entities=None, message_id=61,
        )
        paid_payload = extract_broadcast_payload(paid_msg)
        self.assertEqual(paid_payload["media_type"], "photo")
        self.assertEqual(paid_payload["file_id"], "paidphoto1")

        note_msg = SimpleNamespace(
            rich_message=None, text=None, photo=None, video=None, document=None, sticker=None,
            animation=None, audio=None, voice=None, paid_media=None, live_photo=None,
            video_note=SimpleNamespace(file_id="note1"), caption=None, caption_entities=None,
            entities=None, message_id=62,
        )
        note_payload = extract_broadcast_payload(note_msg)
        self.assertEqual(note_payload["media_type"], "video_note")
        self.assertEqual(note_payload["file_id"], "note1")

        empty_msg = SimpleNamespace(
            rich_message=None, text=None, photo=None, forward_origin=SimpleNamespace(type="chat"),
        )
        self.assertEqual(
            _message_content_summary(empty_msg),
            "origin=chat; заполнено: ничего",
        )

    def test_premium_emoji_remap_and_rich_input_conversion(self) -> None:
        blocks = [
            {"type": "paragraph", "text": [
                "Hi ",
                {"type": "custom_emoji", "custom_emoji_id": "777", "alternative_text": "\U0001f525"},
            ]},
            {"type": "photo", "photo": [
                {"file_id": "small", "file_unique_id": "a", "width": 10, "height": 10},
                {"file_id": "big", "file_unique_id": "b", "width": 100, "height": 100},
            ], "caption": {"text": "cap"}},
        ]
        self.assertEqual(collect_custom_emoji_ids(blocks), ["777"])
        remapped = apply_custom_emoji_mapping(blocks, {"777": "999888"})
        self.assertEqual(remapped[0]["text"][1]["custom_emoji_id"], "999888")
        # Исходная структура не мутируется.
        self.assertEqual(blocks[0]["text"][1]["custom_emoji_id"], "777")

        input_rich = _rich_blocks_to_input(remapped)
        self.assertEqual(input_rich.blocks[0].text[1].custom_emoji_id, "999888")
        self.assertEqual(input_rich.blocks[1].photo.media, "big")

    def test_rich_flatten_leading_newline_keeps_offsets(self) -> None:
        # Регрессия: .strip("\n") после склейки сдвигал entities за обрезанным
        # переводом строки. Ведущий сегмент-разделитель срезается до offsets.
        rich = RichMessage.model_validate({"blocks": [
            {"type": "paragraph", "text": [
                "\n",
                {"type": "custom_emoji", "custom_emoji_id": "777", "alternative_text": "\U0001f525"},
                "hi",
            ]},
        ]})
        rich_msg = SimpleNamespace(
            rich_message=rich, text=None, photo=None, video=None, document=None, sticker=None,
            animation=None, audio=None, voice=None, video_note=None, paid_media=None,
            live_photo=None, caption=None, caption_entities=None, entities=None, message_id=70,
        )
        payload = extract_broadcast_payload(rich_msg)
        self.assertEqual(payload["content"], "\U0001f525hi")
        self.assertEqual(payload["entities"][0]["offset"], 0)
        self.assertEqual(payload["entities"][0]["length"], 2)
        rows = diagnose_custom_emoji(payload["content"], payload["entities"])
        self.assertEqual(rows[0]["fragment"], "\U0001f525")
        self.assertTrue(rows[0]["is_single_unit"])

    def test_diagnose_custom_emoji_utf16_fragments(self) -> None:
        text = "\U0001f525ab\U0001f525cd"
        entities = [
            {"type": "custom_emoji", "offset": 0, "length": 2, "custom_emoji_id": "1"},
            {"type": "custom_emoji", "offset": 4, "length": 2, "custom_emoji_id": "2"},
            {"type": "bold", "offset": 2, "length": 2},
        ]
        rows = diagnose_custom_emoji(text, entities)
        self.assertEqual([row["fragment"] for row in rows], ["\U0001f525", "\U0001f525"])
        self.assertTrue(all(row["is_single_unit"] for row in rows))

        broken = diagnose_custom_emoji(
            text, [{"type": "custom_emoji", "offset": 5, "length": 2, "custom_emoji_id": "9"}]
        )
        self.assertFalse(broken[0]["is_single_unit"])

    def test_custom_emoji_debug_log_env_gated(self) -> None:
        text = "\U0001f525hi"
        entities = [{"type": "custom_emoji", "offset": 0, "length": 2, "custom_emoji_id": "777"}]
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            _log_custom_emoji_debug(text, entities, "test-stage")
        with unittest.mock.patch.dict(os.environ, {"BROADCAST_DEBUG_ENTITIES": "1"}, clear=True):
            with self.assertLogs("broadcast_handlers", level="WARNING") as captured:
                _log_custom_emoji_debug(text, entities, "test-stage")
        joined = "\n".join(captured.output)
        self.assertIn("CUSTOM_EMOJI_DEBUG", joined)
        self.assertIn("stage=test-stage", joined)
        self.assertIn("id=777", joined)

    def test_relay_channel_id_env_parsing(self) -> None:
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            os.environ.pop("RELAY_CHANNEL_ID", None)
            self.assertEqual(_relay_channel_id_from_env(), -1005697738595)
        with unittest.mock.patch.dict(os.environ, {"RELAY_CHANNEL_ID": ""}, clear=True):
            self.assertEqual(_relay_channel_id_from_env(), -1005697738595)
        with unittest.mock.patch.dict(os.environ, {"RELAY_CHANNEL_ID": "0"}, clear=True):
            self.assertIsNone(_relay_channel_id_from_env())
        with unittest.mock.patch.dict(os.environ, {"RELAY_CHANNEL_ID": "garbage"}, clear=True):
            self.assertIsNone(_relay_channel_id_from_env())
        with unittest.mock.patch.dict(os.environ, {"RELAY_CHANNEL_ID": "-100999"}, clear=True):
            self.assertEqual(_relay_channel_id_from_env(), -100999)

    def test_broadcast_chart_png(self) -> None:
        png = generate_broadcast_stats_chart(8, 1, 1)
        self.assertTrue(png.startswith(b"\x89PNG"))


class TestBroadcastWorker(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # Relay выключен по умолчанию в тестах (settings мог подхватить боевой .env
        # при импорте из другого тестового модуля); relay-тесты патчат сами.
        self._prev_relay_channel_id = bh.settings.relay_channel_id
        bh.settings.relay_channel_id = None
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_broadcast_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        self.owner = await repo.create_admin(
            self.conn, tg_user_id=OWNER, display_tag="Владелец", role="owner"
        )
        for tg_id in (USER_A, USER_B, USER_C):
            await repo.ensure_user(self.conn, tg_id)
        await repo.update_user_block_status(self.conn, USER_C, is_blocked=True)

    async def asyncTearDown(self) -> None:
        bh.settings.relay_channel_id = self._prev_relay_channel_id
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_worker_marks_blocked_and_saves_chart(self) -> None:
        self.assertEqual(await repo.count_clean_users(self.conn), 2)
        self.assertEqual(await repo.list_clean_user_tg_ids(self.conn), [USER_A, USER_B])

        payload = {"type": "text", "content": "hello"}
        campaign = await repo.create_broadcast_campaign(
            self.conn,
            owner_id=self.owner["id"],
            total_targets=2,
            is_silent=False,
            payload=payload,
            status="running",
        )
        bot = FakeBot()
        bot.forbidden_for.add(USER_B)

        await process_broadcast_task(bot, campaign["id"], [USER_A, USER_B], payload, False)

        finished = await repo.get_broadcast_campaign_by_id(self.conn, campaign["id"])
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["sent_count"], 1)
        self.assertEqual(finished["blocked_count"], 1)
        self.assertEqual(finished["error_count"], 0)
        self.assertEqual(finished["stats_image_file_id"], "chart-file-id")

        blocked_user = await repo.get_user_by_tg_id(self.conn, USER_B)
        self.assertEqual(blocked_user["is_bot_blocked"], 1)
        self.assertEqual(await repo.list_clean_user_tg_ids(self.conn), [USER_A])

    async def test_worker_media_preserves_caption_entities(self) -> None:
        payload = {
            "type": "media",
            "media_type": "photo",
            "file_id": "photo123",
            "caption": "Подпись",
            "caption_entities": [
                {"type": "custom_emoji", "offset": 0, "length": 1, "custom_emoji_id": "4242"}
            ],
        }
        campaign = await repo.create_broadcast_campaign(
            self.conn,
            owner_id=self.owner["id"],
            total_targets=1,
            is_silent=True,
            payload=payload,
            status="running",
        )
        bot = FakeBot()
        await process_broadcast_task(bot, campaign["id"], [USER_A], payload, True)

        media_calls = [kw for kw in bot.photo_kwargs if kw.get("caption_entities")]
        self.assertEqual(len(media_calls), 1)
        delivered = media_calls[0]["caption_entities"]
        self.assertEqual(delivered[0].custom_emoji_id, "4242")
        finished = await repo.get_broadcast_campaign_by_id(self.conn, campaign["id"])
        self.assertEqual(finished["sent_count"], 1)
        self.assertEqual(finished["stats_image_file_id"], "chart-file-id")

    async def test_worker_delivers_audio_and_voice(self) -> None:
        bot = FakeBot()
        audio_payload = {"type": "media", "media_type": "audio", "file_id": "audio1", "caption": "Трек"}
        audio_campaign = await repo.create_broadcast_campaign(
            self.conn, owner_id=self.owner["id"], total_targets=1,
            is_silent=False, payload=audio_payload, status="running",
        )
        await process_broadcast_task(bot, int(audio_campaign["id"]), [USER_A], audio_payload, False)
        self.assertEqual(bot.audio_sent[0][0], USER_A)
        self.assertEqual(bot.audio_sent[0][1], "audio1")
        self.assertEqual(bot.audio_sent[0][2]["caption"], "Трек")

        voice_payload = {"type": "media", "media_type": "voice", "file_id": "voice1", "caption": None}
        voice_campaign = await repo.create_broadcast_campaign(
            self.conn, owner_id=self.owner["id"], total_targets=1,
            is_silent=True, payload=voice_payload, status="running",
        )
        await process_broadcast_task(bot, int(voice_campaign["id"]), [USER_A], voice_payload, True)
        self.assertEqual(bot.voice_sent[0][0], USER_A)
        self.assertEqual(bot.voice_sent[0][1], "voice1")
        self.assertTrue(bot.voice_sent[0][2]["disable_notification"])

    async def test_worker_delivers_video_note(self) -> None:
        bot = FakeBot()
        payload = {"type": "media", "media_type": "video_note", "file_id": "note1", "caption": None}
        campaign = await repo.create_broadcast_campaign(
            self.conn, owner_id=self.owner["id"], total_targets=1,
            is_silent=False, payload=payload, status="running",
        )
        await process_broadcast_task(bot, int(campaign["id"]), [USER_A], payload, False)
        self.assertEqual(bot.video_note_sent[0][0], USER_A)
        self.assertEqual(bot.video_note_sent[0][1], "note1")

    async def test_worker_delivers_rich_message(self) -> None:
        bot = FakeBot()
        rich = RichMessage.model_validate({"blocks": [
            {"type": "paragraph", "text": [
                "Rich ",
                {"type": "custom_emoji", "custom_emoji_id": "555", "alternative_text": "\U0001f525"},
            ]},
        ]})
        payload = {
            "type": "rich_message",
            "rich_blocks": rich.model_dump(mode="json").get("blocks") or [],
        }
        campaign = await repo.create_broadcast_campaign(
            self.conn, owner_id=self.owner["id"], total_targets=1,
            is_silent=False, payload=payload, status="running",
        )
        await process_broadcast_task(bot, int(campaign["id"]), [USER_A], payload, False)
        self.assertEqual(bot.rich_sent[0][0], USER_A)
        sent_rich = bot.rich_sent[0][1]
        self.assertEqual(sent_rich.blocks[0].text[1].custom_emoji_id, "555")
        finished = await repo.get_broadcast_campaign_by_id(self.conn, int(campaign["id"]))
        self.assertEqual(finished["sent_count"], 1)

    async def test_payload_sqlite_roundtrip_preserves_custom_emoji(self) -> None:
        payload = {
            "type": "text_with_entities",
            "content": "\U0001f525ab\U0001f525cd",
            "entities": [
                {"type": "custom_emoji", "offset": 0, "length": 2, "custom_emoji_id": "111"},
                {"type": "custom_emoji", "offset": 4, "length": 2, "custom_emoji_id": "222"},
            ],
        }
        campaign_id = await self._make_campaign(payload)
        stored = await repo.get_broadcast_campaign_by_id(self.conn, campaign_id)
        restored = json.loads(stored["message_payload"])
        self.assertEqual(restored["content"], payload["content"])
        self.assertEqual(
            [
                (e["type"], e["offset"], e["length"], e["custom_emoji_id"])
                for e in restored["entities"]
            ],
            [
                ("custom_emoji", 0, 2, "111"),
                ("custom_emoji", 4, 2, "222"),
            ],
        )
        rows = diagnose_custom_emoji(restored["content"], restored["entities"])
        self.assertTrue(all(row["is_single_unit"] for row in rows))
        # Десериализация обратно в MessageEntity не теряет поля.
        from aiogram.types import MessageEntity as _ME

        rebuilt = [_ME(**entity) for entity in restored["entities"]]
        self.assertEqual(
            [(e.type, e.offset, e.length, e.custom_emoji_id) for e in rebuilt],
            [("custom_emoji", 0, 2, "111"), ("custom_emoji", 4, 2, "222")],
        )

    async def test_worker_send_kwargs_no_parse_mode_with_entities(self) -> None:
        bot = FakeBot()
        payload = {
            "type": "text_with_entities",
            "content": "\U0001f525hi",
            "entities": [
                {"type": "custom_emoji", "offset": 0, "length": 2, "custom_emoji_id": "777"}
            ],
        }
        campaign_id = await self._make_campaign(payload)
        await process_broadcast_task(bot, campaign_id, [USER_A], payload, False)
        self.assertEqual(bot.sent, [(USER_A, "\U0001f525hi")])
        self.assertNotIn("parse_mode", bot.last_send_kwargs)
        sent_entities = bot.last_send_kwargs.get("entities") or []
        self.assertEqual(sent_entities[0].custom_emoji_id, "777")
        self.assertEqual((sent_entities[0].offset, sent_entities[0].length), (0, 2))

    async def test_worker_plain_fallback_on_unparseable_entities(self) -> None:
        bot = FakeBot()
        bot.parse_fail_ids.add("badparse")
        payload = {
            "type": "text_with_entities",
            "content": "plain survives",
            "entities": [
                {"type": "custom_emoji", "offset": 0, "length": 5, "custom_emoji_id": "badparse"}
            ],
        }
        campaign = await repo.create_broadcast_campaign(
            self.conn, owner_id=self.owner["id"], total_targets=1,
            is_silent=False, payload=payload, status="running",
        )
        await process_broadcast_task(bot, int(campaign["id"]), [USER_A], payload, False)
        self.assertEqual(bot.sent, [(USER_A, "plain survives")])
        finished = await repo.get_broadcast_campaign_by_id(self.conn, int(campaign["id"]))
        self.assertEqual(finished["sent_count"], 1)
        self.assertEqual(finished["error_count"], 0)

    async def test_worker_delivers_media_group(self) -> None:
        bot = FakeBot()
        payload = {
            "type": "media_group",
            "items": [
                {"media_type": "photo", "file_id": "p1", "caption": "Альбом",
                 "caption_entities": [
                     {"type": "custom_emoji", "offset": 0, "length": 1, "custom_emoji_id": "777"}
                 ]},
                {"media_type": "photo", "file_id": "p2", "caption": None, "caption_entities": []},
            ],
        }
        campaign = await repo.create_broadcast_campaign(
            self.conn, owner_id=self.owner["id"], total_targets=1,
            is_silent=True, payload=payload, status="running",
        )
        await process_broadcast_task(bot, int(campaign["id"]), [USER_A], payload, True)
        self.assertEqual(bot.media_group_sent[0][0], USER_A)
        self.assertEqual(bot.media_group_sent[0][1], ["p1", "p2"])
        self.assertTrue(bot.media_group_sent[0][2]["disable_notification"])
        finished = await repo.get_broadcast_campaign_by_id(self.conn, int(campaign["id"]))
        self.assertEqual(finished["sent_count"], 1)

    async def _make_campaign(self, payload: dict, total: int = 1) -> int:
        campaign = await repo.create_broadcast_campaign(
            self.conn, owner_id=self.owner["id"], total_targets=total,
            is_silent=False, payload=payload, status="running",
        )
        return int(campaign["id"])

    async def test_recipient_queue_claim_idempotent_and_recovery(self) -> None:
        campaign_id = await self._make_campaign({"type": "text", "content": "x"}, total=2)
        self.assertEqual(
            await repo.enqueue_broadcast_recipients(self.conn, campaign_id, [USER_A, USER_B]), 2
        )
        # Повторная постановка идемпотентна (UNIQUE broadcast+recipient).
        self.assertEqual(
            await repo.enqueue_broadcast_recipients(self.conn, campaign_id, [USER_A, USER_B]), 0
        )
        claimed_a = await repo.claim_broadcast_recipient(self.conn, campaign_id, USER_A)
        self.assertIsNotNone(claimed_a)
        # Второй worker не может захватить уже sending-получателя.
        self.assertIsNone(await repo.claim_broadcast_recipient(self.conn, campaign_id, USER_A))
        await repo.mark_broadcast_recipient_sent(self.conn, int(claimed_a["id"]), 4242)
        # После sent повторная отправка после рестарта невозможна.
        self.assertIsNone(await repo.claim_broadcast_recipient(self.conn, campaign_id, USER_A))

        claimed_b = await repo.claim_broadcast_recipient(self.conn, campaign_id, USER_B)
        self.assertIsNotNone(claimed_b)
        await repo._execute(
            self.conn,
            "UPDATE broadcast_recipients SET started_at = datetime('now', '-10 minutes') WHERE id = ?",
            int(claimed_b["id"]),
        )
        self.assertEqual(
            await repo.recover_stuck_broadcast_recipients(self.conn, campaign_id, older_than_minutes=5),
            1,
        )
        self.assertIsNotNone(await repo.claim_broadcast_recipient(self.conn, campaign_id, USER_B))
        counts = await repo.count_broadcast_recipients_by_status(self.conn, campaign_id)
        self.assertEqual(counts["sent"], 1)
        self.assertEqual(counts["sending"], 1)

    async def test_worker_retry_after_then_succeeds(self) -> None:
        bot = FakeBot()
        bot.retry_after_once_for.add(USER_A)
        payload = {"type": "text", "content": "hi"}
        campaign_id = await self._make_campaign(payload)
        await process_broadcast_task(bot, campaign_id, [USER_A], payload, False)
        self.assertEqual(bot.sent, [(USER_A, "hi")])
        counts = await repo.count_broadcast_recipients_by_status(self.conn, campaign_id)
        self.assertEqual(counts["sent"], 1)
        self.assertEqual(counts.get("failed", 0), 0)

    async def test_worker_network_retries_then_succeeds(self) -> None:
        bot = FakeBot()
        bot.network_fail_remaining[USER_A] = 2
        payload = {"type": "text", "content": "hi"}
        campaign_id = await self._make_campaign(payload)
        await process_broadcast_task(bot, campaign_id, [USER_A], payload, False)
        self.assertEqual(bot.sent, [(USER_A, "hi")])
        counts = await repo.count_broadcast_recipients_by_status(self.conn, campaign_id)
        self.assertEqual(counts["sent"], 1)

    async def test_worker_copy_failure_falls_back_to_reconstruct(self) -> None:
        bot = FakeBot()
        bot.copy_fail = True
        payload = {
            "type": "message_copy",
            "source_chat_id": OWNER,
            "source_message_id": 55,
            "fallback": {"type": "text", "content": "fallback text"},
        }
        campaign_id = await self._make_campaign(payload)
        await process_broadcast_task(bot, campaign_id, [USER_A], payload, False)
        self.assertEqual(bot.sent, [(USER_A, "fallback text")])
        counts = await repo.count_broadcast_recipients_by_status(self.conn, campaign_id)
        self.assertEqual(counts["sent"], 1)

    async def test_worker_placeholder_when_copy_and_no_fallback(self) -> None:
        bot = FakeBot()
        bot.copy_fail = True
        payload = {
            "type": "message_copy",
            "source_chat_id": OWNER,
            "source_message_id": 55,
        }
        campaign_id = await self._make_campaign(payload)
        await process_broadcast_task(bot, campaign_id, [USER_A], payload, False)
        self.assertEqual(bot.sent, [(USER_A, "[Медиа недоступно]")])
        counts = await repo.count_broadcast_recipients_by_status(self.conn, campaign_id)
        self.assertEqual(counts["skipped"], 1)
        finished = await repo.get_broadcast_campaign_by_id(self.conn, campaign_id)
        self.assertEqual(finished["sent_count"], 0)
        self.assertEqual(finished["error_count"], 0)

    async def test_premium_safe_copy_success(self) -> None:
        bot = FakeBot()
        payload = {
            "type": "message_copy",
            "source_chat_id": OWNER,
            "source_message_id": 55,
            "message_kind": "text",
            "text": "hi",
            "entities": [],
        }
        sent = await send_premium_safe_message(bot, USER_A, payload, is_silent=True)
        self.assertIsNotNone(getattr(sent, "message_id", None))
        self.assertEqual(bot.sent, [])

    async def test_premium_safe_protected_copy_reconstructs_photo(self) -> None:
        bot = FakeBot()
        bot.copy_fail = True
        bot.copy_fail_message = "Bad Request: can't copy protected content"
        payload = {
            "type": "message_copy",
            "source_chat_id": OWNER,
            "source_message_id": 56,
            "message_kind": "photo",
            "file_id": "ph1",
            "caption": "cap",
            "caption_entities": [],
        }
        await send_premium_safe_message(bot, USER_A, payload)
        self.assertEqual(bot.photos, [(USER_A, "ph1")])

    async def test_premium_safe_parse_fail_plain_fallback(self) -> None:
        bot = FakeBot()
        bot.parse_fail_ids.add("badparse")
        payload = {
            "message_kind": "text",
            "text": "plain survives",
            "entities": [
                {"type": "custom_emoji", "offset": 0, "length": 5, "custom_emoji_id": "badparse"}
            ],
        }
        await send_premium_safe_message(bot, USER_A, payload)
        self.assertEqual(bot.sent, [(USER_A, "plain survives")])

    async def test_relay_publishes_once_and_forwards(self) -> None:
        relay_id = -1005697738595
        bot = FakeBot()
        payload = {
            "type": "text_with_entities",
            "content": "\U0001f525hi",
            "entities": [
                {"type": "custom_emoji", "offset": 0, "length": 2, "custom_emoji_id": "777"}
            ],
        }
        with unittest.mock.patch.object(bh.settings, "relay_channel_id", relay_id):
            await send_broadcast_message(bot, USER_A, payload)
            await send_broadcast_message(bot, USER_B, payload)
        relay_publishes = [entry for entry in bot.sent if entry[0] == relay_id]
        self.assertEqual(relay_publishes, [(relay_id, "\U0001f525hi")])
        self.assertEqual(len(bot.forward_calls), 2)
        self.assertEqual(bot.forward_calls[0]["from_chat_id"], relay_id)
        self.assertEqual(bot.forward_calls[0]["chat_id"], USER_A)
        self.assertEqual(bot.forward_calls[1]["chat_id"], USER_B)
        self.assertEqual(bot.forward_calls[0]["message_ids"], bot.forward_calls[1]["message_ids"])
        self.assertIn("relay_published_message_id", payload)

    async def test_relay_forward_fail_copies_from_relay(self) -> None:
        relay_id = -1005697738595
        bot = FakeBot()
        bot.forward_fail = True
        payload = {"type": "text", "content": "hello relay"}
        with unittest.mock.patch.object(bh.settings, "relay_channel_id", relay_id):
            await send_broadcast_message(bot, USER_A, payload)
        self.assertEqual(len(bot.copy_calls), 1)
        self.assertEqual(bot.copy_calls[0]["from_chat_id"], relay_id)
        self.assertEqual(bot.copy_calls[0]["chat_id"], USER_A)

    async def test_worker_relay_integration_keeps_post(self) -> None:
        relay_id = -1005697738595
        bot = FakeBot()
        payload = {"type": "text", "content": "relay integration"}
        campaign_id = await self._make_campaign(payload)
        with unittest.mock.patch.object(bh.settings, "relay_channel_id", relay_id):
            await process_broadcast_task(bot, campaign_id, [USER_A], payload, False)
        self.assertEqual(len(bot.forward_calls), 1)
        self.assertEqual(bot.forward_calls[0]["chat_id"], USER_A)
        published_id = payload.get("relay_published_message_id")
        self.assertIsNotNone(published_id)
        # Служебный пост остаётся в канале (виден при живой проверке), не удаляется.
        self.assertEqual(bot.delete_calls, [])
        finished = await repo.get_broadcast_campaign_by_id(self.conn, campaign_id)
        self.assertEqual(finished["sent_count"], 1)

    async def test_relay_via_settings_argument(self) -> None:
        relay_id = -1005697738595
        bot = FakeBot()
        payload = {"type": "text", "content": "via settings arg"}
        fake_settings = SimpleNamespace(relay_channel_id=relay_id)
        await send_broadcast_message(bot, USER_A, payload, fake_settings)
        self.assertEqual(len(bot.forward_calls), 1)
        self.assertEqual(bot.forward_calls[0]["from_chat_id"], relay_id)
        self.assertIn((relay_id, "via settings arg"), bot.sent)


class TestBroadcastDispatcher(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._prev_relay_channel_id = bh.settings.relay_channel_id
        bh.settings.relay_channel_id = None
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_broadcast_route_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        await repo.ensure_user(self.conn, USER_A)
        blocked = await repo.ensure_user(self.conn, USER_B)
        await repo.update_user_block_status(self.conn, USER_B, is_blocked=True)
        self.session = MockSession()
        self.bot = Bot(token="123456789:AAEtesttesttesttesttesttesttest", session=self.session)
        for router_obj in (owner_router, summons_router, admin_panel_router, rp_router, moderation_router, admin_router, user_router):
            try:
                object.__setattr__(router_obj, "_parent_router", None)
            except Exception:
                try:
                    router_obj.parent_router = None
                except Exception:
                    pass
        # broadcast router is attached by build_dispatcher via main imports
        self.dp = build_dispatcher()
        self.seq = {"u": 6000, "m": 0, "c": 0}

    async def asyncTearDown(self) -> None:
        bh.settings.relay_channel_id = self._prev_relay_channel_id
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _user(self, uid: int) -> User:
        return User(id=uid, is_bot=False, first_name="User")

    def _message(self, mid: int, chat_id: int, uid: int, text: str | None = None, entities: list[MessageEntity] | None = None) -> Message:
        return Message(
            message_id=mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=self._user(uid),
            text=text,
            entities=entities or [],
        )

    async def _callback(self, uid: int, data: str) -> None:
        self.seq["u"] += 1
        self.seq["c"] += 1
        self.seq["m"] += 1
        cb = CallbackQuery(
            id=f"bcast-{self.seq['c']}",
            from_user=self._user(uid),
            chat_instance="ci",
            data=data,
            message=self._message(self.seq["m"], uid, uid, "panel"),
        )
        await self.dp.feed_update(self.bot, Update(update_id=self.seq["u"], callback_query=cb))

    async def _pm(self, uid: int, text: str, entities: list[MessageEntity] | None = None) -> None:
        self.seq["u"] += 1
        self.seq["m"] += 1
        msg = self._message(self.seq["m"], uid, uid, text, entities=entities)
        await self.dp.feed_update(self.bot, Update(update_id=self.seq["u"], message=msg))

    async def test_full_broadcast_flow_and_history_chart(self) -> None:
        self.session.clear()
        await self._callback(OWNER, "broadcast:start")
        joined = "\n".join(self.session.texts())
        self.assertIn("Все чистые пользователи (1 чел.)", joined)

        await self._callback(OWNER, "broadcast:confirm_audience")
        entity = MessageEntity(type="custom_emoji", offset=0, length=1, custom_emoji_id="777")
        self.session.clear()
        await self._pm(OWNER, "🔥", entities=[entity])
        self.assertIn("broadcast:launch", self.session.callback_datas())

        await self._callback(OWNER, "broadcast:launch")
        await asyncio.sleep(1.2)
        campaigns = await repo.list_broadcast_campaigns(self.conn, limit=5)
        self.assertEqual(len(campaigns), 1)
        campaign = campaigns[0]
        self.assertEqual(campaign["status"], "completed")
        self.assertEqual(campaign["sent_count"], 1)
        self.assertEqual(campaign["stats_image_file_id"], "chart123")

        # Primary path: серверная копия сообщения владельца (entities внутри копии).
        delivered = [
            m for m in self.session.calls
            if m.__class__.__name__ == "CopyMessage" and getattr(m, "chat_id", None) == USER_A
        ]
        self.assertTrue(delivered)
        self.assertEqual(delivered[0].from_chat_id, OWNER)

        self.session.clear()
        await self._callback(OWNER, "broadcast:history")
        self.assertIn("message_copy", "\n".join(self.session.texts()))
        self.assertIn(f"broadcast:stats:{campaign['id']}", self.session.callback_datas())

        self.session.clear()
        await self._callback(OWNER, f"broadcast:stats:{campaign['id']}")
        photos = self.session.photos()
        self.assertTrue(photos)
        self.assertEqual(str(photos[0].photo), "chart123")

    async def test_silent_toggle_and_non_owner_denied(self) -> None:
        # Обычный пользователь не открывает рассылку: фильтр IsOwnerFilter молча отсекает.
        self.session.clear()
        await self._callback(USER_A, "broadcast:start")
        joined = "\n".join(self.session.texts())
        self.assertNotIn("Все чистые пользователи", joined)

        # Владелец: /silent переключает флаг туда-обратно в composing_content.
        await self._callback(OWNER, "broadcast:start")
        await self._callback(OWNER, "broadcast:confirm_audience")
        self.session.clear()
        await self._pm(OWNER, "/silent")
        self.assertIn("без звука включён", "\n".join(self.session.texts()))
        self.session.clear()
        await self._pm(OWNER, "/silent")
        self.assertIn("без звука выключен", "\n".join(self.session.texts()))

    async def test_forwarded_private_message_flow(self) -> None:
        # Владелец пересылает ЛС-сообщение с custom emoji: источник игнорируется,
        # контент извлекается, получатель видит текст от имени бота.
        await self._callback(OWNER, "broadcast:start")
        await self._callback(OWNER, "broadcast:confirm_audience")
        self.session.clear()
        self.seq["u"] += 1
        self.seq["m"] += 1
        entity = MessageEntity(type="custom_emoji", offset=0, length=1, custom_emoji_id="31337")
        forwarded = Message(
            message_id=self.seq["m"],
            date=datetime.now(timezone.utc),
            chat=Chat(id=OWNER, type="private"),
            from_user=self._user(OWNER),
            text="🔥",
            entities=[entity],
            forward_origin=MessageOriginUser(
                type="user", date=datetime.now(timezone.utc), sender_user=self._user(777001)
            ),
        )
        await self.dp.feed_update(self.bot, Update(update_id=self.seq["u"], message=forwarded))
        self.assertIn("broadcast:launch", self.session.callback_datas())

        await self._callback(OWNER, "broadcast:launch")
        await asyncio.sleep(1.2)
        delivered = [
            m for m in self.session.calls
            if m.__class__.__name__ == "CopyMessage" and getattr(m, "chat_id", None) == USER_A
        ]
        self.assertTrue(delivered)
        self.assertEqual(delivered[0].from_chat_id, OWNER)
        self.assertEqual(delivered[0].message_id, forwarded.message_id)

    async def test_empty_channel_forward_uses_copy_fallback(self) -> None:
        # Форвард канала без полей контента: прямое извлечение пусто, срабатывает
        # copy_message-фолбэк (копия в чат владельца = предпросмотр), воркер шлёт копию.
        await self._callback(OWNER, "broadcast:start")
        await self._callback(OWNER, "broadcast:confirm_audience")
        self.session.clear()
        self.seq["u"] += 1
        self.seq["m"] += 1
        forwarded = Message(
            message_id=self.seq["m"],
            date=datetime.now(timezone.utc),
            chat=Chat(id=OWNER, type="private"),
            from_user=self._user(OWNER),
            forward_origin=MessageOriginChannel(
                type="channel", date=datetime.now(timezone.utc),
                chat=Chat(id=-1001234567890, type="channel"), message_id=42,
            ),
        )
        await self.dp.feed_update(self.bot, Update(update_id=self.seq["u"], message=forwarded))
        self.assertIn("broadcast:launch", self.session.callback_datas())
        preview_copies = [
            m for m in self.session.calls
            if m.__class__.__name__ == "CopyMessage" and getattr(m, "chat_id", None) == OWNER
        ]
        self.assertTrue(preview_copies)
        self.assertEqual(preview_copies[0].from_chat_id, -1001234567890)
        self.assertEqual(preview_copies[0].message_id, 42)

        await self._callback(OWNER, "broadcast:launch")
        await asyncio.sleep(1.2)
        delivered_copies = [
            m for m in self.session.calls
            if m.__class__.__name__ == "CopyMessage" and getattr(m, "chat_id", None) == USER_A
        ]
        self.assertTrue(delivered_copies)
        campaigns = await repo.list_broadcast_campaigns(self.conn, limit=5)
        self.assertEqual(campaigns[0]["status"], "completed")
        self.assertEqual(campaigns[0]["sent_count"], 1)

    async def test_forwarded_photo_preview_failure_falls_back_to_copy(self) -> None:
        # Форвард фото, чей file_id превью отправить не может (как PIAR-пост со
        # скрина): вместо «Не удалось показать предпросмотр» — фолбэк на
        # серверную копию исходного сообщения, рассылка уходит копией.
        await self._callback(OWNER, "broadcast:start")
        await self._callback(OWNER, "broadcast:confirm_audience")
        self.session.clear()
        self.seq["u"] += 1
        self.seq["m"] += 1
        forwarded_id = self.seq["m"]
        forwarded = Message(
            message_id=forwarded_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=OWNER, type="private"),
            from_user=self._user(OWNER),
            photo=[PhotoSize(file_id="badfile", file_unique_id="u1", width=100, height=100)],
            caption="Длинная подпись поста",
            forward_origin=MessageOriginUser(
                type="user", date=datetime.now(timezone.utc), sender_user=self._user(777001)
            ),
        )
        await self.dp.feed_update(self.bot, Update(update_id=self.seq["u"], message=forwarded))
        joined = "\n".join(self.session.texts())
        self.assertNotIn("Не удалось показать предпросмотр", joined)
        self.assertIn("broadcast:launch", self.session.callback_datas())

        await self._callback(OWNER, "broadcast:launch")
        await asyncio.sleep(1.2)
        delivered_copies = [
            m for m in self.session.calls
            if m.__class__.__name__ == "CopyMessage" and getattr(m, "chat_id", None) == USER_A
        ]
        self.assertTrue(delivered_copies)
        self.assertEqual(delivered_copies[0].from_chat_id, OWNER)
        self.assertEqual(delivered_copies[0].message_id, forwarded_id)
        campaigns = await repo.list_broadcast_campaigns(self.conn, limit=5)
        self.assertEqual(campaigns[0]["status"], "completed")
        self.assertEqual(campaigns[0]["sent_count"], 1)

    async def test_forwarded_rich_message_flow(self) -> None:
        # Rich-пост (text=None, контент в rich_message): primary — серверная
        # копия из чата владельца, rich-пересборка с паком — фолбэк воркера.
        await self._callback(OWNER, "broadcast:start")
        await self._callback(OWNER, "broadcast:confirm_audience")
        self.session.clear()
        self.seq["u"] += 1
        self.seq["m"] += 1
        forwarded_id = self.seq["m"]
        rich = RichMessage.model_validate({"blocks": [
            {"type": "paragraph", "text": [
                "Rich ",
                {"type": "custom_emoji", "custom_emoji_id": "555", "alternative_text": "\U0001f525"},
                "post",
            ]},
        ]})
        forwarded = Message(
            message_id=forwarded_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=OWNER, type="private"),
            from_user=self._user(OWNER),
            rich_message=rich,
            forward_origin=MessageOriginUser(
                type="user", date=datetime.now(timezone.utc), sender_user=self._user(777001)
            ),
        )
        await self.dp.feed_update(self.bot, Update(update_id=self.seq["u"], message=forwarded))
        self.assertIn("broadcast:launch", self.session.callback_datas())

        await self._callback(OWNER, "broadcast:launch")
        await asyncio.sleep(1.2)
        delivered_rich = [
            m for m in self.session.calls
            if m.__class__.__name__ == "CopyMessage" and getattr(m, "chat_id", None) == USER_A
        ]
        self.assertTrue(delivered_rich)
        self.assertEqual(delivered_rich[0].from_chat_id, OWNER)
        campaigns = await repo.list_broadcast_campaigns(self.conn, limit=5)
        self.assertEqual(campaigns[0]["status"], "completed")
        self.assertEqual(campaigns[0]["sent_count"], 1)

    async def test_forwarded_album_flow(self) -> None:
        # Альбом форвардом: сообщения копятся буфером, превью — альбомом,
        # launch рассылает send_media_group целиком.
        await self._callback(OWNER, "broadcast:start")
        await self._callback(OWNER, "broadcast:confirm_audience")
        self.session.clear()
        for offset, file_id in enumerate(("albumphoto1", "albumphoto2")):
            self.seq["u"] += 1
            self.seq["m"] += 1
            album_message = Message(
                message_id=self.seq["m"],
                date=datetime.now(timezone.utc),
                chat=Chat(id=OWNER, type="private"),
                from_user=self._user(OWNER),
                photo=[PhotoSize(file_id=file_id, file_unique_id=f"u{offset}", width=100, height=100)],
                caption="Подпись альбома" if offset == 0 else None,
                media_group_id="album1",
                forward_origin=MessageOriginUser(
                    type="user", date=datetime.now(timezone.utc), sender_user=self._user(777001)
                ),
            )
            await self.dp.feed_update(
                self.bot, Update(update_id=self.seq["u"], message=album_message)
            )
        await asyncio.sleep(1.6)
        self.assertIn("broadcast:launch", self.session.callback_datas())

        await self._callback(OWNER, "broadcast:launch")
        await asyncio.sleep(1.8)
        delivered = [
            m for m in self.session.calls
            if m.__class__.__name__ == "SendMediaGroup" and getattr(m, "chat_id", None) == USER_A
        ]
        self.assertTrue(delivered)
        media_ids = [str(item.media) for item in delivered[0].media]
        self.assertEqual(media_ids, ["albumphoto1", "albumphoto2"])
        campaigns = await repo.list_broadcast_campaigns(self.conn, limit=5)
        self.assertEqual(campaigns[0]["status"], "completed")
        self.assertEqual(campaigns[0]["sent_count"], 1)


class TestBroadcastRateLimiter(unittest.IsolatedAsyncioTestCase):
    async def test_per_chat_and_global_intervals(self) -> None:
        limiter = _BroadcastRateLimiter(global_per_sec=1000.0, per_chat_per_sec=10.0)
        await limiter.acquire(111)
        started = time.monotonic()
        await limiter.acquire(222)
        # Другой чат не ждёт per-chat интервал (только глобальный, ~1 мс).
        self.assertLess(time.monotonic() - started, 0.09)
        started = time.monotonic()
        await limiter.acquire(111)
        # Тот же чат ждёт ~0.1 c интервала per-chat.
        self.assertGreaterEqual(time.monotonic() - started, 0.09)


class TestMediaGroupBuffer(unittest.IsolatedAsyncioTestCase):
    async def test_buffer_debounces_and_sorts_album(self) -> None:
        completed: list[tuple[list[int], object]] = []

        async def on_complete(messages: list, context: object) -> None:
            completed.append(([int(m.message_id) for m in messages], context))

        buffer = MediaGroupBuffer(timeout=0.2, on_complete=on_complete)
        plain = SimpleNamespace(chat=SimpleNamespace(id=111), media_group_id=None, message_id=99)
        self.assertFalse(await buffer.add(plain))

        for mid in (30, 10, 20):
            message = SimpleNamespace(
                chat=SimpleNamespace(id=111), media_group_id="mg1", message_id=mid,
            )
            self.assertTrue(await buffer.add(message, context={"state": "ctx"}))
        await asyncio.sleep(0.6)
        self.assertEqual(completed, [([10, 20, 30], {"state": "ctx"})])


class TestBroadcastMigrationOnOldDb(unittest.IsolatedAsyncioTestCase):
    """Регрессия: старая БД без is_bot_blocked должна мигрировать, а не падать на индексе."""

    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_broadcast_mig_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        import aiosqlite

        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "tg_user_id INTEGER UNIQUE NOT NULL)"
            )
            await conn.execute("INSERT INTO users (tg_user_id) VALUES (555001)")
            await conn.commit()

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_old_users_table_migrates(self) -> None:
        conn = await database.init_db(self.db_path)
        await database.create_tables(conn)

        columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(users)")).fetchall()}
        self.assertIn("is_bot_blocked", columns)
        indexes = {
            row[0]
            for row in await (
                await conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_users_not_blocked'"
                )
            ).fetchall()
        }
        self.assertIn("idx_users_not_blocked", indexes)
        tables = {
            row[0]
            for row in await (
                await conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='broadcast_campaigns'"
                )
            ).fetchall()
        }
        self.assertIn("broadcast_campaigns", tables)
        # Миграция не потеряла существующего пользователя и он считается «чистым».
        self.assertEqual(await repo.count_clean_users(conn), 1)
        self.assertEqual(await repo.list_clean_user_tg_ids(conn), [555001])


if __name__ == "__main__":
    unittest.main()
