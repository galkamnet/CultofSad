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
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
)

from announce import router as announce_router
from config import settings
from handlers.dashboard_admin import router as dashboard_admin_router
from handlers.moderation_commands import (
    register_commands,
    router as moderation_commands_router,
)
from handlers.natural_moderation import router as natural_moderation_router
from handlers.group_dashboard import router as group_dashboard_router
from handlers.owner_dashboard import router as dashboard_router
from handlers.weekly_report import router as weekly_report_router
from handlers.weekly_report import weekly_admin_report_task
from handlers.triggers import (
    AdminTriggerMiddleware,
    router as triggers_router,
)
from database import close_db, create_tables, get_conn, init_db, seed_default_data
import repositories as repo
import runtime
from dnd_handlers import dnd_expiry_task, router as dnd_router
from feedback_handlers import router as feedback_router
from handlers import admin_router, sync_ticket_card_keyboards, user_router
from help_handlers import router as help_router
from meeting import MeetingActivityMiddleware, meeting_worker, router as meeting_router
from middlewares.sos_blocker import SOS_BLOCKER
from sos_manager import SOS_COOLDOWN_SECONDS
from admin_handlers import router as admin_panel_router
from admin_shift_panel import router as admin_shift_panel_router
from broadcast_handlers import router as broadcast_router
from health_handlers import router as health_router
from lock_chat_handlers import LockBlockMiddleware, router as lock_chat_router
from health_monitor import get_health_monitor
from hotkeys import router as hotkeys_router
from inactive_tickets import inactive_tickets_task
from inactive_tickets import router as inactive_router
from schedule_handlers import router as schedule_router
from resources_handlers import router as resources_router
from priority import priority_escalation_task
from norm_report import run_weekly_norm_report
from owner_handlers import router as owner_router
from pin_handlers import router as pin_router
from rp_handlers import router as rp_router
from search_handlers import router as search_router
from shadow_handlers import router as shadow_router, shadow_task
from rewards_handlers import router as rewards_router
from summons import summons_worker
from summons_handlers import router as summons_router
from training import registry as training_registry
from training import router as training_router
from trigger_handlers import TriggerMentionMiddleware, refresh_trigger_cache
from whisper_handlers import router as whisper_router, whisper_expiry_task

# Регистрируем публичные хендлеры модерации (/warn, /mute, /ban и синонимы).
# Работают только в группе (фильтр IsGroupChat), ЛС-версии не регистрируются.
register_commands(moderation_commands_router)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Некоторые модули (health_monitor) добавляют свои обработчики в root при импорте,
# из-за чего basicConfig ниже может не создать консольный обработчик — тогда
# бот работает, но молчит в консоли. Добавляем stderr-вывод явно, если его нет.
_root_logger = logging.getLogger()
if not any(
    isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)
    for handler in _root_logger.handlers
):
    _console = logging.StreamHandler()
    _console.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    _root_logger.addHandler(_console)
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
    routers = (
        moderation_commands_router,
        lock_chat_router,
        dashboard_router,
        group_dashboard_router,
        weekly_report_router,
        whisper_router,
        rewards_router,
        announce_router,
        triggers_router,
        help_router,
        resources_router,
        hotkeys_router,
        pin_router,
        feedback_router,
        owner_router,
        shadow_router,
        inactive_router,
        summons_router,
        meeting_router,
        admin_panel_router,
        admin_shift_panel_router,
        schedule_router,
        broadcast_router,
        health_router,
        dnd_router,
        search_router,
        rp_router,
        natural_moderation_router,
        admin_router,
        training_router,
        user_router,
    )
    # Технический режим — самый внешний слой, ДО всех роутеров и мидлварей.
    # Вешаем на dp.update (корневой наблюдатель), а не на message/callback:
    # так перехватывается любой тип апдейта, и событие приходит как Update,
    # что совпадает с ожиданиями мидлвари. Регистрация на суб-наблюдателях
    # передавала бы Message/CallbackQuery и роняла блокировку AttributeError.
    dispatcher.update.outer_middleware(SOS_BLOCKER)
    logger.info(
        "[SOS] жёсткий блок включён: dp.update -> SosBlockerMiddleware, кулдаун=%s c",
        SOS_COOLDOWN_SECONDS,
    )

    for router in routers:
        _detach_router(router)
        dispatcher.include_router(router)
    dispatcher.message.outer_middleware(LockBlockMiddleware())
    dispatcher.message.outer_middleware(AdminTriggerMiddleware())
    dispatcher.message.outer_middleware(TriggerMentionMiddleware())
    dispatcher.message.outer_middleware(MeetingActivityMiddleware())
    return dispatcher


