# AGENTS.md — Guide for AI Coding Agents Working on `t3-companion`

This file defines the non-negotiable architectural invariants, security boundaries, and verification commands for AI coding agents (Claude Code, Codex, Gemini, Cursor, etc.) contributing to **T3 Companion**.

---

## 1. Core Invariants (Do Not Break)

1. **Zero third-party runtime dependencies:** Everything under `src/t3_companion/` MUST use the Python 3.13 standard library only (`asyncio`, `sqlite3`, `tomllib`, `zoneinfo`, `urllib`, `http`, `email`, `html.parser`, `ctypes`, `hmac`). Do not introduce `requests`, `aiohttp`, `aiogram`, `sqlalchemy`, Docker, Redis, or heavy frameworks into runtime code.
2. **Deterministic first, AI strictly opt-in:** All core features (server monitor, reminders, Gmail rule filtering, Browser on Demand, T3 Code read-only monitoring) MUST function cleanly with `ai.enabled = false`. Never require an LLM call for routine commands.
3. **Single-process modular core:** Keep one lightweight `asyncio` process (target < 50 MiB RSS, < 1% idle CPU, zero busy polling).
4. **Clean-room open-source:** NEVER commit personal domains, VPS hostnames, Telegram User IDs, OAuth client IDs, real secrets, or local paths (`config.toml`, `secrets/`, `data/` are gitignored). All code, comments, commit messages, and technical docs are in **English**; bot user-facing strings are bilingual (**EN / RU**) via `core/i18n.py` (`app.language = "en"` in `config.example.toml`, live-switchable via `/settings lang en|ru`).

---

## 2. Repository Map

```text
src/t3_companion/
├── __main__.py              # CLI: run, check-config, dry-run, gmail-auth, backup, benchmark
├── config.py                # TOML loader, strict security/range validation, secret indirection
├── logging_setup.py         # Rotating logger + global SecretRedactor
├── core/
│   ├── types.py             # PermissionLevel, Priority, InlineButton, OutgoingMessage, CommandSpec, ToolSpec
│   ├── i18n.py              # Bilingual EN / RU resolver (SQLite live override + config fallback)
│   ├── storage.py           # SQLite WAL, schema migrations, FTS5 memory, dedup, redacted audit_log
│   ├── permissions.py       # READ/ACTION/CONFIRM/DENY + single-use cryptographic TTL tokens
│   ├── event_bus.py         # Async pub/sub with per-subscriber error isolation
│   ├── notifications.py     # Quiet hours (explicit IANA TZ), dedup, cooldown, hysteresis + recovery
│   ├── scheduler.py         # Persistent once/interval/daily jobs, restart recovery, retry backoff
│   ├── skill.py             # BaseSkill contract + SkillRegistry
│   └── engine.py            # CompanionEngine (multi-channel Telegram + Discord auth, dedup, routing)
├── transport/
│   ├── base.py              # Protocols, 4096-char chunking, Update parser
│   ├── telegram_api.py      # Official Telegram Bot API HTTPS client (429 backoff, multipart)
│   ├── polling.py           # LongPollingTransport (default, zero inbound ports)
│   ├── webhook.py           # WebhookTransport (loopback-only + X-Telegram-Bot-Api-Secret-Token)
│   ├── discord_ws.py        # Minimal RFC 6455 asyncio WebSocket client (pure stdlib)
│   ├── discord_api.py       # Official Discord REST v10 client (2000-char chunking, Slash Commands, ActionRows)
│   ├── discord_gateway.py   # Discord Gateway v10 transport (heartbeat, resume, interaction defer)
│   └── dry_run.py           # Offline DryRunBotClient + DryRunTransport
├── integrations/
│   ├── system_metrics.py    # /proc reader, PSS via smaps_rollup, read-only systemctl is-active
│   ├── gmail_client.py      # Official Gmail REST API + OAuth2 (gmail.readonly) + OTP scrubber
│   ├── browser_runtime.py   # Managed Firefox-on-Demand, lockfile check, X11 MIT-SCREEN-SAVER + /proc/net/tcp
│   ├── t3_code.py           # Official T3 Code CLI read-only wrapper (JSON)
│   ├── news_clients.py      # Official RSS/Atom/YouTube reader + Official X API v2 client with daily cost cap
│   └── ai_router.py         # OpenAI-compatible & Gemini adapters, fallback, tool guard, injection framing
└── skills/
    ├── core_skill.py        # /start /help /health /settings /mute /unmute /memory /cancel
    ├── server_monitor.py    # /status /processes + proactive hysteresis alerts
    ├── reminders.py         # /remind /tasks
    ├── gmail_skill.py       # /mail /digest /unread + daily digest + inline triage
    ├── browser_skill.py     # /browser /gemini /stopbrowser + inactivity watcher
    ├── t3_code_skill.py     # /projects /threads /agents + status transition alerts
    └── news_skill.py        # /news [@handle|all|rss|x], /subs, /unsub + opt-in daily AI news digest
```

---

## 3. Hard Security Boundaries (Never Violate)

- **No arbitrary shell execution:** Never add a shell-exec command or AI tool. Subprocess calls must use `create_subprocess_exec` with explicit argument lists (`shell=False`) and validated inputs.
- **Permission levels:** Every command and AI tool must declare `READ`, `ACTION`, `CONFIRM`, or `DENY`. State-disrupting operations must use `PermissionManager.create_confirmation(...)`.
- **Gmail v1 is strictly read-only:** Never add send/delete/modify scopes or endpoints; keep `scrub_sensitive_text(...)` active on email output.
- **Browser on Demand:** Never automate Gemini Web prompts, extract cookies, bypass CAPTCHAs, or kill unrelated Firefox / T3 `chrome-headless-shell` processes.
- **T3 Code integration:** Only use official CLI/API interfaces. Never write directly to internal T3 Code SQLite databases or extract browser cookies.
- **Prompt-injection defense:** Untrusted external text sent to `AIRouter` MUST use `wrap_untrusted_content(...)` and pass `tools=[]`.
- **Secret redaction:** Register every loaded secret with `GLOBAL_REDACTOR.register(...)`. Never embed tokens/passwords in URLs or `callback_data`.

---

## 4. Adding a New Skill

1. Create `src/t3_companion/skills/<name>_skill.py` subclassing `BaseSkill` (see `docs/writing-skills.md`).
2. Add any new external API client as a `Protocol` + concrete adapter under `src/t3_companion/integrations/`.
3. Add typed config fields + validation in `src/t3_companion/config.py` and document defaults in `config.example.toml`.
4. Register the skill in `build_default_registry()` in `src/t3_companion/core/engine.py`.
5. Add unit + negative-security tests under `tests/`.

---

## 5. Mandatory Verification Before Finishing Any Change

Run all checks from the repository root:

```bash
# 1. Full test suite (unit, integration, auth, prompt-injection, secret-redaction)
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 2. Example config validation
PYTHONPATH=src python3 -m t3_companion check-config --config config.example.toml

# 3. Bytecode compile check
python3 -m compileall -q src tests

# 4. Offline dry-run smoke test
PYTHONPATH=src python3 -m t3_companion dry-run --cmd "/start" --cmd "/help" --cmd "/health"
```
