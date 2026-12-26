# Roadmap — T3 Companion

## Phase 0 — Research & Design (Completed)
- Read-only audit of VPS hardware, runtimes, `t3-vps-tools`, `T3 Code v0.1.11` CLI/HTTP interfaces, Firefox/VNC/noVNC stack, and Telegram Bot API polling vs. webhook trade-offs.
- Published `docs/research.md`, `docs/architecture.md`, `docs/security.md`, `docs/roadmap.md`.

## Phase 1 — Core MVP (Implemented)
- Pure Python 3.13 zero-dependency core daemon.
- Pluggable Telegram transport: `LongPollingTransport` (default), `WebhookTransport` (opt-in with `secret_token`), and `DryRunTransport`.
- Strict user allowlist, private-chat enforcement, update deduplication, message chunking, rate-limit backoff, progress editing.
- SQLite storage with versioned migrations, FTS5 user memory (view/delete/clear/export/disable), audit log with secret redaction.
- `PermissionManager` (`READ` / `ACTION` / `CONFIRM` / `DENY`) with single-use TTL confirmation tokens.
- `EventBus`, persistent `Scheduler` (one-shot, interval, daily in explicit user TZ, restart recovery, backoff), `NotificationManager` (quiet hours, priorities, debounce, cooldown, hysteresis).
- Skills: `CoreSkill` (`/start`, `/help`, `/health`, `/settings`, `/memory`, `/cancel`), `ServerMonitorSkill` (`/status`, `/processes` using PSS, proactive resource/service alerts), `RemindersSkill` (`/remind`, `/tasks`).

## Phase 2 — Gmail Assistant (Implemented — Ready for OAuth Credentials)
- Official Gmail REST API + OAuth 2.0 (`gmail.readonly`) client with local PKCE/CLI setup helper (`gmail-auth`).
- Incremental message sync, SQLite processed-message deduplication, MIME/HTML/charset decoding, thread grouping.
- Rule-based priority & ignore filtering (works without AI), daily digest formatting with inline buttons (`Подробнее`, `Открыть в Gmail`, `Игнорировать отправителя`, `Добавить в важные`).
- OTP/token scrubber, strict read-only boundary, prompt injection isolation, opt-in AI summarization flag.

## Phase 3 — Browser on Demand (Implemented — Non-Intrusive)
- Managed `firefox-esr` session lifecycle on configured display/profile with lockfile conflict check.
- Integration with existing protected noVNC URL (no new ports, no secrets in URL).
- Strict isolation from pre-existing user Firefox and T3 Code headless Chrome.
- Multi-signal real user activity monitoring (X11 `MIT-SCREEN-SAVER` via `ctypes` + active VNC/noVNC socket connections), pre-shutdown warning with inline `Extend` button, graceful shutdown.
- `/gemini` opens `https://gemini.google.com/` strictly for manual user interaction.

## Phase 4 — T3 Code Read-Only Integration (Implemented)
- Official `T3CodeCLIAdapter` wrapping `t3 status --json`, `t3 thread list --project <path> --json`, and `t3 thread show --json`.
- Commands: `/projects`, `/threads`, `/agents` + clickable deep links to threads.
- Background status transition watcher notifying on task completion, failure, or waiting-for-user state.

## Phase 5 — AI Router & Natural Language (Architecture + Adapters Implemented)
- `AIRouter` with provider abstraction (`Disabled`, `OpenAICompatibleProvider`, `GeminiAPIProvider`), per-task model routing (`classify`, `summarize`, `chat`), timeouts, token/request budgets, concurrency semaphore, explicit fallback policy.
- Strict allowlisted structured tool calling (zero shell execution, `DENY` enforcement, prompt injection framing).

## Phase 6 — Extended Automation (Planned)
- Explicit-approval write actions for T3 Code (launch thread, send follow-up message, select model/provider).
- Additional skills: GitHub/GitLab repository & release watcher, YouTube transcript analysis, calendar integration, voice message transcription, multi-host linked environment monitoring.
