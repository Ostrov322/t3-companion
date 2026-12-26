"""Telegram transport layer (Long Polling, Webhook, and Dry-Run)."""

from __future__ import annotations

from t3_companion.transport.base import (
    BotClient,
    TelegramAPIError,
    TelegramTransport,
    parse_telegram_update,
    split_telegram_message,
)
from t3_companion.transport.discord_api import (
    DiscordAPIClient,
    DiscordAPIError,
    build_discord_components,
    build_slash_commands_payload,
    split_discord_message,
)
from t3_companion.transport.discord_gateway import DiscordGatewayTransport, parse_discord_event
from t3_companion.transport.discord_ws import AsyncWebSocketClient
from t3_companion.transport.dry_run import DryRunBotClient, DryRunTransport
from t3_companion.transport.polling import LongPollingTransport
from t3_companion.transport.telegram_api import TelegramAPIClient
from t3_companion.transport.webhook import WebhookTransport

__all__ = [
    "AsyncWebSocketClient",
    "BotClient",
    "DiscordAPIClient",
    "DiscordAPIError",
    "DiscordGatewayTransport",
    "DryRunBotClient",
    "DryRunTransport",
    "LongPollingTransport",
    "TelegramAPIClient",
    "TelegramAPIError",
    "TelegramTransport",
    "WebhookTransport",
    "build_discord_components",
    "build_slash_commands_payload",
    "parse_discord_event",
    "parse_telegram_update",
    "split_discord_message",
    "split_telegram_message",
]
