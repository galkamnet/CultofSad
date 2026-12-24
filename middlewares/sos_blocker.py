"""«Жёсткий блок» режима технических работ (SOS).

Мидлваря вешается на ``dispatcher.update`` — корневой наблюдатель, который
вызывается для ЛЮБОГО типа апдейта (message, edited_message, callback_query,
chat_member, pre_checkout_query и т.д.) до роутеров и до всех прочих
мидлварей. Поэтому событие не может «просочиться» в хендлеры, а другие
мидлвари (триггеры, meeting, lock_chat) не успеют ответить раньше блока.

Менеджеры (owner/co_owner из БД или OWNER_IDS) проходят насквозь. Обычному
пользователю при активном SOS первое сообщение получает одно ЛС-
уведомление, следующие — тишина до истечения кулдауна (5 минут): событие
при этом всё равно блокируется.

Флаг состояния — единственный: ``runtime.is_paused()``. Его читают и
мидлваря, и хендлеры панели (они же вызывают request_stop/request_resume),
поэтому «разные переменные» невозможны by design.

Fail-closed: любая ошибка внутри блокировки (БД, Telegram, обёртка события)
отбрасывает событие, а не пропускает его в хендлеры.

Важно про регистрацию: aiogram передаёт в мидлварю на ``dp.update`` сам
``Update``, а на суб-наблюдателях (``dp.message`` и т.п.) — конкретное
событие (``Message``, ``CallbackQuery``...). Мидлваря умеет обе формы, но
правильное место регистрации — ``dp.update``: тогда она получает ровно
``Update`` и перехватывает все типы апдейтов, а не только сообщения.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import (
    CallbackQuery,
    InlineQuery,
    Message,
    Update,
    User,
)

import repositories as repo
from config import settings
from database import get_conn
from runtime import get_bot, is_paused
from sos_manager import check_and_send_sos_notify
from utils import _field

logger = logging.getLogger("sos_blocker")

Handler = Callable[..., Awaitable[Any]]

MANAGEMENT_ROLES = {"owner", "co_owner"}
_OWNER_ENV_IDS = frozenset(int(user_id) for user_id in settings.owner_ids)


# Поля Update, которые несут от пользователя. Проверяем по порядку: в апдейте
# всегда максимум одно из них, но список нужен, чтобы покрыть все типы событий.
_USER_EVENT_ATTRS = (
    "message",
    "edited_message",
    "callback_query",
    "inline_query",
    "chosen_inline_result",
    "pre_checkout_query",
    "shipping_query",
    "poll_answer",
    "chat_member",
    "my_chat_member",
    "chat_join_request",
    "message_reaction",
    "message_reaction_count",
    "business_message",
    "edited_business_message",
)


def _update_user(update: Update) -> User | None:
    """Вернуть автора апдейта, если он есть; иначе None (канал/сервис)."""
    for attr in _USER_EVENT_ATTRS:
        event = getattr(update, attr, None)
        user = getattr(event, "from_user", None)
        if user is not None:
            return user
    return None


def _message_event(update: Update) -> Message | None:
    return update.message or update.edited_message


def _is_callback(update: Update) -> bool:
    return update.callback_query is not None


# События, которые aiogram может передать мидлваре, если её случайно
# повесят на конкретный наблюдатель вместо dp.update.
# (В aiogram 3.34 edited_message — это Message с edit_date, отдельного
# класса EditedMessage нет.)
_EVENT_TO_UPDATE_FIELD = (
    (Message, "message"),
    (CallbackQuery, "callback_query"),
    (InlineQuery, "inline_query"),
)

# Текст ошибки для платёжных запросов: они обязаны получить ответ, иначе
# Telegram висит 10 секунд и показывает клиенту обрыв соединения.
PAYMENT_ERROR_TEXT = "Бот временно недоступен из-за технических работ. Попробуйте позже."


def _as_update(event: Any) -> Update | None:
    """Приводит событие к ``Update``, если мидлваря вешена не на ``dp.update``.

    Возвращает ``None`` для неизвестных типов — такие события блокируются
    (fail-closed), а не пропускаются.
    """
    if isinstance(event, Update):
        return event
    for cls, field in _EVENT_TO_UPDATE_FIELD:
        if isinstance(event, cls):
            # update_id не важен: событие уже пришло от Telegram, id нужен
            # только для логов/дебага, а не для маршрутизации.
            return Update(update_id=0, **{field: event})
    return None


async def _answer_payment_query_error(answer: Callable[..., Awaitable[Any]]) -> None:
    """Отвечает на pre_checkout_query/shipping_query ошибкой (обязательный протокол)."""
    try:
        await answer(ok=False, error_message=PAYMENT_ERROR_TEXT)
    except Exception:
        logger.debug("[SOS] не удалось закрыть платёжный запрос", exc_info=True)


async def _can_manage(user_id: int) -> bool:
    """True для OWNER_IDS или админа с ролью owner/co_owner в БД."""
    if user_id in _OWNER_ENV_IDS:
        return True
    try:
        conn = get_conn()
    except RuntimeError:
        return False
    try:
        admin = await repo.get_admin_by_tg_id(conn, user_id)
    except Exception:
        logger.exception("[SOS] не удалось проверить роль в БД")
        return False
    return bool(admin is not None and str(_field(admin, "role")) in MANAGEMENT_ROLES)


class SosBlockerMiddleware(BaseMiddleware):
    """Блокирует всё, кроме менеджеров; обычным пользователям — ЛС и тишина."""

    async def __call__(
        self,
        handler: Handler,
        event: Any,
        data: dict[str, Any],
    ) -> Any:
        if not is_paused():
            return await handler(event, data)

        update = _as_update(event)
        if update is None:  # pragma: no cover — защита от нестандартного события
            logger.warning(
                "[SOS] неизвестный тип события %s — событие отброшено",
                type(event).__name__,
            )
            return None

        user = _update_user(update)
        if user is None:
            # Сообщение от имени чата (анонимный админ) блокируем: в ЛС
            # писать некому, а пропускать его при SOS нельзя.
            message = _message_event(update)
            if isinstance(message, Message) and message.from_user is None:
                logger.info(
                    "[SOS] заблокировано анонимное сообщение chat=%s",
                    message.chat.id,
                )
                return None
            # Сервисные апдейты без пользователя (посты каналов и т.п.) —
            # не пользовательский ввод, пропускаем.
            return await handler(event, data)

        if await _can_manage(user.id):
            return await handler(event, data)

        message = _message_event(update)

        # Платёжные запросы нельзя просто «выбросить»: без ответа Telegram
        # висит 10 с и показывает клиенту ошибку. Отвечаем явной ошибкой.
        if update.pre_checkout_query is not None:
            await _answer_payment_query_error(update.pre_checkout_query.answer)
            logger.info("[SOS] заблокирован pre_checkout_query user_id=%s", user.id)
            return None
        if update.shipping_query is not None:
            await _answer_payment_query_error(update.shipping_query.answer)
            logger.info("[SOS] заблокирован shipping_query user_id=%s", user.id)
            return None

        # Правка сообщения не уведомляем: иначе правка = лишнее ЛС.
        if message is not None and getattr(message, "edit_date", None) is not None:
            logger.debug("[SOS] пропущена правка сообщения от %s", user.id)
            return None

        bot: Any = data.get("bot") or get_bot()
        if bot is None:  # pragma: no cover — bot всегда приходит в data
            logger.error("[SOS] в data нет bot, событие пропущено")
            return None

        try:
            # Кнопку гасим пустым answer, иначе на ней висит спиннер. Текста
            # не показываем: пользователь узнаёт о причинах из ЛС-уведомления.
            callback = update.callback_query
            if callback is not None:
                try:
                    await callback.answer()
                except Exception:
                    logger.debug("[SOS] не удалось закрыть callback", exc_info=True)

            # Уведомление в ЛС — только для сообщений и нажатий кнопок, чтобы
            # не спамить в ЛС на chat_member/inline_query и прочие сервисные события.
            notified = (
                await check_and_send_sos_notify(user.id, bot)
                if message is not None or _is_callback(update)
                else False
            )
        except Exception:
            # Fail-closed: любая ошибка внутри блокировки не должна
            # пропускать событие в хендлеры.
            logger.exception("[SOS] ошибка при блокировке, событие отброшено")
            return None

        # Этот лог — основной способ проверить вживую, что блок работает:
        # notified=True — уведомление ушло, False — кулдаун ещё идёт.
        logger.info(
            "[SOS] заблокировано %s user_id=%s notified=%s",
            type(event).__name__,
            user.id,
            notified,
        )
        return None


# Один экземпляр на процесс: его регистрируют на dp.update в main.build_dispatcher.
SOS_BLOCKER = SosBlockerMiddleware()