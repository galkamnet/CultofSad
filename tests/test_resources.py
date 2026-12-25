"""Тесты закрытой библиотеки ресурсов (/resources) и кнопки на карточке тикета."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from keyboards import status_check_keyboard, ticket_card_keyboard  # noqa: E402
from middleware import IsAdminCommandAllowed  # noqa: E402
from resources_handlers import (  # noqa: E402
    MAX_RESOURCE_LENGTH,
    _categories_keyboard,
    _resources_keyboard,
    resources_add,
    resources_command,
    resources_delete_exec,
    resources_delete_prompt,
    resources_pick,
    resources_copy,
    resources_waiting_content,
    resources_categories,
    ticket_library,
)
from states import ResourcesStates  # noqa: E402

ADMIN_TG = 6101
USER_TG = 6102
OTHER_USER_TG = 6103


class ScriptedSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []

    async def make_request(self, bot, method, timeout=5, **kwargs):
        self.calls.append(method)
        name = type(method).__name__
        if name in {"SendMessage", "EditMessageText", "EditMessageReplyMarkup"}:
            return SimpleNamespace(message_id=9000 + len(self.calls))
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

    def edits(self) -> list[object]:
        return self.named("EditMessageText")


class ResourcesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_resources_test_")
        db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self.admin = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="ResAdmin", role="admin"
        )
        self.user = await repo.ensure_user(self.conn, USER_TG)
        self.other_user = await repo.ensure_user(self.conn, OTHER_USER_TG)
        self.category = await repo.get_category_by_slug(self.conn, "support")
        self.resource_category = (await repo.list_resource_categories(self.conn))[0]

        self.session = ScriptedSession()
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- helpers ---

    def _message(self, user_id: int, text: str, *, chat_id: int | None = None) -> Message:
        chat_id = int(chat_id or user_id)
        message = Message(
            message_id=7000 + len(self.session.calls),
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="Admin"),
            text=text,
        )
        return message.as_(self.bot)

    def _callback(
        self, user_id: int, data: str, *, message_id: int = 7100
    ) -> CallbackQuery:
        message = Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="Admin"),
            text="menu",
        ).as_(self.bot)
        callback = CallbackQuery(
            id=f"cb{len(self.session.calls) + 1}",
            from_user=User(id=user_id, is_bot=False, first_name="Admin"),
            chat_instance="1",
            message=message,
            data=data,
        )
        return callback.as_(self.bot)

    def _state(self, data: dict | None = None) -> SimpleNamespace:
        state = SimpleNamespace()
        state.set_state = AsyncMock()
        state.set_data = AsyncMock()
        state.get_data = AsyncMock(return_value=data or {})
        state.clear = AsyncMock()
        return state

    def _buttons(self, markup) -> list[tuple[str, str]]:
        result = []
        for row in markup.inline_keyboard:
            for button in row:
                result.append((button.text, button.callback_data or ""))
        return result

    def _ticket(self, user_id: int = USER_TG):
        return repo.create_ticket(
            self.conn,
            user_id=int(self.user["id"]) if user_id == USER_TG else int(
                self.other_user["id"]
            ),
            category_id=int(self.category["id"]),
        )

    async def _add_resource(self, content: str, category: str = "Тревога"):
        return await repo.add_resource(
            self.conn, category=category, content=content
        )

    # --- схема и категория по умолчанию ---

    async def test_resources_table_columns_and_default_category(self) -> None:
        cursor = await self.conn.execute("PRAGMA table_info(resources)")
        columns = [row[1] for row in await cursor.fetchall()]
        self.assertEqual(columns, ["id", "category", "content", "created_at"])

        categories = await repo.list_resource_categories(self.conn)
        self.assertEqual([c["name"] for c in categories], ["Тревога"])

    # --- CRUD ресурсов ---

    async def test_add_list_get_delete(self) -> None:
        first = await self._add_resource("Первый ресурс")
        second = await self._add_resource("Второй ресурс")

        self.assertEqual(first["category"], "Тревога")
        self.assertTrue(first["content"])

        items = await repo.list_resources(self.conn, "Тревога")
        self.assertEqual([r["id"] for r in items], [second["id"], first["id"]])

        fetched = await repo.get_resource(self.conn, first["id"])
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["content"], "Первый ресурс")

        self.assertTrue(await repo.delete_resource(self.conn, first["id"]))
        self.assertIsNone(await repo.get_resource(self.conn, first["id"]))
        self.assertEqual(len(await repo.list_resources(self.conn, "Тревога")), 1)
        self.assertFalse(await repo.delete_resource(self.conn, first["id"]))

    async def test_list_filters_by_category(self) -> None:
        await self.conn.execute("INSERT INTO resource_categories (name) VALUES ('Сон')")
        await self._add_resource("Тревога: 1")
        await self._add_resource("Тревога: 2")
        await self._add_resource("Сон: 1", category="Сон")

        self.assertEqual(
            [r["content"] for r in await repo.list_resources(self.conn, "Тревога")],
            ["Тревога: 2", "Тревога: 1"],
        )
        self.assertEqual(
            [r["content"] for r in await repo.list_resources(self.conn, "Сон")],
            ["Сон: 1"],
        )

    # --- клавиатуры ---

    async def test_ticket_card_has_three_minimal_buttons(self) -> None:
        buttons = self._buttons(ticket_card_keyboard(42))
        self.assertIn(("🟢 В работу", "ticket:take:42"), buttons)
        self.assertIn(("🔴 Завершить", "ticket:close:42"), buttons)
        self.assertIn(("📞 Созвать", "summons:create:42"), buttons)
        self.assertNotIn(("📚 Библиотека", "ticket:lib:42"), buttons)
        taken_buttons = self._buttons(ticket_card_keyboard(43, taken=True))
        self.assertNotIn(("🟢 В работу", "ticket:take:43"), taken_buttons)
        self.assertIn(("🔴 Завершить", "ticket:close:43"), taken_buttons)
        self.assertIn(("📞 Созвать", "summons:create:43"), taken_buttons)

    def test_status_check_keyboard(self) -> None:
        buttons = self._buttons(status_check_keyboard())
        self.assertEqual(buttons, [("📍 Проверить статус", "check_status")])

    async def test_resource_keyboards_have_copy_and_delete(self) -> None:
        resource = await self._add_resource("Текст ресурса")
        category_id = int(self.resource_category["id"])

        with_ticket = self._buttons(
            _resources_keyboard([resource], category_id=category_id, ticket_id=77)
        )
        self.assertIn(
            ("📋 Копировать текст", f"res:copy:{resource['id']}"), with_ticket
        )
        self.assertIn(
            ("🗑️ Удалить", f"res:del:{resource['id']}:{category_id}:77"), with_ticket
        )
        self.assertNotIn(
            ("📤 Отправить в тикет", f"res:send:{resource['id']}:77"), with_ticket
        )

        standalone = self._buttons(
            _resources_keyboard([resource], category_id=category_id, ticket_id=0)
        )
        self.assertIn(
            ("📋 Копировать текст", f"res:copy:{resource['id']}"), standalone
        )
        self.assertIn(
            ("🗑️ Удалить", f"res:del:{resource['id']}:{category_id}:0"), standalone
        )

    async def test_categories_keyboard_includes_add_and_pick(self) -> None:
        markup = _categories_keyboard(
            [self.resource_category],
            ticket_id=0,
            action="cat",
            with_add=True,
        )
        buttons = self._buttons(markup)
        self.assertIn(("➕ Добавить ресурс", "res:add"), buttons)
        self.assertIn(
            ("🌀 Тревога", f"res:cat:{self.resource_category['id']}:0"), buttons
        )

        pick = self._buttons(
            _categories_keyboard(
                [self.resource_category],
                ticket_id=0,
                action="pick",
                cancel_back="res:cats:0",
            )
        )
        self.assertIn(
            ("🌀 Тревога", f"res:pick:{self.resource_category['id']}:0"), pick
        )
        self.assertIn(("↩️ Отмена", "res:cats:0"), pick)

    # --- /resources: доступ ---

    async def test_resources_command_menu_and_non_admin_filter(self) -> None:
        message = self._message(USER_TG, "/resources")
        self.assertFalse(await IsAdminCommandAllowed()(message))

        admin_message = self._message(ADMIN_TG, "/resources")
        self.assertTrue(await IsAdminCommandAllowed()(admin_message))

        before = self.session.texts_to(ADMIN_TG)
        await resources_command(admin_message, self._state())
        new_texts = self.session.texts_to(ADMIN_TG)[len(before):]
        self.assertTrue(any("Библиотека ресурсов" in text for text in new_texts))
        markup = self.session.named("SendMessage")[-1].reply_markup
        buttons = self._buttons(markup)
        self.assertIn(("➕ Добавить ресурс", "res:add"), buttons)
        self.assertIn(
            ("🌀 Тревога", f"res:cat:{self.resource_category['id']}:0"), buttons
        )

    # --- добавление ресурса ---

    async def test_add_flow_pick_and_save(self) -> None:
        state = self._state()
        add_callback = self._callback(ADMIN_TG, "res:add")
        await resources_add(add_callback, state)
        state.set_state.assert_awaited_once_with(ResourcesStates.waiting_content)
        edits = self.session.edits()
        self.assertTrue(edits)
        self.assertIn("Выберите категорию", edits[-1].text)
        pick_buttons = self._buttons(edits[-1].reply_markup)
        self.assertIn(
            ("🌀 Тревога", f"res:pick:{self.resource_category['id']}:0"), pick_buttons
        )

        pick_callback = self._callback(
            ADMIN_TG,
            f"res:pick:{self.resource_category['id']}:0",
            message_id=7200,
        )
        await resources_pick(pick_callback, state)
        self.assertIn("Пришлите текст", self.session.edits()[-1].text)

        content = "Дыхание 4-7-8 на 4 секунды вдох, 7 задержка, 8 выдох."
        save_message = self._message(ADMIN_TG, content)
        state.get_data = AsyncMock(
            return_value={"category_id": self.resource_category["id"]}
        )
        await resources_waiting_content(save_message, state)
        rows = await repo.list_resources(self.conn, "Тревога")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], content)
        state.clear.assert_awaited()

    async def test_add_flow_rejects_commands_and_non_text(self) -> None:
        state = self._state({"category_id": self.resource_category["id"]})
        await resources_waiting_content(
            self._message(ADMIN_TG, "/resources"), state
        )
        self.assertEqual(len(await repo.list_resources(self.conn, "Тревога")), 0)
        state.clear.assert_awaited()

        await resources_waiting_content(
            self._message(ADMIN_TG, "   "), state
        )
        self.assertEqual(len(await repo.list_resources(self.conn, "Тревога")), 0)

    async def test_add_flow_rejects_too_long_content(self) -> None:
        state = self._state({"category_id": self.resource_category["id"]})
        await resources_waiting_content(
            self._message(ADMIN_TG, "x" * (MAX_RESOURCE_LENGTH + 1)), state
        )
        self.assertEqual(len(await repo.list_resources(self.conn, "Тревога")), 0)
        texts = self.session.texts_to(ADMIN_TG)
        self.assertTrue(any("Слишком длинный" in text for text in texts))

    # --- копирование текста ---

    async def test_copy_resource_sends_text_to_admin_dm(self) -> None:
        resource = await self._add_resource("Польза для ответа")
        ticket = await self._ticket()
        before = len(self.session.named("SendMessage"))

        callback = self._callback(ADMIN_TG, f"res:copy:{resource['id']}")
        await resources_copy(callback, self.bot)

        admin_texts = self.session.texts_to(ADMIN_TG)[before:]
        self.assertEqual(len(admin_texts), 1)
        self.assertIn(
            "Текст скопирован из библиотеки. "
            "Ты можешь использовать его как основу для ответа.",
            admin_texts[0],
        )
        self.assertIn("Польза для ответа", admin_texts[0])
        self.assertEqual(self.session.texts_to(USER_TG)[before:], [])

        rows = await (
            await self.conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE ticket_id = ?",
                (int(ticket["id"]),),
            )
        ).fetchone()
        self.assertEqual(rows["c"], 0)

        ticket_row = await repo.get_ticket_details(self.conn, int(ticket["id"]))
        self.assertEqual(ticket_row["status"], "open")

    async def test_copy_denied_for_non_admin(self) -> None:
        resource = await self._add_resource("Не должен уйти")
        before = len(self.session.named("SendMessage"))

        callback = self._callback(USER_TG, f"res:copy:{resource['id']}")
        await resources_copy(callback, self.bot)

        self.assertEqual(self.session.texts_to(ADMIN_TG)[before:], [])
        self.assertEqual(self.session.texts_to(USER_TG)[before:], [])
        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(
            any(getattr(call, "show_alert", False) for call in answers)
        )

    # --- удаление ---

    async def test_delete_requires_confirmation_and_updates_list(self) -> None:
        resource = await self._add_resource("Удаляемый ресурс")
        category_id = int(self.resource_category["id"])
        prompt_callback = self._callback(
            ADMIN_TG, f"res:del:{resource['id']}:{category_id}:0"
        )
        await resources_delete_prompt(prompt_callback)
        edits = self.session.edits()
        self.assertIn("Удалить ресурс?", edits[-1].text)
        confirm_buttons = self._buttons(edits[-1].reply_markup)
        self.assertIn(
            (
                "🗑️ Удалить",
                f"res:del_confirm:{resource['id']}:{category_id}:0",
            ),
            confirm_buttons,
        )

        await resources_delete_exec(
            self._callback(
                ADMIN_TG,
                f"res:del_confirm:{resource['id']}:{category_id}:0",
                message_id=7300,
            )
        )
        self.assertIsNone(await repo.get_resource(self.conn, resource["id"]))
        self.assertIn("пока нет ресурсов", self.session.edits()[-1].text)

    # --- библиотека из карточки тикета ---

    async def test_ticket_library_opens_categories_for_ticket(self) -> None:
        ticket = await self._ticket()
        callback = self._callback(ADMIN_TG, f"ticket:lib:{ticket['id']}")
        await ticket_library(callback)

        texts = self.session.texts_to(ADMIN_TG)
        self.assertTrue(
            any(
                "Библиотека" in text and ticket["public_ref"] in text
                for text in texts
            )
        )
        sent = self.session.named("SendMessage")[-1]
        buttons = self._buttons(sent.reply_markup)
        self.assertIn(
            (
                "🌀 Тревога",
                f"res:cat:{self.resource_category['id']}:{ticket['id']}",
            ),
            buttons,
        )

    async def test_ticket_library_denied_for_non_admin(self) -> None:
        ticket = await self._ticket()
        callback = self._callback(USER_TG, f"ticket:lib:{ticket['id']}")
        await ticket_library(callback)
        self.assertEqual(len(self.session.texts_to(USER_TG)), 0)

    async def test_resources_categories_for_ticket(self) -> None:
        ticket = await self._ticket()
        callback = self._callback(ADMIN_TG, f"res:cats:{ticket['id']}")
        await resources_categories(callback, self._state())
        edits = self.session.edits()
        self.assertTrue(edits)
        self.assertIn(ticket["public_ref"], edits[-1].text)
        buttons = self._buttons(edits[-1].reply_markup)
        self.assertIn(
            (
                "🌀 Тревога",
                f"res:cat:{self.resource_category['id']}:{ticket['id']}",
            ),
            buttons,
        )

    async def test_resources_categories_closed_ticket_denied(self) -> None:
        ticket = await self._ticket()
        await self.conn.execute(
            "UPDATE tickets SET status = 'closed' WHERE id = ?", (int(ticket["id"]),)
        )
        await self.conn.commit()
        callback = self._callback(ADMIN_TG, f"res:cats:{ticket['id']}")
        await resources_categories(callback, self._state())
        self.assertEqual(self.session.edits(), [])
        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(any(getattr(call, "show_alert", False) for call in answers))

    async def test_resources_categories_root_clears_state(self) -> None:
        callback = self._callback(ADMIN_TG, "res:cats:0")
        state = self._state()
        await resources_categories(callback, state)
        state.clear.assert_awaited()
        self.assertIn("Библиотека ресурсов", self.session.edits()[-1].text)


if __name__ == "__main__":
    unittest.main()