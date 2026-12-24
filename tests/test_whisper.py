"""Тесты «Шепотов»: создание, права, чтение адресатом и полное удаление."""

from __future__ import annotations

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
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")

import database  # noqa: E402
import repositories as repo  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.exceptions import (  # noqa: E402
    TelegramBadRequest,
    TelegramForbiddenError,
)
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, SendMessage  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)

import main  # noqa: E402
from config import settings  # noqa: E402
from whisper_handlers import (
    cancel_whisper,
    cleanup_expired_whispers,
    cmd_whisper,
    handle_whisper_read,
    handle_whisper_ttl,
)  # noqa: E402

OWNER_ID = 111
ALPHA_ID = 222
BETA_ID = 333
GROUP_ID = int(settings.admin_group_id)


class FakeBot:
    def __init__(self) -> None:
        self.next_id = 5000
        self.sent: list[dict[str, object]] = []
        self.deleted: list[tuple[int, int]] = []
        self.answers: list[tuple[str | None, bool]] = []
        self.forbidden_chats: set[int] = set()
        self.failed_deletes: set[tuple[int, int]] = set()
        self.delete_errors: dict[tuple[int, int], str] = {}

    async def send_message(self, chat_id: int, text: str = "", **kwargs: object):
        self.next_id += 1
        message = SimpleNamespace(message_id=self.next_id, chat_id=int(chat_id), text=text)
        if int(chat_id) in self.forbidden_chats:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=int(chat_id), text=text),
                message="Bad Request: bot was blocked by the user",
            )
        self.sent.append(
            {
                "chat_id": int(chat_id),
                "text": text,
                "kwargs": kwargs,
                "message": message,
            }
        )
        return message

    async def delete_message(self, chat_id: int, message_id: int, **kwargs: object) -> bool:
        pair = (int(chat_id), int(message_id))
        self.deleted.append(pair)
        if pair in self.delete_errors:
            raise TelegramBadRequest(
                method=DeleteMessage(chat_id=int(chat_id), message_id=int(message_id)),
                message=self.delete_errors[pair],
            )
        if pair in self.failed_deletes:
            raise TelegramBadRequest(
                method=DeleteMessage(chat_id=int(chat_id), message_id=int(message_id)),
                message="Bad Request: message to be deleted not found",
            )
        return True

    async def answer_callback_query(
        self, text: str | None = None, show_alert: bool = False, **kwargs: object
    ) -> bool:
        self.answers.append((text, bool(show_alert)))
        return True

    async def __call__(self, method: object) -> object:
        """Позволяет aiogram-шлюзам (message.answer / callback.answer) работать."""
        name = type(method).__name__
        if name == "SendMessage":
            assert isinstance(method, SendMessage)
            return await self.send_message(
                chat_id=int(method.chat_id),
                text=str(method.text or ""),
                reply_markup=method.reply_markup,
                parse_mode=method.parse_mode,
            )
        if name == "AnswerCallbackQuery":
            assert isinstance(method, AnswerCallbackQuery)
            return await self.answer_callback_query(
                text=method.text, show_alert=bool(method.show_alert)
            )
        if name == "DeleteMessage":
            assert isinstance(method, DeleteMessage)
            return await self.delete_message(
                chat_id=int(method.chat_id), message_id=int(method.message_id)
            )
        return True

    def group_messages(self) -> list[dict[str, object]]:
        return [item for item in self.sent if int(item["chat_id"]) == GROUP_ID]

    def whisper_messages(self) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for item in self.sent:
            if int(item["chat_id"]) != GROUP_ID:
                continue
            markup = item["kwargs"].get("reply_markup")
            if not isinstance(markup, InlineKeyboardMarkup):
                continue
            has_read_button = any(
                str(button.callback_data or "").startswith("whisper:read:")
                for row in markup.inline_keyboard
                for button in row
            )
            if has_read_button:
                result.append(item)
        return result

    def dm_messages(self, user_id: int) -> list[dict[str, object]]:
        return [item for item in self.sent if int(item["chat_id"]) == int(user_id)]


class WhisperTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_whisper_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)

        self.owner = await repo.create_admin(
            self.conn,
            tg_user_id=OWNER_ID,
            display_tag="Owner",
            role="owner",
            telegram_username="owner_user",
        )
        self.alpha = await repo.create_admin(
            self.conn,
            tg_user_id=ALPHA_ID,
            display_tag="Alpha",
            role="admin",
            telegram_username="alpha_user",
        )
        self.beta = await repo.create_admin(
            self.conn,
            tg_user_id=BETA_ID,
            display_tag="Beta",
            role="admin",
            telegram_username="beta_user",
        )
        await self.conn.commit()
        self.bot = FakeBot()

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _message(
        self,
        text: str,
        user_id: int,
        *,
        chat_id: int = GROUP_ID,
        chat_type: str = "group",
        message_id: int = 1000,
    ) -> Message:
        return Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type=chat_type),
            from_user=User(
                id=user_id,
                is_bot=False,
                first_name="Admin",
                username=f"user{user_id}",
            ),
            text=text,
        ).as_(self.bot)

    def _callback(
        self,
        user_id: int,
        data: str,
        *,
        message_id: int = 2000,
    ) -> CallbackQuery:
        message = Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=GROUP_ID, type="group"),
            from_user=User(id=user_id, is_bot=False, first_name="Admin"),
            text="whisper",
        )
        return CallbackQuery(
            id=f"cb-{message_id}-{user_id}",
            from_user=User(id=user_id, is_bot=False, first_name="Admin"),
            chat_instance="chat-instance",
            data=data,
            message=message,
        ).as_(self.bot)

    async def _create_whisper(
        self,
        content: str = "секрет",
        ttl: str = "never",
        target: str = "@alpha_user",
    ) -> dict[str, object]:
        message = self._message(
            f"/whisper {target} {content}",
            OWNER_ID,
            message_id=1000,
        )
        await cmd_whisper(message, self.bot)
        # Выбор TTL — обязательный шаг: без него шепот в чат не отправляется.
        await handle_whisper_ttl(
            self._callback(OWNER_ID, f"whisper:ttl:{ttl}", message_id=2000),
            self.bot,
        )
        whisper_messages = self.bot.whisper_messages()
        self.assertGreaterEqual(len(whisper_messages), 1)
        sent = whisper_messages[-1]
        markup = sent["kwargs"].get("reply_markup")
        assert isinstance(markup, InlineKeyboardMarkup)
        button = markup.inline_keyboard[0][0]
        assert button.callback_data is not None
        whisper_id = int(button.callback_data.split(":")[-1])
        row = await repo.get_whisper(self.conn, whisper_id)
        assert row is not None
        # Создание отвечает на колбэк; дальнейшие тесты смотрят на свои ответы.
        self.bot.answers.clear()
        return {
            "id": whisper_id,
            "message_id": int(sent["message"].message_id),  # type: ignore[union-attr]
            "row": row,
            "text": str(sent["text"]),
        }


class TestWhisperSchema(WhisperTestBase):
    async def test_whispers_table_has_expected_columns(self) -> None:
        cursor = await self.conn.execute("PRAGMA table_info(whispers)")
        rows = await cursor.fetchall()
        self.assertEqual(
            [row[1] for row in rows],
            ["id", "message_id", "chat_id", "sender_id", "target_id", "content", "expires_at", "created_at"],
        )

    async def test_create_tables_adds_whispers_to_existing_db(self) -> None:
        await self.conn.execute("DROP TABLE whispers")
        await self.conn.commit()
        await database.create_tables(self.conn)
        cursor = await self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'whispers'"
        )
        self.assertIsNotNone(await cursor.fetchone())


