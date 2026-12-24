"""Тесты режима обучения: миграция, /train, /grad, перехват черновиков, одобрение/отклонение."""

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
os.environ.setdefault("OWNER_IDS", "111")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    Message,
    Update,
    User,
)

import database  # noqa: E402
import repositories as repo  # noqa: E402
import training  # noqa: E402
from config import settings  # noqa: E402
from main import build_dispatcher  # noqa: E402

GROUP_ID = -1001234567890
OWNER_TG = 111
COOWNER_TG = 222
TRAINEE_TG = 333
MOD_TG = 444
USER_TG = 424242
CARD_MESSAGE_ID = 9001


class ScriptedSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []

    async def make_request(self, bot_instance, method, timeout=5, **kwargs):
        self.calls.append(method)
        if type(method).__name__ in {
            "SendMessage",
            "EditMessageText",
            "AnswerCallbackQuery",
        }:
            return SimpleNamespace(message_id=8000 + len(self.calls))
        if type(method).__name__ == "GetChat":
            chat_id = kwargs.get("chat_id", getattr(method, "chat_id", None))
            key = chat_id.lstrip("@") if isinstance(chat_id, str) else str(chat_id)
            chat_ids = {"ghost": 999, "999": 999, "stale": TRAINEE_TG}
            if key in chat_ids:
                return Chat(id=chat_ids[key], type="private", first_name="Ghost")
            raise RuntimeError("chat not found")
        return True

    async def stream_content(self, *args, **kwargs):
        return None

    async def close(self):
        pass

    def named(self, name: str) -> list[object]:
        return [call for call in self.calls if type(call).__name__ == name]

    def texts_to(self, chat_id: int) -> list[str]:
        return [
            str(getattr(call, "text", "") or "")
            for call in self.named("SendMessage")
            if int(getattr(call, "chat_id", 0)) == int(chat_id)
        ]

    def sends_to(self, chat_id: int) -> list[str]:
        return self.texts_to(chat_id)

    def clear(self) -> None:
        self.calls.clear()


class TrainingModeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_training_test_")
        db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self._saved_admin_group_id = settings.admin_group_id
        settings.admin_group_id = GROUP_ID

        self.owner = await repo.get_admin_by_tg_id(self.conn, OWNER_TG)
        if self.owner is None:
            self.owner = await repo.create_admin(
                conn=self.conn,
                tg_user_id=OWNER_TG,
                display_tag="Владелец_Test",
                role="owner",
                telegram_username="owner",
            )
        self.coowner = await repo.create_admin(
            conn=self.conn,
            tg_user_id=COOWNER_TG,
            display_tag="Со-владелец",
            role="co_owner",
            telegram_username="coowner",
        )
        self.trainee = await repo.create_admin(
            conn=self.conn,
            tg_user_id=TRAINEE_TG,
            display_tag="Стажёр",
            role="admin",
            telegram_username="trainee",
        )
        self.mod = await repo.create_admin(
            conn=self.conn,
            tg_user_id=MOD_TG,
            display_tag="Модератор",
            role="admin",
            telegram_username="mod",
        )
        self.owner_id = int(self.owner["id"])
        self.trainee_id = int(self.trainee["id"])

        categories = await repo.list_categories(self.conn)
        self.category_id = int(categories[0]["id"])
        for admin_id in (int(self.owner["id"]), int(self.coowner["id"]), self.trainee_id, int(self.mod["id"])):
            await repo.insert_admin_categories(self.conn, admin_id, [self.category_id])

        user = await repo.ensure_user(self.conn, USER_TG)
        self.user_id = int(user["id"])
        self.ticket = await repo.create_ticket(
            self.conn, user_id=self.user_id, category_id=self.category_id
        )
        self.ticket_id = int(self.ticket["id"])
        await repo.insert_group_mapping(
            self.conn,
            ticket_id=self.ticket_id,
            group_chat_id=GROUP_ID,
            group_message_id=CARD_MESSAGE_ID,
        )

        await training.registry.load_all()
        training.drafts._drafts.clear()

        self.session = ScriptedSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.dp = build_dispatcher()
        self._message_id = 5000
        self._update_id = 9000

    async def asyncTearDown(self) -> None:
        settings.admin_group_id = self._saved_admin_group_id
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _make_trainee(self) -> None:
        await repo.set_admin_training(
            self.conn, tg_user_id=TRAINEE_TG, is_trainee=True
        )
        await training.registry.load_all()

    async def _feed(
        self,
        uid: int,
        text: str,
        *,
        reply_to: int | None = None,
        chat_id: int | None = None,
        reply_from_user_id: int | None = None,
    ):
        self._message_id += 1
        self._update_id += 1
        chat_id = int(chat_id if chat_id is not None else (GROUP_ID if reply_to or uid in {TRAINEE_TG, MOD_TG, OWNER_TG, COOWNER_TG} else uid))
        reply_author_id = reply_from_user_id or OWNER_TG
        message = Message(
            message_id=self._message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="supergroup" if chat_id < 0 else "private"),
            from_user=User(
                id=uid,
                is_bot=False,
                first_name="U",
                username=("trainee" if uid == TRAINEE_TG else f"user{uid}"),
            ),
            text=text,
            reply_to_message=(
                Message(
                    message_id=reply_to,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=chat_id, type="supergroup"),
                    from_user=User(
                        id=reply_author_id,
                        is_bot=False,
                        first_name="Admin",
                        username=(
                            "trainee"
                            if reply_author_id == TRAINEE_TG
                            else f"user{reply_author_id}"
                        ),
                    ),
                    text="card",
                )
                if reply_to
                else None
            ),
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._update_id, message=message))

    async def _callback(self, uid: int, data: str, message_id: int) -> None:
        self._update_id += 1
        query = CallbackQuery(
            id=f"cb{self._update_id}",
            from_user=User(id=uid, is_bot=False, first_name="M", username=f"m{uid}"),
            chat_instance="1",
            data=data,
            message=Message(
                message_id=message_id,
                date=datetime.now(timezone.utc),
                chat=Chat(id=GROUP_ID, type="supergroup"),
                text="notification",
            ),
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._update_id, callback_query=query))

    def _draft_token(self) -> str:
        for call in self.session.named("SendMessage"):
            markup = getattr(call, "reply_markup", None)
            if not markup:
                continue
            for row in markup.inline_keyboard:
                for button in row:
                    if button.callback_data and "train:approve:" in button.callback_data:
                        return button.callback_data.split("train:approve:", 1)[1]
        raise AssertionError("уведомление с кнопками не найдено")

    def _notification_call(self) -> object:
        for call in self.session.named("SendMessage"):
            if "Черновик от стажера" in str(getattr(call, "text", "") or ""):
                return call
        raise AssertionError("уведомление о черновике не найдено")

    def _notification_message_id(self) -> int:
        """Возвращает id сообщения-уведомления (совпадает с ответом MockSession)."""
        for index, call in enumerate(self.session.calls):
            if type(call).__name__ == "SendMessage" and "Черновик от стажера" in str(
                getattr(call, "text", "") or ""
            ):
                return 8001 + index
        raise AssertionError("уведомление о черновике не найдено")

    # --- миграция ---

    async def test_migration_adds_trainee_columns_to_old_admins(self) -> None:
        old_path = Path(self.tmpdir) / "old" / "bot.db"
        old_path.parent.mkdir(parents=True, exist_ok=True)
        import aiosqlite

        conn = await aiosqlite.connect(old_path)
        conn.row_factory = aiosqlite.Row
        await conn.executescript(
            """
            CREATE TABLE admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_user_id INTEGER UNIQUE NOT NULL,
                display_tag TEXT NOT NULL,
                role TEXT NOT NULL,
                is_on_vacation BOOLEAN DEFAULT 0,
                is_active BOOLEAN DEFAULT 1,
                telegram_username TEXT,
                inactive_count INTEGER DEFAULT 0,
                added_by_admin_id INTEGER REFERENCES admins(id),
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO admins (tg_user_id, display_tag, role) VALUES (999, 'Старый', 'admin');
            """
        )
        await conn.commit()
        await database.create_tables(conn)
        try:
            cursor = await conn.execute("PRAGMA table_info(admins)")
            columns = {row[1] for row in await cursor.fetchall()}
            self.assertIn("is_trainee", columns)
            self.assertIn("approved_count", columns)
            row = await (
                await conn.execute("SELECT is_trainee, approved_count FROM admins WHERE tg_user_id = 999")
            ).fetchone()
            self.assertEqual(int(row["is_trainee"]), 0)
            self.assertEqual(int(row["approved_count"]), 0)
        finally:
            await conn.close()

    # --- /train и /grad ---

    async def test_train_command_makes_trainee_and_grad_restores_status(self) -> None:
        await self._feed(OWNER_TG, "/train @trainee", chat_id=OWNER_TG)
        self.assertIn("назначен стажером", " ".join(self.session.texts_to(OWNER_TG)))
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        self.assertTrue(bool(row["is_trainee"]))
        self.assertTrue(await training.registry.is_trainee(TRAINEE_TG))

        await self._feed(OWNER_TG, "/grad @trainee", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        self.assertFalse(bool(row["is_trainee"]))
        self.assertFalse(await training.registry.is_trainee(TRAINEE_TG))

    async def test_grad_keeps_approved_count(self) -> None:
        await repo.set_admin_training(
            self.conn, tg_user_id=TRAINEE_TG, is_trainee=True, approved_count=4
        )
        await training.registry.load_all()
        await self._feed(OWNER_TG, "/grad @trainee", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        self.assertFalse(bool(row["is_trainee"]))
        self.assertEqual(int(row["approved_count"]), 4)

    async def test_train_denied_for_regular_admin(self) -> None:
        await self._feed(MOD_TG, "/train @trainee", chat_id=MOD_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        self.assertFalse(bool(row["is_trainee"]))
        self.assertFalse(any("теперь стажёр" in t for t in self.session.texts_to(MOD_TG)))

    async def test_train_by_numeric_id(self) -> None:
        await self._feed(OWNER_TG, f"/train {TRAINEE_TG}", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        assert row is not None
        self.assertTrue(bool(row["is_trainee"]))
        self.assertIn("назначен стажером", " ".join(self.session.texts_to(OWNER_TG)))

    async def test_train_by_reply(self) -> None:
        await self._feed(
            OWNER_TG,
            "/train",
            reply_to=CARD_MESSAGE_ID,
            chat_id=GROUP_ID,
            reply_from_user_id=TRAINEE_TG,
        )
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        assert row is not None
        self.assertTrue(bool(row["is_trainee"]))
        self.assertIn("назначен стажером", " ".join(self.session.texts_to(GROUP_ID)))

    async def test_train_id_not_admin(self) -> None:
        await self._feed(OWNER_TG, "/train 999", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        assert row is not None
        self.assertFalse(bool(row["is_trainee"]))
        texts = " ".join(self.session.texts_to(OWNER_TG))
        self.assertIn("не админ", texts)
        self.assertIn("/add_admin", texts)

    async def test_train_username_exists_but_not_admin(self) -> None:
        await self._feed(OWNER_TG, "/train @ghost", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        assert row is not None
        self.assertFalse(bool(row["is_trainee"]))
        texts = " ".join(self.session.texts_to(OWNER_TG))
        self.assertIn("не админ", texts)
        self.assertIn("/add_admin", texts)

    async def test_train_stale_username_resolves_by_id(self) -> None:
        # В БД у стажёра ник "trainee", а команда приходит с другим ником.
        await self._feed(OWNER_TG, "/train @stale", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        assert row is not None
        self.assertTrue(bool(row["is_trainee"]))
        self.assertIn("назначен стажером", " ".join(self.session.texts_to(OWNER_TG)))

    async def test_train_requires_username_argument(self) -> None:
        await self._feed(OWNER_TG, "/train", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        assert row is not None
        self.assertFalse(bool(row["is_trainee"]))
        texts = " ".join(self.session.texts_to(OWNER_TG))
        self.assertIn("Используй формат: /train @username", texts)
        self.assertIn("/train <tg_id>", texts)

    async def test_train_rejects_plain_username_without_at(self) -> None:
        await self._feed(OWNER_TG, "/train trainee", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        assert row is not None
        self.assertFalse(bool(row["is_trainee"]))
        self.assertIn(
            "Используй формат: /train @username",
            " ".join(self.session.texts_to(OWNER_TG)),
        )

    async def test_train_unknown_username(self) -> None:
        await self._feed(OWNER_TG, "/train @no_such_user", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        assert row is not None
        self.assertFalse(bool(row["is_trainee"]))
        texts = " ".join(self.session.texts_to(OWNER_TG))
        self.assertIn("Не удалось найти @no_such_user", texts)
        self.assertIn("Проверьте", texts)
        self.assertIn("/train <цифры>", texts)

    async def test_train_refuses_owner_as_trainee(self) -> None:
        await self._feed(OWNER_TG, "/train @coowner", chat_id=OWNER_TG)
        row = await repo.get_admin_by_tg_id(self.conn, COOWNER_TG)
        assert row is not None
        self.assertFalse(bool(row["is_trainee"]))
        self.assertIn(
            "Нельзя сделать высшую администрацию стажером",
            " ".join(self.session.texts_to(OWNER_TG)),
        )

    # --- перехват черновика ---

    async def test_trainee_reply_is_not_forwarded_and_notifies_managers(self) -> None:
        await self._make_trainee()
        await self._feed(TRAINEE_TG, "Мой черновик ответа", reply_to=CARD_MESSAGE_ID)

        self.assertEqual(self.session.sends_to(USER_TG), [], "стажёр не должен доставлять ответ пользователю")

        # оба manager получают уведомление с кнопками в ЛС
        for manager_tg in (OWNER_TG, COOWNER_TG):
            notifications = [
                call
                for call in self.session.named("SendMessage")
                if int(call.chat_id) == manager_tg and "Черновик от стажера" in str(call.text)
            ]
            self.assertEqual(len(notifications), 1, f"нет уведомления manager={manager_tg}")
            self.assertIn("🔒 Черновик от стажера @trainee", str(notifications[0].text))
            buttons = [
                button.text
                for row in notifications[0].reply_markup.inline_keyboard
                for button in row
            ]
            self.assertEqual(buttons, ["✅ Одобрить", "❌ Отклонить"])

        # в группе на сообщение стажёра стоит маркер ⏳
        markers = [
            call
            for call in self.session.named("SendMessage")
            if int(call.chat_id) == GROUP_ID and "⏳" in str(call.text)
        ]
        self.assertEqual(len(markers), 1)
        self.assertEqual(int(markers[0].reply_to_message_id), self._message_id)

        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        self.assertEqual(int(row["approved_count"]), 0)

    async def test_non_trainee_reply_still_reaches_user(self) -> None:
        await self._feed(OWNER_TG, "Обычный ответ владельца", reply_to=CARD_MESSAGE_ID)
        sent = self.session.sends_to(USER_TG)
        self.assertEqual(len(sent), 1)
        self.assertIn("Обычный ответ владельца", sent[0])

    # --- одобрение ---

    async def test_approve_sends_to_user_with_trainee_signature_and_increments(self) -> None:
        await self._make_trainee()
        await self._feed(TRAINEE_TG, "Одобряемый черновик", reply_to=CARD_MESSAGE_ID)
        token = self._draft_token()
        notification_id = self._notification_message_id()

        await self._callback(OWNER_TG, f"train:approve:{token}", notification_id)

        user_texts = self.session.sends_to(USER_TG)
        self.assertEqual(len(user_texts), 1)
        self.assertTrue(user_texts[0].startswith("@trainee\n"))
        self.assertIn("Одобряемый черновик", user_texts[0])

        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        self.assertEqual(int(row["approved_count"]), 1)

        trainee_messages = self.session.texts_to(TRAINEE_TG)
        self.assertTrue(any("Ваш ответ отправлен" in t for t in trainee_messages))

        edits = [
            str(call.text)
            for call in self.session.named("EditMessageText")
            if "Отправлено пользователю" in str(call.text)
        ]
        self.assertTrue(edits, "уведомление должно быть помечено как отправленное")

        # повторное нажатие не дублирует отправку
        await self._callback(OWNER_TG, f"train:approve:{token}", notification_id)
        self.assertEqual(len(self.session.sends_to(USER_TG)), 1)
        answers = [
            str(getattr(call, "text", "") or "")
            for call in self.session.named("AnswerCallbackQuery")
        ]
        self.assertTrue(any("Уже обработано" in t for t in answers))

    async def test_trainee_edit_before_approve_forwards_latest(self) -> None:
        await self._make_trainee()
        await self._feed(TRAINEE_TG, "Старый текст", reply_to=CARD_MESSAGE_ID)
        draft_message_id = self._message_id
        token = self._draft_token()
        notification_id = self._notification_message_id()

        self._update_id += 1
        edited = Message(
            message_id=draft_message_id,
            date=datetime.now(timezone.utc),
            edit_date=int(datetime.now(timezone.utc).timestamp()),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(
                id=TRAINEE_TG, is_bot=False, first_name="Стажёр", username="trainee"
            ),
            text="Новый текст после правки",
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._update_id, edited_message=edited))

        await self._callback(OWNER_TG, f"train:approve:{token}", notification_id)

        user_texts = self.session.sends_to(USER_TG)
        self.assertEqual(len(user_texts), 1)
        self.assertIn("Новый текст после правки", user_texts[0])
        self.assertNotIn("Старый текст", user_texts[0])

    async def test_reject_notifies_trainee_and_does_not_send_to_user(self) -> None:
        await self._make_trainee()
        await self._feed(TRAINEE_TG, "Отклоняемый черновик", reply_to=CARD_MESSAGE_ID)
        token = self._draft_token()
        notification_id = self._notification_message_id()

        await self._callback(COOWNER_TG, f"train:reject:{token}", notification_id)

        self.assertEqual(self.session.sends_to(USER_TG), [])
        trainee_messages = self.session.texts_to(TRAINEE_TG)
        self.assertTrue(any("отклонён" in t for t in trainee_messages))
        edits = [
            str(call.text)
            for call in self.session.named("EditMessageText")
            if "Отклонено" in str(call.text)
        ]
        self.assertTrue(edits)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        self.assertEqual(int(row["approved_count"]), 0)

    # --- защита ---

    async def test_regular_admin_cannot_approve_but_owner_can(self) -> None:
        await self._make_trainee()
        await self._feed(TRAINEE_TG, "Черновик на проверку прав", reply_to=CARD_MESSAGE_ID)
        token = self._draft_token()
        notification_id = self._notification_message_id()

        await self._callback(MOD_TG, f"train:approve:{token}", notification_id)
        self.assertEqual(self.session.sends_to(USER_TG), [])
        answers = [
            str(getattr(call, "text", "") or "")
            for call in self.session.named("AnswerCallbackQuery")
        ]
        self.assertTrue(any("Только owner/co_owner" in t for t in answers))

        await self._callback(OWNER_TG, f"train:approve:{token}", notification_id)
        self.assertEqual(len(self.session.sends_to(USER_TG)), 1)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        self.assertEqual(int(row["approved_count"]), 1)

    async def test_trainee_cannot_approve_own_draft(self) -> None:
        await self._make_trainee()
        await self._feed(TRAINEE_TG, "Попытка самоподтверждения", reply_to=CARD_MESSAGE_ID)
        token = self._draft_token()
        notification_id = self._notification_message_id()

        await self._callback(TRAINEE_TG, f"train:approve:{token}", notification_id)
        self.assertEqual(self.session.sends_to(USER_TG), [])

        await self._callback(OWNER_TG, f"train:approve:{token}", notification_id)
        self.assertEqual(len(self.session.sends_to(USER_TG)), 1)
        row = await repo.get_admin_by_tg_id(self.conn, TRAINEE_TG)
        self.assertEqual(int(row["approved_count"]), 1)

    async def test_panel_reply_blocked_for_trainee(self) -> None:
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from states import AdminPanelStates

        await self._make_trainee()

        key = StorageKey(bot_id=self.bot.id, chat_id=TRAINEE_TG, user_id=TRAINEE_TG)
        state = FSMContext(storage=self.dp.fsm.storage, key=key)
        await state.set_state(AdminPanelStates.waiting_reply_text)

        self._message_id += 1
        self._update_id += 1
        message = Message(
            message_id=self._message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=TRAINEE_TG, type="private"),
            from_user=User(id=TRAINEE_TG, is_bot=False, first_name="Стажёр", username="trainee"),
            text="прямой ответ из панели",
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._update_id, message=message))

        self.assertEqual(self.session.sends_to(USER_TG), [])
        self.assertTrue(
            any("Стажёр не может отправлять ответы напрямую" in t for t in self.session.texts_to(TRAINEE_TG))
        )


if __name__ == "__main__":
    unittest.main()