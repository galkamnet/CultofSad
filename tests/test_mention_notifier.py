"""Тесты уведомлений админов об упоминаниях по внутренним тегам (#ник) в тикетах.

Проверяем: парсинг (только #тег, без @username), формат сообщения, экранирование
HTML, обрезку цитаты, пропуск владельца и неизвестных тегов, кулдаун 60 с на
пару (тикет, админ) и реальный интеграционный путь через user_followup_message.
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
os.environ.setdefault("OWNER_IDS", "111")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

import aiosqlite  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.fsm.context import FSMContext  # noqa: E402
from aiogram.fsm.storage.base import StorageKey  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import Chat, Message, User  # noqa: E402

import database  # noqa: E402
import handlers.mention_notifier as mn  # noqa: E402
import repositories as repo  # noqa: E402
from handlers._legacy import user_first_ticket_message, user_followup_message  # noqa: E402
from states import TicketCreation  # noqa: E402

OWNER_TG = 111
ADMIN_TG = 222222
SECOND_ADMIN_TG = 333333
AUTHOR_TG = 444444
ADMIN_GROUP_ID = -1001234567890
INTERNAL_GROUP_ID = "1234567890"


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.sent: list[tuple[object, object]] = []
        self.next_id = 7000

    def clear(self) -> None:
        self.calls.clear()

    async def make_request(
        self,
        bot: Bot,
        method: object,
        timeout: int | None = None,
        **kwargs: object,
    ) -> object:
        self.calls.append(method)
        name = method.__class__.__name__
        if name in {
            "SendMessage",
            "EditMessageText",
            "EditMessageReplyMarkup",
            "AnswerCallbackQuery",
        }:
            self.next_id += 1
            response = SimpleNamespace(message_id=self.next_id)
            self.sent.append((method, response))
            return response
        return True

    def group_message_ids(self, chat_id: int) -> set[int]:
        ids: set[int] = set()
        for method, response in self.sent:
            if getattr(method, "chat_id", None) != chat_id:
                continue
            message_id = getattr(response, "message_id", None)
            if message_id is not None:
                ids.add(int(message_id))
        return ids

    async def stream_content(
        self,
        url: str,
        headers: dict[str, object] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
        **kwargs: object,
    ):
        if False:
            yield b""

    async def close(self) -> None:
        pass

    def send_message_calls(self) -> list[object]:
        return [m for m in self.calls if m.__class__.__name__ == "SendMessage"]

    def dm_texts(self, chat_id: int) -> list[str]:
        return [
            str(getattr(m, "text", "") or "")
            for m in self.send_message_calls()
            if getattr(m, "chat_id", None) == chat_id
        ]


def make_message(
    bot: Bot,
    text: str,
    *,
    chat_id: int,
    user_id: int,
    first_name: str = "Иван",
    message_id: int = 1,
) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="private" if chat_id > 0 else "supergroup"),
        from_user=User(id=user_id, is_bot=False, first_name=first_name),
        text=text,
    ).as_(bot)


class TestMentionParsing(unittest.TestCase):
    def test_extracts_tags_and_ignores_username(self) -> None:
        self.assertEqual(
            mn.extract_admin_tags("Привет @boss и #Админ, #админ2."),
            ["Админ", "админ2"],
        )

    def test_deduplicates_case_insensitively(self) -> None:
        self.assertEqual(mn.extract_admin_tags("#Спец и #спец"), ["Спец"])

    def test_ignores_hash_inside_word(self) -> None:
        self.assertEqual(mn.extract_admin_tags("foo#bar"), [])
        self.assertEqual(mn.extract_admin_tags("email#tag@example.com"), [])

    def test_empty_and_none(self) -> None:
        self.assertEqual(mn.extract_admin_tags(""), [])
        self.assertEqual(mn.extract_admin_tags(None), [])


class TestMentionNotificationFormat(unittest.TestCase):
    def test_exact_format_with_short_text(self) -> None:
        text = mn.build_mention_notification(
            ticket_id=7,
            user_first_name="Иван",
            text="Привет, это тест",
            link="https://t.me/c/1234567890/555",
        )
        self.assertEqual(
            text,
            "🔔 Упоминание в тикете #7\n"
            "👤 От: Иван\n"
            "💬 «Привет, это тест»\n\n"
            "[🔗 Перейти к сообщению](https://t.me/c/1234567890/555)",
        )

    def test_truncates_quote_to_100_chars_with_ellipsis(self) -> None:
        text = mn.build_mention_notification(
            ticket_id=1,
            user_first_name="Иван",
            text="a" * 250,
            link="https://example.com",
        )
        self.assertIn("💬 «" + "a" * 100 + "...»", text)
        self.assertNotIn("a" * 101, text)

    def test_does_not_add_ellipsis_to_short_text(self) -> None:
        text = mn.build_mention_notification(
            ticket_id=1,
            user_first_name="Иван",
            text="коротко",
            link="https://example.com",
        )
        self.assertIn("💬 «коротко»", text)
        self.assertNotIn("коротко...", text)

    def test_escapes_html_in_quote_and_name(self) -> None:
        text = mn.build_mention_notification(
            ticket_id=1,
            user_first_name="<script>alert(1)</script>",
            text="<b>жирный</b> &amp; ещё",
            link="https://example.com",
        )
        self.assertNotIn("<b>", text)
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;b&gt;жирный&lt;/b&gt; &amp;amp; ещё", text)
        self.assertIn("👤 От: &lt;script&gt;alert(1)&lt;/script&gt;", text)


class TestNotifyMentions(unittest.IsolatedAsyncioTestCase):
    bot: Bot
    session: MockSession

    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_mention_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="Админ", role="admin"
        )
        await repo.create_admin(
            self.conn, tg_user_id=SECOND_ADMIN_TG, display_tag="Второй", role="admin"
        )
        owner = await repo.get_admin_by_tg_id(self.conn, OWNER_TG)
        self.assertIsNotNone(owner)
        assert owner is not None
        self.assertEqual(str(owner["role"]), "owner")

        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        mn._cooldowns.clear()

    async def asyncTearDown(self) -> None:
        mn._cooldowns.clear()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_sends_dm_with_ticket_name_and_link(self) -> None:
        sent = await mn.notify_mentions(
            bot=self.bot,
            ticket_id=7,
            group_chat_id=ADMIN_GROUP_ID,
            group_message_id=555,
            text="Спроси #Админ",
            user_first_name="Иван",
        )
        self.assertEqual(sent, 1)
        texts = self.session.dm_texts(ADMIN_TG)
        self.assertEqual(len(texts), 1)
        self.assertEqual(
            texts[0],
            "🔔 Упоминание в тикете #7\n"
            "👤 От: Иван\n"
            "💬 «Спроси #Админ»\n\n"
            "[🔗 Перейти к сообщению](https://t.me/c/1234567890/555)",
        )

    async def test_owner_and_unknown_tags_are_ignored(self) -> None:
        sent = await mn.notify_mentions(
            bot=self.bot,
            ticket_id=8,
            group_chat_id=ADMIN_GROUP_ID,
            group_message_id=556,
            text="Спроси #Владелец и #Несуществующий",
            user_first_name="Иван",
        )
        self.assertEqual(sent, 0)
        self.assertEqual(self.session.send_message_calls(), [])

    async def test_multiple_tags_send_to_each_admin_once(self) -> None:
        sent = await mn.notify_mentions(
            bot=self.bot,
            ticket_id=9,
            group_chat_id=ADMIN_GROUP_ID,
            group_message_id=557,
            text="#Админ и #Второй и #Админ",
            user_first_name="Петр",
        )
        self.assertEqual(sent, 2)
        self.assertEqual(len(self.session.dm_texts(ADMIN_TG)), 1)
        self.assertEqual(len(self.session.dm_texts(SECOND_ADMIN_TG)), 1)

    async def test_cooldown_per_ticket_and_admin(self) -> None:
        kwargs = dict(
            bot=self.bot,
            group_chat_id=ADMIN_GROUP_ID,
            group_message_id=558,
            text="#Админ",
            user_first_name="Иван",
        )
        self.assertEqual(await mn.notify_mentions(ticket_id=10, **kwargs), 1)
        self.session.clear()
        # Тот же тикет и тот же админ — молча.
        self.assertEqual(await mn.notify_mentions(ticket_id=10, **kwargs), 0)
        self.assertEqual(self.session.send_message_calls(), [])
        # Другой тикет — можно снова.
        self.assertEqual(await mn.notify_mentions(ticket_id=11, **kwargs), 1)
        self.session.clear()
        # Тот же тикет, другой админ — можно.
        self.assertEqual(
            await mn.notify_mentions(
                ticket_id=10,
                bot=self.bot,
                group_chat_id=ADMIN_GROUP_ID,
                group_message_id=559,
                text="#Второй",
                user_first_name="Иван",
            ),
            1,
        )
        self.assertEqual(len(self.session.dm_texts(SECOND_ADMIN_TG)), 1)

    async def test_five_messages_in_a_minute_send_only_first(self) -> None:
        for _ in range(5):
            await mn.notify_mentions(
                bot=self.bot,
                ticket_id=12,
                group_chat_id=ADMIN_GROUP_ID,
                group_message_id=600,
                text="#Админ",
                user_first_name="Иван",
            )
        self.assertEqual(len(self.session.dm_texts(ADMIN_TG)), 1)

    async def test_no_tags_no_sends(self) -> None:
        sent = await mn.notify_mentions(
            bot=self.bot,
            ticket_id=13,
            group_chat_id=ADMIN_GROUP_ID,
            group_message_id=601,
            text="Просто текст и @someone",
            user_first_name="Иван",
        )
        self.assertEqual(sent, 0)
        self.assertEqual(self.session.send_message_calls(), [])


class TestFollowupHandlerIntegration(unittest.IsolatedAsyncioTestCase):
    """Проверяем, что реальный хендлер сообщения в тикете запускает уведомление."""

    bot: Bot
    session: MockSession

    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_mention_integration_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="Админ", role="admin"
        )
        self.category = await repo.create_category(
            self.conn, name="Тестовая поддержка", slug="mention-test"
        )
        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        mn._cooldowns.clear()

    async def asyncTearDown(self) -> None:
        mn._cooldowns.clear()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _open_ticket_for(self, tg_id: int, first_name: str) -> aiosqlite.Row:
        user = await repo.ensure_user(self.conn, tg_id, first_name=first_name)
        return await repo.create_ticket(
            self.conn,
            user_id=int(user["id"]),
            category_id=int(self.category["id"]),
        )

    async def test_first_message_with_tag_notifies_admin(self) -> None:
        await repo.ensure_user(self.conn, AUTHOR_TG, first_name="Иван")
        self.session.clear()

        storage = MemoryStorage()
        state = FSMContext(
            storage=storage,
            key=StorageKey(bot_id=123456789, chat_id=AUTHOR_TG, user_id=AUTHOR_TG),
        )
        await state.set_state(TicketCreation.waiting_message)
        await state.update_data(
            category_id=int(self.category["id"]),
            category_name="Тестовая поддержка",
        )

        message = make_message(
            self.bot,
            "Нужна помощь с #Админ",
            chat_id=AUTHOR_TG,
            user_id=AUTHOR_TG,
            first_name="Иван",
            message_id=910,
        )
        await user_first_ticket_message(message, state, self.bot)
        await mn.flush_notification_tasks()

        mentions = [
            text
            for chat_id in (ADMIN_TG, OWNER_TG)
            for text in self.session.dm_texts(chat_id)
            if "Упоминание в тикете" in text
        ]
        self.assertEqual(len(mentions), 1)
        self.assertIn("👤 От: Иван", mentions[0])
        self.assertIn("Нужна помощь с #Админ", mentions[0])
        group_ids = self.session.group_message_ids(ADMIN_GROUP_ID)
        self.assertTrue(
            any(
                f"https://t.me/c/{INTERNAL_GROUP_ID}/{mid}" in mentions[0]
                for mid in group_ids
            ),
            f"ссылка на сообщение группы не найдена: {mentions[0]}",
        )

    async def test_followup_with_tag_notifies_admin_with_link(self) -> None:
        ticket = await self._open_ticket_for(AUTHOR_TG, "Иван")
        self.session.clear()

        message = make_message(
            self.bot,
            "Проблема с #Админ сегодня не решена",
            chat_id=AUTHOR_TG,
            user_id=AUTHOR_TG,
            first_name="Иван",
            message_id=900,
        )
        await user_followup_message(message, self.bot)
        await mn.flush_notification_tasks()

        dms = self.session.dm_texts(ADMIN_TG)
        self.assertEqual(len(dms), 1)
        self.assertIn(f"🔔 Упоминание в тикете #{ticket['id']}", dms[0])
        self.assertIn("👤 От: Иван", dms[0])
        self.assertIn("Проблема с #Админ сегодня не решена", dms[0])

        group_ids = self.session.group_message_ids(ADMIN_GROUP_ID)
        self.assertTrue(
            any(
                f"https://t.me/c/{INTERNAL_GROUP_ID}/{mid}" in dms[0]
                for mid in group_ids
            ),
            f"ссылка на сообщение группы не найдена: {dms[0]}",
        )

    async def test_followup_without_tag_sends_nothing_to_admins(self) -> None:
        await self._open_ticket_for(AUTHOR_TG, "Иван")
        self.session.clear()

        message = make_message(
            self.bot,
            "Просто вопросов нет, спасибо",
            chat_id=AUTHOR_TG,
            user_id=AUTHOR_TG,
            first_name="Иван",
            message_id=901,
        )
        await user_followup_message(message, self.bot)
        await mn.flush_notification_tasks()

        self.assertEqual(self.session.dm_texts(ADMIN_TG), [])
        self.assertEqual(self.session.dm_texts(OWNER_TG), [])

    async def test_followup_mentioning_only_owner_notifies_nobody(self) -> None:
        await self._open_ticket_for(AUTHOR_TG, "Иван")
        self.session.clear()

        message = make_message(
            self.bot,
            "Спроси #Владелец",
            chat_id=AUTHOR_TG,
            user_id=AUTHOR_TG,
            first_name="Иван",
            message_id=902,
        )
        await user_followup_message(message, self.bot)
        await mn.flush_notification_tasks()

        self.assertEqual(self.session.dm_texts(ADMIN_TG), [])
        self.assertEqual(self.session.dm_texts(OWNER_TG), [])


if __name__ == "__main__":
    unittest.main()