"""Тесты контекстной справки «ℹ️ История»: сбор, форматирование, кнопка, хендлер."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from handlers import sync_ticket_card_keyboards, ticket_history_callback  # noqa: E402
from main import build_dispatcher  # noqa: E402
from keyboards import ticket_card_keyboard  # noqa: E402
from ticket_history import collect_user_history, format_history_block  # noqa: E402

ADMIN_TG = 7101
CHAT_ONLY_ADMIN_TG = 7103
USER_TG = 7102
OTHER_USER_TG = 7104
GROUP_ID = -1001234567890


class ScriptedSession(BaseSession):
    """Session-заглушка: пишет вызовы API и не ходит в Telegram."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.last_edit_text: str | None = None

    async def make_request(self, bot, method, timeout=5, **kwargs):
        name = type(method).__name__
        if name == "EditMessageText":
            text = str(getattr(method, "text", "") or "")
            if text == self.last_edit_text:
                # Как Telegram: повтор того же текста отклоняется.
                raise Exception("Bad Request: message is not modified")
            self.last_edit_text = text
            self.calls.append(method)
            return SimpleNamespace(message_id=9000 + len(self.calls))
        self.calls.append(method)
        if name in {"SendMessage", "EditMessageReplyMarkup"}:
            return SimpleNamespace(message_id=9000 + len(self.calls))
        return True

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def close(self) -> None:
        pass

    def named(self, name: str) -> list[object]:
        return [call for call in self.calls if type(call).__name__ == name]

    def edits(self) -> list[object]:
        return self.named("EditMessageText")


class TicketHistoryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_history_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self.admin = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="HistAdmin", role="admin"
        )
        self.chat_only = await repo.create_admin(
            self.conn, tg_user_id=CHAT_ONLY_ADMIN_TG, display_tag="ChatOnly", role="admin"
        )
        support = await repo.get_category_by_slug(self.conn, "support")
        chat = await repo.get_category_by_slug(self.conn, "chat")
        await repo.insert_admin_categories(self.conn, self.admin["id"], [support["id"]])
        await repo.insert_admin_categories(self.conn, self.chat_only["id"], [chat["id"]])
        await repo.create_category(self.conn, name="Школа", slug="school")
        await repo.create_category(self.conn, name="Работа", slug="work")
        await repo.create_category(self.conn, name="Отношения", slug="relations")

        self.user = await repo.ensure_user(self.conn, USER_TG)
        self.other_user = await repo.ensure_user(self.conn, OTHER_USER_TG)

        self.session = ScriptedSession()
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        self.old_closed = await self._make_ticket("universal", now - timedelta(days=40))
        await self._close_and_backdate(self.old_closed, now - timedelta(days=39))
        await self._add_messages(self.old_closed["id"], ["старое1", "старое2"], now - timedelta(days=39))

        self.mid_closed = await self._make_ticket("school", now - timedelta(days=3))
        await self._close_and_backdate(self.mid_closed, now - timedelta(days=2))
        await self._add_messages(
            self.mid_closed["id"],
            ["первое", "второе", "третье", "четвёртое"],
            now - timedelta(days=2),
        )

        self.prev_work = await self._make_ticket("work", now - timedelta(days=10))
        self.prev_relations = await self._make_ticket("relations", now - timedelta(days=20))
        self.current = await self._make_ticket("support", now)

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- helpers ---

    async def _make_ticket(self, slug: str, when: datetime):
        category = await repo.get_category_by_slug(self.conn, slug)
        ticket = await repo.create_ticket(
            self.conn, user_id=self.user["id"], category_id=category["id"]
        )
        await self._set_ticket_time(ticket["id"], when)
        return ticket

    async def _set_ticket_time(self, ticket_id: int, when: datetime) -> None:
        await self.conn.execute(
            "UPDATE tickets SET created_at = ? WHERE id = ?",
            (when.strftime("%Y-%m-%d %H:%M:%S"), ticket_id),
        )
        await self.conn.commit()

    async def _close_and_backdate(self, ticket, when: datetime):
        closed = await repo.close_ticket(self.conn, ticket["id"])
        self.assertIsNotNone(closed)
        await self.conn.execute(
            "UPDATE tickets SET closed_at = ? WHERE id = ?",
            (when.strftime("%Y-%m-%d %H:%M:%S"), ticket["id"]),
        )
        await self.conn.commit()
        return closed

    async def _add_messages(self, ticket_id: int, texts: list[str], when: datetime) -> None:
        for index, text in enumerate(texts):
            await repo.insert_message(
                self.conn,
                ticket_id=ticket_id,
                sender_type="user",
                tg_chat_id=USER_TG,
                tg_message_id=5000 + index,
                kind="text",
                text=text,
            )
        await self.conn.execute(
            "UPDATE messages SET created_at = ? WHERE ticket_id = ?",
            (when.strftime("%Y-%m-%d %H:%M:%S"), ticket_id),
        )
        await self.conn.commit()

    def _callback(
        self,
        user_id: int,
        data: str,
        message_id: int = 7700,
        callback_id: str | None = None,
    ) -> CallbackQuery:
        message = Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(id=user_id, is_bot=False, first_name="Admin"),
            text="карточка",
        ).as_(self.bot)
        callback = CallbackQuery(
            id=callback_id or f"cb-history-{message_id}",
            from_user=User(id=user_id, is_bot=False, first_name="Admin"),
            chat_instance="1",
            message=message,
            data=data,
        )
        return callback.as_(self.bot)

    def _buttons(self, markup) -> list[tuple[str, str]]:
        return [
            (button.text, button.callback_data or "")
            for row in markup.inline_keyboard
            for button in row
        ]

    # --- tests ---

    async def test_collect_stats_topics_and_last_closed_quote(self) -> None:
        history = await collect_user_history(self.conn, self.user["id"], self.current["id"])

        self.assertEqual(history["total"], 5)
        self.assertEqual(
            history["topics"],
            ["Школа", "Работа", "Отношения"],
        )
        self.assertEqual(history["last_closed"]["public_ref"], self.mid_closed["public_ref"])
        self.assertEqual(
            history["quotes"],
            ["второе", "третье", "четвёртое"],
        )

        block = format_history_block(history)
        self.assertIn("Всего обращений: 5 (включая текущее)", block)
        self.assertIn("🏷 <b>Прошлые темы</b>", block)
        self.assertIn("Школа, Работа, Отношения", block)
        self.assertIn(f"Из тикета {self.mid_closed['public_ref']}", block)
        self.assertIn("> второе", block)
        self.assertIn("> четвёртое", block)
        self.assertNotIn("> первое", block)
        self.assertNotIn("> старое1", block)

    async def test_first_contact_has_friendly_empty_state(self) -> None:
        ticket = await repo.create_ticket(
            self.conn,
            user_id=self.other_user["id"],
            category_id=(await repo.get_category_by_slug(self.conn, "support"))["id"],
        )
        history = await collect_user_history(self.conn, self.other_user["id"], ticket["id"])

        self.assertEqual(history["total"], 1)
        self.assertEqual(history["topics"], [])
        self.assertIsNone(history["last_closed"])
        block = format_history_block(history)
        self.assertIn("История пуста, это первое обращение", block)
        self.assertNotIn("Прошлые темы", block)

    async def test_quote_is_truncated_to_200_chars(self) -> None:
        long_ticket = await self._make_ticket("support", datetime.now(timezone.utc).replace(tzinfo=None))
        await self._close_and_backdate(long_ticket, datetime.now(timezone.utc).replace(tzinfo=None))
        await self._add_messages(long_ticket["id"], ["а" * 500], datetime.now(timezone.utc).replace(tzinfo=None))

        history = await collect_user_history(self.conn, self.user["id"], self.current["id"])
        block = format_history_block(history)

        quote_lines = [line for line in block.splitlines() if line.startswith("> ")]
        self.assertTrue(quote_lines)
        self.assertEqual(len(quote_lines[-1]), 202)  # "> " + 200 символов
        self.assertTrue(quote_lines[-1].endswith("…"))

    async def test_quote_is_html_escaped(self) -> None:
        amp = chr(38)
        ticket = await self._make_ticket("support", datetime.now(timezone.utc).replace(tzinfo=None))
        await self._close_and_backdate(ticket, datetime.now(timezone.utc).replace(tzinfo=None))
        raw = "<b>важно</b> " + amp + " <i>да</i>"
        await self._add_messages(
            ticket["id"],
            [raw],
            datetime.now(timezone.utc).replace(tzinfo=None),
        )

        history = await collect_user_history(self.conn, self.user["id"], self.current["id"])
        block = format_history_block(history)
        expected = (
            amp + "lt;b" + amp + "gt;важно" +
            amp + "lt;/b" + amp + "gt; " +
            amp + "amp; " +
            amp + "lt;i" + amp + "gt;да" +
            amp + "lt;/i" + amp + "gt;"
        )
        self.assertIn(expected, block)
        self.assertNotIn("<b>важно</b>", block)

    async def test_quote_total_length_is_capped(self) -> None:
        long_ticket = await self._make_ticket("support", datetime.now(timezone.utc).replace(tzinfo=None))
        await self._close_and_backdate(long_ticket, datetime.now(timezone.utc).replace(tzinfo=None))
        await self._add_messages(
            long_ticket["id"],
            ["a" * 150, "b" * 150, "c" * 150],
            datetime.now(timezone.utc).replace(tzinfo=None),
        )

        history = await collect_user_history(self.conn, self.user["id"], self.current["id"])
        self.assertEqual(len(history["quotes"]), 1)
        self.assertLessEqual(len(chr(10).join(history["quotes"])), 200)

    async def test_card_keyboard_has_three_minimal_buttons(self) -> None:
        free = self._buttons(ticket_card_keyboard(42))
        self.assertEqual(
            free,
            [
                ("🟢 В работу", "ticket:take:42"),
                ("🔴 Завершить", "ticket:close:42"),
                ("📞 Созвать", "summons:create:42"),
            ],
        )
        taken = self._buttons(ticket_card_keyboard(42, taken=True))
        self.assertEqual(
            taken,
            [
                ("🔴 Завершить", "ticket:close:42"),
                ("📞 Созвать", "summons:create:42"),
            ],
        )

    async def test_handler_edits_card_with_history(self) -> None:
        callback = self._callback(ADMIN_TG, f"ticket:history:{self.current['id']}")
        await ticket_history_callback(callback, self.bot)

        edits = self.session.edits()
        self.assertEqual(len(edits), 1)
        text = str(getattr(edits[0], "text", ""))
        self.assertIn("🧾 <b>Контекст пользователя</b>", text)
        self.assertIn("Всего обращений: 5 (включая текущее)", text)
        self.assertIn("> четвёртое", text)
        buttons = self._buttons(getattr(edits[0], "reply_markup", None))
        self.assertNotIn(
            ("ℹ️ История", f"ticket:history:{self.current['id']}"), buttons
        )
        self.assertIn(("🟢 В работу", f"ticket:take:{self.current['id']}"), buttons)

    async def test_history_callback_is_idempotent(self) -> None:
        first = self._callback(
            ADMIN_TG,
            f"ticket:history:{self.current['id']}",
            message_id=7710,
            callback_id="cb-dup-1",
        )
        await ticket_history_callback(first, self.bot)
        second = self._callback(
            ADMIN_TG,
            f"ticket:history:{self.current['id']}",
            message_id=7711,
            callback_id="cb-dup-1",
        )
        await ticket_history_callback(second, self.bot)

        self.assertEqual(len(self.session.edits()), 1)

    async def test_second_click_does_not_duplicate_history(self) -> None:
        first = self._callback(
            ADMIN_TG,
            f"ticket:history:{self.current['id']}",
            message_id=7730,
            callback_id="cb-dup-2",
        )
        await ticket_history_callback(first, self.bot)
        second = self._callback(
            ADMIN_TG,
            f"ticket:history:{self.current['id']}",
            message_id=7731,
            callback_id="cb-dup-3",
        )
        await ticket_history_callback(second, self.bot)

        self.assertEqual(len(self.session.edits()), 1)
        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(answers)
        self.assertIn("уже показана", str(getattr(answers[-1], "text", "")))

    async def test_history_routed_through_dispatcher(self) -> None:
        dispatcher = build_dispatcher()
        callback = self._callback(
            ADMIN_TG,
            f"ticket:history:{self.current['id']}",
            message_id=7720,
        )
        await dispatcher.feed_update(self.bot, Update(update_id=1, callback_query=callback))

        edits = self.session.edits()
        self.assertTrue(
            any("Контекст пользователя" in str(getattr(call, "text", "")) for call in edits)
        )

    async def test_handler_denied_for_admin_without_category_access(self) -> None:
        callback = self._callback(CHAT_ONLY_ADMIN_TG, f"ticket:history:{self.current['id']}", message_id=7701)
        await ticket_history_callback(callback, self.bot)

        self.assertEqual(self.session.edits(), [])
        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(answers)
        self.assertIn("Нет доступа", str(getattr(answers[-1], "text", "")))

    async def test_sync_updates_existing_card_keyboard(self) -> None:
        ticket = await repo.create_ticket(
            self.conn,
            user_id=self.user["id"],
            category_id=(await repo.get_category_by_slug(self.conn, "support"))["id"],
        )
        await repo.insert_group_mapping(
            self.conn,
            ticket_id=ticket["id"],
            group_chat_id=GROUP_ID,
            group_message_id=8801,
        )

        updated = await sync_ticket_card_keyboards(self.bot, self.conn)
        self.assertEqual(updated, 1)

        edits = self.session.named("EditMessageReplyMarkup")
        self.assertTrue(edits)
        target = next(
            call
            for call in edits
            if int(getattr(call, "message_id", 0)) == 8801
        )
        buttons = self._buttons(getattr(target, "reply_markup", None))
        self.assertNotIn(
            ("ℹ️ История", f"ticket:history:{ticket['id']}"), buttons
        )
        self.assertIn(("🟢 В работу", f"ticket:take:{ticket['id']}"), buttons)


if __name__ == "__main__":
    unittest.main()