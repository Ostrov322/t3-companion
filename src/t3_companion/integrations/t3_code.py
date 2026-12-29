"""Read-only T3 Code integration via the local orchestration API and CLI."""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from t3_companion.config import T3CodeConfig, T3ProjectEntry
from t3_companion.integrations.github_pr import PRRef
from t3_companion.logging_setup import GLOBAL_REDACTOR

logger = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class T3LinkedPR:
    ref: PRRef
    watching: bool


def _linked_prs(item: dict[str, Any]) -> tuple[T3LinkedPR, ...]:
    links: dict[str, T3LinkedPR] = {}
    entries = item.get("pullRequests")
    if not isinstance(entries, list):
        entries = []
    for pr in [*entries, item.get("linkedPullRequest")]:
        if not isinstance(pr, dict) or pr.get("host", "github.com") != "github.com":
            continue
        try:
            ref = PRRef.parse(str(pr.get("url") or f"{pr['repository']}#{pr['number']}"))
        except (KeyError, ValueError):
            continue
        watching = pr.get("watch") is not None
        if watching or ref.key not in links:
            links[ref.key] = T3LinkedPR(ref, watching)
    return tuple(links.values())


@dataclass(slots=True, frozen=True)
class T3ThreadSummary:
    thread_id: str
    project_name: str
    project_id: str
    title: str
    status: str
    provider: str
    model: str
    link: str
    settled: bool
    blocked_on_wait: bool
    pending_background_count: int
    updated_at: str
    run_id: str = ""
    completed_at: str = ""
    pull_requests: tuple[T3LinkedPR, ...] = ()


@dataclass(slots=True, frozen=True)
class T3ServiceInfo:
    available: bool
    version: str
    connect_enabled: bool
    lan_enabled: bool
    detail: str = ""


class PartialThreadList(list[T3ThreadSummary]):
    """Best-effort CLI results: missing threads are not evidence of removal."""


class T3CodeAdapterProtocol(Protocol):
    """Read-only T3 Code integration interface."""

    async def list_projects(self) -> list[T3ProjectEntry]: ...

    async def get_service_info(self) -> T3ServiceInfo: ...

    async def list_threads(
        self, project: T3ProjectEntry, *, limit: int | None = 10
    ) -> list[T3ThreadSummary]: ...

    async def list_all_threads(self, *, limit_per_project: int | None = 10) -> list[T3ThreadSummary]: ...


def parse_t3_threads_json(raw_json: str, project_name: str, limit: int | None = 10) -> list[T3ThreadSummary]:
    """Parse JSON output of `t3 thread list --project <path> --json`."""
    data = json.loads(raw_json)
    if not isinstance(data, list):
        raise ValueError("Invalid T3 thread list")
    return [_summary(item, project_name) for item in data[:limit] if isinstance(item, dict)]


def _summary(item: dict[str, Any], project_name: str, environment_id: str = "") -> T3ThreadSummary:
    pending = item.get("pendingBackgroundTasks")
    thread_id = str(item.get("threadId") or item.get("id") or "")
    link = str(item.get("link") or "")
    if environment_id:
        link = f"https://app.t3.codes/threads/{quote(environment_id, safe='')}/{quote(thread_id, safe='')}"
    return T3ThreadSummary(
        thread_id=thread_id,
        project_name=project_name,
        project_id=str(item.get("projectId", "")),
        title=str(item.get("title") or "(untitled)"),
        status=str(item.get("status") or "unknown"),
        provider=str(item.get("providerInstanceId") or ""),
        model=str(item.get("model") or (item.get("modelSelection") or {}).get("model") or ""),
        link=link,
        settled=bool(item.get("settled", item.get("settledAt"))),
        blocked_on_wait=bool(item.get("blockedOnThreadWait", False)),
        pending_background_count=len(pending) if isinstance(pending, list) else 0,
        updated_at=str(item.get("updatedAt") or ""),
        run_id=str(item.get("latestRunId") or ""),
        completed_at=str(item.get("latestRunCompletedAt") or ""),
        pull_requests=_linked_prs(item),
    )


def parse_t3_snapshot(
    data: dict[str, Any], environment_id: str, configured: list[T3ProjectEntry]
) -> tuple[list[T3ProjectEntry], list[T3ThreadSummary]]:
    # Keep explicit aliases stable for existing /mute preferences.
    aliases = {p.path: p for p in configured}
    projects: dict[str, T3ProjectEntry] = {}
    for p in data["projects"]:
        if p.get("deletedAt") or p.get("archivedAt"):
            continue
        path = p["workspaceRoot"]
        projects[p["id"]] = aliases.get(path) or T3ProjectEntry(name=p["title"], path=path)
    threads = []
    for t in data["threads"]:
        project = projects.get(t["projectId"])
        if not project or t.get("archivedAt") or t.get("deletedAt"):
            continue
        # Like `t3 thread list`, omit internal delegated tasks.
        if (t.get("lineage") or {}).get("relationshipToParent") == "subagent":
            continue
        threads.append(_summary(t, project.name, environment_id))
    threads.sort(key=lambda t: t.updated_at, reverse=True)
    return list(projects.values()), threads


