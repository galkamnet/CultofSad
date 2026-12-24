"""Тесты RP-действий и отношений."""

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

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from admin_handlers import router as admin_panel_router  # noqa: E402
from handlers import admin_router, user_router  # noqa: E402
from main import build_dispatcher  # noqa: E402
from moderation_handlers import router as moderation_router  # noqa: E402
from owner_handlers import router as owner_router  # noqa: E402
from rp_actions import ACTIONS, CATEGORIES, normalize_action_text  # noqa: E402
from rp_handlers import router as rp_router  # noqa: E402
from summons_handlers import router as summons_router  # noqa: E402

OWNER = 111
ADMIN_A = 333
ADMIN_B = 444
USER = 999
GROUP = -1001234567890


class TestRPCatalog(unittest.TestCase):
    def test_catalog_matches_current_actions(self) -> None:
        self.assertEqual(len(ACTIONS), 8)
        self.assertEqual(
            {action.slug for action in ACTIONS},
            {"kiss", "hug", "hit", "pan_kill", "gift", "kneel", "walk", "read_book"},
        )
        self.assertEqual(
            set(CATEGORIES),
            {
                "Дружба и эмоции",
                "Отношения",
                "Весёлые действия",
                "Подарки и забота",
                "Приключения",
            },
        )

    def test_aliases_unique_and_no_forbidden_words(self) -> None:
        seen: dict[str, str] = {}
        for action in ACTIONS:
            for alias in action.aliases:
                key = normalize_action_text(alias)
                self.assertNotIn(key, seen, f"duplicate alias {key!r}")
                seen[key] = action.slug
                for forbidden in ("ирис", "ириски", "болты"):
                    self.assertNotIn(forbidden, key)


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 20000

    def clear(self) -> None:
        self.calls.clear()

    async def make_request(self, bot_instance: object, method: object, timeout: float = 5, **kwargs: object) -> object:
        self.calls.append(method)
        if method.__class__.__name__ in {"SendMessage", "EditMessageText", "EditMessageReplyMarkup", "SendPhoto"}:
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(self, bot_instance: object, method: object, timeout: float = 5, chunk_size: int = 1024, **kwargs: object) -> None:
        return None

    async def close(self) -> None:
        pass

    def texts(self) -> list[str]:
        return [getattr(m, "text", None) or getattr(m, "caption", None) or "" for m in self.calls]

    def sends_to(self, chat_id: int) -> list[object]:
        return [
            m
            for m in self.calls
            if m.__class__.__name__ == "SendMessage" and getattr(m, "chat_id", None) == chat_id
        ]

    def callback_datas(self) -> list[str]:
        out: list[str] = []
        for m in self.calls:
            markup = getattr(m, "reply_markup", None)
            if markup is not None:
                for row in markup.inline_keyboard:
                    for btn in row:
                        if btn.callback_data:
                            out.append(btn.callback_data)
        return out

    def answers(self) -> list[str]:
        return [getattr(m, "text", None) or "" for m in self.calls if m.__class__.__name__ == "AnswerCallbackQuery"]


def _user(uid: int, username: str | None = None) -> User:
    return User(id=uid, is_bot=False, first_name="User", username=username)


def _message(mid: int, chat_id: int, uid: int, text: str | None = None, reply_to: Message | None = None, username: str | None = None) -> Message:
    return Message(
        message_id=mid,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type="supergroup" if chat_id < 0 else "private"),
        from_user=_user(uid, username),
        text=text,
        reply_to_message=reply_to,
    )


