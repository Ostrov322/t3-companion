# Security Model — T3 Companion

Because this assistant runs on a VPS containing active development workspaces and corporate access paths, security is enforced by architecture rather than convention.

---

## 1. Threat Model

| Threat | Mitigation |
| --- | --- |
| Unauthorized Telegram user or group chat | Strict `allowed_user_ids` allowlist checked at engine ingress; non-private chats rejected by default (`private_chats_only = true`). |
| Forged webhook `POST` requests | Loopback-only bind (`127.0.0.1`) + mandatory `X-Telegram-Bot-Api-Secret-Token` checked via constant-time `hmac.compare_digest` + payload size cap (256 KiB). |
| Callback replay / forged inline buttons | Confirmation tokens are 128-bit cryptographic random nonces bound to `(user_id, action_id, payload_hash)` with a short TTL (default 120s) and deleted immediately upon first use. |
| Indirect prompt injection (via emails, thread titles, web snippets) | 1. Untrusted data is strictly separated from system instructions inside XML-like data boundaries (`<untrusted_content>`).<br>2. AI tools are strictly allowlisted and cannot invoke `DENY` or arbitrary shell actions.<br>3. Any AI-proposed `CONFIRM` action still requires explicit human button confirmation.<br>4. Email summarization never has write tools attached. |
| Secret exfiltration via logs or Telegram | 1. Centralized `SecretRedactor` filters bot tokens, OAuth refresh/access tokens, Bearer headers, API keys, and OTP/verification codes.<br>2. Secrets are loaded from environment variables or `0600` files, never committed to git or stored in `audit_log`.<br>3. Email OTP/verification-code scrubber masks 4–8 digit security codes and token strings before sending summaries to Telegram. |
| Privilege escalation / host compromise | Runs as an unprivileged user (dedicated system user recommended), zero passwordless `sudo`, zero arbitrary shell execution, hardened `systemd` unit (`NoNewPrivileges=true`, `ProtectSystem=strict`, `PrivateTmp=true`, `MemoryMax=128M`). |
| Browser session / profile corruption | Lockfile check (`parent.lock` / `.parentlock`) prevents concurrent launches against an active profile; managed PID tracking ensures `/stopbrowser` never kills unrelated Firefox or T3 headless Chrome processes; no passwords/tokens in noVNC URLs. |
| ToS / policy violations (Gemini Web / Gmail) | `/gemini` strictly opens `https://gemini.google.com/` in a regular browser for manual use. No DOM scraping, no automated prompt submission, no cookie extraction, no CAPTCHA automation. Gmail uses official OAuth 2.0 with read-only scope (`gmail.readonly`). |

---

## 2. Permission Levels

| Level | Policy | Examples |
| --- | --- | --- |
| `READ` | Executes immediately for authorized user | `/status`, `/processes`, `/health`, `/mail`, `/unread`, `/projects`, `/threads`, `/agents` |
| `ACTION` | Executes bounded local operation for authorized user | `/browser`, `/gemini`, `/remind`, `/settings`, `/digest` |
| `CONFIRM` | Generates single-use inline confirmation prompt (`Confirm` / `Cancel`, TTL 120s) | `/stopbrowser` (active managed session), `/memory clear` |
| `DENY` | Always rejected and recorded in audit log | Arbitrary shell execution, reading arbitrary host files/secrets, deleting workspace files, sending/deleting emails |

---

## 3. Data Privacy & External AI Controls

- External AI providers are **disabled by default** (`ai.enabled = false`).
- Email content is **never** sent to external AI providers unless `gmail.allow_ai_summary = true` is explicitly set by the user.
- Long-term memory can be inspected (`/memory list`), pruned (`/memory delete <id>`), cleared (`/memory clear`), exported (`/memory export`), or disabled entirely (`/settings`).

---

## 4. Secret Handling Rules

- `config.example.toml` contains placeholder paths/env var names only — never real secrets.
- Production secrets must live in `0600` files (e.g., `/etc/t3-companion/secrets/` or `~/.config/t3-companion/secrets/`) or `EnvironmentFile` owned by the service user.
- OAuth refresh tokens are stored with `0600` file permissions outside the git repository.
