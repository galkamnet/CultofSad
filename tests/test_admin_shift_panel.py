"""Тесты панели смен и составу команды (admin_shift_panel).

Проверяем FSM-сценарии, права (добавление/удаление — только owner),
хранение started_at/available_until и «кто на смене» по явной смене.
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
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "123456789:test-token-for-imports")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111,222")

import admin_shift_panel as panel  # noqa: E402
import database  # noqa: E402
import repositories as repo  # noqa: E402
from states import AddAdminFlow, ShiftFlow  # noqa: E402


class FakeState:
    """Минимальный заменитель FSMContext для прямых вызовов хендлеров."""

    def __init__(self) -> None:
        self.state = None
        self.data: dict = {}
        self.cleared = False

    async def set_state(self, state) -> None:
        self.state = state

    async def update_data(self, **data) -> None:
        self.data.update(data)

    async def get_data(self) -> dict:
        return dict(self.data)

    async def clear(self) -> None:
        self.state = None
        self.data = {}
        self.cleared = True


def _callback(data: str, user_id: int, message_id: int = 1):
    message = SimpleNamespace(
        edit_text=AsyncMock(), answer=AsyncMock(), message_id=message_id
    )
    return SimpleNamespace(
        id=f"cb-{message_id}",
        from_user=SimpleNamespace(id=user_id),
        data=data,
        message=message,
        answer=AsyncMock(),
    )


def _edited_text(callback) -> str:
    args, kwargs = callback.message.edit_text.call_args
    return args[0] if args else kwargs.get("text", "")


def _answer(callback):
    """Возвращает (text, kwargs) для callback.answer независимо от способа вызова."""
    args, kwargs = callback.answer.call_args
    return (kwargs.get("text") or (args[0] if args else "")), kwargs


def _buttons(callback):
    markup = callback.message.edit_text.call_args.kwargs.get("reply_markup")
    if markup is None:
        return []
    return [
        (btn.text, btn.callback_data)
        for row in markup.inline_keyboard
        for btn in row
    ]


def _message_answer(message) -> str:
    args, kwargs = message.answer.call_args
    return args[0] if args else kwargs.get("text", "")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace(" ", "T"))


class AdminShiftPanelTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="cult_shift_test_")
        self.conn = await database.init_db(Path(self.tmpdir) / "bot.db")
        await database.create_tables(self.conn)
        self._patch = patch.object(panel, "get_conn", lambda: self.conn)
        self._patch.start()

        self.owner = await repo.create_admin(
            self.conn, tg_user_id=111, display_tag="Owner", role="owner"
        )
        self.admin = await repo.create_admin(
            self.conn, tg_user_id=222, display_tag="Maria", role="admin"
        )
        self.co = await repo.create_admin(
            self.conn, tg_user_id=333, display_tag="Alex", role="co_owner"
        )
        for admin, tag in (
            (self.owner, "Owner"),
            (self.admin, "Maria"),
            (self.co, "Alex"),
        ):
            await repo.set_admin_tag(self.conn, int(admin["id"]), tag)
        await self.conn.commit()

    async def asyncTearDown(self) -> None:
        self._patch.stop()
        await database.close_db()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _make_user(self, tg_id: int, username: str, first_name: str = "User"):
        await repo.ensure_user(self.conn, tg_id, first_name=first_name)
        await self.conn.execute(
            "UPDATE users SET username = ? WHERE tg_user_id = ?", (username, tg_id)
        )
        await self.conn.commit()

    # --- смены ---------------------------------------------------------

    async def test_start_shift_persists_started_at_and_deadline(self) -> None:
        state = FakeState()
        await state.set_state(ShiftFlow.choosing_duration)
        callback = _callback("adm:shift_duration:4", 222)

        await panel.adm_shift_duration(callback, state)

        row = await repo.get_admin_duty_state(self.conn, int(self.admin["id"]))
        self.assertEqual(row["status"], "available")
        self.assertIsNotNone(row["started_at"])
        deadline = _parse(row["available_until"])
        expected = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=4)
        self.assertAlmostEqual(
            (deadline - expected).total_seconds(), 0, delta=5
        )
        self.assertIsNone(state.state, "FSM должна сброситься после смены")
        text = _edited_text(callback)
        self.assertIn("Вы на смене до", text)
        self.assertIn("Ваш тег <b>Maria</b> добавлен в список", text)
        self.assertIn("🟢 НА СМЕНЕ", text)

    async def test_shift_duration_without_fsm_is_ignored(self) -> None:
        state = FakeState()
        callback = _callback("adm:shift_duration:2", 222)

        await panel.adm_shift_duration_stale(callback, state)

        self.assertIsNone(await repo.get_admin_duty_state(self.conn, int(self.admin["id"])))
        callback.answer.assert_awaited()
        text, kwargs = _answer(callback)
        self.assertTrue(kwargs.get("show_alert"))
        self.assertIn("Сеанс истёк", text)

    async def test_end_shift_with_reason_clears_shift(self) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await repo.set_admin_shift(
            self.conn,
            int(self.admin["id"]),
            on_shift=True,
            shift_end_time=now + timedelta(minutes=480),
        )
        state = FakeState()
        await state.set_state(ShiftFlow.choosing_end_reason)
        callback = _callback("adm:shift_reason:rest", 222)

        await panel.adm_shift_reason(callback, state)

        row = await repo.get_admin_duty_state(self.conn, int(self.admin["id"]))
        self.assertEqual(row["status"], "off_duty")
        self.assertIsNone(row["available_until"])
        self.assertIsNone(row["started_at"])
        text = _edited_text(callback)
        self.assertIn("Смена завершена", text)
        self.assertIn("Отдых", text)
        self.assertIsNone(state.state)

    async def test_end_reason_without_fsm_is_ignored(self) -> None:
        state = FakeState()
        callback = _callback("adm:shift_reason:business", 222)

        await panel.adm_shift_reason_stale(callback, state)

        self.assertIsNone(await repo.get_admin_duty_state(self.conn, int(self.admin["id"])))
        text, kwargs = _answer(callback)
        self.assertIn("Сеанс истёк", text)

    async def test_shift_status_text_and_stats(self) -> None:
        off = _callback("adm:shifts", 222)
        await panel.adm_shifts(off)
        self.assertIn("⚪ НЕ НА СМЕНЕ", _edited_text(off))

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await repo.set_admin_shift(
            self.conn,
            int(self.admin["id"]),
            on_shift=True,
            shift_end_time=now + timedelta(minutes=480),
        )
        on = _callback("adm:shifts", 222)
        await panel.adm_shifts(on)
        text = _edited_text(on)
        self.assertIn("🟢 НА СМЕНЕ", text)
        self.assertIn("Осталось:", text)

        stats = _callback("adm:my_stats", 222)
        await panel.adm_my_stats(stats)
        stats_text = _edited_text(stats)
        self.assertIn("Текущая смена", stats_text)
        self.assertIn("Длительность:", stats_text)
        self.assertIn("Осталось:", stats_text)

        await repo.set_admin_shift(self.conn, int(self.admin["id"]), on_shift=False)
        off_stats = _callback("adm:my_stats", 222)
        await panel.adm_my_stats(off_stats)
        self.assertIn("Сейчас смены нет", _edited_text(off_stats))

    async def test_set_admin_shift_syncs_admins_and_duty(self) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await repo.set_admin_shift(
            self.conn,
            int(self.admin["id"]),
            on_shift=True,
            shift_end_time=now + timedelta(minutes=120),
        )
        row = await repo.get_admin_duty_state(self.conn, int(self.admin["id"]))
        self.assertEqual(row["status"], "available")
        self.assertIsNotNone(row["started_at"])
        delta = _parse(row["available_until"]) - now
        self.assertAlmostEqual(delta.total_seconds() / 60, 120, delta=1)

        admin_row = await repo.get_admin_by_id(self.conn, int(self.admin["id"]))
        self.assertEqual(bool(admin_row["is_on_shift"]), True)
        self.assertIsNotNone(admin_row["shift_end_time"])

        await repo.set_admin_shift(self.conn, int(self.admin["id"]), on_shift=False)
        row = await repo.get_admin_duty_state(self.conn, int(self.admin["id"]))
        self.assertEqual(row["status"], "off_duty")
        self.assertIsNone(row["available_until"])
        self.assertIsNone(row["started_at"])
        admin_row = await repo.get_admin_by_id(self.conn, int(self.admin["id"]))
        self.assertEqual(bool(admin_row["is_on_shift"]), False)

    # --- состав команды и права ----------------------------------------

    async def test_team_keyboard_hides_actions_for_co_owner(self) -> None:
        callback = _callback("adm:team", 333)
        await panel.adm_team(callback)
        buttons = _buttons(callback)
        self.assertTrue(any("Maria" in label for label, _ in buttons))
        self.assertNotIn(("➕ Добавить админа", "adm:add_admin"), buttons)
        self.assertNotIn(("❌ Удалить", f"adm:delete_confirm:{self.admin['id']}"), buttons)

    async def test_team_keyboard_shows_actions_for_owner(self) -> None:
        callback = _callback("adm:team", 111)
        await panel.adm_team(callback)
        buttons = _buttons(callback)
        self.assertIn(("➕ Добавить админа", "adm:add_admin"), buttons)
        self.assertIn(
            ("❌ Удалить", f"adm:delete_confirm:{self.admin['id']}"), buttons
        )

    async def test_add_admin_requires_owner(self) -> None:
        state = FakeState()
        callback = _callback("adm:add_admin", 333)

        await panel.adm_add_admin(callback, state)

        text, kwargs = _answer(callback)
        self.assertTrue(kwargs.get("show_alert"))
        self.assertIn("Только владелец", text)
        self.assertIsNone(state.state)

    async def test_add_admin_flow_creates_admin_with_universal_category(self) -> None:
        await self._make_user(5001, "newadmin", "New")
        state = FakeState()

        start = _callback("adm:add_admin", 111)
        await panel.adm_add_admin(start, state)
        self.assertEqual(state.state, AddAdminFlow.waiting_username)

        message = SimpleNamespace(
            from_user=SimpleNamespace(id=111), text="@newadmin", answer=AsyncMock()
        )
        await panel.adm_add_admin_username(message, state)
        self.assertEqual(state.state, AddAdminFlow.choosing_role)
        role_buttons = [
            (btn.text, btn.callback_data)
            for row in message.answer.call_args.kwargs["reply_markup"].inline_keyboard
            for btn in row
        ]
        self.assertIn(("🎓 Стажер", "adm:add_role:trainee"), role_buttons)

        role_cb = _callback("adm:add_role:admin", 111)
        await panel.adm_add_role(role_cb, state)
        self.assertEqual(state.state, AddAdminFlow.confirming)
        self.assertIn("Подтверждение", _edited_text(role_cb))

        confirm = _callback("adm:add_confirm", 111)
        await panel.adm_add_admin_confirm(confirm, state)

        created = await repo.get_admin_by_tg_id(self.conn, 5001)
        self.assertIsNotNone(created)
        self.assertEqual(created["role"], "admin")
        self.assertEqual(int(created["is_trainee"]), 0)
        cursor = await self.conn.execute(
            """
            SELECT COUNT(*)
            FROM admin_categories AS ac
            JOIN categories AS c ON c.id = ac.category_id
            WHERE ac.admin_id = ? AND c.slug = 'universal'
            """,
            (int(created["id"]),),
        )
        self.assertEqual(int((await cursor.fetchone())[0]), 1)

    async def test_add_admin_trainee_flag(self) -> None:
        await self._make_user(5002, "trainee", "Trainee")
        state = FakeState()
        await panel.adm_add_admin(_callback("adm:add_admin", 111), state)
        await panel.adm_add_admin_username(
            SimpleNamespace(
                from_user=SimpleNamespace(id=111), text="trainee", answer=AsyncMock()
            ),
            state,
        )
        await panel.adm_add_role(_callback("adm:add_role:trainee", 111), state)
        await panel.adm_add_admin_confirm(_callback("adm:add_confirm", 111), state)

        created = await repo.get_admin_by_tg_id(self.conn, 5002)
        self.assertIsNotNone(created)
        self.assertEqual(created["role"], "admin")
        self.assertEqual(int(created["is_trainee"]), 1)

    async def test_add_admin_confirm_without_fsm_is_ignored(self) -> None:
        state = FakeState()
        callback = _callback("adm:add_confirm", 111)

        await panel.adm_add_confirm_stale(callback, state)

        text, kwargs = _answer(callback)
        self.assertIn("Сеанс истёк", text)

    async def test_delete_requires_owner(self) -> None:
        state = FakeState()
        callback = _callback(f"adm:delete_confirm:{self.admin['id']}", 333)

        await panel.adm_delete_confirm(callback)

        text, kwargs = _answer(callback)
        self.assertTrue(kwargs.get("show_alert"))
        self.assertIn("Только владелец", text)
        self.assertIsNotNone(await repo.get_admin_by_id(self.conn, int(self.admin["id"])))

    async def test_owner_deletes_admin_after_confirmation(self) -> None:
        confirm = _callback(f"adm:delete_confirm:{self.admin['id']}", 111)
        await panel.adm_delete_confirm(confirm)
        text = _edited_text(confirm)
        self.assertIn("Maria", text)
        self.assertIn("необратимо", text)
        buttons = _buttons(confirm)
        self.assertIn(
            ("✅ Да, удалить", f"adm:delete_execute:{self.admin['id']}"), buttons
        )

        execute = _callback(f"adm:delete_execute:{self.admin['id']}", 111)
        await panel.adm_delete_execute(execute)
        self.assertIsNone(await repo.get_admin_by_id(self.conn, int(self.admin["id"])))
        self.assertIn("Администратор удалён", _edited_text(execute))

    async def test_last_owner_cannot_be_deleted(self) -> None:
        callback = _callback(f"adm:delete_confirm:{self.owner['id']}", 111)

        await panel.adm_delete_confirm(callback)

        text, _ = _answer(callback)
        self.assertIn("последнего владельца", text)
        self.assertIsNotNone(await repo.get_admin_by_id(self.conn, int(self.owner["id"])))

    async def test_who_on_shift_shows_only_explicit_shifts(self) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await repo.set_admin_shift(
            self.conn,
            int(self.admin["id"]),
            on_shift=True,
            shift_end_time=now + timedelta(minutes=240),
        )
        callback = _callback("adm:who_on_shift", 9999)

        await panel.adm_who_on_shift(callback)

        args, kwargs = callback.message.answer.call_args
        text = args[0] if args else kwargs.get("text", "")
        self.assertIn("Maria", text)
        self.assertNotIn("Alex", text)

    # --- миграция --------------------------------------------------------

    async def test_legacy_shift_helpers_sync_admins(self) -> None:
        await repo.start_admin_shift(self.conn, int(self.admin["id"]), 120)
        admin_row = await repo.get_admin_by_id(self.conn, int(self.admin["id"]))
        self.assertEqual(bool(admin_row["is_on_shift"]), True)
        self.assertIsNotNone(admin_row["shift_end_time"])

        await repo.end_admin_shift(self.conn, int(self.admin["id"]))
        admin_row = await repo.get_admin_by_id(self.conn, int(self.admin["id"]))
        self.assertEqual(bool(admin_row["is_on_shift"]), False)
        self.assertIsNone(admin_row["shift_end_time"])

    async def test_get_on_shift_tags_excludes_no_tag_and_expired(self) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await repo.set_admin_tag(self.conn, int(self.admin["id"]), "Maria")
        await repo.set_admin_tag(self.conn, int(self.co["id"]), "Alex")
        await repo.set_admin_shift(
            self.conn,
            int(self.admin["id"]),
            on_shift=True,
            shift_end_time=now + timedelta(minutes=30),
        )
        await repo.set_admin_shift(
            self.conn,
            int(self.co["id"]),
            on_shift=True,
            shift_end_time=now - timedelta(minutes=1),
        )
        # админ без тега тоже в смене — в публичный список не попадает
        no_tag = await repo.create_admin(
            self.conn, tg_user_id=444, display_tag="NoTag", role="admin"
        )
        await repo.set_admin_shift(
            self.conn,
            int(no_tag["id"]),
            on_shift=True,
            shift_end_time=now + timedelta(minutes=60),
        )
        await self.conn.commit()

        tags = await repo.get_on_shift_tags(self.conn)
        self.assertEqual(tags, ["Maria"])

    async def test_set_admin_tag_rejects_duplicate_case_insensitive(self) -> None:
        import aiosqlite

        await repo.set_admin_tag(self.conn, int(self.admin["id"]), "Maria")
        with self.assertRaises(aiosqlite.IntegrityError):
            await repo.set_admin_tag(self.conn, int(self.co["id"]), "maria")
        await self.conn.rollback()

    async def test_tag_validation_and_identity(self) -> None:
        for bad in ("@", "a", "has space", "a<b", "x" * 31):
            self.assertIsNotNone(panel._validate_tag(bad), bad)
        self.assertIsNone(panel._validate_tag("НочнойДозор"))
        self.assertIsNone(
            await panel._tag_identity_error(
                self.conn, self.admin, str(self.admin["tg_user_id"])
            )
        )

    async def _reset_admin_tag(self) -> None:
        await self.conn.execute(
            "UPDATE admins SET admin_tag = NULL WHERE id = ?",
            (int(self.admin["id"]),),
        )
        await self.conn.commit()

    async def test_shift_tag_flow_sets_tag_and_starts_shift(self) -> None:
        await self._reset_admin_tag()
        state = FakeState()

        # кнопка «Моя смена» сама запускает процесс: нет тега — просит тег
        my = _callback("adm:my_shift", 222)
        await panel.adm_my_shift(my, state)
        self.assertEqual(state.state, ShiftFlow.waiting_tag)
        self.assertIn("Ваш тег не установлен", _edited_text(my))

        start = _callback("adm:shift_start", 222)
        await panel.adm_shift_start(start, state)
        self.assertEqual(state.state, ShiftFlow.waiting_tag)
        self.assertIn("Ваш тег не установлен", _edited_text(start))

        tagged = SimpleNamespace(
            from_user=SimpleNamespace(id=222),
            text="НочнойДозор",
            answer=AsyncMock(),
        )
        await panel.adm_shift_waiting_tag(tagged, state)
        self.assertEqual(state.state, ShiftFlow.choosing_duration)
        self.assertIn("Тег сохранён", _message_answer(tagged))

        # «Моя смена» при наличии тега сразу открывает выбор времени
        my_after = _callback("adm:my_shift", 222)
        await panel.adm_my_shift(my_after, state)
        self.assertEqual(state.state, ShiftFlow.choosing_duration)
        self.assertIn("Выберите длительность", _edited_text(my_after))

        duration = _callback("adm:shift_duration:2", 222)
        await panel.adm_shift_duration(duration, state)
        text = _edited_text(duration)
        self.assertIn("Вы на смене до", text)
        self.assertIn("Ваш тег <b>НочнойДозор</b> добавлен в список", text)

        admin_row = await repo.get_admin_by_id(self.conn, int(self.admin["id"]))
        self.assertEqual(admin_row["admin_tag"], "НочнойДозор")
        self.assertEqual(bool(admin_row["is_on_shift"]), True)

        my_shift = _callback("adm:my_shift", 222)
        await panel.adm_my_shift(my_shift, FakeState())
        self.assertIn("НочнойДозор", _edited_text(my_shift))
        self.assertIn("🟢 НА СМЕНЕ", _edited_text(my_shift))

    async def test_shift_tag_validation_and_duplicate(self) -> None:
        await self._reset_admin_tag()
        state = FakeState()

        start = _callback("adm:shift_start", 222)
        await panel.adm_shift_start(start, state)

        bad = SimpleNamespace(
            from_user=SimpleNamespace(id=222), text="a", answer=AsyncMock()
        )
        await panel.adm_shift_waiting_tag(bad, state)
        self.assertEqual(state.state, ShiftFlow.waiting_tag)
        self.assertIn("Тег: только", _message_answer(bad))

        # тег не должен быть тегом другого админа
        await repo.set_admin_tag(self.conn, int(self.co["id"]), "Nova")
        duplicate = SimpleNamespace(
            from_user=SimpleNamespace(id=222), text="Nova", answer=AsyncMock()
        )
        await panel.adm_shift_waiting_tag(duplicate, state)
        self.assertEqual(state.state, ShiftFlow.waiting_tag)
        self.assertIn("уже занят", _message_answer(duplicate))

        # и не должен быть псевдонимом другого админа
        impersonate = SimpleNamespace(
            from_user=SimpleNamespace(id=222), text="Alex", answer=AsyncMock()
        )
        await panel.adm_shift_waiting_tag(impersonate, state)
        self.assertEqual(state.state, ShiftFlow.waiting_tag)
        self.assertIn("другого админа", _message_answer(impersonate))

        good = SimpleNamespace(
            from_user=SimpleNamespace(id=222),
            text="НочнойДозор",
            answer=AsyncMock(),
        )
        await panel.adm_shift_waiting_tag(good, state)
        self.assertEqual(state.state, ShiftFlow.choosing_duration)
        admin_row = await repo.get_admin_by_id(self.conn, int(self.admin["id"]))
        self.assertEqual(admin_row["admin_tag"], "НочнойДозор")

    async def _make_trainee(self, tg_id: int = 555, tag: str = "Trainee"):
        admin = await repo.create_admin(
            self.conn, tg_user_id=tg_id, display_tag=tag, role="admin"
        )
        await self.conn.execute(
            "UPDATE admins SET is_trainee = 1, admin_tag = ? WHERE id = ?",
            (tag, int(admin["id"])),
        )
        await self.conn.commit()
        return admin

    async def test_trainee_cannot_open_administration_panel(self) -> None:
        await self._make_trainee()
        callback = _callback("adm:panel", 555)

        await panel.adm_panel_entry(callback)

        text, kwargs = _answer(callback)
        self.assertIn("Доступ только для владельцев и совладельцев", text)
        self.assertTrue(kwargs.get("show_alert"))

    async def test_co_owner_can_open_administration_panel(self) -> None:
        callback = _callback("adm:panel", 333)  # co_owner в фикстуре

        await panel.adm_panel_entry(callback)

        self.assertIn("Администрация", _edited_text(callback))
        self.assertIn(("🟢 Дежурства", "adm:shifts"), _buttons(callback))

    async def test_trainee_can_use_personal_shift_menu(self) -> None:
        await self._make_trainee()
        callback = _callback("adm:my_shift", 555)
        state = FakeState()

        await panel.adm_my_shift(callback, state)

        text = _edited_text(callback)
        self.assertIn("Выберите длительность", text)
        self.assertEqual(state.state, ShiftFlow.choosing_duration)

    async def test_regular_admin_cannot_open_team_or_stats(self) -> None:
        for data, handler in (("adm:team", panel.adm_team), ("adm:stats", panel.adm_stats)):
            callback = _callback(data, 222)  # обычный админ, не owner
            await handler(callback)
            text, kwargs = _answer(callback)
            self.assertIn("Доступ только для владельцев и совладельцев", text)
            self.assertTrue(kwargs.get("show_alert"))

    async def test_admin_shift_router_registered(self) -> None:
        import main

        dispatcher = main.build_dispatcher()
        names = {getattr(router, "name", None) for router in dispatcher.sub_routers}
        self.assertIn("admin_shift_panel", names)

    async def test_merge_commands_adds_panel(self) -> None:
        from aiogram.types import BotCommand
        from main import _merge_command_lists

        merged = _merge_command_lists(
            [BotCommand(command="start", description="Старт")],
            [BotCommand(command="help", description="Помощь")],
        )
        self.assertEqual(
            {command.command for command in merged}, {"start", "help", "panel"}
        )
        self.assertEqual(len(merged), 3)

        deduped = _merge_command_lists(
            [BotCommand(command="panel", description="Уже есть")],
            [BotCommand(command="panel", description="Приватный")],
        )
        self.assertEqual(len(deduped), 1)

    async def test_panel_keyboards_include_shift_button(self) -> None:
        from admin_keyboards import (
            administration_panel_keyboard,
            admin_panel_keyboard,
        )
        from owner_handlers import owner_panel_keyboard

        for keyboard in (
            admin_panel_keyboard(),
            administration_panel_keyboard(),
            owner_panel_keyboard(),
        ):
            pairs = [
                (button.text, button.callback_data)
                for row in keyboard.inline_keyboard
                for button in row
            ]
            self.assertIn(("⏱️ Моя смена", "adm:my_shift"), pairs)

        admin_pairs = [
            (button.text, button.callback_data)
            for row in admin_panel_keyboard().inline_keyboard
            for button in row
        ]
        self.assertIn(("📊 Статистика", "ap:stats"), admin_pairs)

    async def test_stats_period_keyboard_has_no_metric_selection(self) -> None:
        from admin_keyboards import stats_period_keyboard

        keyboard = stats_period_keyboard(None, period="week")
        pairs = [
            (button.text, button.callback_data)
            for row in keyboard.inline_keyboard
            for button in row
        ]
        self.assertIn(("✓ Неделя", "ap:stats:week"), pairs)
        self.assertIn(("⬅️ В панель", "adm:panel"), pairs)
        self.assertFalse(any("actions_count" in str(data) for _, data in pairs))

    async def test_admin_stats_callback_shows_metrics_and_norm(self) -> None:
        import admin_handlers

        callback = _callback("ap:stats:week", 222)
        state = FakeState()
        with patch.object(admin_handlers, "get_conn", lambda: self.conn), patch.object(
            admin_handlers.repo,
            "try_mark_callback_processed",
            new=AsyncMock(return_value=True),
        ):
            await admin_handlers.admin_panel_callback(callback, state, bot=None)  # type: ignore[arg-type]
        text = _edited_text(callback)
        self.assertIn("📊 Статистика", text)
        self.assertIn("📨 Сообщений", text)
        self.assertIn("Взято тикетов", text)
        self.assertIn("Закрыто тикетов", text)
        self.assertIn("Норма:", text)
        self.assertIn("Среднее время первого ответа", text)
        self.assertIn("Рейтинг отзывов", text)


    async def test_sync_panel_command_adds_panel(self) -> None:
        from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeDefault
        from main import _sync_panel_command

        class _FakeBot:
            def __init__(self) -> None:
                self.default = [BotCommand(command="start", description="Старт")]
                self.private = [BotCommand(command="help", description="Помощь")]
                self.saved: list[tuple[str, list[BotCommand]]] = []

            async def get_my_commands(self, scope=None):
                if isinstance(scope, BotCommandScopeAllPrivateChats):
                    return self.private
                return self.default

            async def set_my_commands(self, commands, scope=None):
                self.saved.append((type(scope).__name__, list(commands)))
                if isinstance(scope, BotCommandScopeAllPrivateChats):
                    self.private = list(commands)
                else:
                    self.default = list(commands)

        bot = _FakeBot()
        await _sync_panel_command(bot)  # type: ignore[arg-type]

        self.assertTrue(bot.saved)
        for scope_name, commands in bot.saved:
            self.assertIn("panel", {command.command for command in commands})
            self.assertIn("start", {command.command for command in commands})

    async def test_shift_cancel_returns_to_menu(self) -> None:
        await self._reset_admin_tag()
        state = FakeState()
        await state.set_state(ShiftFlow.waiting_tag)
        callback = _callback("adm:shift_cancel", 222)

        await panel.adm_shift_cancel(callback, state)

        self.assertIsNone(state.state)
        text = _edited_text(callback)
        self.assertIn("Дежурство", text)
        self.assertNotIn("Ваш тег не установлен", text)

    async def test_expired_shift_auto_closes(self) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await repo.set_admin_shift(
            self.conn,
            int(self.admin["id"]),
            on_shift=True,
            shift_end_time=now - timedelta(minutes=1),
        )
        callback = _callback("adm:shifts", 222)

        await panel.adm_shifts(callback)

        text = _edited_text(callback)
        self.assertIn("⚪ НЕ НА СМЕНЕ", text)
        admin_row = await repo.get_admin_by_id(self.conn, int(self.admin["id"]))
        self.assertEqual(bool(admin_row["is_on_shift"]), False)
        self.assertIsNone(admin_row["shift_end_time"])

    async def test_migrate_admin_tags_adds_columns_and_unique_index(self) -> None:
        import aiosqlite

        path = Path(self.tmpdir) / "old_tags.db"
        conn = await aiosqlite.connect(path)
        conn.row_factory = aiosqlite.Row
        try:
            await conn.execute(
                "CREATE TABLE admins (id INTEGER PRIMARY KEY, tg_user_id INTEGER UNIQUE, "
                "display_tag TEXT NOT NULL, role TEXT NOT NULL)"
            )
            await conn.execute(
                "INSERT INTO admins (tg_user_id, display_tag, role) VALUES (1, 'One', 'owner')"
            )
            await conn.commit()

            await database._migrate_admin_tags(conn)  # noqa: SLF001

            cursor = await conn.execute("PRAGMA table_info(admins)")
            columns = {row[1] for row in await cursor.fetchall()}
            self.assertIn("admin_tag", columns)
            self.assertIn("is_on_shift", columns)
            self.assertIn("shift_end_time", columns)

            await conn.execute("UPDATE admins SET admin_tag = 'Test' WHERE id = 1")
            with self.assertRaises(aiosqlite.IntegrityError):
                await conn.execute(
                    "INSERT INTO admins (tg_user_id, display_tag, role, admin_tag) "
                    "VALUES (2, 'Two', 'admin', 'test')"
                )
            await conn.rollback()
        finally:
            await conn.close()

    async def test_migrate_duty_states_adds_started_at(self) -> None:
        import aiosqlite

        path = Path(self.tmpdir) / "old.db"
        conn = await aiosqlite.connect(path)
        conn.row_factory = aiosqlite.Row
        try:
            await conn.execute(
                "CREATE TABLE admins (id INTEGER PRIMARY KEY, tg_user_id INTEGER UNIQUE, "
                "display_tag TEXT NOT NULL, role TEXT NOT NULL)"
            )
            await conn.execute(
                "CREATE TABLE admin_duty_states ("
                "admin_id INTEGER PRIMARY KEY, "
                "status TEXT NOT NULL DEFAULT 'available', "
                "available_until DATETIME, "
                "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
            )
            await database._migrate_duty_states(conn)  # noqa: SLF001
            cursor = await conn.execute("PRAGMA table_info(admin_duty_states)")
            columns = {row[1] for row in await cursor.fetchall()}
            self.assertIn("started_at", columns)
        finally:
            await conn.close()


if __name__ == "__main__":
    unittest.main()