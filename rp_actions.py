"""Каталог тестовых RP-действий."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RPAction:
    slug: str
    aliases: tuple[str, ...]
    emoji: str
    template: str
    category: str
    requires_consent: bool = False


ACTIONS: tuple[RPAction, ...] = (
    RPAction(
        slug="kiss",
        aliases=("поцеловать", "поцелуй"),
        emoji="💋",
        template="целует {target}",
        category="Отношения",
    ),
    RPAction(
        slug="hug",
        aliases=("обнять",),
        emoji="🤗",
        template="обнимает {target}",
        category="Дружба и эмоции",
    ),
    RPAction(
        slug="hit",
        aliases=("уебать",),
        emoji="👊",
        template="уебал {target}",
        category="Весёлые действия",
    ),
    RPAction(
        slug="pan_kill",
        aliases=("убить сковородкой", "убей сковородкой", "замахнуться сковородкой"),
        emoji="🍳",
        template="шутливо убивает {target} сковородкой",
        category="Весёлые действия",
        requires_consent=True,
    ),
    RPAction(
        slug="gift",
        aliases=("подарить подарок", "подарить", "подарок"),
        emoji="🎁",
        template="дарит подарок {target}",
        category="Подарки и забота",
    ),
    RPAction(
        slug="kneel",
        aliases=("встать на колено", "стать на колено", "встать на одно колено"),
        emoji="🧎",
        template="встаёт на колено перед {target}",
        category="Отношения",
        requires_consent=True,
    ),
    RPAction(
        slug="walk",
        aliases=("выйти на прогулку", "пойти на прогулку", "погулять"),
        emoji="🚶",
        template="идёт на прогулку с {target}",
        category="Приключения",
    ),
    RPAction(
        slug="read_book",
        aliases=("почитать книгу", "читать книгу", "почитать вместе"),
        emoji="📖",
        template="читает книгу вместе с {target}",
        category="Дружба и эмоции",
    ),
)


def normalize_action_text(text: str) -> str:
    normalized = " ".join(str(text or "").strip().casefold().split())
    return normalized.rstrip(".!?,")


ACTION_BY_ALIAS: dict[str, RPAction] = {
    normalize_action_text(alias): action
    for action in ACTIONS
    for alias in action.aliases
}

CATEGORIES: tuple[str, ...] = tuple(dict.fromkeys(action.category for action in ACTIONS))
