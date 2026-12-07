"""RP-действия и отношения между администраторами (текстовые команды без слэша)."""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Bot, F, Router
from aiogram.filters.base import Filter as BaseFilter
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import repositories as repo
from database import get_conn
from middleware import IsAdminCommandAllowed
from models import format_display_tag
from rp_actions import ACTION_BY_ALIAS, ACTIONS, CATEGORIES, RPAction, normalize_action_text
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="rp")

RP_ACTIONS_PER_MINUTE = 5
BOND_REQUESTS_PER_10_MINUTES = 3

RELATION_COMMANDS: dict[str, str] = {
    "создать связь": "create_bond",
    "принять связь": "accept_bond",
    "отклонить связь": "decline_bond",
    "разорвать связь": "break_bond",
    "расстаться": "break_bond",
    "мои связи": "my_bonds",
    "статус связи": "bond_status",
    "история связи": "bond_history",
    "сделать связь основной": "main_bond",
    "топ пар": "top_couples",
    "статистика связей": "bond_stats",
    "случайная пара": "random_couple",
    "рейтинг по длительности": "rating_duration",
    "магазин подарков": "gift_shop",
}

ACTION_BY_SLUG: dict[str, RPAction] = {action.slug: action for action in ACTIONS}


def _normalized(text: Any) -> str:
    return normalize_action_text(str(text or ""))


class RPHelpFilter(BaseFilter):
    """Матчит только «/рп» и «/рп помощь» (кириллическая команда вводится текстом)."""

    async def __call__(self, message: Message) -> bool:
        cleaned = (getattr(message, "text", None) or "").strip().casefold()
        return cleaned == "/рп" or cleaned.startswith("/рп ")


class RPKnownFilter(BaseFilter):
    """Матчит известные RP-действия и команды отношений (без проверки роли)."""

    async def __call__(self, message: Message) -> bool:
        normalized = _normalized(getattr(message, "text", None))
        return normalized in ACTION_BY_ALIAS or normalized in RELATION_COMMANDS


class RPUnknownFilter(BaseFilter):
    """Матчит короткое неизвестное действие админа в ответе другому админу."""

    async def __call__(self, message: Message) -> bool:
        normalized = _normalized(getattr(message, "text", None))
        if not normalized or normalized.startswith("/") or len(normalized.split()) > 4:
            return False
        if normalized in ACTION_BY_ALIAS or normalized in RELATION_COMMANDS:
            return False
        reply = getattr(message, "reply_to_message", None)
        author = getattr(message, "from_user", None)
        reply_author = getattr(reply, "from_user", None) if reply is not None else None
        if author is None or reply_author is None or author.id == reply_author.id:
            return False
        try:
            conn = get_conn()
        except RuntimeError:
            return False
        actor = await repo.get_admin_by_tg_id(conn, author.id)
        if actor is None or not _field(actor, "is_active", 1):
            return False
        target = await repo.get_admin_by_tg_id(conn, reply_author.id)
        if target is None or _field(target, "id") == _field(actor, "id"):
            return False
        # Не перехватывать обычные ответы в тикетах: если reply ведёт в тикет — это не RP.
        chat_type = str(getattr(message.chat, "type", "")).casefold()
        if "group" in chat_type or "supergroup" in chat_type:
            mapped = await repo.get_ticket_id_by_group_message(
                conn,
                group_chat_id=message.chat.id,
                group_message_id=reply.message_id,
            )
            if mapped is not None:
                return False
        return True


async def _active_admin(conn: Any, tg_user_id: int) -> Any | None:
    admin = await repo.get_admin_by_tg_id(conn, tg_user_id)
    if admin is None or not _field(admin, "is_active", 1):
        return None
    return admin


def _label(admin: Any) -> str:
    return format_display_tag(_field(admin, "display_tag"))


def _format_action(entry: RPAction, actor: Any, target: Any) -> str:
    rendered = entry.template.replace("{target}", _label(target)).replace("{actor}", _label(actor))
    return f"{entry.emoji} {_label(actor)} {rendered}"


def _actions_list_text() -> str:
    lines = ["◼ RP-действия"]
    for category in CATEGORIES:
        names = [action.aliases[0] for action in ACTIONS if action.category == category]
        lines.append(f"\n{category}:")
        lines.append(", ".join(names))
    return "\n".join(lines)[:4000]


