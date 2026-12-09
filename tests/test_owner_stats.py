"""Тесты /owner_stats: только интерфейс поверх существующей статистики."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111,222")

import database  # noqa: E402
import owner_handlers  # noqa: E402
import repositories as repo  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from owner_handlers import (  # noqa: E402
    OWNER_STATS_PERIOD_WORDS,
    format_owner_stats_report,
)


class RecordingSession(BaseSession):
    """Минимальная замена Telegram-сессии: записывает отправленные сообщения."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[object] = []
        self.edited: list[object] = []
        self._next_id = 5000

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        if name == "SendMessage":
            self.sent.append(method)
            self._next_id += 1
            return SimpleNamespace(message_id=self._next_id)
        if name == "EditMessageText":
            self.edited.append(method)
            self._next_id += 1
            return SimpleNamespace(message_id=self._next_id)
        return True

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError
        yield  # pragma: no cover

    async def close(self) -> None:
        pass


class FakeCallbackMessage:
    def __init__(self) -> None:
        self.text: str | None = None
        self.reply_markup = None

    async def edit_text(self, text, reply_markup=None, **kwargs):
        self.text = text
        self.reply_markup = reply_markup

    async def answer(self, text, reply_markup=None, **kwargs):
        self.text = text
        self.reply_markup = reply_markup


class FakeCallback:
    def __init__(self, data: str, user_id: int = 111) -> None:
        self.data = data
        self.id = f"cb-{data}"
        self.from_user = SimpleNamespace(id=user_id)
        self.message = FakeCallbackMessage()
        self.answer_text: str | None = None

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.answer_text = text


class TestOwnerStatsFormatting(unittest.TestCase):
    def summary(self) -> list[dict]:
        return [
            {
                "admin_id": 1,
                "display_tag": "Alpha",
                "messages_count": 5,
                "actions_count": 2,
                "tickets_taken": 1,
            },
            {
                "admin_id": 2,
                "display_tag": "Beta",
                "messages_count": 3,
                "actions_count": 4,
                "tickets_taken": 2,
            },
            {
                "admin_id": 3,
                "display_tag": "Gamma",
                "messages_count": 3,
                "actions_count": 1,
                "tickets_taken": 0,
            },
            {
                "admin_id": 4,
                "display_tag": "Delta",
                "messages_count": 0,
                "actions_count": 9,
                "tickets_taken": 0,
            },
        ]

    def test_report_period_totals_and_top3(self) -> None:
        text = format_owner_stats_report(self.summary(), "week")
        self.assertIn("📊 Статистика команды за неделю", text)
        self.assertIn("👥 Активных админов: 4", text)
        self.assertIn("📨 Всего сообщений: 11", text)
        self.assertIn("🎫 Закрыто тикетов: 3", text)
        self.assertIn("⏱️ Ср. время ответа: — мин", text)
        self.assertIn("🔝 Топ-3: @Alpha (5), @Beta (3), @Gamma (3)", text)
        self.assertNotIn("@Delta", text)

    def test_all_time_label(self) -> None:
        text = format_owner_stats_report(self.summary(), "all_time")
        self.assertIn("📊 Статистика команды за всё время", text)

    def test_empty_summary(self) -> None:
        text = format_owner_stats_report([], "month")
        self.assertIn("📊 Статистика команды за месяц", text)
        self.assertIn("👥 Активных админов: 0", text)
        self.assertIn("📨 Всего сообщений: 0", text)
        self.assertIn("🔝 Топ-3: —", text)

    def test_handle_without_hash(self) -> None:
        text = format_owner_stats_report(
            [{"admin_id": 1, "display_tag": "#Legacy", "messages_count": 1, "actions_count": 0, "tickets_taken": 0}],
            "week",
        )
        self.assertIn("@Legacy (1)", text)
        self.assertNotIn("##Legacy", text)

    def test_handle_without_at(self) -> None:
        text = format_owner_stats_report(
            [
                {
                    "admin_id": 1,
                    "display_tag": "@Legacy",
                    "messages_count": 1,
                    "actions_count": 0,
                    "tickets_taken": 0,
                }
            ],
            "week",
        )
        self.assertIn("@Legacy (1)", text)
        self.assertNotIn("@@Legacy", text)


