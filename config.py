"""Конфигурация приложения.

Читает переменные окружения из .env (файл рядом с main.py) и валидирует их
через Pydantic. Секреты в код не хардкодятся.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, field_validator

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)


class Settings(BaseModel):
    """Валидированные настройки бота."""

    model_config = ConfigDict(extra="ignore")

    bot_token: str = Field(..., description="Токен бота из @BotFather")
    database_path: str = Field(default="./data/bot.db", description="Путь к локальному файлу SQLite")
    admin_group_id: int = Field(..., description="ID группы админов (например -1001234567890)")
    owner_ids: list[int] = Field(
        default_factory=list, description="ID владельцев, перечисленные через запятую"
    )

    @field_validator("bot_token")
    @classmethod
    def _token_not_placeholder(cls, value: str) -> str:
        value = value.strip()
        if not value or "your_bot_token_here" in value:
            raise ValueError("BOT_TOKEN не задан или остался плейсхолдером из .env.example")
        return value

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
        """Разбирает "123456789,987654321" в список целых."""
        if value is None or value == "":
            return []
        if isinstance(value, (list, tuple, set)):
            return [int(item) for item in value]
        if isinstance(value, str):
            return [int(part) for part in value.replace(" ", "").split(",") if part]
        return [int(value)]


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
    )


settings = load_settings()