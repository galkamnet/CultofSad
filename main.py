"""Точка входа.

По умолчанию: инициализация БД и запуск polling бота.
Флаг --init-db сохраняет старое поведение Модуля 1 (только создать таблицы и выйти).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, Router
from aiogram.fsm.storage.memory import MemoryStorage

from config import settings
from database import close_db, create_tables, get_conn, init_db, seed_default_data
import repositories as repo
from handlers import admin_router, user_router
from admin_handlers import router as admin_panel_router
from broadcast_handlers import router as broadcast_router
from health_handlers import router as health_router
from health_monitor import get_health_monitor
from inactive_tickets import inactive_tickets_task
from inactive_tickets import router as inactive_router
from moderation_handlers import router as moderation_router
from norm_report import run_weekly_norm_report
from owner_handlers import router as owner_router
from pin_handlers import router as pin_router
from rp_handlers import router as rp_router
from shadow_handlers import router as shadow_router, shadow_task
from summons import summons_worker
from summons_handlers import router as summons_router
from trigger_handlers import TriggerMentionMiddleware, refresh_trigger_cache

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def _detach_router(router: Router) -> None:
    """Открепляет singleton-роутер от предыдущего Dispatcher (для тестов/пересборки)."""
    try:
        object.__setattr__(router, "_parent_router", None)
    except Exception:
        pass


def build_dispatcher() -> Dispatcher:
    """Собирает диспетчер с роутерами бота."""
    dispatcher = Dispatcher(storage=MemoryStorage())
    for router in (
        pin_router,
        owner_router,
        shadow_router,
        inactive_router,
        summons_router,
        admin_panel_router,
        broadcast_router,
        health_router,
        rp_router,
        moderation_router,
        admin_router,
        user_router,
    ):
        _detach_router(router)
        dispatcher.include_router(router)
    dispatcher.message.outer_middleware(TriggerMentionMiddleware())
    return dispatcher


async def daily_archive_task(bot: Bot) -> None:
    """Раз в 24 часа переносит старые закрытые тикеты в tickets_archive."""
    while True:
        try:
            archived_count = await repo.archive_old_tickets(
                get_conn(), settings.ticket_archive_days
            )
            if archived_count > 0:
                logger.info("[ARCHIVE] Moved %s tickets to archive.", archived_count)
                for owner_id in settings.owner_ids:
                    try:
                        await bot.send_message(
                            owner_id,
                            f"🗃️ Архивация: {archived_count} тикетов перенесено в архив.",
                        )
                    except Exception:
                        logger.warning("[ARCHIVE] owner notify failed", exc_info=True)
        except Exception:
            logger.exception("[ARCHIVE] archive run failed")
        await asyncio.sleep(86400)


# Москва: UTC+3 весь год (перехода на летнее время нет).
REPORT_TZ = timezone(timedelta(hours=3))
WEEKLY_REPORT_HOUR = 20
WEEKLY_REPORT_SUNDAY = 6  # weekday(): Monday=0 ... Sunday=6


def next_weekly_report_run(now: datetime) -> datetime:
    """Ближайший воскресный 20:00 (Москва) строго в будущем."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=REPORT_TZ)
    else:
        now = now.astimezone(REPORT_TZ)
    candidate = now.replace(
        hour=WEEKLY_REPORT_HOUR, minute=0, second=0, microsecond=0
    )
    days_until_sunday = (WEEKLY_REPORT_SUNDAY - now.weekday()) % 7
    candidate += timedelta(days=days_until_sunday)
    if candidate <= now:
        candidate += timedelta(days=7)
    return candidate