class TestWhisperCommand(WhisperTestBase):
    async def test_creates_row_and_group_message_with_button(self) -> None:
        created = await self._create_whisper("личный текст")
        row = created["row"]
        assert row is not None
        self.assertEqual(int(row["sender_id"]), OWNER_ID)
        self.assertEqual(int(row["target_id"]), ALPHA_ID)
        self.assertEqual(str(row["content"]), "личный текст")
        self.assertEqual(int(row["message_id"]), int(created["message_id"]))

        sent = self.bot.whisper_messages()[0]
        self.assertIn("🔒", str(sent["text"]))
        self.assertIn("@alpha_user", str(sent["text"]))
        self.assertIn("Только адресат может прочитать содержимое", str(sent["text"]))
        button = sent["kwargs"]["reply_markup"].inline_keyboard[0][0]  # type: ignore[union-attr]
        self.assertEqual(
            str(button.callback_data),
            f"whisper:read:{created['id']}",
        )

        # Исходная команда админа удалена.
        self.assertIn((GROUP_ID, 1000), self.bot.deleted)

    async def test_accepts_display_tag(self) -> None:
        created = await self._create_whisper("тег-текст", target="#Alpha")
        self.assertEqual(len(self.bot.whisper_messages()), 1)
        self.assertEqual(int(created["row"]["target_id"]), ALPHA_ID)

    async def test_plain_username_fallback(self) -> None:
        created = await self._create_whisper("plain-текст", target="alpha_user")
        self.assertEqual(len(self.bot.whisper_messages()), 1)
        self.assertEqual(int(created["row"]["target_id"]), ALPHA_ID)

    async def test_unknown_target_creates_no_row(self) -> None:
        message = self._message("/whisper @nobody текст", OWNER_ID)
        await cmd_whisper(message, self.bot)
        self.assertEqual(self.bot.whisper_messages(), [])
        cursor = await self.conn.execute("SELECT COUNT(*) FROM whispers")
        row = await cursor.fetchone()
        self.assertEqual(int(row[0]), 0)

    async def test_non_admin_cannot_send(self) -> None:
        message = self._message("/whisper @alpha_user попытка", 999)
        await cmd_whisper(message, self.bot)
        self.assertEqual(self.bot.whisper_messages(), [])
        cursor = await self.conn.execute("SELECT COUNT(*) FROM whispers")
        row = await cursor.fetchone()
        self.assertEqual(int(row[0]), 0)

    async def test_wrong_group_rejected(self) -> None:
        message = self._message(
            "/whisper @alpha_user текст",
            OWNER_ID,
            chat_id=999999,
        )
        await cmd_whisper(message, self.bot)
        self.assertEqual(self.bot.group_messages(), [])
        cursor = await self.conn.execute("SELECT COUNT(*) FROM whispers")
        row = await cursor.fetchone()
        self.assertEqual(int(row[0]), 0)

    async def test_empty_content_shows_usage(self) -> None:
        message = self._message("/whisper @alpha_user", OWNER_ID)
        await cmd_whisper(message, self.bot)
        self.assertEqual(self.bot.whisper_messages(), [])
        self.assertEqual(len(self.bot.answers), 0)