async def _sync_ticket_cards_safe(bot: Bot) -> None:
    """Одноразово обновляет клавиатуры существующих карточек (кнопка «История»)."""
    try:
        await sync_ticket_card_keyboards(bot, get_conn())
    except Exception:
        logger.exception("[HISTORY] Не удалось обновить клавиатуры карточек")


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


def _spawn_workers(bot: Bot) -> list[asyncio.Task]:
    """Создаёт все фоновые задачи. Отдельно, чтобы их можно было перезапустить."""
    monitor = get_health_monitor()
    return [
        monitor.register_task(
            "summons", summons_worker(bot), tick_interval=30.0
        ),
        monitor.register_task(
            "archive", daily_archive_task(bot), tick_interval=3600.0
        ),
        monitor.register_task(
            "norm", weekly_norm_task(bot), tick_interval=3600.0
        ),
        monitor.register_task(
            "weekly_admin_report",
            weekly_admin_report_task(bot),
            tick_interval=3600.0,
        ),
        monitor.register_task(
            "rest", rest_registry_task(bot), tick_interval=60.0
        ),
        monitor.register_task(
            "dnd", dnd_expiry_task(bot), tick_interval=300.0
        ),
        monitor.register_task(
            "inactive", inactive_tickets_task(bot), tick_interval=900.0
        ),
        monitor.register_task(
            "whispers", whisper_expiry_task(bot), tick_interval=60.0
        ),
        monitor.register_task(
            "priority_escalation", priority_escalation_task(bot), tick_interval=60.0
        ),
        monitor.register_task(
            "shadow", shadow_task(bot), tick_interval=10.0
        ),
        monitor.register_task(
            "meeting", meeting_worker(bot), tick_interval=30.0
        ),
        asyncio.create_task(monitor.run_periodic(bot, interval=300.0)),
        asyncio.create_task(_sync_ticket_cards_safe(bot)),
    ]


def _merge_command_lists(
    default: list[BotCommand], private: list[BotCommand]
) -> list[BotCommand]:
    """Склеивает списки команд без дублей и гарантирует /panel."""
    merged = list(private)
    seen = {command.command for command in merged}
    for command in default:
        if command.command not in seen:
            merged.append(command)
            seen.add(command.command)
    if "panel" not in seen:
        merged.append(
            BotCommand(command="panel", description="Панель управления (только ЛС)")
        )
    return merged


async def _sync_panel_command(bot: Bot) -> None:
    """Держит /panel в списке команд для ЛС и по умолчанию."""
    try:
        default = await bot.get_my_commands(scope=BotCommandScopeDefault()) or []
        private = await bot.get_my_commands(scope=BotCommandScopeAllPrivateChats()) or []
        merged = _merge_command_lists(default, private)
        await bot.set_my_commands(merged, scope=BotCommandScopeDefault())
        await bot.set_my_commands(merged, scope=BotCommandScopeAllPrivateChats())
        logger.info("[CMDS] /panel в списке команд (%d команд)", len(merged))
    except Exception:
        logger.exception("[CMDS] Не удалось обновить список команд (/panel)")


async def run_bot() -> None:
    """Инициализирует БД и запускает polling."""
    conn = await init_db()
    try:
        await create_tables(conn)
        await seed_default_data(conn)
        try:
            await training_registry.load_all()
        except Exception:
            logger.exception("Не удалось загрузить статусы стажёров в память")
        await refresh_trigger_cache(conn)
        bot = Bot(settings.bot_token)
        await _sync_panel_command(bot)
        dispatcher = build_dispatcher()
        monitor = get_health_monitor()
        monitor.set_bot(bot)
        runtime.bind(dispatcher, bot, worker_factory=lambda: _spawn_workers(bot))
        runtime.start_workers()
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            logger.info("Бот запущен, начинаю polling…")
            await runtime.polling_loop(dispatcher, bot)
        finally:
            await runtime.stop_workers()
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