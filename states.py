"""FSM-состояния для создания тикета."""

from aiogram.fsm.state import State, StatesGroup


class TicketCreation(StatesGroup):
    """Состояния пошагового создания обращения."""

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
