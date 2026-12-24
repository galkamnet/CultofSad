"""Тесты системы наград: схема, /award (с текстом и через FSM), /rewards_history, статистика."""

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
from aiogram.types import Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from handlers.dashboard_admin import _stats_text  # noqa: E402
from main import build_dispatcher  # noqa: E402
from rewards import parse_award_command, split_command_args  # noqa: E402

OWNER_TG = 111
ADMIN_TG = 222
USER_TG = 333
OTHER_USER_TG = 444
GROUP_ID = -1001234567890


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 3000

    async def make_request(
        self, bot_instance: object, method: object, timeout: float = 5, **kwargs: object
    ) -> object:
        self.calls.append(method)
        if method.__class__.__name__ in {"SendMessage", "EditMessageText"}:
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(self, *args: object, **kwargs: object) -> None:
        return None

    async def close(self) -> None:
        pass

    def texts(self) -> list[str]:
        return [str(getattr(m, "text", "") or "") for m in self.calls]

    def last_text(self) -> str:
        texts = self.texts()
        return texts[-1] if texts else ""

    def sends_to(self, chat_id: int) -> list[str]:
        return [
            str(m.text)
            for m in self.calls
            if getattr(m, "chat_id", None) == chat_id
        ]


class RewardsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="rewards_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)

        self.owner = await repo.create_admin(
            conn=self.conn,
            tg_user_id=OWNER_TG,
            display_tag="Owner",
            role="owner",
            telegram_username="owner",
        )
        self.admin = await repo.create_admin(
            conn=self.conn,
            tg_user_id=ADMIN_TG,
            display_tag="Alpha",
            role="admin",
            telegram_username="alpha",
        )
        self.user = await repo.ensure_user(self.conn, USER_TG)
        await repo.update_user_profile(self.conn, USER_TG, username="kkiroova")
        self.other_user = await repo.ensure_user(self.conn, OTHER_USER_TG)
        await repo.update_user_profile(self.conn, OTHER_USER_TG, username="second")

        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.dp = build_dispatcher()
        self._mid = 5000
        self._upd = 9000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _feed(
        self,
        uid: int,
        text: str,
        *,
        chat_id: int | None = None,
        reply_to_uid: int | None = None,
    ) -> None:
        self._mid += 1
        self._upd += 1
        resolved_chat = GROUP_ID if chat_id is None else chat_id
        reply = None
        if reply_to_uid is not None:
            reply = Message(
                message_id=self._mid - 1,
                date=datetime.now(timezone.utc),
                chat=Chat(id=resolved_chat, type="private"),
                from_user=User(id=reply_to_uid, is_bot=False, first_name="User"),
                text="original",
            )
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(
                id=resolved_chat,
                type="supergroup" if resolved_chat < 0 else "private",
            ),
            from_user=User(id=uid, is_bot=False, first_name="User"),
            text=text,
            reply_to_message=reply,
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))

    async def _rows(self) -> list[object]:
        cursor = await self.conn.execute("SELECT * FROM user_rewards ORDER BY id")
        try:
            return list(await cursor.fetchall())
        finally:
            await cursor.close()

    # --- парсинг ---------------------------------------------------------

    def test_parse_award_command(self) -> None:
        self.assertEqual(
            parse_award_command("/award @kkiroova За терпение"),
            ("@kkiroova", "За терпение"),
        )
        self.assertEqual(
            parse_award_command("/award@MyBot @kkiroova За терпение"),
            ("@kkiroova", "За терпение"),
        )
        self.assertEqual(parse_award_command("/award @kkiroova"), ("@kkiroova", ""))
        self.assertEqual(parse_award_command("/award"), (None, ""))
        self.assertEqual(split_command_args("/rewards_history @kkiroova", "rewards_history"), "@kkiroova")

    # --- схема и репозиторий ----------------------------------------------

    async def test_user_rewards_schema(self) -> None:
        cursor = await self.conn.execute("PRAGMA table_info(user_rewards)")
        try:
            columns = {row[1]: row for row in await cursor.fetchall()}
        finally:
            await cursor.close()
        self.assertEqual(
            list(columns),
            ["id", "recipient_id", "issuer_id", "reward_name", "issued_at"],
        )
        self.assertEqual(columns["id"][2], "INTEGER")
        self.assertEqual(columns["recipient_id"][2], "INTEGER")
        self.assertEqual(columns["issuer_id"][2], "INTEGER")
        self.assertEqual(columns["reward_name"][2], "TEXT")
        self.assertEqual(columns["issued_at"][2], "DATETIME")
        self.assertEqual(columns["id"][5], 1)  # PK
        self.assertIsNotNone(columns["issued_at"][4])  # DEFAULT CURRENT_TIMESTAMP

    async def test_create_and_list_user_rewards(self) -> None:
        row = await repo.create_user_reward(
            self.conn,
            recipient_id=int(self.user["id"]),
            issuer_id=int(self.admin["id"]),
            reward_name="За терпение",
        )
        self.assertIsNotNone(row["issued_at"])
        self.assertEqual(row["reward_name"], "За терпение")
        self.assertEqual(row["recipient_id"], int(self.user["id"]))
        self.assertEqual(row["issuer_id"], int(self.admin["id"]))

        with self.assertRaises(ValueError):
            await repo.create_user_reward(
                self.conn,
                recipient_id=int(self.user["id"]),
                issuer_id=int(self.admin["id"]),
                reward_name="   ",
            )

        rows = await repo.list_user_rewards(self.conn, limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reward_name"], "За терпение")

    async def test_no_limit_per_user(self) -> None:
        for index in range(12):
            await repo.create_user_reward(
                self.conn,
                recipient_id=int(self.user["id"]),
                issuer_id=int(self.admin["id"]),
                reward_name=f"Награда {index}",
            )
        rows = await repo.list_user_rewards(
            self.conn, limit=100, recipient_id=int(self.user["id"])
        )
        self.assertEqual(len(rows), 12)
        general = await repo.list_user_rewards(self.conn, limit=10)
        self.assertEqual(len(general), 10)
        # Новые сверху
        self.assertEqual(general[0]["reward_name"], "Награда 11")

    # --- /award -----------------------------------------------------------

    async def test_award_with_text_in_group(self) -> None:
        self.session.calls.clear()
        await self._feed(
            ADMIN_TG,
            "/award @kkiroova За терпение и понимание",
            chat_id=GROUP_ID,
        )
        rows = await self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["recipient_id"], int(self.user["id"]))
        self.assertEqual(rows[0]["issuer_id"], int(self.admin["id"]))
        self.assertEqual(rows[0]["reward_name"], "За терпение и понимание")

        texts = self.session.texts()
        self.assertTrue(any("🏆 НАГРАДА ВРУЧЕНА!" in t for t in texts))
        self.assertTrue(any("За терпение и понимание" in t for t in texts))
        self.assertTrue(any("@alpha" in t for t in texts))
        self.assertTrue(any("@kkiroova" in t for t in texts))

    async def test_award_dm_confirms_and_announces_to_group(self) -> None:
        self.session.calls.clear()
        await self._feed(
            ADMIN_TG,
            "/award @kkiroova Причина из ЛС",
            chat_id=ADMIN_TG,
        )
        rows = await self._rows()
        self.assertEqual(len(rows), 1)
        dm_texts = self.session.sends_to(ADMIN_TG)
        group_texts = self.session.sends_to(GROUP_ID)
        self.assertTrue(any("🏆 НАГРАДА ВРУЧЕНА!" in t for t in dm_texts))
        self.assertTrue(any("🏆 НАГРАДА ВРУЧЕНА!" in t for t in group_texts))
        self.assertTrue(any("Причина из ЛС" in t for t in group_texts))

    async def test_award_username_case_insensitive(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/award @Kkiroova Регистр ника", chat_id=GROUP_ID)
        rows = await self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["recipient_id"], int(self.user["id"]))

    async def test_award_without_reason_uses_fsm(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/award @kkiroova", chat_id=GROUP_ID)
        self.assertEqual(len(await self._rows()), 0)
        self.assertIn("Введите причину награды", self.session.last_text())

        await self._feed(ADMIN_TG, "За терпение и понимание", chat_id=GROUP_ID)
        rows = await self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reward_name"], "За терпение и понимание")
        self.assertTrue(any("🏆 НАГРАДА ВРУЧЕНА!" in t for t in self.session.texts()))

    async def test_award_cancel_fsm(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/award @kkiroova", chat_id=GROUP_ID)
        await self._feed(ADMIN_TG, "/cancel", chat_id=GROUP_ID)
        self.assertEqual(len(await self._rows()), 0)
        self.assertIn("отменена", self.session.last_text().lower())

    async def test_award_unknown_user(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/award @nobody Причина", chat_id=GROUP_ID)
        self.assertEqual(len(await self._rows()), 0)
        self.assertIn("не найден", self.session.last_text())

    async def test_award_by_numeric_id(self) -> None:
        self.session.calls.clear()
        await self._feed(
            ADMIN_TG,
            f"/award {USER_TG} Причина по ID",
            chat_id=GROUP_ID,
        )
        rows = await self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["recipient_id"], int(self.user["id"]))

    async def test_award_reply_to_user(self) -> None:
        self.session.calls.clear()
        await self._feed(
            ADMIN_TG,
            "/award",
            chat_id=GROUP_ID,
            reply_to_uid=USER_TG,
        )
        self.assertEqual(len(await self._rows()), 0)
        self.assertIn("Введите причину", self.session.last_text())
        await self._feed(ADMIN_TG, "За отличную работу", chat_id=GROUP_ID)
        rows = await self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["recipient_id"], int(self.user["id"]))

    async def test_non_admin_cannot_award(self) -> None:
        self.session.calls.clear()
        await self._feed(OTHER_USER_TG, "/award @kkiroova Попытка", chat_id=OTHER_USER_TG)
        self.assertEqual(len(await self._rows()), 0)
        self.assertIn("доступна только активным администраторам", self.session.last_text())

    # --- история ----------------------------------------------------------

    async def test_rewards_history_general_and_filtered(self) -> None:
        for name in ("Первая", "Вторая", "Третья"):
            await repo.create_user_reward(
                self.conn,
                recipient_id=int(self.user["id"]),
                issuer_id=int(self.admin["id"]),
                reward_name=name,
            )
        await repo.create_user_reward(
            self.conn,
            recipient_id=int(self.other_user["id"]),
            issuer_id=int(self.admin["id"]),
            reward_name="Чужая награда",
        )

        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/rewards_history", chat_id=GROUP_ID)
        general = self.session.last_text()
        self.assertIn("📜 ИСТОРИЯ НАГРАД", general)
        self.assertIn("@kkiroova", general)
        self.assertIn("@second", general)
        self.assertIn("Третья", general)

        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/rewards_history @kkiroova", chat_id=GROUP_ID)
        filtered = self.session.last_text()
        self.assertIn("Показаны награды выбранного пользователя", filtered)
        self.assertIn("Первая", filtered)
        self.assertIn("Третья", filtered)
        self.assertNotIn("Чужая награда", filtered)

    async def test_rewards_history_empty(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/rewards_history", chat_id=GROUP_ID)
        self.assertIn("Наград пока не выдано", self.session.last_text())

        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/rewards_history @kkiroova", chat_id=GROUP_ID)
        self.assertIn("У этого пользователя нет наград", self.session.last_text())

    async def test_rewards_history_unknown_user(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/rewards_history @nobody", chat_id=GROUP_ID)
        self.assertIn("не найден", self.session.last_text())

    # --- статистика --------------------------------------------------------

    async def test_my_norm_contains_rewards_block(self) -> None:
        await repo.create_user_reward(
            self.conn,
            recipient_id=int(self.user["id"]),
            issuer_id=int(self.admin["id"]),
            reward_name="За вклад",
        )
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/my_norm", chat_id=ADMIN_TG)
        text = self.session.last_text()
        self.assertIn("🏆 Выданные награды: 1", text)
        self.assertIn("За вклад", text)

    async def test_dashboard_stats_text_contains_rewards(self) -> None:
        await repo.create_user_reward(
            self.conn,
            recipient_id=int(self.user["id"]),
            issuer_id=int(self.admin["id"]),
            reward_name="За статистику",
        )
        count = await repo.count_user_rewards_by_admin(self.conn, int(self.admin["id"]))
        recent = await repo.list_user_rewards_by_admin(
            self.conn, int(self.admin["id"]), limit=5
        )
        text = _stats_text(
            {"messages_count": 10, "actions_count": 3, "tickets_taken": 1},
            0,
            1.5,
            period="all_time",
            reward_count=count,
            recent_rewards=recent,
        )
        self.assertIn("🏆 Выданные награды: 1", text)
        self.assertIn("За статистику", text)


if __name__ == "__main__":
    unittest.main()