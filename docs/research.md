# Phase 0 Research — Infrastructure, Integrations, and Trade-offs

This document records the factual read-only audit of the target VPS environment, existing companion infrastructure (`t3-vps-tools`), official `T3 Code` interfaces, Telegram Bot API transport options, and architectural lessons from contemporary local AI assistants.

---

## 1. Host Environment Audit (Verified)

| Property | Observed Value | Architectural Impact |
| --- | --- | --- |
| OS & Kernel | Debian 13 (trixie), Linux 6.12 x86_64 | Modern `systemd` (257), `/proc/<pid>/smaps_rollup` available for accurate PSS |
| CPU | 4 vCPU (AMD EPYC Rome) | Plenty of headroom for event-driven async I/O |
| RAM / Swap | 7.8 GiB RAM, 0 B Swap | Tight memory envelope; persistent browser consumes ~4+ GiB when left open |
| Disk | 125 GiB root (~82 GiB free) | Ample room for SQLite state + rotated logs |
| Go toolchain | **Not installed** | Cannot build Go binaries without installing system packages |
| Python | **Python 3.13.5** + SQLite 3.46.1 (FTS5) + `venv` | Native, zero-dependency stdlib runtime (~20.8 MiB idle RSS measured) |
| Node.js | Node v22.23.4 + npm 10.9.9 (`node:sqlite` experimental) | ~43.7 MiB bare idle RSS before application deps |
| Desktop stack | `Xorg` (`:10`), `x11vnc` (`127.0.0.1:5910`), `websockify/noVNC` (`127.0.0.1:6080`), `Xvfb`, `openbox`, `firefox-esr` (153.7 ESR) | Existing authenticated noVNC endpoint behind gateway (`t3-vps-tools`); no new VNC ports needed |
| X11 idle libraries | `libX11.so.6` + `libXss.so.1` present | Real X11 input idle time (`XScreenSaverQueryInfo`) works directly via `ctypes` without installing `xprintidle` |

### Runtime Selection: Python 3.13 (Zero-Dependency Stdlib Core)

Although Go was listed as a preferred option, **Go is not installed on the VPS**, and installing system packages is out of scope without explicit confirmation. Comparing the two installed runtimes on this exact host:

- **Python 3.13.5 (`asyncio` + `sqlite3`):** `VmRSS = 20.8 MiB` (`RssAnon = 10.7 MiB`), stable built-in SQLite 3.46.1 with FTS5, built-in `tomllib`, `zoneinfo`, `ssl`, `email`, `html.parser`, `hmac`, `ctypes`, `unittest`. Zero third-party runtime dependencies eliminates supply-chain risk and keeps the idle footprint well under the 30–50 MiB target.
- **Node.js 22.23.4 (`node:sqlite`):** `VmRSS = 43.7 MiB` bare (and emits `ExperimentalWarning` for `node:sqlite`), typically growing to 65–95 MiB once TypeScript/runtime packages are loaded.

Therefore, **Python 3.13 stdlib-only runtime** is the optimal choice for both this VPS and open-source portability.

---

## 2. Existing Infrastructure (`t3-vps-tools`)

Audit of the companion `t3-vps-tools` repository and active systemd units confirmed:

- `t3-gateway.service` runs Nginx reverse-proxying local `T3 Code` (`127.0.0.1:3773`), `/tools/` panel, and `/tools/browser/` (`auth_request`-protected proxy to `websockify/noVNC` on `127.0.0.1:6080`).
- `t3-browser-vnc.service` runs `x11vnc` on `127.0.0.1:5910` (reusing `:10` if active, or falling back to `Xvfb :11` + `openbox`).
- `t3-browser-novnc.service` runs `websockify --web=/usr/share/novnc 127.0.0.1:6080 127.0.0.1:5910`.
- `cloudflared.service` provides outbound-only tunnel ingress without opening public firewall ports.

**Reuse strategy:**
- `T3 Companion` does **not** duplicate file management, `/etc/hosts` editing, VPN orchestration, or noVNC proxying.
- For **Browser on Demand**, `T3 Companion` launches and tracks its own managed `firefox-esr` process on the configured display/profile and returns the user's configured protected noVNC URL (e.g., `https://<your-domain>/tools/browser/vnc.html`), never embedding tokens/passwords in URLs and never opening new public ports.
- It strictly isolates its managed PID from any pre-existing user `firefox-esr` session and from T3 Code's internal `chrome-headless-shell` processes.

---

## 3. Official T3 Code Integration Audit

Inspection of the installed `T3 Code` binary (`t3 v0.1.11`, running as `t3code.service` on `127.0.0.1:3773`) revealed official, supported CLI commands suitable for **read-only external integration**:

| Command | Capability | Output Format |
| --- | --- | --- |
| `t3 --version` | Installed T3 Code version check | Plain text (`t3 v0.1.11`) |
| `t3 status --json` | Service, connect, and LAN settings | Official JSON |
| `t3 thread list --project <path\|id> --json` | Threads for a project (newest first): `threadId`, `projectId`, `title`, `link`, `status`, `providerInstanceId`, `model`, `runtimeMode`, `settled`, `blockedOnThreadWait`, `pendingBackgroundTasks`, `parentThreadId`, `createdAt`, `updatedAt` | Official JSON array |
| `t3 thread show <threadId> --messages <N> --json` | Thread state and latest messages | Official JSON |