def _rp_help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📋 Показать список действий", callback_data="rp:list_actions")],
            [InlineKeyboardButton(text="💞 Мои связи", callback_data="rp:my_bonds")],
            [InlineKeyboardButton(text="📊 Статистика", callback_data="rp:bond_stats")],
        ]
    )


def _bond_request_keyboard(bond_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Принять", callback_data=f"rp:bond_accept:{bond_id}"),
                InlineKeyboardButton(text="Отклонить", callback_data=f"rp:bond_decline:{bond_id}"),
            ]
        ]
    )


def _consent_keyboard(rp_action_id: int, actor_id: int, target_id: int, slug: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Принять",
                    callback_data=f"rp:accept_action:{rp_action_id}:{actor_id}:{target_id}:{slug}",
                ),
                InlineKeyboardButton(
                    text="Отклонить",
                    callback_data=f"rp:decline_action:{rp_action_id}:{actor_id}:{target_id}:{slug}",
                ),
            ]
        ]
    )


async def _bonds_text(conn: Any, admin: Any) -> str:
    bonds = await repo.list_bonds_for_admin(conn, _field(admin, "id"))
    if not bonds:
        return "У вас пока нет связей. Ответить на сообщение администратора и написать «создать связь»."
    lines = ["💞 Мои связи:"]
    status_labels = {"pending": "🕓 заявка ожидает ответа", "active": "💚 активна", "ended": "💔 завершена"}
    for bond in bonds:
        partner_id = _field(bond, "user_b") if _field(bond, "user_a") == _field(admin, "id") else _field(bond, "user_a")
        partner = await repo.get_admin_by_id(conn, int(partner_id))
        partner_label = _label(partner) if partner is not None else "участника"
        main_mark = " ★ основная" if _field(bond, "is_main") else ""
        lines.append(
            f"• {partner_label} — {status_labels.get(str(_field(bond, 'status')), _field(bond, 'status'))}{main_mark} с {_field(bond, 'created_at') or '—'}"
        )
    return "\n".join(lines)


async def _pair_bond(conn: Any, actor: Any, target: Any) -> Any | None:
    return await repo.get_bond_between(conn, _field(actor, "id"), _field(target, "id"))


async def _main_or_active_bond(conn: Any, admin: Any) -> Any | None:
    bonds = await repo.list_bonds_for_admin(conn, _field(admin, "id"), status="active")
    for bond in bonds:
        if _field(bond, "is_main"):
            return bond
    return bonds[0] if bonds else None


async def _bond_partner(conn: Any, bond: Any, admin: Any) -> Any | None:
    partner_id = _field(bond, "user_b") if _field(bond, "user_a") == _field(admin, "id") else _field(bond, "user_a")
    return await repo.get_admin_by_id(conn, int(partner_id))


async def _edit_bond_request(bot: Bot, bond: Any, text: str) -> None:
    chat_id = _field(bond, "request_chat_id")
    message_id = _field(bond, "request_message_id")
    if chat_id is None or message_id is None:
        return
    try:
        await bot.edit_message_text(text=text, chat_id=int(chat_id), message_id=int(message_id), reply_markup=None)
    except Exception:
        logger.debug("Не удалось обновить карточку заявки на связь %s", _field(bond, "id"), exc_info=True)


async def _perform_action(
    bot: Bot,
    conn: Any,
    *,
    actor: Any,
    target: Any,
    entry: RPAction,
    chat_id: int,
) -> bool:
    """Отправляет готовое действие и записывает его (с событием связи, если она есть)."""
    sent = await bot.send_message(chat_id=chat_id, text=_format_action(entry, actor, target))
    bond = await repo.get_active_bond_between(conn, _field(actor, "id"), _field(target, "id"))
    await repo.create_rp_action(
        conn,
        actor_id=int(_field(actor, "id")),
        target_id=int(_field(target, "id")),
        action=entry.slug,
        chat_id=chat_id,
        tg_message_id=int(sent.message_id),
        bond_id=int(_field(bond, "id")) if bond is not None else None,
        status="done",
    )
    if bond is not None:
        await repo.add_bond_event(conn, int(_field(bond, "id")), int(_field(actor, "id")), entry.slug)
    return True


