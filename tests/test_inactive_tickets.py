"""Тесты авто-очистки неактивных тикетов (Задача №3).

Сценарий: последним ответил админ, пользователь молчит 5 дней. Владельцам
уходит запрос с кнопками, через grace-период тикет закрывается автоматически
со статусом closed и причиной inactive_timeout. История messages сохраняется.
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import CallbackQuery, Chat, User  # noqa: E402

import database  # noqa: E402
import inactive_tickets  # noqa: E402
import repositories as repo  # noqa: E402
from config import (  # noqa: E402
    DEFAULT_INACTIVE_TICKET_DAYS,
    DEFAULT_INACTIVE_TICKET_GRACE_HOURS,
    settings,
)
from utils import _field  # noqa: E402

GROUP_ID = int(settings.admin_group_id)
OWNER_TG = 5301
CO_OWNER_TG = 5302
PLAIN_ADMIN_TG = 5303
INACTIVE_OWNER_TG = 5304
USER_TG = 434343
CARD_ID = 7001

NOW = 1_800_000_000


def ts_text(timestamp: int) -> str:
    return repo.unix_ts_to_db_text(timestamp)


class ScriptedSession(BaseSession):
    """Заглушка Telegram API: пишет вызовы и проверяет отсутствие транзакции."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.conn = None
        self.transactions_during_send: list[bool] = []

    async def make_request(self, bot_instance, method, timeout=5, **kwargs):
        name = type(method).__name__
        self.calls.append(method)
        if name == "SendMessage" and self.conn is not None:
            self.transactions_during_send.append(bool(self.conn.in_transaction))
        if name in {"SendMessage", "EditMessageText", "AnswerCallbackQuery"}:
            return SimpleNamespace(message_id=600 + len(self.calls))
        return True

    async def stream_content(self, *a, **k):
        return None

    async def close(self):
        pass

    def named(self, name: str) -> list[object]:
        return [call for call in self.calls if type(call).__name__ == name]

    def texts(self) -> list[str]:
        return [str(getattr(call, "text", "") or "") for call in self.calls]

    def sends_to(self, chat_id: int) -> list[object]:
        return [
            call
            for call in self.named("SendMessage")
            if int(getattr(call, "chat_id", 0)) == int(chat_id)
        ]


class InactiveTicketsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self._saved_owner_ids = settings.owner_ids
        self._saved_days = settings.inactive_ticket_days
        self._saved_grace = settings.inactive_ticket_grace_hours
        settings.owner_ids = []
        # Фиксируем новые дефолты, чтобы тесты не зависели от .env.
        settings.inactive_ticket_days = 5
        settings.inactive_ticket_grace_hours = 72
        self.tmpdir = tempfile.mkdtemp(prefix="cult_inactive_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        await repo.create_admin(
            self.conn, tg_user_id=OWNER_TG, display_tag="InactiveOwner", role="owner"
        )
        await repo.create_admin(
            self.conn,
            tg_user_id=CO_OWNER_TG,
            display_tag="InactiveCoOwner",
            role="co_owner",
        )
        await repo.create_admin(
            self.conn, tg_user_id=PLAIN_ADMIN_TG, display_tag="InactiveAdmin", role="admin"
        )
        inactive = await repo.create_admin(
            self.conn,
            tg_user_id=INACTIVE_OWNER_TG,
            display_tag="InactiveOff",
            role="co_owner",
        )
        await self.conn.execute(
            "UPDATE admins SET is_active = 0 WHERE id = ?", (int(inactive["id"]),)
        )
        await self.conn.commit()

        self.user = await repo.ensure_user(self.conn, USER_TG)
        self.category = await repo.get_category_by_slug(self.conn, "support")

        self.session = ScriptedSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.session.conn = self.conn

    async def asyncTearDown(self) -> None:
        settings.owner_ids = self._saved_owner_ids
        settings.inactive_ticket_days = self._saved_days
        settings.inactive_ticket_grace_hours = self._saved_grace
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- helpers ---

    async def _ticket(self, *, status: str = "open") -> dict:
        ticket = await repo.create_ticket(
            self.conn,
            user_id=int(self.user["id"]),
            category_id=int(self.category["id"]),
        )
        ticket_id = int(ticket["id"])
        if status != "open":
            await self.conn.execute(
                "UPDATE tickets SET status = ? WHERE id = ?", (status, ticket_id)
            )
            await self.conn.commit()
        await repo.insert_group_mapping(
            self.conn,
            ticket_id=ticket_id,
            group_chat_id=GROUP_ID,
            group_message_id=CARD_ID,
        )
        return await repo.get_ticket_details(self.conn, ticket_id)

    async def _message(
        self, ticket_id: int, sender: str, created_at: int, text: str = "msg"
    ) -> int:
        cursor = await self.conn.execute(
            """
            INSERT INTO messages (
                ticket_id, sender_type, tg_chat_id, tg_message_id, kind, text, created_at
            )
            VALUES (?, ?, ?, ?, 'text', ?, ?)
            """,
            (ticket_id, sender, USER_TG if sender == "user" else GROUP_ID, 9000, text, ts_text(created_at)),
        )
        await self.conn.commit()
        return int(cursor.lastrowid)

    def _callback(self, data: str, *, user_id: int = OWNER_TG, cid: str = "cb-1") -> CallbackQuery:
        callback = CallbackQuery(
            id=cid,
            from_user=User(id=user_id, is_bot=False, first_name="Owner"),
            chat_instance="chat-instance",
            data=data,
        )
        return callback.as_(self.bot)

    async def _reload(self, ticket_id: int):
        return await repo.get_ticket_details(self.conn, ticket_id)

    async def test_timeout_defaults_and_texts(self) -> None:
        self.assertEqual(DEFAULT_INACTIVE_TICKET_DAYS, 5)
        self.assertEqual(DEFAULT_INACTIVE_TICKET_GRACE_HOURS, 72)
        ticket = SimpleNamespace(
            public_ref="t_test",
            category_name="Поддержка",
            assigned_admin_tag=None,
        )
        prompt = inactive_tickets.build_prompt_text(ticket)
        self.assertIn("5 дней", prompt)
        self.assertIn("3 дня", prompt)
        self.assertIn(
            "в течение 5 дней", inactive_tickets.build_user_close_text(ticket)
        )
        self.assertIn(
            "по истечении 3 дня", inactive_tickets.build_auto_closed_text(ticket)
        )
        self.assertIn("через 5 дней", inactive_tickets.build_kept_text(ticket))

    async def _message_count(self, ticket_id: int) -> int:
        cursor = await self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE ticket_id = ?", (ticket_id,)
        )
        row = await cursor.fetchone()
        return int(row[0])

    # --- repository selection ---

    async def test_prompt_candidates_require_old_admin_last_message(self) -> None:
        days = settings.inactive_ticket_days
        old = NOW - days * 86400 - 3600
        recent = NOW - 2 * 86400

        eligible = await self._ticket()
        await self._message(int(eligible["id"]), "user", old - 60)
        await self._message(int(eligible["id"]), "admin", old)

        user_last = await self._ticket()
        await self._message(int(user_last["id"]), "admin", old - 60)
        await self._message(int(user_last["id"]), "user", old)

        fresh = await self._ticket()
        await self._message(int(fresh["id"]), "admin", recent)

        closed = await self._ticket(status="closed")
        await self._message(int(closed["id"]), "admin", old)

        already_prompted = await self._ticket()
        await self._message(int(already_prompted["id"]), "admin", old)
        await repo.mark_inactive_prompt_sent(
            self.conn, int(already_prompted["id"]), NOW - 3600
        )

        rows = await repo.fetch_inactive_tickets_for_prompt(self.conn, NOW, days)
        self.assertEqual([int(_field(row, "id")) for row in rows], [int(eligible["id"])])

    async def test_cycle_prompts_only_active_owners(self) -> None:
        settings.owner_ids = [999]
        days = settings.inactive_ticket_days
        ticket = await self._ticket()
        await self._message(int(ticket["id"]), "admin", NOW - days * 86400 - 60)

        result = await inactive_tickets.run_inactive_ticket_cycle(self.bot, now_ts=NOW)

        self.assertEqual(result["prompted"], 1)
        recipients = {
            int(getattr(call, "chat_id"))
            for call in self.session.named("SendMessage")
        }
        self.assertIn(OWNER_TG, recipients)
        self.assertIn(CO_OWNER_TG, recipients)
        self.assertIn(999, recipients)  # bootstrap OWNER_IDS из окружения
        self.assertNotIn(PLAIN_ADMIN_TG, recipients)
        self.assertNotIn(INACTIVE_OWNER_TG, recipients)

        reloaded = await self._reload(int(ticket["id"]))
        self.assertEqual(int(_field(reloaded, "inactive_prompt_sent_at")), NOW)
        prompts = await repo.list_inactive_prompt_messages(self.conn, int(ticket["id"]))
        self.assertEqual(len(prompts), 3)
        prompt_text = self.session.sends_to(OWNER_TG)[0].text
        self.assertIn("5 дней", prompt_text)
        self.assertIn("3 дня", prompt_text)

        markup = self.session.sends_to(OWNER_TG)[0].reply_markup
        callbacks = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]
        self.assertIn(f"inact:close:{int(ticket['id'])}", callbacks)
        self.assertIn(f"inact:keep:{int(ticket['id'])}", callbacks)

    async def test_no_recipients_still_marks_prompt(self) -> None:
        settings.owner_ids = []
        await self.conn.execute("UPDATE admins SET is_active = 0")
        await self.conn.commit()

        days = settings.inactive_ticket_days
        ticket = await self._ticket()
        await self._message(int(ticket["id"]), "admin", NOW - days * 86400 - 60)

        result = await inactive_tickets.run_inactive_ticket_cycle(self.bot, now_ts=NOW)

        self.assertEqual(result["prompted"], 1)
        self.assertEqual(self.session.named("SendMessage"), [])
        reloaded = await self._reload(int(ticket["id"]))
        self.assertEqual(int(_field(reloaded, "inactive_prompt_sent_at")), NOW)

        # Даже без доставки тикет закроется после grace-периода.
        grace = settings.inactive_ticket_grace_hours
        later = NOW + grace * 3600 + 60
        result = await inactive_tickets.run_inactive_ticket_cycle(
            self.bot, now_ts=later
        )
        self.assertEqual(result["auto_closed"], 1)

    # --- auto close ---

    async def test_cycle_auto_closes_after_grace_and_keeps_history(self) -> None:
        grace = settings.inactive_ticket_grace_hours
        days = settings.inactive_ticket_days
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        first = await self._message(ticket_id, "admin", NOW - days * 86400 - 120, "old")
        second = await self._message(ticket_id, "admin", NOW - days * 86400 - 60, "last")
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - grace * 3600 - 60)
        await repo.add_inactive_prompt_message(
            self.conn, ticket_id=ticket_id, chat_id=OWNER_TG, message_id=4242
        )

        before = await self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE ticket_id = ?", (ticket_id,)
        )
        history_before = int((await before.fetchone())[0])

        result = await inactive_tickets.run_inactive_ticket_cycle(self.bot, now_ts=NOW)

        self.assertEqual(result["auto_closed"], 1)
        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "closed")
        self.assertEqual(str(_field(reloaded, "closed_reason")), "inactive_timeout")
        self.assertIsNotNone(_field(reloaded, "closed_at"))

        ids = await self.conn.execute(
            "SELECT id FROM messages WHERE ticket_id = ? ORDER BY id", (ticket_id,)
        )
        kept = {int(row[0]) for row in await ids.fetchall()}
        self.assertIn(first, kept)
        self.assertIn(second, kept)

        after = await self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE ticket_id = ?", (ticket_id,)
        )
        self.assertEqual(int((await after.fetchone())[0]), history_before + 1)

        user_texts = self.session.sends_to(USER_TG)
        self.assertEqual(len(user_texts), 1)
        self.assertEqual(
            user_texts[0].text,
            f"🕊 Мы не получили от тебя ответа в течение 5 дней, поэтому "
            f"закрыли обращение #{_field(reloaded, 'public_ref')}.\n"
            "Если снова понадобится поддержка — мы всегда рядом, просто создай "
            "новое обращение.",
        )

        edits = self.session.named("EditMessageText")
        self.assertTrue(
            any(int(getattr(call, "chat_id", 0)) == GROUP_ID for call in edits),
            "карточка в админ-группе должна обновиться",
        )
        self.assertTrue(
            any(int(getattr(call, "message_id", 0)) == 4242 for call in edits),
            "сообщение с кнопками должно обновиться",
        )
        auto_edit = next(
            call
            for call in edits
            if int(getattr(call, "message_id", 0)) == 4242
        )
        self.assertIn("закрыт автоматически", str(auto_edit.text))
        self.assertIn("3 дня", str(auto_edit.text))
        self.assertIsNone(getattr(auto_edit, "reply_markup", "missing"))

    async def test_no_open_transaction_during_send(self) -> None:
        grace = settings.inactive_ticket_grace_hours
        days = settings.inactive_ticket_days
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await self._message(ticket_id, "admin", NOW - days * 86400 - 60)
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - grace * 3600 - 60)

        await inactive_tickets.run_inactive_ticket_cycle(self.bot, now_ts=NOW)

        self.assertTrue(self.session.transactions_during_send)
        self.assertFalse(
            any(self.session.transactions_during_send),
            "нельзя держать открытую транзакцию во время send_message",
        )
        self.assertFalse(self.conn.in_transaction)

    async def test_user_reply_after_prompt_resumes_ticket(self) -> None:
        grace = settings.inactive_ticket_grace_hours
        days = settings.inactive_ticket_days
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await self._message(ticket_id, "admin", NOW - days * 86400 - 60)
        prompt_at = NOW - grace * 3600 - 120
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, prompt_at)
        await repo.add_inactive_prompt_message(
            self.conn, ticket_id=ticket_id, chat_id=OWNER_TG, message_id=4243
        )
        await self._message(ticket_id, "user", prompt_at + 60, "я тут")

        result = await inactive_tickets.run_inactive_ticket_cycle(self.bot, now_ts=NOW)

        self.assertEqual(result["auto_closed"], 0)
        self.assertEqual(result["resumed"], 1)
        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "open")
        self.assertIsNone(_field(reloaded, "inactive_prompt_sent_at"))
        edits = self.session.named("EditMessageText")
        self.assertTrue(any("снова активен" in str(call.text) for call in edits))

    # --- callbacks ---

    async def test_close_callback_owner_closes_ticket(self) -> None:
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - 3600)

        await inactive_tickets.inactive_callback(
            self._callback(f"inact:close:{ticket_id}"), self.bot
        )

        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "closed")
        self.assertEqual(str(_field(reloaded, "closed_reason")), "inactive_timeout")
        self.assertTrue(
            any(
                "закрыт" in str(getattr(call, "text", "")).lower()
                for call in self.session.named("AnswerCallbackQuery")
            )
        )

    async def test_callback_forbidden_for_plain_admin(self) -> None:
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - 3600)

        await inactive_tickets.inactive_callback(
            self._callback(f"inact:close:{ticket_id}", user_id=PLAIN_ADMIN_TG), self.bot
        )

        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "open")
        answers = self.session.named("AnswerCallbackQuery")
        self.assertEqual(len(answers), 1)
        self.assertIn("Нет доступа", str(answers[0].text))

    async def test_keep_callback_snoozes_ticket(self) -> None:
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - 3600)
        await repo.add_inactive_prompt_message(
            self.conn, ticket_id=ticket_id, chat_id=OWNER_TG, message_id=4244
        )

        before = inactive_tickets._now_ts()
        await inactive_tickets.inactive_callback(
            self._callback(f"inact:keep:{ticket_id}"), self.bot
        )

        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "open")
        self.assertIsNone(_field(reloaded, "inactive_prompt_sent_at"))
        snoozed = int(_field(reloaded, "inactive_snoozed_until") or 0)
        expected_min = before + settings.inactive_ticket_days * 86400 - 5
        self.assertGreaterEqual(snoozed, expected_min)

    async def test_stale_prompt_callback_is_rejected(self) -> None:
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])

        await inactive_tickets.inactive_callback(
            self._callback(f"inact:close:{ticket_id}"), self.bot
        )

        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "open")
        answers = self.session.named("AnswerCallbackQuery")
        self.assertIn("неактуален", str(answers[0].text))

    async def test_callback_is_idempotent(self) -> None:
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - 3600)

        callback = self._callback(f"inact:close:{ticket_id}", cid="dup-1")
        await inactive_tickets.inactive_callback(callback, self.bot)
        await inactive_tickets.inactive_callback(callback, self.bot)

        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(any("Уже обработано" in str(call.text) for call in answers))

    # --- закрытие кнопкой: уведомление, история, карточка, сообщение владельцам ---

    async def test_close_callback_notifies_user_and_edits_prompt_and_card(self) -> None:
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - 3600)
        await repo.add_inactive_prompt_message(
            self.conn, ticket_id=ticket_id, chat_id=OWNER_TG, message_id=4244
        )
        await repo.add_inactive_prompt_message(
            self.conn, ticket_id=ticket_id, chat_id=CO_OWNER_TG, message_id=4245
        )

        history_before = await self._message_count(ticket_id)
        original_cursor = await self.conn.execute(
            "SELECT id FROM messages WHERE ticket_id = ?", (ticket_id,)
        )
        original_ids = {int(row[0]) for row in await original_cursor.fetchall()}

        await inactive_tickets.inactive_callback(
            self._callback(f"inact:close:{ticket_id}", cid="cb-close-1"), self.bot
        )

        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "closed")
        self.assertEqual(str(_field(reloaded, "closed_reason")), "inactive_timeout")
        self.assertIsNotNone(_field(reloaded, "closed_at"))

        # История не удаляется: исходные сообщения на месте, плюс служебная запись.
        ids = await self.conn.execute(
            "SELECT id FROM messages WHERE ticket_id = ? ORDER BY id", (ticket_id,)
        )
        kept = {int(row[0]) for row in await ids.fetchall()}
        self.assertTrue(kept)
        self.assertTrue(original_ids <= kept)
        after_count = await self._message_count(ticket_id)
        self.assertEqual(after_count, history_before + 1)

        # Пользователь получил мягкое уведомление ровно одно.
        user_texts = [
            str(call.text)
            for call in self.session.sends_to(USER_TG)
        ]
        self.assertEqual(len(user_texts), 1)
        self.assertIn("закрыли обращение", user_texts[0])
        self.assertIn(f"#{_field(reloaded, 'public_ref')}", user_texts[0])

        # Сообщение с кнопками у обоих владельцев заменено, клавиатура снята.
        prompt_edits = [
            call
            for call in self.session.named("EditMessageText")
            if int(getattr(call, "chat_id", 0)) in (OWNER_TG, CO_OWNER_TG)
        ]
        self.assertEqual(len(prompt_edits), 2)
        for call in prompt_edits:
            self.assertIn("закрыт по неактивности", str(call.text))
            self.assertIsNone(getattr(call, "reply_markup", "missing"))

        # Карточка в админ-группе обновлена со статусом Закрыт без кнопок.
        card_edits = [
            call
            for call in self.session.named("EditMessageText")
            if int(getattr(call, "chat_id", 0)) == GROUP_ID
            and int(getattr(call, "message_id", 0)) == CARD_ID
        ]
        self.assertEqual(len(card_edits), 1)
        self.assertIn("Статус: ⚪ Закрыт", str(card_edits[0].text))
        self.assertIsNone(getattr(card_edits[0], "reply_markup", "missing"))

        # Состояние неактивности сброшено.
        self.assertIsNone(_field(reloaded, "inactive_prompt_sent_at"))
        self.assertIsNone(_field(reloaded, "inactive_snoozed_until"))
        self.assertEqual(
            await repo.list_inactive_prompt_messages(self.conn, ticket_id), []
        )

    async def test_callback_after_close_is_rejected(self) -> None:
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - 3600)
        await repo.add_inactive_prompt_message(
            self.conn, ticket_id=ticket_id, chat_id=OWNER_TG, message_id=4246
        )

        await inactive_tickets.inactive_callback(
            self._callback(f"inact:close:{ticket_id}", cid="cb-first"), self.bot
        )
        closed_at = _field(await self._reload(ticket_id), "closed_at")

        await inactive_tickets.inactive_callback(
            self._callback(f"inact:close:{ticket_id}", cid="cb-second"), self.bot
        )

        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(
            any(
                "уже закрыт или возобновлён" in str(call.text)
                for call in answers
            )
        )
        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "closed")
        self.assertEqual(_field(reloaded, "closed_at"), closed_at)
        # Повторный ответ пользователю не отправляется.
        self.assertEqual(len(self.session.sends_to(USER_TG)), 1)

    async def test_keep_callback_edits_prompt_message(self) -> None:
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - 3600)
        await repo.add_inactive_prompt_message(
            self.conn, ticket_id=ticket_id, chat_id=OWNER_TG, message_id=4247
        )

        await inactive_tickets.inactive_callback(
            self._callback(f"inact:keep:{ticket_id}", cid="cb-keep-1"), self.bot
        )

        edits = [
            call
            for call in self.session.named("EditMessageText")
            if int(getattr(call, "chat_id", 0)) == OWNER_TG
            and int(getattr(call, "message_id", 0)) == 4247
        ]
        self.assertEqual(len(edits), 1)
        self.assertIn("оставлен открытым", str(edits[0].text))
        self.assertIsNone(getattr(edits[0], "reply_markup", "missing"))
        reloaded = await self._reload(ticket_id)
        self.assertIsNone(_field(reloaded, "inactive_prompt_sent_at"))
        self.assertGreater(
            int(_field(reloaded, "inactive_snoozed_until") or 0),
            inactive_tickets._now_ts() + settings.inactive_ticket_days * 86400 - 60,
        )

    async def test_admin_reply_after_prompt_resumes_ticket(self) -> None:
        grace = settings.inactive_ticket_grace_hours
        days = settings.inactive_ticket_days
        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await self._message(ticket_id, "admin", NOW - days * 86400 - 60)
        prompt_at = NOW - grace * 3600 - 120
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, prompt_at)
        await repo.add_inactive_prompt_message(
            self.conn, ticket_id=ticket_id, chat_id=OWNER_TG, message_id=4248
        )
        # Админ ответил уже после отправки запроса — тикет снова активен.
        await self._message(ticket_id, "admin", prompt_at + 60, "ответил")

        result = await inactive_tickets.run_inactive_ticket_cycle(self.bot, now_ts=NOW)

        self.assertEqual(result["auto_closed"], 0)
        self.assertEqual(result["resumed"], 1)
        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "open")
        self.assertIsNone(_field(reloaded, "inactive_prompt_sent_at"))
        edits = self.session.named("EditMessageText")
        self.assertTrue(
            any(
                "администратор ответил" in str(call.text)
                and int(getattr(call, "message_id", 0)) == 4248
                for call in edits
            )
        )

    async def test_dispatcher_routes_inactive_callback(self) -> None:
        """Кнопка inact:... должна попадать в inactive_router, а не в соседние роутеры."""
        from aiogram.types import Update

        from main import build_dispatcher

        ticket = await self._ticket()
        ticket_id = int(ticket["id"])
        await repo.mark_inactive_prompt_sent(self.conn, ticket_id, NOW - 3600)

        dispatcher = build_dispatcher()
        update = Update(
            update_id=1,
            callback_query=self._callback(
                f"inact:close:{ticket_id}", cid="cb-dispatcher"
            ),
        )
        await dispatcher.feed_update(self.bot, update)

        reloaded = await self._reload(ticket_id)
        self.assertEqual(str(_field(reloaded, "status")), "closed")
        answers = self.session.named("AnswerCallbackQuery")
        self.assertTrue(
            any("закрыт" in str(call.text).lower() for call in answers)
        )


if __name__ == "__main__":
    unittest.main()
