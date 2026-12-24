"""Тесты /pin и /unpin в админ-группе: права owner/co_owner, режимы и ошибки."""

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

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.exceptions import TelegramBadRequest  # noqa: E402
from aiogram.types import Chat, Message, Sticker, Update, User  # noqa: E402

import database  # noqa: E402
import repositories as repo  # noqa: E402
from config import settings  # noqa: E402
from main import build_dispatcher  # noqa: E402

GROUP_ID = int(settings.admin_group_id)
OWNER_TG = 5201
CO_OWNER_TG = 5202
ADMIN_TG = 5203
INACTIVE_CO_OWNER_TG = 5204
OUTSIDE_TG = 6000
USER_TG = 424242
TICKET_CARD_ID = 9001


class MockSession(BaseSession):
    """Сессия-заглушка: пишет вызовы API и умеет имитировать ошибки Telegram."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self.fail: dict[str, str] = {}

    async def make_request(self, bot_instance, method, timeout=5, **kwargs):
        name = type(method).__name__
        self.calls.append(method)
        if name in self.fail:
            raise TelegramBadRequest(method=method, message=self.fail[name])
        if name in {"SendMessage", "EditMessageText", "AnswerCallbackQuery"}:
            return SimpleNamespace(message_id=500 + len(self.calls))
        return True

    async def stream_content(self, *a, **k):
        return None

    async def close(self):
        pass

    def methods(self, name: str) -> list[object]:
        return [call for call in self.calls if type(call).__name__ == name]

    def texts(self) -> list[str]:
        return [str(getattr(m, "text", "") or "") for m in self.calls]

    def sends_to(self, chat_id: int) -> list[str]:
        return [
            str(m.text)
            for m in self.calls
            if type(m).__name__ == "SendMessage" and getattr(m, "chat_id", None) == chat_id
        ]


class GroupPinsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_pins_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "data" / "bot.db")
        await database.create_tables(self.conn)
        await database.seed_default_data(self.conn)

        await repo.create_admin(
            self.conn, tg_user_id=OWNER_TG, display_tag="PinOwner", role="owner"
        )
        await repo.create_admin(
            self.conn, tg_user_id=CO_OWNER_TG, display_tag="PinCoOwner", role="co_owner"
        )
        await repo.create_admin(
            self.conn, tg_user_id=ADMIN_TG, display_tag="PinAdmin", role="admin"
        )
        inactive = await repo.create_admin(
            self.conn,
            tg_user_id=INACTIVE_CO_OWNER_TG,
            display_tag="PinInactive",
            role="co_owner",
        )
        await self.conn.execute(
            "UPDATE admins SET is_active = 0 WHERE id = ?", (int(inactive["id"]),)
        )
        await self.conn.commit()

        user = await repo.ensure_user(self.conn, USER_TG)
        category = await repo.get_category_by_slug(self.conn, "support")
        ticket = await repo.create_ticket(
            self.conn,
            user_id=int(user["id"]),
            category_id=int(category["id"]),
        )
        await repo.insert_group_mapping(
            self.conn,
            ticket_id=int(ticket["id"]),
            group_chat_id=GROUP_ID,
            group_message_id=TICKET_CARD_ID,
        )

        self.session = MockSession()
        self.bot = Bot(token="123456789:test-token-for-imports", session=self.session)
        self.dp = build_dispatcher()
        self._mid = 5000
        self._upd = 9000

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _target_message(self, message_id: int, *, sticker: bool = False) -> Message:
        return Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=GROUP_ID, type="supergroup", title="Admins"),
            from_user=User(id=ADMIN_TG, is_bot=False, first_name="Admin"),
            text=None if sticker else "важное сообщение",
            sticker=(
                Sticker(
                    file_id="sticker-file-id",
                    file_unique_id="sticker-unique-id",
                    type="regular",
                    width=512,
                    height=512,
                    is_animated=False,
                    is_video=False,
                )
                if sticker
                else None
            ),
            bot=self.bot,
        )

    async def _feed(
        self,
        uid: int,
        text: str,
        *,
        reply_to: int | None = None,
        reply_is_sticker: bool = False,
    ) -> Message:
        self._mid += 1
        self._upd += 1
        message = Message(
            message_id=self._mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=GROUP_ID, type="supergroup", title="Admins"),
            from_user=User(id=uid, is_bot=False, first_name="U"),
            text=text,
            reply_to_message=(
                self._target_message(reply_to, sticker=reply_is_sticker)
                if reply_to is not None
                else None
            ),
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))
        return message

    # --- успешное закрепление -------------------------------------------------

    async def test_owner_pin_quiet_on_text(self) -> None:
        self.session.calls.clear()
        command = await self._feed(OWNER_TG, "/pin", reply_to=7001)

        pins = self.session.methods("PinChatMessage")
        self.assertEqual(len(pins), 1)
        self.assertEqual(int(pins[0].chat_id), GROUP_ID)
        self.assertEqual(pins[0].message_id, 7001)
        self.assertIs(pins[0].disable_notification, True, "по умолчанию закреп тихий")

        deletes = self.session.methods("DeleteMessage")
        self.assertEqual([d.message_id for d in deletes], [command.message_id])
        self.assertEqual(self.session.sends_to(USER_TG), [])

    async def test_co_owner_pin_loud_on_sticker(self) -> None:
        self.session.calls.clear()
        await self._feed(CO_OWNER_TG, "/pin loud", reply_to=7002, reply_is_sticker=True)

        pins = self.session.methods("PinChatMessage")
        self.assertEqual(len(pins), 1)
        self.assertEqual(pins[0].message_id, 7002)
        self.assertIs(pins[0].disable_notification, False, "/pin loud уведомляет")

    async def test_co_owner_pin_loud_russian_alias(self) -> None:
        self.session.calls.clear()
        await self._feed(CO_OWNER_TG, "/pin громко", reply_to=7003)

        pins = self.session.methods("PinChatMessage")
        self.assertEqual(len(pins), 1)
        self.assertIs(pins[0].disable_notification, False)

    # --- успешное открепление -------------------------------------------------

    async def test_co_owner_unpin_with_reply_on_sticker(self) -> None:
        self.session.calls.clear()
        command = await self._feed(
            CO_OWNER_TG, "/unpin", reply_to=7004, reply_is_sticker=True
        )

        unpins = self.session.methods("UnpinChatMessage")
        self.assertEqual(len(unpins), 1)
        self.assertEqual(unpins[0].message_id, 7004)
        self.assertEqual(
            [d.message_id for d in self.session.methods("DeleteMessage")],
            [command.message_id],
        )

    async def test_owner_unpin_without_reply_unpins_last(self) -> None:
        self.session.calls.clear()
        await self._feed(OWNER_TG, "/unpin")

        unpins = self.session.methods("UnpinChatMessage")
        self.assertEqual(len(unpins), 1)
        self.assertIsNone(unpins[0].message_id)
        self.assertEqual(self.session.methods("DeleteMessage")[0].message_id, self._mid)

    # --- отказы в правах ------------------------------------------------------

    async def test_regular_admin_refused_and_command_not_leaked(self) -> None:
        self.session.calls.clear()
        await self._feed(ADMIN_TG, "/pin", reply_to=TICKET_CARD_ID)

        self.assertEqual(self.session.methods("PinChatMessage"), [])
        self.assertEqual(self.session.sends_to(USER_TG), [], "/pin не должен уйти клиенту")
        texts = " ".join(self.session.texts())
        self.assertIn("владелец и совладелец", texts)
        self.assertEqual(len(self.session.methods("DeleteMessage")), 1)

    async def test_outsider_refused(self) -> None:
        self.session.calls.clear()
        await self._feed(OUTSIDE_TG, "/pin", reply_to=7005)

        self.assertEqual(self.session.methods("PinChatMessage"), [])
        texts = " ".join(self.session.texts()).lower()
        self.assertIn("только владелец и совладелец", texts)
        self.assertEqual(self.session.sends_to(USER_TG), [])

    async def test_inactive_co_owner_refused(self) -> None:
        self.session.calls.clear()
        await self._feed(INACTIVE_CO_OWNER_TG, "/pin", reply_to=7006)

        self.assertEqual(self.session.methods("PinChatMessage"), [])
        self.assertIn("только владелец и совладелец", " ".join(self.session.texts()).lower())

    # --- приоритет над ответами на тикеты ------------------------------------

    async def test_pin_reply_to_ticket_card_does_not_reach_user(self) -> None:
        self.session.calls.clear()
        await self._feed(OWNER_TG, "/pin", reply_to=TICKET_CARD_ID)

        self.assertEqual(len(self.session.methods("PinChatMessage")), 1)
        self.assertEqual(self.session.sends_to(USER_TG), [])
        self.assertNotIn("/pin", " ".join(self.session.sends_to(USER_TG)))

    # --- ошибки Telegram API и вызов без Reply --------------------------------

    async def test_bot_without_pin_rights_gets_friendly_error(self) -> None:
        self.session.calls.clear()
        self.session.fail["PinChatMessage"] = (
            "Bad Request: not enough rights to pin a message"
        )
        await self._feed(OWNER_TG, "/pin", reply_to=7007)

        texts = " ".join(self.session.texts())
        self.assertIn("нет прав закреплять", texts)
        self.assertIn("Закрепление сообщений", texts)

    async def test_unpin_already_unpinned_gets_friendly_error(self) -> None:
        self.session.calls.clear()
        self.session.fail["UnpinChatMessage"] = "Bad Request: message is not modified"
        await self._feed(OWNER_TG, "/unpin", reply_to=7008)

        texts = " ".join(self.session.texts()).lower()
        self.assertIn("не найдено", texts)

    async def test_pin_without_reply_warns_and_deletes_command(self) -> None:
        self.session.calls.clear()
        command = await self._feed(OWNER_TG, "/pin")

        self.assertEqual(self.session.methods("PinChatMessage"), [])
        self.assertIn("Ответьте командой /pin", " ".join(self.session.texts()))
        self.assertEqual(
            [d.message_id for d in self.session.methods("DeleteMessage")],
            [command.message_id],
        )


if __name__ == "__main__":
    unittest.main()
