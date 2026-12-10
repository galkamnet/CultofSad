"""FSM-состояния для создания тикета."""

from aiogram.fsm.state import State, StatesGroup


class TicketCreation(StatesGroup):
    """Состояния пошагового создания обращения."""

    selecting_category = State()
    waiting_message = State()


class OwnerPanel(StatesGroup):
    """Состояния inline-панели владельца."""

    waiting_admin_tg_id = State()
    waiting_admin_tag = State()
    waiting_admin_role = State()
    waiting_new_tag = State()
    waiting_category_name = State()
    waiting_category_slug = State()
    waiting_category_rename = State()


class OwnerStatsMenu(StatesGroup):
    """Состояние меню статистики администрации."""

    menu = State()


class AdminPanelStates(StatesGroup):
    """Состояния панели обычного администратора."""

    waiting_reply_text = State()


class BroadcastStates(StatesGroup):
    """Состояния создания рассылки владельцем."""

    confirming_audience = State()
    composing_content = State()
    previewing = State()


class MentionTriggerStates(StatesGroup):
    """Состояния добавления триггера-упоминания в панели владельца."""

    waiting_tag = State()
    choosing_admin = State()
    confirming = State()


class RestFlow(StatesGroup):
    """Состояния реестра отдыхающих (только ЛС)."""

    choosing_admin = State()
    waiting_reason = State()
    waiting_term = State()
    edit_reason = State()
    edit_term = State()
    edit_both_reason = State()
    edit_both_term = State()
