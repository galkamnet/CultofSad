"""Тесты раздела «Триггеры»: создание по слову и срабатывание в чате."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    Message,
    Update,
    User,
)

import database  # noqa: E402
import repositories as repo  # noqa: E402
from main import build_dispatcher  # noqa: E402

GROUP_ID = -1001234567890
ADMIN_TG = 7201
OWNER_TG = 7203
TARGET_TG = 555000111


class AdminTriggerSession(BaseSession):
    """Записывает отправленные сообщения и редактирования панели."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.get_chat_map: dict[str, int] = {}
        self._next_id = 9000
        self._upd = 5000

    async def make_request(self, bot, method, timeout=5, **kwargs):
        name = type(method).__name__
        if name == "SendMessage":
            self._next_id += 1
            self.sent.append(
                {
                    "chat_id": int(method.chat_id),
                    "text": str(method.text or ""),
                    "message_id": self._next_id,
                }
            )
            return SimpleNamespace(
                message_id=self._next_id,
                chat_id=int(method.chat_id),
                date=datetime.now(timezone.utc),
                text=method.text,
                chat=Chat(id=int(method.chat_id), type="private"),
            )
        if name == "EditMessageText":
            self.edits.append(
                {
                    "chat_id": int(getattr(method, "chat_id", 0) or 0),
                    "message_id": int(getattr(method, "message_id", 0) or 0),
                    "text": str(method.text or ""),
                    "reply_markup": method.reply_markup,
                }
            )
            return SimpleNamespace(
                message_id=int(method.message_id),
                chat_id=int(method.chat_id),
                date=datetime.now(timezone.utc),
                text=method.text,
            )
        if name == "GetChat":
            key = str(getattr(method, "chat_id", "") or "")
            if key.startswith("@"):
                chat_id = self.get_chat_map.get(key, 0)
            else:
                chat_id = int(key or 0)
            return SimpleNamespace(
                id=chat_id,
                type="private",
                username=key.lstrip("@") or None,
                first_name="Target",
            )
        if name == "DeleteMessage":
            return True
        if name == "AnswerCallbackQuery":
            return True
        return True

    async def stream_content(self, *args, **kwargs):
        return None

    async def close(self):
        pass

    def last_edit(self) -> dict[str, Any] | None:
        return self.edits[-1] if self.edits else None

    def clear(self) -> None:
        self.sent.clear()
        self.edits.clear()


class AdminTriggerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_trigger_test_")
        conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        self.conn = conn

        self.owner = await repo.create_admin(
            conn,
            tg_user_id=OWNER_TG,
            display_tag="TrigOwner",
            role="owner",
        )
        self.target = await repo.create_admin(
            conn,
            tg_user_id=TARGET_TG,
            display_tag="TrigTarget",
            role="admin",
            telegram_username="admin",
        )

        self.session = AdminTriggerSession()
        self.session.get_chat_map["@admin"] = TARGET_TG
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )
        self.dp = build_dispatcher()
        self._mid = 8000
        self._upd = 5000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(
        self,
        user_id: int,
        text: str,
        *,
        reply_to: int | None = None,
        chat_id: int = GROUP_ID,
    ) -> int:
        self._mid += 1
        self._upd += 1
        reply_to_message = None
        if reply_to is not None:
            reply_to_message = Message(
                message_id=int(reply_to),
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(chat_id), type="supergroup"),
                from_user=User(id=1, is_bot=False, first_name="User"),
                text="card",
            ).as_(self.bot)
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(
                id=int(chat_id),
                type="supergroup" if int(chat_id) < 0 else "private",
            ),
            from_user=User(id=int(user_id), is_bot=False, first_name="Admin"),
            text=text,
            reply_to_message=reply_to_message,
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))
        return self._mid

    async def _feed_callback(
        self, user_id: int, data: str, *, message_id: int
    ) -> None:
        self._upd += 1
        message = Message(
            message_id=int(message_id),
            date=datetime.now(timezone.utc),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(id=1, is_bot=True, first_name="Bot"),
            text="panel",
        ).as_(self.bot)
        callback = CallbackQuery(
            id=f"cb{self._upd}",
            from_user=User(id=int(user_id), is_bot=False, first_name="Admin"),
            chat_instance="1",
            message=message,
            data=data,
        ).as_(self.bot)
        await self.dp.feed_update(
            self.bot, Update(update_id=self._upd, callback_query=callback)
        )

    async def _open_owner_panel(self) -> int:
        await self._feed(OWNER_TG, "/dashboard")
        for item in self.session.sent:
            if item["chat_id"] == GROUP_ID and item["text"].startswith("👑 ЦЕНТР"):
                return int(item["message_id"])
        self.fail("Ожидалась панель владельца")
        return 0

    async def test_create_and_fire(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._feed_callback(OWNER_TG, "owner:triggers", message_id=panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("ТРИГГЕРЫ ВЫЗОВА АДМИНОВ", edit["text"])
        self.assertIn("+ Добавить триггер", self._buttons(edit["reply_markup"]))

        self.session.clear()
        await self._feed_callback(OWNER_TG, "trg:add", message_id=panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("шаг 1/3", edit["text"])

        await self._feed(OWNER_TG, "помощь", reply_to=panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("шаг 2/3", edit["text"])

        await self._feed_callback(OWNER_TG, "trg:type:call_admin", message_id=panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("шаг 3/3", edit["text"])

        await self._feed(OWNER_TG, "@admin", reply_to=panel_id)
        rows = await repo.list_admin_triggers(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(str(rows[0]["word"]), "помощь")
        self.assertEqual(int(rows[0]["target_tg_id"]), TARGET_TG)
        self.assertEqual(rows[0]["target_username"], "admin")
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("создан", edit["text"])

        # Срабатывание в чате: уведомление в ЛС целевому админу.
        self.session.clear()
        await self._feed(OWNER_TG, "ну помощь сейчас")
        dms = [
            item
            for item in self.session.sent
            if item["chat_id"] == TARGET_TG and "Вызов админа" in item["text"]
        ]
        self.assertEqual(len(dms), 1, "Ожидалось одно ЛС-уведомление")
        self.assertIn("помощь", dms[0]["text"])
        self.assertIn("ну помощь сейчас", dms[0]["text"])

    async def test_duplicate_word_rejected(self) -> None:
        panel_id = await self._open_owner_panel()

        # Создаём триггер напрямую, затем повторяем ввод через UI.
        await repo.create_admin_trigger(
            self.conn, word="срочно", target_tg_id=TARGET_TG, target_username="admin"
        )
        self.session.clear()
        await self._feed_callback(OWNER_TG, "owner:triggers", message_id=panel_id)
        await self._feed_callback(OWNER_TG, "trg:add", message_id=panel_id)
        await self._feed(OWNER_TG, "срочно", reply_to=panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("уже используется", edit["text"])
        self.assertEqual(len(await repo.list_admin_triggers(self.conn)), 1)

    async def test_toggle_and_delete(self) -> None:
        panel_id = await self._open_owner_panel()
        await repo.create_admin_trigger(
            self.conn, word="вызов", target_tg_id=TARGET_TG, target_username="admin"
        )
        trigger = (await repo.list_admin_triggers(self.conn))[0]

        self.session.clear()
        await self._feed_callback(
            OWNER_TG, f"trg:toggle:{int(trigger['id'])}", message_id=panel_id
        )
        updated = await repo.get_admin_trigger(self.conn, int(trigger["id"]))
        self.assertFalse(bool(updated["is_active"]))

        # Выключенный триггер не срабатывает.
        self.session.clear()
        await self._feed(OWNER_TG, "вызов")
        dms = [
            item
            for item in self.session.sent
            if item["chat_id"] == TARGET_TG and "Вызов админа" in item["text"]
        ]
        self.assertEqual(dms, [])

        self.session.clear()
        await self._feed_callback(
            OWNER_TG, f"trg:delete:{int(trigger['id'])}", message_id=panel_id
        )
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("УДАЛИТЬ ТРИГГЕР", edit["text"])
        await self._feed_callback(
            OWNER_TG,
            f"trg:delete_ok:{int(trigger['id'])}",
            message_id=panel_id,
        )
        self.assertEqual(await repo.get_admin_trigger(self.conn, int(trigger["id"])), None)

    @staticmethod
    def _buttons(markup: Any) -> list[str]:
        if markup is None:
            return []
        return [
            button.text
            for row in markup.inline_keyboard
            for button in row
        ]


if __name__ == "__main__":
    unittest.main()