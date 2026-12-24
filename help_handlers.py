"""Справка для администраторов и переход в личные сообщения.

- /help в админ-группе (и в ЛС) показывает актуальный список команд;
  под сообщением — кнопка «Перейти в ЛС» (deep link).
- Команды, доступные только в ЛС, в группе не выполняются: бот отвечает
  пояснением и той же кнопкой перехода.
- Deep link ?start=help_group открывает ЛС и приветствует админа.

Списки DM_COMMANDS и GROUP_COMMANDS задают, какие команды работают только
в ЛС и какие можно выполнять в группе. Авто-перенаправление использует
DM_COMMANDS, а тест проверяет, что справка разбита ровно по этим спискам.
"""

from __future__ import annotations

import logging
import re

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import settings
from middleware import IsAdminCommandAllowed

logger = logging.getLogger(__name__)

router = Router(name="help")

HELP_PAYLOAD = "help_group"
HELP_CALLBACK = "help:dm"

# Команды, которые в админ-группе не выполняются и требуют ЛС.
DM_COMMANDS = frozenset(
    {
        "add",  # алиас /hotkey
        "add_admin",
        "add_hotkey",
        "ban",
        "ban_admin",
        "clear_schedule",
        "cleanup_whispers",
        "del_admin",
        "del_hotkey",
        "feedback_bad",
        "feedback_stats",
        "health",
        "hotkey",
        "hotkeys",
        "list_admins",
        "mute",
        "my_norm",
        "panel",
        "panel_admin",
        "resources",
        "set_cats",
        "set_schedule",
        "team_norm",
        "unban",
        "unblock_spam",
        "unmute",
        "unwarn",
        "warn",
    }
)

# Команды, которые можно выполнять в админ-группе (часть из них также работает в ЛС).
GROUP_COMMANDS = frozenset(
    {
        "announce",
        "call",
        "dashboard",
        "dnd",
        "dnd_off",
        "grad",
        "list",
        "meeting",
        "meeting_end",
        "owner_stats",
        "pin",
        "search",
        "train",
        "unpin",
    }
)

_COMMAND_TOKEN_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@\w+)?$")


HELP_TEXT = (
    "📘 СПРАВКА ДЛЯ АДМИНОВ\n\n"
    "📱 ТОЛЬКО В ЛИЧНЫХ СООБЩЕНИЯХ (ЛС):\n"
    "Напишите боту лично — в группе эти команды не выполняются.\n\n"
    "• /hotkey — создать шаблон ответа\n"
    "• /hotkeys — управление шаблонами\n"
    "• /add_hotkey, /add — быстрое создание/обновление шаблона\n"
    "• /del_hotkey — удалить шаблон по триггеру\n"
    "• /set_schedule — настроить рабочее расписание\n"
    "• /clear_schedule — сбросить расписание\n"
    "• /resources — библиотека ресурсов\n"
    "• /feedback_stats, /feedback_bad — статистика и негативные отзывы "
    "(owner/co_owner)\n"
    "• /panel_admin — устарел, используйте новую панель в группе\n"
    "• /my_norm — ваша норма по недельной норме\n"
    "• /list_admins, /add_admin @username, /del_admin, /set_cats — состав и права "
    "администраторов\n"
    "• /panel — панель владельца (тот же экран, что /dashboard; ввод Reply)\n"
    "• /warn, /unwarn, /mute, /unmute, /ban, /unban, /ban_admin, "
    "/unblock_spam — модерация (owner/co_owner)\n"
    "• /team_norm — недельная норма сообщений (owner/co_owner)\n"
    "• /cleanup_whispers N — удалить непрочитанные шепоты старше N дней (owner)\n"
    "• /health — отчёт здоровья бота (owner/co_owner)\n\n"
    "💬 МОЖНО ИСПОЛЬЗОВАТЬ В ГРУППЕ:\n"
    "Работают прямо в админ-группе (часть также доступна в ЛС).\n\n"
    "• /list — статус админов (в группе — только свободные)\n"
    "• /call — срочный созыв (owner/co_owner)\n"
    "• /announce — объявление всем активным админам в ЛС (owner/co_owner; работает и в ЛС)\n"
    "• /meeting [минуты] [тема] — совещание со всеми админами, кнопка присутствия (owner/co_owner)\n"
    "• /meeting_end — завершить совещание и отправить выжимки отсутствующим\n"
    "• /search — поиск по тикетам\n"
    "• /dnd 1h|30m|2h, /dnd_off — режим «Не беспокоить» и выключение\n"
    "• /owner_stats — сводка команды (owner/co_owner)\n"
    "• /train, /grad — назначить/снять стажёра (owner/co_owner)\n"
    "• /pin, /unpin — закрепление сообщения (нужен Reply, owner/co_owner)\n"
    "• /dashboard — панель администратора (Reply-ввод в группе)\n\n"
    "На карточке тикета: 🟢🟡🔴 — приоритет, 📚 — библиотека, ℹ️ — история, "
    "✅ — закрытие, 🚨 — созыв.\n\n"
    "💡 НАВИГАЦИЯ:\n"
    "Если написать ЛС-команду здесь, бот подскажет перейти в ЛС.\n"
    "Нажмите кнопку ниже, чтобы открыть диалог с ботом."
)

