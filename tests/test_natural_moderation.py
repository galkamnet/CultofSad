"""Тесты реплей-модерации и текстовой статистики.

Покрывают:
- reply «мут/бан/варн …» -> действие идентично slash-команде (права, БД, ответ);
- ключевое слово не первым словом, word boundary («иммунитет», «банк»);
- ответа нет -> реакции нет; slash-команды не перехватываются;
- обычный админ получает отказ, прочие пользователи молчат;
- отсутствие причины -> запрос причины;
- «статистика за день/неделю/месяц» от владельца -> сводка, обычному
  админу -> заглушка, неизвестный период -> подсказка;
- статистика считает тикеты, время ответа, активность и модерацию.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111,222")

import database  # noqa: E402
import repositories as repo  # noqa: E402
from aiogram import Bot, Dispatcher, Router  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import Chat, Message, Update, User  # noqa: E402

from handlers.moderation_commands import (  # noqa: E402
    NO_RIGHTS_TEXT,
    register_commands,
)
from handlers.natural_moderation import (  # noqa: E402
    STATS_DENIED_TEXT,
    parse_natural_command,
    parse_period,
    parse_stats_command,
    register,
)

GROUP_ID = -1001234567890
OWNER_ID = 111
ADMIN_ID = 9001
TARGET_ID = 777
PLAIN_USER_ID = 31337


class _MockSession(BaseSession):
    """Записывает исходящие запросы без сети."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self._next_id = 5000

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = type(method).__name__
        if name == "GetChat":
            chat_id = getattr(method, "chat_id", None)
            if isinstance(chat_id, int) or str(chat_id).lstrip("-").isdigit():
                uid = int(chat_id)
                return Chat(id=uid, type="user", username=f"user{uid}")
            username = str(chat_id).lstrip("@")
            return Chat(
                id=777 if username == "user777" else 888,
                type="user",
                username=username,
            )
        if name == "SendMessage":
            self._next_id += 1
            return SimpleNamespace(message_id=self._next_id)
        if name in {"RestrictChatMember", "BanChatMember"}:
            return True
        return True

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError
        yield  # pragma: no cover

    async def close(self) -> None:
        pass


def _sent_texts(session: _MockSession) -> list[str]:
    return [
        str(getattr(method, "text", ""))
        for method in session.calls
        if type(method).__name__ == "SendMessage"
    ]


def _stats_text(session: _MockSession) -> str:
    for method in session.calls:
        if type(method).__name__ == "SendMessage":
            text = str(getattr(method, "text", ""))
            if text.startswith("📊 Статистика"):
                return text
    raise AssertionError("сообщение со статистикой не отправлено")


def _calls_of(session: _MockSession, name: str) -> list[Any]:
    return [m for m in session.calls if type(m).__name__ == name]


async def _feed(
    dispatcher: Dispatcher,
    bot: Bot,
    user_id: int,
    text: str,
    *,
    update_id: int,
    reply_to_id: int | None = None,
) -> None:
    reply = None
    if reply_to_id is not None:
        reply = Message(
            message_id=reply_to_id,
            date=datetime.now(),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(
                id=reply_to_id,
                is_bot=False,
                first_name="Target",
                username=f"user{reply_to_id}",
            ),
        )
    update = Update(
        update_id=update_id,
        message=Message(
            message_id=update_id,
            date=datetime.now(),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(
                id=user_id,
                is_bot=False,
                first_name="Tester",
                username="tester",
            ),
            text=text,
            reply_to_message=reply,
        ),
    )
    await dispatcher.feed_update(bot, update)


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_natmod_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        owner = await repo.get_admin_by_tg_id(self.conn, OWNER_ID)
        if owner is None:
            await repo.create_admin(
                self.conn,
                tg_user_id=OWNER_ID,
                display_tag="Owner",
                role="owner",
                telegram_username="owner111",
            )
        await repo.create_admin(
            self.conn,
            tg_user_id=ADMIN_ID,
            display_tag="Mod",
            role="admin",
            telegram_username="mod9001",
        )

        self.session = _MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.dispatcher = Dispatcher(storage=MemoryStorage())

        mod_router = Router(name="moderation_commands_test")
        register_commands(mod_router)
        natural_router = Router(name="natural_moderation_test")
        register(natural_router)
        # Порядок важен: natural — до admin/тикетного роутера в боте,
        # здесь достаточно, чтобы slash и реплей не конфликтовали.
        self.dispatcher.include_router(natural_router)
        self.dispatcher.include_router(mod_router)

    async def asyncTearDown(self) -> None:
        await self.bot.session.close()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)


