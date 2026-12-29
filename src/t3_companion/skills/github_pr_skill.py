"""Independent read-only GitHub PR alerts, sharing the existing T3 snapshot."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Any

from t3_companion.core.skill import BaseSkill, CallbackRequest, CommandRequest, SkillRuntime
from t3_companion.core.storage import PRWatch
from t3_companion.core.types import (
    CommandSpec, Event, HealthStatus, InlineButton, OutgoingMessage, PermissionLevel, Priority,
)
from t3_companion.integrations.github_pr import (
    GitHubError, GitHubPRClientProtocol, PRRef, PRSnapshot, RateLimited, StdlibGitHubPRClient,
)
from t3_companion.skills.t3_code_skill import T3CodeSkill

logger = logging.getLogger(__name__)
_JOB = "sys:github_pr_poll"
_CI = {"passed": "✅", "failed": "🔴", "pending": "🟡", "none": "⚪"}


class GitHubPRSkill(BaseSkill):
    name = "github_pr"
    description = "Read-only GitHub PR monitoring and notification preferences"

    def __init__(self, client: GitHubPRClientProtocol | None = None) -> None:
        super().__init__()
        self._client = client
        self._watches: dict[str, PRWatch] = {}
        self._errors: dict[str, str] = {}
        self._poll_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    @property
    def commands(self) -> list[CommandSpec]:
        return [CommandSpec("pr", "GitHub pull requests", PermissionLevel.ACTION,
                            usage="[watch <url> | unwatch <url> | check | mute | unmute]")]

    async def setup(self, runtime: SkillRuntime) -> None:
        await super().setup(runtime)
        cfg = runtime.config.github_pr
        runtime.scheduler.register_handler("github_pr.poll", self._scheduled)
        if not cfg.enabled:
            runtime.scheduler.cancel_job(_JOB)
            return
        self._watches = runtime.storage.pr_watches()
        if cfg.sync_t3_threads and runtime.config.t3_code.enabled:
            runtime.event_bus.subscribe("t3.snapshot", self._sync_links)
        if not runtime.config.app.dry_run:
            self._client = self._client or StdlibGitHubPRClient(cfg)
        if self._client:
            runtime.scheduler.schedule_interval(job_id=_JOB, handler="github_pr.poll",
                                                interval_seconds=cfg.poll_interval_seconds)

    async def shutdown(self) -> None:
        assert self.runtime
        self.runtime.event_bus.unsubscribe("t3.snapshot", self._sync_links)
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _active(self) -> list[PRWatch]:
        return [w for w in self._watches.values() if w.state == "active"]

    def _save(self, watch: PRWatch) -> None:
        assert self.runtime
        self.runtime.storage.save_pr_watch(watch)
        self._watches[watch.key] = watch

    async def _sync_links(self, event: Event) -> None:
        assert self.runtime
        # When several threads link the same PR, prefer the one with an active T3 watch.
        complete = event.payload.get("complete", True)
        links: dict[str, tuple[str, bool]] = {}
        for thread in event.payload["threads"]:
            for pr in thread.pull_requests:
                if pr.ref.key not in links or pr.watching:
                    links[pr.ref.key] = thread.link, pr.watching
        for key, (url, watching) in links.items():
            watch = self._watches.get(key)
            if watch is None:
                if len(self._active()) >= self.runtime.config.github_pr.max_watched_prs:
                    continue
                watch = PRWatch(key, "t3")
            elif not complete and watch.agent_watching and not watching:
                continue
            elif watch.state != "active" or (watch.thread_link, watch.agent_watching) == (url, watching):
                continue
            watch.thread_link, watch.agent_watching = url, watching
            self._save(watch)
        if not complete:
            return
        for watch in self._active():
            if watch.agent_watching and watch.key not in links:
                watch.agent_watching = False
                self._save(watch)

    async def _scheduled(self, payload: dict[str, Any]) -> None:
        assert self.runtime
        if self.runtime.notifications.pr_notifications_enabled_since() is None or not self._active():
            return
        # A long GitHub poll must never hold up reminders, mail or T3 polling.
        if not self._poll_lock.locked() and (not self._task or self._task.done()):
            self._task = asyncio.create_task(self._background_poll(), name="github-pr-poll")

    async def _background_poll(self) -> None:
        try:
            await self.poll()
        except Exception:
            logger.exception("PR background poll failed")

    async def poll(self, *, manual: bool = False, only: PRWatch | None = None) -> None:
        assert self.runtime
        if not self._client:
            return
        alerts = self.runtime.notifications
        async with self._poll_lock:
            for watch in [only] if only else self._active():
                if watch.state != "active":
                    continue
                if not manual and alerts.pr_notifications_enabled_since() is None:
                    break
                started = time.time()
                try:
                    result = await self._client.fetch(PRRef.parse(watch.key), watch.snapshot)
                    # The user may unsubscribe or mute while awaiting HTTP.
                    if watch.state != "active" or self._watches.get(watch.key) is not watch:
                        continue
                    self._errors.pop(watch.key, None)
                    since = alerts.pr_notifications_enabled_since()
                    if watch.snapshot and since is not None and watch.updated_at >= since:
                        await self._notify_changes(watch, result)
                    if watch.state != "active":
                        continue
                    if result.state in {"merged", "closed"}:
                        watch.state = "closed"
                    snapshot = result.persistent()
                    if snapshot != watch.snapshot or (since is not None and watch.updated_at < since):
                        watch.snapshot = snapshot
                        watch.updated_at = started
                        self._save(watch)
                except RateLimited:
                    self._errors[watch.key] = "rate limit"
                    logger.warning("GitHub rate limit; deferring PR checks")
                    break
                except GitHubError as exc:
                    self._errors[watch.key] = str(exc)
                    logger.warning("GitHub PR check failed for %s: %s", watch.key, exc)
                except Exception as exc:
                    self._errors[watch.key] = type(exc).__name__
                    logger.exception("PR update failed for %s", watch.key)

    async def _notify_changes(self, w: PRWatch, new: PRSnapshot) -> None:
        assert self.runtime
        old = w.snapshot
        ref = PRRef.parse(w.key)
        buttons = [InlineButton(self.t(en="Open PR", ru="Открыть PR"), url=ref.url)]
        if w.thread_link.startswith("https://app.t3.codes/threads/"):
            buttons.append(InlineButton(self.t(en="T3 thread", ru="Тред T3"), url=w.thread_link))
        suffix = self.t(en="\n🤖 T3 agent watching", ru="\n🤖 Агент T3 следит за PR") if w.agent_watching else ""

        async def send(kind: str, label: str, details: str = "", *, high: bool = False) -> None:
            assert self.runtime
            if w.state != "active":
                return
            text = f"{label} — {w.key}" + (f"\n{details}" if details else "") + suffix
            outcome = await self.runtime.notifications.notify_result(
                text, category="pr", priority=Priority.HIGH if high else Priority.NORMAL,
                dedup_key=f"pr:{w.key}:{kind}", buttons=[buttons],
            )
            logger.info("GitHub PR %s %s: %s", w.key, kind.split(':')[0], outcome)

        if new.state == "merged":
            await send("merged", self.t(en="🟣 PR merged", ru="🟣 PR влит"))
            return
        if new.state == "closed":
            await send("closed", self.t(en="⚫ PR closed", ru="⚫ PR закрыт"))
            return
        if new.conflict is True and not old.get("conflict"):
            await send(f"conflict:{new.sha}", self.t(en="⚠️ Merge conflicts", ru="⚠️ Конфликты при слиянии"), high=True)
        elif new.conflict is False and old.get("conflict") is True:
            await send(f"resolved:{new.sha}", self.t(en="✅ Conflicts resolved", ru="✅ Конфликты устранены"))
        head_changed = new.sha != old["sha"]
        if new.ci == "failed" and (head_changed or old["ci"] != "failed"
                                   or set(new.failed).difference(old["failed"])):
            fingerprint = hashlib.sha256('\n'.join(new.failed).encode()).hexdigest()[:12]
            await send(f"failed:{new.sha}:{fingerprint}", self.t(en="🔴 CI failed", ru="🔴 Проверки упали"),
                       "\n".join("• " + name for name in new.failed[:5]), high=True)
        elif new.ci == "passed" and (head_changed or old["ci"] != "passed"):
            await send(f"passed:{new.sha}", self.t(en=f"✅ CI passed ({new.passed})",
                                                   ru=f"✅ Проверки пройдены ({new.passed})"))
        notes = [r for r in new.remarks if not r.bot or self.runtime.config.github_pr.notify_bot_comments]
        # Batch bursts, e.g. a review with many inline comments, into a single message.
        if notes:
            lines = []
            for note in notes[:8]:
                icon = "🤖" if note.bot else "👀" if note.kind == "review" else "💬"
                subject = f" {note.state}" if note.state else ""
                lines.append(f"{icon} @{note.author}{subject}: {note.body}".rstrip(": "))
            if len(notes) > 8:
                lines.append(self.t(en=f"+{len(notes)-8} more on GitHub", ru=f"Ещё на GitHub: {len(notes)-8}"))
            last = notes[-1]
            await send(f"{last.kind}:{last.id}",
                       self.t(en="💬 Comments and reviews", ru="💬 Комментарии и ревью"),
                       "\n".join(lines), high=any(r.state == "CHANGES_REQUESTED" for r in notes))

    def _summary(self, w: PRWatch) -> str:
        snap = w.snapshot
        state = snap.get('state', '…')
        ci = _CI.get(snap.get('ci', ''), '⚪')
        flags = (' ⚠️' if snap.get('conflict') else '') + (' 🤖 T3' if w.agent_watching else '')
        if w.key in self._errors:
            flags += f" ⚠️ {self._errors[w.key]}"
        return f"{ci} {w.key} · {state}{flags}"

    def _render(self, note: str = "") -> OutgoingMessage:
        assert self.runtime
        alerts = self.runtime.notifications
        muted = alerts.is_pr_muted()
        watches = self._active()
        lines = [note] if note else []
        lines.append(f"🔀 GitHub PR ({len(watches)})")
        if not alerts.is_notifications_enabled():
            lines.append(self.t(en="Global mute: /settings notify on", ru="Общая пауза: /settings notify on"))
        if muted:
            lines.append(self.t(en="🔕 PR paused: /pr unmute", ru="🔕 PR на паузе: /pr unmute"))
        lines.extend(self._summary(w) for w in watches)
        lines.append("\n/pr watch owner/repo#123 · /pr unwatch #123")
        buttons = [[InlineButton(self.t(en="Check now", ru="Проверить"), callback_data="github_pr:check:"),
                    InlineButton(self.t(en="Resume PR", ru="Включить PR") if muted else
                                 self.t(en="Pause PR", ru="Пауза PR"),
                                 callback_data="github_pr:unmute:" if muted else "github_pr:mute:")]]
        for w in watches[:4]:
            buttons.append([InlineButton(f"🔗 {w.key[:55]}", url=PRRef.parse(w.key).url)])
        return OutgoingMessage(text="\n".join(lines), buttons=buttons)

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        assert self.runtime
        if req.action not in {"check", "mute", "unmute"}:
            return None
        self.runtime.permissions.check(user_id=req.user_id, action="cmd:pr", level=PermissionLevel.ACTION)
        return await self._command([req.action])

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        return await self._command(req.args)

    async def _command(self, args: list[str]) -> OutgoingMessage:
        assert self.runtime
        cfg = self.runtime.config.github_pr
        action = args[0].lower() if args else "list"
        if action in {"mute", "unmute"} and len(args) == 1:
            self.runtime.notifications.set_pr_muted(action == "mute")
            return self._render()
        if not cfg.enabled:
            return OutgoingMessage(self.t(en="Enable github_pr.enabled in config.toml.",
                                          ru="Включите github_pr.enabled в config.toml."))
        if action == "list":
            return self._render()
        if action == "check" and len(args) == 1:
            if self._poll_lock.locked():
                return self._render(self.t(en="Check in progress.", ru="Проверка уже идёт."))
            t3 = self.runtime.registry.get_skill("t3_code")
            if cfg.sync_t3_threads and self.runtime.config.t3_code.enabled and isinstance(t3, T3CodeSkill):
                try:
                    await t3.sync_pr_links()
                except (OSError, ValueError):
                    logger.warning("T3 snapshot unavailable; checking previously linked PRs")
            await self.poll(manual=True)
            return self._render()
        if action in {"watch", "unwatch"} and len(args) == 2:
            raw = args[1]
            if action == "unwatch" and raw.startswith("#"):
                matches = [w.key for w in self._active() if w.key.endswith(raw)]
                if len(matches) == 1:
                    raw = matches[0]
            try:
                ref = PRRef.parse(raw)
            except ValueError:
                return OutgoingMessage(self.t(en="Specify a GitHub PR URL or owner/repo#123.",
                                              ru="Укажите ссылку на GitHub PR или owner/repo#123."))
            watch = self._watches.get(ref.key)
            if action == "unwatch":
                if not watch or watch.state != "active":
                    return OutgoingMessage(self.t(en="Not watched.", ru="Нет такой подписки."))
                watch.state = "unwatched"
                watch.snapshot = {}
                self._errors.pop(ref.key, None)
                self._save(watch)
                return self._render(self.t(en=f"Removed {ref.key}", ru=f"Отписка: {ref.key}"))
            if not watch or watch.state != "active":
                if len(self._active()) >= cfg.max_watched_prs:
                    return OutgoingMessage(self.t(en="Watch limit reached.", ru="Достигнут лимит подписок."))
                watch = PRWatch(ref.key, "manual")
                self._save(watch)
            if self._poll_lock.locked():
                return self._render(self.t(en="Check in progress.", ru="Проверка уже идёт."))
            await self.poll(manual=True, only=watch)
            return self._render(self._summary(watch) if watch.state == "closed" else "")
        return OutgoingMessage("/pr · /pr watch <url> · /pr unwatch <url> · /pr check · /pr mute · /pr unmute")

    async def health_check(self) -> HealthStatus:
        assert self.runtime
        detail = f"{len(self._active())} active, {len(self._errors)} errors" if self.runtime.config.github_pr.enabled else "disabled"
        return HealthStatus(self.name, not self._errors, detail)
