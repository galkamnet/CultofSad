"""Тесты режима единичного объявления /announce.

Проверяет:
- права owner/co_owner (обычный админ не может запустить);
- FSM-ввод текста и рассылку в ЛС всем активным админам;
- сохранение форматирования и экранирование HTML;
- пропуск недоступного админа с логом и корректный отчёт;
- работу в группе и привязку FSM к инициатору;
- что /cancel не перехватывает чужие сценарии (/meeting и т.п.).

/call и /meeting не затрагиваются; их сценарии покрыты
tests/test_summons.py и tests/test_meeting.py.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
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
from aiogram.methods import EditMessageText, SendMessage  # noqa: E402
from aiogram.methods.base import TelegramMethod  # noqa: E402
from aiogram.types import (  # noqa: E402
    Chat,
    Message,
    MessageEntity,
    Update,
    User,
)

import database  # noqa: E402
import repositories as repo  # noqa: E402
from main import build_dispatcher  # noqa: E402

OWNER = 111
CO_OWNER = 222
ADMIN_A = 333
ADMIN_B = 444
ADMIN_C = 555
INACTIVE = 666
STRANGER = 777
GROUP = -1001234567890
PROMPT = "Введите текст объявления для рассылки всем активным админам"
ACTIVE = {OWNER, CO_OWNER, ADMIN_A, ADMIN_B, ADMIN_C}


class MockSession(BaseSession):
    """Фейковый Telegram-сеанс: пишет SendMessage-вызовы и умеет падать."""

    def __init__(self, fail_chat_ids: set[int] | None = None) -> None:
        super().__init__()
        self.calls: list[TelegramMethod] = []
        self.fail_chat_ids = fail_chat_ids or set()
        self.next_id = 5000

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod,
        timeout: int | None = None,
    ) -> Any:
        if isinstance(method, SendMessage):
            chat_id = getattr(method, "chat_id", None)
            if isinstance(chat_id, int) and chat_id in self.fail_chat_ids:
                raise RuntimeError("Forbidden: bot was blocked by the user")
        self.calls.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            self.next_id += 1
            return SimpleNamespace(message_id=self.next_id)
        return True

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        if False:
            yield b""

    async def close(self) -> None:
        return None

    def sends_to(self, chat_id: int) -> list[TelegramMethod]:
        result: list[TelegramMethod] = []
        for method in self.calls:
            if not isinstance(method, SendMessage):
                continue
            method_chat_id = getattr(method, "chat_id", None)
            if isinstance(method_chat_id, int) and method_chat_id == int(chat_id):
                result.append(method)
        return result

    def texts(self, chat_id: int) -> list[str]:
        return [
            str(getattr(method, "text", "") or "")
            for method in self.sends_to(chat_id)
        ]


class AnnounceTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await database.close_db()
        self.tmpdir = tempfile.mkdtemp(prefix="cult_announce_test_")
        self.db_path = Path(self.tmpdir) / "data" / "bot.db"
        self.conn = await database.init_db(self.db_path)
        await database.create_tables(self.conn)

        await repo.create_admin(
            self.conn,
            tg_user_id=OWNER,
            display_tag="Owner",
            role="owner",
            telegram_username="owner_tg",
        )
        await repo.create_admin(
            self.conn,
            tg_user_id=CO_OWNER,
            display_tag="Co",
            role="co_owner",
            telegram_username="co_tg",
        )
        await repo.create_admin(
            self.conn,
            tg_user_id=ADMIN_A,
            display_tag="TagA",
            role="admin",
            telegram_username="a_tg",
        )
        await repo.create_admin(
            self.conn,
            tg_user_id=ADMIN_B,
            display_tag="TagB",
            role="admin",
            telegram_username="b_tg",
        )
        await repo.create_admin(
            self.conn,
            tg_user_id=ADMIN_C,
            display_tag="TagC",
            role="admin",
            telegram_username="c_tg",
        )
        await repo.create_admin(
            self.conn,
            tg_user_id=INACTIVE,
            display_tag="Inactive",
            role="admin",
            telegram_username="inactive_tg",
        )
        await self.conn.execute(
            "UPDATE admins SET is_active = 0 WHERE tg_user_id = ?", (INACTIVE,)
        )
        await self.conn.commit()

        self.session = MockSession()
        self.bot = Bot(token="123456789:***", session=self.session)
        self.dp = build_dispatcher()

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _user(self, uid: int, username: str | None = None) -> User:
        return User(id=uid, is_bot=False, first_name="User", username=username)

    def _message(
        self,
        mid: int,
        chat_id: int,
        uid: int,
        text: str | None = None,
        *,
        entities: list[MessageEntity] | None = None,
        chat_type: str = "private",
    ) -> Message:
        return Message(
            message_id=mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=chat_id, type=chat_type),
            from_user=self._user(uid),
            text=text,
            entities=entities,
        )

    async def _feed(self, update_id: int, update: Update) -> None:
        await self.dp.feed_update(self.bot, update)

    async def _start_announce(self, uid: int, chat_id: int, chat_type: str = "private") -> None:
        await self._feed(
            1,
            Update(
                update_id=1,
                message=self._message(1, chat_id, uid, "/announce", chat_type=chat_type),
            ),
        )

    def _assert_no_announcement(self) -> None:
        for chat_id in ACTIVE:
            self.assertFalse(
                any("ОБЪЯВЛЕНИЕ" in text for text in self.session.texts(chat_id)),
                f"announcement leaked to {chat_id}: {self.session.texts(chat_id)}",
            )


class TestAnnouncePermissions(AnnounceTestCase):
    async def test_plain_admin_cannot_start(self) -> None:
        await self._feed(
            1,
            Update(
                update_id=1,
                message=self._message(1, ADMIN_A, ADMIN_A, "/announce"),
            ),
        )
        texts = self.session.texts(ADMIN_A)
        self.assertEqual(len(texts), 1, texts)
        self.assertIn("только владельцу и со-владельцу", texts[0])

        # Текст после отказа не должен ничего рассылать.
        await self._feed(
            2,
            Update(
                update_id=2,
                message=self._message(2, ADMIN_A, ADMIN_A, "Попытка текста"),
            ),
        )
        self._assert_no_announcement()

    async def test_demoted_initiator_cannot_send(self) -> None:
        await self._start_announce(OWNER, OWNER)
        await self.conn.execute(
            "UPDATE admins SET role = 'admin' WHERE tg_user_id = ?", (OWNER,)
        )
        await self.conn.commit()
        await self._feed(
            2,
            Update(
                update_id=2,
                message=self._message(2, OWNER, OWNER, "Текст после понижения"),
            ),
        )
        self._assert_no_announcement()
        self.assertIn("только владельцу и со-владельцу", self.session.texts(OWNER)[-1])

    async def test_co_owner_can_announce(self) -> None:
        await self._start_announce(CO_OWNER, CO_OWNER)
        await self._feed(
            2,
            Update(
                update_id=2,
                message=self._message(2, CO_OWNER, CO_OWNER, "Текст от co-owner"),
            ),
        )
        self.assertEqual(
            self.session.texts(CO_OWNER)[-1],
            "✅ Объявление отправлено 5 админам",
        )
        self.assertIn(
            "<b>ОБЪЯВЛЕНИЕ ОТ @co_tg</b>",
            self.session.sends_to(ADMIN_A)[0].text,
        )


class TestAnnounceFlow(AnnounceTestCase):
    async def test_owner_broadcasts_and_reports(self) -> None:
        await self._start_announce(OWNER, OWNER)
        self.assertEqual(self.session.texts(OWNER)[-1], PROMPT)

        await self._feed(
            2,
            Update(
                update_id=2,
                message=self._message(
                    2,
                    OWNER,
                    OWNER,
                    "Срочно: проверка бака\nВторой пункт",
                ),
            ),
        )

        for chat_id in (CO_OWNER, ADMIN_A, ADMIN_B, ADMIN_C):
            sends = self.session.sends_to(chat_id)
            self.assertEqual(len(sends), 1, (chat_id, sends))
            self.assertIn("📢 <b>ОБЪЯВЛЕНИЕ ОТ @owner_tg</b>", sends[0].text)
            self.assertIn("Срочно: проверка бака", sends[0].text)

        self.assertEqual(len(self.session.sends_to(INACTIVE)), 0)

        owner_sends = self.session.sends_to(OWNER)
        self.assertEqual(len(owner_sends), 3)  # prompt, announcement, report
        self.assertEqual(owner_sends[-1].text, "✅ Объявление отправлено 5 админам")

    async def test_formatting_is_preserved(self) -> None:
        await self._start_announce(OWNER, OWNER)
        await self._feed(
            2,
            Update(
                update_id=2,
                message=self._message(
                    2,
                    OWNER,
                    OWNER,
                    "ВАЖНО и важно",
                    entities=[
                        MessageEntity(type="bold", offset=0, length=5),
                        MessageEntity(type="italic", offset=8, length=5),
                    ],
                ),
            ),
        )
        for chat_id in ACTIVE:
            matches = [
                method
                for method in self.session.sends_to(chat_id)
                if "ВАЖНО" in str(getattr(method, "text", ""))
            ]
            self.assertEqual(len(matches), 1, (chat_id, matches))
            body = str(getattr(matches[0], "text", ""))
            self.assertIn("<b>ВАЖНО</b> и <i>важно</i>", body)
            self.assertNotIn("*ВАЖНО*", body)

    async def test_html_special_chars_are_escaped(self) -> None:
        await self._start_announce(OWNER, OWNER)
        await self._feed(
            2,
            Update(
                update_id=2,
                message=self._message(2, OWNER, OWNER, "1 < 2 и > 0 & OK"),
            ),
        )
        for chat_id in ACTIVE:
            matches = [
                method
                for method in self.session.sends_to(chat_id)
                if "1 < 2" in str(getattr(method, "text", ""))
                or "1 &lt; 2" in str(getattr(method, "text", ""))
            ]
            self.assertEqual(len(matches), 1, (chat_id, matches))
            body = matches[0].text
            self.assertIn("&lt;", body)
            self.assertIn("&gt;", body)
            self.assertIn("&amp;", body)

    async def test_blocked_admin_skipped_and_logged(self) -> None:
        self.session = MockSession(fail_chat_ids={ADMIN_B})
        self.bot = Bot(token="123456789:***", session=self.session)

        with self.assertLogs("announce", level="WARNING") as logs:
            await self._start_announce(OWNER, OWNER)
            await self._feed(
                2,
                Update(
                    update_id=2,
                    message=self._message(2, OWNER, OWNER, "Текст для проверки"),
                ),
            )

        self.assertEqual(len(self.session.sends_to(ADMIN_B)), 0)
        self.assertEqual(len(self.session.sends_to(ADMIN_A)), 1)
        self.assertEqual(len(self.session.sends_to(ADMIN_C)), 1)
        self.assertEqual(
            self.session.texts(OWNER)[-1],
            "✅ Объявление отправлено 4 админам\n⚠️ Не удалось доставить: 1",
        )
        joined = "\n".join(logs.output)
        self.assertIn(
            "Не удалось доставить объявление пользователю @b_tg", joined
        )

    async def test_blank_text_keeps_state(self) -> None:
        await self._start_announce(OWNER, OWNER)
        await self._feed(
            2,
            Update(update_id=2, message=self._message(2, OWNER, OWNER, "   ")),
        )
        self.assertIn("Текст не может быть пустым", self.session.texts(OWNER)[-1])

        await self._feed(
            3,
            Update(
                update_id=3,
                message=self._message(3, OWNER, OWNER, "Всё ок"),
            ),
        )
        self.assertEqual(
            self.session.texts(OWNER)[-1],
            "✅ Объявление отправлено 5 админам",
        )

    async def test_cancel_clears_state(self) -> None:
        await self._start_announce(OWNER, OWNER)
        await self._feed(
            2,
            Update(update_id=2, message=self._message(2, OWNER, OWNER, "/cancel")),
        )
        self.assertEqual(self.session.texts(OWNER)[-1], "Объявление отменено.")

        await self._feed(
            3,
            Update(update_id=3, message=self._message(3, OWNER, OWNER, "Текст после отмены")),
        )
        self._assert_no_announcement()

    async def test_cancel_does_not_interfere_with_other_flows(self) -> None:
        # Регрессия: /cancel раньше был глобальным в announce-роутере и
        # перехватывал отмену /meeting. Теперь он привязан к своему состоянию.
        await self._feed(
            1,
            Update(update_id=1, message=self._message(1, OWNER, OWNER, "/meeting")),
        )
        self.assertIn("Введите тему совещания", self.session.texts(OWNER)[-1])

        await self._feed(
            2,
            Update(update_id=2, message=self._message(2, OWNER, OWNER, "/cancel")),
        )
        self.assertIn(
            "Создание совещания отменено",
            self.session.texts(OWNER)[-1],
            self.session.texts(OWNER),
        )

    async def test_group_flow_and_state_bound_to_initiator(self) -> None:
        await self._start_announce(
            OWNER, GROUP, chat_type="supergroup"
        )
        self.assertIn(PROMPT, self.session.texts(GROUP)[-1])

        # Чужой пользователь в той же группе не должен запускать рассылку:
        # FSM-состояние привязано к инициатору.
        await self._feed(
            2,
            Update(
                update_id=2,
                message=self._message(
                    2, GROUP, STRANGER, "чужой текст", chat_type="supergroup"
                ),
            ),
        )
        self._assert_no_announcement()

        await self._feed(
            3,
            Update(
                update_id=3,
                message=self._message(
                    3, GROUP, OWNER, "Объявление из группы", chat_type="supergroup"
                ),
            ),
        )

        for chat_id in ACTIVE:
            sends = self.session.sends_to(chat_id)
            self.assertEqual(len(sends), 1, (chat_id, sends))
            self.assertIn("Объявление из группы", sends[0].text)
        self.assertEqual(
            self.session.texts(GROUP)[-1],
            "✅ Объявление отправлено 5 админам",
        )

    async def test_long_text_is_chunked(self) -> None:
        await self._start_announce(OWNER, OWNER)
        long_text = "Строка " + ("ключ " * 1200)
        self.assertGreater(len(long_text), 5000)

        await self._feed(
            2,
            Update(update_id=2, message=self._message(2, OWNER, OWNER, long_text)),
        )

        for chat_id in ACTIVE - {OWNER}:
            sends = self.session.sends_to(chat_id)
            self.assertGreaterEqual(len(sends), 2, (chat_id, len(sends)))
            for method in sends:
                self.assertLessEqual(len(str(method.text)), 4096)
            joined = "".join(str(method.text) for method in sends)
            self.assertIn("Строка", joined)
            self.assertIn("ключ", joined)
            self.assertEqual(
                sum("ОБЪЯВЛЕНИЕ ОТ" in str(method.text) for method in sends),
                1,
            )

        self.assertEqual(
            self.session.texts(OWNER)[-1],
            "✅ Объявление отправлено 5 админам",
        )


if __name__ == "__main__":
    unittest.main()