# T3 Companion

**A lightweight, security-hardened personal autonomous AI assistant for self-hosted [T3 Code](https://t3.codes) VPS environments.**

`T3 Companion` runs 24/7 as a single zero-dependency Python 3.13 daemon (~20–30 MiB idle RAM), communicates with you via Telegram (Russian UI), monitors your VPS accurately, filters Gmail read-only, manages Firefox on Demand over your existing protected noVNC endpoint, tracks T3 Code agents/threads through the official CLI, and optionally routes natural-language requests through an isolated `AIRouter`.

---

## Key Features

- **Deterministic First, AI Optional:** Monitoring, reminders, Gmail rule-based filtering, Browser on Demand, and T3 Code read-only tracking run without spending a single LLM token.
- **Zero Third-Party Runtime Dependencies:** Built entirely on the Python 3.13 standard library (`asyncio`, `sqlite3` + FTS5, `tomllib`, `zoneinfo`, `urllib`, `ctypes`) for minimal attack surface and tiny RAM footprint.
- **Dual Telegram Transport:**
  - `polling` (default): outbound `getUpdates` long polling — zero open ports, zero Nginx/Cloudflare edits, persisted offset recovery.
  - `webhook` (opt-in): loopback-only (`127.0.0.1`) HTTP receiver verifying `X-Telegram-Bot-Api-Secret-Token` (`hmac.compare_digest`) for Cloudflare Tunnel push delivery.
  - `dry_run`: full local offline mode without tokens or side effects.
- **Strict 4-Tier Permission Model:** `READ` / `ACTION` / `CONFIRM` (single-use cryptographic TTL buttons) / `DENY` (blocks arbitrary shell execution, secret reads, and email mutations).
- **VPS Server Monitor (`/status`, `/processes`):** Aggregates multi-process memory using Linux PSS (`/proc/<pid>/smaps_rollup`) instead of inflated RSS sums, with hysteresis, cooldown, quiet hours, and recovery notifications.
- **Gmail Assistant (`/mail`, `/digest`, `/unread`):** Official Gmail API + OAuth 2.0 (`gmail.readonly`), incremental sync, SQLite deduplication, HTML/charset decoding, OTP/token scrubbing, and inline triage buttons.
- **Browser on Demand (`/browser`, `/gemini`, `/stopbrowser`):** Isolated managed Firefox profile with lockfile conflict checks, multi-signal real activity detection (X11 `MIT-SCREEN-SAVER` + VNC socket checks), pre-shutdown warnings with `+30 min` extend button, and strictly manual Gemini Web launch.
- **Official T3 Code Read-Only Integration (`/projects`, `/threads`, `/agents`):** Wraps official `t3` CLI JSON output with clickable thread links and opt-in completion/error/waiting notifications.
- **Phase 5 AI Router:** Pluggable `OpenAICompatible` and `Gemini` adapters, fallback policy, daily budget limits, allowlisted structured tool calling, and untrusted-content prompt-injection isolation.

---

## Quick Start (Offline Dry-Run)

```bash
# Validate example configuration
PYTHONPATH=src python3 -m t3_companion check-config --config config.example.toml

# Run non-interactive dry-run check (no Telegram or Gmail tokens needed)
PYTHONPATH=src python3 -m t3_companion dry-run --cmd "/start" --cmd "/status" --cmd "/processes" --cmd "/health"

# Or start interactive local dry-run REPL
PYTHONPATH=src python3 -m t3_companion dry-run

# Measure real idle RAM (RSS/PSS) and CPU
PYTHONPATH=src python3 -m t3_companion benchmark --seconds 3
```

---

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## Documentation

- [docs/research.md](docs/research.md) — Phase 0 VPS audit, `t3-vps-tools` reuse, official T3 Code CLI capabilities, Telegram Long Polling vs. Webhook analysis, and OpenClaw/`t3os` lessons
- [docs/architecture.md](docs/architecture.md) — Modular core architecture and subsystem contracts
- [docs/security.md](docs/security.md) — Threat model, permission levels, prompt-injection defense, and secret redaction
- [docs/roadmap.md](docs/roadmap.md) — Implementation phases (Phase 0–6)
- [docs/setup-telegram-gmail.md](docs/setup-telegram-gmail.md) — Step-by-step Telegram, Cloudflare Webhook, Gmail OAuth 2.0, systemd deployment, backup, and rollback instructions
- [docs/writing-skills.md](docs/writing-skills.md) — How to add new skills without modifying core

---

## License

[MIT](LICENSE)