class TestOwnerStatsPeriodPass(unittest.IsolatedAsyncioTestCase):
    async def test_period_is_passed_to_repo(self) -> None:
        conn = object()
        summary = [
            {
                "admin_id": 1,
                "display_tag": "Alpha",
                "messages_count": 2,
                "actions_count": 1,
                "tickets_taken": 1,
            }
        ]
        for period in ("week", "month", "all_time"):
            with self.subTest(period=period):
                callback = FakeCallback(f"owner_stats_period:{period}")
                with patch.object(
                    owner_handlers, "get_conn", return_value=conn
                ), patch.object(
                    owner_handlers.repo,
                    "try_mark_callback_processed",
                    new=AsyncMock(return_value=True),
                ), patch.object(
                    owner_handlers.repo,
                    "get_all_admins_summary",
                    new=AsyncMock(return_value=summary),
                ) as mock_summary:
                    await owner_handlers.owner_stats_period_callback(callback)

                mock_summary.assert_awaited_once_with(conn, period)
                self.assertIn(OWNER_STATS_PERIOD_WORDS[period], callback.message.text)
                period_button = next(
                    button
                    for row in callback.message.reply_markup.inline_keyboard
                    for button in row
                    if button.callback_data == f"owner_stats_period:{period}"
                )
                self.assertIsNotNone(period_button)

    async def test_invalid_period_does_not_call_repo(self) -> None:
        callback = FakeCallback("owner_stats_period:day")
        with patch.object(
            owner_handlers, "get_conn", return_value=object()
        ) as mock_get_conn, patch.object(
            owner_handlers.repo,
            "try_mark_callback_processed",
            new=AsyncMock(),
        ) as mock_mark:
            await owner_handlers.owner_stats_period_callback(callback)

        mock_get_conn.assert_not_called()
        mock_mark.assert_not_called()
        self.assertEqual(callback.answer_text, "Неизвестный период.")


class TestOwnerStatsCommand(unittest.IsolatedAsyncioTestCase):
    async def test_menu_lists_three_periods(self) -> None:
        message = FakeCallbackMessage()
        await owner_handlers.cmd_owner_stats(message)  # type: ignore[arg-type]
        self.assertIn("Выберите период", message.text)
        rows = message.reply_markup.inline_keyboard
        self.assertEqual(len(rows[0]), 3)
        self.assertEqual(
            [button.text for button in rows[0]],
            ["📅 Неделя", "🗓️ Месяц", "♾️ Все время"],
        )
        self.assertEqual(
            [button.callback_data for button in rows[0]],
            [
                "owner_stats_period:week",
                "owner_stats_period:month",
                "owner_stats_period:all_time",
            ],
        )


class TestOwnerStatsIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_owner_stats_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        await repo.ensure_owner_admin(self.conn, 111, "TestOwner")

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_reports_use_repo_data_for_each_period(self) -> None:
        support = await repo.get_category_by_slug(self.conn, "support")
        user = await repo.ensure_user(self.conn, 311)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        recent = now.strftime("%Y-%m-%d %H:%M:%S")
        twenty_days = (now - timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S")
        forty_days = (now - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")

        alpha = await repo.create_admin(
            self.conn, tg_user_id=211, display_tag="Alpha", role="admin"
        )
        beta = await repo.create_admin(
            self.conn, tg_user_id=225, display_tag="Beta", role="admin"
        )
        delta = await repo.create_admin(
            self.conn, tg_user_id=244, display_tag="Delta", role="admin"
        )
        gamma = await repo.create_admin(
            self.conn, tg_user_id=233, display_tag="Gamma", role="admin"
        )
        await repo.set_admin_active(self.conn, gamma["id"], False)

        ticket = await repo.create_ticket(
            self.conn, user_id=user["id"], category_id=support["id"]
        )
        for admin_id, created_at, tg_message_id in (
            (alpha["id"], recent, 9001),
            (alpha["id"], recent, 9002),
            (beta["id"], twenty_days, 9003),
            (delta["id"], forty_days, 9004),
        ):
            await self.conn.execute(
                """
                INSERT INTO messages (
                    ticket_id, sender_type, sender_admin_id, sender_tag_snapshot,
                    tg_chat_id, tg_message_id, kind, text, created_at
                ) VALUES (?, 'admin', ?, 'Tag', 311, ?, 'text', 'x', ?)
                """,
                (ticket["id"], admin_id, tg_message_id, created_at),
            )
        await repo.log_admin_activity(
            self.conn,
            alpha["id"],
            "take_ticket",
            ticket_id=ticket["id"],
            created_at=recent,
        )
        await repo.log_admin_activity(
            self.conn,
            beta["id"],
            "take_ticket",
            ticket_id=ticket["id"],
            created_at=twenty_days,
        )
        await repo.log_admin_activity(
            self.conn,
            delta["id"],
            "take_ticket",
            ticket_id=ticket["id"],
            created_at=forty_days,
        )
        await self.conn.commit()

        for period in ("week", "month", "all_time"):
            with self.subTest(period=period):
                expected = await repo.get_all_admins_summary(self.conn, period)
                expected_messages = sum(
                    int(item["messages_count"]) for item in expected
                )
                expected_tickets = sum(int(item["tickets_taken"]) for item in expected)
                callback = FakeCallback(f"owner_stats_period:{period}")
                await owner_handlers.owner_stats_period_callback(callback)
                text = callback.message.text or ""

                self.assertIn(f"📊 Статистика команды за {OWNER_STATS_PERIOD_WORDS[period]}", text)
                self.assertIn(f"👥 Активных админов: {len(expected)}", text)
                self.assertIn(f"📨 Всего сообщений: {expected_messages}", text)
                self.assertIn(f"🎫 Закрыто тикетов: {expected_tickets}", text)
                self.assertNotIn("@Gamma", text)

        week = await repo.get_all_admins_summary(self.conn, "week")
        all_time = await repo.get_all_admins_summary(self.conn, "all_time")
        self.assertNotEqual(
            sum(item["messages_count"] for item in week),
            sum(item["messages_count"] for item in all_time),
        )
        # Месяц и всё время могут совпадать в зависимости от даты, но оба
        # должны использовать свой период: это проверяется сверху по expected.

    async def test_command_filter_requires_owner(self) -> None:
        await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="Plain", role="admin"
        )
        owner_filter = owner_handlers.IsOwnerFilter()
        self.assertFalse(
            await owner_filter(SimpleNamespace(from_user=SimpleNamespace(id=555)))
        )
        self.assertTrue(
            await owner_filter(SimpleNamespace(from_user=SimpleNamespace(id=111)))
        )


class TestOwnerStatsDispatcher(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_owner_stats_dp_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        await repo.ensure_owner_admin(self.conn, 111, "TestOwner")
        await repo.create_admin(
            self.conn, tg_user_id=555, display_tag="Plain", role="admin"
        )

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_command_and_period_callback_through_dispatcher(self) -> None:
        from aiogram import Bot
        from aiogram.types import CallbackQuery, Chat, Message, Update, User
        from main import build_dispatcher

        session = RecordingSession()
        bot = Bot(token="123456789:test-token-for-imports", session=session)
        dispatcher = build_dispatcher()
        owner = User(id=111, is_bot=False, first_name="Owner")
        plain = User(id=555, is_bot=False, first_name="Plain")
        chat = Chat(id=111, type="private")

        await dispatcher.feed_update(
            bot,
            Update(
                update_id=1,
                message=Message(
                    message_id=1,
                    date=datetime.now(),
                    chat=chat,
                    from_user=owner,
                    text="/owner_stats",
                ),
            ),
        )
        self.assertEqual(len(session.sent), 1)
        menu = session.sent[0]
        self.assertIn("Выберите период", menu.text)
        self.assertEqual(
            [button.text for button in menu.reply_markup.inline_keyboard[0]],
            ["📅 Неделя", "🗓️ Месяц", "♾️ Все время"],
        )

        before = len(session.sent)
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=2,
                message=Message(
                    message_id=2,
                    date=datetime.now(),
                    chat=Chat(id=555, type="private"),
                    from_user=plain,
                    text="/owner_stats",
                ),
            ),
        )
        self.assertEqual(len(session.sent), before)

        menu_message = Message(
            message_id=3,
            date=datetime.now(),
            chat=chat,
            from_user=owner,
            text=menu.text,
            reply_markup=menu.reply_markup,
        )
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=3,
                callback_query=CallbackQuery(
                    id="cb-owner-stats-week",
                    from_user=owner,
                    chat_instance="111",
                    data="owner_stats_period:week",
                    message=menu_message,
                ),
            ),
        )
        self.assertTrue(session.edited)
        self.assertIn("📊 Статистика команды за неделю", session.edited[-1].text)
        self.assertIn("👥 Активных админов:", session.edited[-1].text)
        self.assertIn("🔝 Топ-3:", session.edited[-1].text)


if __name__ == "__main__":
    unittest.main()