"""Тесты единой панели управления (/dashboard) в админ-группе.

Сценарии: одно живое сообщение, ввод через Reply, изоляция двух админов,
скрытие раздела управления у обычного админа, редактирование без спама и
таймаут ввода.
"""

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

import dashboard  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.fsm.storage.base import StorageKey  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    Message,
    Update,
    User,
)

import anti_spam
import database  # noqa: E402
import repositories as repo  # noqa: E402
from dashboard_service import DashboardData  # noqa: E402
from handlers import owner_dashboard as owner_panel  # noqa: E402
from config import settings  # noqa: E402
from main import build_dispatcher  # noqa: E402

GROUP_ID = -1001234567890
PRIVATE_ID = 777777
ADMIN_TG = 7201
OTHER_TG = 7202
OWNER_TG = 7203


class DashboardSession(BaseSession):
    """Записывает отправленные/отредактированные сообщения и удаления."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[Any] = []
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.deletes: list[dict[str, Any]] = []
        self.fail_edits = False
        self._next_id = 9000

    async def make_request(self, bot, method, timeout=5, **kwargs):
        self.calls.append(method)
        name = type(method).__name__
        if name == "SendMessage":
            self._next_id += 1
            message_id = self._next_id
            self.sent.append(
                {
                    "chat_id": int(method.chat_id),
                    "text": str(method.text or ""),
                    "message_id": message_id,
                    "reply_markup": method.reply_markup,
                    "parse_mode": getattr(method, "parse_mode", None),
                }
            )
            return SimpleNamespace(
                message_id=message_id,
                chat_id=int(method.chat_id),
                date=datetime.now(timezone.utc),
                text=method.text,
                chat=Chat(id=int(method.chat_id), type="supergroup"),
                from_user=User(id=1, is_bot=True, first_name="Bot"),
            )
        if name == "EditMessageText":
            if self.fail_edits:
                raise RuntimeError("simulated edit failure")
            self.edits.append(
                {
                    "chat_id": int(getattr(method, "chat_id", 0) or 0),
                    "message_id": int(getattr(method, "message_id", 0) or 0),
                    "text": str(method.text or ""),
                    "reply_markup": method.reply_markup,
                    "parse_mode": getattr(method, "parse_mode", None),
                }
            )
            return SimpleNamespace(
                message_id=int(getattr(method, "message_id", 0) or 0),
                chat_id=int(getattr(method, "chat_id", 0) or 0),
                date=datetime.now(timezone.utc),
                text=method.text,
                chat=Chat(id=int(getattr(method, "chat_id", 0) or 0), type="supergroup"),
                from_user=User(id=1, is_bot=True, first_name="Bot"),
            )
        if name == "DeleteMessage":
            self.deletes.append(
                {"chat_id": int(method.chat_id), "message_id": int(method.message_id)}
            )
            return True
        if name == "AnswerCallbackQuery":
            return True
        if name == "GetChat":
            return SimpleNamespace(
                id=int(getattr(method, "chat_id", 0) or 0),
                type="private",
                username="newbie",
                first_name="New",
            )
        return True

    async def stream_content(self, *args, **kwargs):
        return None

    async def close(self):
        pass

    def group_sends(self) -> list[dict[str, Any]]:
        return [item for item in self.sent if item["chat_id"] == GROUP_ID]

    def last_group_send(self) -> dict[str, Any] | None:
        items = self.group_sends()
        return items[-1] if items else None

    def last_edit(self) -> dict[str, Any] | None:
        return self.edits[-1] if self.edits else None

    def edits_to(self, message_id: int) -> list[dict[str, Any]]:
        return [
            item
            for item in self.edits
            if item["chat_id"] == GROUP_ID and item["message_id"] == message_id
        ]

    def clear(self) -> None:
        self.sent.clear()
        self.edits.clear()
        self.deletes.clear()


class DashboardTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_dashboard_test_")
        conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        self.conn = conn

        self.admin = await repo.create_admin(
            conn, tg_user_id=ADMIN_TG, display_tag="DashAdmin", role="admin"
        )
        self.other = await repo.create_admin(
            conn, tg_user_id=OTHER_TG, display_tag="DashOther", role="admin"
        )
        self.owner = await repo.create_admin(
            conn, tg_user_id=OWNER_TG, display_tag="DashOwner", role="owner"
        )

        self.session = DashboardSession()
        self.bot = Bot(
            token="123456789:AAHfakeTokenForTests123456789",
            session=self.session,
        )
        self.dp = build_dispatcher()
        self._mid = 8000
        self._upd = 5000

    async def asyncTearDown(self) -> None:
        # Настройки панели применяются к глобальному guard-объекту,
        # поэтому возвращаем дефолты, чтобы не засорять соседние тесты.
        anti_spam.apply_spam_limits(
            max_tickets=settings.spam_max_tickets,
            window_minutes=settings.spam_window_minutes,
            block_minutes=settings.spam_block_duration_minutes,
        )
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- helpers ---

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
                chat=Chat(
                    id=int(chat_id),
                    type="private" if int(chat_id) > 0 else "supergroup",
                ),
                from_user=User(id=USER_TG_FOR_REPLY, is_bot=False, first_name="User"),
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
        self,
        user_id: int,
        data: str,
        *,
        message_id: int,
        chat_id: int = GROUP_ID,
    ) -> None:
        self._upd += 1
        message = Message(
            message_id=int(message_id),
            date=datetime.now(timezone.utc),
            chat=Chat(
                id=int(chat_id),
                type="private" if int(chat_id) > 0 else "supergroup",
            ),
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

    def _buttons(self, markup: Any) -> list[str]:
        if markup is None:
            return []
        result: list[str] = []
        for row in markup.inline_keyboard:
            for button in row:
                result.append(button.text)
        return result

    def _markup_pairs(self, markup: Any) -> list[tuple[str, str | None]]:
        if markup is None:
            return []
        return [
            (button.text, button.callback_data)
            for row in markup.inline_keyboard
            for button in row
        ]

    def _panel_keyboard_texts(self, message_id: int) -> list[str]:
        texts: list[str] = []
        for item in self.session.sent:
            if item["chat_id"] == GROUP_ID and item["message_id"] == message_id:
                texts.extend(self._buttons(item.get("reply_markup")))
        for item in self.session.edits:
            if item["chat_id"] == GROUP_ID and item["message_id"] == message_id:
                texts.extend(self._buttons(item.get("reply_markup")))
        return texts

    async def _seed_user(
        self, tg_user_id: int, username: str, first_name: str = "Test"
    ) -> None:
        """Создаёт/обновляет запись пользователя, чтобы ник был виден в БД."""
        await repo.update_user_profile(
            self.conn,
            tg_user_id,
            username=username,
            first_name=first_name,
        )

    # --- ЛС-панель владельца (/panel) ---

    async def _open_owner_panel(self) -> int:
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        return int(self.session.sent[-1]["message_id"])

    async def _feed_dm(
        self, user_id: int, text: str, *, reply_to: int | None = None
    ) -> int:
        return await self._feed(
            user_id, text, reply_to=reply_to, chat_id=PRIVATE_ID
        )

    async def _cb_dm(self, user_id: int, data: str, message_id: int) -> None:
        await self._feed_callback(
            user_id, data, message_id=message_id, chat_id=PRIVATE_ID
        )

    # --- тесты ---

    async def test_main_menu_owner_button_hidden_for_admin(self) -> None:
        await self._feed(ADMIN_TG, "/dashboard")
        panel = self.session.last_group_send()
        self.assertIsNotNone(panel)
        self.assertIn("ДАШБОРД АДМИНА", panel["text"])
        self.assertNotIn("Реестр отдыха", panel["text"])
        texts = self._panel_keyboard_texts(panel["message_id"])
        self.assertNotIn("📝 Шаблоны", texts)
        self.assertNotIn("👥 Добавить админа", texts)
        self.assertNotIn("⚙️ Настройки", texts)

        await self._feed(OWNER_TG, "/dashboard")
        owner_panel = self.session.last_group_send()
        self.assertIsNotNone(owner_panel)
        self.assertIn("ДАШБОРД ВЛАДЕЛЬЦА", owner_panel["text"])
        self.assertIn("Реестр отдыха", owner_panel["text"])
        owner_texts = self._panel_keyboard_texts(owner_panel["message_id"])
        self.assertNotIn("📝 Шаблоны", owner_texts)
        self.assertNotIn("👥 Добавить админа", owner_texts)

    async def test_hotkey_creation_via_reply_uses_single_message(self) -> None:
        # Управление шаблонами — только ЛС владельца (/panel), не группового дашборда.
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        panel = self.session.sent[-1]
        self.assertEqual(int(panel["chat_id"]), PRIVATE_ID)
        panel_id = int(panel["message_id"])

        self.session.clear()
        await self._feed_callback(OWNER_TG, "dash:hk:new", message_id=panel_id, chat_id=PRIVATE_ID)
        trigger_id = await self._feed(OWNER_TG, "!новая", reply_to=panel_id, chat_id=PRIVATE_ID)

        self.assertTrue(self.session.edits, "Ожидался edit панели")
        self.assertEqual(self.session.group_sends(), [], "Навигация не должна отправлять новые сообщения")
        self.assertIn("Шаг 2/2", self.session.last_edit()["text"])

        content_id = await self._feed(OWNER_TG, "Текст ответа", reply_to=panel_id, chat_id=PRIVATE_ID)

        rows = await repo.list_hotkeys(self.conn, int(self.owner["id"]))
        self.assertEqual([str(row["trigger"]) for row in rows], ["!новая"])
        self.assertEqual(rows[0]["content"], "Текст ответа")
        self.assertTrue(self.session.edits)
        self.assertIn("создан", self.session.last_edit()["text"])
        self.assertEqual(
            len(self.session.deletes),
            2,
            "И триггер, и текст ответа должны быть удалены из чата",
        )
        self.assertIn(
            {"chat_id": PRIVATE_ID, "message_id": trigger_id}, self.session.deletes
        )
        self.assertIn(
            {"chat_id": PRIVATE_ID, "message_id": content_id}, self.session.deletes
        )

    async def test_two_admins_get_read_only_group_dashboards(self) -> None:
        await self._feed(ADMIN_TG, "/dashboard")
        panel_a = self.session.last_group_send()
        await self._feed(OTHER_TG, "/dashboard")
        panel_b = self.session.last_group_send()
        self.assertIsNotNone(panel_a)
        self.assertIsNotNone(panel_b)
        self.assertNotEqual(panel_a["message_id"], panel_b["message_id"])

        for panel in (panel_a, panel_b):
            self.assertIn("ДАШБОРД АДМИНА", panel["text"])
            texts = self._buttons(panel["reply_markup"])
            self.assertNotIn("📝 Шаблоны", texts)
            self.assertNotIn("👥 Добавить админа", texts)
            self.assertNotIn("⚙️ Настройки", texts)
            self.assertNotIn("📊 Статистика админов", texts)

        # Управление недоступно даже по старой callback-кнопке: серверная
        # проверка роли не должна редактировать панель.
        self.session.clear()
        await self._feed_callback(
            ADMIN_TG, "dash:hk:new", message_id=int(panel_a["message_id"])
        )
        self.assertEqual(self.session.edits, [])
        self.assertEqual(self.session.sent, [])
        self.assertEqual(await repo.list_hotkeys(self.conn, int(self.admin["id"])), [])

    async def test_status_change_edits_panel_without_new_message(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:status_menu", panel_id)
        await self._cb_dm(OWNER_TG, "dash:status:30m", panel_id)

        row = await repo.get_admin_by_id(self.conn, int(self.owner["id"]))
        self.assertEqual(int(row["is_dnd_active"]), 1)
        self.assertIsNotNone(row["dnd_until"])
        self.assertEqual(self.session.group_sends(), [])
        self.assertTrue(self.session.edits)
        self.assertIn("DND", self.session.last_edit()["text"])

    async def test_five_navigations_keep_single_message(self) -> None:
        panel_id = await self._open_owner_panel()
        self.assertEqual(
            len(self.session.sent),
            1,
            "Панель должна открыться ровно одним сообщением",
        )

        self.session.clear()
        sequence = (
            "dash:status_menu",
            "dash:hk:list:0",
            "dash:menu",
            "dash:sc",
            "dash:stats",
        )
        for index, data in enumerate(sequence, start=1):
            await self._cb_dm(OWNER_TG, data, panel_id)
            self.assertEqual(
                self.session.group_sends(),
                [],
                f"{data}: нельзя отправлять новое сообщение",
            )
            self.assertEqual(
                len(self.session.edits),
                index,
                f"{data}: ожидалось одно редактирование",
            )
            self.assertEqual(
                self.session.edits[-1]["message_id"],
                panel_id,
                f"{data}: редактируется только исходное сообщение",
            )

        self.assertEqual(len(self.session.edits), 5)
        self.assertIn("СТАТИСТИКА", self.session.last_edit()["text"])

    async def test_panel_alias_in_private_uses_single_message(self) -> None:
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        self.assertTrue(self.session.sent, "/panel не отправил панель")
        panel = self.session.sent[-1]
        self.assertEqual(int(panel["chat_id"]), PRIVATE_ID)
        self.assertEqual(panel.get("parse_mode"), "MarkdownV2")
        self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", panel["text"])
        self.assertIn("На смене:", panel["text"])
        self.assertNotIn("Настройки", panel["text"])
        self.assertEqual(
            self._buttons(panel["reply_markup"]),
            ["👥 Состав", "🏷️ Мой тег", "📊 Статистика команды", "🛡️ Безопасность"],
        )
        pairs = self._markup_pairs(panel["reply_markup"])
        self.assertNotIn(("SOS", "owner:sos_stop"), pairs)
        self.assertNotIn(("Заметки", "owner_notes"), pairs)
        self.assertNotIn(("📝 Шаблоны", "dash:hk:list:0"), pairs)

    async def test_edit_failure_does_not_send_new_message(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        self.session.fail_edits = True
        try:
            await self._cb_dm(OWNER_TG, "dash:status_menu", panel_id)
            self.assertEqual(
                self.session.group_sends(),
                [],
                "При сбое редактирования нельзя подменять панель новым сообщением",
            )
            self.assertEqual(self.session.edits, [])
        finally:
            self.session.fail_edits = False

    async def test_timeout_resets_panel_to_main(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:hk:new", panel_id)
        await self._feed_dm(OWNER_TG, "!timeout", reply_to=panel_id)

        key = StorageKey(
            bot_id=self.bot.id,
            chat_id=PRIVATE_ID,
            user_id=OWNER_TG,
        )
        stored = self.dp.storage.storage.get(key)
        self.assertIsNotNone(stored, "Ожидалось FSM-состояние ожидания Reply")
        stored.data["deadline"] = 0

        self.session.clear()
        await self._feed_dm(OWNER_TG, "текст после таймаута", reply_to=panel_id)

        self.assertEqual(await repo.list_hotkeys(self.conn, int(self.owner["id"])), [])
        self.assertTrue(self.session.edits)
        self.assertIn("истекло", self.session.last_edit()["text"])
        self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", self.session.last_edit()["text"])

    async def test_hotkey_list_shows_actions_and_new_button(self) -> None:
        panel_id = await self._open_owner_panel()
        await repo.add_hotkey(
            self.conn,
            admin_id=int(self.owner["id"]),
            trigger="!список",
            content="Текст из списка",
        )

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:hk:list:0", panel_id)

        edit = self.session.last_edit()
        self.assertIsNotNone(edit)
        self.assertIn("ШАБЛОНЫ", edit["text"])
        texts = self._buttons(edit["reply_markup"])
        self.assertIn("+ Добавить шаблон", texts)
        self.assertNotIn("➕ Новый", texts)
        self.assertIn("⬅️ Назад", texts)
        self.assertTrue(any(text.startswith("✏️ !список") for text in texts))
        self.assertTrue(any(text.startswith("🗑 !список") for text in texts))
        self.assertNotIn("Управление", texts)
        self.assertEqual(self.session.group_sends(), [])

    async def test_timeout_on_callback_resets_panel_to_main(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:hk:new", panel_id)

        key = StorageKey(bot_id=self.bot.id, chat_id=PRIVATE_ID, user_id=OWNER_TG)
        stored = self.dp.storage.storage.get(key)
        self.assertIsNotNone(stored)
        stored.data["deadline"] = 0

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:status_menu", panel_id)

        edit = self.session.last_edit()
        self.assertIsNotNone(edit)
        self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", edit["text"])
        self.assertIn("истекло", edit["text"])
        row = await repo.get_admin_by_id(self.conn, int(self.owner["id"]))
        self.assertEqual(int(row["is_dnd_active"]), 0)

    async def test_non_admin_callback_is_rejected(self) -> None:
        await self._feed(ADMIN_TG, "/dashboard")
        panel_id = int(self.session.last_group_send()["message_id"])

        self.session.clear()
        await self._feed_callback(999000001, "dash:hk:new", message_id=panel_id)

        self.assertEqual(self.session.edits, [])
        self.assertEqual(await repo.list_hotkeys(self.conn, int(self.admin["id"])), [])

    async def test_other_admin_cannot_edit_first_admin_hotkey(self) -> None:
        hotkey = await repo.add_hotkey(
            self.conn,
            admin_id=int(self.admin["id"]),
            trigger="!секрет",
            content="Текст первого админа",
        )
        hotkey_id = int(hotkey["id"])

        await self._feed(OTHER_TG, "/dashboard")
        panel_b = self.session.last_group_send()
        self.assertIsNotNone(panel_b)

        self.session.clear()
        await self._feed_callback(
            OTHER_TG, f"dash:hk:edit:{hotkey_id}", message_id=int(panel_b["message_id"])
        )

        self.assertEqual(self.session.edits, [])
        current = await repo.get_hotkey(self.conn, hotkey_id, int(self.admin["id"]))
        self.assertIsNotNone(current)
        self.assertEqual(str(current["content"]), "Текст первого админа")

    async def test_owner_menu_uses_spec_labels(self) -> None:
            await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
            panel = self.session.sent[-1]
            self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", panel["text"])
            self.assertIn("На смене:", panel["text"])
            self.assertIn("Отдыхающих:", panel["text"])
            self.assertIn("DND:", panel["text"])
            self.assertIn("Активных тикетов:", panel["text"])
            self.assertNotIn("<b>", panel["text"])
            self.assertNotIn("</b>", panel["text"])

            texts = self._buttons(panel["reply_markup"])
            self.assertEqual(
                texts,
                [
                    "👥 Состав",
                    "🏷️ Мой тег",
                    "📊 Статистика команды",
                    "🛡️ Безопасность",
                ],
            )

    async def _seed_project_data(self) -> dict[str, int]:
        categories = await repo.list_categories(self.conn)
        self.assertTrue(categories)
        user1 = await repo.ensure_user(self.conn, 1001)
        await repo.ensure_user(self.conn, 1002)
        blocked = await repo.ensure_user(self.conn, 1003)
        await repo.update_user_block_status(self.conn, int(blocked["tg_user_id"]), True)

        ticket = await repo.create_ticket(
            self.conn,
            user_id=int(user1["id"]),
            category_id=int(categories[0]["id"]),
        )
        self.project_ticket_id = int(ticket["id"])
        await repo.insert_message(
            self.conn,
            ticket_id=self.project_ticket_id,
            sender_type="user",
            tg_chat_id=1001,
            tg_message_id=1,
            kind="text",
            text="привет",
        )
        await repo.insert_message(
            self.conn,
            ticket_id=self.project_ticket_id,
            sender_type="user",
            tg_chat_id=1001,
            tg_message_id=2,
            kind="text",
            text="ещё",
        )
        await repo.insert_message(
            self.conn,
            ticket_id=self.project_ticket_id,
            sender_type="admin",
            tg_chat_id=1001,
            tg_message_id=3,
            kind="text",
            text="ответ",
            sender_admin_id=int(self.admin["id"]),
        )
        # Системная запись не должна попадать в «обработанные».
        await repo.insert_message(
            self.conn,
            ticket_id=self.project_ticket_id,
            sender_type="system",
            tg_chat_id=1001,
            tg_message_id=4,
            kind="text",
            text="система",
        )
        return {
            "total_users": 3,
            "blocked_users": 1,
            "active_users": 2,
            "total_messages": 3,
            "incoming_messages": 2,
            "outgoing_messages": 1,
        }

    async def test_owner_project_stats_shows_real_counts_and_refreshes(self) -> None:
        expected = await self._seed_project_data()

        panel_id = await self._open_owner_panel()
        panel = self.session.sent[-1]
        pairs = dict(self._markup_pairs(panel["reply_markup"]))
        self.assertEqual(pairs.get("📊 Статистика команды"), "dash:team:0")
        self.assertNotIn("dash:stats", pairs.values())

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:project:stats", panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        text = edit["text"]
        self.assertIn("📊 СТАТИСТИКА ПРОЕКТА", text)
        self.assertIn(f"Всего в базе: {expected['total_users']}", text)
        self.assertIn(f"Заблокировали бот: {expected['blocked_users']} ⚠️", text)
        self.assertIn(f"Активных (примерно): {expected['active_users']}", text)
        self.assertIn(f"Всего обработано: {expected['total_messages']}", text)
        self.assertIn(f"Входящих (от людей): {expected['incoming_messages']}", text)
        self.assertIn(f"Ответов (от нас): {expected['outgoing_messages']}", text)
        buttons = self._buttons(edit["reply_markup"])
        self.assertIn("🔄 Обновить данные", buttons)
        self.assertIn("⬅️ Назад", buttons)
        self.assertEqual(
            self.session.group_sends(),
            [],
            "Статистика не должна создавать новое сообщение",
        )

        # Данные изменились, пока панель открыта: Refresh обязан пересчитать их из БД.
        await repo.insert_message(
            self.conn,
            ticket_id=self.project_ticket_id,
            sender_type="user",
            tg_chat_id=1001,
            tg_message_id=5,
            kind="text",
            text="новое",
        )
        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:project:stats:refresh", panel_id)
        refresh = self.session.last_edit()
        assert refresh is not None
        self.assertIn("✅ Данные обновлены", refresh["text"])
        self.assertIn("Всего обработано: 4", refresh["text"])
        self.assertIn("Входящих (от людей): 3", refresh["text"])

    async def test_project_stats_menu_is_owner_only(self) -> None:
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        owner_panel = self.session.sent[-1]
        assert owner_panel is not None
        owner_pairs = dict(self._markup_pairs(owner_panel["reply_markup"]))
        self.assertEqual(owner_pairs.get("📊 Статистика команды"), "dash:team:0")
        self.assertNotIn("dash:stats", owner_pairs.values())

        self.session.clear()
        await self._feed(ADMIN_TG, "/dashboard")
        admin_panel = self.session.last_group_send()
        assert admin_panel is not None
        admin_pairs = dict(self._markup_pairs(admin_panel["reply_markup"]))
        self.assertNotIn("dash:project:stats", admin_pairs.values())
        self.assertNotIn("dash:stats", admin_pairs.values())

    async def test_get_bot_statistics_counts(self) -> None:
        expected = await self._seed_project_data()
        self.assertEqual(await repo.get_bot_statistics(self.conn), expected)

    async def _seed_admin_stats(self) -> dict[str, int]:
        user = await repo.ensure_user(self.conn, 1001)
        categories = await repo.list_categories(self.conn)
        self.assertTrue(categories)
        category_id = int(categories[0]["id"])

        async def close_ticket_for(admin_id: int, rating: int) -> int:
            ticket = await repo.create_ticket(
                self.conn,
                user_id=int(user["id"]),
                category_id=category_id,
            )
            ticket_id = int(ticket["id"])
            await repo.assign_ticket(self.conn, ticket_id, admin_id)
            await repo.close_ticket(self.conn, ticket_id)
            await repo.log_admin_activity(
                self.conn, admin_id, "close", ticket_id=ticket_id
            )
            await repo.add_feedback(self.conn, ticket_id, rating)
            return ticket_id

        await close_ticket_for(int(self.admin["id"]), 3)
        await close_ticket_for(int(self.admin["id"]), 2)
        await repo.create_user_reward(
            self.conn,
            recipient_id=int(user["id"]),
            issuer_id=int(self.admin["id"]),
            reward_name="За терпение",
        )
        await repo.create_user_reward(
            self.conn,
            recipient_id=int(user["id"]),
            issuer_id=int(self.admin["id"]),
            reward_name="За помощь",
        )
        await repo.create_user_reward(
            self.conn,
            recipient_id=int(user["id"]),
            issuer_id=int(self.other["id"]),
            reward_name="За ассистенцию",
        )
        return {"closed": 2, "rewards_admin": 2, "rewards_other": 1}

    async def test_owner_team_admin_stats_list_and_detail(self) -> None:
        expected = await self._seed_admin_stats()
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:team:0", panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        text = edit["text"]
        self.assertIn("📊 СТАТИСТИКА КОМАНДЫ", text)
        self.assertIn("DashAdmin", text)
        self.assertIn("Роль: Admin", text)
        self.assertIn("📨 Сообщений:", text)
        self.assertIn("Закрыто:", text)
        self.assertIn("Норма:", text)
        self.assertIn(f"Тикетов: {expected['closed']}", text)
        self.assertIn(f"Наград выдал: {expected['rewards_admin']}", text)
        self.assertIn("📈 Подробнее", self._buttons(edit["reply_markup"]))
        callbacks = [callback for _, callback in self._markup_pairs(edit["reply_markup"])]
        target = f"dash:admin_stats:{int(self.admin['id'])}:0"
        self.assertIn(target, callbacks)

        self.session.clear()
        await self._cb_dm(OWNER_TG, target, panel_id)
        detail = self.session.last_edit()
        assert detail is not None
        detail_text = detail["text"]
        self.assertIn("📈 СТАТИСТИКА: #DashAdmin", detail_text)
        self.assertIn("🎖 Награды:", detail_text)
        self.assertIn(
            f"Выдал пользователям: {expected['rewards_admin']} шт.", detail_text
        )
        self.assertIn('Последняя награда: "За помощь"', detail_text)
        self.assertIn(f"Закрыто тикетов: {expected['closed']}", detail_text)
        self.assertIn("Средний рейтинг: ⭐ 2.50 / 3", detail_text)
        self.assertIn("В строю: Да", detail_text)
        self.assertIn("⬅️ Назад к списку", self._buttons(detail["reply_markup"]))
        self.assertEqual(
            self.session.group_sends(),
            [],
            "Карточка не должна создавать новое сообщение",
        )

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:team:0", panel_id)
        back = self.session.last_edit()
        assert back is not None
        self.assertIn(f"Тикетов: {expected['closed']}", back["text"])
        self.assertIn(f"Наград выдал: {expected['rewards_admin']}", back["text"])

    async def test_admin_stats_detail_zero_rewards(self) -> None:
        new_admin = await repo.create_admin(
            self.conn,
            tg_user_id=777000555,
            display_tag="NoRewards",
            role="admin",
        )
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(
            OWNER_TG, f"dash:admin_stats:{int(new_admin['id'])}:0", panel_id
        )
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("📈 СТАТИСТИКА: #NoRewards", edit["text"])
        self.assertIn("Выдано наград: 0", edit["text"])
        self.assertIn("Закрыто тикетов: 0", edit["text"])
        self.assertIn("Средний рейтинг: —", edit["text"])

    async def test_owner_management_opens_admin_team(self) -> None:
        await self._seed_admin_stats()
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt", panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("📊 Статистика админов", self._buttons(edit["reply_markup"]))

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt:admins:0", panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        texts = self._buttons(edit["reply_markup"])
        self.assertIn("➕ Добавить админа", texts)
        self.assertIn("❌ Удалить", texts)
        self.assertIn("⬅️ В меню", texts)
        self.assertNotIn("📈 Стат", texts)
        self.assertNotIn("📜 Аудит", texts)
        callbacks = [callback for _, callback in self._markup_pairs(edit["reply_markup"])]
        self.assertIn(f"dash:mgmt:delete:{int(self.admin['id'])}", callbacks)

    async def test_admin_cannot_open_admin_stats(self) -> None:
        await self._feed(ADMIN_TG, "/dashboard")
        panel_id = int(self.session.last_group_send()["message_id"])

        self.session.clear()
        await self._feed_callback(
            ADMIN_TG,
            f"dash:admin_stats:{int(self.admin['id'])}:0",
            message_id=panel_id,
        )
        self.assertEqual(self.session.edits, [], "Админ не должен видеть карточку")

    async def test_root_dashboard_shows_live_stats_and_quick_actions(self) -> None:
        categories = await repo.list_categories(self.conn)
        self.assertTrue(categories)
        cursor = await self.conn.execute(
            "INSERT OR IGNORE INTO users (tg_user_id) VALUES (999999)"
        )
        await self.conn.commit()
        assert cursor.lastrowid is not None
        user_id = int(cursor.lastrowid)
        await repo.create_ticket(
            self.conn,
            user_id=user_id,
            category_id=int(categories[0]["id"]),
        )

        await self._feed(ADMIN_TG, "/dashboard")
        panel = self.session.last_group_send()
        assert panel is not None
        self.assertIn("ДАШБОРД АДМИНА", panel["text"])
        self.assertIn("Мои тикеты: 0", panel["text"])
        self.assertIn("Общая нагрузка:", panel["text"])
        self.assertIn("открытых тикетов 1", panel["text"])
        texts = self._panel_keyboard_texts(int(panel["message_id"]))
        self.assertIn("🟠 В DND", texts)
        self.assertNotIn("📝 Шаблоны", texts)
        self.assertNotIn("⚡️ Триггеры", texts)
        self.assertEqual(self.session.group_sends(), [panel])

    async def test_dnd_toggle_edits_root_and_flips_label(self) -> None:
        await self._feed(ADMIN_TG, "/dashboard")
        panel_id = int(self.session.last_group_send()["message_id"])

        self.session.clear()
        await self._feed_callback(ADMIN_TG, "dash:group:dnd:pick", message_id=panel_id)
        pick = self.session.last_edit()
        assert pick is not None
        self.assertEqual(int(pick["message_id"]), panel_id)
        self.assertIn("Выберите срок", pick["text"])

        await self._feed_callback(ADMIN_TG, "dash:group:dnd:1h", message_id=panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertEqual(int(edit["message_id"]), panel_id)
        self.assertIn("DND", edit["text"])
        self.assertIn("🟠", edit["text"])
        self.assertTrue(
            any("Выйти из DND" in text for text in self._buttons(edit["reply_markup"]))
        )
        self.assertEqual(self.session.group_sends(), [])

        await self._feed_callback(ADMIN_TG, "dash:group:dnd:off", message_id=panel_id)
        edit_off = self.session.last_edit()
        assert edit_off is not None
        self.assertEqual(int(edit_off["message_id"]), panel_id)
        self.assertIn("🟢 В строю", edit_off["text"])
        self.assertTrue(
            any("В DND" in text for text in self._buttons(edit_off["reply_markup"]))
        )

    async def test_quick_new_hotkey_from_root_uses_reply(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:hk:new", panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertEqual(int(edit["message_id"]), panel_id)
        self.assertIn("шаг 1/2", edit["text"])
        self.assertIn("ВВЕДИТЕ ТРИГГЕР", edit["text"])
        self.assertEqual(self.session.group_sends(), [])

    async def test_owner_team_opens_admins_list(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt:admins:0", panel_id)

        edit = self.session.last_edit()
        self.assertIsNotNone(edit)
        self.assertEqual(int(edit["message_id"]), panel_id)
        self.assertIn("СОСТАВ АДМИНИСТРАТОРОВ", edit["text"])
        texts = self._buttons(edit["reply_markup"])
        self.assertIn("➕ Добавить админа", texts)
        self.assertIn("❌ Удалить", texts)
        self.assertIn("⬅️ В меню", texts)
        self.assertNotIn("📜 Аудит", texts)
        self.assertNotIn("📈 Стат", texts)
        self.assertTrue(any(text.startswith("👤 ") for text in texts))
        self.assertEqual(self.session.group_sends(), [])

    async def test_team_list_delete_only_for_regular_admins(self) -> None:
        panel_id = await self._open_owner_panel()
        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt:admins:0", panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        deleted_tags = set()
        for row in edit["reply_markup"].inline_keyboard:
            if len(row) == 2 and row[1].text == "❌ Удалить":
                deleted_tags.add(row[0].text)
        self.assertIn("👤 DashAdmin", deleted_tags)
        self.assertIn("👤 DashOther", deleted_tags)
        self.assertNotIn("👤 Владелец", deleted_tags)
        self.assertNotIn("👤 DashOwner", deleted_tags)

    async def test_owner_deletes_admin_from_team_list(self) -> None:
        panel_id = await self._open_owner_panel()
        admin_id = int(self.admin["id"])
        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt:admins:0", panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        callbacks = [callback for _, callback in self._markup_pairs(edit["reply_markup"])]
        self.assertIn(f"dash:mgmt:delete:{admin_id}", callbacks)

        self.session.clear()
        await self._cb_dm(OWNER_TG, f"dash:mgmt:delete:{admin_id}", panel_id)
        confirm = self.session.last_edit()
        assert confirm is not None
        self.assertIn("УДАЛИТЬ АДМИНА?", confirm["text"])

        self.session.clear()
        await self._cb_dm(
            OWNER_TG, f"dash:mgmt:delete:confirm:{admin_id}", panel_id
        )
        after = self.session.last_edit()
        assert after is not None
        self.assertIn("удалён", after["text"])
        self.assertIsNone(await repo.get_admin_by_id(self.conn, admin_id))

    async def test_security_panel_only_logs_and_access(self) -> None:
        panel_id = await self._open_owner_panel()
        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:security", panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("🔒 БЕЗОПАСНОСТЬ", edit["text"])
        pairs = self._markup_pairs(edit["reply_markup"])
        self.assertIn(("📜 Логи", "dash:security:logs"), pairs)
        self.assertIn(("🔑 Настройки доступа", "dash:security:access"), pairs)
        self.assertIn(("⬅️ В меню", "dash:menu"), pairs)
        self.assertNotIn(("💾 Создать бэкап сейчас", "dash:security:backup"), pairs)
        self.assertNotIn(("🚫 Экстренный стоп", "dash:security:stop"), pairs)

    async def test_access_settings_show_counts_and_back(self) -> None:
        panel_id = await self._open_owner_panel()
        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:security:access", panel_id)
        edit = self.session.last_edit()
        assert edit is not None
        self.assertIn("🔑 НАСТРОЙКИ ДОСТУПА", edit["text"])
        self.assertIn("Владельцы/совладельцы:", edit["text"])
        self.assertIn("Администраторы:", edit["text"])
        pairs = self._markup_pairs(edit["reply_markup"])
        self.assertIn(("👥 Состав", "dash:mgmt:admins:0"), pairs)
        self.assertIn(("⬅️ К безопасности", "dash:security"), pairs)

    async def test_owner_adds_admin_via_reply_immediately(self) -> None:
        new_tg_id = 777000111
        await self._seed_user(new_tg_id, "ivan_new", "Ivan")
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt:admins:0", panel_id)
        await self._cb_dm(OWNER_TG, "dash:mgmt:add", panel_id)
        prompt = self.session.last_edit()["text"]
        self.assertIn("Введите @username нового администратора", prompt)
        self.assertNotIn("Telegram ID", prompt)

        reply_id = await self._feed_dm(OWNER_TG, "@ivan_new", reply_to=panel_id)
        text = self.session.last_edit()["text"]
        self.assertIn("успешно добавлен как администратор", text)
        self.assertNotIn("Выберите роль", text)

        row = await repo.get_admin_by_tg_id(self.conn, new_tg_id)
        self.assertIsNotNone(row, "Админ должен быть создан сразу после username")
        self.assertEqual(str(row["role"]), "admin")
        self.assertEqual(str(row["display_tag"]), "ivan_new")
        self.assertEqual(str(row["telegram_username"]), "ivan_new")
        self.assertEqual(
            self.session.group_sends(),
            [],
            "Добавление админа не должно создавать новые сообщения",
        )
        self.assertIn(reply_id, [d["message_id"] for d in self.session.deletes])

    async def test_owner_can_change_role_after_add(self) -> None:
        new_tg_id = 777000122
        await self._seed_user(new_tg_id, "ivan_text", "Ivan")
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt:admins:0", panel_id)
        await self._cb_dm(OWNER_TG, "dash:mgmt:add", panel_id)
        await self._feed_dm(OWNER_TG, "@ivan_text", reply_to=panel_id)
        row = await repo.get_admin_by_tg_id(self.conn, new_tg_id)
        self.assertIsNotNone(row)
        admin_id = int(row["id"])

        self.session.clear()
        await self._cb_dm(OWNER_TG, f"dash:mgmt:admin:{admin_id}", panel_id)
        self.assertIn("Роль: Администратор", self.session.last_edit()["text"])
        await self._cb_dm(OWNER_TG, f"dash:mgmt:role:{admin_id}", panel_id)
        self.assertIn("СМЕНА РОЛИ", self.session.last_edit()["text"])
        await self._feed_dm(OWNER_TG, "co_owner", reply_to=panel_id)

        row = await repo.get_admin_by_tg_id(self.conn, new_tg_id)
        self.assertIsNotNone(row)
        self.assertEqual(str(row["role"]), "co_owner")

    async def test_owner_invalid_id_keeps_input_state(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt:admins:0", panel_id)
        await self._cb_dm(OWNER_TG, "dash:mgmt:add", panel_id)

        await self._feed_dm(OWNER_TG, "777000222", reply_to=panel_id)
        self.assertIn("укажите именно @username", self.session.last_edit()["text"])
        self.assertNotIn("Выберите роль", self.session.last_edit()["text"])

        # Короткое имя без @ — тоже не username, состояние сохраняется.
        await self._feed_dm(OWNER_TG, "ivan", reply_to=panel_id)
        self.assertIn("укажите именно @username", self.session.last_edit()["text"])

        # Состояние не сброшено: следующий ответ — уже username и админ создаётся.
        await self._seed_user(777000222, "ivan_second", "Ivan")
        await self._feed_dm(OWNER_TG, "ivan_second", reply_to=panel_id)
        self.assertIn(
            "успешно добавлен как администратор",
            self.session.last_edit()["text"],
        )
        self.assertIsNotNone(await repo.get_admin_by_tg_id(self.conn, 777000222))

    async def test_two_owners_have_isolated_panels(self) -> None:
        owner_b_tg = 7204
        owner_b = await repo.create_admin(
            self.conn,
            tg_user_id=owner_b_tg,
            display_tag="SecondOwner",
            role="owner",
        )
        self.assertIsNotNone(owner_b)

        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        panel_a = int(self.session.sent[-1]["message_id"])
        await self._feed(owner_b_tg, "/panel", chat_id=PRIVATE_ID)
        panel_b = int(self.session.sent[-1]["message_id"])
        self.assertNotEqual(panel_a, panel_b)

        self.session.clear()
        await self._feed_callback(OWNER_TG, "dash:mgmt:add", message_id=panel_a, chat_id=PRIVATE_ID)
        edits_before = len(self.session.edits)
        # Чужой ответ на панель A не должен ничего делать.
        await self._feed(owner_b_tg, "777000333", reply_to=panel_a, chat_id=PRIVATE_ID)
        self.assertEqual(len(self.session.edits), edits_before)
        self.assertIsNone(await repo.get_admin_by_tg_id(self.conn, 777000333))

        # Владелец A продолжает свой сценарий в своей панели.
        await self._seed_user(777000444, "ivan_owner_a", "Ivan")
        await self._feed(OWNER_TG, "@ivan_owner_a", reply_to=panel_a, chat_id=PRIVATE_ID)
        self.assertIn(
            "успешно добавлен как администратор",
            self.session.last_edit()["text"],
        )
        self.assertIsNotNone(await repo.get_admin_by_tg_id(self.conn, 777000444))

    async def test_admin_cannot_enter_owner_management(self) -> None:
        await self._feed(ADMIN_TG, "/dashboard")
        panel = self.session.last_group_send()
        assert panel is not None
        panel_id = int(panel["message_id"])

        texts = self._panel_keyboard_texts(panel_id)
        self.assertNotIn("👥 Добавить админа", texts)
        self.assertNotIn("⚙️ Настройки", texts)
        self.assertNotIn("📜 Аудит логов", texts)

        self.session.clear()
        await self._feed_callback(
            ADMIN_TG, "dash:mgmt:admins:0", message_id=panel_id
        )

        self.assertEqual(self.session.edits, [])
        self.assertEqual(self.session.group_sends(), [])
        row = await repo.get_admin_by_tg_id(self.conn, int(self.admin["tg_user_id"]))
        self.assertEqual(str(row["role"]), "admin")

    async def test_audit_pagination_edits_only(self) -> None:
        await self._grant_audit_rows(25)
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt:audit:0", panel_id)
        first = self.session.last_edit()
        self.assertIsNotNone(first)
        self.assertIn("Страница 1/3", first["text"])
        self.assertIn("▶️", self._buttons(first["reply_markup"]))
        self.assertNotIn("◀️", self._buttons(first["reply_markup"]))

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt:audit:1", panel_id)
        second = self.session.last_edit()
        self.assertIsNotNone(second)
        self.assertIn("Страница 2/3", second["text"])
        self.assertIn("◀️", self._buttons(second["reply_markup"]))
        self.assertEqual(self.session.group_sends(), [])

    async def test_hotkey_delete_confirmation_targets_hotkey_not_admin(self) -> None:
        hotkey = await repo.add_hotkey(
            self.conn,
            admin_id=int(self.owner["id"]),
            trigger="!удалить",
            content="Текст для удаления",
        )
        hotkey_id = int(hotkey["id"])

        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:hk:list:0", panel_id)
        await self._cb_dm(OWNER_TG, f"dash:hk:del:{hotkey_id}", panel_id)

        confirm = self.session.last_edit()
        self.assertIsNotNone(confirm)
        self.assertIn("УДАЛИТЬ ХОТКЕЙ", confirm["text"])
        pairs = self._markup_pairs(confirm["reply_markup"])
        self.assertIn(("✅ Удалить", f"dash:hk:delconfirm:{hotkey_id}"), pairs)
        self.assertIn(("↩️ Отмена", "dash:hk:list:0"), pairs)

        self.session.clear()
        await self._cb_dm(OWNER_TG, f"dash:hk:delconfirm:{hotkey_id}", panel_id)

        self.assertIsNone(await repo.get_hotkey(self.conn, hotkey_id, int(self.owner["id"])))
        # Админ не должен быть задет подтверждением удаления шаблона.
        self.assertIsNotNone(await repo.get_admin_by_id(self.conn, int(self.owner["id"])))
        self.assertIn("удалён", self.session.last_edit()["text"])

    async def test_cancel_during_hotkey_input_returns_to_menu(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:hk:new", panel_id)
        self.assertIn("шаг 1/2", self.session.last_edit()["text"])

        cancel_id = await self._feed_dm(OWNER_TG, "/cancel", reply_to=panel_id)
        self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", self.session.last_edit()["text"])
        self.assertIn("Отменено", self.session.last_edit()["text"])
        self.assertEqual(await repo.list_hotkeys(self.conn, int(self.owner["id"])), [])
        self.assertIn(cancel_id, [d["message_id"] for d in self.session.deletes])

    async def test_hotkey_edit_via_reply_updates_pair(self) -> None:
        hotkey = await repo.add_hotkey(
            self.conn,
            admin_id=int(self.owner["id"]),
            trigger="!старый",
            content="Старый текст",
        )
        hotkey_id = int(hotkey["id"])

        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:hk:list:0", panel_id)
        await self._cb_dm(OWNER_TG, f"dash:hk:edit:{hotkey_id}", panel_id)
        self.assertIn("СМЕНА ТРИГГЕРА", self.session.last_edit()["text"])

        await self._feed_dm(OWNER_TG, "!новый", reply_to=panel_id)
        self.assertIn("Триггер будет: !новый", self.session.last_edit()["text"])
        self.assertIn("Шаг 2/2", self.session.last_edit()["text"])

        await self._feed_dm(OWNER_TG, "Новый текст", reply_to=panel_id)
        row = await repo.get_hotkey(self.conn, hotkey_id, int(self.owner["id"]))
        self.assertIsNotNone(row)
        self.assertEqual(str(row["trigger"]), "!новый")
        self.assertEqual(str(row["content"]), "Новый текст")
        self.assertIn("!новый", self.session.last_edit()["text"])
        self.assertIn("Новый текст", self.session.last_edit()["text"])
        self.assertEqual(self.session.group_sends(), [])

    async def test_schedule_edit_via_buttons_and_reply(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:sc", panel_id)
        await self._cb_dm(OWNER_TG, "dash:sc:edit", panel_id)
        await self._cb_dm(OWNER_TG, "dash:sc:day:mon", panel_id)
        self.assertIn("Текущих интервалов нет", self.session.last_edit()["text"])

        await self._feed_dm(OWNER_TG, "10:00-12:00", reply_to=panel_id)
        self.assertIn("Интервалы: 10:00-12:00", self.session.last_edit()["text"])

        await self._cb_dm(OWNER_TG, "dash:sc:save", panel_id)
        self.assertIn("Расписание сохранено", self.session.last_edit()["text"])
        payload = await repo.get_admin_work_schedule(self.conn, int(self.owner["id"]))
        self.assertIsNotNone(payload)
        self.assertIn('"mon"', payload)
        self.assertIn("10:00", payload)
        self.assertIn("12:00", payload)
        self.assertEqual(self.session.group_sends(), [])

    async def test_owner_add_admin_cancel_resets_input_state(self) -> None:
        panel_id = await self._open_owner_panel()

        self.session.clear()
        await self._cb_dm(OWNER_TG, "dash:mgmt", panel_id)
        await self._cb_dm(OWNER_TG, "dash:mgmt:add", panel_id)
        await self._feed_dm(OWNER_TG, "777000333", reply_to=panel_id)
        self.assertIn("укажите именно @username", self.session.last_edit()["text"])

        # Состояние сохраняется: username после ошибки создаёт админа сразу.
        await self._seed_user(777000333, "ivan_cancel", "Ivan")
        await self._feed_dm(OWNER_TG, "@ivan_cancel", reply_to=panel_id)
        self.assertIn(
            "успешно добавлен как администратор",
            self.session.last_edit()["text"],
        )
        self.assertIsNotNone(await repo.get_admin_by_tg_id(self.conn, 777000333))

        # Отмена возвращает в управление и сбрасывает FSM, иначе следующий
        # Reply был бы воспринят как повторный ввод username.
        await self._cb_dm(OWNER_TG, "dash:mgmt", panel_id)
        self.assertIn("УПРАВЛЕНИЕ", self.session.last_edit()["text"])

        await self._feed_dm(OWNER_TG, "888000444", reply_to=panel_id)
        self.assertIsNone(await repo.get_admin_by_tg_id(self.conn, 888000444))
        self.assertEqual(self.session.group_sends(), [])


    async def test_private_owner_panel_has_no_technical_buttons(self) -> None:
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        panel = self.session.sent[-1]
        self.assertEqual(int(panel["chat_id"]), PRIVATE_ID)
        texts = self._buttons(panel["reply_markup"])
        for removed in (
            "SOS",
            "Антиспам",
            "Триггеры",
            "Шаблоны",
            "Бэкап",
            "Заметки",
            "Логи",
        ):
            self.assertNotIn(removed, texts)

    async def test_notes_add_toggle_delete_edits_single_message(self) -> None:
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        panel_id = int(self.session.sent[-1]["message_id"])
        self.session.clear()

        await self._feed_callback(
            OWNER_TG, "owner_notes", message_id=panel_id, chat_id=PRIVATE_ID
        )
        self.assertIn("МОИ ЗАМЕТКИ", self.session.last_edit()["text"])
        self.assertIn("Заметок пока нет", self.session.last_edit()["text"])
        self.assertEqual(self.session.sent, [], "Список не должен создавать сообщения")

        await self._feed_callback(
            OWNER_TG, "owner_notes_new", message_id=panel_id, chat_id=PRIVATE_ID
        )
        self.assertIn("НОВАЯ ЗАМЕТКА", self.session.last_edit()["text"])

        await self._feed(
            OWNER_TG,
            "Купить новый токен",
            reply_to=panel_id,
            chat_id=PRIVATE_ID,
        )
        self.assertEqual(
            self.session.sent, [], "Добавление заметки не должно отправлять сообщение"
        )
        self.assertTrue(self.session.deletes, "Reply-сообщение должно быть удалено")
        edited = self.session.last_edit()
        self.assertIn("Купить новый токен", edited["text"])
        self.assertIn("[ ]", edited["text"])

        cursor = await self.conn.execute(
            "SELECT id, content, is_done FROM owner_notes ORDER BY id"
        )
        rows = await cursor.fetchall()
        await cursor.close()
        self.assertEqual(len(rows), 1)
        note_id = int(rows[0]["id"])
        self.assertEqual(str(rows[0]["content"]), "Купить новый токен")
        self.assertEqual(int(rows[0]["is_done"]), 0)

        await self._feed_callback(
            OWNER_TG,
            f"owner_note_toggle:{note_id}",
            message_id=panel_id,
            chat_id=PRIVATE_ID,
        )
        toggled = self.session.last_edit()
        self.assertIn("[x]", toggled["text"])
        self.assertIn("Купить новый токен", toggled["text"])
        cursor = await self.conn.execute(
            "SELECT is_done FROM owner_notes WHERE id = ?", (note_id,)
        )
        done = await cursor.fetchone()
        await cursor.close()
        self.assertEqual(int(done["is_done"]), 1)

        await self._feed_callback(
            OWNER_TG,
            f"owner_note_delete:{note_id}",
            message_id=panel_id,
            chat_id=PRIVATE_ID,
        )
        self.assertIn("Заметка удалена", self.session.last_edit()["text"])
        self.assertNotIn("Купить новый токен", self.session.last_edit()["text"])
        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS c FROM owner_notes WHERE id = ?", (note_id,)
        )
        remaining = await cursor.fetchone()
        await cursor.close()
        self.assertEqual(int(remaining["c"]), 0)
        await self._feed_callback(
            OWNER_TG,
            "owner_notes_back",
            message_id=panel_id,
            chat_id=PRIVATE_ID,
        )
        self.assertIn(
            "ПАНЕЛЬ ВЛАДЕЛЬЦА", self.session.last_edit()["text"]
        )
        self.assertEqual(
            self.session.sent, [], "Удаление не должно отправлять сообщения"
        )


    async def test_note_text_starting_with_slash_is_saved(self) -> None:
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        panel_id = int(self.session.sent[-1]["message_id"])
        self.session.clear()
        await self._feed_callback(
            OWNER_TG, "owner_notes_new", message_id=panel_id, chat_id=PRIVATE_ID
        )
        await self._feed(
            OWNER_TG,
            "/cmd not a command",
            reply_to=panel_id,
            chat_id=PRIVATE_ID,
        )
        cursor = await self.conn.execute("SELECT content FROM owner_notes")
        row = await cursor.fetchone()
        await cursor.close()
        self.assertIsNotNone(row)
        self.assertEqual(str(row["content"]), "/cmd not a command")

    async def test_notes_denied_for_non_owner_in_private(self) -> None:
        co_owner = await repo.create_admin(
            self.conn, tg_user_id=9201, display_tag="CoOwner", role="co_owner"
        )
        self.assertIsNotNone(co_owner)

        await self._feed(ADMIN_TG, "/panel", chat_id=PRIVATE_ID)
        admin_panel = self.session.sent[-1]
        # Админ получает свою панель, а не уведомление о групповом /dashboard.
        self.assertIn("ПАНЕЛЬ АДМИНА", admin_panel["text"])
        self.assertNotIn("Используйте /dashboard в группе", admin_panel["text"])
        self.assertIn(("📋 Тикеты", "dash:menu"), self._markup_pairs(admin_panel["reply_markup"]))
        self.assertIn(("⏱️ Моя смена", "adm:my_shift"), self._markup_pairs(admin_panel["reply_markup"]))
        self.assertNotIn("📒 Мои заметки", self._buttons(admin_panel["reply_markup"]))

        await self._feed(9201, "/panel", chat_id=PRIVATE_ID)
        co_panel = self.session.sent[-1]
        # Совладелец получает владельческую панель через ролевой хендлер.
        self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", co_panel["text"])
        self.assertNotIn("Используйте /dashboard в группе", co_panel["text"])
        self.assertNotIn("📒 Мои заметки", self._buttons(co_panel["reply_markup"]))
        self.assertIn(("⏱️ Моя смена", "adm:my_shift"), self._markup_pairs(co_panel["reply_markup"]))

        self.session.clear()
        await self._feed_callback(
            ADMIN_TG,
            "owner_notes",
            message_id=int(admin_panel["message_id"]),
            chat_id=PRIVATE_ID,
        )
        self.assertEqual(self.session.edits, [], "Чужой доступ не должен редактировать панель")
        self.assertEqual(await repo.list_owner_notes(self.conn, OWNER_TG), [])

        self.session.clear()
        await self._feed_callback(
            9201,
            "owner_notes",
            message_id=int(co_panel["message_id"]),
            chat_id=PRIVATE_ID,
        )
        self.assertEqual(self.session.edits, [], "co_owner не должен видеть блокнот")

    async def test_panel_denied_for_plain_user_in_private(self) -> None:
        await self._feed(999999, "/panel", chat_id=PRIVATE_ID)
        msg = self.session.sent[-1]
        self.assertIn("доступна только администрации", msg["text"])

    async def test_owner_add_admin_via_dashboard_in_private(self) -> None:
        new_tg_id = 777000777
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        panel_id = int(self.session.sent[-1]["message_id"])

        self.session.clear()
        await self._feed_callback(
            OWNER_TG, "dash:mgmt:add", message_id=panel_id, chat_id=PRIVATE_ID
        )
        prompt = self.session.last_edit()["text"]
        self.assertIn("Введите @username нового администратора", prompt)
        self.assertNotIn("Telegram ID", prompt)

        await self._feed(
            OWNER_TG,
            "777000777",
            reply_to=panel_id,
            chat_id=PRIVATE_ID,
        )
        self.assertIn("укажите именно @username", self.session.last_edit()["text"])

        await self._seed_user(new_tg_id, "ivan_legacy", "Ivan")
        await self._feed(
            OWNER_TG,
            "@ivan_legacy",
            reply_to=panel_id,
            chat_id=PRIVATE_ID,
        )
        text = self.session.last_edit()["text"]
        self.assertIn("успешно добавлен как администратор", text)
        row = await repo.get_admin_by_tg_id(self.conn, new_tg_id)
        self.assertIsNotNone(row)
        self.assertEqual(str(row["role"]), "admin")


    async def test_private_owner_panel_has_sections(self) -> None:
            await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
            panel = self.session.sent[-1]
            self.assertEqual(int(panel["chat_id"]), PRIVATE_ID)
            self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", panel["text"])
            self.assertIn("На смене:", panel["text"])
            self.assertIn("Отдыхающих:", panel["text"])
            self.assertIn("DND:", panel["text"])
            self.assertIn("Активных тикетов:", panel["text"])
            self.assertNotIn("Сводка", panel["text"])
            self.assertNotIn("Реестр отдыха", panel["text"])
            self.assertNotIn("Настройки:", panel["text"])
            self.assertNotIn("<b>", panel["text"])
            self.assertNotIn("</b>", panel["text"])
            self.assertNotIn("ЛИЧНЫЙ КАБИНЕТ ВЛАДЕЛЬЦА", panel["text"])

            self.assertEqual(
                self._buttons(panel["reply_markup"]),
                [
                    "👥 Состав",
                    "🏷️ Мой тег",
                    "📊 Статистика команды",
                    "🛡️ Безопасность",
                ],
            )
            self.assertEqual(
                [len(row) for row in panel["reply_markup"].inline_keyboard],
                [2, 2],
            )
            self.assertEqual(
                self._markup_pairs(panel["reply_markup"]),
                [
                    ("👥 Состав", "dash:mgmt:admins:0"),
                    ("🏷️ Мой тег", "owner:my_tag"),
                    ("📊 Статистика команды", "dash:team:0"),
                    ("🛡️ Безопасность", "dash:security"),
                ],
            )
            texts = self._buttons(panel["reply_markup"])
            for removed in (
                "SOS",
                "Антиспам",
                "Триггеры",
                "Шаблоны",
                "Бэкап",
                "Заметки",
                "Логи",
            ):
                self.assertNotIn(removed, texts)

    def test_private_owner_panel_markdown_and_summary(self) -> None:
        data = DashboardData(
            user_id=OWNER_TG,
            role="owner",
            is_owner=True,
            is_admin=True,
            context="private",
            stats={"resting": 2, "dnd": 1, "open_tickets": 7},
            on_shift_tags=["admin_one", "tag.x", "weird#tag"],
        )
        admin = {
            "tg_user_id": OWNER_TG,
            "display_tag": "own_tag",
            "telegram_username": None,
            "role": "owner",
        }
        text = owner_panel._private_owner_panel_text(data, admin)

        self.assertNotIn("<b>", text)
        self.assertNotIn("</b>", text)
        self.assertIn(r"👥 *На смене:* admin\_one, tag\.x, weird\#tag", text)
        self.assertIn("🛌 *Отдыхающих:* 2 · *DND:* 1", text)
        self.assertIn("🎫 *Активных тикетов:* 7", text)
        self.assertIn(r"👤 \#own\_tag · *Роль:* Владелец", text)

    def test_md_escapes_all_markdownv2_specials(self) -> None:
        specials = [
            ".",
            "\\",
            "-",
            "#",
            "(",
            ")",
            "[",
            "]",
            "{",
            "}",
            "<",
            ">",
            "*",
            "_",
            "~",
            "`",
            "!",
            "+",
            "=",
            "|",
        ]
        for char in specials:
            if char == "\\":
                # По ТЗ двойной backslash схлопывается в одинарный.
                self.assertEqual(owner_panel._md("a\\b"), "a\\b")
                continue
            self.assertEqual(
                owner_panel._md("a" + char + "b"),
                "a\\" + char + "b",
                f"не экранирован: {char!r}",
            )
        self.assertNotIn("\\1", owner_panel._md("a.b#c(d)e"))

    def test_private_owner_panel_escapes_dynamic_tags(self) -> None:
        data = DashboardData(
            user_id=OWNER_TG,
            role="owner",
            is_owner=True,
            is_admin=True,
            context="private",
            stats={"resting": 0, "dnd": 0, "open_tickets": 0},
            on_shift_tags=["bad.tag", "has#hash", "paren(ten)", "lt>gt", "plus=eq"],
        )
        admin = {
            "tg_user_id": OWNER_TG,
            "display_tag": "own_tag",
            "telegram_username": None,
            "role": "owner",
        }
        text = owner_panel._private_owner_panel_text(data, admin)

        self.assertNotIn("\\1", text)
        self.assertIn(r"bad\.tag", text)
        self.assertIn(r"has\#hash", text)
        self.assertIn(r"paren\(ten\)", text)
        self.assertIn(r"lt\>gt", text)
        self.assertIn(r"plus\=eq", text)

    async def test_owner_changes_tag_via_private_reply(self) -> None:
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        panel_id = int(self.session.sent[-1]["message_id"])

        self.session.clear()
        await self._feed_callback(
            OWNER_TG, "owner:my_tag", message_id=panel_id, chat_id=PRIVATE_ID
        )
        self.assertIn("СМЕНА МОЕГО ТЕГА", self.session.last_edit()["text"])

        reply_id = await self._feed(
            OWNER_TG, "new_tag", reply_to=panel_id, chat_id=PRIVATE_ID
        )
        edited = self.session.last_edit()
        self.assertIn("Тег изменён", edited["text"])
        self.assertIn(r"\#new\_tag", edited["text"])
        self.assertEqual(edited["message_id"], panel_id)
        self.assertEqual(self.session.sent, [])
        self.assertIn(reply_id, [d["message_id"] for d in self.session.deletes])
        row = await repo.get_admin_by_tg_id(self.conn, OWNER_TG)
        self.assertEqual(str(row["display_tag"]), "new_tag")

    async def test_owner_about_opens_and_returns_to_private_cabinet(self) -> None:
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        panel_id = int(self.session.sent[-1]["message_id"])
        # В новой панели нет личного пульта, «О боте» и «Запустить».
        pairs = self._markup_pairs(self.session.sent[-1]["reply_markup"])
        self.assertNotIn(("⏱️ Моя смена", "adm:my_shift"), pairs)
        self.assertNotIn(("ℹ️ О боте", "owner:about"), pairs)
        self.assertNotIn(("▶️ Запустить", "owner:sos_start"), pairs)

        self.session.clear()
        await self._feed_callback(
            OWNER_TG, "owner:about", message_id=panel_id, chat_id=PRIVATE_ID
        )
        self.assertIn("О БОТЕ", self.session.last_edit()["text"])

        await self._feed_callback(
            OWNER_TG, "dash:menu", message_id=panel_id, chat_id=PRIVATE_ID
        )
        back = self.session.last_edit()
        self.assertEqual(back.get("parse_mode"), "MarkdownV2")
        self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", back["text"])
        self.assertIn("На смене:", back["text"])

    async def test_panel_alias_in_group_opens_group_panel(self) -> None:
        await self._feed(ADMIN_TG, "/panel")
        panel = self.session.last_group_send()
        self.assertIsNotNone(panel)
        self.assertIn("Эта команда доступна только в личных сообщениях", panel["text"])
        self.assertEqual(len(self.session.group_sends()), 1)

    async def test_cancel_during_private_input_returns_to_private_cabinet(self) -> None:
        await self._feed(OWNER_TG, "/panel", chat_id=PRIVATE_ID)
        panel_id = int(self.session.sent[-1]["message_id"])

        self.session.clear()
        await self._feed_callback(
            OWNER_TG, "dash:hk:new", message_id=panel_id, chat_id=PRIVATE_ID
        )
        self.assertIn("шаг 1/2", self.session.last_edit()["text"])

        cancel_id = await self._feed(
            OWNER_TG, "/cancel", reply_to=panel_id, chat_id=PRIVATE_ID
        )
        edited = self.session.last_edit()
        self.assertIn("ПАНЕЛЬ ВЛАДЕЛЬЦА", edited["text"])
        self.assertIn("Отменено", edited["text"])
        self.assertEqual(edited["message_id"], panel_id)
        self.assertEqual(self.session.sent, [])
        self.assertIn(cancel_id, [d["message_id"] for d in self.session.deletes])


USER_TG_FOR_REPLY = 7300