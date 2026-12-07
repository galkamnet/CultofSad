"""Точка входа.

По умолчанию: инициализация БД и запуск polling бота.
Флаг --init-db сохраняет старое поведение Модуля 1 (только создать таблицы и выйти).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage

from config import settings
from database import close_db, create_tables, init_db, seed_default_data
from handlers import admin_router, user_router
from admin_handlers import router as admin_panel_router
from moderation_handlers import router as moderation_router
from owner_handlers import router as owner_router
from rp_handlers import router as rp_router
from summons import summons_worker
from summons_handlers import router as summons_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def build_dispatcher() -> Dispatcher:
    """Собирает диспетчер с роутерами бота."""
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(owner_router)
    dispatcher.include_router(summons_router)
    dispatcher.include_router(admin_panel_router)
    dispatcher.include_router(rp_router)
    dispatcher.include_router(moderation_router)
    dispatcher.include_router(admin_router)
    dispatcher.include_router(user_router)
    return dispatcher


async def run_init_db() -> None:
    """Только проверяет/создаёт схему БД и завершается (режим Модуля 1)."""
    conn = await init_db()
    try:
        await create_tables(conn)
        await seed_default_data(conn)
    finally:
        await close_db()
    print(f"Database initialized successfully at {settings.database_path}. Ready for bot logic.")


async def run_bot() -> None:
    """Инициализирует БД и запускает polling."""
    conn = await init_db()
    try:
        await create_tables(conn)
        await seed_default_data(conn)
        bot = Bot(settings.bot_token)
        dispatcher = build_dispatcher()
        worker_task = asyncio.create_task(summons_worker(bot))
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            logger.info("Бот запущен, начинаю polling…")
            await dispatcher.start_polling(
                bot,
                allowed_updates=["message", "callback_query"],
            )
        finally:
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
            await bot.session.close()
    finally:
        await close_db()


async def main(*, init_db_only: bool = False) -> None:
    if init_db_only:
        await run_init_db()
    else:
        await run_bot()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CULT OF THE SAD support bot")
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="Только создать таблицы БД и выйти (без polling)",
    )
    args = parser.parse_args()
    try:
        asyncio.run(main(init_db_only=args.init_db))
    except KeyboardInterrupt:
        logger.info("Остановлено пользователем")
    except Exception:
        logging.exception("Бот завершился с ошибкой")
        sys.exit(1)