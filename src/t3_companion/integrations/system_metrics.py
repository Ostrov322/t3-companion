"""Read-only Linux host metrics reader (/proc, PSS memory aggregation, systemd status)."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

_SAFE_UNIT_RE = re.compile(r"^[A-Za-z0-9@._-]+\.(service|socket|timer|target)$")


@dataclass(slots=True, frozen=True)
class ProcessMemoryGroup:
    """Aggregated process group memory usage preferring PSS over naive RSS sums."""

    name: str
    pids: int
    pss_kb: int
    rss_kb: int
    used_pss: bool


@dataclass(slots=True, frozen=True)
class ServiceStatus:
    name: str
    active: bool
    state: str


@dataclass(slots=True, frozen=True)
class HostSnapshot:
    cpu_percent: float
    load_avg: tuple[float, float, float]
    mem_total_kb: int
    mem_available_kb: int
    mem_used_kb: int
    swap_total_kb: int
    swap_used_kb: int
    disk_total_bytes: int
    disk_used_bytes: int
    disk_free_bytes: int
    uptime_seconds: float
    services: list[ServiceStatus] = field(default_factory=list)
    firefox_running: bool = False


class SystemMetricsProvider(Protocol):
    """Protocol for host metrics collection (real Linux or mocked in tests)."""

    async def snapshot(self, watched_services: list[str]) -> HostSnapshot: ...

    async def top_processes(self, limit: int = 10) -> list[ProcessMemoryGroup]: ...


def parse_meminfo(content: str) -> dict[str, int]:
    """Parse /proc/meminfo into key -> KiB mapping."""
    result: dict[str, int] = {}
    for line in content.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            result[key.strip()] = int(parts[0])
    return result


def parse_cpu_stat_line(content: str) -> tuple[int, int]:
    """Return (idle_jiffies, total_jiffies) from the aggregate 'cpu ' line of /proc/stat."""
    for line in content.splitlines():
        if line.startswith("cpu "):
            vals = [int(x) for x in line.split()[1:] if x.isdigit()]
            if len(vals) >= 4:
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                return idle, sum(vals)
    return 0, 0


def parse_smaps_rollup(content: str) -> tuple[int, int]:
    """Parse /proc/<pid>/smaps_rollup and return (pss_kb, rss_kb)."""
    pss = 0
    rss = 0
    for line in content.splitlines():
        if line.startswith("Pss:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                pss = int(parts[1])
        elif line.startswith("Rss:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                rss = int(parts[1])
    return pss, rss


def _normalize_proc_group(comm: str, cmdline: str) -> str:
    """Group multi-process apps (e.g. Firefox content processes, Chrome headless) cleanly."""
    lower_cmd = cmdline.lower()
    if "firefox" in lower_cmd or comm in {"Isolated Web Co", "Privileged Cont", "Web Content", "WebExtensions", "RDD Process", "Utility Process", "Socket Process"}:
        return "firefox-esr"
    if "chrome-headless-shell" in lower_cmd or "chrome-headless" in comm:
        return "t3-chrome-headless"
    if "/opt/t3code/" in lower_cmd or "t3-resource-monitor" in lower_cmd:
        return "t3code"
    if "antigravity" in lower_cmd:
        return "antigravity"
    if "cloudflared" in lower_cmd:
        return "cloudflared"
    return comm or "unknown"


class LinuxSystemMetrics:
    """Pure-stdlib Linux host monitor reading /proc directly and systemctl read-only."""

    def __init__(self, proc_root: str | Path = "/proc", disk_path: str = "/") -> None:
        self._proc = Path(proc_root)
        self._disk_path = disk_path
        self._prev_cpu: tuple[int, int] | None = None

    def _read_cpu_percent_sync(self) -> float:
        stat_path = self._proc / "stat"
        if not stat_path.is_file():
            return 0.0
        idle, total = parse_cpu_stat_line(stat_path.read_text(encoding="utf-8"))
        if self._prev_cpu is None:
            self._prev_cpu = (idle, total)
            # Take a tiny 100ms sample on very first read so /status returns real CPU%
            import time

            time.sleep(0.1)
            idle2, total2 = parse_cpu_stat_line(stat_path.read_text(encoding="utf-8"))
            self._prev_cpu = (idle2, total2)
            d_total = total2 - total
            d_idle = idle2 - idle
        else:
            prev_idle, prev_total = self._prev_cpu
            self._prev_cpu = (idle, total)
            d_total = total - prev_total
            d_idle = idle - prev_idle
        if d_total <= 0:
            return 0.0
        busy = max(0.0, 100.0 * (1.0 - (d_idle / d_total)))
        return round(min(100.0, busy), 1)

    def _read_basic_sync(self) -> tuple[float, tuple[float, float, float], dict[str, int], float, tuple[int, int, int], bool]:
        cpu_pct = self._read_cpu_percent_sync()

        load_avg = (0.0, 0.0, 0.0)
        load_path = self._proc / "loadavg"
        if load_path.is_file():
            parts = load_path.read_text(encoding="utf-8").split()
            if len(parts) >= 3:
                load_avg = (float(parts[0]), float(parts[1]), float(parts[2]))

        mem_info: dict[str, int] = {}
        mem_path = self._proc / "meminfo"
        if mem_path.is_file():
            mem_info = parse_meminfo(mem_path.read_text(encoding="utf-8"))

        uptime_s = 0.0
        up_path = self._proc / "uptime"
        if up_path.is_file():
            parts = up_path.read_text(encoding="utf-8").split()
            if parts:
                uptime_s = float(parts[0])

        usage = shutil.disk_usage(self._disk_path)
        firefox_running = self._is_firefox_running_sync()
        return cpu_pct, load_avg, mem_info, uptime_s, (usage.total, usage.used, usage.free), firefox_running

    def _is_firefox_running_sync(self) -> bool:
        try:
            for entry in os.scandir(self._proc):
                if not entry.name.isdigit():
                    continue
                try:
                    comm = (Path(entry.path) / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                    if "firefox" in comm.lower():
                        return True
                except OSError:
                    continue
        except OSError:
            pass
        return False

    def _read_top_processes_sync(self, limit: int) -> list[ProcessMemoryGroup]:
        grouped: dict[str, list[int]] = {}  # name -> [pids, pss_kb, rss_kb, pss_count]
        try:
            entries = list(os.scandir(self._proc))
        except OSError:
            return []

        for entry in entries:
            if not entry.name.isdigit():
                continue
            pdir = Path(entry.path)
            try:
                comm = (pdir / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                cmdline = (
                    (pdir / "cmdline")
                    .read_bytes()
                    .replace(b"\x00", b" ")
                    .decode("utf-8", errors="ignore")
                    .strip()
                )
            except OSError:
                continue

            pss_kb = 0
            rss_kb = 0
            has_pss = False
            try:
                rollup = (pdir / "smaps_rollup").read_text(encoding="utf-8", errors="ignore")
                pss_kb, rss_kb = parse_smaps_rollup(rollup)
                if pss_kb > 0:
                    has_pss = True
            except OSError:
                # Root-owned processes cannot read smaps_rollup as unprivileged user; fallback to statm/status RSS
                try:
                    status_txt = (pdir / "status").read_text(encoding="utf-8", errors="ignore")
                    for line in status_txt.splitlines():
                        if line.startswith("VmRSS:"):
                            parts = line.split()
                            if len(parts) >= 2 and parts[1].isdigit():
                                rss_kb = int(parts[1])
                                break
                except OSError:
                    continue

            mem_val = pss_kb if has_pss else rss_kb
            if mem_val <= 0:
                continue

            group_name = _normalize_proc_group(comm, cmdline)
            bucket = grouped.get(group_name)
            if bucket is None:
                grouped[group_name] = [1, mem_val, rss_kb, 1 if has_pss else 0]
            else:
                bucket[0] += 1
                bucket[1] += mem_val
                bucket[2] += rss_kb
                bucket[3] += 1 if has_pss else 0

        results = [
            ProcessMemoryGroup(
                name=name,
                pids=vals[0],
                pss_kb=vals[1],
                rss_kb=vals[2],
                used_pss=vals[3] > 0,
            )
            for name, vals in grouped.items()
        ]
        results.sort(key=lambda g: g.pss_kb, reverse=True)
        return results[:limit]

    async def _check_service(self, unit_name: str) -> ServiceStatus:
        if not _SAFE_UNIT_RE.match(unit_name):
            return ServiceStatus(name=unit_name, active=False, state="invalid-unit")
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemctl",
                "is-active",
                unit_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
            state = stdout.decode("utf-8", errors="replace").strip() or "unknown"
            return ServiceStatus(name=unit_name, active=(state == "active"), state=state)
        except Exception:
            return ServiceStatus(name=unit_name, active=False, state="unavailable")

    async def snapshot(self, watched_services: list[str]) -> HostSnapshot:
        (
            cpu_pct,
            load_avg,
            mem_info,
            uptime_s,
            disk_tuple,
            firefox_running,
        ) = await asyncio.to_thread(self._read_basic_sync)

        mem_total = mem_info.get("MemTotal", 0)
        mem_avail = mem_info.get("MemAvailable", mem_info.get("MemFree", 0))
        mem_used = max(0, mem_total - mem_avail)
        swap_total = mem_info.get("SwapTotal", 0)
        swap_free = mem_info.get("SwapFree", 0)
        swap_used = max(0, swap_total - swap_free)

        services = list(
            await asyncio.gather(*(self._check_service(u) for u in watched_services))
        )

        return HostSnapshot(
            cpu_percent=cpu_pct,
            load_avg=load_avg,
            mem_total_kb=mem_total,
            mem_available_kb=mem_avail,
            mem_used_kb=mem_used,
            swap_total_kb=swap_total,
            swap_used_kb=swap_used,
            disk_total_bytes=disk_tuple[0],
            disk_used_bytes=disk_tuple[1],
            disk_free_bytes=disk_tuple[2],
            uptime_seconds=uptime_s,
            services=services,
            firefox_running=firefox_running,
        )

    async def top_processes(self, limit: int = 10) -> list[ProcessMemoryGroup]:
        return await asyncio.to_thread(self._read_top_processes_sync, limit)
