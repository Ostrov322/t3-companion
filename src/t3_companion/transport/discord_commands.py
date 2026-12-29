"""Discord slash command schema and conversion to the shared command grammar."""

from __future__ import annotations

from typing import Any
from zoneinfo import available_timezones

from t3_companion.core.types import CommandSpec


def _option(name: str, description: str, *, choices: str = "", **fields: Any) -> dict[str, Any]:
    option = {"type": 3, "name": name, "description": description, **fields}
    if choices:
        option["choices"] = [{"name": word, "value": word} for word in choices.split()]
    return option


_OPTIONS = {
    "settings": [
        _option("setting", "Setting to change", choices="lang tz notify quiet memory export"),
        _option("value", "Language, time zone or switch", autocomplete=True),
    ],
    "memory": [
        _option("action", "Memory operation", choices="list add search delete clear export"),
        _option("value", "Text, search query or entry ID"),
    ],
    "pr": [
        _option("action", "Pull request operation", choices="watch unwatch check mute unmute"),
        _option("target", "GitHub URL or owner/repository#number"),
    ],
    "mail": [_option("count", "Number of messages", type=4, min_value=1, max_value=50)],
    "remind": [
        _option("when", "30m, tomorrow 10:00 or YYYY-MM-DD HH:MM", required=True),
        _option("text", "Reminder text", required=True),
    ],
    "news": [
        _option("action", "Feed or operation", choices="all rss x list add remove"),
        _option("source", "@handle, RSS URL or feed name"),
        _option("label", "Display name for a new RSS feed"),
    ],
    "unsub": [_option("source", "@handle, RSS URL or feed name", required=True)],
    "browser": [_option("url", "HTTPS URL to open")],
    "mute": [_option("project", "Limit to a T3 project")],
    "unmute": [_option("project", "Limit to a T3 project")],
}


def build_slash_commands_payload(commands: list[CommandSpec]) -> list[dict[str, Any]]:
    payload = []
    for spec in commands:
        if spec.hidden:
            continue
        entry: dict[str, Any] = {
            "name": spec.name.lower()[:32],
            "description": (spec.description or spec.name)[:100],
            "type": 1,
        }
        if spec.usage:
            entry["options"] = _OPTIONS.get(spec.name, [_option("args", spec.usage[:100])])
        payload.append(entry)
    return payload


def command_text(data: dict[str, Any]) -> str:
    name = str(data.get("name") or "").strip().lower()
    if not name:
        return ""
    values = {o["name"]: str(o["value"]).strip() for o in (data.get("options") or [])
              if isinstance(o, dict) and "name" in o and "value" in o}
    # Old global registrations may still send the original single string during rollout.
    if "args" in values:
        return f"/{name} {values['args']}".rstrip()
    if name == "news" and not values.get("action") and values.get("source"):
        values["action"] = "add"
    fields = _OPTIONS.get(name, [])
    if name in {"settings", "memory", "pr", "news"} and not values.get(fields[0]["name"]):
        # Never interpret a value (e.g. "clear") as a missing action.
        return f"/{name}"
    args = [values.get(field["name"], "") for field in fields]
    return " ".join([f"/{name}", *filter(None, args)])


def autocomplete_choices(data: dict[str, Any]) -> list[dict[str, str]]:
    """Only offer public constants; no access to personal data before authorization."""
    if data.get("name") != "settings":
        return []
    values = {o["name"]: str(o.get("value", "")) for o in (data.get("options") or [])}
    setting = values.get("setting")
    if setting == "tz":
        words = sorted(available_timezones())
    elif setting == "lang":
        words = ["en", "ru"]
    elif setting in {"notify", "memory", "quiet"}:
        words = ["on", "off"]
    else:
        return []
    query = values.get("value", "").casefold()
    return [{"name": w, "value": w} for w in words if query in w.casefold()][:25]
