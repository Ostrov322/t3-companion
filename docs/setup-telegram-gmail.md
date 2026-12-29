# Setup Guide: Telegram, Gmail OAuth 2.0, and Production Deployment

This guide covers connecting credentials safely and deploying `T3 Companion` on Debian 13 without modifying existing services prematurely.

---

## 1. Local Offline Test First (Zero Secrets)

Before connecting any tokens, verify everything works locally in dry-run mode:

```bash
cd /path/to/t3-companion
PYTHONPATH=src python3 -m t3_companion dry-run --cmd "/start" --cmd "/status" --cmd "/health"
```

---

## 2. Telegram Bot Setup

### Step 2.1 — Create a Bot & Find Your User ID
1. In Telegram, open `@BotFather` and run `/newbot`.
2. Copy the issued Bot Token (keep it secret; never paste it into git or `config.toml`).
3. Find your numeric Telegram User ID (e.g., via `@userinfobot` or by checking a test `getUpdates` response).

### Step 2.2 — Store Secrets Safely
Create a local config and `0600` secrets file:

```bash
cp config.example.toml config.toml
chmod 600 config.toml
```

Edit `config.toml`:
- Set `telegram.allowed_user_ids = [<YOUR_NUMERIC_ID>]`.
- Set `app.timezone` to your explicit IANA timezone (e.g., `"Europe/Moscow"` or `"Europe/Berlin"`).
- Review `browser.novnc_url` and `t3_code.cli_binary`. By default the bot polls the local T3 service on port `3773` every 30 seconds. Set `t3_code.api_port` if needed. The service user needs access to the matching T3 home and CLI for a short-lived `orchestration:read` session.
- `t3_code.notification_projects = []` includes all current and future projects. To limit alerts, set e.g. `notification_projects = ["Demo", "Work"]` under `[t3_code]` and restart. Names match `/projects` without regard to case. This does not hide projects from manual commands. `/mute <project>` can narrow alerts further; `/unmute` cannot override the config.
- `/mute` pauses only T3 Code agent alerts and background T3 requests; scheduled mail and other notifications are unaffected. Manual commands still work. `/unmute` resumes polling on the next interval without replaying completions from the pause. Muting a single project does not pause polling.
- Optional `[[t3_code.projects]]` entries provide display aliases by workspace path and a fallback for CLI-only installations. Set `auto_discover_projects = false` to use only these entries, or `notifications_enabled = false` to disable background checks.

Store the token in an environment file (or export it before running):

```bash
umask 077
cat <<'EOF' > secrets.env
T3_COMPANION_TELEGRAM_TOKEN=123456:REPLACE_WITH_REAL_TOKEN
EOF
chmod 600 secrets.env
```

### Step 2.3 — Choose Transport: Long Polling (Default) vs. Webhook
- **Long Polling (`transport = "polling"`, recommended default):**
  - Requires **zero inbound ports**, zero Cloudflare/Nginx changes, and uses ~0% idle CPU.
  - Validate config & run:
    ```bash
    set -a && source secrets.env && set +a
    PYTHONPATH=src python3 -m t3_companion check-config --config config.toml --require-secrets
    PYTHONPATH=src python3 -m t3_companion run --config config.toml
    ```
- **Webhook (`transport = "webhook"`, optional push mode behind Cloudflare Tunnel):**
  1. Generate a random secret token (`openssl rand -hex 32`) and save as `T3_COMPANION_WEBHOOK_SECRET` in `secrets.env`.
  2. In `config.toml`:
     ```toml
     transport = "webhook"
     webhook_listen_host = "127.0.0.1"
     webhook_listen_port = 8787
     webhook_path = "/telegram/webhook"
     webhook_public_url = "https://<your-tunnel-hostname>/telegram/webhook"
     ```
  3. Add an ingress route in your Cloudflare Tunnel config pointing `https://<your-tunnel-hostname>/telegram/webhook` -> `http://127.0.0.1:8787`.
  4. On startup, `T3 Companion` binds strictly to `127.0.0.1:8787`, calls `setWebhook` with `secret_token`, and rejects any request lacking the exact `X-Telegram-Bot-Api-Secret-Token` header.

