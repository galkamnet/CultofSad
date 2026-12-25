"""Тесты канонического пути статистики после удаления /owner_stats.

Старый /owner_stats, owner:stats и menu:owner_stats удалены. Новый путь:
/panel (владелец) -> dash:team и /panel (админ в ЛС) -> личная статистика.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

import admin_handlers  # noqa: E402
import handlers.owner_dashboard as owner_dashboard  # noqa: E402
import help_handlers  # noqa: E402
import keyboards  # noqa: E402
import owner_handlers  # noqa: E402
from aiogram.types import InlineKeyboardMarkup  # noqa: E402


class TestOwnerStatsCanonical(unittest.IsolatedAsyncioTestCase):
    def test_old_api_and_keyboards_are_removed(self) -> None:
        self.assertFalse(hasattr(owner_handlers, "format_owner_stats_report"))
        self.assertFalse(hasattr(owner_handlers, "cmd_owner_stats"))
        self.assertFalse(hasattr(keyboards, "MENU_OWNER_STATS_CALLBACK"))
        self.assertNotIn("/owner_stats", help_handlers.HELP_TEXT)

    def test_team_text_uses_strict_green_red_and_summary(self) -> None:
        rows = [
            SimpleNamespace(id=1, display_tag="Alpha"),
            SimpleNamespace(id=2, display_tag="Beta"),
        ]
        stats_map = {
            1: {
                "messages_count": 245,
                "tickets_closed": 12,
                "avg_first_response": 8.0,
                "feedback_rating": 2.8,
            },
            2: {
                "messages_count": 150,
                "tickets_closed": 4,
                "avg_first_response": 11.5,
                "feedback_rating": None,
            },
        }
        norm_map = {1: 200, 2: 200}
        text = owner_dashboard._team_text(
            rows,
            {},
            {},
            0,
            1,
            2,
            stats_map=stats_map,
            norm_map=norm_map,
        )
        self.assertIn("📊 СТАТИСТИКА КОМАНДЫ", text)
        self.assertIn("🟢 Alpha — 245/200", text)
        self.assertIn("🔴 Beta — 150/200", text)
        self.assertNotIn("🟡", text)
        self.assertIn("Норму выполнили: 1 из 2", text)

    async def test_build_admin_stats_view_shared_renderer(self) -> None:
        stats = {
            "messages_count": 10,
            "tickets_taken": 2,
            "tickets_closed": 3,
            "avg_first_response": 4.5,
            "feedback_rating": 4.2,
        }
        with patch.object(
            admin_handlers.repo, "get_admin_stats", AsyncMock(return_value=stats)
        ), patch.object(
            admin_handlers.repo,
            "get_admin_norm_count",
            AsyncMock(return_value=245),
        ), patch.object(
            admin_handlers.settings,
            "admin_weekly_message_norm",
            200,
        ):
            text, keyboard = await admin_handlers.build_admin_stats_view(
                object(), 1, "week"
            )

        self.assertIn("📊 <b>Моя статистика</b>", text)
        self.assertIn("Период: <b>Неделя</b>", text)
        self.assertIn("🎯 <b>Норма:</b> 245/200 🟢", text)
        self.assertIsInstance(keyboard, InlineKeyboardMarkup)

    async def test_send_admin_stats_uses_shared_renderer(self) -> None:
        message = SimpleNamespace(answer=AsyncMock(return_value="sent"))
        with patch.object(
            admin_handlers,
            "get_conn",
            return_value=object(),
        ), patch.object(
            admin_handlers,
            "build_admin_stats_view",
            AsyncMock(return_value=("TEXT", "KEYBOARD")),
        ):
            result = await admin_handlers.send_admin_stats(message, 1, "week")

        self.assertEqual(result, "sent")
        message.answer.assert_awaited_once_with("TEXT", reply_markup="KEYBOARD")


if __name__ == "__main__":
    unittest.main()