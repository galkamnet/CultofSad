"""Тесты пересылки медиа-вложений пользователей в админ-группу."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111,222")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.fsm.context import FSMContext  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.fsm.storage.base import StorageKey  # noqa: E402
from aiogram.types import Chat, User  # noqa: E402


import database  # noqa: E402
import repositories as repo  # noqa: E402
from config import settings  # noqa: E402
from handlers import (  # noqa: E402
    MessageContent,
    _display_name,
    _is_file_too_big,
    _send_content,
    _user_name_prefix,
    extract_message_content,
    user_first_ticket_message,
    user_followup_message,
)

USER_TG = 6101
ADMIN_GROUP_ID = -10061001


class ScriptedSession(BaseSession):
    def __init__(self, *, fail_methods: set[str] | None = None) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.fail_methods = fail_methods or set()

    async def make_request(self, bot_instance, method, timeout=5, **kwargs):
        name = type(method).__name__
        self.calls.append(method)
        if name in self.fail_methods:
            raise RuntimeError("Bad Request: file is too big")
        if name in {
            "SendMessage",
            "EditMessageText",
            "AnswerCallbackQuery",
            "DeleteMessage",
        }:
            return SimpleNamespace(message_id=7000 + len(self.calls))
        return True

    async def stream_content(self, *args, **kwargs):
        return None

    async def close(self):
        pass

    def named(self, name: str) -> list[object]:
        return [call for call in self.calls if type(call).__name__ == name]

    def clear(self) -> None:
        self.calls.clear()

    def texts_to(self, chat_id: int) -> list[str]:
        return [
            str(getattr(call, "text", "") or "")
            for call in self.named("SendMessage")
            if int(getattr(call, "chat_id", 0)) == int(chat_id)
        ]


class MediaForwardingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self._saved_owner_ids = settings.owner_ids
        self._saved_admin_group_id = settings.admin_group_id
        self._saved_database_path = settings.database_path
        self.tmpdir = tempfile.mkdtemp(prefix="cult_media_test_")
        db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(db_path)
        settings.database_path = str(db_path)
        settings.admin_group_id = ADMIN_GROUP_ID
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self.user = await repo.ensure_user(self.conn, USER_TG)
        self.category = await repo.get_category_by_slug(self.conn, "support")

        self.session = ScriptedSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)

    async def asyncTearDown(self) -> None:
        settings.owner_ids = self._saved_owner_ids
        settings.admin_group_id = self._saved_admin_group_id
        settings.database_path = self._saved_database_path
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- хелперы/типы ---

    def test_extract_all_media_types(self) -> None:
        base = dict(
            text=None,
            caption="CAPTION",
        )
        cases = {
            "photo": SimpleNamespace(
                photo=[SimpleNamespace(file_id="PHOTO_SMALL"), SimpleNamespace(file_id="PHOTO_LARGE")],
                **base,
            ),
            "video": SimpleNamespace(video=SimpleNamespace(file_id="VIDEO"), **base),
            "video_note": SimpleNamespace(video_note=SimpleNamespace(file_id="NOTE"), **base),
            "animation": SimpleNamespace(animation=SimpleNamespace(file_id="GIF"), **base),
            "voice": SimpleNamespace(voice=SimpleNamespace(file_id="VOICE"), **base),
            "sticker": SimpleNamespace(sticker=SimpleNamespace(file_id="STICKER"), **base),
            "document": SimpleNamespace(document=SimpleNamespace(file_id="DOC"), **base),
        }
        for kind, message in cases.items():
            content = extract_message_content(message)
            self.assertIsNotNone(content)
            self.assertEqual(content.kind, kind)
            self.assertEqual(content.caption, "CAPTION")
            self.assertIsNotNone(content.media_file_id)

    def test_name_prefix_uses_first_name_only(self) -> None:
        message = SimpleNamespace(
            from_user=User(
                id=USER_TG,
                is_bot=False,
                first_name="Ivan",
                last_name="Petrov",
                username="secret_username",
            )
        )
        self.assertEqual(_display_name(message), "Ivan")
        self.assertEqual(_user_name_prefix(message), "Ivan\n")
        self.assertNotIn("secret_username", _user_name_prefix(message))
        self.assertNotIn("Petrov", _user_name_prefix(message))

    def test_file_too_big_detection(self) -> None:
        self.assertTrue(_is_file_too_big(RuntimeError("Bad Request: file is too big")))
        self.assertTrue(_is_file_too_big(RuntimeError("FILE_TOO_BIG")))
        self.assertFalse(_is_file_too_big(RuntimeError("Bad Request: chat not found")))

    async def test_send_content_all_media_types(self) -> None:
        cases = {
            "photo": ("SendPhoto", "PHOTO"),
            "video": ("SendVideo", "VIDEO"),
            "voice": ("SendVoice", "VOICE"),
            "video_note": ("SendVideoNote", "NOTE"),
            "animation": ("SendAnimation", "GIF"),
            "sticker": ("SendSticker", "STICKER"),
            "document": ("SendDocument", "DOC"),
        }
        for kind, (method_name, file_id) in cases.items():
            self.session.clear()
            content = MessageContent(
                kind=kind,
                media_file_id=file_id,
                caption="CAPTION",
            )
            await _send_content(
                self.bot,
                ADMIN_GROUP_ID,
                content,
                prefix="Ivan\n",
            )
            calls = self.session.named(method_name)
            self.assertEqual(len(calls), 1, kind)
            if kind in {"video_note", "sticker"}:
                # У video_note/sticker нет caption в send-методе:
                # подпись уходит отдельным текстовым сообщением.
                self.assertIsNone(getattr(calls[0], "caption", None))
                texts = "\n".join(self.session.texts_to(ADMIN_GROUP_ID))
                self.assertIn("Ivan\nCAPTION", texts)
            else:
                self.assertEqual(str(calls[0].caption or ""), "Ivan\nCAPTION", kind)

    async def test_send_content_video_note_and_sticker_caption_split(self) -> None:
        for kind, file_id in (("video_note", "NOTE"), ("sticker", "STICKER")):
            self.session.clear()
            content = MessageContent(kind=kind, media_file_id=file_id, caption="CAPTION")
            await _send_content(self.bot, ADMIN_GROUP_ID, content, prefix="Ivan\n")
            self.assertEqual(len(self.session.named("SendMessage")), 1, kind)
            # Проверяем конкретный медиа-метод.
            expected = {
                "video_note": "SendVideoNote",
                "sticker": "SendSticker",
            }[kind]
            self.assertEqual(len(self.session.named(expected)), 1, kind)

    # --- первый тикет: файл слишком большой ---

    async def test_first_ticket_file_too_big_quiet_refusal(self) -> None:
        self.session = ScriptedSession(fail_methods={"SendPhoto"})
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        state = FSMContext(
            MemoryStorage(),
            StorageKey(bot_id=self.bot.id, chat_id=USER_TG, user_id=USER_TG),
        )
        await state.set_data(
            {"category_id": int(self.category["id"]), "category_name": "Support"}
        )

        answers: list[str] = []

        async def answer(text: str, **kwargs) -> SimpleNamespace:
            answers.append(text)
            return SimpleNamespace(message_id=8000 + len(answers))

        message = SimpleNamespace(
            message_id=9001,
            from_user=User(
                id=USER_TG,
                is_bot=False,
                first_name="Ivan",
                last_name="Petrov",
                username="secret",
            ),
            chat=Chat(id=USER_TG, type="private"),
            text=None,
            caption=None,
            photo=[SimpleNamespace(file_id="BIG_PHOTO")],
            video=None,
            video_note=None,
            animation=None,
            voice=None,
            sticker=None,
            document=None,
            answer=answer,
        )

        await user_first_ticket_message(message, state, self.bot)

        self.assertTrue(
            any("слишком большой" in text for text in answers),
            answers,
        )
        self.assertFalse(any("secret" in text for text in answers))

        cursor = await self.conn.execute(
            "SELECT status FROM tickets WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (int(self.user["id"]),),
        )
        row = await cursor.fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "closed")
        self.assertTrue(self.session.named("DeleteMessage"))

    async def test_followup_file_too_big_quiet_refusal(self) -> None:
        ticket = await repo.create_ticket(
            self.conn,
            user_id=int(self.user["id"]),
            category_id=int(self.category["id"]),
        )
        self.session = ScriptedSession(fail_methods={"SendPhoto"})
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)

        answers: list[str] = []

        async def answer(text: str, **kwargs) -> SimpleNamespace:
            answers.append(text)
            return SimpleNamespace(message_id=8600 + len(answers))

        message = SimpleNamespace(
            message_id=9201,
            from_user=User(id=USER_TG, is_bot=False, first_name="Ivan"),
            chat=Chat(id=USER_TG, type="private"),
            text=None,
            caption=None,
            photo=[SimpleNamespace(file_id="BIG_PHOTO")],
            video=None,
            video_note=None,
            animation=None,
            voice=None,
            sticker=None,
            document=None,
            answer=answer,
        )

        await user_followup_message(message, self.bot)

        self.assertTrue(any("слишком большой" in text for text in answers), answers)
        self.assertTrue(self.session.named("DeleteMessage"))
        updated = await repo.get_ticket_details(self.conn, int(ticket["id"]))
        self.assertEqual(str(updated["status"]), "open")

    async def test_insert_animation_and_video_note(self) -> None:
        ticket = await repo.create_ticket(
            self.conn,
            user_id=int(self.user["id"]),
            category_id=int(self.category["id"]),
        )
        for kind, file_id in (("animation", "GIF_ID"), ("video_note", "NOTE_ID")):
            message_id = await repo.insert_message(
                self.conn,
                ticket_id=int(ticket["id"]),
                sender_type="user",
                tg_chat_id=USER_TG,
                tg_message_id=7700 + len(kind),
                kind=kind,
                media_file_id=file_id,
            )
            self.assertGreater(message_id, 0)
        cursor = await self.conn.execute(
            "SELECT kind, media_file_id FROM messages WHERE ticket_id = ? ORDER BY id",
            (int(ticket["id"]),),
        )
        rows = await cursor.fetchall()
        self.assertEqual([row[0] for row in rows], ["animation", "video_note"])

    async def test_first_ticket_confirmation_has_no_inline_button(self) -> None:
        state = FSMContext(
            MemoryStorage(),
            StorageKey(bot_id=self.bot.id, chat_id=USER_TG, user_id=USER_TG),
        )
        await state.set_data(
            {"category_id": int(self.category["id"]), "category_name": "Support"}
        )

        answers: list[tuple[str, dict]] = []

        async def answer(text: str, **kwargs) -> SimpleNamespace:
            answers.append((text, kwargs))
            return SimpleNamespace(message_id=8500 + len(answers))

        message = SimpleNamespace(
            message_id=9101,
            from_user=User(id=USER_TG, is_bot=False, first_name="Ivan"),
            chat=Chat(id=USER_TG, type="private"),
            text="Привет",
            caption=None,
            photo=None,
            video=None,
            video_note=None,
            animation=None,
            voice=None,
            sticker=None,
            document=None,
            answer=answer,
        )

        await user_first_ticket_message(message, state, self.bot)

        group_texts = "\n".join(self.session.texts_to(ADMIN_GROUP_ID))
        self.assertIn("Ivan\nПривет", group_texts)
        self.assertTrue(
            any("Ваш запрос принят" in text for text, _ in answers),
            answers,
        )
        self.assertFalse(
            any("Ответ придёт сюда" in text for text, _ in answers),
            answers,
        )
        confirmation_text, confirmation_kwargs = next(
            (text, kwargs) for text, kwargs in answers if "Ваш запрос принят" in text
        )
        ticket = await repo.get_latest_open_ticket_for_user(self.conn, self.user["id"])
        self.assertIsNotNone(ticket)
        self.assertIn(f"#{ticket['public_ref']}", confirmation_text)
        self.assertEqual(confirmation_text.count(f"#{ticket['public_ref']}"), 1)
        self.assertNotIn("Reply", confirmation_text)
        self.assertNotIn("Карточка", confirmation_text)
        self.assertIsNone(confirmation_kwargs.get("reply_markup"))


if __name__ == "__main__":
    unittest.main()