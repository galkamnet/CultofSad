"""Умные уведомления о технических работах (SOS) и их кулдаун.

Модуль отвечает за хранение «когда пользователю последний раз писали в ЛС»
в SQLite. Хранилище — единственное соединение бота (``database.get_conn``),
новое подключение не создаётся, поэтому данные переживают перезапуск процесса.

Кулдаун (по умолчанию 5 минут) — компромисс: пользователь узнаёт о
технических работах, но не получает поток сообщений, пока они идут.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from aiogram.exceptions import TelegramForbiddenError

from database import get_conn
from runtime import get_bot

logger = logging.getLogger("sos_manager")

#: Интервал между уведомлениями одним пользователем (секунды).
SOS_COOLDOWN_SECONDS = 300

#: Текст, который приходит в ЛС при включённом режиме технических работ.
SOS_NOTICE_TEXT = "⚠️ Технические работы. Бот временно не отвечает."


def now_epoch() -> int:
    """Текущее время в секундах от эпохи (то же, что хранится в БД)."""
    return int(time.time())


async def get_sos_last_notify(user_id: int) -> Optional[int]:
    """Возвращает метку времени последнего уведомления или ``None``, если не было.

    :raises RuntimeError: если БД не инициализирована (``init_db()`` не вызывался).
    """
    conn = get_conn()
    cursor = await conn.execute(
        "SELECT last_notify FROM sos_cooldowns WHERE user_id = ?",
        (int(user_id),),
    )
    try:
        row = await cursor.fetchone()
    finally:
        await cursor.close()
    if row is None:
        return None
    return int(row[0])


async def set_sos_notify(user_id: int, timestamp: Optional[int] = None) -> int:
    """Записывает метку последнего уведомления (INSERT OR REPLACE).

    :param timestamp: метка в секундах от эпохи; по умолчанию — текущее время.
    :return: записанная метка.
    :raises RuntimeError: если БД не инициализирована.
    """
    value = now_epoch() if timestamp is None else int(timestamp)
    conn = get_conn()
    await conn.execute(
        "INSERT INTO sos_cooldowns (user_id, last_notify) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET "
        "last_notify = excluded.last_notify, "
        "updated_at = CURRENT_TIMESTAMP",
        (int(user_id), value),
    )
    await conn.commit()
    return value


async def send_sos_notice(bot: Any, user_id: int) -> bool:
    """Шлёт ЛС-уведомление. False = не доставлено (закрыты ЛС/ошибка сети)."""
    try:
        await bot.send_message(user_id, SOS_NOTICE_TEXT)
        return True
    except TelegramForbiddenError:
        # Закрыты ЛС, пользователь заблокировал бота, бот не может начать диалог.
        logger.info(
            "[SOS] уведомление user_id=%s недоступно: закрыты ЛС/блокировка", user_id
        )
        return False
    except Exception as exc:
        # Не логируем str(exc): в тексте ошибки Telegram может быть chat_id.
        logger.info(
            "[SOS] уведомление user_id=%s не доставлено: %s",
            user_id,
            type(exc).__name__,
        )
        return False


async def check_and_send_sos_notify(user_id: int, bot: Any = None) -> bool:
    """Уведомляет пользователя, если истёк кулдаун; всегда фиксирует метку.

    :param bot: клиент Telegram; если не передан — бот из ``runtime.bind()``.
    :return: True — уведомление доставлено, False — тишина (кулдаун идёт) или
        доставка не удалась. В обоих случаях метка времени записывается, чтобы
        бот не пытался отправить снова на следующем сообщении.
    """
    if bot is None:
        bot = get_bot()
    if bot is None:
        logger.error("[SOS] bot не привязан, уведомление не отправлено")
        return False

    try:
        last_notify = await get_sos_last_notify(user_id)
    except RuntimeError:
        logger.warning("[SOS] БД не инициализирована, уведомление не отправлено")
        return False

    now = now_epoch()
    if last_notify is not None and now - last_notify < SOS_COOLDOWN_SECONDS:
        return False

    delivered = await send_sos_notice(bot, user_id)
    try:
        await set_sos_notify(user_id, now)
    except Exception:
        logger.exception("[SOS] не удалось сохранить кулдаун user_id=%s", user_id)
    logger.info(
        "[SOS] уведомление user_id=%s delivered=%s last=%s",
        user_id,
        delivered,
        last_notify,
    )
    return delivered