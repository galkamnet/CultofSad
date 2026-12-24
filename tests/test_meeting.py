"""Тесты режима совещаний: /meeting, кнопка присутствия, выжимки отсутствующим."""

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
os.environ.setdefault("OWNER_IDS", "111")

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
import meeting as meeting_service  # noqa: E402
from main import build_dispatcher  # noqa: E402
from meeting import router as meeting_router  # noqa: E402

OWNER = 111
CO_OWNER = 222
ADMIN_A = 333
ADMIN_B = 444
ADMIN_C = 555
INACTIVE = 666
USER = 999
GROUP = -1001234567890


def _utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fmt(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.next_id = 2000

    async def send_message(self, chat_id: int, text: str = "", **kwargs: object) -> SimpleNamespace:
        self.next_id += 1
        self.sent.append((int(chat_id), text))
        return SimpleNamespace(message_id=self.next_id)

    async def edit_message_text(self, **kwargs: object) -> SimpleNamespace:
        self.next_id += 1
        self.edited.append(
            (
                int(kwargs["chat_id"]),
                int(kwargs["message_id"]),
                str(kwargs.get("text") or ""),
            )
        )
        return SimpleNamespace(message_id=self.next_id)


class MockSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.next_id = 3000

    def clear(self) -> None:
        self.calls.clear()

    async def make_request(
        self, bot_instance: object, method: object, timeout: float = 5, **kwargs: object
    ) -> object:
        self.calls.append(method)
        if method.__class__.__name__ in {
            "SendMessage",
            "EditMessageText",
            "EditMessageReplyMarkup",
            "SendPhoto",
        }:
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(
        self, bot_instance: object, method: object, timeout: float = 5, chunk_size: int = 1024
    ) -> None:
        return None

    async def close(self) -> None:
        return None

    def sends_to(self, chat_id: int) -> list[object]:
        return [
            method
            for method in self.calls
            if method.__class__.__name__ == "SendMessage"
            and getattr(method, "chat_id", None) == chat_id
        ]

    def answers(self) -> list[str]:
        return [
            getattr(method, "text", None) or ""
            for method in self.calls
            if method.__class__.__name__ == "AnswerCallbackQuery"
        ]


class MeetingTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_meeting_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)
        self.owner = await repo.create_admin(
            self.conn, tg_user_id=OWNER, display_tag="Owner", role="owner"
        )
        self.support = await repo.get_category_by_slug(self.conn, "support")
        self.user = await repo.ensure_user(self.conn, USER)

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _make_admin(
        self,
        tg_id: int,
        tag: str,
        *,
        role: str = "admin",
        vacation: bool = False,
        dnd: bool = False,
        busy: bool = False,
        inactive: bool = False,
    ) -> Any:
        admin = await repo.create_admin(
            self.conn, tg_user_id=tg_id, display_tag=tag, role=role
        )
        if vacation:
            await self.conn.execute(
                "UPDATE admins SET is_on_vacation = 1 WHERE id = ?", (admin["id"],)
            )
        if dnd:
            await self.conn.execute(
                "UPDATE admins SET is_dnd_active = 1 WHERE id = ?", (admin["id"],)
            )
        if busy:
            await repo.set_admin_duty_status(self.conn, int(admin["id"]), "busy")
        if inactive:
            await self.conn.execute(
                "UPDATE admins SET is_active = 0 WHERE id = ?", (admin["id"],)
            )
        await self.conn.commit()
        return admin

    async def _ticket(self) -> Any:
        ticket = await repo.create_ticket(
            self.conn, user_id=int(self.user["id"]), category_id=int(self.support["id"])
        )
        return await repo.get_ticket_details(self.conn, int(ticket["id"]))

    async def _add_group_message(
        self,
        ticket: Any,
        text: str,
        *,
        sender_type: str = "user",
        admin_id: int | None = None,
        tag: str | None = None,
    ) -> None:
        await repo.insert_message(
            self.conn,
            ticket_id=int(ticket["id"]),
            sender_type=sender_type,
            sender_admin_id=admin_id,
            sender_tag_snapshot=tag,
            tg_chat_id=GROUP,
            tg_message_id=int(ticket["id"]) * 100 + len(text),
            kind="text",
            text=text,
        )

    async def _make_meeting(
        self,
        *,
        minutes_ago: int = 20,
        topic: str = "Тест",
        message_id: int = 9001,
    ) -> Any:
        now = _utc()
        meeting = await repo.create_meeting(
            self.conn,
            chat_id=GROUP,
            initiated_by_admin_id=int(self.owner["id"]),
            topic=topic,
            started_at=now - timedelta(minutes=minutes_ago),
            ends_at=now - timedelta(minutes=1),
        )
        admins = await repo.get_active_admins(self.conn)
        await repo.insert_meeting_attendees(self.conn, int(meeting["id"]), admins)
        await repo.set_meeting_message(self.conn, int(meeting["id"]), message_id)
        return meeting