### Discovered Limitations (Documented Honestly)
1. **No `t3 project list` CLI subcommand:** `t3 project` exposes `add`, `remove`, and `rename`, while `/api/projects` over HTTP requires an authenticated browser session (`401` unauthenticated). Because `T3 Companion` must never extract browser cookies or read internal T3 databases directly, configured projects are declared explicitly in `config.toml` under `[[t3_code.projects]]` (name + local directory path), and the adapter queries `t3 thread list --project <path> --json` for each.
2. **No external streaming event bus:** External processes do not have a public WebSocket/SSE subscription without browser cookies. Therefore, thread status transitions (`running` -> `completed` / `failed` / `waiting`) are detected via low-frequency, configurable CLI polling (default 30–60s, disabled unless enabled in config) behind a clean `T3CodeAdapter` interface so a future official SDK/event stream can drop in without changing skill logic.
3. **MCP tools are session-scoped:** Rich MCP tools (`t3_thread_list`, `t3_project_list`, etc.) are available only inside an active T3 agent session via `t3 acp-mcp-bridge`, not to an independent daemon.

---

## 4. Telegram Bot API: Long Polling vs. Webhooks

Per the official Telegram Bot API specification, `getUpdates` (Long Polling) and `setWebhook` (Push Callback) are mutually exclusive delivery mechanisms.

| Criterion | Long Polling (`getUpdates`, `timeout=30`) | Webhook (`setWebhook` + `secret_token`) |
| --- | --- | --- |
| **Idle CPU & RAM** | **Negligible.** Holds 1 outbound HTTPS socket sleeping in kernel `epoll` for up to 30s per call (not busy polling). ~0.0% CPU, ~0 extra MiB RAM. | **Negligible.** Loopback HTTP listener sleeping in `epoll` until pushed. Comparable RAM. |
| **Inbound Network / Attack Surface** | **Zero inbound ports.** Purely outbound HTTPS to `api.telegram.org`. Works behind NAT/CGNAT with zero Nginx/Cloudflare edits. | Requires public HTTPS URL routed through Cloudflare Tunnel / Nginx to local port; exposes an internet-reachable webhook path. |
| **Authentication** | Outbound TLS to Telegram; bot token never exposed to inbound callers. | Must enforce `X-Telegram-Bot-Api-Secret-Token` (constant-time compare) + strict body size limits to reject spoofed `POST`s. |
| **Reliability & Recovery** | Persisted `offset` in SQLite guarantees at-least-once delivery across restarts (Telegram retains unconfirmed updates up to 24h). Strictly single-instance (`409 Conflict` if duplicated). | Immediate push; Telegram retries failed deliveries with backoff, supports horizontal scaling (`max_connections`), but requires fast `200 OK` ack and careful handling if tunnel/proxy drops. |
| **Operational Fit for This VPS** | **Best default** — zero changes to existing `cloudflared`/`nginx`, zero exposed surface, high reliability for single-user personal assistant. | **Supported opt-in** — ideal if the user later adds a dedicated Cloudflare Tunnel route for instant push delivery. |

**Decision:** Implement a pluggable `TelegramTransport` interface supporting:
1. `polling` (default): `getUpdates` with `timeout=30`, SQLite-persisted `offset`, exponential backoff with jitter on network blips, and explicit `409 Conflict` alerting.
2. `webhook` (opt-in): Loopback-only (`127.0.0.1:<port>`) async HTTP server verifying `X-Telegram-Bot-Api-Secret-Token` with `hmac.compare_digest`, enforcing payload caps, returning `200 OK` immediately after enqueuing, and managing `setWebhook`.
3. `dry_run`: Local interactive/scriptable transport requiring no Telegram token.

---

## 5. Architectural Lessons from OpenClaw & t3os

1. **Never rely on LLM prompt instructions for security (OpenClaw lesson):** Prompt injection (especially indirect injection via emails/web pages) and lexical shell-command filters fail reliably. Security boundaries must be enforced deterministically in Python code: allowlisted tools only, zero arbitrary shell execution, untrusted content isolation, and explicit permission gates (`READ` / `ACTION` / `CONFIRM` / `DENY`).
2. **Prevent time-shifted memory poisoning:** Never auto-ingest untrusted email or web bodies into long-term assistant memory. Long-term preferences are stored only by explicit user command.
3. **No unverified third-party skill marketplace:** Skills are compiled/registered in-repo with strict typed contracts; dynamic loading of arbitrary remote skills is forbidden.
4. **On-demand browser & display lifecycle (t3os lesson):** Ephemeral, explicitly tracked browser sessions with dedicated profile lock verification and multi-signal user-activity detection prevent multi-gigabyte RAM leaks while protecting user cookies and unrelated browser processes.
