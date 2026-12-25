"""Еженедельная HTML-сводка по администраторам (воскресенье 12:00 МСК).

Отчёт собирается по всем админам таблицы ``admins`` (включая неактивных)
за последние 7 дней: закрытые/принятые тикеты, ответы и среднее время ответа,
все сообщения (без фильтрации по типу), варны и суммарный отдых.

Отчёт отправляется только в ЛС владельцу из ``settings.owner_ids`` и не
сохраняется в БД. Если админов больше 10, отчёт разбивается на страницы-
сообщения с кнопкой «➡️ Следующие»; сами страницы хранятся в памяти,
чтобы не писать историю отчётов в БД.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import repositories as repo
from config import OWNER_TIMEZONE, settings
from database import get_conn

logger = logging.getLogger(__name__)
router = Router(name="weekly_report")

REPORT_HOUR = 12
REPORT_SUNDAY = 6  # weekday(): Monday=0 ... Sunday=6
PAGE_SIZE = 10
MAX_TEXT_LENGTH = 4096
CB_NEXT_PREFIX = "wrep:next:"

# Страницы отчёта не хранятся в БД, но кнопке «Следующие» нужен доступ
# к остальным страницам. Ключ — chat_id (ЛС владельца). После рестарта
# старая кнопка просто не найдёт список и ответит, что отчёт устарел.
_PENDING_PAGES: dict[int, list[str]] = {}


def _report_tz() -> ZoneInfo | timezone:
    """tz Europe/Moscow из конфига; фолбэк UTC+3, если нет tzdata."""
    try:
        return ZoneInfo(OWNER_TIMEZONE)
    except Exception:  # pragma: no cover - только при отсутствии tzdata
        return timezone(timedelta(hours=3))


def _as_msk(value: datetime) -> datetime:
    """Приводит время к Europe/Moscow; naive считается московским."""
    tz = _report_tz()
    if value.tzinfo is None:
        return value.replace(tzinfo=tz)
    return value.astimezone(tz)


def _plural_ru(count: int, one: str, few: str, many: str) -> str:
    """Русское число: 1 день / 2 дня / 5 дней."""
    value = abs(int(count))
    if value % 100 in (11, 12, 13, 14):
        return many
    if value % 10 == 1:
        return one
    if 2 <= value % 10 <= 4:
        return few
    return many


def format_duration(seconds: int) -> str:
    """Суммарное время в «N дней/часов»; 0 -> «0 дней»."""
    days, remainder = divmod(max(0, int(seconds)), 86400)
    hours = remainder // 3600
    parts: list[str] = []
    if days:
        parts.append(f"{days} {_plural_ru(days, 'день', 'дня', 'дней')}")
    if hours:
        parts.append(f"{hours} {_plural_ru(hours, 'час', 'часа', 'часов')}")
    return " ".join(parts) if parts else "0 дней"


def _admin_display_name(admin: dict[str, Any]) -> str:
    """@username, иначе тег админа (он же ник в БД), иначе «Пользователь»."""
    username = str(admin.get("telegram_username") or "").strip().lstrip("@")
    if username:
        return username
    tag = str(admin.get("display_tag") or "").strip().lstrip("@#")
    return tag or "Пользователь"


def _is_inactive(admin: dict[str, Any]) -> bool:
    """Нет сообщений и действий за период — админ неактивен."""
    return int(admin.get("messages_count") or 0) == 0 and int(
        admin.get("actions_count") or 0
    ) == 0


def _admin_block(admin: dict[str, Any]) -> str:
    """Один блок админа в HTML (имя экранировано)."""
    name = html.escape(_admin_display_name(admin), quote=False)
    lines = [f"<b>👤 @{name}</b>"]

    if _is_inactive(admin):
        lines.append("❌ Нет активности за неделю")
    else:
        lines.append(
            f"🎫 Тикеты: {int(admin.get('closed_tickets') or 0)} закрыто / "
            f"{int(admin.get('taken_tickets') or 0)} принято"
        )
        average = admin.get("avg_response_minutes")
        average_text = "—" if average is None else f"{float(average):g} мин"
        lines.append(
            f"⏱️ Ответы: {int(admin.get('replies_count') or 0)} шт. | "
            f"Ср. время: {average_text}"
        )
        lines.append(f"💬 Сообщения: {int(admin.get('messages_count') or 0)} всего")
        norm = int(admin.get("norm") or 0)
        norm_messages = int(admin.get("norm_messages") or 0)
        if norm > 0:
            emoji = "🟢" if norm_messages >= norm else "🔴"
            lines.append(f"🎯 Норма: {norm_messages}/{norm} {emoji}")
        lines.append(f"⚠️ Варны: {int(admin.get('warnings_count') or 0)} выдано")

    lines.append(f"🛌 Отдых: {format_duration(int(admin.get('rest_seconds') or 0))}")
    return "\n".join(lines)


def _sort_admins(admins: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Сначала активные (по объёму сообщений), затем неактивные по имени."""

    def key(admin: dict[str, Any]) -> tuple[int, int, int, str]:
        return (
            1 if _is_inactive(admin) else 0,
            -int(admin.get("messages_count") or 0),
            -int(admin.get("taken_tickets") or 0),
            str(admin.get("display_tag") or "").lower(),
        )

    return sorted(admins, key=key)


