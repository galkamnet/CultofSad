"""«Шепоты»: одноразовые личные сообщения внутри админ-группы.

Схема работы:
1. Админ отправляет /whisper @username текст.
2. Бот спрашивает, когда удалить шепот, если адресат его не откроет:
   никогда / 1 час / 24 часа / 7 дней.
3. После выбора бот создаёт запись в whispers (expires_at), отправляет в
   группу сообщение с кнопкой «Прочитать» и удаляет исходную команду.
4. Адресат нажимает кнопку. Бот строго проверяет, что отправитель колбэка —
   target_id, отправляет текст в ЛС, удаляет сообщение из группы и удаляет
   запись из БД. Чужие получают alert и ничего не меняют.
5. Фоновая задача раз в минуту удаляет просроченные шепоты: сначала
   кнопочное сообщение в группе, затем строку из БД. Если сообщение удалить
   не удалось (например, бот лишён прав), запись остаётся и повторяется.
6. Владелец в ЛС: /cleanup_whispers N — удаляет оставшиеся (непрочитанные)
   шепоты старше N дней: сначала записи из БД, затем сообщения в чате
   (best-effort).

Сообщение и запись удаляются после успешной доставки в ЛС. Если сообщение
в группе уже удалили вручную, это не мешает доставке: запись всё равно
удаляется, а адресат получает текст.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, TypedDict

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.filters.base import Filter as BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import repositories as repo
from config import settings
from database import get_conn
from middleware import IsAdminCommandAllowed
from owner_handlers import IsOwnerFilter
from models import format_display_tag
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="whispers")

WHISPER_CALLBACK_PREFIX = "whisper:read:"
WHISPER_TTL_CALLBACK_PREFIX = "whisper:ttl:"
MAX_WHISPER_LENGTH = 4030  # Telegram: 4096 символов; запас под заголовок ЛС
MOSCOW_TZ = timezone(timedelta(hours=3))

# Ключи TTL: значение — секунды, None — удалять никогда.
TTL_OPTIONS: dict[str, int | None] = {
    "never": None,
    "1h": 60 * 60,
    "24h": 24 * 60 * 60,
    "7d": 7 * 24 * 60 * 60,
}
TTL_LABELS = {
    "never": "♾️ Никогда",
    "1h": "⏱ 1 час",
    "24h": "⏱ 24 часа",
    "7d": "⏱ 7 дней",
}

# Черновик на время выбора TTL. Живёт в памяти процесса: если бот перезапустился,
# черновик исчезает, и админ просто повторяет /whisper. Чужие колбэки не могут
# подхватить чужой черновик — ключ всегда Telegram ID того, кто отправлял /whisper.
PENDING_TTL_SECONDS = 300


class _PendingWhisper(TypedDict):
    sender_id: int
    target_id: int
    content: str
    chat_id: int
    created_at: float
    claimed: bool


_pending_whispers: dict[int, _PendingWhisper] = {}


class HasPendingWhisper(BaseFilter):
    """Пропускает /cancel только при активном ожидании выбора TTL.

    Иначе обработчик не должен перехватывать команду: иначе он молча
    закрывает обновление и мешает другим роутерам (например, /cancel в FSM
    панели или награды).
    """

    async def __call__(self, message: Message) -> bool | dict[str, Any]:
        return (
            message.from_user is not None
            and int(message.from_user.id) in _pending_whispers
        )


def _parse_whisper_command(text: str | None) -> tuple[str, str] | None:
    """Разбирает `/whisper @tag или #tag текст`.

    Возвращает (target_token, content) или None, если команда невалидна.
    Поддерживается `/whisper@botname ...`, лишние пробелы и пустой текст.
    """
    if not text:
        return None
    stripped = str(text).strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(maxsplit=1)
    if len(parts) != 2:
        return None
    command = parts[0][1:]
    if "@" in command:
        # /whisper@MyBot ...
        command = command.split("@", 1)[0]
    if command.casefold() != "whisper":
        return None
    args = parts[1].strip()
    if not args:
        return None
    token_parts = args.split(maxsplit=1)
    if len(token_parts) != 2:
        return None
    token = token_parts[0].strip()
    content = token_parts[1].strip()
    if not token or not content:
        return None
    return token, content


def _admin_display_name(admin: Any | None) -> str:
    """@username, если он есть, иначе публичный #тег админа."""
    if admin is None:
        return "администратор"
    username = _field(admin, "telegram_username")
    if username:
        return "@" + str(username).lstrip("@")
    return format_display_tag(_field(admin, "display_tag"))


