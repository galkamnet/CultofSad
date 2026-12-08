"""Тесты публичных триггеров-упоминаний: matching, кулдаун, панель владельца."""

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
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
import trigger_handlers as th  # noqa: E402
from main import build_dispatcher  # noqa: E402
from trigger_handlers import find_trigger_matches, process_message_triggers  # noqa: E402

OWNER = 111
TARGET_TG = 222222
AUTHOR_TG = 333333
ADMIN_GROUP_ID = -1001234567890


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 7000

    def clear(self) -> None:
        self.calls.clear()

    async def make_request(self, bot_instance: object, method: object, timeout: float = 5, **kwargs: object) -> object:
        self.calls.append(method)
        name = method.__class__.__name__
        if name in {"SendMessage", "EditMessageText", "EditMessageReplyMarkup", "AnswerCallbackQuery"}:
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(self, bot_instance: object, method: object, timeout: float = 5, chunk_size: int = 1024, **kwargs: object) -> None:
        return None

    async def close(self) -> None:
        pass

    def texts(self) -> list[str]:
        return [getattr(m, "text", None) or "" for m in self.calls]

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

    def send_message_calls(self) -> list[object]:
        return [m for m in self.calls if m.__class__.__name__ == "SendMessage"]


class TestTriggerMatching(unittest.TestCase):
    def test_word_boundaries_and_case(self) -> None:
        cache = {
            "призрак": [(5, 222222, "Призрак")],
            "тень": [(6, 333333, "Тень")],
        }
        self.assertEqual(len(find_trigger_matches("Призрак, ты здесь?", cache)), 1)
        self.assertEqual(len(find_trigger_matches("тут ПРИЗРАК", cache)), 1)
        self.assertEqual(find_trigger_matches("Плетень растёт у забора", cache), [])
        matches = find_trigger_matches("Призрак и Тень рядом", cache)
        self.assertEqual({m["tag"] for m in matches}, {"Призрак", "Тень"})
        self.assertEqual(find_trigger_matches("совсем посторонний текст", cache), [])


class TestTriggerProcessing(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_trigger_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        self.target = await repo.create_admin(
            self.conn, tg_user_id=TARGET_TG, display_tag="ЦельАдмин", role="admin"
        )
        self.target_id = int(self.target["id"])
        await repo.create_mention_trigger(self.conn, "Призрак", self.target_id)
        await th.refresh_trigger_cache(self.conn)
        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.store: dict[int, float] = {}
        self._mid = 0

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _group_message(self, text: str, *, author_id: int = AUTHOR_TG, chat_id: int = ADMIN_GROUP_ID) -> Message:
        self._mid += 1
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="supergroup"),
            from_user=User(id=author_id, is_bot=False, first_name="Автор"),
            text=text,
        )
        return message.as_(self.bot)

    def _dm_calls(self) -> list[object]:
        return [m for m in self.session.send_message_calls() if getattr(m, "chat_id", None) == TARGET_TG]

    async def test_public_reply_and_dm_then_cooldown(self) -> None:
        notified = await process_message_triggers(
            self._group_message("Призрак, ты тут?"), self.bot, mention_store=self.store
        )
        self.assertEqual(notified, [self.target_id])
        group_replies = [
            m for m in self.session.send_message_calls()
            if getattr(m, "chat_id", None) == ADMIN_GROUP_ID
        ]
        self.assertEqual(len(group_replies), 1)
        self.assertIn("Призрак был упомянут", group_replies[0].text)  # type: ignore[attr-defined]
        dm_calls = self._dm_calls()
        self.assertEqual(len(dm_calls), 1)
        self.assertIn("Перейти к сообщению:", dm_calls[0].text)  # type: ignore[attr-defined]
        self.assertIn("https://t.me/c/1234567890/", dm_calls[0].text)  # type: ignore[attr-defined]

        # Второй вызов сразу — кулдаун: ни публично, ни в ЛС.
        self.session.clear()
        notified2 = await process_message_triggers(
            self._group_message("Призрак, снова ты"), self.bot, mention_store=self.store
        )
        self.assertEqual(notified2, [])
        self.assertEqual(self.session.send_message_calls(), [])

        # После истечения кулдауна срабатывает снова.
        self.store[self.target_id] -= 61
        notified3 = await process_message_triggers(
            self._group_message("Призрак, третий раз"), self.bot, mention_store=self.store
        )
        self.assertEqual(notified3, [self.target_id])
        self.assertEqual(len(self._dm_calls()), 1)

    async def test_word_boundary_no_trigger(self) -> None:
        notified = await process_message_triggers(
            self._group_message("Плетень у забора"), self.bot, mention_store=self.store
        )
        self.assertEqual(notified, [])
        self.assertEqual(self.session.send_message_calls(), [])

    async def test_private_chat_ignored_and_any_author_allowed(self) -> None:
        private = self._group_message("Призрак?", author_id=AUTHOR_TG, chat_id=AUTHOR_TG)
        notified = await process_message_triggers(private, self.bot, mention_store=self.store)
        self.assertEqual(notified, [])
        # Обычный участник (не админ) в группе триггерит так же, как любой автор.
        notified2 = await process_message_triggers(
            self._group_message("Призрак от обычного", author_id=999999),
            self.bot,
            mention_store=self.store,
        )
        self.assertEqual(notified2, [self.target_id])

    async def test_deactivated_admin_still_notified(self) -> None:
        await repo._execute(
            self.conn, "UPDATE admins SET is_active = 0 WHERE id = ?", self.target_id
        )
        await th.refresh_trigger_cache(self.conn)
        notified = await process_message_triggers(
            self._group_message("Призрак, ты деактивирован, но зовём"),
            self.bot,
            mention_store=self.store,
        )
        self.assertEqual(notified, [self.target_id])
        self.assertEqual(len(self._dm_calls()), 1)


class TestTriggerOwnerPanelFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_trigger_panel_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        self.target = await repo.create_admin(
            self.conn, tg_user_id=TARGET_TG, display_tag="ЦельАдмин", role="admin"
        )
        self.target_id = int(self.target["id"])
        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        for router_obj in (
            __import__("owner_handlers").router,
            __import__("summons_handlers").router,
            __import__("admin_handlers").router,
            __import__("broadcast_handlers").router,
            __import__("rp_handlers").router,
            __import__("moderation_handlers").router,
            __import__("handlers").admin_router,
            __import__("handlers").user_router,
        ):
            try:
                object.__setattr__(router_obj, "_parent_router", None)
            except Exception:
                pass
        self.dp = build_dispatcher()
        self.seq = {"u": 9000, "m": 0, "c": 0}
        th._last_mention_at.clear()
        th._cache_loaded = False

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _user(self, uid: int) -> User:
        return User(id=uid, is_bot=False, first_name="User")

    async def _callback(self, data: str, uid: int = OWNER) -> None:
        self.seq["u"] += 1
        self.seq["c"] += 1
        self.seq["m"] += 1
        panel_message = Message(
            message_id=self.seq["m"],
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=self._user(uid),
            text="panel",
        )
        callback = CallbackQuery(
            id=f"trig-{self.seq['c']}",
            from_user=self._user(uid),
            chat_instance="ci",
            data=data,
            message=panel_message,
        )
        await self.dp.feed_update(
            self.bot, Update(update_id=self.seq["u"], callback_query=callback)
        )

    async def _pm(self, text: str, uid: int = OWNER) -> None:
        self.seq["u"] += 1
        self.seq["m"] += 1
        message = Message(
            message_id=self.seq["m"],
            date=datetime.now(timezone.utc),
            chat=Chat(id=uid, type="private"),
            from_user=self._user(uid),
            text=text,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self.seq["u"], message=message))

    async def test_add_trigger_flow_and_validation(self) -> None:
        self.session.clear()
        await self._callback("triggers:menu")
        self.assertIn("triggers:add", self.session.callback_datas())

        await self._callback("triggers:add")
        self.session.clear()
        await self._pm("#Призрак")
        self.assertIn("только буквы", "\n".join(self.session.texts()))

        self.session.clear()
        await self._pm("Призрак")
        self.assertIn(f"triggers:admin:{self.target_id}", self.session.callback_datas())

        self.session.clear()
        await self._callback(f"triggers:admin:{self.target_id}")
        self.assertIn("triggers:confirm", self.session.callback_datas())

        self.session.clear()
        await self._callback("triggers:confirm")
        rows = await repo.list_mention_triggers(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tag"], "Призрак")
        self.assertEqual(int(rows[0]["admin_internal_id"]), self.target_id)
        # Кэш обновлён обработчиком confirm — поиск сразу находит совпадение.
        self.assertEqual(len(find_trigger_matches("Призрак, ты тут?")), 1)


if __name__ == "__main__":
    unittest.main()
