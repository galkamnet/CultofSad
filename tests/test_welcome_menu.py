"""Тесты Welcome Menu (/start): клавиатура, конфиг, хендлеры, маршрутизация."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111,222")

import database  # noqa: E402
import handlers as handlers_module  # noqa: E402
import repositories as repo  # noqa: E402
from config import Settings, settings  # noqa: E402
from handlers import WELCOME_TEXT, cmd_start, user_router, welcome_become_admin, welcome_create_ticket  # noqa: E402
from keyboards import (  # noqa: E402
    MENU_BECOME_ADMIN_CALLBACK,
    MENU_CREATE_TICKET_CALLBACK,
    welcome_menu_keyboard,
)
from states import TicketCreation  # noqa: E402


class FakeState:
    """Минимальный FSMContext-заменитель для прямых вызовов хендлеров."""

    def __init__(self) -> None:
        self.state = None
        self.data: dict = {}
        self.cleared = False

    async def set_state(self, state) -> None:
        self.state = state

    async def set_data(self, data: dict) -> None:
        self.data = data

    async def get_data(self) -> dict:
        return dict(self.data)

    async def clear(self) -> None:
        self.state = None
        self.data = {}
        self.cleared = True


def _keyboard_dump(markup):
    return [
        [(btn.text, btn.callback_data, btn.url) for btn in row]
        for row in markup.inline_keyboard
    ]


class TestWelcomeKeyboardAndConfig(unittest.TestCase):
    def test_welcome_keyboard_structure_and_defaults(self) -> None:
        self.assertEqual(MENU_CREATE_TICKET_CALLBACK, "menu:create_ticket")
        self.assertEqual(MENU_BECOME_ADMIN_CALLBACK, "menu:become_admin")

        kb = welcome_menu_keyboard()
        self.assertEqual(
            _keyboard_dump(kb),
            [
                [("🎫 Создать обращение", "menu:create_ticket", None)],
                [
                    ("📜 Правила сервиса", None, "https://t.me/CULTOFTHESADER/3"),
                    ("📢 Наш канал", None, "https://t.me/CU666LTssaDD"),
                ],
                [("💬 Стать админом", "menu:become_admin", None)],
            ],
        )

    def test_welcome_keyboard_custom_urls(self) -> None:
        kb = welcome_menu_keyboard(
            channel_url="https://t.me/custom_channel",
            rules_post_url="https://t.me/custom_channel/99",
        )
        urls = [btn.url for row in kb.inline_keyboard for btn in row if btn.url]
        self.assertEqual(
            urls,
            ["https://t.me/custom_channel/99", "https://t.me/custom_channel"],
        )

    def test_config_welcome_defaults(self) -> None:
        cfg = Settings(bot_token="123456789:test-token-for-imports", admin_group_id=-1001)
        self.assertEqual(cfg.channel_url, "https://t.me/CU666LTssaDD")
        self.assertEqual(cfg.rules_post_url, "https://t.me/CULTOFTHESADER/3")
        self.assertEqual(cfg.support_username, "@TEH33helL7bot")
        # Глобальные настройки в тестовом окружении — те же дефолты из .env.example.
        self.assertEqual(settings.channel_url, cfg.channel_url)
        self.assertEqual(settings.rules_post_url, cfg.rules_post_url)
        self.assertEqual(settings.support_username, cfg.support_username)

    def test_config_empty_welcome_values_fall_back_to_defaults(self) -> None:
        cfg = Settings(
            bot_token="123456789:test-token-for-imports",
            admin_group_id=-1001,
            channel_url="  ",
            rules_post_url="",
            support_username="",
        )
        self.assertEqual(cfg.channel_url, "https://t.me/CU666LTssaDD")
        self.assertEqual(cfg.rules_post_url, "https://t.me/CULTOFTHESADER/3")
        self.assertEqual(cfg.support_username, "@TEH33helL7bot")


class TestWelcomeHandlers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_welcome_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        self._get_conn_patch = patch.object(
            handlers_module, "get_conn", lambda: self.conn
        )
        self._get_conn_patch.start()

    async def asyncTearDown(self) -> None:
        self._get_conn_patch.stop()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_cmd_start_shows_welcome_menu(self) -> None:
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=9001),
            text="/start",
            answer=AsyncMock(),
        )
        await cmd_start(message)  # type: ignore[arg-type]

        message.answer.assert_awaited_once()
        args, kwargs = message.answer.call_args
        text = args[0] if args else kwargs.get("text", "")
        self.assertIn("CULT OF THE SAD", text)
        self.assertIn("Добро пожаловать. Мы здесь, чтобы слушать и помогать анонимно.", text)
        dump = _keyboard_dump(kwargs["reply_markup"])
        self.assertEqual(dump[0], [("🎫 Создать обращение", "menu:create_ticket", None)])
        self.assertEqual(dump[1][0][2], "https://t.me/CULTOFTHESADER/3")
        self.assertEqual(dump[1][1][2], "https://t.me/CU666LTssaDD")
        self.assertEqual(dump[2], [("💬 Стать админом", "menu:become_admin", None)])

    async def test_create_ticket_callback_shows_categories_and_sets_state(self) -> None:
        state = FakeState()
        callback_message = SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock())
        callback = SimpleNamespace(
            id="cb-welcome-create-1",
            from_user=SimpleNamespace(id=9002),
            data="menu:create_ticket",
            message=callback_message,
            answer=AsyncMock(),
        )

        await welcome_create_ticket(callback, state)  # type: ignore[arg-type]

        self.assertEqual(
            getattr(state.state, "state", None),
            TicketCreation.selecting_category.state,
        )
        callback_message.edit_text.assert_awaited_once()
        args, kwargs = callback_message.edit_text.call_args
        self.assertIn("Выберите категорию обращения", args[0])
        callbacks = [
            btn.callback_data
            for row in kwargs["reply_markup"].inline_keyboard
            for btn in row
        ]
        self.assertTrue(callbacks)
        self.assertTrue(all(cb.startswith("cat:") for cb in callbacks))

    async def test_become_admin_callback_shows_support_and_welcome_keyboard(self) -> None:
        state = FakeState()
        callback_message = SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock())
        callback = SimpleNamespace(
            id="cb-welcome-admin-1",
            from_user=SimpleNamespace(id=9003),
            data="menu:become_admin",
            message=callback_message,
            answer=AsyncMock(),
        )

        await welcome_become_admin(callback, state)  # type: ignore[arg-type]

        self.assertTrue(state.cleared)
        callback_message.edit_text.assert_awaited_once()
        args, kwargs = callback_message.edit_text.call_args
        self.assertIn(
            f"Для подачи заявки напишите нашей технической поддержке: {settings.support_username}",
            args[0],
        )
        callbacks = [
            btn.callback_data
            for row in kwargs["reply_markup"].inline_keyboard
            for btn in row
            if btn.callback_data
        ]
        self.assertIn("menu:create_ticket", callbacks)
        self.assertIn("menu:become_admin", callbacks)

    async def test_banned_user_blocked_on_create_ticket(self) -> None:
        await repo.ensure_user(self.conn, 9004)
        await self.conn.execute(
            "UPDATE users SET is_banned = 1 WHERE tg_user_id = ?", (9004,)
        )
        await self.conn.commit()

        state = FakeState()
        callback_message = SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock())
        callback = SimpleNamespace(
            id="cb-welcome-banned-1",
            from_user=SimpleNamespace(id=9004),
            data="menu:create_ticket",
            message=callback_message,
            answer=AsyncMock(),
        )

        await welcome_create_ticket(callback, state)  # type: ignore[arg-type]

        callback_message.edit_text.assert_not_awaited()
        # Тишина при бане: callback подтверждается без текста и без alert.
        callback.answer.assert_awaited_once()
        _, kwargs = callback.answer.call_args
        self.assertFalse(kwargs.get("show_alert"))
        self.assertIsNone(kwargs.get("text"))


class TestWelcomeDispatcherRouting(unittest.IsolatedAsyncioTestCase):
    """Маршрутизация фильтров через dp.feed_update (без живого Telegram)."""

    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_welcome_router_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_feed_update_start_and_menu_callbacks(self) -> None:
        from aiogram import Bot, Dispatcher
        from aiogram.client.session.base import BaseSession
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.types import CallbackQuery, Chat, Message, Update, User

        class MockSession(BaseSession):
            """Записывает вызовы Telegram API, сеть не трогает (aiogram 3.34)."""

            def __init__(self) -> None:
                super().__init__()
                self.calls = []
                self._next_id = 1000

            async def make_request(self, bot, method, timeout=None):
                self.calls.append(method)
                name = type(method).__name__
                if name == "AnswerCallbackQuery":
                    return True
                if name in {"SendMessage", "EditMessageText", "EditMessageReplyMarkup"}:
                    self._next_id += 1
                    return SimpleNamespace(message_id=self._next_id)
                return True

            async def stream_content(self, *args, **kwargs):  # pragma: no cover
                raise NotImplementedError
                yield  # noqa: unreachable

            async def close(self) -> None:
                pass

        session = MockSession()

        bot = Bot(token="123456789:test-token-for-imports", session=session)
        try:
            dispatcher = Dispatcher(storage=MemoryStorage())
            dispatcher.include_router(user_router)
        except RuntimeError:
            # В полном сьюте test_module2 уже прицепил user_router к своему
            # Dispatcher через build_dispatcher(); переиспользуем тот родительский.
            dispatcher = user_router.parent_router  # type: ignore[assignment]

        user = User(id=9100, is_bot=False, first_name="Test")
        chat = Chat(id=9100, type="private")

        async def feed(update: Update) -> None:
            await dispatcher.feed_update(bot, update)

        try:
            start_msg = Message(
                message_id=1,
                date=datetime.now(),
                chat=chat,
                from_user=user,
                text="/start",
            )
            await feed(Update(update_id=1, message=start_msg))

            cb_create = CallbackQuery(
                id="cb-dispatch-create-1",
                from_user=user,
                chat_instance="9100",
                data="menu:create_ticket",
                message=Message(
                    message_id=2,
                    date=datetime.now(),
                    chat=chat,
                    from_user=user,
                    text=WELCOME_TEXT,
                ),
            )
            await feed(Update(update_id=2, callback_query=cb_create))

            cb_admin = CallbackQuery(
                id="cb-dispatch-admin-1",
                from_user=user,
                chat_instance="9100",
                data="menu:become_admin",
                message=Message(
                    message_id=3,
                    date=datetime.now(),
                    chat=chat,
                    from_user=user,
                    text=WELCOME_TEXT,
                ),
            )
            await feed(Update(update_id=3, callback_query=cb_admin))
        finally:
            await bot.session.close()

        calls = session.calls  # type: ignore[attr-defined]
        send_texts = [
            getattr(m, "text", "") for m in calls if type(m).__name__ == "SendMessage"
        ]
        edit_texts = [
            getattr(m, "text", "") for m in calls if type(m).__name__ == "EditMessageText"
        ]

        self.assertTrue(any("CULT OF THE SAD" in (t or "") for t in send_texts), send_texts)
        self.assertTrue(
            any("Выберите категорию обращения" in (t or "") for t in edit_texts),
            edit_texts,
        )
        self.assertTrue(
            any(
                f"технической поддержке: {settings.support_username}" in (t or "")
                for t in edit_texts
            ),
            edit_texts,
        )


if __name__ == "__main__":
    unittest.main()
