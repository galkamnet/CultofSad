"""Конфигурация приложения.

Читает переменные окружения из .env (файл рядом с main.py) и валидирует их
через Pydantic. Секреты в код не хардкодятся.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)

DEFAULT_CHANNEL_URL = "https://t.me/CU666LTssaDD"
# Служебный relay-канал CULT OF THE SAD (дефолт, если RELAY_CHANNEL_ID не задан в env).
DEFAULT_RELAY_CHANNEL_ID = -1005697738595
DEFAULT_RULES_POST_URL = "https://t.me/CULTOFTHESADER/3"
DEFAULT_SUPPORT_USERNAME = "@TEH33helL7bot"
DEFAULT_ADMIN_WEEKLY_MESSAGE_NORM = 200

# Часовой пояс для отображения сроков отдыха: Europe/Moscow (UTC+3, без перехода на летнее время).
OWNER_TIMEZONE = "Europe/Moscow"


def _admin_weekly_message_norm_from_env() -> int:
    """ADMIN_WEEKLY_MESSAGE_NORM: пусто/нечисло/<=0 -> дефолт 200."""
    raw_value = os.getenv("ADMIN_WEEKLY_MESSAGE_NORM", "").strip()
    if not raw_value:
        return DEFAULT_ADMIN_WEEKLY_MESSAGE_NORM
    try:
        parsed = int(raw_value)
    except ValueError:
        return DEFAULT_ADMIN_WEEKLY_MESSAGE_NORM
    return parsed if parsed > 0 else DEFAULT_ADMIN_WEEKLY_MESSAGE_NORM


# Еженедельная норма сообщений на администратора (читается из .env).
ADMIN_WEEKLY_MESSAGE_NORM: int = _admin_weekly_message_norm_from_env()

# Анти-спам тикетов (in-memory, сбрасывается при рестарте бота).
SPAM_MAX_TICKETS = 3
SPAM_WINDOW_MINUTES = 15
SPAM_BLOCK_DURATION_MINUTES = 60

# Авто-закрытие неактивных тикетов (последним ответил админ, пользователь молчит).
DEFAULT_INACTIVE_TICKET_DAYS = 5
DEFAULT_INACTIVE_TICKET_GRACE_HOURS = 72

# Мониторинг здоровья: порог размера БД для авто-алерта и кулдаун повторных алертов.
DEFAULT_HEALTH_DB_MAX_MB = 1000
DEFAULT_HEALTH_ALERT_COOLDOWN_MINUTES = 60


class Settings(BaseModel):
    """Валидированные настройки бота."""

    model_config = ConfigDict(extra="ignore")

    bot_token: str = Field(..., description="Токен бота из @BotFather")
    database_path: str = Field(default="./data/bot.db", description="Путь к локальному файлу SQLite")
    admin_group_id: int = Field(..., description="ID группы админов (например -1001234567890)")
    owner_ids: list[int] = Field(
        default_factory=list, description="ID владельцев, перечисленные через запятую"
    )
    channel_url: str = Field(
        default=DEFAULT_CHANNEL_URL, description="Ссылка на основной канал CULT OF THE SAD"
    )
    rules_post_url: str = Field(
        default=DEFAULT_RULES_POST_URL, description="Ссылка на пост с правилами сервиса"
    )
    support_username: str = Field(
        default=DEFAULT_SUPPORT_USERNAME,
        description="Username технической поддержки для подачи заявки в админы",
    )
    relay_channel_id: int | None = Field(
        default=None,
        description="ID служебного relay-канала для рассылок с Premium-контентом (RELAY_CHANNEL_ID)",
    )
    ticket_archive_days: int = Field(
        default=90,
        description="Возраст закрытых тикетов (дней), с которого начинается архивация (TICKET_ARCHIVE_DAYS)",
    )
    spam_max_tickets: int = Field(
        default=SPAM_MAX_TICKETS,
        description="Максимум тикетов за окно SPAM_WINDOW_MINUTES (SPAM_MAX_TICKETS)",
    )
    spam_window_minutes: int = Field(
        default=SPAM_WINDOW_MINUTES,
        description="Окно подсчёта тикетов для анти-спама, минуты (SPAM_WINDOW_MINUTES)",
    )
    spam_block_duration_minutes: int = Field(
        default=SPAM_BLOCK_DURATION_MINUTES,
        description="Блокировка новых тикетов при нарушении лимита, минуты (SPAM_BLOCK_DURATION_MINUTES)",
    )
    admin_weekly_message_norm: int = Field(
        default=ADMIN_WEEKLY_MESSAGE_NORM,
        description="Норма сообщений за неделю на администратора (ADMIN_WEEKLY_MESSAGE_NORM)",
    )
    inactive_ticket_days: int = Field(
        default=DEFAULT_INACTIVE_TICKET_DAYS,
        description="Срок молчания пользователя после ответа админа, дни (INACTIVE_TICKET_DAYS)",
    )
    inactive_ticket_grace_hours: int = Field(
        default=DEFAULT_INACTIVE_TICKET_GRACE_HOURS,
        description="Ожидание реакции владельцев до автозакрытия, часы (INACTIVE_TICKET_GRACE_HOURS)",
    )
    health_db_max_mb: int = Field(
        default=DEFAULT_HEALTH_DB_MAX_MB,
        description="Порог размера bot.db + WAL + SHM для авто-алерта, МБ (HEALTH_DB_MAX_MB)",
    )
    health_alert_cooldown_minutes: int = Field(
        default=DEFAULT_HEALTH_ALERT_COOLDOWN_MINUTES,
        description="Кулдаун повторных авто-алертов по одной проблеме, минуты (HEALTH_ALERT_COOLDOWN_MINUTES)",
    )

    @field_validator("bot_token")
    @classmethod
    def _token_not_placeholder(cls, value: str) -> str:
        value = value.strip()
        if not value or "your_bot_token_here" in value:
            raise ValueError("BOT_TOKEN не задан или остался плейсхолдером из .env.example")
        if any(ch.isspace() for ch in value):
            raise ValueError("BOT_TOKEN не должен содержать пробелы")
        parts = value.split(":")
        if len(parts) != 2 or not parts[0].isdigit() or len(parts[0]) < 5 or len(parts[1]) < 10:
            raise ValueError("BOT_TOKEN должен быть в формате Telegram: <bot_id>:<token>")
        return value

    @field_validator("admin_group_id")
    @classmethod
    def _admin_group_id_negative(cls, value: int) -> int:
        if not isinstance(value, int) or value >= 0:
            raise ValueError("ADMIN_GROUP_ID должен быть отрицательным ID группы/канала")
        return value

    @field_validator("channel_url", "rules_post_url", "support_username")
    @classmethod
    def _strip_welcome_links(cls, value: str, info: ValidationInfo) -> str:
        defaults = {
            "channel_url": DEFAULT_CHANNEL_URL,
            "rules_post_url": DEFAULT_RULES_POST_URL,
            "support_username": DEFAULT_SUPPORT_USERNAME,
        }
        return str(value).strip() or defaults.get(info.field_name or "", "")

    @field_validator("database_path")
    @classmethod
    def _database_path_not_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("DATABASE_PATH не должен быть пустым")
        return value

    @field_validator("owner_ids", mode="before")
    @classmethod
    def _parse_owner_ids(cls, value: object) -> list[int]:
        """Разбирает "123456789,987654321" в список целых без дублей."""
        if value is None or value == "":
            return []
        if isinstance(value, (list, tuple, set)):
            parsed = [int(item) for item in value]
        elif isinstance(value, str):
            parsed = [int(part) for part in value.replace(" ", "").split(",") if part]
        else:
            parsed = [int(value)]
        return list(dict.fromkeys(parsed))


def _relay_channel_id_from_env() -> int | None:
    """RELAY_CHANNEL_ID из env: не задан/пусто -> дефолтный канал; 0/нечисло -> None (выкл)."""
    raw_value = os.getenv("RELAY_CHANNEL_ID", "").strip()
    if not raw_value:
        return DEFAULT_RELAY_CHANNEL_ID
    try:
        parsed = int(raw_value)
    except ValueError:
        return None
    return parsed or None


def _ticket_archive_days_from_env() -> int:
    """TICKET_ARCHIVE_DAYS из env: пусто/нечисло/неположительное -> дефолт 90."""
    raw_value = os.getenv("TICKET_ARCHIVE_DAYS", "").strip()
    if not raw_value:
        return 90
    try:
        parsed = int(raw_value)
    except ValueError:
        return 90
    return parsed if parsed > 0 else 90


def _spam_counter_from_env(name: str, default: int) -> int:
    """Общий парсер счётчиков: пусто/нечисло/<1 -> default."""
    raw_value = os.getenv(name, "").strip()
    if not raw_value:
        return default
    try:
        parsed = int(raw_value)
    except ValueError:
        return default
    return parsed if parsed >= 1 else default


def load_settings() -> Settings:
    """Читает env и возвращает провалидированные настройки (падает с понятным текстом)."""
    missing = [
        name
        for name in ("BOT_TOKEN", "ADMIN_GROUP_ID")
        if not os.getenv(name, "").strip()
    ]
    if missing:
        raise RuntimeError(
            "Не заданы переменные окружения: " + ", ".join(missing) + ". "
            "Скопируйте .env.example в .env и заполните значения."
        )
    return Settings(
        bot_token=os.environ["BOT_TOKEN"],
        database_path=os.getenv("DATABASE_PATH", "./data/bot.db"),
        admin_group_id=int(os.environ["ADMIN_GROUP_ID"]),
        owner_ids=os.environ.get("OWNER_IDS", ""),
        channel_url=os.getenv("CHANNEL_URL", DEFAULT_CHANNEL_URL),
        rules_post_url=os.getenv("RULES_POST_URL", DEFAULT_RULES_POST_URL),
        support_username=os.getenv("SUPPORT_USERNAME", DEFAULT_SUPPORT_USERNAME),
        relay_channel_id=_relay_channel_id_from_env(),
        ticket_archive_days=_ticket_archive_days_from_env(),
        spam_max_tickets=_spam_counter_from_env("SPAM_MAX_TICKETS", SPAM_MAX_TICKETS),
        spam_window_minutes=_spam_counter_from_env("SPAM_WINDOW_MINUTES", SPAM_WINDOW_MINUTES),
        spam_block_duration_minutes=_spam_counter_from_env(
            "SPAM_BLOCK_DURATION_MINUTES", SPAM_BLOCK_DURATION_MINUTES
        ),
        admin_weekly_message_norm=ADMIN_WEEKLY_MESSAGE_NORM,
        inactive_ticket_days=_spam_counter_from_env(
            "INACTIVE_TICKET_DAYS", DEFAULT_INACTIVE_TICKET_DAYS
        ),
        inactive_ticket_grace_hours=_spam_counter_from_env(
            "INACTIVE_TICKET_GRACE_HOURS", DEFAULT_INACTIVE_TICKET_GRACE_HOURS
        ),
        health_db_max_mb=_spam_counter_from_env(
            "HEALTH_DB_MAX_MB", DEFAULT_HEALTH_DB_MAX_MB
        ),
        health_alert_cooldown_minutes=_spam_counter_from_env(
            "HEALTH_ALERT_COOLDOWN_MINUTES", DEFAULT_HEALTH_ALERT_COOLDOWN_MINUTES
        ),
    )


settings = load_settings()