class T3CodeCLIAdapter:
    """Use a single read-only snapshot for all projects, with explicit CLI fallback."""

    def __init__(self, config: T3CodeConfig, *, timeout_seconds: float = 10.0) -> None:
        self._config = config
        self._timeout = timeout_seconds
        self._cli_lock = asyncio.Lock()
        self._snapshot_lock = asyncio.Lock()
        self._token = ""
        self._expires = 0.0
        self._environment_id = ""
        self._projects: list[T3ProjectEntry] = []

    def _local_get(self, path: str, token: str = "") -> dict[str, Any]:
        # Never use proxies, redirects or a configurable remote host for the bearer.
        conn = http.client.HTTPConnection("127.0.0.1", self._config.api_port, timeout=self._timeout)
        headers = {"x-t3-orchestration-protocol": "2"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            if response.status == 401:
                raise PermissionError("T3 session expired")
            if response.status != 200:
                raise OSError(f"T3 HTTP {response.status}")
            return json.loads(response.read())
        finally:
            conn.close()

    async def _fetch_snapshot(self) -> dict[str, Any]:
        for attempt in range(2):
            if not self._token or time.monotonic() >= self._expires:
                meta = await asyncio.to_thread(self._local_get, "/.well-known/t3/environment")
                self._environment_id = meta["environmentId"]
                if meta["orchestrationProtocolVersion"] != 2:
                    raise ValueError("Unsupported T3 protocol")
                rc, token, _ = await self._run_cli(
                    "auth", "session", "issue", "--scope", "orchestration:read",
                    "--ttl", "1h", "--label", "T3 Companion", "--token-only",
                )
                if rc or not token:
                    raise OSError("T3 read-only session unavailable")
                GLOBAL_REDACTOR.register(token)
                self._token = token
                self._expires = time.monotonic() + 3540
            try:
                return await asyncio.to_thread(self._local_get, "/api/orchestration/shell", self._token)
            except PermissionError:
                self._token = ""
                if attempt:
                    raise
        raise PermissionError("T3 session unavailable")

    async def _snapshot(self) -> list[T3ThreadSummary] | None:
        if not self._config.auto_discover_projects:
            return None
        async with self._snapshot_lock:
            try:
                data = await self._fetch_snapshot()
                projects, threads = parse_t3_snapshot(data, self._environment_id, self._config.projects)
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
                if isinstance(exc, PermissionError):
                    self._token = ""
                logger.warning("T3 discovery failed (%s); using configured CLI projects", type(exc).__name__)
                return None
            if projects != self._projects:
                logger.info("T3 discovery: %d projects, %d threads", len(projects), len(threads))
                self._projects = projects
            return threads

    async def list_projects(self) -> list[T3ProjectEntry]:
        if await self._snapshot() is not None:
            return list(self._projects)
        return list(self._config.projects)

    async def _run_cli(self, *args: str) -> tuple[int, str, str]:
        # One CLI process can use hundreds of MiB. Serialize even concurrent bot commands.
        async with self._cli_lock:
            return await self._exec_cli(*args)

    async def _exec_cli(self, *args: str) -> tuple[int, str, str]:
        binary = Path(self._config.cli_binary)
        if not binary.is_file():
            return 127, "", f"T3 CLI binary not found: {binary}"
        cmd = [str(binary), *args]
        if self._config.base_dir and "--version" not in args:
            cmd.extend(["--base-dir", self._config.base_dir])
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=self._timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "", "T3 CLI command timed out"
        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )

    async def get_service_info(self) -> T3ServiceInfo:
        rc_v, out_v, err_v = await self._run_cli("--version")
        if rc_v != 0:
            return T3ServiceInfo(
                available=False,
                version="unknown",
                connect_enabled=False,
                lan_enabled=False,
                detail=err_v or "T3 CLI unavailable",
            )
        rc_s, out_s, err_s = await self._run_cli("status", "--json")
        if rc_s != 0:
            return T3ServiceInfo(
                available=True,
                version=out_v,
                connect_enabled=False,
                lan_enabled=False,
                detail=err_s,
            )
        try:
            parsed: dict[str, Any] = json.loads(out_s)
        except json.JSONDecodeError:
            return T3ServiceInfo(
                available=True,
                version=out_v,
                connect_enabled=False,
                lan_enabled=False,
                detail="Non-JSON status output",
            )
        return T3ServiceInfo(
            available=True,
            version=out_v,
            connect_enabled=bool((parsed.get("connect") or {}).get("enabled", False)),
            lan_enabled=bool((parsed.get("lan") or {}).get("enabled", False)),
        )

    async def list_threads(
        self, project: T3ProjectEntry, *, limit: int | None = 10
    ) -> list[T3ThreadSummary]:
        rc, out, err = await self._run_cli("thread", "list", "--project", project.path, "--json")
        if rc != 0:
            logger.warning("t3 thread list failed for project '%s': %s", project.name, err)
            raise ConnectionError("T3 thread list unavailable")
        try:
            return parse_t3_threads_json(out, project.name, limit=limit)
        except json.JSONDecodeError as exc:
            logger.warning("Failed to parse t3 thread list JSON for '%s': %s", project.name, exc)
            raise ValueError("Invalid T3 thread list") from exc

    async def list_all_threads(self, *, limit_per_project: int | None = 10) -> list[T3ThreadSummary]:
        threads = await self._snapshot()
        if threads is not None:
            if limit_per_project is None:
                return threads
            counts: dict[str, int] = {}
            selected = []
            for t in threads:
                if counts.get(t.project_id, 0) < limit_per_project:
                    selected.append(t)
                    counts[t.project_id] = counts.get(t.project_id, 0) + 1
            return selected
        if self._config.auto_discover_projects and not self._config.projects:
            raise ConnectionError("T3 discovery unavailable; no CLI fallback configured")
        merged: list[T3ThreadSummary] = []
        failed = 0
        for project in self._config.projects:
            try:
                merged.extend(await self.list_threads(project, limit=limit_per_project))
            except (OSError, ValueError):
                failed += 1
        if failed and failed == len(self._config.projects):
            raise ConnectionError("All configured T3 projects unavailable")
        merged.sort(key=lambda t: t.updated_at, reverse=True)
        if failed or self._config.auto_discover_projects:
            return PartialThreadList(merged)
        return merged
