"""Тесты Shadow Mode: подписки, история, ретрансляция и отключение."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.exceptions import TelegramForbiddenError  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    Message,
    PhotoSize,
    Update,
    User,
)

import database  # noqa: E402
import repositories as repo  # noqa: E402
from config import settings  # noqa: E402
from main import build_dispatcher  # noqa: E402
from shadow_handlers import run_shadow_cycle  # noqa: E402

OWNER_TG = 1001
CO_OWNER_TG = 1002
ADMIN_TG = 1003
USER_TG = 2001
GROUP_ID = -1001234567890
CARD_ID_BASE = 900000


class RecordingSession(BaseSession):
    def __init__(self, forbidden: set[int] | None = None) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.forbidden = set(forbidden or [])
        self.fail_chats: set[int] = set()
        self.next_id = 7000

    async def make_request(self, bot_instance, method, timeout=5, **kwargs):
        self.calls.append(method)
        name = type(method).__name__
        if name == "SendMessage" and int(getattr(method, "chat_id", 0)) in self.forbidden:
            raise TelegramForbiddenError(method, "bot was blocked")
        if name == "SendMessage" and int(getattr(method, "chat_id", 0)) in self.fail_chats:
            raise RuntimeError("simulated send failure")
        if name in {
            "SendMessage",
            "SendPhoto",
            "SendVideo",
            "SendDocument",
            "SendSticker",
            "SendVoice",
            "EditMessageText",
            "EditMessageReplyMarkup",
            "AnswerCallbackQuery",
        }:
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(self, *args, **kwargs):
        return None

    async def close(self):
        pass

    def clear(self) -> None:
        self.calls.clear()

    def texts_to(self, chat_id: int) -> list[str]:
        return [
            str(getattr(call, "text", "") or "")
            for call in self.calls
            if type(call).__name__ == "SendMessage"
            and int(getattr(call, "chat_id", 0)) == int(chat_id)
        ]

    def all_texts(self) -> list[str]:
        return [
            str(getattr(call, "text", "") or "")
            for call in self.calls
            if type(call).__name__ == "SendMessage"
        ]

    def media_to(self, chat_id: int) -> list[object]:
        return [
            call
            for call in self.calls
            if type(call).__name__ in {"SendPhoto", "SendVideo", "SendDocument"}
            and int(getattr(call, "chat_id", 0)) == int(chat_id)
        ]


class ShadowModeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self._saved_owner_ids = settings.owner_ids
        settings.owner_ids = [OWNER_TG]
        self.tmpdir = tempfile.mkdtemp(prefix="cult_shadow_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)

        self.owner = await repo.create_admin(
            self.conn, tg_user_id=OWNER_TG, display_tag="Owner", role="owner"
        )
        self.co_owner = await repo.create_admin(
            self.conn, tg_user_id=CO_OWNER_TG, display_tag="CoOwner", role="co_owner"
        )
        self.admin = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="Admin", role="admin"
        )
        self.user = await repo.ensure_user(self.conn, USER_TG)
        self.category = await repo.get_category_by_slug(self.conn, "support")
        self._seq = 0
        self._msg_seq = 0

        self.session = RecordingSession()
        self.bot = Bot(
            token="123456789:test-token-for-imports", session=self.session
        )
        self.dp = build_dispatcher()

    async def asyncTearDown(self) -> None:
        settings.owner_ids = self._saved_owner_ids
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- helpers ---

    async def _new_ticket(self, *, ref: str | None = None, status: str = "open") -> dict:
        self._seq += 1
        ticket = await repo.create_ticket(
            self.conn,
            user_id=int(self.user["id"]),
            category_id=int(self.category["id"]),
            public_ref=ref or f"t_shadow{self._seq:04d}",
        )
        ticket_id = int(ticket["id"])
        if status != "open":
            await self.conn.execute(
                "UPDATE tickets SET status = ? WHERE id = ?", (status, ticket_id)
            )
            await self.conn.commit()
        return await repo.get_ticket_details(self.conn, ticket_id)

    async def _add_message(
        self,
        ticket_id: int,
        sender_type: str,
        text: str | None,
        *,
        admin_id: int | None = None,
        tag: str | None = None,
        kind: str = "text",
        media_file_id: str | None = None,
        caption: str | None = None,
    ) -> int:
        self._msg_seq += 1
        await self.conn.execute(
            """
            INSERT INTO messages (
                ticket_id, sender_type, sender_admin_id, sender_tag_snapshot,
                tg_chat_id, tg_message_id, kind, text, caption, media_file_id,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (
                int(ticket_id),
                sender_type,
                admin_id,
                tag,
                USER_TG,
                50000 + self._msg_seq,
                kind,
                text,
                caption,
                media_file_id,
            ),
        )
        await self.conn.commit()
        return self._msg_seq

    async def _assign_admin(self, ticket_id: int, admin_id: int) -> None:
        await self.conn.execute(
            """
            UPDATE tickets
            SET assigned_admin_id = ?, status = 'in_progress'
            WHERE id = ?
            """,
            (int(admin_id), int(ticket_id)),
        )
        await self.conn.commit()

    async def _add_admin_category(self, admin_id: int, category_id: int) -> None:
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO admin_categories (admin_id, category_id)
            VALUES (?, ?)
            """,
            (int(admin_id), int(category_id)),
        )
        await self.conn.commit()

    async def _pm(
        self,
        text: str,
        user_id: int,
        *,
        chat_id: int | None = None,
        chat_type: str = "private",
        reply_to: Message | None = None,
    ) -> Message:
        self._seq += 1
        message = Message(
            message_id=self._seq,
            date=datetime.now(timezone.utc),
            chat=Chat(id=int(chat_id or user_id), type=chat_type),
            from_user=User(id=int(user_id), is_bot=False, first_name="User"),
            text=text,
            reply_to_message=reply_to,
        )
        bound = message.as_(self.bot)
        await self.dp.feed_update(self.bot, Update(update_id=self._seq, message=bound))
        return bound

    async def _callback(
        self,
        data: str,
        user_id: int,
        *,
        chat_id: int | None = None,
        chat_type: str = "private",
    ) -> CallbackQuery:
        self._seq += 1
        message = Message(
            message_id=self._seq,
            date=datetime.now(timezone.utc),
            chat=Chat(id=int(chat_id or user_id), type=chat_type),
            from_user=User(id=int(user_id), is_bot=False, first_name="Admin"),
            text="card",
        )
        callback = CallbackQuery(
            id=f"cb-{self._seq}",
            from_user=User(id=int(user_id), is_bot=False, first_name="Admin"),
            chat_instance="chat-instance",
            data=data,
            message=message,
        )
        bound = callback.as_(self.bot)
        await self.dp.feed_update(self.bot, Update(update_id=self._seq, callback_query=bound))
        return bound

    async def _enable(self, ref: str, user_id: int = OWNER_TG) -> None:
        await self._pm(f"/shadow {ref}", user_id)

    async def _watcher_count(self, ticket_id: int) -> int:
        return len(await repo.list_shadow_watchers(self.conn, ticket_id))

    # --- tests ---

    async def test_shadow_schema_table_and_indexes(self) -> None:
        cursor = await self.conn.execute("PRAGMA table_info(ticket_shadow_watchers)")
        columns = {row[1] for row in await cursor.fetchall()}
        self.assertTrue(
            {"id", "ticket_id", "watcher_tg_id", "created_at"}.issubset(columns)
        )
        cursor = await self.conn.execute("PRAGMA index_list(ticket_shadow_watchers)")
        indexes = {row[1] for row in await cursor.fetchall()}
        self.assertIn("idx_shadow_ticket", indexes)
        self.assertIn("idx_shadow_watcher_unique", indexes)

    async def test_shadow_migration_adds_column_and_dedupes(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0018")
        ticket_id = int(ticket["id"])
        await self.conn.execute("DROP TABLE ticket_shadow_watchers")
        await self.conn.execute(
            """
            CREATE TABLE ticket_shadow_watchers (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id     INTEGER NOT NULL,
                watcher_tg_id INTEGER NOT NULL,
                FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
            )
            """
        )
        await self.conn.executemany(
            "INSERT INTO ticket_shadow_watchers (ticket_id, watcher_tg_id) VALUES (?, ?)",
            [
                (ticket_id, OWNER_TG),
                (ticket_id, OWNER_TG),
                (ticket_id, CO_OWNER_TG),
            ],
        )
        await self.conn.commit()

        await database.create_tables(self.conn)

        cursor = await self.conn.execute("PRAGMA table_info(ticket_shadow_watchers)")
        self.assertIn("created_at", {row[1] for row in await cursor.fetchall()})
        cursor = await self.conn.execute(
            "SELECT watcher_tg_id FROM ticket_shadow_watchers WHERE ticket_id = ? ORDER BY id",
            (ticket_id,),
        )
        watchers = [int(row[0]) for row in await cursor.fetchall()]
        self.assertEqual(watchers, [OWNER_TG, CO_OWNER_TG])
        cursor = await self.conn.execute("PRAGMA index_list(ticket_shadow_watchers)")
        indexes = {row[1] for row in await cursor.fetchall()}
        self.assertIn("idx_shadow_watcher_unique", indexes)

    async def test_shadow_settings_owner_allowed_inactive_admin_denied(self) -> None:
        settings.owner_ids = [OWNER_TG, 3001]
        ticket = await self._new_ticket(ref="t_shadow0019")
        await self._enable(ticket["public_ref"], 3001)
        self.assertEqual(await self._watcher_count(int(ticket["id"])), 1)

        inactive = await repo.create_admin(
            self.conn,
            tg_user_id=1004,
            display_tag="Inactive",
            role="co_owner",
        )
        self.assertIsNotNone(await repo.set_admin_active(self.conn, int(inactive["id"]), False))
        self.session.clear()
        await self._enable(ticket["public_ref"], 1004)
        self.assertEqual(await self._watcher_count(int(ticket["id"])), 1)
        self.assertTrue(
            any("Нет доступа" in text for text in self.session.texts_to(1004))
        )

    async def test_admin_panel_close_notifies_and_cleans(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0020")
        ticket_id = int(ticket["id"])
        await self._assign_admin(ticket_id, int(self.admin["id"]))
        await self._add_admin_category(int(self.admin["id"]), int(self.category["id"]))
        await self._enable(ticket["public_ref"])

        self.session.clear()
        await self._callback(
            f"ap:confirm_close:{ticket_id}", ADMIN_TG, chat_id=ADMIN_TG
        )

        self.assertEqual(await self._watcher_count(ticket_id), 0)
        texts = self.session.texts_to(OWNER_TG)
        self.assertTrue(
            any(
                f"👁 [#{ticket['public_ref']}] Тикет закрыт. Наблюдение завершено." in text
                for text in texts
            )
        )

    async def test_shadow_enable_owner_history_and_no_notifications(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0001")
        await self.conn.execute(
            "UPDATE tickets SET assigned_admin_id = ? WHERE id = ?",
            (int(self.admin["id"]), int(ticket["id"])),
        )
        await self.conn.commit()
        await self._add_message(int(ticket["id"]), "user", "Вопрос один")
        await self._add_message(
            int(ticket["id"]),
            "admin",
            "Ответ один",
            admin_id=int(self.admin["id"]),
            tag="Admin",
        )
        self.session.clear()

        await self._enable(f"#{ticket['public_ref']}")

        self.assertEqual(await self._watcher_count(int(ticket["id"])), 1)
        rows = await repo.list_shadow_watchers(self.conn, int(ticket["id"]))
        self.assertEqual(rows, [OWNER_TG])

        texts = self.session.texts_to(OWNER_TG)
        self.assertEqual(len(texts), 1)
        history = texts[0]
        self.assertIn("👁 Shadow Mode включён для тикета #t_shadow0001", history)
        self.assertIn("Категория: Поддержка", history)
        self.assertIn("Статус: open", history)
        self.assertIn("Ответственный: #Admin", history)
        self.assertIn("👤 Пользователь:", history)
        self.assertIn("Вопрос один", history)
        self.assertIn("🛡 #Admin:", history)
        self.assertIn("Ответ один", history)
        self.assertIn("/unshadow t_shadow0001", history)

        # Включение не уведомляет пользователя и админа.
        self.assertEqual(
            {int(getattr(call, "chat_id", 0)) for call in self.session.calls},
            {OWNER_TG},
        )

    async def test_shadow_co_owner_allowed_admin_and_user_denied(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0002")
        await self._enable(ticket["public_ref"], CO_OWNER_TG)
        self.assertEqual(await self._watcher_count(int(ticket["id"])), 1)

        self.session.clear()
        await self._enable(ticket["public_ref"], ADMIN_TG)
        self.assertEqual(await self._watcher_count(int(ticket["id"])), 1)
        self.assertTrue(
            any("Нет доступа" in text for text in self.session.texts_to(ADMIN_TG))
        )

        self.session.clear()
        await self._enable(ticket["public_ref"], USER_TG)
        self.assertEqual(await self._watcher_count(int(ticket["id"])), 1)
        self.assertTrue(
            any("Нет доступа" in text for text in self.session.texts_to(USER_TG))
        )

    async def test_shadow_group_hint_and_missing_closed(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0003")
        self.session.clear()
        await self._pm(
            f"/shadow {ticket['public_ref']}",
            OWNER_TG,
            chat_id=GROUP_ID,
            chat_type="supergroup",
        )
        self.assertEqual(await self._watcher_count(int(ticket["id"])), 0)
        self.assertTrue(
            any("только в личных сообщениях" in text for text in self.session.all_texts())
        )

        self.session.clear()
        await self._pm("/shadow t_not_exists", OWNER_TG)
        self.assertTrue(
            any("Тикет не найден или уже закрыт" in text for text in self.session.all_texts())
        )

        await self.conn.execute(
            "UPDATE tickets SET status = 'closed' WHERE id = ?", (int(ticket["id"]),)
        )
        await self.conn.commit()
        self.session.clear()
        await self._pm(f"/shadow {ticket['public_ref']}", OWNER_TG)
        self.assertEqual(await self._watcher_count(int(ticket["id"])), 0)
        self.assertTrue(
            any("Тикет не найден или уже закрыт" in text for text in self.session.all_texts())
        )

    async def test_shadow_accepts_numeric_id(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0004")
        await self._pm(f"/shadow {int(ticket['id'])}", OWNER_TG)
        self.assertEqual(await self._watcher_count(int(ticket["id"])), 1)

    async def test_shadow_long_history_is_split(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0005")
        ticket_id = int(ticket["id"])
        for index in range(30):
            await self._add_message(
                ticket_id,
                "user",
                f"MSG{index:03d} " + ("x" * 110),
            )
        self.session.clear()

        await self._enable(ticket["public_ref"])

        texts = self.session.texts_to(OWNER_TG)
        self.assertGreater(len(texts), 1)
        for text in texts:
            self.assertLessEqual(len(text), 4096)
        self.assertTrue(texts[0].startswith("👁 Shadow Mode включён"))
        combined = "\n".join(texts)
        for index in range(30):
            self.assertIn(f"MSG{index:03d}", combined)

    async def test_shadow_history_just_over_chunk_splits(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0023")
        await self._add_message(
            int(ticket["id"]),
            "user",
            "A" * 3600,
        )
        self.session.clear()

        await self._enable(ticket["public_ref"])

        texts = self.session.texts_to(OWNER_TG)
        self.assertGreater(len(texts), 1)
        for text in texts:
            self.assertLessEqual(len(text), 4096)
        self.assertIn("A" * 100, "\n".join(texts))

    async def test_shadow_history_sticker_voice(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0024")
        ticket_id = int(ticket["id"])
        await self._add_message(
            ticket_id,
            "user",
            None,
            kind="sticker",
            media_file_id="STICKER_FILE_ID",
            caption="STICKER_CAPTION",
        )
        await self._add_message(
            ticket_id,
            "admin",
            None,
            admin_id=int(self.admin["id"]),
            tag="Admin",
            kind="voice",
            media_file_id="VOICE_FILE_ID",
            caption="VOICE_CAPTION",
        )
        self.session.clear()

        await self._enable(ticket["public_ref"])

        media_names = [type(call).__name__ for call in self.session.calls]
        self.assertIn("SendSticker", media_names)
        self.assertIn("SendVoice", media_names)
        texts = "\n".join(self.session.texts_to(OWNER_TG))
        self.assertIn("STICKER_CAPTION", texts)
        self.assertIn("VOICE_CAPTION", texts)
        self.assertIn("👤 Пользователь:", texts)
        self.assertIn("🛡 #Admin:", texts)

    async def test_messages_kind_migration_adds_voice_sticker(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0025")
        ticket_id = int(ticket["id"])
        await self._add_message(ticket_id, "user", "Старое сообщение")

        cursor = await self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
        )
        current_sql = (await cursor.fetchone())[0]
        old_sql = current_sql.replace(", 'voice', 'sticker'", "")
        self.assertNotIn("'voice'", old_sql)
        cursor = await self.conn.execute("PRAGMA table_info(messages)")
        columns = [str(row[1]) for row in await cursor.fetchall()]
        quoted = ", ".join('"' + c.replace('"', '""') + '"' for c in columns)

        old_table_sql = old_sql.replace(
            'CREATE TABLE "messages"', 'CREATE TABLE "messages_old"', 1
        )
        old_table_sql = old_table_sql.replace(
            "CREATE TABLE messages", "CREATE TABLE messages_old", 1
        )
        await self.conn.execute(old_table_sql)
        await self.conn.execute(
            f"INSERT INTO messages_old ({quoted}) SELECT {quoted} FROM messages"
        )
        await self.conn.execute("DROP TABLE messages")
        await self.conn.execute("ALTER TABLE messages_old RENAME TO messages")
        await self.conn.commit()

        await database.create_tables(self.conn)

        cursor = await self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
        )
        migrated_sql = (await cursor.fetchone())[0]
        self.assertIn("'voice'", migrated_sql)
        self.assertIn("'sticker'", migrated_sql)
        cursor = await self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE ticket_id = ?", (ticket_id,)
        )
        self.assertEqual(int((await cursor.fetchone())[0]), 1)

        await self.conn.execute(
            """
            INSERT INTO messages (ticket_id, sender_type, tg_chat_id, tg_message_id, kind, text)
            VALUES (?, 'system', ?, ?, 'voice', 'после миграции')
            """,
            (ticket_id, USER_TG, 999999),
        )
        await self.conn.commit()

    async def test_shadow_history_media(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0006")
        ticket_id = int(ticket["id"])
        await self._add_message(ticket_id, "user", "Текст перед медиа")
        await self._add_message(
            ticket_id,
            "user",
            None,
            kind="photo",
            media_file_id="PHOTO_FILE_ID",
            caption="ФОТО_ПОДПИСЬ",
        )
        await self._add_message(
            ticket_id,
            "admin",
            None,
            admin_id=int(self.admin["id"]),
            tag="Admin",
            kind="document",
            media_file_id="DOC_FILE_ID",
            caption="ДОК_ПОДПИСЬ",
        )
        self.session.clear()

        await self._enable(ticket["public_ref"])

        media = self.session.media_to(OWNER_TG)
        self.assertEqual(len(media), 2)
        photos = [call for call in media if type(call).__name__ == "SendPhoto"]
        documents = [call for call in media if type(call).__name__ == "SendDocument"]
        self.assertEqual(len(photos), 1)
        self.assertEqual(len(documents), 1)
        self.assertIn("👤 Пользователь:", str(photos[0].caption))
        self.assertIn("ФОТО_ПОДПИСЬ", str(photos[0].caption))
        self.assertIn("🛡 #Admin:", str(documents[0].caption))
        self.assertIn("ДОК_ПОДПИСЬ", str(documents[0].caption))

        call_order = [type(call).__name__ for call in self.session.calls]
        self.assertLess(
            call_order.index("SendMessage"),
            call_order.index("SendPhoto"),
        )
        self.assertLess(
            call_order.index("SendPhoto"),
            call_order.index("SendDocument"),
        )

    async def test_shadow_relay_user_followup(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0007")
        await self._enable(ticket["public_ref"])
        self.session.clear()

        await self._pm("Новый вопрос пользователя", USER_TG)

        watcher_texts = self.session.texts_to(OWNER_TG)
        self.assertTrue(
            any(
                f"👁 [#{ticket['public_ref']}] 👤 Пользователь:" in text
                and "Новый вопрос пользователя" in text
                for text in watcher_texts
            )
        )
        for chat_id in (USER_TG, ADMIN_TG):
            for text in self.session.texts_to(chat_id):
                self.assertNotIn("👁 [", text)

    async def test_shadow_relays_media_from_user(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0008")
        await self._enable(ticket["public_ref"])
        self.session.clear()

        self._seq += 1
        message = Message(
            message_id=self._seq,
            date=datetime.now(timezone.utc),
            chat=Chat(id=USER_TG, type="private"),
            from_user=User(id=USER_TG, is_bot=False, first_name="User"),
            photo=[
                PhotoSize(
                    file_id="USER_PHOTO_FILE_ID",
                    file_unique_id="USER_PHOTO_UNIQUE",
                    width=10,
                    height=10,
                )
            ],
        )
        await self.dp.feed_update(
            self.bot, Update(update_id=self._seq, message=message.as_(self.bot))
        )

        media = self.session.media_to(OWNER_TG)
        self.assertEqual(len(media), 1)
        self.assertEqual(type(media[0]).__name__, "SendPhoto")
        self.assertIn("👤 Пользователь:", str(media[0].caption))

    async def test_shadow_relay_admin_reply(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0009")
        ticket_id = int(ticket["id"])
        await self._assign_admin(ticket_id, int(self.admin["id"]))
        await self._add_admin_category(int(self.admin["id"]), int(self.category["id"]))
        await self._enable(ticket["public_ref"])
        self.session.clear()

        card_id = CARD_ID_BASE + ticket_id
        await repo.insert_group_mapping(
            self.conn,
            ticket_id=ticket_id,
            group_chat_id=GROUP_ID,
            group_message_id=card_id,
        )
        reply_to = Message(
            message_id=card_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(id=USER_TG, is_bot=False, first_name="User"),
            text="card",
        )
        await self._pm(
            "Ответ админа",
            ADMIN_TG,
            chat_id=GROUP_ID,
            chat_type="supergroup",
            reply_to=reply_to,
        )

        watcher_texts = self.session.texts_to(OWNER_TG)
        self.assertTrue(
            any(
                f"👁 [#{ticket['public_ref']}] 🛡 #Admin:" in text
                and "Ответ админа" in text
                for text in watcher_texts
            )
        )
        for chat_id in (USER_TG, ADMIN_TG):
            for text in self.session.texts_to(chat_id):
                self.assertNotIn("👁 [", text)

    async def test_shadow_observer_message_does_not_enter_ticket(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0010")
        await self._enable(ticket["public_ref"])
        before = await self._count_messages(int(ticket["id"]))
        self.session.clear()

        await self._pm("Сообщение наблюдателя", OWNER_TG)

        after = await self._count_messages(int(ticket["id"]))
        self.assertEqual(before, after)
        self.assertTrue(
            any("режиме наблюдения" in text for text in self.session.texts_to(OWNER_TG))
        )
        for chat_id in (USER_TG, ADMIN_TG):
            for text in self.session.texts_to(chat_id):
                self.assertNotIn("Сообщение наблюдателя", text)

    async def test_unshadow_single_and_all(self) -> None:
        ticket_one = await self._new_ticket(ref="t_shadow0011")
        ticket_two = await self._new_ticket(ref="t_shadow0012")
        await self._enable(ticket_one["public_ref"])
        await self._enable(ticket_two["public_ref"])
        self.assertEqual(
            await self._watcher_count(int(ticket_one["id"])), 1
        )
        self.assertEqual(
            await self._watcher_count(int(ticket_two["id"])), 1
        )

        self.session.clear()
        await self._pm(f"/unshadow #{ticket_one['public_ref']}", OWNER_TG)
        self.assertEqual(await self._watcher_count(int(ticket_one["id"])), 0)
        self.assertEqual(await self._watcher_count(int(ticket_two["id"])), 1)
        self.assertEqual(
            self.session.texts_to(OWNER_TG),
            [f"👁 Shadow Mode для тикета #{ticket_one['public_ref']} отключён."],
        )

        self.session.clear()
        await self._pm("/unshadow all", OWNER_TG)
        self.assertEqual(await self._watcher_count(int(ticket_two["id"])), 0)
        self.assertEqual(
            self.session.texts_to(OWNER_TG),
            ["Отключено наблюдений: 1."],
        )

    async def test_unshadow_no_arguments_counts_all(self) -> None:
        ticket_one = await self._new_ticket(ref="t_shadow0013")
        ticket_two = await self._new_ticket(ref="t_shadow0014")
        await self._enable(ticket_one["public_ref"])
        await self._enable(ticket_two["public_ref"])
        self.session.clear()

        await self._pm("/unshadow", OWNER_TG)

        self.assertEqual(await self._watcher_count(int(ticket_one["id"])), 0)
        self.assertEqual(await self._watcher_count(int(ticket_two["id"])), 0)
        self.assertEqual(
            self.session.texts_to(OWNER_TG),
            ["Отключено наблюдений: 2."],
        )

    async def test_unshadow_no_subscriptions_reports_zero(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0021")
        self.session.clear()

        await self._pm("/unshadow", OWNER_TG)

        self.assertEqual(await self._watcher_count(int(ticket["id"])), 0)
        self.assertEqual(
            self.session.texts_to(OWNER_TG),
            ["Отключено наблюдений: 0."],
        )

    async def test_shadow_cycle_closes_and_cleans(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0015")
        await self._enable(ticket["public_ref"])
        closed = await repo.close_ticket_with_reason(
            self.conn, int(ticket["id"]), "inactive_timeout"
        )
        self.assertIsNotNone(closed)
        await self.conn.commit()
        self.session.clear()

        await run_shadow_cycle(self.bot)

        self.assertEqual(await self._watcher_count(int(ticket["id"])), 0)
        texts = self.session.texts_to(OWNER_TG)
        self.assertTrue(
            any(
                f"👁 [#{ticket['public_ref']}] Тикет закрыт. Наблюдение завершено." in text
                for text in texts
            )
        )

    async def test_close_cleans_watcher_when_notification_fails(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0022")
        await self._enable(ticket["public_ref"])
        closed = await repo.close_ticket_with_reason(
            self.conn, int(ticket["id"]), "inactive_timeout"
        )
        self.assertIsNotNone(closed)
        await self.conn.commit()
        self.session.clear()
        self.session.fail_chats.add(OWNER_TG)

        await run_shadow_cycle(self.bot)

        self.assertEqual(await self._watcher_count(int(ticket["id"])), 0)

    async def test_manual_close_callback_notifies_and_cleans(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0016")
        ticket_id = int(ticket["id"])
        await self._assign_admin(ticket_id, int(self.admin["id"]))
        await self._add_admin_category(int(self.admin["id"]), int(self.category["id"]))
        await self._enable(ticket["public_ref"])

        self.session.clear()
        await self._callback(f"ticket:close:{ticket_id}", ADMIN_TG, chat_id=GROUP_ID)

        self.assertEqual(await self._watcher_count(ticket_id), 0)
        texts = self.session.texts_to(OWNER_TG)
        self.assertTrue(
            any(
                f"👁 [#{ticket['public_ref']}] Тикет закрыт. Наблюдение завершено." in text
                for text in texts
            )
        )

    async def test_forbidden_watcher_removed_and_other_notified(self) -> None:
        ticket = await self._new_ticket(ref="t_shadow0017")
        ticket_id = int(ticket["id"])
        self.session.forbidden.add(OWNER_TG)

        await self._enable(ticket["public_ref"], OWNER_TG)
        await self._enable(ticket["public_ref"], CO_OWNER_TG)
        self.assertEqual(await self._watcher_count(ticket_id), 2)

        self.session.clear()
        await self._pm("Следующий вопрос", USER_TG)

        self.assertEqual(await self._watcher_count(ticket_id), 1)
        remaining = await repo.list_shadow_watchers(self.conn, ticket_id)
        self.assertEqual(remaining, [CO_OWNER_TG])
        co_texts = self.session.texts_to(CO_OWNER_TG)
        self.assertTrue(
            any(
                f"👁 [#{ticket['public_ref']}] 👤 Пользователь:" in text
                and "Следующий вопрос" in text
                for text in co_texts
            )
        )

    async def _count_messages(self, ticket_id: int) -> int:
        cursor = await self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE ticket_id = ?", (int(ticket_id),)
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else 0


if __name__ == "__main__":
    unittest.main()