def _render_page(header: str, chunk: Sequence[dict[str, Any]]) -> str:
    lines = [header, ""]
    lines.extend(_admin_block(admin) for admin in chunk)
    return "\n\n".join(lines)


def build_weekly_pages(
    admins: Sequence[dict[str, Any]],
    *,
    now: datetime | None = None,
    page_size: int = PAGE_SIZE,
    summary_line: str | None = None,
) -> list[str]:
    """Собирает страницы отчёта (по 10 админов) с заголовком и периодом.

    Если страница превышает лимит Telegram, размер страницы уменьшается
    (10 -> 5 -> 3 -> 2 -> 1), поэтому 4096 символов не превышается.
    """
    moment = _as_msk(now or datetime.now(_report_tz()))
    start = moment - timedelta(days=7)
    header = (
        "<b>📊 Недельная сводка по команде</b>\n"
        f"<i>Период: {start:%d.%m} - {moment:%d.%m}</i>"
    )

    ordered = _sort_admins(admins)
    if not ordered:
        return [f"{header}\n\nАдминистраторы не найдены."]

    for size in (max(1, int(page_size)), 5, 3, 2, 1):
        pages = [
            _render_page(header, ordered[index : index + size])
            for index in range(0, len(ordered), size)
        ]
        if all(len(page) <= MAX_TEXT_LENGTH for page in pages):
            if summary_line:
                pages[-1] = pages[-1].rstrip() + "\n\n" + summary_line
            return pages

    # Страховка: один админ на страницу (для аномально длинных данных).
    pages = [_render_page(header, [admin]) for admin in ordered]
    if summary_line and pages:
        pages[-1] = pages[-1].rstrip() + "\n\n" + summary_line
    return pages


def _next_page_keyboard(next_page: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➡️ Следующие",
                    callback_data=f"{CB_NEXT_PREFIX}{next_page}",
                )
            ]
        ]
    )


def next_weekly_report_run(now: datetime | None = None) -> datetime:
    """Ближайший воскресный 12:00 по Europe/Moscow строго в будущем."""
    tz = _report_tz()
    moment = _as_msk(now or datetime.now(tz))
    candidate = moment.replace(
        hour=REPORT_HOUR, minute=0, second=0, microsecond=0
    )
    candidate += timedelta(days=(REPORT_SUNDAY - moment.weekday()) % 7)
    if candidate <= moment:
        candidate += timedelta(days=7)
    return candidate


