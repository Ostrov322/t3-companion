# GitHub pull request alerts and local agent notifications

Both features are opt-in. Neither starts agents, calls an LLM, writes to GitHub or changes the built-in T3 PR watcher. The background monitor uses the standard Python library and the existing process and SQLite database.

## Setup

Copy the `[github_pr]` and `[local_notify]` sections from `config.example.toml`, set `enabled = true` for the features you want, and restart the bot. Use absolute paths when running under systemd. The defaults are 60 seconds between GitHub polls and at most 20 active PRs. The monitor only talks to `api.github.com` via HTTPS. Other forge hosts are ignored.

For regular monitoring use a read-only token with access to the relevant repositories, PRs, issue comments, checks and commit statuses. Set `GH_TOKEN` in the daemon environment or point `github_pr.token_file` at a `0600` plain token or `GH_TOKEN=...` file. No shell is run. The unauthenticated public API budget is small (typically 60 requests per hour per IP), and the bot makes six requests per open PR per poll before pagination. Authenticated `304` responses do not consume the primary rate limit. Each resource/page has its own ETag, including checks and statuses for the current head SHA. The client observes rate limit reset and retry headers. A failed refresh does not overwrite the previous successful snapshot.

## Bot commands

- `/pr` shows subscriptions, CI indicators (⚪ no checks, 🟡 pending, 🔴 failed, ✅ passed), conflicts and the last known T3 watch indicator. It doesn't call GitHub.
- `/pr watch https://github.com/owner/repo/pull/42` or `/pr watch owner/repo#42` subscribes and reads the initial state. No historical comments are sent. New comments, inline feedback and reviews are grouped per PR per poll, with up to eight previews. Set `notify_bot_comments = false` to omit bot remarks.
- `/pr unwatch owner/repo#42` (or `#42` if unique) stops the bot subscription and prevents rediscovery. `/pr watch` explicitly subscribes again. Merge or close ends polling after a final update. The bot stores normalized summaries, IDs and ETags, not raw GitHub responses or comment bodies.
- `/pr mute` and `/pr unmute` control GitHub polling and PR notifications (including agent summaries), not T3 status alerts or mail. After a pause the first successful refresh re-establishes the baseline. `/settings notify off` pauses all proactive alerts. Quiet hours suppress delivery except for critical alerts.
- `/mute` pauses the T3 status poll, **not** known GitHub subscriptions. Normally the bot discovers linked PRs from the existing T3 poll without adding another T3 request. `/pr check` explicitly refreshes links and checks active PRs, even during a pause, without bypassing delivery preferences. Disable `sync_t3_threads` for manual subscriptions only.

## Local agent bridge

Enable `local_notify` on the same host as the daemon. Do not proxy or expose this listener. On the first start the daemon creates `local_notify.token` in its data directory with mode `0600`, unless a separate `token_file` or `T3_COMPANION_LOCAL_NOTIFY_TOKEN` is configured. Use a random private secret of at least 32 characters, not the Telegram or GitHub token. Restrict who can read the file: the bearer authorizes sending messages to the bot's configured recipients. It cannot change recipients or run commands.

For a PR watched by T3, ask the agent to notify you **only when it has a new conclusion, a fix, or a question**, rather than repeating raw CI events. The agent must call the CLI; the bot never modifies an existing T3 thread. Use `T3_COMPANION_CONFIG` or `-c` to select the daemon config. Run from a trusted checkout or an installed CLI, with the same access to the local hook token. Do not include secrets in messages.

```sh
printf '%s\n' 'Fixed the test and pushed the change.' | t3-companion notify \
  -c /etc/t3-companion/config.toml --category pr --priority normal \
  --pr 'owner/repo#42' --title 'CI update' \
  --dedup-key 'pr:owner/repo#42:agent:commit-id' --message -
```

The CLI posts JSON to `http://127.0.0.1:8788/api/v1/notify` with a Bearer header. `GET /healthz` returns only liveness. `message` is required; optional keys: `category` (`pr` by default, `t3`, `general`), `priority` (`low`, `normal`, `high`, `critical`), `title`, `pr`, `url`, `url_label`, `dedup_key`. PR buttons use canonical GitHub PR links. Requests with `Origin`, bad authorization, oversized bodies, non-JSON content or invalid fields are rejected. The default body limit is 16 KiB, with up to 20 accepted requests per minute. The audit log records category, priority and delivery result, not the body. Responses include `delivered` and `reason` (`sent`, `muted`, `quiet_hours`, `deduplicated` or `no_recipients`).

Deduplication is by category and key, not fuzzy text matching. Reuse an explicit event key such as `pr:owner/repo#42:merged` or `pr:owner/repo#42:review:123` to suppress the same event within the daemon's deduplication window. Without a key the bridge hashes the redacted content and link. Use a distinct key for an agent's actual fix. The short-term cache is in memory; GitHub change tracking survives restarts in SQLite.
