"""Lightweight bilingual (EN / RU) localization helpers with live SQLite override."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from t3_companion.config import CompanionConfig
    from t3_companion.core.storage import SQLiteStorage

Lang = Literal["en", "ru"]


def normalize_lang(raw: str | None, default: Lang = "ru") -> Lang:
    if not raw:
        return default
    lowered = raw.strip().lower()
    if lowered.startswith("en"):
        return "en"
    if lowered.startswith("ru"):
        return "ru"
    return default


def resolve_lang(storage: SQLiteStorage, config: CompanionConfig) -> Lang:
    """Resolve active UI language (live SQLite setting overrides config.toml)."""
    stored = storage.get_setting("language")
    if stored is not None:
        return normalize_lang(stored, default="ru")
    return normalize_lang(config.app.language, default="ru")


def tr(lang: Lang, *, en: str, ru: str) -> str:
    """Return the localized string for active language ('en' or 'ru')."""
    return en if lang == "en" else ru
