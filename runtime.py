"""Живой контроль процесса: экстренный режим «технические работы» и возврат в штатный.

Почему не ``dp.stop_polling()``: остановка polling'а из обработчика оставляет
кнопку «▶️ Запустить бота» недоступной — новые колбэки просто не приходят, и
бот кажется выключенным. Поэтому polling продолжает работать всегда, а пауза —
это флаг: middleware отбрасывает все обновления от кроме владельца и
совладельца, фоновые воркеры на время паузы тоже ставятся на паузу, чтобы
«технические работы» не рассылали сообщения в группу.

Запуск снимает флаг и запускает воркеры снова; polling продолжает работать
в том же процессе. Полный рестарт процесса всё равно нужен после правок кода.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

logger = logging.getLogger("runtime")

DEFAULT_UPDATES = ("message", "edited_message", "callback_query")

_dispatcher: Any = None
_bot: Any = None
_worker_factory: Callable[[], list[asyncio.Task]] | None = None
_workers: list[asyncio.Task] = []
_paused: asyncio.Event | None = None


def bind(
    dispatcher: Any,
    bot: Any,
    *,
    worker_factory: Callable[[], list[asyncio.Task]] | None = None,
) -> None:
    """Фиксирует диспетчер/бота и создаёт события паузы в текущем event loop."""
    global _dispatcher, _bot, _worker_factory, _workers, _paused
    _dispatcher = dispatcher
    _bot = bot
    _worker_factory = worker_factory
    _workers = []
    _paused = asyncio.Event()
    logger.info("[RUNTIME] runtime привязан к диспетчеру")


def get_workers() -> list[asyncio.Task]:
    return list(_workers)


def get_bot() -> Any:
    """Бот, привязанный в runtime.bind (или None, если bind ещё не вызывался)."""
    return _bot


def start_workers() -> list[asyncio.Task]:
    """Запускает воркеры, если их нет или все завершились."""
    global _workers
    if _worker_factory is None:
        return list(_workers)
    if any(not task.done() for task in _workers):
        return list(_workers)
    _workers = list(_worker_factory() or [])
    logger.info("[RUNTIME] фоновые задачи запущены: %s", len(_workers))
    return list(_workers)


def _stop_workers() -> None:
    global _workers
    for task in _workers:
        task.cancel()
    _workers = []


async def stop_workers() -> None:
    global _workers
    tasks, _workers = _workers, []
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def request_stop() -> bool:
    """Включает технический режим: воркеры стопятся, polling продолжает работать.

    Возвращает True, если пауза только что запрошена. False, если бот уже
    в паузе или runtime ещё не привязан (в тестах/прямых вызовах).
    """
    if _paused is None or _paused.is_set():
        return False
    _paused.set()
    _stop_workers()
    logger.info(
        "[RUNTIME] технический режим: polling работает, сообщения пользователей игнорируются"
    )
    return True


def is_paused() -> bool:
    """True, во время технического режима (polling при этом работает)."""
    return _paused is not None and _paused.is_set()


def is_running() -> bool:
    """True, если бот принимает обновления (в т.ч. после запроса на запуск)."""
    return not is_paused()


def request_resume() -> bool:
    """Выходит из технического режима и запускает воркеры.

    False, если бот и так работает или runtime ещё не привязан.
    """
    if _paused is None or not _paused.is_set():
        return False
    _paused.clear()
    start_workers()
    logger.info("[RUNTIME] возврат в штатный режим")
    return True


async def polling_loop(
    dispatcher: Any,
    bot: Any,
    *,
    allowed_updates: tuple[str, ...] | list[str] = DEFAULT_UPDATES,
) -> None:
    """Держит polling: пауза/возобновление не перезапускают цикл.

    Функция возвращается только при отмене (SIGINT/штатное завершение); внешний
    ``run_bot`` в этом случае закрывает сессию и воркеры. Если polling сам
    завершился или упал — перезапускается, чтобы бот не остался молча живым.
    """
    if _paused is None:
        raise RuntimeError("runtime.bind() должен быть вызван до polling_loop()")
    updates = list(allowed_updates)
    start_workers()
    while True:
        try:
            await dispatcher.start_polling(
                bot,
                allowed_updates=updates,
                handle_signals=False,
                close_bot_session=False,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[RUNTIME] polling упал, перезапуск через 3 c")
            await asyncio.sleep(3)
            continue
        logger.warning("[RUNTIME] polling завершился вне остановки — перезапуск")
        await asyncio.sleep(2)