def _is_active_admin(admin: Any | None) -> bool:
    return admin is not None and bool(_field(admin, "is_active", 1))


def _format_moscow(timestamp: float) -> str:
    return datetime.fromtimestamp(float(timestamp), MOSCOW_TZ).strftime(
        "%d.%m.%Y %H:%M"
    )


async def _resolve_whisper_target(
    conn: Any, token: str
) -> Any | None:
    """Ищет админа по @username или #тегу (регистр не важен).

    Если передана plain-строка, сначала пробуем username, затем тег: так
    команда работает и для админов без username, и для тех, у кого он есть.
    """
    value = token.strip()
    if not value:
        return None
    if value.startswith("@"):
        admin = await repo.get_admin_by_telegram_username(conn, value)
        if admin is not None:
            return admin
        # Прежние теги иногда указывались как @tag, хотя в БД это #tag.
        return await repo.get_admin_by_display_tag(conn, value.lstrip("@"))
    if value.startswith("#"):
        admin = await repo.get_admin_by_display_tag(conn, value)
        if admin is not None:
            return admin
        return await repo.get_admin_by_telegram_username(conn, value.lstrip("#"))
    admin = await repo.get_admin_by_telegram_username(conn, value)
    if admin is not None:
        return admin
    return await repo.get_admin_by_display_tag(conn, value)


def _whisper_ttl_text() -> str:
    return (
        "🔒 НАСТРОЙКИ ШЁПОТА\n"
        "Когда удалить, если не прочитан?\n\n"
        "Выберите вариант кнопкой. Содержимое шепота уйдёт адресату после выбора."
    )


def _whisper_ttl_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=TTL_LABELS["never"],
                    callback_data=f"{WHISPER_TTL_CALLBACK_PREFIX}never",
                ),
                InlineKeyboardButton(
                    text=TTL_LABELS["1h"],
                    callback_data=f"{WHISPER_TTL_CALLBACK_PREFIX}1h",
                ),
                InlineKeyboardButton(
                    text=TTL_LABELS["24h"],
                    callback_data=f"{WHISPER_TTL_CALLBACK_PREFIX}24h",
                ),
                InlineKeyboardButton(
                    text=TTL_LABELS["7d"],
                    callback_data=f"{WHISPER_TTL_CALLBACK_PREFIX}7d",
                ),
            ]
        ]
    )


def _parse_ttl_callback(data: str | None) -> str | None:
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != "whisper" or parts[1] != "ttl":
        return None
    key = parts[2]
    return key if key in TTL_OPTIONS else None


def _whisper_group_text(target_label: str, expires_at: float | None = None) -> str:
    """Текст кнопочного сообщения в группе; содержимое спрятано за кнопкой."""
    target = html.escape(target_label, quote=False)
    now = datetime.now(MOSCOW_TZ).strftime("%d.%m.%Y %H:%M")
    if expires_at is None:
        life = f"⏱ {now} · Только адресат может прочитать содержимое"
    else:
        life = (
            f"⏱ {now} · удалится, если не прочитан до "
            f"{_format_moscow(expires_at)} (МСК)"
        )
    return (
        "🔒 <b>Секретное сообщение для "
        f"{target}</b>\n"
        f"<tg-spoiler>{life}</tg-spoiler>"
    )


def _whisper_dm_text(sender_label: str, content: str) -> str:
    # Plain text: не тянем HTML-экранирование и не укорачиваем длинный шепот.
    return f"🤫 Расшифрованный шепот от {sender_label}:\n\n{content}"


def _whisper_callback_id(whisper_id: int) -> str:
    return f"{WHISPER_CALLBACK_PREFIX}{int(whisper_id)}"


def _parse_callback_id(data: str | None) -> int | None:
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != "whisper" or parts[1] != "read":
        return None
    try:
        whisper_id = int(parts[2])
    except ValueError:
        return None
    return whisper_id if whisper_id > 0 else None


