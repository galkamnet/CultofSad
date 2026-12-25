"""FSM-состояния для создания тикета."""

from aiogram.fsm.state import State, StatesGroup


class TicketCreation(StatesGroup):
    """Состояния пошагового создания обращения."""

    selecting_category = State()
    waiting_message = State()


class OwnerPanel(StatesGroup):
    """Состояния inline-панели владельца."""

    waiting_admin_username = State()
    waiting_new_tag = State()
    waiting_category_name = State()
    waiting_category_slug = State()
    waiting_category_rename = State()


class OwnerStatsMenu(StatesGroup):
    """Состояние меню статистики администрации."""

    menu = State()


class ScheduleSetup(StatesGroup):
    """Интерактивное расписание администратора (/set_schedule)."""

    choosing_day = State()
    waiting_intervals = State()


class AdminPanelStates(StatesGroup):
    """Состояния панели обычного администратора."""

    waiting_reply_text = State()


class TransferFlow(StatesGroup):
    """Пошаговый /transfer: сначала кому, затем причина."""

    waiting_target = State()
    waiting_reason = State()


class AwardFlow(StatesGroup):
    """Ввод причины награды после /award @user без текста."""

    waiting_reason = State()


class FeedbackStates(StatesGroup):
    """Состояния опроса после закрытия тикета."""

    waiting_comment = State()


class ResourcesStates(StatesGroup):
    """Состояния закрытой библиотеки ресурсов (/resources)."""

    waiting_content = State()


class HotkeyStates(StatesGroup):
    """Состояния меню персональных горячих клавиш (/hotkeys, только ЛС)."""

    waiting_trigger = State()
    waiting_content = State()
    editing_content = State()
    editing_trigger = State()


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


class SearchFlow(StatesGroup):
    """Состояния глобального поиска по переписке тикетов."""

    waiting_keyword = State()


class MeetingSetup(StatesGroup):
    """Пошаговый ввод параметров совещания (ЛС инициатора)."""

    waiting_topic = State()
    waiting_time = State()


class AnnouncementFlow(StatesGroup):
    """Ввод текста объявления /announce."""

    waiting_announce_text = State()


class ShiftFlow(StatesGroup):
    """Управление дежурством: тег, длительность и причина окончания."""

    waiting_tag = State()
    choosing_duration = State()
    choosing_end_reason = State()


class AddAdminFlow(StatesGroup):
    """Добавление нового администратора."""

    waiting_username = State()
    choosing_role = State()
    confirming = State()


class DeleteAdminFlow(StatesGroup):
    """Удаление администратора с подтверждением."""

    confirming = State()


class DashboardStates(StatesGroup):
    """Единая панель управления в админ-группе («одно живое сообщение»).

    FSM-ключ aiogram MemoryStorage — (chat_id, user_id), поэтому два админа
    в одной группе работают в разных сессиях. Состояния ожидания Reply всегда
    хранят panel_message_id, чтобы ввод принимался только ответом на панель.
    """

    main = State()
    hotkey_list = State()
    hotkey_new_trigger = State()
    hotkey_new_content = State()
    hotkey_edit_trigger = State()
    hotkey_edit_content = State()
    notes_list = State()
    notes_new = State()
    schedule_days = State()
    schedule_intervals = State()
    admin_add_username = State()
    admin_role = State()
    settings_value = State()
    my_tag_new = State()
    triggers_list = State()
    trigger_new_word = State()
    trigger_new_type = State()
    trigger_new_target = State()