class TestWhisperTTL(WhisperTestBase):
    async def test_ttl_menu_shown_before_creation(self) -> None:
        message = self._message("/whisper @alpha_user тест", OWNER_ID, message_id=1000)
        await cmd_whisper(message, self.bot)

        # До выбора TTL в чате нет шепота, в БД — нет записи.
        self.assertEqual(self.bot.whisper_messages(), [])
        self.assertEqual(len(self.bot.group_messages()), 1)  # только меню, команда удалена
        menu = self.bot.group_messages()[0]
        markup = menu["kwargs"].get("reply_markup")
        assert isinstance(markup, InlineKeyboardMarkup)
        buttons = [button.text for row in markup.inline_keyboard for button in row]
        self.assertEqual(
            buttons, ["♾️ Никогда", "⏱ 1 час", "⏱ 24 часа", "⏱ 7 дней"]
        )
        self.assertIn("Когда удалить, если не прочитан?", str(menu["text"]))
        cursor = await self.conn.execute("SELECT COUNT(*) FROM whispers")
        self.assertEqual(int((await cursor.fetchone())[0]), 0)

    async def test_never_has_no_expiry(self) -> None:
        created = await self._create_whisper("вечно", ttl="never")
        self.assertIsNone(created["row"]["expires_at"])
        self.assertIn("Только адресат может прочитать содержимое", created["text"])

    async def test_one_hour_sets_expiry(self) -> None:
        before = time.time()
        created = await self._create_whisper("час", ttl="1h")
        after = time.time()
        expires_at = created["row"]["expires_at"]
        self.assertIsNotNone(expires_at)
        self.assertGreaterEqual(float(expires_at), before + 3590)
        self.assertLessEqual(float(expires_at), after + 3610)
        self.assertIn("удалится, если не прочитан до", created["text"])

    async def test_long_ttls(self) -> None:
        for ttl, seconds in (("24h", 24 * 3600), ("7d", 7 * 24 * 3600)):
            with self.subTest(ttl=ttl):
                created = await self._create_whisper(f"длительный {ttl}", ttl=ttl)
                expires_at = created["row"]["expires_at"]
                self.assertIsNotNone(expires_at)
                self.assertAlmostEqual(
                    float(expires_at) - time.time(), seconds, delta=5
                )

    async def test_foreign_callback_cannot_create(self) -> None:
        message = self._message("/whisper @alpha_user тест", OWNER_ID, message_id=1000)
        await cmd_whisper(message, self.bot)

        await handle_whisper_ttl(
            self._callback(BETA_ID, "whisper:ttl:1h", message_id=2001), self.bot
        )
        self.assertEqual(
            self.bot.answers,
            [
                (
                    "❌ Шепот уже создан или выбор истёк. "
                    "Отправьте /whisper заново.",
                    True,
                )
            ],
        )
        self.assertEqual(self.bot.whisper_messages(), [])
        cursor = await self.conn.execute("SELECT COUNT(*) FROM whispers")
        self.assertEqual(int((await cursor.fetchone())[0]), 0)

        # Черновик владельца не пострадал: он может выбрать TTL сам.
        await handle_whisper_ttl(
            self._callback(OWNER_ID, "whisper:ttl:1h", message_id=2002), self.bot
        )
        self.assertEqual(len(self.bot.whisper_messages()), 1)

    async def test_second_callback_is_ignored(self) -> None:
        created = await self._create_whisper("один", ttl="never")
        await handle_whisper_ttl(
            self._callback(OWNER_ID, "whisper:ttl:24h", message_id=3000), self.bot
        )
        self.assertEqual(len(self.bot.whisper_messages()), 1)
        self.assertIn("уже создан", self.bot.answers[-1][0] or "")
        row = await repo.get_whisper(self.conn, int(created["id"]))
        self.assertIsNotNone(row)
        self.assertIsNone(row["expires_at"])

    async def test_cancel_clears_pending_selection(self) -> None:
        message = self._message("/whisper @alpha_user тест", OWNER_ID, message_id=1000)
        await cmd_whisper(message, self.bot)
        await cancel_whisper(self._message("/cancel", OWNER_ID, message_id=1001))

        self.assertEqual(self.bot.whisper_messages(), [])
        await handle_whisper_ttl(
            self._callback(OWNER_ID, "whisper:ttl:1h", message_id=2003), self.bot
        )
        self.assertEqual(self.bot.whisper_messages(), [])
        self.assertIn("уже создан", self.bot.answers[-1][0] or "")

    async def test_expired_is_cleaned_up(self) -> None:
        created = await self._create_whisper("просрочен", ttl="1h")
        await self.conn.execute(
            "UPDATE whispers SET expires_at = ? WHERE id = ?",
            (time.time() - 10, int(created["id"])),
        )
        await self.conn.commit()

        removed = await cleanup_expired_whispers(self.bot)
        self.assertEqual(removed, 1)
        self.assertIsNone(await repo.get_whisper(self.conn, int(created["id"])))
        self.assertIn((GROUP_ID, int(created["message_id"])), self.bot.deleted)

    async def test_expired_with_undeletable_message_keeps_row(self) -> None:
        created = await self._create_whisper("не удалится", ttl="1h")
        await self.conn.execute(
            "UPDATE whispers SET expires_at = ? WHERE id = ?",
            (time.time() - 5, int(created["id"])),
        )
        await self.conn.commit()
        pair = (GROUP_ID, int(created["message_id"]))
        self.bot.delete_errors[pair] = (
            "Bad Request: not enough rights to delete message"
        )

        self.assertEqual(await cleanup_expired_whispers(self.bot), 0)
        self.assertIsNotNone(await repo.get_whisper(self.conn, int(created["id"])))

        # После получения права удаления следующий проход чистит и сообщение, и запись.
        del self.bot.delete_errors[pair]
        self.assertEqual(await cleanup_expired_whispers(self.bot), 1)
        self.assertIsNone(await repo.get_whisper(self.conn, int(created["id"])))

    async def test_expired_cannot_be_read(self) -> None:
        created = await self._create_whisper("не отдам", ttl="1h")
        await self.conn.execute(
            "UPDATE whispers SET expires_at = ? WHERE id = ?",
            (time.time() - 1, int(created["id"])),
        )
        await self.conn.commit()

        callback = self._callback(
            ALPHA_ID, f"whisper:read:{created['id']}", message_id=4000
        )
        await handle_whisper_read(callback, self.bot)

        self.assertEqual(self.bot.answers, [("❌ Шепот истёк и был удалён.", True)])
        self.assertEqual(self.bot.dm_messages(ALPHA_ID), [])
        self.assertIsNone(await repo.get_whisper(self.conn, int(created["id"])))
        self.assertIn((GROUP_ID, int(created["message_id"])), self.bot.deleted)

    async def test_migration_adds_expires_at_to_old_table(self) -> None:
        # Имитируем живую БД без новой колонки: CREATE TABLE IF NOT EXISTS
        # её не добавит, спасает только аддитивная миграция.
        await self.conn.execute("DROP INDEX IF EXISTS idx_whispers_expires")
        await self.conn.execute("ALTER TABLE whispers DROP COLUMN expires_at")
        await self.conn.execute(
            "INSERT INTO whispers "
            "(message_id, chat_id, sender_id, target_id, content) "
            "VALUES (0, 1, 2, 3, 'старый шепот')"
        )
        await self.conn.commit()

        await database.create_tables(self.conn)

        cursor = await self.conn.execute("PRAGMA table_info(whispers)")
        self.assertIn("expires_at", [row[1] for row in await cursor.fetchall()])
        row = await (
            await self.conn.execute(
                "SELECT content, expires_at FROM whispers"
            )
        ).fetchone()
        self.assertEqual(row["content"], "старый шепот")
        self.assertIsNone(row["expires_at"])


