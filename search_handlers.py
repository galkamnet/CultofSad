"""Глобальный поиск по переписке тикетов и выгрузка результата в .txt."""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, Message

import repositories as repo
from config import settings
from database import get_conn
from middleware import ADMIN_ROLES, IsAdminCommandAllowed
from states import SearchFlow
from utils import _field

logger = logging.getLogger(__name__)

router = Router(name="search")

SEARCH_LIMIT = 200


async def _can_use_search(message: Message) -> bool:
    """Проверяет active admin/co_owner/owner по БД или OWNER_IDS."""
    user = message.from_user
    if user is None:
        return False
    try:
        owner_ids = {int(item) for item in settings.owner_ids}
    except (TypeError, ValueError):
        owner_ids = set()
    if int(user.id) in owner_ids:
        return True
    try:
        conn = get_conn()
    except RuntimeError:
        return False
    admin = await repo.get_admin_by_tg_id(conn, int(user.id))
    return bool(
        admin is not None
        and _field(admin, "role") in ADMIN_ROLES
        and _field(admin, "is_active", 1)
    )


def _keyword_variants(keyword: str) -> list[str]:
    """Варианты регистра для LIKE.

    SQLite LIKE не учитывает регистр кириллицы, поэтому добавляем
    нижний/верхний/заглавный варианты; для ASCII LIKE всё равно
    срабатывает независимо от регистра.
    """
    base = keyword.strip()
    variants = [base, base.casefold(), base.upper(), base.title()]
    return list(dict.fromkeys(variant for variant in variants if variant))


def _like_pattern(value: str) -> str:
    """Экранирует LIKE-волшебные символы, чтобы искались буквально."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def _search_rows(conn: Any, keyword: str) -> list[Any]:
    variants = _keyword_variants(keyword)
    conditions = " OR ".join(
        "(COALESCE(m.text, '') LIKE ? ESCAPE '\\' "
        "OR COALESCE(m.caption, '') LIKE ? ESCAPE '\\')"
        for _ in variants
    )
    params: list[Any] = []
    for variant in variants:
        pattern = _like_pattern(variant)
        params.extend((pattern, pattern))
    params.append(SEARCH_LIMIT)

    sql = f"""
        SELECT
            m.id,
            m.ticket_id,
            m.sender_type,
            m.sender_admin_id,
            m.sender_tag_snapshot,
            m.text,
            m.caption,
            m.created_at,
            u.username AS user_username,
            a.display_tag AS admin_tag
        FROM messages AS m
        JOIN tickets AS t ON t.id = m.ticket_id
        JOIN users AS u ON u.id = t.user_id
        LEFT JOIN admins AS a ON a.id = m.sender_admin_id
        WHERE m.is_deleted = 0
          AND m.sender_type IN ('user', 'admin')
          AND ({conditions})
        ORDER BY m.created_at DESC, m.id DESC
        LIMIT ?
    """
    cursor = await conn.execute(sql, params)
    try:
        return await cursor.fetchall()
    finally:
        await cursor.close()


def _format_created_at(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value)).strftime("%d.%m.%Y %H:%M")
        except (OverflowError, OSError, ValueError):
            return "—"
    text = str(value).strip()
    if not text:
        return "—"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed.strftime("%d.%m.%Y %H:%M")
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            continue
    return text[:16]


def _sender_name(row: Any) -> str:
    if str(row["sender_type"]) == "user":
        username = str(row["user_username"] or "").lstrip("@")
        return username or "Пользователь"
    return str(row["admin_tag"] or row["sender_tag_snapshot"] or "Админ")


def _message_text(row: Any) -> str:
    text = row["text"]
    if text is None or not str(text).strip():
        text = row["caption"] or ""
    # Одна строка на результат, чтобы формат файла оставался стабильным.
    return " ".join(str(text).replace("\r\n", "\n").replace("\r", "\n").splitlines())


def _build_line(row: Any) -> str:
    return (
        f'[{_format_created_at(row["created_at"])}] '
        f'| Тикет #{int(row["ticket_id"])} | '
        f'Имя: {_sender_name(row)} | '
        f'Текст: "{_message_text(row)}"'
    )


def _safe_filename_keyword(keyword: str) -> str:
    cleaned: list[str] = []
    for char in keyword.strip():
        if char in '\\/:*?"<>|' or ord(char) < 32:
            cleaned.append("_")
        else:
            cleaned.append(char)
    result = "".join(cleaned).strip().strip(" .")
    if not result:
        result = "keyword"
    return result[:120].rstrip(" .") or "keyword"


def _write_report(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def _run_search(message: Message, keyword: str, bot: Bot) -> None:
    try:
        conn = get_conn()
        rows = await _search_rows(conn, keyword)
    except Exception:
        logger.exception("Ошибка поиска по запросу %r", keyword)
        await message.answer("Не удалось выполнить поиск. Попробуйте позже.")
        return

    if not rows:
        await message.answer(f'По запросу "{keyword}" ничего не найдено')
        return

    filename = (
        f"search_{_safe_filename_keyword(keyword)}_"
        f"{datetime.now().strftime('%d-%m-%Y_%H-%M')}.txt"
    )
    tmpdir = Path(tempfile.mkdtemp(prefix="cult_search_"))
    path = tmpdir / filename
    try:
        lines = [_build_line(row) for row in rows[:SEARCH_LIMIT]]
        await asyncio.to_thread(_write_report, path, lines)
        data = await asyncio.to_thread(path.read_bytes)
        await bot.send_document(
            chat_id=message.chat.id,
            document=BufferedInputFile(data, filename=filename),
        )
    except Exception:
        logger.exception("Не удалось подготовить или отправить поисковый файл")
        await message.answer(
            "Не удалось подготовить файл с результатами. Попробуйте позже."
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@router.message(Command("search"), IsAdminCommandAllowed())
async def search_command(
    message: Message,
    bot: Bot,
    state: FSMContext,
) -> None:
    if not await _can_use_search(message):
        await message.answer("Нет доступа к поиску.")
        return

    parts = (message.text or "").split(maxsplit=1)
    keyword = parts[1].strip() if len(parts) > 1 else ""
    if not keyword:
        await state.set_state(SearchFlow.waiting_keyword)
        await message.answer("Введите ключевое слово для поиска.")
        return

    await state.clear()
    await _run_search(message, keyword, bot)


@router.message(
    StateFilter(SearchFlow.waiting_keyword),
    F.text,
    ~F.text.startswith("/"),
    ~F.text.regexp(
        r"(?i)^(варн|пред|предупреждение|мут|заткнуть|бан|изгнать|кик|"
        r"размут|размутить|разбан|разбанить|убрать варн|снять варн)\b"
    ),
)
async def search_waiting_keyword(
    message: Message,
    bot: Bot,
    state: FSMContext,
) -> None:
    if not await _can_use_search(message):
        await state.clear()
        await message.answer("Нет доступа к поиску.")
        return

    keyword = (message.text or "").strip()
    if not keyword:
        await message.answer("Введите ключевое слово для поиска.")
        return

    await state.clear()
    await _run_search(message, keyword, bot)