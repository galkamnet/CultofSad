"""Синхронизация доступа к общему SQLite-соединению.

У бота одно соединение aiosqlite на весь процесс, а фоновые задачи
(`daily_archive_task`, `rest_registry_task`, авто-очистка) и хендлеры работают
параллельно. aiosqlite выполняет команды в одном потоке, но между `execute()`
и `commit()` управление может перейти другой корутине: её `BEGIN IMMEDIATE`
или коммит способны «прилипнуть» к чужой транзакции.

`db_lock()` даёт один asyncio.Lock на текущий event loop, которым
сериализуются границы транзакций: отдельные записи-хелперы и явные
`BEGIN IMMEDIATE`. Сетевые вызовы (Telegram API) выполняются строго после
коммита и lock не удерживают.
"""

from __future__ import annotations

import asyncio
import weakref

_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def db_lock() -> asyncio.Lock:
    """Lock для транзакций БД в текущем event loop (безопасен между тестами)."""
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _locks[loop] = lock
    return lock