class TestWhisperRead(WhisperTestBase):
    async def test_other_admin_gets_alert_and_nothing_changes(self) -> None:
        created = await self._create_whisper("секрет")
        callback = self._callback(BETA_ID, f"whisper:read:{created['id']}")
        await handle_whisper_read(callback, self.bot)

        self.assertEqual(self.bot.answers, [("❌ Это сообщение не для вас.", True)])
        self.assertEqual(self.bot.dm_messages(ALPHA_ID), [])
        self.assertNotIn((GROUP_ID, int(created["message_id"])), self.bot.deleted)
        row = await repo.get_whisper(self.conn, int(created["id"]))
        self.assertIsNotNone(row)

    async def test_target_gets_dm_and_all_records_removed(self) -> None:
        created = await self._create_whisper("личная тайна")
        callback = self._callback(ALPHA_ID, f"whisper:read:{created['id']}")

        await handle_whisper_read(callback, self.bot)

        self.assertEqual(
            self.bot.answers,
            [("✅ Шепот доставлен в ЛС и удалён из чата.", False)],
        )
        dms = self.bot.dm_messages(ALPHA_ID)
        self.assertEqual(len(dms), 1)
        self.assertIn("Расшифрованный шепот от @owner_user", str(dms[0]["text"]))
        self.assertIn("личная тайна", str(dms[0]["text"]))

        self.assertIn((GROUP_ID, int(created["message_id"])), self.bot.deleted)
        self.assertIsNone(await repo.get_whisper(self.conn, int(created["id"])))

    async def test_already_deleted_group_message_still_delivers_and_cleans_db(self) -> None:
        created = await self._create_whisper("всё равно доставлю")
        self.bot.failed_deletes.add((GROUP_ID, int(created["message_id"])))
        callback = self._callback(ALPHA_ID, f"whisper:read:{created['id']}")

        await handle_whisper_read(callback, self.bot)

        self.assertEqual(
            self.bot.answers,
            [("✅ Шепот доставлен в ЛС и удалён из чата.", False)],
        )
        self.assertEqual(len(self.bot.dm_messages(ALPHA_ID)), 1)
        self.assertIsNone(await repo.get_whisper(self.conn, int(created["id"])))

    async def test_blocked_dm_keeps_record_and_group_message(self) -> None:
        created = await self._create_whisper("не доставим")
        self.bot.forbidden_chats.add(ALPHA_ID)
        callback = self._callback(ALPHA_ID, f"whisper:read:{created['id']}")

        await handle_whisper_read(callback, self.bot)

        self.assertEqual(len(self.bot.answers), 1)
        text, show_alert = self.bot.answers[0]
        self.assertIsNotNone(text)
        self.assertIn("Не могу отправить ЛС", str(text))
        self.assertTrue(show_alert)
        row = await repo.get_whisper(self.conn, int(created["id"]))
        self.assertIsNotNone(row)

    async def test_html_like_content_is_delivered_plain(self) -> None:
        content = "<b>секрет</b> & <i>ещё</i>"
        created = await self._create_whisper(content)
        callback = self._callback(ALPHA_ID, f"whisper:read:{created['id']}")
        await handle_whisper_read(callback, self.bot)
        dms = self.bot.dm_messages(ALPHA_ID)
        self.assertEqual(len(dms), 1)
        self.assertIn(content, str(dms[0]["text"]))

    async def test_long_content_near_telegram_limit(self) -> None:
        content = "x" * 4000
        created = await self._create_whisper(content)
        callback = self._callback(ALPHA_ID, f"whisper:read:{created['id']}")
        await handle_whisper_read(callback, self.bot)
        dms = self.bot.dm_messages(ALPHA_ID)
        self.assertEqual(len(dms), 1)
        self.assertIn(content, str(dms[0]["text"]))

    async def test_unknown_callback_is_safe(self) -> None:
        callback = self._callback(ALPHA_ID, "whisper:read:999999")
        await handle_whisper_read(callback, self.bot)
        self.assertEqual(len(self.bot.answers), 1)
        self.assertIn("уже прочитан или удалён", self.bot.answers[0][0] or "")
        self.assertEqual(self.bot.deleted, [])

    async def test_malformed_callback_is_safe(self) -> None:
        callback = self._callback(ALPHA_ID, "whisper:read:not-a-number")
        await handle_whisper_read(callback, self.bot)
        self.assertEqual(len(self.bot.answers), 1)
        self.assertIn("Некорректный", self.bot.answers[0][0] or "")

    async def test_unread_whisper_survives_db_reopen(self) -> None:
        created = await self._create_whisper("переживает рестарт")
        await database.close_db()
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)

        callback = self._callback(ALPHA_ID, f"whisper:read:{created['id']}")
        await handle_whisper_read(callback, self.bot)

        self.assertEqual(
            self.bot.answers,
            [("✅ Шепот доставлен в ЛС и удалён из чата.", False)],
        )
        self.assertEqual(len(self.bot.dm_messages(ALPHA_ID)), 1)
        self.assertIsNone(
            await repo.get_whisper(self.conn, int(created["id"]))
        )


