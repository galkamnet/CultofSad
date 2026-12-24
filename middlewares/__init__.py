"""Middleware для обработки входящих обновлений Telegram."""

from .sos_blocker import SOS_BLOCKER, SosBlockerMiddleware

__all__ = ["SOS_BLOCKER", "SosBlockerMiddleware"]