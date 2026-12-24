"""Хендлеры бота.

Пакет сохраняет прежний плоский API модуля handlers.py:
`from handlers import admin_router, user_router, ...` продолжает работать.
Внутри: `_legacy` — ядро бота, `dashboard_admin` — панель администратора
(/dashboard, «одно живое сообщение» в админ-группе).
"""

from ._legacy import *  # noqa: F401,F403
from ._legacy import _admin_can_access_ticket  # noqa: F401
from ._legacy import _admin_reply_prefix  # noqa: F401
from ._legacy import _display_name  # noqa: F401
from ._legacy import _is_file_too_big  # noqa: F401
from ._legacy import _sanitize_display_tag  # noqa: F401
from ._legacy import _ticket_card_text  # noqa: F401
from ._legacy import _user_name_prefix  # noqa: F401
from ._legacy import _send_content  # noqa: F401
from .dashboard_admin import router as dashboard_router  # noqa: F401
from content import extract_message_content, send_content as _send_content  # noqa: F401