async def run_weekly_admin_report(
    bot: Bot,
    *,
    now: datetime | None = None,
) -> bool:
    """Собирает и отправляет отчёт владельцу(ам). Возвращает True при доставке.

    В БД ничего не пишется: только отправка. При частичной ошибке отправки
    отчёт будет повторён на следующем запуске (флага нет по design).
    """
    moment = _as_msk(now or datetime.now(_report_tz()))
    start_utc = (moment - timedelta(days=7)).astimezone(timezone.utc).replace(
        tzinfo=None
    )
    end_utc = moment.astimezone(timezone.utc).replace(tzinfo=None)

    conn = get_conn()
    try:
        admins = await repo.get_admins_weekly_report(conn, start_utc, end_utc)
    except Exception:
        logger.exception("[WEEKLY-REPORT] не удалось собрать данные за неделю")
        return False

    norm = int(settings.admin_weekly_message_norm)
    for admin in admins:
        admin["norm"] = norm
        admin["norm_messages"] = await repo.get_admin_norm_count(
            conn, int(admin["admin_id"]), now=moment
        )
    active_admins = [admin for admin in admins if int(admin.get("is_active") or 0)]
    done = sum(1 for admin in active_admins if int(admin["norm_messages"]) >= norm)
    summary_line = f"Норму выполнили: {done} из {len(active_admins)} админов."
    pages = build_weekly_pages(admins, now=moment, summary_line=summary_line)
    recipients = [int(tg_id) for tg_id in settings.owner_ids]
    if not recipients:
        logger.warning("[WEEKLY-REPORT] OWNER_IDS пуст — отчёт не отправлен")
        return False

    delivered = 0
    for tg_id in recipients:
        _PENDING_PAGES[tg_id] = pages
        markup = _next_page_keyboard(2) if len(pages) > 1 else None
        try:
            # Первая страница отправляется сразу; остальные — по кнопке
            # «➡️ Следующие», чтобы отчёт не заваливал ЛС сообщениями.
            await bot.send_message(
                tg_id,
                pages[0],
                parse_mode="HTML",
                reply_markup=markup,
            )
            delivered += 1
        except Exception:
            logger.exception("[WEEKLY-REPORT] отправка отчёта владельцу %s failed", tg_id)
    return delivered > 0


async def weekly_admin_report_task(bot: Bot) -> None:
    """Фоновая задача: раз в воскресенье в 12:00 (МСК) отправляет отчёт."""
    while True:
        now = datetime.now(_report_tz())
        target = next_weekly_report_run(now)
        try:
            await asyncio.sleep((target - now).total_seconds())
            await run_weekly_admin_report(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[WEEKLY-REPORT] weekly report task failed")


@router.callback_query(F.data.startswith(CB_NEXT_PREFIX))
async def weekly_report_next(callback: CallbackQuery, bot: Bot) -> None:
    """Кнопка «➡️ Следующие»: отправляет следующую страницу новым сообщением.

    Страница на текущем сообщении убирается, чтобы цепочка не разветвлялась.
    """
    message = callback.message
    if message is None:
        await callback.answer("Отчёт недоступен.", show_alert=True)
        return

    data = callback.data or ""
    if not data.startswith(CB_NEXT_PREFIX):
        await callback.answer()
        return
    try:
        target = int(data[len(CB_NEXT_PREFIX) :])
    except ValueError:
        await callback.answer()
        return

    pages = _PENDING_PAGES.get(message.chat.id)
    if not pages or not 1 <= target <= len(pages):
        await callback.answer(
            "Страница отчёта устарела. Дождитесь следующей.",
            show_alert=True,
        )
        return

    try:
        await bot.send_message(
            message.chat.id,
            pages[target - 1],
            parse_mode="HTML",
        )
    except Exception:
        logger.exception("[WEEKLY-REPORT] не удалось отправить страницу %s", target)
        await callback.answer("Не удалось открыть страницу.", show_alert=True)
        return

    try:
        await bot.edit_message_reply_markup(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reply_markup=None,
        )
    except Exception:
        # Кнопка может исчезнуть сама или сообщение быть удаленым —
        # на навигацию это не влияет.
        logger.debug("[WEEKLY-REPORT] не удалось снять кнопку со страницы %s", target - 1)

    await callback.answer()