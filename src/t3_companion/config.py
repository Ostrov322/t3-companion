"""Typed configuration loading, validation, and secret resolution."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from t3_companion.logging_setup import GLOBAL_REDACTOR


class ConfigError(ValueError):
    """Raised when configuration is malformed or violates security constraints."""


def resolve_secret(env_name: str = "", file_path: str = "") -> str:
    """Resolve a secret from a 0600 file or environment variable and register it for redaction."""
    value = ""
    if file_path:
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise ConfigError(f"Secret file not found: {path}")
        value = path.read_text(encoding="utf-8").strip()
    elif env_name:
        value = os.environ.get(env_name, "").strip()
    if value:
        GLOBAL_REDACTOR.register(value)
    return value


def _validate_hhmm(value: str, field_name: str) -> None:
    parts = value.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ConfigError(f"{field_name} must be HH:MM (24h), got: {value!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ConfigError(f"{field_name} out of range: {value!r}")


def _validate_no_url_credentials(url: str, field_name: str, *, gateway: bool = False) -> None:
    if not url and not gateway:
        return
    try:
        parsed = urlparse(url)
        valid = (parsed.hostname and parsed.scheme in ({"wss"} if gateway else {"https", "http"})
                 and parsed.port != 0 and not any(ch.isspace() for ch in url))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ConfigError(f"Invalid URL for {field_name}")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(f"{field_name} must not embed credentials in URL")
    lowered_query = parsed.query.lower()
    for forbidden in ("password=", "passwd=", "token=", "secret=", "api_key="):
        if forbidden in lowered_query:
            raise ConfigError(f"{field_name} must not pass secrets or passwords in query string")


@dataclass(slots=True)
class AppConfig:
    environment: str = "development"
    timezone: str = "Europe/Berlin"
    language: str = "ru"
    data_dir: str = "./data"
    log_level: str = "INFO"
    log_file: str = ""
    log_max_bytes: int = 5 * 1024 * 1024
    log_backup_count: int = 3
    dry_run: bool = False
    confirmation_ttl_seconds: int = 120
    memory_enabled: bool = True
    max_audit_entries: int = 5000

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir).expanduser() / "t3_companion.db"


@dataclass(slots=True)
class TelegramConfig:
    enabled: bool = True
    bot_token_env: str = "T3_COMPANION_TELEGRAM_TOKEN"
    bot_token_file: str = ""
    allowed_user_ids: list[int] = field(default_factory=list)
    private_chats_only: bool = True
    transport: str = "polling"  # polling | webhook | dry_run
    poll_timeout_seconds: int = 30
    request_timeout_seconds: int = 40
    max_concurrent_updates: int = 4
    webhook_listen_host: str = "127.0.0.1"
    webhook_listen_port: int = 8787
    webhook_path: str = "/telegram/webhook"
    webhook_public_url: str = ""
    webhook_secret_token_env: str = "T3_COMPANION_WEBHOOK_SECRET"
    webhook_secret_token_file: str = ""
    webhook_max_body_bytes: int = 262_144

    def get_bot_token(self) -> str:
        return resolve_secret(self.bot_token_env, self.bot_token_file)

    def get_webhook_secret(self) -> str:
        return resolve_secret(self.webhook_secret_token_env, self.webhook_secret_token_file)


@dataclass(slots=True)
class NotificationsConfig:
    quiet_hours_enabled: bool = False
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "08:00"
    default_cooldown_seconds: int = 900
    dedup_window_seconds: int = 300


@dataclass(slots=True)
class MonitorConfig:
    enabled: bool = True
    check_interval_seconds: int = 60
    proactive_alerts_enabled: bool = False
    mem_available_mb_threshold: int = 1024
    mem_recovery_mb_threshold: int = 1280
    disk_used_percent_threshold: float = 85.0
    disk_recovery_percent_threshold: float = 80.0
    cpu_percent_threshold: float = 90.0
    cpu_recovery_percent_threshold: float = 75.0
    hysteresis_samples: int = 5
    watched_services: list[str] = field(
        default_factory=lambda: [
            "t3code.service",
            "cloudflared.service",
            "t3-gateway.service",
            "t3-browser-novnc.service",
        ]
    )


@dataclass(slots=True)
class GmailConfig:
    enabled: bool = False
    client_id_env: str = "T3_COMPANION_GMAIL_CLIENT_ID"
    client_id_file: str = ""
    client_secret_env: str = "T3_COMPANION_GMAIL_CLIENT_SECRET"
    client_secret_file: str = ""
    token_file: str = "./data/gmail_oauth_token.json"
    scopes: list[str] = field(
        default_factory=lambda: ["https://www.googleapis.com/auth/gmail.readonly"]
    )
    daily_digest_enabled: bool = False
    daily_digest_time: str = "10:00"
    latest_messages_limit: int = 10
    max_messages_per_sync: int = 30
    allow_ai_summary: bool = False
    priority_senders: list[str] = field(default_factory=list)
    ignored_senders: list[str] = field(default_factory=list)
    spam_keywords: list[str] = field(
        default_factory=lambda: [
            "unsubscribe",
            "promo",
            "sale",
            "discount",
            "newsletter",
            "реклама",
            "скидка",
            "распродажа",
        ]
    )

    def get_client_id(self) -> str:
        return resolve_secret(self.client_id_env, self.client_id_file)

    def get_client_secret(self) -> str:
        return resolve_secret(self.client_secret_env, self.client_secret_file)


@dataclass(slots=True)
class BrowserConfig:
    enabled: bool = True
    binary: str = "/usr/bin/firefox-esr"
    display: str = ":10"
    xauthority: str = ""
    profile_dir: str = "./data/firefox-managed-profile"
    novnc_url: str = "https://t3.example.com/tools/browser/vnc.html"
    gemini_url: str = "https://gemini.google.com/"
    idle_timeout_minutes: int = 30
    warning_before_shutdown_minutes: int = 5
    activity_check_interval_seconds: int = 30
    disable_session_restore: bool = True
    vnc_ports: list[int] = field(default_factory=lambda: [5910, 6080])


@dataclass(slots=True)
class T3ProjectEntry:
    name: str
    path: str


@dataclass(slots=True)
class T3CodeConfig:
    enabled: bool = True
    cli_binary: str = "/opt/t3code/t3-0.1.11-linux-x64/t3"
    base_dir: str = ""
    status_poll_interval_seconds: int = 30
    notifications_enabled: bool = True
    auto_discover_projects: bool = True
    api_port: int = 3773
    notification_projects: list[str] = field(default_factory=list)
    projects: list[T3ProjectEntry] = field(default_factory=list)


@dataclass(slots=True)
class GitHubPRConfig:
    enabled: bool = False
    poll_interval_seconds: int = 60
    sync_t3_threads: bool = True
    token_env: str = "GH_TOKEN"
    token_file: str = ""
    notify_bot_comments: bool = True
    max_watched_prs: int = 20

    def get_token(self) -> str:
        if not self.token_file:
            return resolve_secret(self.token_env)
        path = Path(self.token_file).expanduser()
        if not path.is_file() or path.stat().st_mode & 0o077:
            raise ConfigError("github_pr.token_file must be a private file (0600)")
        # Read one literal assignment, never source a shell script.
        lines = [line.strip() for line in path.read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
        if len(lines) == 1 and "=" not in lines[0]:
            token = lines[0]
        else:
            prefix = self.token_env + "="
            token = next((line[len(prefix):].strip().strip("\"'") for line in lines
                          if line.startswith(prefix)), "")
        if not token or not token.isascii() or any(c.isspace() for c in token):
            raise ConfigError("Missing or invalid GitHub token in github_pr.token_file")
        GLOBAL_REDACTOR.register(token)
        return token


@dataclass(slots=True)
class LocalNotifyConfig:
    enabled: bool = False
    listen_host: str = "127.0.0.1"
    listen_port: int = 8788
    token_env: str = "T3_COMPANION_LOCAL_NOTIFY_TOKEN"
    token_file: str = ""
    max_body_bytes: int = 16384


@dataclass(slots=True)
class AIProviderEndpoint:
    base_url: str = ""
    api_key_env: str = ""
    api_key_file: str = ""

    def get_api_key(self) -> str:
        return resolve_secret(self.api_key_env, self.api_key_file)


@dataclass(slots=True)
class AIModelsConfig:
    classify: str = ""
    summarize: str = ""
    chat: str = ""


@dataclass(slots=True)
class AIConfig:
    enabled: bool = False
    default_provider: str = "none"  # none | openai_compatible | gemini
    fallback_providers: list[str] = field(default_factory=list)
    max_concurrent_requests: int = 2
    request_timeout_seconds: int = 25
    max_context_chars: int = 12_000
    daily_request_limit: int = 100
    models: AIModelsConfig = field(default_factory=AIModelsConfig)
    openai_compatible: AIProviderEndpoint = field(
        default_factory=lambda: AIProviderEndpoint(
            base_url="",
            api_key_env="T3_COMPANION_OPENAI_API_KEY",
        )
    )
    gemini: AIProviderEndpoint = field(
        default_factory=lambda: AIProviderEndpoint(
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key_env="T3_COMPANION_GEMINI_API_KEY",
        )
    )


_X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


@dataclass(slots=True)
class NewsFeedEntry:
    name: str
    url: str


@dataclass(slots=True)
class NewsConfig:
    enabled: bool = False
    daily_digest_enabled: bool = False
    daily_digest_time: str = "09:30"
    max_items_per_digest: int = 12
    rss_feeds: list[NewsFeedEntry] = field(default_factory=list)
    x_api_enabled: bool = False
    x_bearer_token_env: str = "T3_COMPANION_X_BEARER_TOKEN"
    x_bearer_token_file: str = ""
    x_api_base_url: str = "https://api.x.com/2"
    x_handles: list[str] = field(default_factory=list)
    x_exclude_replies: bool = True
    x_exclude_retweets: bool = True
    x_max_posts_per_day: int = 25
    x_max_results_per_user: int = 5

    def get_x_bearer_token(self) -> str:
        return resolve_secret(self.x_bearer_token_env, self.x_bearer_token_file)


@dataclass(slots=True)
class DiscordConfig:
    enabled: bool = False
    bot_token_env: str = "T3_COMPANION_DISCORD_TOKEN"
    bot_token_file: str = ""
    allowed_user_ids: list[int] = field(default_factory=list)
    allowed_guild_ids: list[int] = field(default_factory=list)
    guild_id_for_slash_sync: int = 0
    notify_channel_id: int = 0
    notification_channels: dict[str, int] = field(default_factory=dict)
    api_base_url: str = "https://discord.com/api/v10"
    gateway_url: str = "wss://gateway.discord.gg/?v=10&encoding=json"
    request_timeout_seconds: int = 25
    enable_message_content_intent: bool = False

    def get_bot_token(self) -> str:
        return resolve_secret(self.bot_token_env, self.bot_token_file)


@dataclass(slots=True)
class CompanionConfig:
    app: AppConfig = field(default_factory=AppConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    monitor: MonitorConfig = field(default_factory=MonitorConfig)
    gmail: GmailConfig = field(default_factory=GmailConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    t3_code: T3CodeConfig = field(default_factory=T3CodeConfig)
    github_pr: GitHubPRConfig = field(default_factory=GitHubPRConfig)
    local_notify: LocalNotifyConfig = field(default_factory=LocalNotifyConfig)
    news: NewsConfig = field(default_factory=NewsConfig)
    ai: AIConfig = field(default_factory=AIConfig)

    def validate(self, *, require_secrets: bool = False) -> None:
        """Validate all configuration invariants and security rules."""
        if self.app.environment not in {"development", "production"}:
            raise ConfigError("app.environment must be 'development' or 'production'")
        if self.app.language not in {"en", "ru"}:
            raise ConfigError("app.language must be 'en' or 'ru'")
        try:
            ZoneInfo(self.app.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"Invalid IANA timezone: {self.app.timezone!r}") from exc
        if self.app.confirmation_ttl_seconds < 10 or self.app.confirmation_ttl_seconds > 3600:
            raise ConfigError("app.confirmation_ttl_seconds must be between 10 and 3600")

        if not self.app.dry_run and not self.telegram.enabled and not self.discord.enabled:
            raise ConfigError("At least one transport (telegram.enabled or discord.enabled) must be enabled")

        if self.telegram.enabled:
            if self.telegram.transport not in {"polling", "webhook", "dry_run"}:
                raise ConfigError(
                    "telegram.transport must be one of 'polling', 'webhook', or 'dry_run'"
                )
            if not self.app.dry_run and self.telegram.transport != "dry_run":
                if not self.telegram.allowed_user_ids:
                    raise ConfigError("telegram.allowed_user_ids must contain at least one user ID")
                if any(not isinstance(uid, int) or uid <= 0 for uid in self.telegram.allowed_user_ids):
                    raise ConfigError("telegram.allowed_user_ids must contain positive integers only")
            if not (1 <= self.telegram.poll_timeout_seconds <= 50):
                raise ConfigError("telegram.poll_timeout_seconds must be in 1..50")
            if self.telegram.request_timeout_seconds <= self.telegram.poll_timeout_seconds:
                raise ConfigError(
                    "telegram.request_timeout_seconds must exceed telegram.poll_timeout_seconds"
                )
            if self.telegram.transport == "webhook":
                if self.telegram.webhook_listen_host not in {"127.0.0.1", "::1", "localhost"}:
                    raise ConfigError(
                        "telegram.webhook_listen_host must be loopback (127.0.0.1/::1); "
                        "never bind webhook listener directly to public interfaces"
                    )
                if not (1024 <= self.telegram.webhook_listen_port <= 65535):
                    raise ConfigError("telegram.webhook_listen_port must be in 1024..65535")
                if not self.telegram.webhook_path.startswith("/"):
                    raise ConfigError("telegram.webhook_path must start with '/'")
                if self.telegram.webhook_public_url:
                    parsed = urlparse(self.telegram.webhook_public_url)
                    if parsed.scheme != "https" or not parsed.netloc:
                        raise ConfigError("telegram.webhook_public_url must be a valid https:// URL")
                    _validate_no_url_credentials(
                        self.telegram.webhook_public_url, "telegram.webhook_public_url"
                    )
                if require_secrets and not self.telegram.get_webhook_secret():
                    raise ConfigError(
                        "Webhook transport requires webhook_secret_token_env or webhook_secret_token_file"
                    )

            if require_secrets and not self.app.dry_run and self.telegram.transport != "dry_run":
                if not self.telegram.get_bot_token():
                    raise ConfigError(
                        f"Missing Telegram bot token (set {self.telegram.bot_token_env} "
                        "or telegram.bot_token_file)"
                    )

        _validate_no_url_credentials(self.discord.gateway_url, "discord.gateway_url", gateway=True)
        _validate_no_url_credentials(self.ai.openai_compatible.base_url, "ai.openai_compatible.base_url")
        _validate_no_url_credentials(self.ai.gemini.base_url, "ai.gemini.base_url")
        routes = self.discord.notification_channels
        if not isinstance(routes, dict) or any(
            name not in {"monitor", "t3", "pr", "news", "browser", "general"}
            or type(cid) is not int or not 0 <= cid < 2**63
            for name, cid in routes.items()
        ):
            raise ConfigError("Invalid discord.notification_channels category or channel ID")
        if self.discord.enabled:
            if not self.app.dry_run:
                if not self.discord.allowed_user_ids:
                    raise ConfigError("discord.allowed_user_ids must contain at least one Discord user ID")
                if any(not isinstance(uid, int) or uid <= 0 for uid in self.discord.allowed_user_ids):
                    raise ConfigError("discord.allowed_user_ids must contain positive integers only")
            if any(not isinstance(gid, int) or gid <= 0 for gid in self.discord.allowed_guild_ids):
                raise ConfigError("discord.allowed_guild_ids must contain positive integers only")
            if self.discord.guild_id_for_slash_sync < 0 or self.discord.notify_channel_id < 0:
                raise ConfigError("discord guild/channel IDs must be >= 0")
            _validate_no_url_credentials(self.discord.api_base_url, "discord.api_base_url")
            if self.discord.request_timeout_seconds < 5:
                raise ConfigError("discord.request_timeout_seconds must be >= 5")
            if require_secrets and not self.app.dry_run and not self.discord.get_bot_token():
                raise ConfigError(
                    f"Missing Discord bot token (set {self.discord.bot_token_env} "
                    "or discord.bot_token_file)"
                )

        _validate_hhmm(self.notifications.quiet_hours_start, "notifications.quiet_hours_start")
        _validate_hhmm(self.notifications.quiet_hours_end, "notifications.quiet_hours_end")

        if self.monitor.mem_recovery_mb_threshold <= self.monitor.mem_available_mb_threshold:
            raise ConfigError(
                "monitor.mem_recovery_mb_threshold must exceed mem_available_mb_threshold "
                "for hysteresis"
            )
        if self.monitor.disk_recovery_percent_threshold >= self.monitor.disk_used_percent_threshold:
            raise ConfigError(
                "monitor.disk_recovery_percent_threshold must be lower than "
                "disk_used_percent_threshold"
            )
        if self.monitor.cpu_recovery_percent_threshold >= self.monitor.cpu_percent_threshold:
            raise ConfigError(
                "monitor.cpu_recovery_percent_threshold must be lower than cpu_percent_threshold"
            )
        if self.monitor.hysteresis_samples < 1:
            raise ConfigError("monitor.hysteresis_samples must be >= 1")

        pr, hook = self.github_pr, self.local_notify
        if not all(isinstance(v, bool) for v in (
            pr.enabled, pr.sync_t3_threads, pr.notify_bot_comments, hook.enabled
        )):
            raise ConfigError("PR and local notify switches must be booleans")
        for name, value, low, high in (
            ("github_pr.poll_interval_seconds", pr.poll_interval_seconds, 30, 86400),
            ("github_pr.max_watched_prs", pr.max_watched_prs, 1, 100),
            ("local_notify.listen_port", hook.listen_port, 1024, 65535),
            ("local_notify.max_body_bytes", hook.max_body_bytes, 1024, 65536),
        ):
            if type(value) is not int or not low <= value <= high:
                raise ConfigError(f"{name} must be in {low}..{high}")
        if hook.listen_host != "127.0.0.1":
            raise ConfigError("local_notify.listen_host must be 127.0.0.1")
        for section in (pr, hook):
            if not isinstance(section.token_file, str) or not isinstance(section.token_env, str):
                raise ConfigError("token_file and token_env must be strings")
        if require_secrets and pr.enabled:
            pr.get_token()

        t3 = self.t3_code
        for key in ("enabled", "notifications_enabled", "auto_discover_projects"):
            if not isinstance(getattr(t3, key), bool):
                raise ConfigError(f"t3_code.{key} must be a boolean")
        if type(t3.api_port) is not int or not 1 <= t3.api_port <= 65535:
            raise ConfigError("t3_code.api_port must be in 1..65535")
        if type(t3.status_poll_interval_seconds) is not int or t3.status_poll_interval_seconds < 0:
            raise ConfigError("t3_code.status_poll_interval_seconds must be a non-negative integer")
        if not isinstance(t3.notification_projects, list) or not all(
            isinstance(name, str) and name.strip() for name in t3.notification_projects
        ):
            raise ConfigError("t3_code.notification_projects must be an array of non-empty names")

        _validate_hhmm(self.gmail.daily_digest_time, "gmail.daily_digest_time")
        if not (1 <= self.gmail.latest_messages_limit <= 50):
            raise ConfigError("gmail.latest_messages_limit must be in 1..50")
        if not (1 <= self.gmail.max_messages_per_sync <= 50):
            raise ConfigError("gmail.max_messages_per_sync must be in 1..50")
        for scope in self.gmail.scopes:
            if "readonly" not in scope:
                raise ConfigError(
                    f"Gmail v1 enforces read-only scopes only; disallowed scope: {scope!r}"
                )

        _validate_no_url_credentials(self.browser.novnc_url, "browser.novnc_url")
        _validate_no_url_credentials(self.browser.gemini_url, "browser.gemini_url")
        if self.browser.idle_timeout_minutes < 1:
            raise ConfigError("browser.idle_timeout_minutes must be >= 1")
        if self.browser.warning_before_shutdown_minutes >= self.browser.idle_timeout_minutes:
            raise ConfigError(
                "browser.warning_before_shutdown_minutes must be smaller than idle_timeout_minutes"
            )

        _validate_hhmm(self.news.daily_digest_time, "news.daily_digest_time")
        if not (1 <= self.news.max_items_per_digest <= 50):
            raise ConfigError("news.max_items_per_digest must be in 1..50")
        for feed in self.news.rss_feeds:
            _validate_no_url_credentials(feed.url, f"news.rss_feeds[{feed.name}]")
        if self.news.x_api_base_url:
            _validate_no_url_credentials(self.news.x_api_base_url, "news.x_api_base_url")
        if not (1 <= self.news.x_max_posts_per_day <= 200):
            raise ConfigError("news.x_max_posts_per_day must be in 1..200")
        if not (5 <= self.news.x_max_results_per_user <= 50):
            raise ConfigError("news.x_max_results_per_user must be in 5..50 (X API minimum is 5)")
        for handle in self.news.x_handles:
            cleaned = handle.lstrip("@")
            if not _X_HANDLE_RE.match(cleaned):
                raise ConfigError(f"Invalid X handle in news.x_handles: {handle!r}")

        if self.ai.default_provider not in {"none", "openai_compatible", "gemini"}:
            raise ConfigError(
                "ai.default_provider must be 'none', 'openai_compatible', or 'gemini'"
            )
        if self.ai.max_concurrent_requests < 1 or self.ai.daily_request_limit < 1:
            raise ConfigError("AI concurrency and daily_request_limit must be >= 1")


def _apply_section(target: Any, raw: dict[str, Any], section_name: str) -> None:
    for key, value in raw.items():
        if not hasattr(target, key):
            raise ConfigError(f"Unknown config key '{section_name}.{key}'")
        setattr(target, key, value)


def load_config(path: str | Path, *, require_secrets: bool = False) -> CompanionConfig:
    """Load and validate a CompanionConfig from a TOML file."""
    cfg_path = Path(path).expanduser()
    if not cfg_path.is_file():
        raise ConfigError(f"Configuration file not found: {cfg_path}")
    with cfg_path.open("rb") as fh:
        raw = tomllib.load(fh)

    config = CompanionConfig()
    if "app" in raw:
        _apply_section(config.app, raw["app"], "app")
    if "telegram" in raw:
        _apply_section(config.telegram, raw["telegram"], "telegram")
    if "discord" in raw:
        _apply_section(config.discord, raw["discord"], "discord")
    if "notifications" in raw:
        _apply_section(config.notifications, raw["notifications"], "notifications")
    if "monitor" in raw:
        _apply_section(config.monitor, raw["monitor"], "monitor")
    if "gmail" in raw:
        _apply_section(config.gmail, raw["gmail"], "gmail")
    if "browser" in raw:
        _apply_section(config.browser, raw["browser"], "browser")

    if "t3_code" in raw:
        t3_raw = dict(raw["t3_code"])
        raw_projects = t3_raw.pop("projects", [])
        _apply_section(config.t3_code, t3_raw, "t3_code")
        config.t3_code.projects = [
            T3ProjectEntry(name=str(p["name"]), path=str(p["path"])) for p in raw_projects
        ]

    if "github_pr" in raw:
        _apply_section(config.github_pr, raw["github_pr"], "github_pr")
    if "local_notify" in raw:
        _apply_section(config.local_notify, raw["local_notify"], "local_notify")
    if "news" in raw:
        news_raw = dict(raw["news"])
        raw_feeds = news_raw.pop("rss_feeds", [])
        _apply_section(config.news, news_raw, "news")
        config.news.rss_feeds = [
            NewsFeedEntry(name=str(f["name"]), url=str(f["url"])) for f in raw_feeds
        ]
        config.news.x_handles = [str(h).lstrip("@").strip() for h in config.news.x_handles]

    if "ai" in raw:
        ai_raw = dict(raw["ai"])
        models_raw = ai_raw.pop("models", {})
        openai_raw = ai_raw.pop("openai_compatible", {})
        gemini_raw = ai_raw.pop("gemini", {})
        _apply_section(config.ai, ai_raw, "ai")
        if models_raw:
            _apply_section(config.ai.models, models_raw, "ai.models")
        if openai_raw:
            _apply_section(config.ai.openai_compatible, openai_raw, "ai.openai_compatible")
        if gemini_raw:
            _apply_section(config.ai.gemini, gemini_raw, "ai.gemini")

    config.validate(require_secrets=require_secrets)
    return config