class TestMeetingService(MeetingTestCase):
    async def test_finalize_sends_summary_only_to_absent(self) -> None:
        admin_a = await self._make_admin(ADMIN_A, "TagA")
        admin_b = await self._make_admin(ADMIN_B, "TagB")
        admin_c = await self._make_admin(ADMIN_C, "TagC")
        ticket = await self._ticket()
        await self._add_group_message(
            ticket,
            "Обсуждали проблему с тикетом #123",
            sender_type="admin",
            admin_id=int(admin_a["id"]),
            tag="TagA",
        )
        await self._add_group_message(ticket, "Новые правила поддержки")

        meeting = await self._make_meeting(minutes_ago=30)
        created_at = str(meeting["started_at"])
        await repo.log_meeting_message(
            self.conn,
            meeting_id=int(meeting["id"]),
            tg_message_id=8001,
            sender_tg_id=int(admin_a["tg_user_id"]),
            kind="text",
            text="Обсуждали проблему с тикетом #123",
            caption=None,
            created_at=created_at,
        )
        await repo.log_meeting_message(
            self.conn,
            meeting_id=int(meeting["id"]),
            tg_message_id=8002,
            sender_tg_id=int(self.owner["tg_user_id"]),
            kind="text",
            text="Новые правила поддержки",
            caption=None,
            created_at=created_at,
        )
        attendance = await repo.get_meeting_attendance(self.conn, int(meeting["id"]))
        a_row = next(row for row in attendance if int(row["admin_id"]) == int(admin_a["id"]))
        updated = await repo.mark_meeting_present(
            self.conn, int(meeting["id"]), int(admin_a["id"]), _utc()
        )
        self.assertIsNotNone(updated)
        owner_mark = await repo.mark_meeting_present(
            self.conn, int(meeting["id"]), int(self.owner["id"]), _utc()
        )
        self.assertIsNotNone(owner_mark)
        self.assertEqual(len(attendance), 4)

        bot = FakeBot()
        results = await meeting_service.finalize_due_meetings(self.conn, bot, now=_utc())
        self.assertEqual(len(results), 1)

        absent_chats = {chat_id for chat_id, _ in bot.sent}
        self.assertEqual(absent_chats, {ADMIN_B, ADMIN_C})
        self.assertNotIn(ADMIN_A, absent_chats)
        for _chat_id, text in bot.sent:
            self.assertIn("Вы пропустили совещание", text)
            self.assertIn("#123", text)
            self.assertIn("Новые правила поддержки", text)

        self.assertEqual(len(bot.edited), 1)
        edited_chat, edited_message, final_text = bot.edited[0]
        self.assertEqual(edited_chat, GROUP)
        self.assertEqual(edited_message, 9001)
        self.assertIn("СОВЕЩАНИЕ ЗАВЕРШЕНО", final_text)
        self.assertIn("#TagA", final_text)
        self.assertIn("#TagB", final_text)
        self.assertIn("Полная переписка отправлена отсутствующим в ЛС: да", final_text)

        closed = await repo.get_meeting(self.conn, int(meeting["id"]))
        self.assertEqual(closed["status"], "completed")
        self.assertIsNotNone(closed["finished_at"])

    async def test_duplicate_mark_does_not_duplicate_row(self) -> None:
        admin_a = await self._make_admin(ADMIN_A, "TagA")
        meeting = await self._make_meeting()
        first = await repo.mark_meeting_present(
            self.conn, int(meeting["id"]), int(admin_a["id"]), _utc()
        )
        self.assertIsNotNone(first)
        second = await repo.mark_meeting_present(
            self.conn, int(meeting["id"]), int(admin_a["id"]), _utc()
        )
        self.assertIsNone(second)

        rows = [
            row
            for row in await repo.get_meeting_attendance(self.conn, int(meeting["id"]))
            if int(row["admin_id"]) == int(admin_a["id"])
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "present")

    async def test_render_progress_and_final(self) -> None:
        meeting = await self._make_meeting()
        admin_a = await self._make_admin(ADMIN_A, "TagA")
        admin_b = await self._make_admin(ADMIN_B, "TagB")
        await repo.insert_meeting_attendees(
            self.conn, int(meeting["id"]), [admin_a, admin_b]
        )
        attendance = await repo.get_meeting_attendance(self.conn, int(meeting["id"]))
        progress = meeting_service._render_meeting(
            meeting, attendance, "#Owner", final=False
        )
        self.assertIn("Вызваны", progress)
        self.assertIn("#TagA", progress)

        await repo.mark_meeting_present(
            self.conn, int(meeting["id"]), int(admin_a["id"]), _utc()
        )
        attendance = await repo.get_meeting_attendance(self.conn, int(meeting["id"]))
        progress = meeting_service._render_meeting(
            meeting, attendance, "#Owner", final=False
        )
        self.assertIn("Присутствуют", progress)
        self.assertIn("Ожидают", progress)
        self.assertNotIn("Ожидание подтверждения от", progress)

        final = meeting_service._render_meeting(
            meeting, attendance, "#Owner", final=True, summary_sent=True
        )
        self.assertIn("СОВЕЩАНИЕ ЗАВЕРШЕНО", final)
        self.assertIn("Присутствовали", final)
        self.assertIn("Отсутствовали", final)


