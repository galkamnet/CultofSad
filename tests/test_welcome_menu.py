"""Тесты Welcome Menu (/start): клавиатура, конфиг, хендлеры, маршрутизация."""

from __future__ import annotations

import os
import shutil
import sys
import time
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
import handlers._legacy as legacy_module  # noqa: E402
import repositories as repo  # noqa: E402
from config import Settings, settings  # noqa: E402
from handlers._legacy import _welcome_for_user, _welcome_menu_for_user  # noqa: E402
from handlers import (  # noqa: E402
    WELCOME_NEW_TEXT,
    WELCOME_RETURNING_TEXT,
    WELCOME_IN_TICKET_TEXT,
    WELCOME_TEXT,
    cmd_start,
    user_router,
    welcome_become_admin,
    welcome_create_ticket,
)
from keyboards import (  # noqa: E402
    MENU_BECOME_ADMIN_CALLBACK,
    MENU_CLOSE_TICKET_PREFIX,
    MENU_CONTINUE_TICKET_CALLBACK,
    MENU_CREATE_TICKET_CALLBACK,
    MENU_EXHALE_CALLBACK,
    MENU_MY_DIALOGS_CALLBACK,
    MENU_SETTINGS_CALLBACK,
    dynamic_welcome_keyboard,
    get_admin_personal_menu,
    get_owner_administration_panel,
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
    def test_callback_constants(self) -> None:
        self.assertEqual(MENU_CREATE_TICKET_CALLBACK, "menu:create_ticket")
        self.assertEqual(MENU_BECOME_ADMIN_CALLBACK, "menu:become_admin")
        self.assertEqual(MENU_SETTINGS_CALLBACK, "menu:settings")

    def test_new_user_keyboard_has_three_buttons(self) -> None:
        dump = _keyboard_dump(dynamic_welcome_keyboard(scenario="new"))
        self.assertEqual(
            dump,
            [
                [("💬 Начать разговор", "menu:create_ticket", None)],
                [("🤫 Просто выдохнуть", "menu:exhale", None)],
                [("🟢 Кто на смене?", "adm:who_on_shift", None)],
            ],
        )
        urls = [
            btn.url
            for row in dynamic_welcome_keyboard(scenario="new").inline_keyboard
            for btn in row
            if btn.url
        ]
        self.assertEqual(urls, [])

    def test_returning_user_keyboard_has_four_actions(self) -> None:
        dump = _keyboard_dump(dynamic_welcome_keyboard(scenario="returning"))
        self.assertEqual(
            dump,
            [
                [("💬 Начать разговор", "menu:create_ticket", None)],
                [("📝 Мои диалоги", "menu:my_dialogs", None)],
                [("⚙️ Настройки", "menu:settings", None)],
                [("🟢 Кто на смене?", "adm:who_on_shift", None)],
            ],
        )

    def test_in_ticket_keyboard_shows_ref_and_only_ticket_controls(self) -> None:
        dump = _keyboard_dump(
            dynamic_welcome_keyboard(
                scenario="in_ticket", ticket_ref="t_abcd1234", ticket_id=42
            )
        )
        self.assertEqual(
            dump,
            [
                [("💬 Продолжить диалог #t_abcd1234", "menu:continue_ticket", None)],
                [("📍 Мой тикет", "user:status", None)],
                [("✅ Закрыть обращение", "menu:close_ticket:42", None)],
                [("🟢 Кто на смене?", "adm:who_on_shift", None)],
            ],
        )

    def test_admin_and_owner_keyboards_differ(self) -> None:
        admin = _keyboard_dump(dynamic_welcome_keyboard(scenario="admin"))
        owner = _keyboard_dump(dynamic_welcome_keyboard(scenario="owner"))

        # Админский личный пульт — только «Моя смена».
        self.assertEqual(admin, [[("⏱️ Моя смена", "adm:my_shift", None)]])
        # Владельческое меню — только вход в админ-панель, без «Моя смена».
        self.assertEqual(owner, [[("⚙️ Администрация", "adm:panel", None)]])

        admin_texts = [row[0] for row in admin]
        owner_texts = [row[0] for row in owner]
        self.assertNotIn("Администрация", admin_texts)
        self.assertNotIn("Моя смена", owner_texts)
        self.assertNotIn("📋 Тикеты", owner_texts)
        self.assertNotIn("⏸️ Отдых", owner_texts)

    def test_personal_and_owner_menu_helpers(self) -> None:
        personal = _keyboard_dump(get_admin_personal_menu())
        owner_panel = _keyboard_dump(get_owner_administration_panel())

        self.assertEqual(personal, [[("⏱️ Моя смена", "adm:my_shift", None)]])
        self.assertEqual(owner_panel, [[("⚙️ Администрация", "adm:panel", None)]])
        self.assertNotIn("Моя смена", [row[0] for row in owner_panel])

    def test_no_url_buttons_in_any_scenario(self) -> None:
        for scenario in ("new", "returning", "in_ticket", "admin", "owner"):
            kb = dynamic_welcome_keyboard(
                scenario=scenario, ticket_ref="t_x", ticket_id=1
            )
            urls = [btn.url for row in kb.inline_keyboard for btn in row if btn.url]
            self.assertEqual(urls, [], scenario)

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
        self.assertEqual(text, WELCOME_NEW_TEXT)
        # /start намеренно отправляет только текст (без клавиатуры);
        # inline-меню с кнопками восстанавливается после создания тикета.
        self.assertNotIn("reply_markup", kwargs)
        self.assertEqual(await self._ticket_count(), 0)

    async def _ticket_count(self) -> int:
        cursor = await self.conn.execute("SELECT COUNT(*) FROM tickets")
        row = await cursor.fetchone()
        return int(row[0])

    async def test_cmd_start_help_group_does_not_create_ticket(self) -> None:
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=9003),
            text="/start help_group",
            answer=AsyncMock(),
        )

        await cmd_start(message)  # type: ignore[arg-type]

        call = message.answer.await_args
        self.assertIsNotNone(call)
        text = call.args[0]
        self.assertIn("перешли из группы", text)
        self.assertEqual(await self._ticket_count(), 0)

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
        ]
        self.assertEqual(
            callbacks,
            [
                "menu:create_ticket",
                "menu:my_dialogs",
                "menu:settings",
                "adm:who_on_shift",
            ],
        )
        self.assertNotIn("menu:become_admin", callbacks)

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

        self.assertTrue(any(WELCOME_NEW_TEXT in (t or "") for t in send_texts), send_texts)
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