class TestRPRepository(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_rp_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        self.admin_a = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_A, display_tag="Alpha", role="admin", telegram_username="AlphaUser"
        )
        self.admin_b = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_B, display_tag="Beta", role="admin", telegram_username="BetaUser"
        )

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_bond_lifecycle_and_antiflood_counts(self) -> None:
        bond = await repo.create_bond(self.conn, self.admin_a["id"], self.admin_b["id"])
        self.assertEqual(bond["status"], "pending")
        await repo.add_bond_event(self.conn, bond["id"], self.admin_a["id"], "requested")
        self.assertEqual(
            await repo.count_recent_bond_requests(self.conn, self.admin_a["id"], seconds=600), 1
        )

        accepted = await repo.accept_bond(self.conn, bond["id"], self.admin_b["id"])
        self.assertIsNotNone(accepted)
        self.assertEqual(accepted["status"], "active")

        await repo.create_rp_action(
            self.conn,
            actor_id=self.admin_a["id"],
            target_id=self.admin_b["id"],
            action="hug",
            chat_id=GROUP,
            status="done",
        )
        self.assertEqual(await repo.count_recent_rp_actions(self.conn, self.admin_a["id"]), 1)

        main_result = await repo.set_main_bond(self.conn, bond["id"], self.admin_a["id"])
        self.assertIsNotNone(main_result)
        ended = await repo.end_bond(self.conn, bond["id"])
        self.assertEqual(ended["status"], "ended")
        self.assertEqual(ended["is_main"], 0)