class TestWhisperDispatcher(WhisperTestBase):
    async def test_whisper_command_through_dispatcher(self) -> None:
        class RecordingSession(BaseSession):
            def __init__(self) -> None:
                super().__init__()
                self.calls: list[object] = []
                self.next_id = 8000

            async def make_request(
                self, bot: object, method: object, timeout: float | None = None
            ) -> object:
                self.calls.append(method)
                name = type(method).__name__
                if name == "SendMessage":
                    self.next_id += 1
                    return SimpleNamespace(message_id=self.next_id)
                return True

            async def stream_content(self, *args: object, **kwargs: object) -> None:
                raise NotImplementedError
                yield  # pragma: no cover

            async def close(self) -> None:
                pass

        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        dispatcher = main.build_dispatcher()

        await dispatcher.feed_update(
            bot,
            Update(
                update_id=1,
                message=self._message(
                    "/whisper @alpha_user через-диспетчера",
                    OWNER_ID,
                    message_id=3000,
                ),
            ),
        )

        sends = [call for call in session.calls if type(call).__name__ == "SendMessage"]
        self.assertEqual(len(sends), 1)  # шаг выбора TTL
        sent = sends[0]
        assert isinstance(sent, SendMessage)
        self.assertEqual(int(sent.chat_id), GROUP_ID)
        self.assertIn("Когда удалить, если не прочитан?", str(sent.text))
        markup = sent.reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        ttl_button = next(
            button
            for row in markup.inline_keyboard
            for button in row
            if str(button.callback_data or "").startswith("whisper:ttl:")
        )
        self.assertEqual(str(ttl_button.callback_data), "whisper:ttl:never")

        # Админ выбирает TTL — только теперь создаётся шепот с содержимым.
        session.calls.clear()
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=2,
                callback_query=self._callback(
                    OWNER_ID, "whisper:ttl:never", message_id=3500
                ),
            ),
        )
        whisper_sends = [
            call
            for call in session.calls
            if type(call).__name__ == "SendMessage"
            and int(call.chat_id) == GROUP_ID  # type: ignore[attr-defined]
        ]
        self.assertEqual(len(whisper_sends), 1)
        whisper_sent = whisper_sends[0]
        assert isinstance(whisper_sent, SendMessage)
        self.assertIn("@alpha_user", str(whisper_sent.text))
        markup = whisper_sent.reply_markup
        assert isinstance(markup, InlineKeyboardMarkup)
        read_button = next(
            button
            for row in markup.inline_keyboard
            for button in row
            if str(button.callback_data or "").startswith("whisper:read:")
        )
        assert read_button.callback_data is not None
        whisper_id = int(read_button.callback_data.split(":")[-1])

        # Адресат читает через тот же диспетчер.
        session.calls.clear()
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=3,
                callback_query=self._callback(
                    ALPHA_ID, f"whisper:read:{whisper_id}", message_id=4000
                ),
            ),
        )

        self.assertTrue(
            any(
                type(call).__name__ == "SendMessage"
                and int(call.chat_id) == ALPHA_ID  # type: ignore[attr-defined]
                for call in session.calls
            )
        )
        self.assertTrue(
            any(
                type(call).__name__ == "DeleteMessage"
                and int(call.chat_id) == GROUP_ID  # type: ignore[attr-defined]
                for call in session.calls
            )
        )
        self.assertTrue(
            any(
                type(call).__name__ == "AnswerCallbackQuery"
                and "доставлен" in str(call.text)  # type: ignore[attr-defined]
                for call in session.calls
            )
        )
        cursor = await self.conn.execute("SELECT COUNT(*) FROM whispers")
        row = await cursor.fetchone()
        self.assertEqual(int(row[0]), 0)


if __name__ == "__main__":
    unittest.main()