"""Тесты автоматического архивирования закрытых тикетов."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")
os.environ.setdefault("RELAY_CHANNEL_ID", "")

import database  # noqa: E402
import repositories as repo  # noqa: E402


def _ts(days_ago: int) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


class TestTicketArchive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_archive_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)
        user = await repo.ensure_user(self.conn, 88001)
        self.user_id = int(user["id"])
        category = await repo._fetchone(self.conn, "SELECT id FROM categories ORDER BY id LIMIT 1")
        self.category_id = int(category[0])
        self._seq = 0

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _insert_ticket(self, status: str, closed_at: str | None, *, messages: int = 0) -> int:
        self._seq += 1
        cursor = await self.conn.execute(
            """
            INSERT INTO tickets (public_ref, user_id, category_id, status, closed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (f"t_arc{self._seq}", self.user_id, self.category_id, status, closed_at),
        )
        await self.conn.commit()
        ticket_id = int(cursor.lastrowid)
        for index in range(messages):
            await self.conn.execute(
                """
                INSERT INTO messages (ticket_id, sender_type, tg_chat_id, tg_message_id, kind, text)
                VALUES (?, 'user', ?, ?, 'text', ?)
                """,
                (ticket_id, 88001, 5000 + self._seq * 10 + index, f"msg {index}"),
            )
        if messages:
            await self.conn.commit()
        return ticket_id

    async def _count(self, sql: str, params: tuple = ()) -> int:
        cursor = await self.conn.execute(sql, params)
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def test_archive_only_old_closed_preserves_messages(self) -> None:
        old_id = await self._insert_ticket("closed", _ts(200), messages=2)
        recent_id = await self._insert_ticket("closed", _ts(10))
        open_id = await self._insert_ticket("open", _ts(200))
        null_closed_id = await self._insert_ticket("closed", None)

        moved = await repo.archive_old_tickets(self.conn, 90)

        self.assertEqual(moved, 1)
        self.assertEqual(await self._count("SELECT COUNT(*) FROM tickets WHERE id = ?", (old_id,)), 0)
        self.assertEqual(await self._count("SELECT COUNT(*) FROM tickets WHERE id = ?", (recent_id,)), 1)
        self.assertEqual(await self._count("SELECT COUNT(*) FROM tickets WHERE id = ?", (open_id,)), 1)
        self.assertEqual(
            await self._count("SELECT COUNT(*) FROM tickets WHERE id = ?", (null_closed_id,)), 1
        )

        archived = await repo._fetchone(
            self.conn, "SELECT id, public_ref, status, archived_at FROM tickets_archive WHERE id = ?", old_id
        )
        self.assertIsNotNone(archived)
        self.assertEqual(archived["status"], "closed")
        self.assertTrue(archived["public_ref"])
        self.assertIsNotNone(archived["archived_at"])

        # История не тронута: сообщения остались и указывают на архивный id.
        self.assertEqual(
            await self._count("SELECT COUNT(*) FROM messages WHERE ticket_id = ?", (old_id,)), 2
        )
        fk = await repo._fetchval(self.conn, "PRAGMA foreign_keys")
        self.assertEqual(int(fk or 0), 1)

        # Повторный запуск ничего не переносит (идемпотентно).
        self.assertEqual(await repo.archive_old_tickets(self.conn, 90), 0)

    async def test_archive_volume_10k(self) -> None:
        rows = []
        for index in range(10000):
            closed_at = _ts(200) if index < 6000 else _ts(1)
            rows.append((f"t_vol{index}", self.user_id, self.category_id, "closed", closed_at))
        await self.conn.executemany(
            """
            INSERT INTO tickets (public_ref, user_id, category_id, status, closed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            rows,
        )
        await self.conn.commit()

        started = time.perf_counter()
        moved = await repo.archive_old_tickets(self.conn, 90)
        elapsed = time.perf_counter() - started

        self.assertEqual(moved, 6000)
        self.assertEqual(await self._count("SELECT COUNT(*) FROM tickets"), 4000)
        self.assertEqual(await self._count("SELECT COUNT(*) FROM tickets_archive"), 6000)
        # Щедрая граница: операция одним INSERT...SELECT + DELETE, без построчного цикла.
        self.assertLess(elapsed, 60.0)


if __name__ == "__main__":
    unittest.main()