class TestRPDispatcher(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_rp_route_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        self.admin_a = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_A, display_tag="Alpha", role="admin", telegram_username="AlphaUser"
        )
        self.admin_b = await repo.create_admin(
            self.conn, tg_user_id=ADMIN_B, display_tag="Beta", role="admin", telegram_username="BetaUser"
        )
        self.session = MockSession()
        self.bot = Bot(token="123456789:AAEtesttesttesttesttesttesttest", session=self.session)
        for router_obj in (owner_router, summons_router, admin_panel_router, rp_router, moderation_router, admin_router, user_router):
            try:
                object.__setattr__(router_obj, "_parent_router", None)
            except Exception:
                try:
                    router_obj.parent_router = None
                except Exception:
                    pass
        self.dp = build_dispatcher()
        self.seq = {"u": 4000, "m": 0, "c": 0}

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(self, message: Message) -> None:
        self.seq["u"] += 1
        await self.dp.feed_update(self.bot, Update(update_id=self.seq["u"], message=message))

    async def _pm(self, uid: int, text: str, username: str | None = None) -> None:
        self.seq["m"] += 1
        await self._feed(_message(self.seq["m"], uid, uid, text, username=username))

    async def _group_reply(self, uid: int, author_id: int, text: str, username: str | None = None) -> Message:
        self.seq["m"] += 1
        author_msg = _message(self.seq["m"], GROUP, author_id, "сообщение автора", username=username)
        self.seq["m"] += 1
        reply_msg = _message(self.seq["m"], GROUP, uid, text, reply_to=author_msg, username=username)
        await self._feed(reply_msg)
        return author_msg

    async def _callback(self, uid: int, data: str, username: str | None = None) -> None:
        self.seq["u"] += 1
        self.seq["c"] += 1
        self.seq["m"] += 1
        cb = CallbackQuery(
            id=f"rp-{self.seq['c']}",
            from_user=_user(uid, username),
            chat_instance="ci",
            data=data,
            message=_message(self.seq["m"], GROUP, uid, "panel"),
        )
        await self.dp.feed_update(self.bot, Update(update_id=self.seq["u"], callback_query=cb))

    async def test_hug_unknown_consent_and_bond_flow(self) -> None:
        # Known action by admin A towards admin B.
        self.session.clear()
        await self._group_reply(ADMIN_A, ADMIN_B, "обнять", username="BetaUser")
        joined = "\n".join(self.session.texts())
        self.assertIn("#Alpha обнимает #Beta", joined)
        cursor = await self.conn.execute("SELECT action FROM rp_actions ORDER BY id DESC LIMIT 1")
        self.assertEqual((await cursor.fetchone())[0], "hug")

        # Unknown chat text in an admin-to-admin reply must stay silent
        # (no "Не знаю такого действия" spam).
        self.session.clear()
        await self._group_reply(ADMIN_A, ADMIN_B, "непонятноедействие")
        self.assertFalse(
            any("Не знаю такого действия" in t for t in self.session.texts()),
            self.session.texts(),
        )
        self.session.clear()
        await self._group_reply(ADMIN_A, ADMIN_B, "Сюдаааа")
        self.assertFalse(
            any("Не знаю такого действия" in t for t in self.session.texts()),
            self.session.texts(),
        )

        # Regular user gets admin-only message for a known RP word.
        self.session.clear()
        await self._pm(USER, "обнять")
        self.assertTrue(
            any("доступна только администраторам" in t for t in self.session.texts()), self.session.texts()
        )

        # Base action: kiss executes directly (no consent step in the 4-action core).
        self.session.clear()
        await self._group_reply(ADMIN_A, ADMIN_B, "поцеловать", username="BetaUser")
        joined = "\n".join(self.session.texts())
        self.assertIn("#Alpha целует #Beta", joined)
        self.assertFalse([d for d in self.session.callback_datas() if d.startswith("rp:accept_action:")])

        # Bond creation via reply + button acceptance.
        self.session.clear()
        await self._group_reply(ADMIN_A, ADMIN_B, "создать связь", username="BetaUser")
        accept_bond = next((d for d in self.session.callback_datas() if d.startswith("rp:bond_accept:")), None)
        self.assertIsNotNone(accept_bond, self.session.callback_datas())
        bond_id = int(accept_bond.rsplit(":", 1)[1])
        await self._callback(ADMIN_B, accept_bond, username="BetaUser")
        bond = await repo.get_bond_by_id(self.conn, bond_id)
        self.assertEqual(bond["status"], "active")

        # Status/history/main/break via text commands.
        self.session.clear()
        await self._group_reply(ADMIN_A, ADMIN_B, "статус связи", username="BetaUser")
        self.assertTrue(any("активна" in t for t in self.session.texts()), self.session.texts())
        await self._group_reply(ADMIN_A, ADMIN_B, "сделать связь основной", username="BetaUser")
        bond = await repo.get_bond_by_id(self.conn, bond_id)
        self.assertEqual(bond["is_main"], 1)
        await self._group_reply(ADMIN_B, ADMIN_A, "разорвать связь", username="AlphaUser")
        bond = await repo.get_bond_by_id(self.conn, bond_id)
        self.assertEqual(bond["status"], "ended")

    async def test_actions_and_aliases(self) -> None:
        by_slug = {action.slug: action for action in ACTIONS}
        self.assertEqual(
            set(by_slug),
            {"kiss", "hug", "hit", "pan_kill", "gift", "kneel", "walk", "read_book"},
        )
        hit = by_slug["hit"]
        kiss = by_slug["kiss"]
        self.assertFalse(hit.requires_consent)
        self.assertFalse(kiss.requires_consent)
        self.assertFalse(by_slug["hug"].requires_consent)
        self.assertTrue(by_slug["pan_kill"].requires_consent)
        self.assertTrue(by_slug["kneel"].requires_consent)

        cases = (
            ("обнять", "hug", "#Alpha обнимает #Beta"),
            ("уебать", "hit", "#Alpha уебал #Beta"),
            ("поцеловать", "kiss", "#Alpha целует #Beta"),
            ("подарить", "gift", "#Alpha дарит подарок #Beta"),
            ("погулять", "walk", "#Alpha идёт на прогулку с #Beta"),
        )
        for text, expected_action, expected_text in cases:
            self.session.clear()
            await self._group_reply(ADMIN_A, ADMIN_B, text, username="BetaUser")
            joined = "\n".join(self.session.texts())
            self.assertIn(expected_text, joined, text)
            cursor = await self.conn.execute("SELECT action FROM rp_actions ORDER BY id DESC LIMIT 1")
            self.assertEqual((await cursor.fetchone())[0], expected_action, text)

    async def test_rp_help_and_list(self) -> None:
        self.session.clear()
        await self._pm(OWNER, "/рп помощь", username="OwnerUser")
        self.assertTrue(any("Как пользоваться" in t for t in self.session.texts()), self.session.texts())
        self.session.clear()
        await self._pm(OWNER, "/рп", username="OwnerUser")
        joined = "\n".join(self.session.texts())
        self.assertIn("Дружба и эмоции", joined)
        self.assertIn("rp:list_actions", self.session.callback_datas())


if __name__ == "__main__":
    unittest.main()
