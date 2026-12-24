"""Опросы после закрытия тикета и статистика для владельца.

Пользовательский опрос не хранит user_id: связь с тикетом только через
ticket_id. Для /feedback_bad владелец видит контекст из tickets/users —
это исключительно просмотр статистики.
"""

from __future__ import annotations

import time
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

import repositories as repo
from database import get_conn
from feedback_logging import get_feedback_logger
from keyboards import feedback_skip_keyboard
from owner_handlers import IsOwnerFilter
from states import FeedbackStates
from utils import _field

logger = get_feedback_logger()

router = Router(name="feedback")

FEEDBACK_COMMENT_TTL_SECONDS = 600
FEEDBACK_BAD_LIMIT = 8
FEEDBACK_COMMENT_PREVIEW = 200


def _parse_rating_callback(data: str) -> tuple[int, int] | None:
    """Парсит fb:rating:{ticket_id}:{rating}."""
    parts = data.split(":")
    if len(parts) != 4 or parts[0] != "fb" or parts[1] != "rating":
        return None
    try:
        return int(parts[2]), int(parts[3])
    except ValueError:
        return None


def _parse_skip_callback(data: str) -> int | None:
    """Парсит fb:skip:{ticket_id}."""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "fb" or parts[1] != "skip":
        return None
    try:
        return int(parts[2])
    except ValueError:
        return None


async def _ensure_feedback_db() -> Any | None:
    try:
        return get_conn()
    except RuntimeError:
        return None


@router.callback_query(F.data.startswith("fb:rating:"))
async def handle_feedback_rating(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
) -> None:
    """Обрабатывает выбор оценки и сохраняет отзыв."""
    if callback.from_user is None or callback.message is None:
        await callback.answer()
        return

    parsed = _parse_rating_callback(callback.data or "")
    if parsed is None:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    ticket_id, rating = parsed
    if rating not in (1, 2, 3) or ticket_id <= 0:
        await callback.answer("Некорректная оценка.", show_alert=True)
        return

    conn = await _ensure_feedback_db()
    if conn is None:
        await callback.answer("Бот временно недоступен.", show_alert=True)
        return

    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None:
        await callback.answer("Тикет не найден.", show_alert=True)
        return
    if _field(ticket, "status") != "closed":
        await callback.answer("Этот тикет уже не закрыт.", show_alert=True)
        return
    if _field(ticket, "user_tg_id") != callback.message.chat.id:
        await callback.answer("Этот опрос не для вас.", show_alert=True)
        return
    if await repo.has_feedback_for_ticket(conn, ticket_id):
        await callback.answer("Спасибо, отзыв уже был оставлен.")
        return

    row = await repo.add_feedback(conn, ticket_id, rating, None)
    if row is None:
        await callback.answer("Спасибо, отзыв уже был оставлен.")
        return
    logger.info("feedback_saved ticket_id=%s rating=%s comment=0", ticket_id, rating)

    try:
        await callback.message.edit_text("Спасибо за ответ! 🙏", reply_markup=None)
    except TelegramAPIError as exc:
        logger.warning(
            "feedback_message_edit_failed ticket_id=%s error_type=%s",
            ticket_id,
            type(exc).__name__,
        )
    except Exception:
        logger.debug(
            "feedback_message_edit_failed ticket_id=%s", ticket_id, exc_info=True
        )

    await callback.answer("Спасибо за ответ!")

    if rating != 1:
        await state.clear()
        return

    try:
        request_message = await bot.send_message(
            chat_id=callback.message.chat.id,
            text=(
                "Если хотите, расскажите, что именно пошло не так. "
                "Это поможет поддержке. Можно просто пропустить.\n\n"
                "Ответьте, пожалуйста, на это сообщение текстом."
            ),
            reply_markup=feedback_skip_keyboard(ticket_id),
        )
    except TelegramAPIError as exc:
        logger.warning(
            "feedback_comment_request_failed ticket_id=%s error_type=%s",
            ticket_id,
            type(exc).__name__,
        )
        await state.clear()
        return

    await state.set_state(FeedbackStates.waiting_comment)
    await state.update_data(
        ticket_id=ticket_id,
        requested_at=int(time.time()),
        reply_to_message_id=request_message.message_id,
    )