class TestWelcomePerformance(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_welcome_perf_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        self._get_conn_patch = patch.object(
            handlers_module, "get_conn", lambda: self.conn
        )
        self._get_conn_patch.start()
        self._legacy_get_conn_patch = patch.object(
            legacy_module, "get_conn", lambda: self.conn
        )
        self._legacy_get_conn_patch.start()
        self.category = await repo.create_category(
            self.conn, name="Техподдержка", slug="perf_test"
        )
        self.returning = await repo.ensure_user(self.conn, 8101)
        self.in_ticket = await repo.ensure_user(self.conn, 8102)
        await repo.create_ticket(
            self.conn,
            user_id=self.in_ticket["id"],
            category_id=self.category["id"],
        )
        await self.conn.commit()

    async def asyncTearDown(self) -> None:
        self._get_conn_patch.stop()
        self._legacy_get_conn_patch.stop()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_scenario_detection_under_100ms(self) -> None:
        user_row = await repo.get_user_by_tg_id(self.conn, 8102)
        assert user_row is not None
        # Прогрев: первый запрос может быть дороже из-за кэшей/планировщика.
        for _ in range(5):
            await _welcome_for_user(
                self.conn, 8102, username=None, user_row=user_row, is_new=False
            )
        start = time.perf_counter()
        for _ in range(100):
            await _welcome_for_user(
                self.conn, 8102, username=None, user_row=user_row, is_new=False
            )
        avg = (time.perf_counter() - start) / 100
        self.assertLess(avg, 0.1, f"{avg * 1000:.2f} ms на сценарий")

    async def test_cmd_start_end_to_end_under_100ms(self) -> None:
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=8101), text="/start", answer=AsyncMock()
        )
        for _ in range(5):
            await cmd_start(message)  # type: ignore[arg-type]
        start = time.perf_counter()
        for _ in range(50):
            await cmd_start(message)  # type: ignore[arg-type]
        avg = (time.perf_counter() - start) / 50
        self.assertLess(avg, 0.1, f"{avg * 1000:.2f} ms на /start")

    async def test_start_is_text_only_for_admins_and_owners(self) -> None:
        await repo.create_admin(
            self.conn, tg_user_id=8201, display_tag="PerfAdmin", role="admin"
        )
        await repo.create_admin(
            self.conn, tg_user_id=8202, display_tag="PerfOwner", role="owner"
        )
        await repo.ensure_user(self.conn, 8201)
        await repo.ensure_user(self.conn, 8202)
        await self.conn.commit()

        for tg_id in (8201, 8202):
            message = SimpleNamespace(
                from_user=SimpleNamespace(id=tg_id), text="/start", answer=AsyncMock()
            )
            await cmd_start(message)  # type: ignore[arg-type]
            # Текст без клавиатуры: меню с кнопками приходит после тикета.
            self.assertNotIn("reply_markup", message.answer.call_args.kwargs)

    async def test_welcome_menu_keyboard_includes_who_on_shift(self) -> None:
        user = await repo.ensure_user(self.conn, 9010)
        text, markup, has_active = await _welcome_menu_for_user(self.conn, user)
        self.assertFalse(has_active)
        self.assertEqual(text, WELCOME_RETURNING_TEXT)
        buttons = [
            (btn.text, btn.callback_data)
            for row in markup.inline_keyboard
            for btn in row
        ]
        self.assertIn(("🟢 Кто на смене?", "adm:who_on_shift"), buttons)

if __name__ == "__main__":
    unittest.main()