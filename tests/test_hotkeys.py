"""Тесты персональных горячих клавиш (/hotkeys) и таблицы admin_hotkeys."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from hotkeys import (  # noqa: E402
    add_hotkey_command,
    add_shortcut_command,
    del_hotkey_command,
    hotkey_command,
    hotkey_delete_confirm,
    hotkey_delete_prompt,
    hotkey_edit,
    hotkey_panel,
    hotkeys_add,
    hotkeys_command,
    hotkeys_cancel,
    hotkeys_delete_confirm,
    hotkeys_delete_prompt,
    hotkeys_edit_content,
    hotkeys_edit_prompt,
    hotkeys_edit_trigger,
    hotkeys_editing_content,
    hotkeys_editing_trigger,
    hotkeys_waiting_content,
    hotkeys_waiting_trigger,
)
from middleware import IsAdminCommandAllowed  # noqa: E402
from states import HotkeyStates  # noqa: E402

ADMIN_TG = 6201
OTHER_ADMIN_TG = 6202
USER_TG = 6203


class ScriptedSession(BaseSession):
    """Возвращает заглушки ответов Telegram и записывает вызовы."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []

    async def make_request(self, bot, method, timeout=5, **kwargs):
        self.calls.append(method)
        name = type(method).__name__
        if name in {"SendMessage", "EditMessageText", "EditMessageReplyMarkup"}:
            from types import SimpleNamespace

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

    def all_texts_to(self, chat_id: int) -> list[str]:
        """Все тексты, отправленные или изменённые в чате (SendMessage/EditMessageText)."""
        result: list[str] = []
        for call in self.calls:
            name = type(call).__name__
            if name not in {"SendMessage", "EditMessageText"}:
                continue
            if int(getattr(call, "chat_id", 0)) != int(chat_id):
                continue
            result.append(str(getattr(call, "text", "") or ""))
        return result


class FakeState:
    """Минимальный FSMContext для прямых вызовов хендлеров."""

    def __init__(self, data: dict | None = None) -> None:
        self.data = dict(data or {})
        self.state = None

    async def set_state(self, state) -> None:
        self.state = state

    async def set_data(self, data: dict) -> None:
        self.data.update(data)

    async def get_data(self) -> dict:
        return dict(self.data)

    async def clear(self) -> None:
        self.data.clear()
        self.state = None


class HotkeysTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_hotkeys_test_")
        db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        self.admin = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="HotAdmin", role="admin"
        )
        self.other_admin = await repo.create_admin(
            self.conn,
            tg_user_id=OTHER_ADMIN_TG,
            display_tag="OtherHotAdmin",
            role="admin",
        )
        self.user = await repo.ensure_user(self.conn, USER_TG)

        self.session = ScriptedSession()
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- helpers ---

    def _message(self, user_id: int, text: str) -> Message:
        message = Message(
            message_id=7000 + len(self.session.calls),
            date=datetime.now(timezone.utc),
            chat=Chat(id=int(user_id), type="private"),
            from_user=User(id=int(user_id), is_bot=False, first_name="User"),
            text=text,
        )
        return message.as_(self.bot)

    def _callback(self, user_id: int, data: str, *, message_id: int = 7100) -> CallbackQuery:
        message = Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=int(user_id), type="private"),
            from_user=User(id=int(user_id), is_bot=False, first_name="User"),
            text="menu",
        ).as_(self.bot)
        return CallbackQuery(
            id=f"cb{len(self.session.calls) + 1}",
            from_user=User(id=int(user_id), is_bot=False, first_name="User"),
            chat_instance="1",
            message=message,
            data=data,
        ).as_(self.bot)

    def _state(self, data: dict | None = None) -> FakeState:
        return FakeState(data)

    def _buttons(self, markup) -> list[tuple[str, str]]:
        result: list[tuple[str, str]] = []
        for row in markup.inline_keyboard:
            for button in row:
                result.append((button.text, button.callback_data or ""))
        return result

    def last_edit_markup(self):
        edits = [
            call
            for call in self.session.calls
            if type(call).__name__ == "EditMessageText"
        ]
        self.assertTrue(edits, "Ожидался EditMessageText")
        return getattr(edits[-1], "reply_markup")

    async def _add(self, trigger: str, content: str, admin_id: int | None = None):
        return await repo.add_hotkey(
            self.conn,
            admin_id=int(admin_id if admin_id is not None else self.admin["id"]),
            trigger=trigger,
            content=content,
        )

    # --- схема и хранение ---

    async def test_hotkeys_table_columns(self) -> None:
        cursor = await self.conn.execute("PRAGMA table_info(admin_hotkeys)")
        columns = [row[1] for row in await cursor.fetchall()]
        self.assertEqual(columns, ["id", "admin_id", "trigger", "content", "created_at"])

    async def test_add_list_normalizes_trigger_and_blocks_duplicate(self) -> None:
        row = await self._add("!Привет", "Привет, мир!")
        self.assertEqual(row["trigger"], "!привет")
        self.assertEqual(row["content"], "Привет, мир!")
        self.assertIsNotNone(row["created_at"])

        rows = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
        self.assertEqual([r["trigger"] for r in rows], ["!привет"])

        with self.assertRaises(sqlite3.IntegrityError):
            await self._add("!ПРИВЕТ", "Дубликат")

        self.assertEqual(len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 1)

    async def test_hotkeys_are_isolated_between_admins(self) -> None:
        mine = await self._add("!secret", "текст админа A")
        await self._add("!secret", "текст админа B", admin_id=int(self.other_admin["id"]))

        self.assertEqual(len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 1)
        self.assertEqual(len(await repo.list_hotkeys(self.conn, int(self.other_admin["id"]))), 1)

        self.assertIsNone(
            await repo.get_hotkey(
                self.conn, int(mine["id"]), int(self.other_admin["id"])
            )
        )
        self.assertFalse(
            await repo.update_hotkey_content(
                self.conn, int(mine["id"]), int(self.other_admin["id"]), "hacked"
            )
        )
        self.assertFalse(
            await repo.delete_hotkey(
                self.conn, int(mine["id"]), int(self.other_admin["id"])
            )
        )

        updated = await repo.update_hotkey_content(
            self.conn, int(mine["id"]), int(self.admin["id"]), "обновлённый"
        )
        self.assertTrue(updated)
        deleted = await repo.delete_hotkey(
            self.conn, int(mine["id"]), int(self.admin["id"])
        )
        self.assertTrue(deleted)
        self.assertIsNone(
            await repo.get_hotkey(self.conn, int(mine["id"]), int(self.admin["id"]))
        )

    async def test_trigger_validation_examples(self) -> None:
        for trigger in ("!привет", "!Привет", "!помощь", "!a"):
            row = await self._add(trigger, "текст")
            self.assertEqual(row["trigger"], trigger.casefold())
            await repo.delete_hotkey(
                self.conn, int(row["id"]), int(self.admin["id"])
            )

        for trigger in ("привет", "! привет", "!привет мир", "!"):
            with self.assertRaises(ValueError):
                await self._add(trigger, "текст")

    async def test_hotkey_validation_limits(self) -> None:
        with self.assertRaises(ValueError):
            await self._add("hello", "текст")
        with self.assertRaises(ValueError):
            await self._add("!" * 65, "текст")
        with self.assertRaises(ValueError):
            await self._add("!two words", "текст")
        with self.assertRaises(ValueError):
            await self._add("!ok", "x" * (repo.MAX_HOTKEY_CONTENT_LENGTH + 1))

        long = await self._add("!long", "x" * repo.MAX_HOTKEY_CONTENT_LENGTH)
        self.assertEqual(len(long["content"]), repo.MAX_HOTKEY_CONTENT_LENGTH)

    # --- команды и меню ---

    async def test_hotkeys_command_menu_and_non_admin_filter(self) -> None:
        admin_message = self._message(ADMIN_TG, "/hotkeys")
        self.assertTrue(await IsAdminCommandAllowed()(admin_message))
        user_message = self._message(USER_TG, "/hotkeys")
        self.assertFalse(await IsAdminCommandAllowed()(user_message))

        before = len(self.session.texts_to(ADMIN_TG))
        await hotkeys_command(admin_message, self._state())
        new_texts = self.session.all_texts_to(ADMIN_TG)[before:]
        self.assertTrue(
            any("📋 Ваши хоткеи:" in text for text in new_texts)
        )
        self.assertTrue(
            any(
                "У вас пока нет хоткеев. Используйте /hotkey для создания."
                in text
                for text in new_texts
            )
        )

        markup = self.session.named("SendMessage")[-1].reply_markup
        self.assertIn(("➕ Добавить хоткей", "hk:add"), self._buttons(markup))

    # --- интерактивное создание /hotkey ---

    async def _start_dialog(self) -> FakeState:
        state = self._state()
        await hotkey_command(self._message(ADMIN_TG, "/hotkey"), state)
        self.assertEqual(state.state, HotkeyStates.waiting_trigger)
        return state

    async def test_hotkey_dialog_creates(self) -> None:
        state = await self._start_dialog()
        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(any("Введите триггер" in text for text in texts))

        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!Привет"), state)
        self.assertEqual(state.state, HotkeyStates.waiting_content)
        self.assertEqual(state.data["trigger"], "!привет")
        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(
            any("Теперь введите текст ответа" in text for text in texts)
        )

        await hotkeys_waiting_content(
            self._message(ADMIN_TG, "Привет! Чем могу помочь?"), state
        )
        rows = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trigger"], "!привет")
        self.assertEqual(rows[0]["content"], "Привет! Чем могу помочь?")
        self.assertIsNone(state.state)
        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(
            any(
                "✅ Хоткей !привет успешно сохранен" in text
                for text in texts
            )
        )

    async def test_hotkey_dialog_accepts_valid_trigger_examples(self) -> None:
        for trigger in ("!привет", "!Привет", "!помощь", "!a"):
            state = await self._start_dialog()
            await hotkeys_waiting_trigger(self._message(ADMIN_TG, trigger), state)
            self.assertEqual(state.state, HotkeyStates.waiting_content)

            await hotkeys_waiting_content(self._message(ADMIN_TG, "текст"), state)
            rows = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["trigger"], trigger.casefold())
            self.assertEqual(rows[0]["content"], "текст")

            await repo.delete_hotkey(
                self.conn, int(rows[0]["id"]), int(self.admin["id"])
            )

    async def test_hotkey_dialog_rejects_invalid_trigger_examples(self) -> None:
        for trigger in ("привет", "! привет", "!привет мир", "!"):
            state = await self._start_dialog()
            await hotkeys_waiting_trigger(self._message(ADMIN_TG, trigger), state)
            self.assertEqual(state.state, HotkeyStates.waiting_trigger)
            self.assertEqual(
                len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0
            )
            self.assertTrue(
                any(
                    "Некорректный триггер" in text
                    for text in self.session.all_texts_to(ADMIN_TG)
                )
            )

    async def test_hotkey_dialog_updates_existing(self) -> None:
        await self._add("!привет", "старый текст")
        state = await self._start_dialog()

        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!ПРИВЕТ"), state)
        self.assertEqual(state.state, HotkeyStates.waiting_content)

        await hotkeys_waiting_content(self._message(ADMIN_TG, "новый текст"), state)
        rows = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trigger"], "!привет")
        self.assertEqual(rows[0]["content"], "новый текст")
        self.assertTrue(
            any(
                "✅ Хоткей !привет успешно обновлен" in text
                for text in self.session.all_texts_to(ADMIN_TG)
            )
        )

    async def test_hotkey_dialog_scoped_to_admin(self) -> None:
        await self._add(
            "!привет",
            "чужой текст",
            admin_id=int(self.other_admin["id"]),
        )
        state = await self._start_dialog()

        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!привет"), state)
        await hotkeys_waiting_content(self._message(ADMIN_TG, "свой текст"), state)

        mine = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
        theirs = await repo.list_hotkeys(
            self.conn, int(self.other_admin["id"])
        )
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["content"], "свой текст")
        self.assertEqual(len(theirs), 1)
        self.assertEqual(theirs[0]["content"], "чужой текст")

    async def test_hotkey_dialog_cancel(self) -> None:
        state = await self._start_dialog()
        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!привет"), state)

        await hotkeys_cancel(self._message(ADMIN_TG, "/cancel"), state)
        self.assertIsNone(state.state)
        self.assertEqual(
            len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0
        )
        self.assertTrue(
            any("Отменено" in text for text in self.session.all_texts_to(ADMIN_TG))
        )

    async def test_hotkey_dialog_invalid_trigger_retries(self) -> None:
        state = await self._start_dialog()

        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "hello"), state)
        self.assertEqual(state.state, HotkeyStates.waiting_trigger)
        self.assertEqual(
            len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0
        )
        self.assertTrue(
            any(
                "Некорректный триггер" in text
                for text in self.session.all_texts_to(ADMIN_TG)
            )
        )

        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!ok"), state)
        self.assertEqual(state.state, HotkeyStates.waiting_content)
        await hotkeys_waiting_content(self._message(ADMIN_TG, "текст"), state)
        rows = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trigger"], "!ok")

    async def test_hotkey_dialog_multiline_and_leading_slash(self) -> None:
        content = "/help текст\nВторой блок\nТретий"
        state = await self._start_dialog()

        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!help"), state)
        await hotkeys_waiting_content(self._message(ADMIN_TG, content), state)

        rows = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], content)

    async def test_hotkey_dialog_rejects_too_long_text(self) -> None:
        state = await self._start_dialog()
        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!ok"), state)

        await hotkeys_waiting_content(
            self._message(ADMIN_TG, "x" * (repo.MAX_HOTKEY_CONTENT_LENGTH + 1)),
            state,
        )
        self.assertEqual(state.state, HotkeyStates.waiting_content)
        self.assertEqual(
            len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0
        )
        self.assertTrue(
            any(
                "Слишком длинный" in text
                for text in self.session.all_texts_to(ADMIN_TG)
            )
        )

        await hotkeys_waiting_content(self._message(ADMIN_TG, "короткий текст"), state)
        rows = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "короткий текст")

    async def test_add_hotkey_with_args_no_longer_creates(self) -> None:
        await add_hotkey_command(
            self._message(ADMIN_TG, "/add_hotkey !привет текст"),
            self._state(),
        )
        self.assertEqual(
            len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0
        )
        self.assertTrue(
            any(
                "интерактивное" in text
                for text in self.session.all_texts_to(ADMIN_TG)
            )
        )

    async def test_add_hotkey_without_args_starts_dialog(self) -> None:
        state = self._state()
        await add_hotkey_command(self._message(ADMIN_TG, "/add_hotkey"), state)
        self.assertEqual(state.state, HotkeyStates.waiting_trigger)

    async def test_add_alias_starts_dialog(self) -> None:
        state = self._state()
        await add_shortcut_command(self._message(ADMIN_TG, "/add"), state)
        self.assertEqual(state.state, HotkeyStates.waiting_trigger)

    async def test_del_hotkey_command_deletes(self) -> None:
        hotkey = await self._add("!привет", "текст")
        hotkey_id = int(hotkey["id"])

        await del_hotkey_command(
            self._message(ADMIN_TG, "/del_hotkey !привет"), self._state()
        )

        self.assertIsNone(
            await repo.get_hotkey(self.conn, hotkey_id, int(self.admin["id"]))
        )
        self.assertEqual(
            len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0
        )
        self.assertTrue(
            any("удален" in text for text in self.session.all_texts_to(ADMIN_TG))
        )

    async def test_del_hotkey_command_scoped_to_admin(self) -> None:
        other = await self._add(
            "!secret",
            "чужой текст",
            admin_id=int(self.other_admin["id"]),
        )

        await del_hotkey_command(
            self._message(ADMIN_TG, "/del_hotkey !secret"), self._state()
        )

        self.assertIsNotNone(
            await repo.get_hotkey(
                self.conn, int(other["id"]), int(self.other_admin["id"])
            )
        )
        self.assertEqual(
            len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0
        )
        self.assertTrue(
            any("не найден" in text for text in self.session.all_texts_to(ADMIN_TG))
        )

    async def test_del_hotkey_command_requires_trigger(self) -> None:
        await del_hotkey_command(self._message(ADMIN_TG, "/del_hotkey"), self._state())
        self.assertEqual(
            len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0
        )
        self.assertTrue(
            any("Использование" in text for text in self.session.all_texts_to(ADMIN_TG))
        )

    async def test_del_hotkey_command_rejects_invalid_trigger(self) -> None:
        await del_hotkey_command(
            self._message(ADMIN_TG, "/del_hotkey hello"), self._state()
        )
        self.assertEqual(
            len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0
        )
        self.assertTrue(
            any("Некорректный триггер" in text for text in self.session.all_texts_to(ADMIN_TG))
        )

    async def test_hotkeys_panel_lists_hotkey_and_action_buttons(self) -> None:
        hotkey = await self._add("!привет", "Текст хоткея")
        await hotkeys_command(self._message(ADMIN_TG, "/hotkeys"), self._state())

        texts = self.session.all_texts_to(ADMIN_TG)
        panel = texts[-1]
        self.assertIn("📋 Ваши хоткеи:", panel)
        self.assertIn("1️⃣ !привет — Текст хоткея", panel)
        self.assertIn("✏️ — изменить текст, 🗑️ — удалить", panel)

        markup = self.session.named("SendMessage")[-1].reply_markup
        buttons = self._buttons(markup)
        self.assertIn(
            ("✏️ Изменить", f"hotkey_edit:{hotkey['id']}:0"), buttons
        )
        self.assertIn(
            ("🗑️ Удалить", f"hotkey_del:{hotkey['id']}:0"), buttons
        )

    async def test_hotkeys_panel_pagination(self) -> None:
        triggers = ["!a", "!b", "!c", "!d", "!e", "!f", "!g"]
        for trigger in triggers:
            await self._add(trigger, f"Текст {trigger[1:]}")

        await hotkeys_command(self._message(ADMIN_TG, "/hotkeys"), self._state())
        page1 = self.session.all_texts_to(ADMIN_TG)[-1]
        self.assertIn("📋 Ваши хоткеи:", page1)
        self.assertIn("1️⃣ !a — Текст a", page1)
        self.assertIn("5️⃣ !e — Текст e", page1)
        self.assertNotIn("6️⃣ !f", page1)

        buttons = self._buttons(
            getattr(self.session.named("SendMessage")[-1], "reply_markup")
        )
        self.assertIn(("1/2", "hotkey_list:0"), buttons)
        self.assertIn(("Вперед ➡️", "hotkey_list:1"), buttons)
        self.assertNotIn(("⬅️ Назад", "hotkey_list:0"), buttons)

        await hotkey_panel(
            self._callback(ADMIN_TG, "hotkey_list:1"), self._state()
        )
        page2 = self.session.all_texts_to(ADMIN_TG)[-1]
        self.assertIn("6️⃣ !f — Текст f", page2)
        self.assertIn("7️⃣ !g — Текст g", page2)
        self.assertNotIn("1️⃣ !a", page2)

        buttons2 = self._buttons(self.last_edit_markup())
        self.assertIn(("2/2", "hotkey_list:1"), buttons2)
        self.assertIn(("⬅️ Назад", "hotkey_list:0"), buttons2)
        self.assertNotIn(("Вперед ➡️", "hotkey_list:2"), buttons2)

    async def test_hotkeys_panel_edit_starts_dialog_and_updates(self) -> None:
        hotkey = await self._add("!привет", "старый текст")
        await hotkeys_command(self._message(ADMIN_TG, "/hotkeys"), self._state())

        state = self._state()
        await hotkey_edit(
            self._callback(ADMIN_TG, f"hotkey_edit:{hotkey['id']}:0"), state
        )
        self.assertEqual(state.state, HotkeyStates.editing_content)
        self.assertEqual(state.data["hotkey_id"], int(hotkey["id"]))
        self.assertEqual(state.data["trigger"], "!привет")
        self.assertEqual(state.data["panel_page"], 0)
        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(
            any(
                "Введите новый текст для хоткея !привет" in text
                for text in texts
            )
        )

        await hotkeys_editing_content(
            self._message(ADMIN_TG, "новый текст"), state
        )
        row = await repo.get_hotkey(
            self.conn, int(hotkey["id"]), int(self.admin["id"])
        )
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["content"], "новый текст")
        self.assertEqual(row["trigger"], "!привет")
        self.assertIsNone(state.state)
        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(any("новый текст" in text for text in texts[-3:]))
        self.assertTrue(any("📋 Ваши хоткеи:" in text for text in texts[-3:]))

    async def test_hotkeys_panel_delete_confirmation_cancel_and_confirm(
        self,
    ) -> None:
        hotkey = await self._add("!привет", "удалить")
        await hotkeys_command(self._message(ADMIN_TG, "/hotkeys"), self._state())

        await hotkey_delete_prompt(
            self._callback(ADMIN_TG, f"hotkey_del:{hotkey['id']}:0"),
            self._state(),
        )
        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(
            any("Удалить хоткей !привет?" in text for text in texts)
        )
        buttons = self._buttons(self.last_edit_markup())
        self.assertIn(
            ("Да", f"hotkey_del_confirm:{hotkey['id']}:0"), buttons
        )
        self.assertIn(("Нет", "hotkey_list:0"), buttons)

        # [Нет] — отмена: хоткей остаётся, панель показана снова.
        await hotkey_panel(
            self._callback(ADMIN_TG, "hotkey_list:0"), self._state()
        )
        self.assertIsNotNone(
            await repo.get_hotkey(
                self.conn, int(hotkey["id"]), int(self.admin["id"])
            )
        )
        self.assertTrue(
            any(
                "📋 Ваши хоткеи:" in text
                for text in self.session.all_texts_to(ADMIN_TG)[-3:]
            )
        )

        # [Да] — удаление и новая панель.
        await hotkey_delete_prompt(
            self._callback(ADMIN_TG, f"hotkey_del:{hotkey['id']}:0"),
            self._state(),
        )
        await hotkey_delete_confirm(
            self._callback(
                ADMIN_TG, f"hotkey_del_confirm:{hotkey['id']}:0"
            ),
            self._state(),
        )
        self.assertIsNone(
            await repo.get_hotkey(
                self.conn, int(hotkey["id"]), int(self.admin["id"])
            )
        )
        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(
            any("Хоткей удалён" in text for text in texts[-3:])
        )
        self.assertTrue(
            any("📋 Ваши хоткеи:" in text for text in texts[-3:])
        )

    async def test_other_admin_cannot_use_panel_actions(self) -> None:
        hotkey = await self._add("!private", "только для A")

        await hotkey_edit(
            self._callback(
                OTHER_ADMIN_TG, f"hotkey_edit:{hotkey['id']}:0"
            ),
            self._state(),
        )
        texts = self.session.all_texts_to(OTHER_ADMIN_TG)
        self.assertTrue(
            any("не найден" in text or "доступ" in text for text in texts)
        )
        self.assertFalse(any("только для A" in text for text in texts))

        await hotkey_delete_prompt(
            self._callback(
                OTHER_ADMIN_TG, f"hotkey_del:{hotkey['id']}:0"
            ),
            self._state(),
        )
        texts = self.session.all_texts_to(OTHER_ADMIN_TG)
        self.assertTrue(
            any("не найден" in text or "доступ" in text for text in texts)
        )
        self.assertFalse(any("только для A" in text for text in texts))
        self.assertIsNotNone(
            await repo.get_hotkey(
                self.conn, int(hotkey["id"]), int(self.admin["id"])
            )
        )

    async def test_hotkey_command_denied_for_non_admin(self) -> None:
        message = self._message(USER_TG, "/hotkey")
        self.assertFalse(await IsAdminCommandAllowed()(message))

    async def test_add_flow_normalizes_trigger_and_saves(self) -> None:
        state = self._state()

        await hotkeys_add(self._callback(ADMIN_TG, "hk:add"), state)
        self.assertEqual(state.state, HotkeyStates.waiting_trigger)

        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!Привет"), state)
        self.assertEqual(state.data["trigger"], "!привет")
        self.assertEqual(state.state, HotkeyStates.waiting_content)

        await hotkeys_waiting_content(
            self._message(ADMIN_TG, "Здравствуйте, это тест"), state
        )
        rows = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trigger"], "!привет")
        self.assertEqual(rows[0]["content"], "Здравствуйте, это тест")
        self.assertIsNone(state.state)

    async def test_duplicate_trigger_in_add_flow_is_rejected(self) -> None:
        await self._add("!one", "первый")

        state = self._state()
        await hotkeys_add(self._callback(ADMIN_TG, "hk:add"), state)
        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!ONE"), state)

        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(any("уже используется" in text for text in texts))
        self.assertEqual(state.state, HotkeyStates.waiting_trigger)
        self.assertEqual(len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 1)

    async def test_content_limit_in_add_flow_is_rejected(self) -> None:
        state = self._state()
        await hotkeys_add(self._callback(ADMIN_TG, "hk:add"), state)
        await hotkeys_waiting_trigger(self._message(ADMIN_TG, "!long"), state)
        await hotkeys_waiting_content(
            self._message(ADMIN_TG, "x" * (repo.MAX_HOTKEY_CONTENT_LENGTH + 1)), state
        )

        texts = self.session.texts_to(ADMIN_TG)
        self.assertTrue(any("Слишком длинный" in text for text in texts))
        self.assertEqual(len(await repo.list_hotkeys(self.conn, int(self.admin["id"]))), 0)
        self.assertEqual(state.state, HotkeyStates.waiting_content)

        await hotkeys_waiting_content(self._message(ADMIN_TG, "Всё хорошо"), state)
        rows = await repo.list_hotkeys(self.conn, int(self.admin["id"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "Всё хорошо")

    # --- изменение и удаление ---

    async def test_edit_content_flow(self) -> None:
        hotkey = await self._add("!old", "старый текст")
        state = self._state()

        await hotkeys_edit_prompt(
            self._callback(ADMIN_TG, f"hk:edit:{hotkey['id']}"), state
        )
        self.assertIsNone(state.state)

        await hotkeys_edit_content(
            self._callback(ADMIN_TG, f"hk:edit_content:{hotkey['id']}"), state
        )
        self.assertEqual(state.state, HotkeyStates.editing_content)

        await hotkeys_editing_content(
            self._message(ADMIN_TG, "новый текст"), state
        )
        row = await repo.get_hotkey(
            self.conn, int(hotkey["id"]), int(self.admin["id"])
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["content"], "новый текст")
        self.assertEqual(row["trigger"], "!old")

    async def test_edit_trigger_flow_and_conflict(self) -> None:
        hotkey = await self._add("!old", "старый текст")
        await self._add("!taken", "чужой хоткей")

        state = self._state()
        await hotkeys_edit_trigger(
            self._callback(ADMIN_TG, f"hk:edit_trigger:{hotkey['id']}"), state
        )
        self.assertEqual(state.state, HotkeyStates.editing_trigger)

        await hotkeys_editing_trigger(self._message(ADMIN_TG, "!NEW"), state)
        row = await repo.get_hotkey(
            self.conn, int(hotkey["id"]), int(self.admin["id"])
        )
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["trigger"], "!new")

        # Новый триггер занят → обновление отклоняется, хоткей не меняется.
        state2 = self._state()
        await hotkeys_edit_trigger(
            self._callback(ADMIN_TG, f"hk:edit_trigger:{hotkey['id']}"), state2
        )
        await hotkeys_editing_trigger(self._message(ADMIN_TG, "!TAKEN"), state2)
        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(any("занят" in text for text in texts))
        row = await repo.get_hotkey(
            self.conn, int(hotkey["id"]), int(self.admin["id"])
        )
        assert row is not None
        self.assertEqual(row["trigger"], "!new")

    async def test_delete_requires_confirmation_and_removes(self) -> None:
        hotkey = await self._add("!gone", "удалить меня")
        state = self._state()

        await hotkeys_delete_prompt(
            self._callback(ADMIN_TG, f"hk:del:{hotkey['id']}"), state
        )
        texts = self.session.all_texts_to(ADMIN_TG)
        self.assertTrue(any("Удалить хоткей" in text for text in texts))
        self.assertIsNotNone(
            await repo.get_hotkey(
                self.conn, int(hotkey["id"]), int(self.admin["id"])
            )
        )

        await hotkeys_delete_confirm(
            self._callback(ADMIN_TG, f"hk:del_confirm:{hotkey['id']}"), state
        )
        self.assertIsNone(
            await repo.get_hotkey(
                self.conn, int(hotkey["id"]), int(self.admin["id"])
            )
        )

    async def test_other_admin_cannot_open_hotkey_card(self) -> None:
        hotkey = await self._add("!private", "только для A")
        await hotkeys_edit_prompt(
            self._callback(OTHER_ADMIN_TG, f"hk:edit:{hotkey['id']}"), self._state()
        )
        texts = self.session.all_texts_to(OTHER_ADMIN_TG)
        self.assertTrue(
            any("не найден" in text or "доступ" in text for text in texts)
        )
        self.assertFalse(
            any("только для A" in text for text in texts)
        )


if __name__ == "__main__":
    unittest.main()