class TestMeetingDispatcher(MeetingTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.admin_a = await self._make_admin(ADMIN_A, "TagA")
        self.admin_b = await self._make_admin(ADMIN_B, "TagB")
        self.admin_c = await self._make_admin(ADMIN_C, "TagC")
        self.dnd_admin = await self._make_admin(777, "DndAdmin", dnd=True)
        self.vacation_admin = await self._make_admin(888, "VacationAdmin", vacation=True)
        self.busy_admin = await self._make_admin(999, "BusyAdmin", busy=True)
        self.inactive_admin = await self._make_admin(666, "InactiveAdmin", inactive=True)

        self.session = MockSession()
        self.bot = Bot(token="123456789:***", session=self.session)
        for router_obj in (
            meeting_router,
        ):
            try:
                object.__setattr__(router_obj, "_parent_router", None)
            except Exception:
                pass
        self.dp = build_dispatcher()

    def _user(self, uid: int, username: str | None = None) -> User:
        return User(id=uid, is_bot=False, first_name="User", username=username)

    def _message(self, mid: int, chat_id: int, uid: int, text: str | None = None) -> Message:
        return Message(
            message_id=mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type="supergroup" if chat_id < 0 else "private"),
            from_user=self._user(uid),
            text=text,
        )

    async def _feed(self, update_id: int, update: Update) -> None:
        await self.dp.feed_update(self.bot, update)

    async def _latest_meeting(self) -> Any:
        return await repo.get_active_meeting(self.conn, GROUP)

    async def _start_flow(self, base_id: int, topic: str, minutes: str) -> None:
        """Запускает пошаговый сценарий из ЛС: /meeting -> тема -> минуты."""
        await self._feed(
            base_id,
            Update(update_id=base_id, message=self._message(base_id, OWNER, OWNER, "/meeting")),
        )
        await self._feed(
            base_id + 1,
            Update(update_id=base_id + 1, message=self._message(base_id + 1, OWNER, OWNER, topic)),
        )
        await self._feed(
            base_id + 2,
            Update(update_id=base_id + 2, message=self._message(base_id + 2, OWNER, OWNER, minutes)),
        )

    async def test_meeting_includes_all_active_admins_and_ignores_statuses(self) -> None:
        await self._start_flow(1001, "Тест совещания", "5")
        meeting = await self._latest_meeting()
        self.assertIsNotNone(meeting)
        self.assertEqual(meeting["topic"], "Тест совещания")
        started = datetime.strptime(meeting["started_at"], "%Y-%m-%d %H:%M:%S")
        ends = datetime.strptime(meeting["ends_at"], "%Y-%m-%d %H:%M:%S")
        self.assertEqual(int((ends - started).total_seconds()), 300)

        attendance = await repo.get_meeting_attendance(self.conn, int(meeting["id"]))
        roster = {int(row["tg_user_id"]) for row in attendance}
        self.assertEqual(
            roster,
            {OWNER, ADMIN_A, ADMIN_B, ADMIN_C, 777, 888, 999},
        )
        self.assertNotIn(INACTIVE, roster)

        group_texts = [getattr(method, "text", "") for method in self.session.sends_to(GROUP)]
        announcement = next(text for text in group_texts if "СОВЕЩАНИЕ НАЧАЛОСЬ" in text)
        for tag in ("#Owner", "#TagA", "#TagB", "#TagC", "#DndAdmin", "#VacationAdmin", "#BusyAdmin"):
            self.assertIn(tag, announcement)
        self.assertNotIn("#InactiveAdmin", announcement)
        send_methods = self.session.sends_to(GROUP)
        announcement_method = next(
            method
            for method in send_methods
            if "СОВЕЩАНИЕ НАЧАЛОСЬ" in str(getattr(method, "text", ""))
        )
        buttons = [
            button.text
            for row in announcement_method.reply_markup.inline_keyboard
            for button in row
        ]
        self.assertIn("✅ Я на месте / Ознакомлен", buttons)

    async def test_presence_callback_updates_once_and_duplicate_is_ignored(self) -> None:
        await self._start_flow(2001, "Тест", "15")
        meeting = await self._latest_meeting()
        meeting_id = int(meeting["id"])
        message_id = int(meeting["message_id"])

        callback = CallbackQuery(
            id="cb-1",
            from_user=self._user(ADMIN_A),
            chat_instance="ci",
            data=f"meeting:presence:{meeting_id}",
            message=self._message(7001, GROUP, ADMIN_A, "announcement"),
        )
        await self._feed(3, Update(update_id=1003, callback_query=callback))

        rows = {
            int(row["admin_id"]): row
            for row in await repo.get_meeting_attendance(self.conn, meeting_id)
        }
        self.assertEqual(rows[int(self.admin_a["id"])]["status"], "present")
        self.assertEqual(rows[int(self.admin_b["id"])]["status"], "absent")

        edits = [
            method
            for method in self.session.calls
            if method.__class__.__name__ == "EditMessageText"
        ]
        self.assertEqual(len(edits), 1)
        edited_text = str(edits[0].text)
        self.assertIn("#TagA", edited_text)
        self.assertIn("Присутствуют", edited_text)
        self.assertIn("#TagB", edited_text)
        self.assertIn("Ожидают", edited_text)

        await self._feed(
            4,
            Update(
                update_id=1004,
                callback_query=CallbackQuery(
                    id="cb-2",
                    from_user=self._user(ADMIN_A),
                    chat_instance="ci",
                    data=f"meeting:presence:{meeting_id}",
                    message=self._message(7002, GROUP, ADMIN_A, "announcement"),
                ),
            ),
        )
        self.assertTrue(any("уже отмечены" in answer for answer in self.session.answers()))
        edits_after_duplicate = [
            method
            for method in self.session.calls
            if method.__class__.__name__ == "EditMessageText"
        ]
        self.assertEqual(len(edits_after_duplicate), 1)
        self.assertEqual(
            sum(
                1
                for row in (await repo.get_meeting_attendance(self.conn, meeting_id))
                if int(row["admin_id"]) == int(self.admin_a["id"])
            ),
            1,
        )

    async def test_meeting_end_sends_summary_to_absent_only(self) -> None:
        await self._start_flow(3001, "Тест финал", "60")
        meeting = await self._latest_meeting()
        meeting_id = int(meeting["id"])

        await self._feed(
            6,
            Update(
                update_id=1006,
                callback_query=CallbackQuery(
                    id="cb-3",
                    from_user=self._user(ADMIN_A),
                    chat_instance="ci",
                    data=f"meeting:presence:{meeting_id}",
                    message=self._message(7003, GROUP, ADMIN_A, "announcement"),
                ),
            ),
        )
        self.session.clear()

        await self._feed(
            7,
            Update(
                update_id=1007,
                message=self._message(4, GROUP, OWNER, "/meeting_end"),
            ),
        )

        absent_chats = {method.chat_id for method in self.session.sends_to(ADMIN_B)} | {
            method.chat_id for method in self.session.sends_to(ADMIN_C)
        }
        # A должен быть помечен, B и C — получателями выжимок.
        self.assertEqual(len(self.session.sends_to(ADMIN_A)), 0)
        self.assertEqual(len(self.session.sends_to(ADMIN_B)), 1)
        self.assertEqual(len(self.session.sends_to(ADMIN_C)), 1)
        self.assertEqual(absent_chats, {ADMIN_B, ADMIN_C})
        for method in self.session.sends_to(ADMIN_B) + self.session.sends_to(ADMIN_C):
            self.assertIn("Вы пропустили совещание", method.text)

        closed = await repo.get_meeting(self.conn, meeting_id)
        self.assertEqual(closed["status"], "completed")

        edits = [
            method
            for method in self.session.calls
            if method.__class__.__name__ == "EditMessageText"
        ]
        self.assertTrue(edits)
        final_text = str(edits[-1].text)
        self.assertIn("СОВЕЩАНИЕ ЗАВЕРШЕНО", final_text)
        self.assertIn("#TagA", final_text)
        self.assertIn("#TagB", final_text)

    async def test_plain_admin_cannot_start_meeting(self) -> None:
        await self._feed(
            8,
            Update(
                update_id=1008,
                message=self._message(5, GROUP, ADMIN_B, "/meeting 5 Нельзя"),
            ),
        )
        self.assertIsNone(await self._latest_meeting())


if __name__ == "__main__":
    unittest.main()