class ParserTests(unittest.TestCase):
    def test_keyword_may_not_be_first(self) -> None:
        self.assertEqual(
            parse_natural_command("Спам в чате, мут 2ч предупреждаю"),
            ("мут", ["2ч", "предупреждаю"]),
        )

    def test_word_boundary(self) -> None:
        for text in ("иммунитет", "вариант", "банк", "баня", "мутить его", "смут 2ч спам"):
            self.assertIsNone(parse_natural_command(text), text)

    def test_slash_not_intercepted(self) -> None:
        self.assertIsNone(parse_natural_command("/mute 2 спам"))
        self.assertIsNone(parse_natural_command("/ban реклама"))

    def test_no_params(self) -> None:
        self.assertEqual(parse_natural_command("мут"), ("мут", []))
        self.assertEqual(parse_natural_command("мут: 2ч спам"), ("мут", ["2ч", "спам"]))

    def test_stats_command(self) -> None:
        self.assertEqual(parse_stats_command("статистика за неделю"), "за неделю")
        self.assertEqual(parse_stats_command("/статистика день"), "день")
        self.assertIsNone(parse_stats_command("мут 2ч спам"))
        self.assertEqual(parse_period(""), ("day", "день"))
        self.assertEqual(parse_period("неделя"), ("week", "неделю"))
        self.assertEqual(parse_period("за месяц"), ("month", "месяц"))
        self.assertIsNone(parse_period("за час"))


