"""Official read-only T3 Code CLI adapter (`t3 status`, `t3 thread list`, `t3 thread show`)."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from t3_companion.config import T3CodeConfig, T3ProjectEntry

logger = logging.getLogger(__name__)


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


@dataclass(slots=True, frozen=True)
class T3ServiceInfo:
    available: bool
    version: str
    connect_enabled: bool
    lan_enabled: bool
    detail: str = ""


class T3CodeAdapterProtocol(Protocol):
    """Read-only T3 Code integration interface."""

    def configured_projects(self) -> list[T3ProjectEntry]: ...

    async def get_service_info(self) -> T3ServiceInfo: ...

    async def list_threads(
        self, project: T3ProjectEntry, *, limit: int = 10
    ) -> list[T3ThreadSummary]: ...

    async def list_all_threads(self, *, limit_per_project: int = 10) -> list[T3ThreadSummary]: ...


def parse_t3_threads_json(raw_json: str, project_name: str, limit: int = 10) -> list[T3ThreadSummary]:
    """Parse JSON output of `t3 thread list --project <path> --json`."""
    data = json.loads(raw_json)
    if not isinstance(data, list):
        return []
    threads: list[T3ThreadSummary] = []
    for item in data[:limit]:
        if not isinstance(item, dict):
            continue
        pending = item.get("pendingBackgroundTasks")
        threads.append(
            T3ThreadSummary(
                thread_id=str(item.get("threadId", "")),
                project_name=project_name,
                project_id=str(item.get("projectId", "")),
                title=str(item.get("title") or "(без названия)"),
                status=str(item.get("status") or "unknown"),
                provider=str(item.get("providerInstanceId") or ""),
                model=str(item.get("model") or ""),
                link=str(item.get("link") or ""),
                settled=bool(item.get("settled", False)),
                blocked_on_wait=bool(item.get("blockedOnThreadWait", False)),
                pending_background_count=len(pending) if isinstance(pending, list) else 0,
                updated_at=str(item.get("updatedAt") or ""),
            )
        )
    return threads


class T3CodeCLIAdapter:
    """Strictly read-only wrapper around the official T3 Code CLI binary."""

    def __init__(self, config: T3CodeConfig, *, timeout_seconds: float = 10.0) -> None:
        self._config = config
        self._timeout = timeout_seconds

    def configured_projects(self) -> list[T3ProjectEntry]:
        return list(self._config.projects)

    async def _run_cli(self, *args: str) -> tuple[int, str, str]:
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
        self, project: T3ProjectEntry, *, limit: int = 10
    ) -> list[T3ThreadSummary]:
        rc, out, err = await self._run_cli("thread", "list", "--project", project.path, "--json")
        if rc != 0:
            logger.warning("t3 thread list failed for project '%s': %s", project.name, err)
            return []
        try:
            return parse_t3_threads_json(out, project.name, limit=limit)
        except json.JSONDecodeError as exc:
            logger.warning("Failed to parse t3 thread list JSON for '%s': %s", project.name, exc)
            return []

    async def list_all_threads(self, *, limit_per_project: int = 10) -> list[T3ThreadSummary]:
        if not self._config.projects:
            return []
        results = await asyncio.gather(
            *(self.list_threads(p, limit=limit_per_project) for p in self._config.projects)
        )
        merged = [t for batch in results for t in batch]
        merged.sort(key=lambda t: t.updated_at, reverse=True)
        return merged