async def _handle_relation(message: Message, bot: Bot, conn: Any, actor: Any, kind: str) -> None:
    reply = getattr(message, "reply_to_message", None)
    reply_author = getattr(reply, "from_user", None) if reply is not None else None
    target = (
        await repo.get_admin_by_tg_id(conn, reply_author.id)
        if reply_author is not None
        else None
    )

    if kind == "create_bond":
        if target is None:
            await message.answer("Кого ты хочешь выбрать? Ответь на сообщение нужного участника.")
            return
        if _field(target, "id") == _field(actor, "id"):
            await message.answer("Ты не можешь выполнить действие над самим собой.")
            return
        existing = await repo.get_bond_between(conn, _field(actor, "id"), _field(target, "id"))
        if existing is not None:
            await message.answer("Между вами уже есть заявка или активная связь.")
            return
        if await repo.count_recent_bond_requests(conn, _field(actor, "id")) >= 3:
            await message.answer("Слишком много заявок на связь. Подождите немного.")
            return
        bond = await repo.create_bond(conn, _field(actor, "id"), _field(target, "id"))
        await repo.add_bond_event(conn, _field(bond, "id"), _field(actor, "id"), "requested")
        sent = await bot.send_message(
            chat_id=message.chat.id,
            text=f"💌 {_label(actor)} хочет создать связь с {_label(target)}.",
            reply_markup=_bond_request_keyboard(int(_field(bond, "id"))),
        )
        await repo.set_bond_request_message(conn, _field(bond, "id"), message.chat.id, int(sent.message_id))
        return

    if kind in {"accept_bond", "decline_bond"}:
        pending = [
            bond
            for bond in await repo.list_bonds_for_admin(conn, _field(actor, "id"), status="pending")
            if _field(bond, "user_b") == _field(actor, "id")
        ]
        if not pending:
            await message.answer("Нет ожидающей заявки на связь.")
            return
        bond = pending[0]
        if kind == "accept_bond":
            accepted = await repo.accept_bond(conn, _field(bond, "id"), _field(actor, "id"))
            if accepted is None:
                await message.answer("Заявка уже обработана.")
                return
            await repo.add_bond_event(conn, _field(bond, "id"), _field(actor, "id"), "accepted")
            await _edit_bond_request(bot, bond, f"💚 Связь создана: {_label(actor)}")
            await message.answer("Связь создана!")
        else:
            await repo.decline_bond(conn, _field(bond, "id"), _field(actor, "id"))
            await repo.add_bond_event(conn, _field(bond, "id"), _field(actor, "id"), "declined")
            await _edit_bond_request(bot, bond, f"❌ {_label(actor)} отклонил заявку.")
            await message.answer("Заявка отклонена.")
        return

    if kind == "my_bonds":
        await message.answer(await _bonds_text(conn, actor))
        return

    if kind == "bond_stats":
        stats = await repo.bond_stats(conn)
        await message.answer(
            "📊 Статистика связей:\n"
            f"Всего: {stats['total']}\n"
            f"Активных: {stats['active']}\n"
            f"Заявок ожидает: {stats['pending']}\n"
            f"Завершённых: {stats['ended']}"
        )
        return

    if kind in {"top_couples", "rating_duration"}:
        rows = await repo.top_bonds(conn, limit=10)
        if not rows:
            await message.answer("Активных пар пока нет.")
            return
        title = "💞 Топ пар по длительности:" if kind == "top_couples" else "⏳ Рейтинг по длительности:"
        lines = [title]
        for index, row in enumerate(rows, start=1):
            lines.append(
                f"{index}. {format_display_tag(row['tag_a'])} + {format_display_tag(row['tag_b'])} — {_field(row, 'days', 0)} дн."
            )
        await message.answer("\n".join(lines))
        return

    if kind == "random_couple":
        row = await repo.random_active_bond(conn)
        if row is None:
            await message.answer("Активных пар пока нет.")
            return
        await message.answer(
            f"🎲 Случайная пара: {format_display_tag(row['tag_a'])} + {format_display_tag(row['tag_b'])} • {_field(row, 'days', 0)} дн."
        )
        return

    if kind == "gift_shop":
        gifts = [action for action in ACTIONS if action.category == "Подарки и забота"]
        lines = ["🎁 Магазин подарков:", "Ответьте на сообщение администратора и напишите название подарка:"]
        lines.extend(f"• {action.aliases[0]} — {action.emoji}" for action in gifts)
        await message.answer("\n".join(lines)[:4000], reply_markup=_rp_help_keyboard())
        return

    # Команды, требующие пару: reply-цель или основная/активная связь текущего админа.
    bond = None
    partner = None
    if target is not None:
        bond = await repo.get_bond_between(conn, _field(actor, "id"), _field(target, "id"))
        partner = target
    else:
        bond = await _main_or_active_bond(conn, actor)
        partner = await _bond_partner(conn, bond, actor) if bond is not None else None

    if kind == "bond_status":
        if bond is None:
            await message.answer("У вас нет связи с этим участником.")
        else:
            status_labels = {"pending": "🕓 заявка ожидает ответа", "active": "💚 активна", "ended": "💔 завершена"}
            await message.answer(
                f"Статус связи с {_label(partner)}: {status_labels.get(str(_field(bond, 'status')), _field(bond, 'status'))} с {_field(bond, 'created_at') or '—'}"
            )
        return

    if kind == "bond_history":
        if bond is None:
            await message.answer("Истории связи нет.")
            return
        events = await repo.list_bond_events(conn, _field(bond, "id"))
        if not events:
            await message.answer("История связи пуста.")
            return
        lines = [f"📜 История связи с {_label(partner)}:"]
        for event in events:
            event_admin = await repo.get_admin_by_id(conn, int(_field(event, "actor_id")))
            actor_label = _label(event_admin) if event_admin is not None else "Участник"
            lines.append(f"• {_field(event, 'created_at')} — {actor_label}: {_field(event, 'event')}")
        await message.answer("\n".join(lines)[:4000])
        return

    if kind == "main_bond":
        if bond is None or str(_field(bond, "status")) != "active":
            await message.answer("Активной связи для выбора основной нет.")
            return
        result = await repo.set_main_bond(conn, _field(bond, "id"), _field(actor, "id"))
        if result is None:
            await message.answer("Не удалось сделать связь основной.")
            return
        await repo.add_bond_event(conn, _field(bond, "id"), _field(actor, "id"), "main_changed")
        await message.answer(f"★ Основная связь: {_label(partner)}")
        return

    if kind == "break_bond":
        if bond is None or str(_field(bond, "status")) != "active":
            await message.answer("Активной связи нет.")
            return
        await repo.end_bond(conn, _field(bond, "id"))
        await repo.add_bond_event(conn, _field(bond, "id"), _field(actor, "id"), "ended")
        await message.answer("Связь разорвана.")
        return