def _take_pending_draft(sender_id: int) -> _PendingWhisper | None:
    """Возвращает черновик и сразу помечает его принятым.

    Пометка защищает от двойного срабатывания: два колбэка по одной кнопке
    не должны создать два шепота.
    """
    draft = _pending_whispers.get(int(sender_id))
    if draft is None:
        return None
    if draft["claimed"]:
        _pending_whispers.pop(int(sender_id), None)
        return None
    if time.time() - draft["created_at"] > PENDING_TTL_SECONDS:
        _pending_whispers.pop(int(sender_id), None)
        return None
    draft["claimed"] = True
    return draft


@router.message(Command("whisper"), IsAdminCommandAllowed())
async def cmd_whisper(message: Message, bot: Bot) -> None:
    """Создаёт шепот: спрашивает TTL, затем отправляет кнопочное сообщение."""
    if message.from_user is None or message.chat is None:
        return
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.answer("ℹ️ /whisper работает только в админ-группе.")
        return
    if int(message.chat.id) != int(settings.admin_group_id):
        await message.answer("ℹ️ /whisper доступен только в админ-группе.")
        return

    parsed = _parse_whisper_command(message.text)
    if parsed is None:
        # Новый /whisper отменяет возможный предыдущий черновик.
        _pending_whispers.pop(int(message.from_user.id), None)
        await message.answer(
            "Использование: /whisper @username Текст сообщения\n"
            "Можно указать админа по @username или #тег."
        )
        return

    token, content = parsed
    if len(content) > MAX_WHISPER_LENGTH:
        _pending_whispers.pop(int(message.from_user.id), None)
        await message.answer(
            f"⛔ Текст слишком длинный (максимум {MAX_WHISPER_LENGTH} символов)."
        )
        return

    try:
        conn = get_conn()
    except RuntimeError:
        await message.answer("⛔ База данных не инициализирована.")
        return

    sender = await repo.get_admin_by_tg_id(conn, int(message.from_user.id))
    if not _is_active_admin(sender):
        await message.answer("⛔ Access denied")
        return

    target = await _resolve_whisper_target(conn, token)
    if target is None:
        _pending_whispers.pop(int(message.from_user.id), None)
        await message.answer(
            f"❌ Админ по «{html.escape(token, quote=False)}» не найден. "
            "Проверьте @username или #тег."
        )
        return
    if not _is_active_admin(target):
        _pending_whispers.pop(int(message.from_user.id), None)
        await message.answer("❌ Получатель недоступен (неактивный админ).")
        return

    # Черновик фиксируем до первого await: состояние не потеряется при
    # параллельных сообщениях, а колбэк увидит ровно этот текст и адресата.
    _pending_whispers[int(message.from_user.id)] = {
        "sender_id": int(message.from_user.id),
        "target_id": int(target["tg_user_id"]),
        "content": content,
        "chat_id": int(message.chat.id),
        "created_at": time.time(),
        "claimed": False,
    }

    try:
        await message.answer(_whisper_ttl_text(), reply_markup=_whisper_ttl_keyboard())
    except Exception:
        _pending_whispers.pop(int(message.from_user.id), None)
        logger.exception("[WHISPER] Не удалось показать настройки TTL")
        await message.answer("⛔ Не удалось показать настройки шепота. Попробуйте ещё раз.")
        return

    # Исходная команда админа больше не нужна. Отсутствие прав на удаление
    # не должно ломать создание шепота.
    try:
        await bot.delete_message(
            chat_id=int(message.chat.id), message_id=int(message.message_id)
        )
    except Exception:
        logger.debug("[WHISPER] Не удалось удалить исходную команду %s", message.message_id)


@router.message(Command("cancel"), HasPendingWhisper())
async def cancel_whisper(
    message: Message, state: FSMContext | None = None
) -> None:
    """Отменяет ожидающий выбор TTL. Чужие потоки обработают дальше."""
    if message.from_user is None:
        return
    # Если админ в другом FSM-потоке (объявление, награда, встреча), /cancel
    # должен обработать именно его: иначе мы закроем чужое обновление.
    if state is not None and await state.get_state() is not None:
        raise SkipHandler
    _pending_whispers.pop(int(message.from_user.id), None)
    await message.answer("Шепот отменён. Можно отправить /whisper заново.")


