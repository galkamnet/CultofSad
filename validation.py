"""Предотвращающая валидация сообщений перед созданием тикета.

Блокируются только два случая:
1. сообщение состоит исключительно из эмодзи/смайликов;
2. в сообщении меньше трёх непробельных символов.

Текст сообщения в лог не пишется — только факт блокировки и причина.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

LOG_DIR = Path(__file__).resolve().parent / "logs"
LOG_PATH = LOG_DIR / "validation.log"

MIN_TEXT_LENGTH = 3

Reason = Literal["emoji_only", "too_short"]


logger = logging.getLogger("validation")


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Результат проверки сообщения."""

    is_valid: bool
    reason: Reason | None = None

    def __bool__(self) -> bool:
        return self.is_valid


BLOCKED_MESSAGE_TEXT = (
    "Пожалуйста, опиши свою ситуацию чуть подробнее. "
    "Одно слово или смайлики не помогут мне понять, как тебя поддержать. "
    "Напиши, что именно случилось?"
)

# Единичные кодпойнты эмодзи, модификаторов тона кожи, вариационных
# селекторов, ZWJ и ключевых символов. Строки, полностью состоящие из
# этих символов, считаются «только смайликами».
_EMOJI_CHARS = re.compile(
    "["
    "\u00a9\u00ae\u203c\u2049\u2122\u2139"
    "\u3030\u303d\u3297\u3299"
    "\u2194-\u2199\u21a9-\u21aa"
    "\u231a-\u231b\u2328\u23cf\u23e9-\u23f3\u23f8-\u23fa"
    "\u24c2"
    "\u25aa-\u25ab\u25b6\u25c0\u25fb-\u25fe"
    "\u2600-\u2605\u2607-\u2612\u2614-\u2685"
    "\u2690-\u2697\u2699-\u269b\u26b0-\u26b1\u26c4-\u2705"
    "\u2708-\u2712\u2714\u2716\u271d\u2728\u274c\u274e"
    "\u2753-\u2755\u2757\u2763\u2764"
    "\u2795-\u2797\u27a1\u27b0\u27bf"
    "\u2b1b-\u2b1c\u2b50\u2b55"
    "\U0001F000-\U0001F0FF"
    "\U0001F10D-\U0001F10F"
    "\U0001F12F"
    "\U0001F16C-\U0001F171"
    "\U0001F17E-\U0001F17F"
    "\U0001F18E"
    "\U0001F191-\U0001F19A"
    "\U0001F1AD-\U0001F1E5"
    "\U0001F1E6-\U0001F1FF"
    "\U0001F201-\U0001F251"
    "\U0001F300-\U0001F320"
    "\U0001F32D-\U0001F335"
    "\U0001F337-\U0001F37C"
    "\U0001F37E-\U0001F393"
    "\U0001F3A0-\U0001F3CA"
    "\U0001F3CF-\U0001F3D3"
    "\U0001F3E0-\U0001F3F0"
    "\U0001F3F4"
    "\U0001F3F8-\U0001F43E"
    "\U0001F440"
    "\U0001F442-\U0001F4FC"
    "\U0001F4FF-\U0001F53D"
    "\U0001F54B-\U0001F54E"
    "\U0001F550-\U0001F567"
    "\U0001F57A"
    "\U0001F595-\U0001F596"
    "\U0001F5A4"
    "\U0001F5FB-\U0001F64F"
    "\U0001F680-\U0001F6C5"
    "\U0001F6CC-\U0001F6CF"
    "\U0001F6D0-\U0001F6D2"
    "\U0001F6D5-\U0001F6D6"
    "\U0001F6D7-\U0001F6DA"
    "\U0001F6E0-\U0001F6E2"
    "\U0001F6E5-\U0001F6E7"
    "\U0001F6EB-\U0001F6EC"
    "\U0001F6F0"
    "\U0001F6F3-\U0001F6F5"
    "\U0001F6F7-\U0001F6FF"
    "\U0001F774-\U0001F77F"
    "\U0001F7D5-\U0001F7FF"
    "\U0001F80C-\U0001F80F"
    "\U0001F848-\U0001F84F"
    "\U0001F85A-\U0001F85F"
    "\U0001F88C-\U0001F88F"
    "\U0001F8AE-\U0001F8FF"
    "\U0001F90C-\U0001F93A"
    "\U0001F93C-\U0001F945"
    "\U0001F947-\U0001F9FF"
    "\U0001FA70-\U0001FA7C"
    "\U0001FA80-\U0001FA89"
    "\U0001FA8F-\U0001FAC6"
    "\U0001FACE-\U0001FADC"
    "\U0001FADF-\U0001FAE9"
    "\U0001FAF0-\U0001FAF8"
    # модификаторы: тон кожи, вариационные селекторы, ZWJ, keycap, теги
    "\uFE00-\uFE0F"
    "\u200D"
    "\u20E3"
    "\U0001F3FB-\U0001F3FF"
    "\U000E0020-\U000E007F"
    "]"
)

_WHITESPACE_RE = re.compile(r"\s+")

# Keycap-эмодзи: цифра/#/* + необязательный вариационный селектор + U+20E3.
_KEYCAP_SEQUENCE_RE = re.compile(r"[0-9#*]\uFE0F?\u20E3")


def _compact(text: str) -> str:
    """Убирает все пробельные символы, чтобы их не считать в длине."""
    return _WHITESPACE_RE.sub("", text)


def is_emoji_only(text: str) -> bool:
    """True, если в строке нет букв/цифр и есть хотя бы один эмодзи."""
    compacted = _compact(text)
    if not compacted:
        return False
    # Keycap-последовательности содержат цифру, которую нельзя считать
    # буквой/цифрой текста, поэтому вынимаем их заранее.
    without_keycaps = _KEYCAP_SEQUENCE_RE.sub("", compacted)
    if not without_keycaps:
        return True
    # Каждый кодпойнт должен принадлежать классу эмодзи. Проверяем по
    # символам, потому что регексп-класс описывает один кодпойнт.
    return all(_EMOJI_CHARS.fullmatch(char) for char in without_keycaps)


def validate_message_text(text: str) -> ValidationResult:
    """Проверяет текст до создания тикета.

    Возвращает ``ValidationResult(True)`` для допустимых сообщений и
    ``ValidationResult(False, reason)`` для блокировок. Состояние FSM
    при блокировке не меняется — хендлер остаётся в ожидании сообщения.
    """
    if is_emoji_only(text):
        return ValidationResult(False, "emoji_only")
    if len(_compact(text)) < MIN_TEXT_LENGTH:
        return ValidationResult(False, "too_short")
    return ValidationResult(True)


def log_validation_blocked(user_id: int, reason: str) -> None:
    """Пишет в logs/validation.log факт блокировки без текста сообщения."""
    logger.info("blocked user_id=%s reason=%s", user_id, reason)


def _configure_logger() -> None:
    if logger.handlers:
        return
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    except OSError:
        # Лог не должен ломать работу бота; молча не пишем, но и не падаем.
        logger.addHandler(logging.NullHandler())
    logger.propagate = False


_configure_logger()