@router.message(RPHelpFilter(), IsAdminCommandAllowed())
async def rp_help_handler(message: Message) -> None:
    """/рп и /рп помощь — список и подсказка по RP-модулю (только админам)."""
    cleaned = (message.text or "").strip().casefold()
    if cleaned.startswith("/рп помощь"):
        text = (
            "◼ RP-действия и отношения\n\n"
            "Как пользоваться:\n"
            "1) Ответьте на сообщение другого администратора.\n"
            "2) Напишите русское действие без слэша, например: обнять, подарить цветок, позвать в приключение.\n"
            "3) Для действий с согласием второй участник нажимает «Принять».\n\n"
            "Связь: в ответе напишите «создать связь». Дальше: «мои связи», «статус связи», «разорвать связь»."
        )
    else:
        text = _actions_list_text()
    await message.answer(text[:4000], reply_markup=_rp_help_keyboard())


@router.message(RPKnownFilter())
async def rp_text_handler(message: Message, bot: Bot) -> None:
    """Известные RP-действия и команды отношений; обычным пользователям — отказ текстом."""
    if message.from_user is None:
        return
    try:
        conn = get_conn()
    except RuntimeError:
        return
    actor = await _active_admin(conn, message.from_user.id)
    if actor is None:
        await message.answer("Эта функция доступна только администраторам.")
        return

    # Обновляем профиль пользователя в БД, если Telegram отдал username/language.
    try:
        await repo.update_user_profile(
            conn,
            message.from_user.id,
            username=getattr(message.from_user, "username", None),
            language=getattr(message.from_user, "language_code", None),
        )
    except Exception:
        logger.debug("Не удалось обновить профиль пользователя %s", message.from_user.id, exc_info=True)

    normalized = _normalized(message.text)
    relation_kind = RELATION_COMMANDS.get(normalized)
    if relation_kind is not None:
        await _handle_relation(message, bot, conn, actor, relation_kind)
        return

    entry = ACTION_BY_ALIAS.get(normalized)
    if entry is None:
        return

    reply = getattr(message, "reply_to_message", None)
    reply_author = getattr(reply, "from_user", None) if reply is not None else None
    if reply_author is None:
        await message.answer("Кого ты хочешь выбрать? Ответь на сообщение нужного участника.")
        return
    target = await repo.get_admin_by_tg_id(conn, reply_author.id)
    if target is None or not _field(target, "is_active", 1):
        await message.answer("Действие можно выполнить только над другим администратором.")
        return
    if _field(target, "id") == _field(actor, "id"):
        await message.answer("Ты не можеешь выполнить действие над самим собой.")
        return
    if await repo.count_recent_rp_actions(conn, _field(actor, "id")) >= RP_ACTIONS_PER_MINUTE:
        await message.answer("Слишком много действий. Подождите немного.")
        return

    if entry.requires_consent:
        bond = await repo.get_active_bond_between(conn, _field(actor, "id"), _field(target, "id"))
        rp_row = await repo.create_rp_action(
            conn,
            actor_id=int(_field(actor, "id")),
            target_id=int(_field(target, "id")),
            action=entry.slug,
            chat_id=int(message.chat.id),
            bond_id=int(_field(bond, "id")) if bond is not None else None,
            status="pending",
        )
        text = (
            f"{entry.emoji} {_label(actor)} предлагает действие: "
            f"{entry.template.replace('{target}', _label(target))}\n\nПринять действие?"
        )
        sent = await bot.send_message(
            chat_id=message.chat.id,
            text=text,
            reply_markup=_consent_keyboard(
                int(_field(rp_row, "id")),
                int(_field(actor, "id")),
                int(_field(target, "id")),
                entry.slug,
            ),
        )
        await repo.update_rp_action_status(conn, _field(rp_row, "id"), "pending", tg_message_id=int(sent.message_id))
        return

    await _perform_action(bot, conn, actor=actor, target=target, entry=entry, chat_id=int(message.chat.id))


