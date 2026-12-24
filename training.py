"""Режим обучения (Training Mode).

Стажёр (admins.is_trainee = 1) не может напрямую отправить ответ пользователю:
его сообщение в группе тикетов уходит на проверку owner/co_owner.
После одобрения бот отправляет ответ пользователю с подписью стажёра и
увеличивает approved_count. Все действия пишутся в logs/training.log.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import repositories as repo
from content import MessageContent, extract_message_content, send_content
from config import BASE_DIR, settings
from database import get_conn
from models import format_display_tag
from utils import _field

LOG_DIR = Path(BASE_DIR) / "logs"
LOG_FILE = LOG_DIR / "training.log"

logger = logging.getLogger("training")
_logger_configured = False


def _configure_logger() -> logging.Logger:
    """Добавляет файловый обработчик logs/training.log (один раз)."""
    global _logger_configured
    if _logger_configured:
        return logger
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        )
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    except OSError:
        logger.warning("Не удалось открыть logs/training.log; логи только в консоль")
    _logger_configured = True
    return logger


@dataclass(frozen=True)
class AdminTrainingStatus:
    tg_user_id: int
    is_trainee: bool
    approved_count: int


class TrainingRegistry:
    """Список админов и их статусов в памяти (загружается при старте и обновляется /train, /grad)."""

    def __init__(self) -> None:
        self._statuses: dict[int, AdminTrainingStatus] = {}
        self._loaded = False
        self._lock = asyncio.Lock()

    async def _load_locked(self) -> None:
        conn = get_conn()
        rows = await repo.list_admin_training_status(conn)
        self._statuses = {
            int(row["tg_user_id"]): AdminTrainingStatus(
                tg_user_id=int(row["tg_user_id"]),
                is_trainee=bool(row["is_trainee"]),
                approved_count=int(row["approved_count"] or 0),
            )
            for row in rows
        }
        self._loaded = True
        _configure_logger().info(
            "TRAINING registry loaded: admins=%s trainees=%s",
            len(self._statuses),
            sum(1 for status in self._statuses.values() if status.is_trainee),
        )

    async def load_all(self) -> int:
        """Полная перезагрузка статусов из БД (вызывается при старте бота)."""
        async with self._lock:
            await self._load_locked()
            return len(self._statuses)

    async def _get_locked(self, tg_user_id: int) -> AdminTrainingStatus | None:
        async with self._lock:
            if not self._loaded:
                await self._load_locked()
            return self._statuses.get(int(tg_user_id))

    async def is_trainee(self, tg_user_id: int) -> bool:
        status = await self._get_locked(tg_user_id)
        return bool(status and status.is_trainee)

    async def get(self, tg_user_id: int) -> AdminTrainingStatus | None:
        return await self._get_locked(tg_user_id)

    async def set_trainee(
        self,
        tg_user_id: int,
        *,
        is_trainee: bool,
        approved_count: int | None = None,
    ) -> AdminTrainingStatus | None:
        """Пишет в БД и сразу обновляет память."""
        async with self._lock:
            conn = get_conn()
            row = await repo.set_admin_training(
                conn,
                tg_user_id=int(tg_user_id),
                is_trainee=is_trainee,
                approved_count=approved_count,
            )
            if row is None:
                return None
            status = AdminTrainingStatus(
                tg_user_id=int(tg_user_id),
                is_trainee=bool(row["is_trainee"]),
                approved_count=int(row["approved_count"] or 0),
            )
            self._statuses[int(tg_user_id)] = status
            return status

    async def bump_approved(self, tg_user_id: int) -> AdminTrainingStatus | None:
        """Инкрементирует approved_count в БД и памяти."""
        async with self._lock:
            conn = get_conn()
            row = await repo.bump_admin_approved_count(conn, int(tg_user_id))
            if row is None:
                return None
            status = AdminTrainingStatus(
                tg_user_id=int(tg_user_id),
                is_trainee=bool(row["is_trainee"]),
                approved_count=int(row["approved_count"] or 0),
            )
            self._statuses[int(tg_user_id)] = status
            return status


registry = TrainingRegistry()


@dataclass
class PendingDraft:
    token: str
    trainee_tg_id: int
    trainee_admin_id: int
    trainee_tag: str
    trainee_username: str | None
    ticket_id: int
    content: MessageContent
    group_chat_id: int
    group_message_id: int
    notifications: dict[int, int] = field(default_factory=dict)
    group_marker_message_id: int | None = None
    status: str = "pending"
    created_at: float = field(default_factory=time.time)


class DraftStore:
    """В памяти: черновики, которые ждут одобрения. Процесс перезапуска сбрасывает ожидающие."""

    def __init__(self) -> None:
        self._drafts: dict[str, PendingDraft] = {}
        self._lock = asyncio.Lock()

    async def create(self, draft: PendingDraft) -> PendingDraft:
        async with self._lock:
            self._drafts[draft.token] = draft
            return draft

    async def get(self, token: str) -> PendingDraft | None:
        async with self._lock:
            return self._drafts.get(token)

    async def find_by_group_message(
        self, group_chat_id: int, group_message_id: int
    ) -> PendingDraft | None:
        async with self._lock:
            for draft in self._drafts.values():
                if (
                    draft.status == "pending"
                    and draft.group_chat_id == group_chat_id
                    and draft.group_message_id == group_message_id
                ):
                    return draft
            return None

    async def claim(self, token: str, new_status: str) -> PendingDraft | None:
        """Атомарно забирает черновик в обработку (защита от двойного нажатия)."""
        async with self._lock:
            draft = self._drafts.get(token)
            if draft is None or draft.status != "pending":
                return None
            draft.status = new_status
            return draft

    async def release(self, token: str) -> None:
        async with self._lock:
            draft = self._drafts.get(token)
            if draft is not None:
                draft.status = "pending"


drafts = DraftStore()


def _admin_mention(admin: Any) -> str:
    username = _field(admin, "telegram_username")
    if username:
        return f"@{username}"
    return f"#{format_display_tag(_field(admin, 'display_tag'))}"


def _draft_mention(draft: PendingDraft) -> str:
    if draft.trainee_username:
        return f"@{draft.trainee_username}"
    return f"#{draft.trainee_tag}"


def _approval_keyboard(draft: PendingDraft) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Одобрить",
                    callback_data=f"train:approve:{draft.token}",
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить",
                    callback_data=f"train:reject:{draft.token}",
                ),
            ]
        ]
    )


async def _send_manager_notifications(bot: Bot, draft: PendingDraft, mention: str) -> bool:
    """Шлёт уведомление с кнопками всем активным owner/co_owner в ЛС.

    Если ни один manager не может получить ЛС (бот не начат им), отправляет
    одно уведомление в админ-группу как fallback.
    """
    conn = get_conn()
    managers = await repo.list_managers(conn)
    text = f"🔒 Черновик от стажера {mention}"
    keyboard = _approval_keyboard(draft)
    sent_any = False
    for manager in managers:
        manager_tg_id = int(manager["tg_user_id"])
        if manager_tg_id == draft.trainee_tg_id:
            continue
        try:
            sent = await bot.send_message(
                chat_id=manager_tg_id, text=text, reply_markup=keyboard
            )
            draft.notifications[manager_tg_id] = int(sent.message_id)
            sent_any = True
        except Exception:
            logger.warning(
                "TRAINING не удалось отправить уведомление manager=%s ticket=%s",
                manager_tg_id,
                draft.ticket_id,
                exc_info=True,
            )
    if not sent_any:
        try:
            sent = await bot.send_message(
                chat_id=int(settings.admin_group_id),
                text=text,
                reply_markup=keyboard,
            )
            draft.notifications[int(settings.admin_group_id)] = int(sent.message_id)
        except Exception:
            logger.exception(
                "TRAINING не удалось отправить уведомление о черновике ticket=%s",
                draft.ticket_id,
            )
    return sent_any


async def _edit_notification(bot: Bot, draft: PendingDraft, text: str) -> None:
    """Обновляет все DM получателей и (если был) групповой маркер."""
    targets = list(draft.notifications.items())
    if draft.group_marker_message_id is not None:
        targets.append((draft.group_chat_id, draft.group_marker_message_id))
    for chat_id, message_id in targets:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
            )
        except Exception:
            logger.warning(
                "TRAINING не удалось обновить уведомление ticket=%s chat=%s message=%s",
                draft.ticket_id,
                chat_id,
                message_id,
                exc_info=True,
            )


async def _notify_trainee(bot: Bot, draft: PendingDraft, text: str) -> None:
    """Уведомляет стажёра в ЛС; если ЛС недоступен — ответом в группе на его черновик."""
    try:
        await bot.send_message(chat_id=draft.trainee_tg_id, text=text)
        return
    except Exception:
        logger.warning(
            "TRAINING DM стажёру %s недоступен, уведомляю в группе",
            draft.trainee_tg_id,
            exc_info=True,
        )
    try:
        await bot.send_message(
            chat_id=draft.group_chat_id,
            text=text,
            reply_to_message_id=draft.group_message_id,
        )
    except Exception:
        logger.warning(
            "TRAINING не удалось уведомить стажёра о результате ticket=%s",
            draft.ticket_id,
            exc_info=True,
        )


async def handle_trainee_reply(
    *,
    message: Message,
    content: MessageContent,
    bot: Bot,
    admin: Any,
    ticket: Any,
) -> None:
    """Фиксирует черновик стажёра, помечает его и уведомляет owner/co_owner."""
    _configure_logger()
    user = message.from_user
    if user is None:
        return

    trainee_tg_id = int(user.id)
    username = user.username or _field(admin, "telegram_username")
    draft = PendingDraft(
        token=secrets.token_urlsafe(8),
        trainee_tg_id=trainee_tg_id,
        trainee_admin_id=int(_field(admin, "id")),
        trainee_tag=str(_field(admin, "display_tag")),
        trainee_username=username,
        ticket_id=int(_field(ticket, "id")),
        content=content,
        group_chat_id=int(message.chat.id),
        group_message_id=int(message.message_id),
    )
    await drafts.create(draft)

    try:
        marker = await bot.send_message(
            chat_id=int(message.chat.id),
            text="⏳ Черновик отправлен на проверку.",
            reply_to_message_id=int(message.message_id),
        )
        draft.group_marker_message_id = int(marker.message_id)
    except Exception:
        logger.warning(
            "TRAINING не удалось поставить маркер ⏳ ticket=%s",
            draft.ticket_id,
            exc_info=True,
        )

    await _send_manager_notifications(bot, draft, _draft_mention(draft))

    logger.info(
        "TRAINING draft created: ticket=%s trainee=%s admin_id=%s group_message=%s notifications=%s",
        draft.ticket_id,
        trainee_tg_id,
        draft.trainee_admin_id,
        draft.group_message_id,
        sorted(draft.notifications),
    )


async def _process_action(
    callback: CallbackQuery,
    bot: Bot,
    draft: PendingDraft,
    action: str,
) -> None:
    conn = get_conn()
    approver_id = int(callback.from_user.id) if callback.from_user else 0
    try:
        ticket = await repo.get_ticket_details(conn, draft.ticket_id)
    except Exception:
        logger.exception(
            "TRAINING не удалось загрузить тикет ticket=%s", draft.ticket_id
        )
        await drafts.release(draft.token)
        await callback.answer("Ошибка проверки тикета. Попробуйте снова.", show_alert=True)
        return

    if action == "approve":
        if ticket is None:
            await drafts.release(draft.token)
            await _edit_notification(bot, draft, "❌ Тикет не найден.")
            await callback.answer("Тикет не найден.", show_alert=True)
            return
        if _field(ticket, "status") == "closed":
            await drafts.release(draft.token)
            await _edit_notification(bot, draft, "❌ Тикет закрыт, ответ не отправлен.")
            await callback.answer("Тикет закрыт.", show_alert=True)
            return

        username = _draft_mention(draft)
        try:
            sent = await send_content(
                bot,
                int(_field(ticket, "user_tg_id")),
                draft.content,
                prefix=f"{username}\n",
            )
        except Exception:
            logger.exception(
                "TRAINING send failed: ticket=%s trainee=%s approver=%s",
                draft.ticket_id,
                draft.trainee_tg_id,
                approver_id,
            )
            await drafts.release(draft.token)
            await callback.answer(
                "Не удалось отправить ответ пользователю. Попробуйте снова.",
                show_alert=True,
            )
            return

        try:
            await repo.insert_message(
                conn,
                ticket_id=draft.ticket_id,
                sender_type="admin",
                sender_admin_id=draft.trainee_admin_id,
                sender_tag_snapshot=draft.trainee_tag,
                tg_chat_id=int(_field(ticket, "user_tg_id")),
                tg_message_id=int(sent.message_id),
                kind=draft.content.kind,
                text=draft.content.text,
                caption=draft.content.caption,
                media_file_id=draft.content.media_file_id,
            )
        except Exception:
            logger.warning(
                "TRAINING ответ отправлен, но не записан в историю ticket=%s",
                draft.ticket_id,
                exc_info=True,
            )

        try:
            new_status = await registry.bump_approved(draft.trainee_tg_id)
        except Exception:
            logger.exception(
                "TRAINING не удалось увеличить approved_count ticket=%s trainee=%s",
                draft.ticket_id,
                draft.trainee_tg_id,
                exc_info=True,
            )
            new_status = None
        new_count = int(new_status.approved_count) if new_status else None
        count_text = str(new_count) if new_count is not None else "—"
        await _edit_notification(
            bot,
            draft,
            f"✅ Отправлено пользователю.\nПроверено ответов стажёра: {count_text}",
        )
        await _notify_trainee(bot, draft, "✅ Ваш ответ отправлен пользователю.")
        logger.info(
            "TRAINING approved: ticket=%s trainee=%s approver=%s count=%s user_message=%s",
            draft.ticket_id,
            draft.trainee_tg_id,
            approver_id,
            count_text,
            getattr(sent, "message_id", None),
        )
        await callback.answer("Отправлено пользователю.")
        return

    # reject
    await _edit_notification(bot, draft, "❌ Отклонено. Пользователю не отправлено.")
    await _notify_trainee(bot, draft, "❌ Ваш ответ отклонён администрацией и не отправлен пользователю.")
    logger.info(
        "TRAINING rejected: ticket=%s trainee=%s approver=%s",
        draft.ticket_id,
        draft.trainee_tg_id,
        approver_id,
    )
    await callback.answer("Отклонено.")


async def _resolve_training_target(
    message: Message,
) -> tuple[Any | None, str | None, str | None]:
    """Возвращает (админ, код ошибки, аргумент) для /train и /grad.

    Поддерживает /command @username, /command <tg_id> и ответ на сообщение.
    По нику/ID сначала ищет в локальном списке админов; bot.get_chat
    используется для резолва/диагностики и не создаёт админов.
    """
    bot = message.bot
    if bot is None:
        return None, "usage", None

    text = message.text or ""
    parts = text.split(maxsplit=1)
    arg = parts[1].strip().split()[0] if len(parts) >= 2 else None

    if arg is not None:
        conn = get_conn()
        if arg.startswith("@"):
            target = await repo.get_admin_by_telegram_username(conn, arg)
            if target is not None:
                return target, None, None
            try:
                chat = await bot.get_chat(arg)
            except Exception:
                return None, "username_not_found", arg
            target = await repo.get_admin_by_tg_id(conn, int(chat.id))
            if target is None:
                return None, "not_admin", str(chat.id)
            return target, None, None

        if arg.lstrip("-").isdigit():
            tg_id = int(arg)
            target = await repo.get_admin_by_tg_id(conn, tg_id)
            if target is not None:
                return target, None, None
            try:
                await bot.get_chat(tg_id)
            except Exception:
                return None, "id_not_found", arg
            return None, "not_admin", arg

        return None, "usage", None

    if message.reply_to_message is not None:
        reply_user = message.reply_to_message.from_user
        if reply_user is None:
            return None, "reply_no_user", None
        conn = get_conn()
        target = await repo.get_admin_by_tg_id(conn, int(reply_user.id))
        if target is None:
            return None, "not_admin", str(reply_user.id)
        return target, None, None

    return None, "usage", None


async def _answer_training_error(
    message: Message,
    command: str,
    code: str,
    arg: str | None,
) -> None:
    """Отвечает стандартной ошибкой для /train и /grad."""
    if code == "usage":
        await message.answer(
            f"Используй формат: /{command} @username, /{command} <tg_id> "
            "или ответом на сообщение."
        )
    elif code == "username_not_found":
        username = (arg or "").lstrip("@")
        await message.answer(
            f"Не удалось найти @{username}. Проверьте: 1) есть ли у пользователя "
            f"публичный ник; 2) писал ли он когда-нибудь боту; "
            f"3) есть ли он в списке админов. Если нет — используйте ID: "
            f"/{command} <цифры> или ответьте на его сообщение."
        )
    elif code == "id_not_found":
        await message.answer(
            f"Пользователь с ID {arg} не найден. Проверьте номер "
            "или ответьте на сообщение пользователя."
        )
    elif code == "not_admin":
        if command == "train":
            await message.answer(
                "Пользователь найден, но он не админ. /train работает только "
                "с администраторами. Добавьте его через /add_admin с @username."
            )
        else:
            await message.answer("Пользователь найден, но он не админ.")
    else:  # reply_no_user
        await message.answer(
            "Не удалось определить автора ответа. Ответьте на сообщение пользователя."
        )


class IsManager(BaseFilter):
    """Только активные owner/co_owner из БД."""

    async def __call__(self, event: Message | CallbackQuery) -> Any:
        user = getattr(event, "from_user", None)
        if user is None:
            return False
        try:
            conn = get_conn()
        except RuntimeError:
            return False
        return await repo.get_managing_admin(conn, int(user.id)) is not None


router = Router(name="training")


@router.message(Command("train"), IsManager())
async def cmd_train(message: Message) -> None:
    """Назначает стажёра (только owner/co_owner)."""
    _configure_logger()
    target, error, arg = await _resolve_training_target(message)
    if error is not None:
        await _answer_training_error(message, "train", error, arg)
        return
    assert target is not None
    if _field(target, "role") in {"owner", "co_owner"}:
        await message.answer("Нельзя сделать высшую администрацию стажером")
        return
    if not _field(target, "is_active", 1):
        await message.answer("Этот админ деактивирован. Сначала активируйте его.")
        return
    if bool(_field(target, "is_trainee", 0)):
        await message.answer(f"{_admin_mention(target)} уже стажёр.")
        return

    updated = await registry.set_trainee(int(_field(target, "tg_user_id")), is_trainee=True)
    if updated is None:
        await message.answer("Не удалось обновить статус. Попробуйте позже.")
        return
    logger.info(
        "TRAINING train: actor=%s target=%s tag=%s",
        int(message.from_user.id) if message.from_user else 0,
        int(_field(target, "tg_user_id")),
        _field(target, "display_tag"),
    )
    await message.answer(
        f"✅ {_admin_mention(target)} теперь назначен стажером. "
        "Его ответы в группе тикетов будут ждать проверки owner/co_owner."
    )


@router.message(Command("grad"), IsManager())
async def cmd_grad(message: Message) -> None:
    """Выпускает стажёра (только owner/co_owner). Счётчик approved_count сохраняется."""
    _configure_logger()
    target, error, arg = await _resolve_training_target(message)
    if error is not None:
        await _answer_training_error(message, "grad", error, arg)
        return
    assert target is not None
    if not bool(_field(target, "is_trainee", 0)):
        await message.answer(f"{_admin_mention(target)} не стажёр.")
        return

    updated = await registry.set_trainee(
        int(_field(target, "tg_user_id")), is_trainee=False
    )
    if updated is None:
        await message.answer("Не удалось обновить статус. Попробуйте позже.")
        return
    logger.info(
        "TRAINING grad: actor=%s target=%s tag=%s approved_count=%s",
        int(message.from_user.id) if message.from_user else 0,
        int(_field(target, "tg_user_id")),
        _field(target, "display_tag"),
        int(_field(updated, "approved_count") or 0),
    )
    await message.answer(
        f"✅ {_admin_mention(target)} выпущен из стажёров. "
        f"Проверено ответов: {int(_field(updated, 'approved_count') or 0)}."
    )


@router.edited_message()
async def draft_edited(message: Message) -> None:
    """Стажёр отредактировал черновик до одобрения — обновляем снапшот."""
    _configure_logger()
    if message.from_user is None:
        return
    if int(message.chat.id) != int(settings.admin_group_id):
        return
    if not await registry.is_trainee(int(message.from_user.id)):
        return
    draft = await drafts.find_by_group_message(
        int(message.chat.id), int(message.message_id)
    )
    if draft is None:
        return
    content = extract_message_content(message)
    if content is None:
        return
    draft.content = content
    logger.info(
        "TRAINING draft edited: ticket=%s message=%s",
        draft.ticket_id,
        draft.group_message_id,
    )


@router.callback_query(F.data.startswith("train:"))
async def training_callback(callback: CallbackQuery, bot: Bot) -> None:
    """Одобрение/отклонение черновика. Действовать могут только owner/co_owner."""
    _configure_logger()
    data = callback.data or ""
    parts = data.split(":", 2)
    if len(parts) != 3 or parts[0] != "train" or parts[1] not in {"approve", "reject"}:
        return
    if callback.from_user is None:
        return
    user_id = int(callback.from_user.id)

    try:
        conn = get_conn()
    except RuntimeError:
        await callback.answer("Бот ещё инициализирует базу.", show_alert=True)
        return

    if await repo.get_managing_admin(conn, user_id) is None:
        logger.warning(
            "TRAINING denied callback: user=%s action=%s", user_id, parts[1]
        )
        await callback.answer(
            "Только owner/co_owner могут одобрять ответы стажёров.",
            show_alert=True,
        )
        return

    draft = await drafts.get(parts[2])
    if draft is None:
        await callback.answer("Черновик не найден или уже обработан.", show_alert=True)
        return

    if parts[1] == "approve":
        ticket = await repo.get_ticket_details(conn, draft.ticket_id)
        if ticket is None:
            await _edit_notification(bot, draft, "❌ Тикет не найден.")
            await callback.answer("Тикет не найден.", show_alert=True)
            return
        if _field(ticket, "status") == "closed":
            await _edit_notification(bot, draft, "❌ Тикет закрыт, ответ не отправлен.")
            await callback.answer("Тикет закрыт.", show_alert=True)
            return

    claimed = await drafts.claim(
        parts[2], "approved" if parts[1] == "approve" else "rejected"
    )
    if claimed is None:
        await callback.answer("Уже обработано.", show_alert=True)
        return

    await _process_action(callback, bot, claimed, parts[1])