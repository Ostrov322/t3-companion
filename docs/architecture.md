# Architecture — T3 Companion

## 1. Design Principles

- **Single process, modular core:** One lightweight Python 3.13 `asyncio` daemon with strict logical boundaries between core infrastructure, transports, external integrations, and skills.
- **Deterministic first, AI optional:** Every Phase 1–4 feature (monitoring, reminders, Gmail rule-based filtering/digest, Browser on Demand, T3 Code read-only status) works completely offline from any LLM. AI is strictly an opt-in layer behind `AIRouter`.
- **Zero third-party runtime dependencies:** Core relies exclusively on the Python 3.13 standard library (`asyncio`, `sqlite3`, `tomllib`, `urllib`, `http`, `email`, `zoneinfo`, `ctypes`, `hmac`).
- **Adapter isolation:** External systems (Telegram, Gmail, Browser/X11, T3 Code, AI providers) sit behind explicit Python `Protocol` interfaces so mocks, dry-run mode, and future protocol upgrades require zero core rewrites.

---

## 2. High-Level Component Diagram

```mermaid
flowchart TB
    subgraph Transports["Telegram Transport Layer"]
        Poll["LongPollingTransport\n(getUpdates, default)"]
        Hook["WebhookTransport\n(127.0.0.1 + secret_token)"]
        Dry["DryRunTransport\n(local test harness)"]
    end

    subgraph Core["Companion Core (Single Async Process)"]
        Engine["CompanionEngine\n(Auth + Dedup + Routing)"]
        Perms["PermissionManager\n(READ / ACTION / CONFIRM / DENY)"]
        Bus["EventBus\n(async pub/sub)"]
        Sched["Scheduler\n(one-shot / interval / daily TZ)"]
        Notif["NotificationManager\n(quiet hours / debounce / cooldown / hysteresis)"]
        Store["SQLiteStorage\n(migrations + FTS5 memory + audit)"]
        Registry["SkillRegistry"]
        Router["AIRouter\n(opt-in tool-calling & summarization)"]
    end

    subgraph Skills["Modular Skills"]
        S1["CoreSkill\n(/start /help /health /settings /memory /cancel)"]
        S2["ServerMonitorSkill\n(/status /processes + alerts)"]
        S3["RemindersSkill\n(/remind /tasks)"]
        S4["GmailSkill\n(/mail /digest /unread)"]
        S5["BrowserSkill\n(/browser /gemini /stopbrowser)"]
        S6["T3CodeSkill\n(/projects /threads /agents)"]
    end

    subgraph Integrations["External Adapters"]
        Proc["Linux /proc & systemd"]
        Gmail["Gmail REST API + OAuth2"]
        Browser["Managed Firefox + X11/noVNC Activity"]
        T3["Official T3 Code CLI (read-only)"]
        LLM["OpenAI-Compatible / Gemini API"]
    end

    Poll --> Engine
    Hook --> Engine
    Dry --> Engine
    Engine --> Perms
    Engine --> Store
    Engine --> Registry
    Engine --> Router
    Engine --> Notif
    Sched --> Bus
    Bus --> Notif
    Registry --> Skills
    S2 --> Proc
    S4 --> Gmail
    S5 --> Browser
    S6 --> T3
    Router --> LLM
```

---

## 3. Core Subsystems

### 3.1 `CompanionEngine`
- Enforces **Telegram User ID allowlist** and **private-chat-only** policy before any skill code runs.
- Persists processed `update_id` values in SQLite to guarantee **idempotent update handling** across restarts and webhook retries.
- Routes `/command` invocations directly to `SkillRegistry` (zero LLM cost).
- Routes callback queries (`cb:<token>` or `<skill>:<action>:<payload>`) with signature/ownership verification and one-time confirmation token validation.
- Routes natural-language messages to `AIRouter` only when AI is enabled; otherwise replies deterministically with helpful command hints.

### 3.2 `PermissionManager`
Every command and action declares one of four levels:
- `READ`: Safe read-only inspection (e.g., `/status`, `/processes`, `/mail`, `/threads`).
- `ACTION`: Bounded operational action (e.g., `/browser`, `/gemini`, `/remind`).
- `CONFIRM`: Sensitive or state-disrupting action requiring explicit single-use inline confirmation with a short TTL (e.g., `/stopbrowser` when a managed session is active, memory clear).
- `DENY`: Hard-blocked actions (arbitrary shell execution, reading arbitrary secrets, deleting user files, modifying Gmail state). Never executable by either user shortcut or AI tool call.

### 3.3 `SQLiteStorage`
- Uses WAL mode (`PRAGMA journal_mode=WAL`), foreign keys, and versioned schema migrations (`schema_migrations`).
- Tables:
  - `kv_settings` — user preferences (timezone, quiet hours, memory enabled, digest time).
  - `memory_entries` + `memory_fts` (SQLite FTS5) — explicitly saved user facts/preferences with view/search/delete/clear/export controls.
  - `processed_updates` — Telegram update deduplication window.
  - `scheduled_jobs` — persistent one-shot, interval, and daily jobs with retry/backoff metadata and recovery after restart.
  - `reminders` — user reminders linked to scheduled jobs.
  - `gmail_messages` & `gmail_rules` — processed Gmail message IDs/threads, priority/ignore sender rules, last sync state.
  - `alert_states` — debounce/cooldown/hysteresis state for server & service alerts.
  - `audit_log` — bounded, secret-redacted log of security-relevant actions.
  - `t3_thread_snapshots` — last observed T3 Code thread states for change notifications.

### 3.4 `Scheduler` & `NotificationManager`
- Event-driven `asyncio` loop waking only on the next due job (no busy polling; idle sleep intervals up to 1s–30s).
- Explicit user-configured IANA timezone (`zoneinfo.ZoneInfo`, e.g., `Europe/Berlin` or `Europe/Moscow`), never guessing from VPS locale.
- `NotificationManager` enforces:
  - Quiet hours (suppressing `LOW`/`NORMAL` alerts, allowing `CRITICAL`).
  - Deduplication keys with TTL.
  - Hysteresis & cooldown for threshold alerts (trigger when metric crosses high/low threshold for N consecutive samples; emit recovery notice only once healthy again).

### 3.5 `Skill` Contract
Every skill implements `BaseSkill`:
- Metadata: `name`, `description`, `version`, `enabled`.
- Declarations: `commands` (`CommandSpec` with permission level & usage), `tool_specs` (structured schemas for optional AI routing), `event_subscriptions`.
- Lifecycle: `setup(ctx)`, `handle_command(ctx)`, `handle_callback(ctx)`, `health_check()`, `shutdown()`.
- Adding a new skill requires writing one module and registering it in `build_default_registry()` — no core modifications.

---

## 4. Transport & Message Delivery Guarantees

- Automatic UTF-8-safe chunking under Telegram's 4096-character limit (preferring paragraph/line boundaries).
- Progress message editing (`send_message` -> `edit_message_text`) for multi-step operations.
- Automatic `429 Too Many Requests` handling respecting Telegram's `retry_after` header/payload.
- Clean `SIGTERM` / `SIGINT` graceful shutdown: stops intake, drains in-flight handlers, persists state, and shuts down managed resources cleanly.