@router.message(RPUnknownFilter())
async def rp_unknown_handler(message: Message) -> None:
    """Неизвестное короткое действие админа в ответе другому админу."""
    await message.answer("Не знаю такого действия. Напиши /рп, чтобы увидеть список.")


def _part_int(parts: list[str], index: int) -> int | None:
    if index >= len(parts):
        return None
    try:
        return int(parts[index])
    except ValueError:
        return None


async def _rp_answer(callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        logger.debug("Не удалось подтвердить RP-callback %s", callback.id, exc_info=True)


async def _edit_rp_callback(callback: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
    if callback.message is not None and hasattr(callback.message, "edit_text"):
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except Exception:
            logger.debug("Не удалось отредактировать RP-сообщение", exc_info=True)


@router.callback_query(F.data.startswith("rp:"), IsAdminCommandAllowed())
async def rp_callback(callback: CallbackQuery, bot: Bot) -> None:
    """Inline-кнопки RP: список, мои связи, статистика, consent и заявки на связь."""
    if callback.from_user is None or callback.data is None:
        return
    try:
        conn = get_conn()
    except RuntimeError:
        await _rp_answer(callback, "⛔ Access denied", show_alert=True)
        return
    clicker = await _active_admin(conn, callback.from_user.id)
    if clicker is None:
        return

    parts = callback.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "list_actions":
        await _edit_rp_callback(callback, _actions_list_text(), _rp_help_keyboard())
        await _rp_answer(callback)
        return
    if action == "my_bonds":
        await _edit_rp_callback(callback, await _bonds_text(conn, clicker), _rp_help_keyboard())
        await _rp_answer(callback)
        return
    if action == "bond_stats":
        stats = await repo.bond_stats(conn)
        text = (
            "📊 Статистика связей:\n"
            f"Всего: {stats['total']}\n"
            f"Активных: {stats['active']}\n"
            f"Заявок ожидает: {stats['pending']}\n"
            f"Завершённых: {stats['ended']}"
        )
        await _edit_rp_callback(callback, text, _rp_help_keyboard())
        await _rp_answer(callback)
        return

    if action in {"bond_accept", "bond_decline"}:
        bond_id = _part_int(parts, 2)
        bond = await repo.get_bond_by_id(conn, bond_id) if bond_id is not None else None
        if bond is None:
            await _rp_answer(callback, "Заявка не найдена.", show_alert=True)
            return
        if _field(bond, "user_b") != _field(clicker, "id"):
            await _rp_answer(callback, "Этот запрос адресован другому участнику.", show_alert=True)
            return
        if not await repo.try_mark_summons_callback(
            conn, callback.id, action=action, admin_id=int(_field(clicker, "id"))
        ):
            await _rp_answer(callback, "Действие уже обработано.")
            return
        if str(_field(bond, "status")) != "pending":
            await _rp_answer(callback, "Заявка уже обработана.")
            return
        initiator = await repo.get_admin_by_id(conn, int(_field(bond, "user_a")))
        if action == "bond_accept":
            accepted = await repo.accept_bond(conn, bond_id, int(_field(clicker, "id")))
            if accepted is None:
                await _rp_answer(callback, "Заявка уже обработана.", show_alert=True)
                return
            await repo.add_bond_event(conn, bond_id, int(_field(clicker, "id")), "accepted")
            await _edit_rp_callback(callback, f"💚 Связь создана: {_label(clicker)} + {_label(initiator) if initiator else ''}")
            await _rp_answer(callback, "Связь создана!")
        else:
            await repo.decline_bond(conn, bond_id, int(_field(clicker, "id")))
            await repo.add_bond_event(conn, bond_id, int(_field(clicker, "id")), "declined")
            await _edit_rp_callback(callback, "❌ Пользователь отклонил заявку.")
            await _rp_answer(callback, "Заявка отклонена.")
        return

    if action in {"accept_action", "decline_action"}:
        rp_action_id = _part_int(parts, 2)
        actor_id = _part_int(parts, 3)
        target_id = _part_int(parts, 4)
        slug = parts[5] if len(parts) > 5 else ""
        entry = next((item for item in ACTIONS if item.slug == slug), None)
        if rp_action_id is None or actor_id is None or target_id is None or entry is None:
            await _rp_answer(callback, "Некорректные данные действия.", show_alert=True)
            return
        if _field(clicker, "id") != target_id:
            await _rp_answer(callback, "Это действие адресовано другому участнику.", show_alert=True)
            return
        if not await repo.try_mark_summons_callback(
            conn, callback.id, action=action, admin_id=target_id
        ):
            await _rp_answer(callback, "Действие уже обработано.")
            return
        rp_row = await repo.get_rp_action_by_id(conn, rp_action_id)
        if rp_row is None or str(_field(rp_row, "status")) != "pending":
            await _rp_answer(callback, "Действие уже обработано.")
            return
        actor = await repo.get_admin_by_id(conn, actor_id)
        if actor is None:
            await _rp_answer(callback, "Участник не найден.", show_alert=True)
            return
        if action == "decline_action":
            await repo.update_rp_action_status(conn, rp_action_id, "declined")
            await _edit_rp_callback(
                callback,
                f"❌ {_label(clicker)} отклонил действие {_label(actor)}.",
            )
            await _rp_answer(callback, "Действие отклонено.")
            return
        if await repo.count_recent_rp_actions(conn, actor_id) >= RP_ACTIONS_PER_MINUTE:
            await _rp_answer(callback, "Слишком много действий. Подождите немного.", show_alert=True)
            return
        performed_text = _format_action(entry, actor, clicker)
        await repo.update_rp_action_status(
            conn,
            rp_action_id,
            "done",
            tg_message_id=int(getattr(callback.message, "message_id", 0) or 0) or None,
        )
        bond = await repo.get_active_bond_between(conn, actor_id, target_id)
        if bond is not None:
            await repo.add_bond_event(conn, int(_field(bond, "id")), actor_id, entry.slug)
        await _edit_rp_callback(callback, performed_text)
        await _rp_answer(callback, "Действие выполнено!")
        return

    await _rp_answer(callback, "Неизвестное действие.", show_alert=True)