async def run_rest_registry_cycle(bot: Bot) -> None:
    """Одна итерация фоновой задачи реестра отдыхающих (раз в минуту).

    Порядок: чистка неактивных админов -> уведомления -> очистка истории.
    Отправка и запись в БД разделены: сетевой сбой инкрементирует attempts,
    сбой БД после успешной отправки не трогает attempts (запись повторится).
    """
    conn = get_conn()
    now = int(time.time())
    await repo.delete_rest_inactive_admin_records(conn)

    recipients = await repo.get_rest_recipients(conn)
    if not recipients:
        logger.warning(
            "[REST] Нет получателей (активные owner/co_owner и OWNER_IDS): "
            "просроченные активные записи помечены notified=1 без отправки"
        )
        await repo.mark_overdue_active_as_notified(conn, now)
    else:
        due_records = await repo.fetch_due_rest_records(
            conn, now, limit=repo.REST_DUE_BATCH
        )
        for row in due_records:
            record_id = int(row["id"])
            name = await repo.format_rest_admin_name(
                conn, int(row["admin_id"]), row["admin_name"]
            )
            text = (
                f"🟢 {name} вернулся из отдыха. "
                f"Причина: {repo.format_rest_reason_text(row['reason'])}"
            )
            delivery_error: str | None = None
            for chat_id in recipients:
                try:
                    await bot.send_message(chat_id, text, parse_mode="HTML")
                except Exception as exc:
                    if delivery_error is None:
                        delivery_error = str(exc) or exc.__class__.__name__
                    logger.warning(
                        "[REST] Ошибка отправки записи %s chat %s: %s",
                        record_id,
                        chat_id,
                        exc,
                    )
            if delivery_error is not None:
                try:
                    attempts = await repo.bump_rest_attempt(
                        conn, record_id, delivery_error
                    )
                except Exception:
                    # Сбой записи счётчика не должен останавливать цикл:
                    # запись останется notified=0 и повторится в следующем цикле.
                    logger.exception(
                        "[REST] Не удалось увеличить attempts для записи %s",
                        record_id,
                    )
                    continue
                if attempts >= repo.REST_MAX_ATTEMPTS:
                    logger.error(
                        "[REST] Запись %s перешла в ошибки доставки (attempts=%s)",
                        record_id,
                        attempts,
                    )
            else:
                try:
                    await repo.mark_rest_notified(conn, record_id, now)
                except Exception:
                    # DB fix failure: attempts/last_error не меняем,
                    # запись останется notified=0 и повторится в следующем цикле.
                    logger.exception(
                        "[REST] DB fix failure для записи %s: attempts не изменены",
                        record_id,
                    )
    await repo.cleanup_old_rest_records(conn, now)


async def rest_registry_task(bot: Bot) -> None:
    """Фоновая задача: проверка реестра раз в минуту."""
    while True:
        try:
            await run_rest_registry_cycle(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[REST] цикл упал")
        await asyncio.sleep(60)


async def weekly_norm_task(bot: Bot) -> None:
    """Раз в воскресенье в 20:00 (Москва) отправляет отчёт по норме.

    Задача живёт до остановки бота: любая ошибка внутри отчёта не должна
    убивать цикл, следующий запуск — на следующей неделе.
    """
    while True:
        now = datetime.now(REPORT_TZ)
        target = next_weekly_report_run(now)
        try:
            await asyncio.sleep((target - now).total_seconds())
            await run_weekly_norm_report(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[NORM] weekly report task failed")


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
        await refresh_trigger_cache(conn)
        bot = Bot(settings.bot_token)
        dispatcher = build_dispatcher()
        monitor = get_health_monitor()
        monitor.set_bot(bot)
        worker_task = monitor.register_task(
            "summons", summons_worker(bot), tick_interval=30.0
        )
        archive_task = monitor.register_task(
            "archive", daily_archive_task(bot), tick_interval=3600.0
        )
        norm_task = monitor.register_task(
            "norm", weekly_norm_task(bot), tick_interval=3600.0
        )
        rest_task = monitor.register_task(
            "rest", rest_registry_task(bot), tick_interval=60.0
        )
        inactive_task = monitor.register_task(
            "inactive", inactive_tickets_task(bot), tick_interval=900.0
        )
        shadow_bg_task = monitor.register_task(
            "shadow", shadow_task(bot), tick_interval=10.0
        )
        health_monitor_task = asyncio.create_task(
            monitor.run_periodic(bot, interval=300.0)
        )
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            logger.info("Бот запущен, начинаю polling…")
            await dispatcher.start_polling(
                bot,
                allowed_updates=["message", "callback_query"],
            )
        finally:
            worker_task.cancel()
            archive_task.cancel()
            norm_task.cancel()
            rest_task.cancel()
            inactive_task.cancel()
            shadow_bg_task.cancel()
            health_monitor_task.cancel()
            await asyncio.gather(
                worker_task,
                archive_task,
                norm_task,
                rest_task,
                inactive_task,
                shadow_bg_task,
                health_monitor_task,
                return_exceptions=True,
            )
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