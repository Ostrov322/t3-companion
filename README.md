# T3 Companion

**A lightweight, security-hardened personal autonomous assistant for self-hosted [T3 Code](https://t3.codes) VPS environments.**

`T3 Companion` runs 24/7 as a single zero-dependency Python 3.13 daemon (**~23 MiB PSS / ~34 MiB RSS**, **~0.005% idle CPU**), connects via **Telegram** (Long Polling or loopback Webhook) and/or **Discord** (outbound Gateway v10 with native Slash Commands & buttons), supports live **English / Russian** UI switching (`/settings lang en|ru`), monitors your VPS accurately using Linux PSS metrics, reads and triages Gmail read-only, launches Firefox on Demand behind your existing protected noVNC gateway, tracks T3 Code agents/threads through the local read-only API and official CLI, and optionally routes natural-language requests through an isolated `AIRouter`.

---

## Why T3 Companion?

- **Deterministic first, AI optional:** Host monitoring, reminders, rule-based Gmail triage, Browser on Demand, and T3 Code read-only status work 100% offline from any LLM — zero tokens burned on routine commands.
- **Zero third-party runtime dependencies:** Built purely on the Python 3.13 standard library (`asyncio`, `sqlite3` + FTS5, `tomllib`, `zoneinfo`, `urllib`, `ctypes`, `hmac`). Minimal supply-chain surface, instant startup, tiny memory footprint.
- **Reuses your existing VPS stack:** Integrates cleanly with [t3-vps-tools](https://github.com/Ostrov322/t3-vps-tools) (existing authenticated noVNC) and the official `t3` CLI without duplicating services or opening public ports.
- **Security by construction:** 4-tier permission model (`READ` / `ACTION` / `CONFIRM` / `DENY`), Telegram User ID allowlist, private chats only, single-use cryptographic confirmation buttons, automatic secret/OTP redaction, and prompt-injection isolation.

---

## Architecture

```mermaid
flowchart TB
    TG["Telegram Bot API\n(Long Polling or Loopback Webhook)"] --> Engine["CompanionEngine\n(Multi-Channel Auth + Dedup + EN/RU)"]
    DC["Discord Gateway v10\n(Zero-Dep Stdlib WS + Slash Commands)"] --> Engine
    Engine --> Perms["PermissionManager\n(READ / ACTION / CONFIRM / DENY)"]
    Engine --> Store["SQLite + FTS5\n(WAL, Migrations, Redacted Audit)"]
    Engine --> Sched["Persistent Scheduler\n(Explicit IANA TZ + Backoff)"]
    Engine --> Notif["NotificationManager\n(Quiet Hours + Hysteresis)"]
    Engine -.->|"Opt-in"| AI["AIRouter\n(Allowlisted Tool Calling)"]

    Engine --> S1["Core & Memory\n/start /help /health /settings /memory"]
    Engine --> S2["Server Monitor\n/status /processes (PSS) + Alerts"]
    Engine --> S3["Reminders\n/remind /tasks"]
    Engine --> S4["Gmail (Read-Only)\n/mail /digest /unread"]
    Engine --> S5["Browser on Demand\n/browser /gemini /stopbrowser"]
    Engine --> PR["GitHub PR alerts + local notify hook\n/pr"]
    Engine --> S6["T3 Code (Read-Only)\n/projects /threads /agents"]
```

---

## Measured Resource Footprint

Measured on Debian 13 (Linux 6.12, Python 3.13.5, 4 vCPU, 8 GiB RAM) via `PYTHONPATH=src python3 -m t3_companion benchmark --seconds 5`:

| Metric | Measured Value | Target Budget |
| --- | --- | --- |
| Idle Memory (PSS) | **23.4 MiB** | < 30–50 MiB |
| Idle Memory (RSS) | **34.1 MiB** | < 100 MiB total |
| Idle CPU | **0.005%** (0.24 ms / 5 s) | Near-zero (no busy polling) |
| Runtime Dependencies | **0** (Python 3.13 stdlib) | Minimal |

---

## Command Reference

| Command | Permission | Description |
| --- | --- | --- |
| `/start` | `READ` | Interactive main menu (only active modules shown) |
| `/help` | `READ` | List all registered commands with permission levels |
| `/health` | `READ` | Assistant uptime, RSS memory, scheduler & module health |
| `/status` | `READ` | VPS CPU, load, RAM, swap, disk, uptime, systemd services, Firefox state |
| `/processes` | `READ` | Top memory-consuming process groups using Linux **PSS** (`/proc/<pid>/smaps_rollup`) |
| `/mail [1..50]` | `READ` | Latest N emails (configurable `gmail.latest_messages_limit`, default `10`) with timestamp, read/unread badge, and inline triage buttons |
| `/digest` | `READ` | Filtered email summary (`Important` / `Interesting` + filtered count) |
| `/unread` | `READ` | Unread Gmail messages |
| `/browser [url]` | `ACTION` | Launch isolated managed Firefox session & return protected noVNC link |
| `/gemini` | `ACTION` | Open `https://gemini.google.com/` in managed browser for **manual** human use |
| `/stopbrowser` | `CONFIRM` | Gracefully stop managed browser session (preserves profile & cookies; never touches external browsers) |
| `/projects` | `READ` | Discovered T3 Code projects, CLI status, and one-tap per-project mute/unmute buttons |
| `/threads` | `READ` | Recent T3 Code threads with clickable links |
| `/agents` | `READ` | Running, waiting, and recently finished T3 Code agents |
| `/pr [watch <url> \| unwatch <url> \| check \| mute \| unmute]` | `ACTION` | [GitHub PR monitoring](docs/github-pr.md): checks, comments, reviews, conflicts and merge/close, independent of `/mute` |
| `/news [all\|rss\|x\|@handle]` | `READ` / `ACTION` | Opt-in AI news digest (RSS/YouTube + Official X API v2) or quick-subscribe via `/news @handle` / `/news add <url> [name]` |
| `/subs` | `READ` | List all active X author and RSS/YouTube subscriptions with one-tap unsubscribe buttons |
| `/unsub <@handle\|url\|name>` | `ACTION` | Unsubscribe from an X author or RSS feed (takes effect immediately without restarting) |
| `/remind <when> <text>` | `ACTION` | Persistent one-shot reminder (`30m`, `3d`, `tomorrow 10:00`, `YYYY-MM-DD HH:MM`) |
| `/tasks` | `READ` | Active reminders and background schedules with cancel buttons |
| `/settings` | `ACTION` | Live EN/RU language toggle, timezone, global mute, quiet hours, memory toggle, non-secret JSON export |
| `/mute [project]` | `ACTION` | Pause T3 Code agent alerts and polling, or mute one project. Mail and other notifications are unaffected. |
| `/unmute [project]` | `ACTION` | Resume T3 Code agent alerts or unmute a specific project (also available in `/projects`) |
| `/memory` | `ACTION` / `CONFIRM` | Explicit user memory (`list`, `add`, `search` via FTS5, `delete`, `clear`, `export`) |
| `/cancel` | `ACTION` | Cancel pending confirmation prompts |

---

## 30-Second Offline Quick Start (No Tokens Required)

```bash
git clone https://github.com/Ostrov322/t3-companion.git
cd t3-companion

# 1. Validate example configuration
PYTHONPATH=src python3 -m t3_companion check-config --config config.example.toml

# 2. Run offline dry-run checks (zero Telegram/Gmail tokens, zero system changes)
PYTHONPATH=src python3 -m t3_companion dry-run --cmd "/start" --cmd "/status" --cmd "/processes" --cmd "/health"

# 3. Interactive local REPL
PYTHONPATH=src python3 -m t3_companion dry-run

# 4. Run full unit, security, and integration test suite
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 5. Measure real idle RAM & CPU on your machine
PYTHONPATH=src python3 -m t3_companion benchmark --seconds 5
```

---

## Configuration & Deployment

1. Copy [config.example.toml](config.example.toml) to `config.toml` (`chmod 600` — gitignored).
2. Replace placeholders (`allowed_user_ids`, `timezone`, `browser.novnc_url`).
3. Supply secrets strictly via environment variables or `0600` files inside `secrets/` (gitignored) — never commit tokens or real hostnames.
4. Choose your Telegram transport:
   - **`polling` (default):** Outbound `getUpdates` (`timeout=30`), zero open ports, zero Nginx/Cloudflare edits, persisted offset recovery.
   - **`webhook` (opt-in):** Loopback-only (`127.0.0.1`) HTTP listener behind Cloudflare Tunnel / Nginx enforcing `X-Telegram-Bot-Api-Secret-Token` (`hmac.compare_digest`).
5. Deploy with the hardened systemd unit in [deploy/t3-companion.service](deploy/t3-companion.service) (`NoNewPrivileges=true`, `ProtectSystem=strict`, `MemoryMax=128M`) and schedule backups via [deploy/backup.sh](deploy/backup.sh).

Full step-by-step setup (Telegram BotFather, Cloudflare Webhook, Gmail OAuth 2.0 `gmail.readonly`, systemd, update & rollback): **[docs/setup-telegram-gmail.md](docs/setup-telegram-gmail.md)**.

---

## Security Highlights

- **Strict ingress authorization:** Only numeric `telegram.allowed_user_ids` in private chats (`private_chats_only = true`).
- **4-tier permissions:** `DENY` blocks arbitrary shell execution, secret reads, workspace deletion, and email mutations for both users and AI models.
- **No secrets in logs or URLs:** `SecretRedactor` scrubs bot tokens, Bearer headers, OAuth tokens, and API keys from logs and `audit_log`; Gmail preview automatically masks OTP verification codes and token strings; config validator rejects embedded URL credentials and non-readonly Gmail scopes.
- **Prompt-injection isolation:** Untrusted content (emails, external text) is framed inside `<untrusted_data>` delimiters and summarized with **zero tools attached**.
- **Manual-only Gemini Web:** `/gemini` strictly opens the browser URL for manual use — zero DOM automation, zero cookie extraction, zero ToS bypass.

---

## Documentation

| Document | Purpose |
| --- | --- |
| [AGENTS.md](AGENTS.md) | Architecture invariants, rules, and workflows for AI coding agents |
| [docs/research.md](docs/research.md) | VPS audit, `t3-vps-tools` reuse, official T3 Code CLI & Telegram transport analysis |
| [docs/architecture.md](docs/architecture.md) | Core subsystems, SQLite schema, and skill lifecycle |
| [docs/security.md](docs/security.md) | Threat model, permissions, secret handling, and prompt-injection defense |
| [docs/github-pr.md](docs/github-pr.md) | GitHub monitoring, rate limits, agent CLI and loopback hook |
| [docs/setup-telegram-gmail.md](docs/setup-telegram-gmail.md) | Telegram, Webhook, Gmail OAuth 2.0, systemd, backup & rollback guide |
| [docs/writing-skills.md](docs/writing-skills.md) | Adding new skills without modifying core |
| [docs/roadmap.md](docs/roadmap.md) | Delivery phases (Phase 0–6) |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contribution & clean-room guidelines |

---

## License

[MIT](LICENSE)