_usernames: dict[int, str] = {}


def _command_of(text: str | None) -> str | None:
    """Возвращает имя команды без '/' и '@username' или None."""
    if not text:
        return None
    match = _COMMAND_TOKEN_RE.match(text.strip().split(maxsplit=1)[0])
    return match.group(1).lower() if match else None


def redirect_keyboard(username: str) -> InlineKeyboardMarkup:
    """Кнопка перехода в ЛС через deep link (Telegram сам откроет чат)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🤖 Перейти в ЛС",
                    url=f"https://t.me/{username}?start={HELP_PAYLOAD}",
                )
            ]
        ]
    )


async def bot_username(bot: Bot) -> str:
    """Username бота (кэшируется, чтобы не звать getMe на каждое нажатие)."""
    key = id(bot)
    cached = _usernames.get(key)
    if cached:
        return cached
    try:
        me = await bot.get_me()
    except Exception:
        logger.debug("Не удалось получить username бота", exc_info=True)
        return ""
    username = getattr(me, "username", "") or ""
    if username:
        _usernames[key] = username
    return username


async def help_keyboard(bot: Bot) -> InlineKeyboardMarkup | None:
    """Кнопка перехода в ЛС или None, если username бота недоступен."""
    username = await bot_username(bot)
    return redirect_keyboard(username) if username else None


def is_dm_only_group_command(message: Message) -> bool:
    """Команда, которая в админ-группе должна быть перенаправлена в ЛС.

    Ответы на карточки тикетов не считаются командами: там текст может начинаться
    с '/', но это содержание ответа, а не директивный ввод.
    """
    if message.chat is None or int(message.chat.id) != int(settings.admin_group_id):
        return False
    if message.reply_to_message is not None:
        return False
    return _command_of(message.text) in DM_COMMANDS


def is_help_deep_link(message: Message) -> bool:
    """Deep link ?start=help_group (возможно с @username у бота)."""
    parts = (message.text or "").strip().split()
    if len(parts) < 2:
        return False
    return _command_of(parts[0]) == "start" and parts[1].lower() == HELP_PAYLOAD


@router.message(Command("help"), IsAdminCommandAllowed())
async def cmd_help(message: Message, bot: Bot) -> None:
    """Справка администраторам: в группе — с кнопкой перехода в ЛС."""
    in_group = (
        message.chat is not None
        and int(message.chat.id) == int(settings.admin_group_id)
    )
    keyboard = await help_keyboard(bot) if in_group else None
    await message.answer(HELP_TEXT, reply_markup=keyboard, parse_mode=None)


@router.message(is_dm_only_group_command)
async def redirect_dm_only(message: Message, bot: Bot) -> None:
    """В группе не выполняет ЛС-команды, а предлагает кнопку перехода."""
    command = _command_of(message.text) or ""
    # Модерация работает только публично, в группе. Продолжаем обработку,
    # чтобы команда дошла до moderation_commands_router.
    if command.lower() in (
        "warn", "пред", "варн", "предупреждение",
        "unwarn",
        "mute", "мут",
        "unmute",
        "ban", "бан", "изгнать", "кик",
        "unban", "ban_admin",
    ):
        return
    keyboard = await help_keyboard(bot)
    await message.reply(
        f"⚠️ /{command} работает только в личных сообщениях.\n"
        "Нажмите кнопку ниже, чтобы перейти.\n"
        "Если чат с ботом ещё не открыт, Telegram предложит его запустить.",
        reply_markup=keyboard,
        parse_mode=None,
    )


@router.message(is_help_deep_link, IsAdminCommandAllowed())
async def start_from_group(message: Message) -> None:
    """Приветствие в ЛС после перехода из админ-группы."""
    await message.answer(
        "Привет! Вы перешли из группы. Здесь можно выполнять внутренние команды.\n\n"
        "В ЛС доступны, например: /hotkeys — шаблоны, /resources — библиотека, "
        "/feedback_stats — отзывы (owner/co_owner), /dashboard — панель в группе.\n\n"
        "📘 Полная справка — по кнопке ниже.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📘 Полная справка", callback_data=HELP_CALLBACK)]
            ]
        ),
    )


@router.callback_query(F.data == HELP_CALLBACK, IsAdminCommandAllowed())
async def show_help_callback(callback: CallbackQuery) -> None:
    """Показывает полную справку из ЛС."""
    await callback.answer()
    if callback.message is None:
        return
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(HELP_TEXT, parse_mode=None)
            return
        except TelegramAPIError:
            pass
    await callback.message.answer(HELP_TEXT, parse_mode=None)