@router.callback_query(F.data.startswith("fb:skip:"))
async def handle_feedback_skip(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    """Пропускает комментарий к негативному отзыву."""
    if callback.from_user is None or callback.message is None:
        await callback.answer()
        return

    ticket_id = _parse_skip_callback(callback.data or "")
    if ticket_id is None or ticket_id <= 0:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    conn = await _ensure_feedback_db()
    if conn is None:
        await callback.answer("Бот временно недоступен.", show_alert=True)
        return

    ticket = await repo.get_ticket_details(conn, ticket_id)
    if ticket is None or _field(ticket, "user_tg_id") != callback.message.chat.id:
        await callback.answer("Опрос не найден.", show_alert=True)
        return

    row = await repo.get_feedback_by_ticket(conn, ticket_id)
    if row is None:
        await callback.answer("Опрос не найден.", show_alert=True)
        return
    if _field(row, "rating") != 1:
        await callback.answer("Этот опрос уже завершён.")
        return
    if _field(row, "comment") is not None:
        await callback.answer("Комментарий уже добавлен.")
        return

    await state.clear()
    logger.info("feedback_comment_skipped ticket_id=%s", ticket_id)
    await callback.answer("Ок, без комментария.")
    try:
        await callback.message.edit_text(
            "Без комментария. Спасибо!", reply_markup=None
        )
    except Exception:
        logger.debug(
            "feedback_skip_edit_failed ticket_id=%s", ticket_id, exc_info=True
        )


@router.message(FeedbackStates.waiting_comment, F.chat.type == ChatType.PRIVATE)
async def handle_feedback_comment(message: Message, state: FSMContext) -> None:
    """Принимает комментарий только ответом на сообщение с просьбой."""
    data = await state.get_data()
    ticket_id = data.get("ticket_id")
    requested_at = data.get("requested_at")
    expected_reply_id = data.get("reply_to_message_id")

    if not isinstance(ticket_id, int) or ticket_id <= 0:
        await state.clear()
        return

    if not isinstance(requested_at, int) or time.time() - requested_at > FEEDBACK_COMMENT_TTL_SECONDS:
        await state.clear()
        await message.answer("Время на комментарий истекло. Спасибо за оценку!")
        return

    if message.text and message.text.startswith("/"):
        await state.clear()
        await message.answer("Комментарий отменён.")
        return

    if (
        message.reply_to_message is None
        or message.reply_to_message.message_id != expected_reply_id
    ):
        # Чтобы не забирать текст из других диалогов, ждём ответа именно на бота.
        return

    text = (message.text or "").strip()
    if not text:
        await message.answer("Пришлите текстом комментарий или нажмите «Пропустить».")
        return

    if len(text) > repo.FEEDBACK_COMMENT_MAX_LENGTH:
        text = text[: repo.FEEDBACK_COMMENT_MAX_LENGTH]

    conn = await _ensure_feedback_db()
    if conn is None:
        await state.clear()
        await message.answer("Бот временно недоступен.")
        return

    updated = await repo.add_feedback_comment(conn, ticket_id, text)
    await state.clear()

    if updated is None:
        await message.answer("Комментарий уже сохранён или опрос завершён.")
        return

    logger.info("feedback_comment_saved ticket_id=%s", ticket_id)
    await message.answer("Спасибо! Комментарий сохранён.")


def format_feedback_stats(stats: dict[str, object]) -> str:
    """Форматирует сводку по оценкам для /feedback_stats."""
    counts = stats["counts"]
    assert isinstance(counts, dict)
    total = int(stats["total"])
    if total == 0:
        return (
            "📊 Статистика отзывов\n\n"
            "Пока нет отзывов.\n"
            "Опросы отправляются автоматически после закрытия тикета."
        )

    def share(value: int) -> str:
        return f"{value / total * 100:.1f}%"

    average = stats["average"]
    average_text = f"{float(average):.2f} / 3" if average is not None else "—"

    return (
        "📊 Статистика отзывов\n\n"
        f"Всего отзывов: {total}\n"
        f"Средняя оценка: {average_text}\n\n"
        f"👍 Помогло (3): {int(counts.get(3, 0))} — {share(int(counts.get(3, 0)))}\n"
        f"🤔 Частично (2): {int(counts.get(2, 0))} — {share(int(counts.get(2, 0)))}\n"
        f"👎 Не помогло (1): {int(counts.get(1, 0))} — {share(int(counts.get(1, 0)))}"
    )


def _format_negative_feedback(row: Any) -> str:
    """Одна строка негативного отзыва для /feedback_bad."""
    ticket_ref = _field(row, "public_ref") or f"#{_field(row, 'ticket_id')}"
    user_tg_id = _field(row, "user_tg_id")
    username = _field(row, "username")

    who = f"tg_id={user_tg_id}"
    if username:
        who += f" (@{str(username).lstrip('@')})"

    created = str(_field(row, "created_at") or "")[:16].replace("T", " ")
    comment = _field(row, "comment") or "—"
    if len(comment) > FEEDBACK_COMMENT_PREVIEW:
        comment = comment[:FEEDBACK_COMMENT_PREVIEW] + "…"

    return (
        f"Тикет {ticket_ref} • {who}\n"
        f"🕓 {created}\n"
        f"💬 {comment}"
    )


@router.message(Command("feedback_stats"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter())
async def cmd_feedback_stats(message: Message) -> None:
    """📊 /feedback_stats — статистика отзывов (только owner/co_owner)."""
    conn = await _ensure_feedback_db()
    if conn is None:
        await message.answer("⛔ База данных не инициализирована.")
        return
    stats = await repo.get_feedback_stats(conn)
    await message.answer(format_feedback_stats(stats))


@router.message(Command("feedback_bad"), F.chat.type == ChatType.PRIVATE, IsOwnerFilter())
async def cmd_feedback_bad(message: Message) -> None:
    """👎 /feedback_bad — негативные отзывы с контекстом тикета и пользователя."""
    conn = await _ensure_feedback_db()
    if conn is None:
        await message.answer("⛔ База данных не инициализирована.")
        return

    stats = await repo.get_feedback_stats(conn)
    counts = stats["counts"]
    assert isinstance(counts, dict)
    negative_total = int(counts.get(1, 0))
    rows = await repo.list_negative_feedback(conn, limit=FEEDBACK_BAD_LIMIT)

    if not rows:
        await message.answer("👎 Негативных отзывов пока нет.")
        return

    header = (
        f"👎 Негативные отзывы "
        f"(показаны {len(rows)} из {negative_total})"
    )
    body = "\n\n".join(_format_negative_feedback(row) for row in rows)
    await message.answer(f"{header}\n\n{body}")