@router.callback_query(F.data.startswith(WHISPER_TTL_CALLBACK_PREFIX))
async def handle_whisper_ttl(callback: CallbackQuery, bot: Bot) -> None:
    """Сохраняет выбранный TTL и отправляет шепот в админ-группу."""
    if callback.from_user is None:
        await callback.answer("❌ Некорректный запрос.", show_alert=True)
        return

    key = _parse_ttl_callback(callback.data)
    if key is None:
        await callback.answer("❌ Некорректный выбор.", show_alert=True)
        return

    sender_id = int(callback.from_user.id)
    draft = _take_pending_draft(sender_id)
    if draft is None:
        await callback.answer(
            "❌ Шепот уже создан или выбор истёк. Отправьте /whisper заново.",
            show_alert=True,
        )
        return

    try:
        conn = get_conn()
    except RuntimeError:
        await callback.answer("❌ База данных не инициализирована.", show_alert=True)
        return

    target = await repo.get_admin_by_tg_id(conn, int(draft["target_id"]))
    if target is None or not _is_active_admin(target):
        await callback.answer(
            "❌ Получатель недоступен (неактивный админ).", show_alert=True
        )
        return

    expires_at = (
        None if key == "never" else time.time() + int(TTL_OPTIONS[key] or 0)
    )
    try:
        whisper = await repo.create_whisper(
            conn,
            message_id=0,
            chat_id=int(draft["chat_id"]),
            sender_id=int(draft["sender_id"]),
            target_id=int(draft["target_id"]),
            content=str(draft["content"]),
            expires_at=expires_at,
        )
    except Exception:
        logger.exception("[WHISPER] Не удалось создать запись %s", key)
        await callback.answer(
            "⛔ Не удалось создать шепот. Попробуйте ещё раз.", show_alert=True
        )
        return

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="👁️ Прочитать содержимое",
                    callback_data=_whisper_callback_id(int(whisper["id"])),
                )
            ]
        ]
    )
    try:
        sent = await bot.send_message(
            chat_id=int(draft["chat_id"]),
            text=_whisper_group_text(_admin_display_name(target), expires_at),
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    except Exception:
        logger.exception("[WHISPER] Не удалось отправить сообщение в чат")
        await repo.delete_whisper(conn, int(whisper["id"]))
        await callback.answer(
            "⛔ Не удалось отправить шепот в чат. Попробуйте ещё раз.", show_alert=True
        )
        return

    updated = await repo.update_whisper_message(
        conn, int(whisper["id"]), int(sent.message_id)
    )
    if not updated:
        logger.error("[WHISPER] Не удалось сохранить message_id для записи %s", whisper["id"])
        try:
            await bot.delete_message(
                chat_id=int(draft["chat_id"]), message_id=int(sent.message_id)
            )
        except Exception:
            pass
        await repo.delete_whisper(conn, int(whisper["id"]))
        await callback.answer(
            "⛔ Не удалось зафиксировать шепот. Попробуйте ещё раз.", show_alert=True
        )
        return

    if expires_at is None:
        await callback.answer("✅ Шепот создан. Удалять не будем.")
    else:
        await callback.answer(
            f"✅ Шепот создан. Удалится, если не прочитан до "
            f"{_format_moscow(expires_at)} (МСК)."
        )


async def _try_delete_group_message(
    bot: Bot, chat_id: int, message_id: int | None
) -> bool:
    """True, если сообщение удалено или уже отсутствует.

    False — Telegram не дал удалить (например, нет прав): запись шепота
    лучше оставить, чтобы повторить попытку в следующем цикле.
    """
    if message_id is None or int(message_id) <= 0:
        return True
    try:
        await bot.delete_message(chat_id=int(chat_id), message_id=int(message_id))
        return True
    except TelegramBadRequest as exc:
        if "not found" in str(exc).lower():
            return True
        logger.warning(
            "[WHISPER] Не удалось удалить сообщение %s в чате %s: %s",
            message_id,
            chat_id,
            type(exc).__name__,
        )
        return False
    except Exception as exc:
        logger.warning(
            "[WHISPER] Ошибка удаления сообщения %s в чате %s: %s",
            message_id,
            chat_id,
            type(exc).__name__,
        )
        return False


async def cleanup_expired_whispers(bot: Bot, limit: int = 100) -> int:
    """Удаляет просроченные шепоты и их сообщения. Возвращает число записей."""
    try:
        conn = get_conn()
    except RuntimeError:
        logger.error("[WHISPER] База данных не инициализирована, очистка пропущена")
        return 0

    now = time.time()
    expired = await repo.fetch_expired_whispers(conn, now, limit=limit)
    removed = 0
    for row in expired:
        if not await _try_delete_group_message(
            bot, int(row["chat_id"]), row["message_id"]
        ):
            # Сообщение всё ещё в чате: повторим на следующем цикле.
            continue
        try:
            await repo.delete_whisper(conn, int(row["id"]))
            removed += 1
        except Exception:
            logger.exception("[WHISPER] Не удалось удалить запись %s", row["id"])
    return removed


def _purge_pending_drafts() -> None:
    """Убирает черновики, по которым давно не выбирали TTL."""
    now = time.time()
    for sender_id, draft in list(_pending_whispers.items()):
        if now - draft["created_at"] > PENDING_TTL_SECONDS:
            _pending_whispers.pop(sender_id, None)


async def whisper_expiry_task(bot: Bot) -> None:
    """Фоновая задача: очистка просроченных шепотов раз в минуту."""
    while True:
        try:
            _purge_pending_drafts()
            removed = await cleanup_expired_whispers(bot)
            if removed:
                logger.info("[WHISPER] Удалено просроченных записей: %s", removed)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[WHISPER] цикл очистки упал")
        await asyncio.sleep(60)


@router.callback_query(F.data.startswith(WHISPER_CALLBACK_PREFIX))
async def handle_whisper_read(callback: CallbackQuery, bot: Bot) -> None:
    """Отдаёт шепот адресату в ЛС и удаляет сообщение/запись."""
    if callback.from_user is None:
        await callback.answer("❌ Некорректный запрос.", show_alert=True)
        return

    whisper_id = _parse_callback_id(callback.data)
    if whisper_id is None:
        await callback.answer("❌ Некорректный шепот.", show_alert=True)
        return

    try:
        conn = get_conn()
    except RuntimeError:
        await callback.answer("❌ База данных не инициализирована.", show_alert=True)
        return

    whisper = await repo.get_whisper(conn, whisper_id)
    if whisper is None:
        await callback.answer(
            "❌ Этот шепот уже прочитан или удалён.", show_alert=True
        )
        return

    # Главная проверка безопасности: читать может только адресат.
    if int(callback.from_user.id) != int(whisper["target_id"]):
        await callback.answer("❌ Это сообщение не для вас.", show_alert=True)
        return

    # Даже если фоновая задача ещё не успела, истёкший шепот не отдаём.
    expires_at = _field(whisper, "expires_at")
    if expires_at is not None and float(expires_at) <= time.time():
        await _try_delete_group_message(
            bot, int(whisper["chat_id"]), whisper["message_id"]
        )
        try:
            await repo.delete_whisper(conn, whisper_id)
        except Exception:
            logger.exception("[WHISPER] Не удалось удалить истёкшую запись %s", whisper_id)
        await callback.answer("❌ Шепот истёк и был удалён.", show_alert=True)
        return

    sender = await repo.get_admin_by_tg_id(conn, int(whisper["sender_id"]))
    dm_text = _whisper_dm_text(_admin_display_name(sender), str(whisper["content"]))

    try:
        await bot.send_message(
            chat_id=int(whisper["target_id"]),
            text=dm_text,
        )
    except TelegramForbiddenError:
        logger.warning(
            "[WHISPER] Не удалось отправить ЛС адресату %s: бот заблокирован",
            whisper["target_id"],
        )
        await callback.answer(
            "❌ Не могу отправить ЛС: начните диалог с ботом и попробуйте снова.",
            show_alert=True,
        )
        return
    except Exception as exc:
        logger.warning(
            "[WHISPER] Не удалось отправить ЛС адресату %s: %s",
            whisper["target_id"],
            type(exc).__name__,
        )
        await callback.answer(
            "❌ Не удалось отправить ЛС. Попробуйте ещё раз.", show_alert=True
        )
        return

    # ЛС доставлено. Удаляем сообщение в группе best-effort: если его уже
    # удалили, всё равно чистим запись — иначе шепот «висел» бы без кнопки.
    await _try_delete_group_message(
        bot, int(whisper["chat_id"]), whisper["message_id"]
    )

    try:
        await repo.delete_whisper(conn, whisper_id)
    except Exception:
        logger.exception("[WHISPER] Не удалось удалить запись %s", whisper_id)
        await callback.answer(
            "✅ Шепот отправлен в ЛС, но не удалось удалить запись. "
            "Сообщите владельцу.",
            show_alert=True,
        )
        return

    await callback.answer(
        "✅ Шепот доставлен в ЛС и удалён из чата.", show_alert=False
    )


CLEANUP_USAGE = (
    "Использование: /cleanup_whispers <дней>\n"
    "Удаляет непрочитанные шепоты старше N дней из чата и БД. "
    "Пример: /cleanup_whispers 7"
)
MAX_CLEANUP_DAYS = 3650


@router.message(
    Command("cleanup_whispers"),
    F.chat.type == ChatType.PRIVATE,
    IsOwnerFilter(),
)
async def cmd_cleanup_whispers(message: Message, bot: Bot) -> None:
    """Owner-only очистка непрочитанных шепотов старше N дней."""
    if message.from_user is None or message.chat is None:
        return

    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer(CLEANUP_USAGE)
        return

    try:
        days = int(parts[1])
    except ValueError:
        await message.answer(
            "⛔ Количество дней должно быть целым числом.\n\n" + CLEANUP_USAGE
        )
        return
    if days < 1 or days > MAX_CLEANUP_DAYS:
        await message.answer(
            f"⛔ Количество дней должно быть от 1 до {MAX_CLEANUP_DAYS}.\n\n"
            + CLEANUP_USAGE
        )
        return

    try:
        conn = get_conn()
    except RuntimeError:
        await message.answer("⛔ База данных не инициализирована.")
        return

    try:
        rows = await repo.fetch_whispers_before(conn, days)
    except Exception:
        logger.exception("[CLEANUP WHISPERS] Ошибка выбора шепотов")
        await message.answer(
            "⛔ Не удалось получить список шепотов. Попробуйте позже."
        )
        return

    if not rows:
        await message.answer(
            f"✅ Непрочитанных шепотов старше {days} дн. нет."
        )
        return

    try:
        deleted_rows = await repo.delete_whispers_ids(
            conn, [int(row["id"]) for row in rows]
        )
    except Exception:
        logger.exception("[CLEANUP WHISPERS] Ошибка удаления записей из БД")
        await message.answer(
            "⛔ Не удалось удалить записи из БД. Попробуйте позже."
        )
        return

    deleted_messages = 0
    failed_messages = 0
    for row in rows:
        message_id = int(row["message_id"] or 0)
        if message_id <= 0:
            continue
        try:
            await bot.delete_message(
                chat_id=int(row["chat_id"]), message_id=message_id
            )
            deleted_messages += 1
        except TelegramBadRequest:
            logger.warning(
                "[CLEANUP WHISPERS] Сообщение %s в чате %s уже удалено "
                "или нельзя удалить",
                message_id,
                int(row["chat_id"]),
            )
            failed_messages += 1
        except Exception:
            logger.exception(
                "[CLEANUP WHISPERS] Ошибка удаления сообщения %s в чате %s",
                message_id,
                int(row["chat_id"]),
            )
            failed_messages += 1

    await message.answer(
        f"🧹 Очистка шепотов: найдено {len(rows)} старше {days} дн.\n"
        f"Удалено записей из БД: {deleted_rows}\n"
        f"Удалено сообщений в чате: {deleted_messages}\n"
        f"Не удалось удалить сообщений: {failed_messages}"
    )
    logger.info(
        "[CLEANUP WHISPERS] owner=%s days=%s found=%s deleted_rows=%s "
        "deleted_messages=%s failed_messages=%s",
        message.from_user.id,
        days,
        len(rows),
        deleted_rows,
        deleted_messages,
        failed_messages,
    )