class NaturalModerationTests(_Base):
    async def test_reply_mute_default_24h(self) -> None:
        before = int(datetime.now(timezone.utc).timestamp())
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "мут спам",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        restricts = _calls_of(self.session, "RestrictChatMember")
        self.assertEqual(len(restricts), 1)
        restrict = restricts[0]
        self.assertEqual(restrict.user_id, TARGET_ID)
        self.assertGreaterEqual(restrict.until_date, before + 24 * 3600 - 5)
        self.assertLessEqual(restrict.until_date, before + 24 * 3600 + 5)

        texts = _sent_texts(self.session)
        self.assertEqual(len(texts), 1)
        self.assertIn("🚫 МУТ", texts[0])
        self.assertIn("Срок: 24 ч", texts[0])
        self.assertIn("спам", texts[0])

    async def test_reply_mute_with_hours_and_reason(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "Спам в чате, мут 2ч предупреждаю",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        restricts = _calls_of(self.session, "RestrictChatMember")
        self.assertEqual(len(restricts), 1)
        self.assertAlmostEqual(
            restricts[0].until_date
            - int(datetime.now(timezone.utc).timestamp()),
            2 * 3600,
            delta=10,
        )
        text = _sent_texts(self.session)[0]
        self.assertIn("Срок: 2 ч", text)
        self.assertIn("предупреждаю", text)

    async def test_reply_ban(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "бан нарушение правил",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        bans = _calls_of(self.session, "BanChatMember")
        self.assertEqual(len(bans), 1)
        self.assertEqual(bans[0].user_id, TARGET_ID)
        text = _sent_texts(self.session)[0]
        self.assertIn("🛑 БАН", text)
        self.assertIn("нарушение правил", text)

    async def test_reply_warn(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "варн оскорбление",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        rows = await repo.list_user_warnings(self.conn, TARGET_ID)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "оскорбление")
        self.assertEqual(rows[0]["admin_id"], OWNER_ID)
        text = _sent_texts(self.session)[0]
        self.assertIn("ПРЕДУПРЕЖДЕНИЕ", text)
        self.assertIn("1/3", text)

    async def test_word_boundary_ignored(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "иммунитет, банк, вариант",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        self.assertEqual(_calls_of(self.session, "RestrictChatMember"), [])
        self.assertEqual(_calls_of(self.session, "BanChatMember"), [])
        self.assertEqual(_sent_texts(self.session), [])

    async def test_no_reply_ignored(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "мут 2ч спам",
            update_id=1,
            reply_to_id=None,
        )
        self.assertEqual(_calls_of(self.session, "RestrictChatMember"), [])
        self.assertEqual(_sent_texts(self.session), [])

    async def test_slash_command_not_intercepted(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "/mute 2 спам",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        restricts = _calls_of(self.session, "RestrictChatMember")
        self.assertEqual(len(restricts), 1)
        self.assertIn("Срок: 2 ч", _sent_texts(self.session)[0])
        muted = await repo._fetchval(
            self.conn,
            "SELECT COUNT(*) FROM moderation_logs WHERE action = 'mute'",
        )
        self.assertEqual(int(muted or 0), 1)

    async def test_plain_user_silent(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            PLAIN_USER_ID,
            "мут 2ч спам",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        self.assertEqual(_calls_of(self.session, "RestrictChatMember"), [])
        self.assertEqual(_sent_texts(self.session), [])

    async def test_ordinary_admin_executes(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            ADMIN_ID,
            "мут 2ч спам",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        self.assertEqual(len(_calls_of(self.session, "RestrictChatMember")), 1)
        self.assertTrue(any("МУТ" in t for t in _sent_texts(self.session)))

    async def test_trainee_denied(self) -> None:
        trainee_id = 9002
        await repo.create_admin(
            self.conn,
            tg_user_id=trainee_id,
            display_tag="Trainee",
            role="admin",
            telegram_username="trainee9002",
        )
        await repo.set_admin_training(
            self.conn, tg_user_id=trainee_id, is_trainee=True
        )
        await _feed(
            self.dispatcher,
            self.bot,
            trainee_id,
            "мут 2ч спам",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        self.assertEqual(_calls_of(self.session, "RestrictChatMember"), [])
        self.assertEqual(_sent_texts(self.session), [NO_RIGHTS_TEXT])

    async def test_admin_chat_silent(self) -> None:
        await _feed(self.dispatcher, self.bot, ADMIN_ID, "привет", update_id=1)
        self.assertEqual(_sent_texts(self.session), [])
        self.assertEqual(_calls_of(self.session, "RestrictChatMember"), [])

    async def test_no_target_silent(self) -> None:
        await _feed(self.dispatcher, self.bot, OWNER_ID, "варн", update_id=1)
        self.assertEqual(_sent_texts(self.session), [])
        self.assertEqual(len(await repo.list_user_warnings(self.conn, TARGET_ID)), 0)

    async def test_missing_reason_asks(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "мут",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        self.assertEqual(_calls_of(self.session, "RestrictChatMember"), [])
        self.assertIn("Укажите причину", _sent_texts(self.session)[0])

    async def test_hours_without_reason_asks(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "мут 2ч",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        self.assertEqual(_calls_of(self.session, "RestrictChatMember"), [])
        self.assertIn("Укажите причину", _sent_texts(self.session)[0])


class StatisticsTests(_Base):
    async def _seed_ticket(
        self,
        *,
        created_at: datetime,
        closed: bool,
        reply_at: datetime | None,
        ref: str,
    ) -> None:
        user = await repo.ensure_user(self.conn, 500, first_name="User")
        categories = await repo.list_categories(self.conn)
        category_id = categories[0]["id"]
        ticket = await repo.create_ticket(
            self.conn,
            user_id=user["id"],
            category_id=category_id,
            public_ref=ref,
        )
        await self.conn.execute(
            "UPDATE tickets SET created_at = ?, status = ?, closed_at = ? WHERE id = ?",
            (
                created_at.strftime("%Y-%m-%d %H:%M:%S"),
                "closed" if closed else "open",
                created_at.strftime("%Y-%m-%d %H:%M:%S") if closed else None,
                ticket["id"],
            ),
        )
        if reply_at is not None:
            admin = await repo.get_admin_by_tg_id(self.conn, OWNER_ID)
            if admin is None:
                raise AssertionError("owner admin not found")
            await self.conn.execute(
                "INSERT INTO messages "
                "(ticket_id, sender_type, sender_admin_id, tg_chat_id, tg_message_id, kind, created_at) "
                "VALUES (?, 'admin', ?, ?, ?, 'text', ?)",
                (
                    ticket["id"],
                    admin["id"],
                    500,
                    900000,
                    reply_at.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            await self.conn.execute(
                "INSERT INTO admin_activity_log "
                "(admin_id, action_type, ticket_id, created_at) VALUES (?, 'reply', ?, ?)",
                (
                    admin["id"],
                    ticket["id"],
                    reply_at.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
        await self.conn.commit()

    async def test_stats_owner_counts(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "мут 2ч спам",
            update_id=1,
            reply_to_id=TARGET_ID,
        )
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "бан нарушение правил",
            update_id=2,
            reply_to_id=778,
        )
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "варн оскорбление",
            update_id=3,
            reply_to_id=779,
        )

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await self._seed_ticket(
            created_at=now - timedelta(minutes=60),
            closed=False,
            reply_at=now,
            ref="t_avg",
        )
        await self._seed_ticket(
            created_at=now,
            closed=True,
            reply_at=None,
            ref="t_closed",
        )

        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "статистика за день",
            update_id=4,
        )
        text = _stats_text(self.session)
        self.assertIn("📊 Статистика за день", text)
        self.assertIn("+2 новых, 1 закрыто", text)
        self.assertIn("Ср. время ответа: 60 мин", text)
        self.assertIn("1 админов ответили", text)
        self.assertIn("1 варнов, 1 мутов, 1 банов", text)

    async def test_stats_periods(self) -> None:
        for index, command in enumerate(
            (
                "статистика день",
                "статистика неделя",
                "статистика месяц",
                "статистика",
            ),
            start=1,
        ):
            await _feed(
                self.dispatcher,
                self.bot,
                OWNER_ID,
                command,
                update_id=index,
            )
        texts = [t for t in _sent_texts(self.session) if t.startswith("📊 Статистика")]
        self.assertEqual(len(texts), 4)
        self.assertIn("📊 Статистика за день", texts[0])
        self.assertIn("📊 Статистика за неделю", texts[1])
        self.assertIn("📊 Статистика за месяц", texts[2])
        self.assertIn("📊 Статистика за день", texts[3])

    async def test_stats_unknown_period(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "статистика за час",
            update_id=1,
        )
        self.assertIn("Неизвестный период", _sent_texts(self.session)[0])

    async def test_stats_admin_denied(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            ADMIN_ID,
            "статистика за неделю",
            update_id=1,
        )
        self.assertEqual(_sent_texts(self.session), [STATS_DENIED_TEXT])

    async def test_stats_empty(self) -> None:
        await _feed(
            self.dispatcher,
            self.bot,
            OWNER_ID,
            "статистика за день",
            update_id=1,
        )
        text = _stats_text(self.session)
        self.assertIn("+0 новых, 0 закрыто", text)
        self.assertIn("Ср. время ответа: —", text)
        self.assertIn("0 админов ответили", text)
        self.assertIn("0 варнов, 0 мутов, 0 банов", text)


if __name__ == "__main__":
    unittest.main()