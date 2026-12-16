"""Обратная совместимость: единая панель живёт в handlers.owner_dashboard."""

import handlers.owner_dashboard as _owner_dashboard
from handlers.owner_dashboard import router  # noqa: F401

# `import *` не переэкспортирует приватные помощники (_alive, _cb_prepared и т.п.),
# а они импортируются из этого модуля другими хендлерами.
globals().update(
    {
        key: value
        for key, value in vars(_owner_dashboard).items()
        if not key.startswith("__")
    }
)