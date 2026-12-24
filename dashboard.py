"""Обратная совместимость: панель администратора живёт в handlers.dashboard_admin."""

from handlers.dashboard_admin import *  # noqa: F401,F403
from handlers.dashboard_admin import router  # noqa: F401