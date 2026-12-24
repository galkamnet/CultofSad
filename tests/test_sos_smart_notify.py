"""Тесты «умного» уведомления в режиме технических работ (SOS).

Сценарии по критериям готовности:
* первое сообщение пользователя -> одно ЛС-уведомление;
* повторное сообщение внутри кулдауна (5 мин) -> тишина, хендлеры не вызываются;
* сообщение после истечения кулдауна -> новое уведомление;
* владелец/совладелец проходят насквозь;
* закрытые ЛС -> ошибка глотается, кулдаун всё равно фиксируется;
* кулдаун хранится в SQLite и переживает перезапуск бота;
* после выключения SOS бот снова отвечает всем.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

# ВАЖНО: до любых импортов проекта (они читают .env/настройки при импорте).
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import database
import repositories as repo
import runtime
import sos_manager
from main import build_dispatcher
from middlewares.sos_blocker import SOS_BLOCKER

from tests.test_security import COOWNER_TG, GROUP_ID, OWNER_TG, FakeSession

USER_TG_BASE = 900000
_user_counter = 0

BOT_TOKEN = "123456789:AAHfakeTokenForTests123456789"


class DmBlockedSession(FakeSession):
    """Имитирует закрытые ЛС: отправка в private -> 403 Forbidden."""

    async def make_request(self, bot, method, timeout=5, **kwargs):
        if type(method).__name__ == "SendMessage" and int(method.chat_id) != GROUP_ID:
            raise TelegramForbiddenError(method, "chat not found")
        return await super().make_request(bot, method, timeout=timeout, **kwargs)


class SosSmartNotifyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        global _user_counter
        await database.close_db()
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cult_sos_test_"))
        conn = await database.init_db(self.tmpdir / "data" / "bot.db")
        await database.create_tables(conn)
        await database.seed_default_data(conn)
        await repo.create_admin(
            conn, tg_user_id=OWNER_TG, display_tag="SosOwner", role="owner"
        )
        await repo.create_admin(
            conn, tg_user_id=COOWNER_TG, display_tag="SosCo", role="co_owner"
        )

        self.session = FakeSession()
        self.bot = Bot(token=BOT_TOKEN, session=self.session)
        self.dp = build_dispatcher()
        runtime.bind(self.dp, self.bot, worker_factory=lambda: [])
        self._mid = 8000
        self._upd = 5000

        _user_counter += 1
        self.usr = USER_TG_BASE + _user_counter

    async def asyncTearDown(self) -> None:
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- помощники ---------------------------------------------------------

    def _use_session(self, session: FakeSession) -> None:
        self.session = session
        self.bot = Bot(token=BOT_TOKEN, session=session)

    async def _feed_message(
        self, user_id: int, text: str, chat_id: int = GROUP_ID
    ) -> None:
        self._mid += 1
        self._upd += 1
        message = Message(
            message_id=self._mid,
            date=datetime.now(),
            chat=Chat(id=chat_id, type="supergroup" if chat_id < 0 else "private"),
            from_user=User(id=user_id, is_bot=False, first_name="User"),
            text=text,
            bot=self.bot,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._upd, message=message))

    async def _feed_callback(self, user_id: int, data: str) -> None:
        self._mid += 1
        self._upd += 1
        message = Message(
            message_id=self._mid,
            date=datetime.now(),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(id=1, is_bot=True, first_name="Bot"),
            text="panel",
            bot=self.bot,
        )
        callback = CallbackQuery(
            id=f"cb{self._upd}",
            from_user=User(id=user_id, is_bot=False, first_name="User"),
            chat_instance="1",
            message=message,
            data=data,
        ).as_(self.bot)
        await self.dp.feed_update(
            self.bot, Update(update_id=self._upd, callback_query=callback)
        )

    def _dms(self) -> list[dict[str, Any]]:
        return [m for m in self.session.sent if m["chat_id"] == self.usr]

    def _group_messages(self) -> list[dict[str, Any]]:
        return [
            m for m in self.session.sent + self.session.edits if m["chat_id"] == GROUP_ID
        ]

    async def _stop_sos(self) -> None:
        self.assertTrue(runtime.request_stop())
        self.addCleanup(runtime.request_resume)

    # --- сценарии -----------------------------------------------------------

    async def test_first_message_notifies_second_is_silent(self) -> None:
        await self._stop_sos()

        await self._feed_message(self.usr, "нужна помощь")
        self.assertEqual(len(self._dms()), 1, "первое сообщение -> одно ЛС-уведомление")
        self.assertIn("технические работы", self._dms()[0]["text"].lower())
        self.assertIn("Бот временно не отвечает", self._dms()[0]["text"])

        group_before = len(self._group_messages())
        await self._feed_message(self.usr, "второе сообщение через минуту")
        self.assertEqual(len(self._dms()), 1, "внутри кулдауна второго ЛС быть не должно")
        self.assertEqual(
            len(self._group_messages()),
            group_before,
            "сообщение не должно доходить до хендлеров (тикета нет)",
        )
        self.assertIsNone(
            await repo.get_latest_open_ticket_id_for_user(database.get_conn(), self.usr),
            "во время SOS тикет не должен создаваться",
        )

    async def test_all_user_events_blocked_and_notified_once(self) -> None:
        """Сообщение, кнопка и правка сообщения не доходят до хендлеров."""
        await self._stop_sos()
        group_before = len(self._group_messages())

        await self._feed_message(self.usr, "первое")
        self.assertEqual(len(self._dms()), 1)

        # Второе сообщение — внутри кулдауна.
        await self._feed_message(self.usr, "второе")
        # Нажатие кнопки должно быть закрыто, но хендлер не сработать.
        await self._feed_callback(self.usr, "dash:menu")
        # Правка сообщения — молча, без нового ЛС.
        self._mid += 1
        self._upd += 1
        edited = Message(
            message_id=self._mid,
            date=datetime.now(),
            edit_date=int(datetime.now().timestamp()),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            from_user=User(id=self.usr, is_bot=False, first_name="User"),
            text="отредактировано",
            bot=self.bot,
        )
        await self.dp.feed_update(
            self.bot, Update(update_id=self._upd, edited_message=edited)
        )

        self.assertEqual(len(self._dms()), 1, "внутри кулдауна уведомлений быть не должно")
        self.assertEqual(
            len(self._group_messages()),
            group_before,
            "ни сообщение, ни кнопка, ни правка не должны доходить до хендлеров",
        )

    async def test_middleware_works_when_registered_on_message_observer(self) -> None:
        """Регресс: мидлваря не должна падать, если её повесить на dp.message.

        Раньше на суб-наблюдателе aiogram передавал Message, а не Update,
        и блокировка падала с AttributeError (событие терялось).
        """
        await self._stop_sos()

        dp = Dispatcher(storage=MemoryStorage())
        dp.message.outer_middleware(SOS_BLOCKER)
        handled: list[str] = []

        @dp.message()
        async def _collect(message: Message) -> None:
            handled.append(message.text or "")

        self._mid += 1
        self._upd += 1
        user_message = Message(
            message_id=self._mid,
            date=datetime.now(),
            chat=Chat(id=self.usr, type="private"),
            from_user=User(id=self.usr, is_bot=False, first_name="User"),
            text="проверка",
            bot=self.bot,
        )
        await dp.feed_update(self.bot, Update(update_id=self._upd, message=user_message))

        self.assertEqual(
            handled, [], "обычный пользователь не должен доходить до хендлера"
        )
        self.assertEqual(len(self._dms()), 1, "должно прийти одно ЛС-уведомление")

        self._mid += 1
        self._upd += 1
        owner_message = Message(
            message_id=self._mid,
            date=datetime.now(),
            chat=Chat(id=OWNER_TG, type="private"),
            from_user=User(id=OWNER_TG, is_bot=False, first_name="Owner"),
            text="/dashboard",
            bot=self.bot,
        )
        await dp.feed_update(self.bot, Update(update_id=self._upd, message=owner_message))

        self.assertEqual(handled, ["/dashboard"], "владелец должен проходить насквозь")

    async def test_notified_again_after_cooldown(self) -> None:
        await self._stop_sos()
        await self._feed_message(self.usr, "первое")
        self.assertEqual(len(self._dms()), 1)

        # 6 минут назад — кулдаун истёк.
        await sos_manager.set_sos_notify(self.usr, int(time.time()) - 400)
        await self._feed_message(self.usr, "через шесть минут")
        self.assertEqual(len(self._dms()), 2, "после истечения кулдауна -> новое уведомление")

    async def test_not_before_full_cooldown(self) -> None:
        await self._stop_sos()
        await self._feed_message(self.usr, "первое")
        self.assertEqual(len(self._dms()), 1)

        # 4 минуты — кулдаун ещё идёт (с запасом, чтобы тест не зависел
        # от задержек между записью метки и сообщением).
        await sos_manager.set_sos_notify(self.usr, int(time.time()) - 240)
        await self._feed_message(self.usr, "слишком рано")
        self.assertEqual(len(self._dms()), 1, "внутри кулдауна уведомления ещё нет")

    async def test_callback_query_notifies_once(self) -> None:
        await self._stop_sos()

        await self._feed_callback(self.usr, "dash:menu")
        self.assertEqual(len(self._dms()), 1, "нажатие кнопки -> одно уведомление")

        await self._feed_callback(self.usr, "dash:menu")
        self.assertEqual(len(self._dms()), 1, "повторное нажатие в кулдауне -> тишина")

    async def test_owner_and_co_owner_pass_through(self) -> None:
        await self._stop_sos()
        group_before = len(self._group_messages())

        await self._feed_message(OWNER_TG, "/status")
        await self._feed_message(COOWNER_TG, "/status")

        self.assertEqual(
            len(self._group_messages()),
            group_before + 2,
            "владелец и совладелец должны проходить без ограничений",
        )
        self.assertEqual(self._dms(), [], "менеджерам не должно приходить уведомлений")

    async def test_closed_dm_still_records_cooldown(self) -> None:
        self._use_session(DmBlockedSession())
        await self._stop_sos()

        await self._feed_message(self.usr, "первое")
        await self._feed_message(self.usr, "второе")
        self.assertEqual(
            self.session.sent,
            [],
            "при закрытых ЛС не должно быть ни уведомлений, ни сбоев",
        )

        # Кулдаун записан, даже если доставить не удалось: после сброса времени
        # бот снова пытается (и снова глотает ошибку), но не шлёт в цикле.
        await sos_manager.set_sos_notify(self.usr, int(time.time()) - 400)
        await self._feed_message(self.usr, "после истечения кулдауна")
        self.assertEqual(self.session.sent, [])

    async def test_cooldown_survives_restart(self) -> None:
        await self._stop_sos()
        await self._feed_message(self.usr, "первое")
        self.assertEqual(len(self._dms()), 1)

        # «Перезагрузка»: закрываем соединение и открываем его заново на том же файле.
        await database.close_db()
        conn = await database.init_db(self.tmpdir / "data" / "bot.db")
        await database.create_tables(conn)
        self.dp = build_dispatcher()
        runtime.bind(self.dp, self.bot, worker_factory=lambda: [])
        runtime.request_stop()

        await self._feed_message(self.usr, "второе после рестарта")
        self.assertEqual(
            len(self._dms()),
            1,
            "кулдаун должен читаться из SQLite после перезапуска",
        )

        await sos_manager.set_sos_notify(self.usr, int(time.time()) - 400)
        await self._feed_message(self.usr, "после рестарта и истечения кулдауна")
        self.assertEqual(len(self._dms()), 2)

    async def test_check_and_send_sos_notify_cooldown(self) -> None:
        await self._stop_sos()

        self.assertTrue(
            await sos_manager.check_and_send_sos_notify(self.usr, self.bot),
            "первый вызов должен отправить уведомление",
        )
        self.assertEqual(len(self._dms()), 1)

        self.assertFalse(
            await sos_manager.check_and_send_sos_notify(self.usr, self.bot),
            "внутри кулдауна — тишина",
        )
        self.assertEqual(len(self._dms()), 1)

        await sos_manager.set_sos_notify(self.usr, int(time.time()) - 400)
        self.assertTrue(
            await sos_manager.check_and_send_sos_notify(self.usr, self.bot),
            "после истечения кулдауна — повторное уведомление",
        )
        self.assertEqual(len(self._dms()), 2)

    async def test_sos_off_restores_normal_answers(self) -> None:
        await self._stop_sos()
        await self._feed_message(self.usr, "во время работ")
        self.assertEqual(len(self._dms()), 1)

        self.assertTrue(runtime.request_resume())
        group_before = len(self._group_messages())
        # Проверяем в ЛС: в группе команды ограничены правами участников.
        await self._feed_message(self.usr, "/start", chat_id=self.usr)
        self.assertEqual(
            len(self._dms()),
            2,
            "после выключения SOS бот должен отвечать обычным пользователям",
        )
        self.assertIn(
            "Здесь можно выдохнуть",
            self._dms()[-1]["text"],
            "после выключения SOS срабатывает обычный хендлер /start",
        )