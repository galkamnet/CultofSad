"""Логирование опросов обратной связи.

В лог пишем ticket_id и оценку, но НЕ tg_id пользователя: таблица feedback
и лог должны оставаться анонимными по идентификатору.
"""

from __future__ import annotations

import logging
from pathlib import Path

_LOGGER_NAME = "feedback"


def get_feedback_logger() -> logging.Logger:
    """Возвращает логгер с файловым обработчиком logs/feedback.log."""
    log_path = Path(__file__).resolve().parent / "logs" / "feedback.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    already_configured = any(
        isinstance(handler, logging.FileHandler)
        and Path(getattr(handler, "baseFilename", "")) == log_path
        for handler in logger.handlers
    )
    if not already_configured:
        handler = logging.FileHandler(log_path, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        )
        logger.addHandler(handler)

    return logger