---

## 3. Optional: Discord Bot Setup (Zero Dependencies, Zero Open Ports)

You can run Discord **instead of** Telegram (`telegram.enabled = false`, `discord.enabled = true`) or **alongside** Telegram in the same process.

1. Open [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** (e.g., `T3 Companion`).
2. Under **Bot** → click **Reset Token**, copy the Bot Token, and save it to `secrets/discord_bot_token` (`chmod 600`) or `T3_COMPANION_DISCORD_TOKEN` in `secrets.env`.
3. Enable **Developer Mode** in Discord (*Settings → Advanced*), then right-click your profile → **Copy User ID**.
4. Invite the bot to a private personal server via **OAuth2 → URL Generator** with scopes `bot` + `applications.commands` (permissions: `View Channel`, `Send Messages`, `Read Message History`, `Embed Links`, `Attach Files`).
5. In `config.toml`:
   ```toml
   [discord]
   enabled = true
   bot_token_file = "/path/to/secrets/discord_bot_token"
   allowed_user_ids = [123456789012345678]
   allowed_guild_ids = [987654321098765432]       # Empty = DM-only
   guild_id_for_slash_sync = 987654321098765432   # Instant /slash-command registration
   notify_channel_id = 0                          # 0 = DM, or set a private channel ID
   ```
6. Restart `t3-companion` — all `/slash` commands and interactive buttons register automatically without requiring the privileged `MESSAGE_CONTENT` intent.

### Discord privacy and routing

- Use slash commands or buttons in an allowed guild. Replies (including follow-ups) are
  ephemeral. Plain guild text is ignored, even with the message content intent. In DMs,
  plain commands and natural language also work. Sensitive input belongs in DMs.
- `/mail` has a numeric count, `/remind` has separate time and text fields, and `/pr`,
  `/memory`, `/news` and `/settings` have action menus. `/settings` suggests values for
  language, time zone and switches. Leave optional fields blank for the default action.
- Each notification is sent once per destination, not once per combination of users.
  The Gmail digest goes to every allowed user privately; reminders go only to their
  creator on the originating service (including reminders created from guild commands).
  Keep user lists restricted to trusted owners. Enable DMs from the bot: a blocked DM
  never falls back to a public channel. Settings, memory and subscription lists are
  still shared across trusted owners. Only the owner can list/cancel personal reminders.
  Reminders due during quiet hours are delayed until the end of the quiet period.
  `/settings tz` updates quiet hours and reschedules both daily digests immediately.
- On Discord, other categories use `notify_channel_id` or DMs when zero. Override with
  individual **private** channel IDs below. These IDs are explicit outbound destinations;
  the inbound `allowed_guild_ids` list does not validate membership of those channels.
  Messages in those channels are visible to all readers. `0` forces DMs for a category.

```toml
[discord.notification_channels]
monitor = 111111111111111111
t3 = 222222222222222222
pr = 333333333333333333
news = 444444444444444444
browser = 0
general = 0
```

Back up SQLite before upgrading. The first launch separates legacy Telegram update IDs
from Discord snowflakes and assigns old reminders by owner ID range. Restore the backup
if rolling back to a version without transport-aware storage.

---

## 4. Gmail OAuth 2.0 Setup (Strictly Read-Only)

1. Open Google Cloud Console -> Create/select a project -> Enable **Gmail API**.
2. Configure OAuth Consent Screen (**External** -> Testing mode, add your Gmail address as a Test User) with scope:
   - `https://www.googleapis.com/auth/gmail.readonly`
3. Create **OAuth Client ID** of type **Desktop app** (or Web app with redirect URI `http://127.0.0.1:8085/callback`).
4. Add `T3_COMPANION_GMAIL_CLIENT_ID` and `T3_COMPANION_GMAIL_CLIENT_SECRET` to `secrets.env`.
5. Set `gmail.enabled = true` in `config.toml`, then run:
   ```bash
   set -a && source secrets.env && set +a
   PYTHONPATH=src python3 -m t3_companion gmail-auth --config config.toml
   ```
6. Open the printed URL in your browser, approve read-only access, and paste the `code` query parameter. The refresh token is saved with `chmod 600`.
7. Set `gmail.daily_digest_enabled = true` to receive `/mail` at 10:00 local time. This repeats the latest messages (`gmail.latest_messages_limit`, default 10) even if none are new and reports an empty inbox. Only the global `/settings notify off` switch and quiet hours suppress delivery, not `/mute`. `/digest` remains the manual filtered summary.

---

## 4. Optional: AI News Digest (RSS + Official X API v2 Pay-Per-Use)

The `news` module (`/news`) is **disabled by default** (`news.enabled = false`).

- **Free mode (`$0/mo`):** Set `news.enabled = true` and configure any official RSS/Atom/YouTube feeds under `[[news.rss_feeds]]` (e.g., OpenAI News, Google DeepMind, Hugging Face, YouTube channel feeds `https://www.youtube.com/feeds/videos.xml?channel_id=...`).
- **Optional Official X API v2 mode (pay-per-use):**
  1. Create an app in the [X Developer Console](https://developer.x.com/), purchase pay-per-use credits ($0.005 per post read), and copy your **Bearer Token**.
  2. Save the Bearer Token in `secrets/x_bearer_token` (`chmod 600`) or `T3_COMPANION_X_BEARER_TOKEN` in `secrets.env`.
  3. In `config.toml`:
     ```toml
     [news]
     enabled = true
     daily_digest_enabled = true
     daily_digest_time = "09:30"
     x_api_enabled = true
     x_bearer_token_file = "/path/to/secrets/x_bearer_token"
     x_handles = ["OpenAI", "AnthropicAI", "xai", "sama", "elonmusk"]
     x_exclude_replies = true
     x_exclude_retweets = true
     x_max_posts_per_day = 25   # Hard cost cap: max 25 * $0.005 = $0.125/day (~$3.75/mo)
     ```
  4. `T3 Companion` permanently caches `handle -> user_id` and `since_id` in SQLite and enforces `x_max_posts_per_day` before every timeline call.

---

## 5. Production Deployment (`systemd`), Update, Rollback & Uninstall

### Deploy
```bash
sudo mkdir -p /etc/t3-companion /var/lib/t3-companion /var/log/t3-companion
sudo cp config.toml /etc/t3-companion/config.toml
sudo cp secrets.env /etc/t3-companion/secrets.env
sudo chmod 600 /etc/t3-companion/config.toml /etc/t3-companion/secrets.env
# Adapt User/Group and WorkingDirectory in deploy/t3-companion.service first
sudo cp deploy/t3-companion.service /etc/systemd/system/t3-companion.service
sudo cp deploy/logrotate.conf /etc/logrotate.d/t3-companion
sudo systemctl daemon-reload
sudo systemctl enable --now t3-companion.service
sudo systemctl status t3-companion.service
```

### Backup
The `backup` CLI uses SQLite's online backup API against a read-only source. It does not
apply schema migrations. Use a new destination file before starting updated code.
```bash
./deploy/backup.sh /etc/t3-companion/config.toml /var/backups/t3-companion
```

### Update & Rollback
```bash
# Tag current commit before updating for trivial rollback
git tag pre-update-$(date +%Y%m%d)
git pull --ff-only
PYTHONPATH=src python3 -m unittest discover -s tests
sudo systemctl restart t3-companion.service

# Rollback if needed:
# git checkout pre-update-YYYYMMDD && sudo systemctl restart t3-companion.service
```

### Clean Uninstall
```bash
sudo systemctl disable --now t3-companion.service
sudo rm -f /etc/systemd/system/t3-companion.service /etc/logrotate.d/t3-companion
sudo systemctl daemon-reload
# Optionally remove state/config after backing up:
# sudo rm -rf /etc/t3-companion /var/lib/t3-companion /var/log/t3-companion
```
