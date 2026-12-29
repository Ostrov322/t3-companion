"""Browser on Demand runtime: isolated managed Firefox lifecycle and real user activity detection."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import logging
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from t3_companion.config import BrowserConfig

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class BrowserSessionState:
    running: bool
    pid: int | None = None
    profile_dir: str = ""
    started_at: float | None = None
    last_activity_at: float | None = None
    last_url: str = ""
    warning_sent: bool = False
    extended_until: float | None = None


class BrowserRuntimeProtocol(Protocol):
    """Protocol for managed browser launch, real activity checks, and graceful shutdown."""

    def get_state(self) -> BrowserSessionState: ...

    async def launch(self, url: str | None = None) -> BrowserSessionState: ...

    async def stop(self) -> bool: ...

    async def check_idle_seconds(self) -> float | None: ...

    def extend_session(self, extra_minutes: int) -> None: ...


def is_profile_locked(profile_dir: Path) -> bool:
    """Detect whether a Firefox profile is already locked by another running Firefox process."""
    for lock_name in ("parent.lock", ".parentlock", "lock"):
        lock_path = profile_dir / lock_name
        if lock_path.is_symlink():
            # Firefox creates a symlink `lock -> 127.0.1.1:+<pid>`
            try:
                target = os.readlink(lock_path)
                if ":+" in target:
                    pid_str = target.rsplit(":+", 1)[-1]
                    if pid_str.isdigit() and Path(f"/proc/{pid_str}").exists():
                        return True
            except OSError:
                return True
        elif lock_path.exists():
            # On Linux, parent.lock is fcntl-locked while Firefox runs; test non-blocking lock
            try:
                import fcntl

                with lock_path.open("r+b") as fh:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except BlockingIOError:
                        return True
            except OSError:
                return True
    return False


def query_x11_idle_seconds(display: str, xauthority: str = "") -> float | None:
    """Query real X11 pointer/keyboard idle time via libXss XScreenSaverQueryInfo."""
    x11_name = ctypes.util.find_library("X11")
    xss_name = ctypes.util.find_library("Xss")
    if not x11_name or not xss_name:
        return None

    class _XScreenSaverInfo(ctypes.Structure):
        _fields_ = [
            ("window", ctypes.c_ulong),
            ("state", ctypes.c_int),
            ("kind", ctypes.c_int),
            ("til_or_since", ctypes.c_ulong),
            ("idle", ctypes.c_ulong),
            ("event_mask", ctypes.c_ulong),
        ]

    old_xauth = os.environ.get("XAUTHORITY")
    try:
        if xauthority:
            os.environ["XAUTHORITY"] = xauthority
        x11 = ctypes.cdll.LoadLibrary(x11_name)
        xss = ctypes.cdll.LoadLibrary(xss_name)
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XFree.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(_XScreenSaverInfo)
        xss.XScreenSaverQueryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(_XScreenSaverInfo),
        ]
        dpy = x11.XOpenDisplay(display.encode("utf-8"))
        if not dpy:
            return None
        try:
            info = xss.XScreenSaverAllocInfo()
            if not info:
                return None
            try:
                ok = xss.XScreenSaverQueryInfo(dpy, x11.XDefaultRootWindow(dpy), info)
                if not ok:
                    return None
                return float(info.contents.idle) / 1000.0
            finally:
                x11.XFree(info)
        finally:
            x11.XCloseDisplay(dpy)
    except Exception:
        return None
    finally:
        if xauthority:
            if old_xauth is None:
                os.environ.pop("XAUTHORITY", None)
            else:
                os.environ["XAUTHORITY"] = old_xauth


def has_active_vnc_connections(ports: list[int], proc_net_tcp: str = "/proc/net/tcp") -> bool:
    """Check /proc/net/tcp for ESTABLISHED (state 01) connections on local VNC/noVNC ports."""
    if not ports:
        return False
    target_hex = {f"{port:04X}" for port in ports}
    lines = []
    for path in (proc_net_tcp, proc_net_tcp + "6"):
        try:
            lines.extend(Path(path).read_text(encoding="utf-8").splitlines()[1:])
        except OSError:
            continue
    for line in lines:
        cols = line.split()
        if len(cols) < 4:
            continue
        local_addr, state = cols[1], cols[3]
        if state != "01":  # TCP_ESTABLISHED
            continue
        if ":" in local_addr and local_addr.rsplit(":", 1)[1].upper() in target_hex:
            return True
    return False


class ManagedFirefoxRuntime:
    """Launches and supervises an isolated, profile-preserving Firefox-on-Demand session.

    Guarantees:
    - Never touches or terminates pre-existing Firefox or T3 headless Chrome processes.
    - Refuses to launch if the target profile directory is already locked.
    - Preserves cookies and logins while optionally disabling stale tab auto-restore.
    - Detects real user activity via X11 MIT-SCREEN-SAVER and active VNC/noVNC sockets.
    """

    def __init__(self, config: BrowserConfig) -> None:
        self._config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._state = BrowserSessionState(
            running=False, profile_dir=str(Path(config.profile_dir).expanduser())
        )

    def _refresh_process_alive(self) -> bool:
        if self._proc is None:
            self._state.running = False
            self._state.pid = None
            return False
        if self._proc.returncode is not None:
            self._proc = None
            self._state.running = False
            self._state.pid = None
            self._state.warning_sent = False
            return False
        return True

    def get_state(self) -> BrowserSessionState:
        self._refresh_process_alive()
        return self._state

    def _prepare_managed_profile(self, profile_dir: Path) -> None:
        profile_dir.mkdir(parents=True, exist_ok=True)
        if self._config.disable_session_restore:
            user_js = profile_dir / "user.js"
            marker = "// Managed by t3-companion (preserves cookies, disables stale tab restore)"
            content = (
                f"{marker}\n"
                'user_pref("browser.sessionstore.resume_from_crash", false);\n'
                'user_pref("browser.startup.page", 1);\n'
                'user_pref("browser.sessionstore.max_tabs_undo", 5);\n'
            )
            if not user_js.exists() or marker in user_js.read_text(encoding="utf-8", errors="ignore"):
                user_js.write_text(content, encoding="utf-8")

    async def launch(self, url: str | None = None) -> BrowserSessionState:
        profile_dir = Path(self._config.profile_dir).expanduser()
        target_url = url or "about:blank"

        if self._refresh_process_alive():
            # Already running our managed instance: open URL in existing managed profile safely
            if url:
                await self._open_url_in_running(profile_dir, url)
            self._state.last_url = target_url
            self._state.last_activity_at = time.time()
            self._state.warning_sent = False
            return self._state

        if not Path(self._config.binary).is_file():
            raise RuntimeError(f"Browser binary not found: {self._config.binary}")

        self._prepare_managed_profile(profile_dir)
        if is_profile_locked(profile_dir):
            raise RuntimeError(
                f"Browser profile '{profile_dir}' is already in use by another process. "
                "Refusing concurrent launch to prevent profile corruption."
            )

        env = os.environ.copy()
        env["DISPLAY"] = self._config.display
        xauth = self._config.xauthority or str(Path.home() / ".Xauthority")
        if Path(xauth).is_file():
            env["XAUTHORITY"] = xauth

        args = [
            self._config.binary,
            "--new-instance",
            "--profile",
            str(profile_dir),
            "--new-window",
            target_url,
        ]
        self._proc = await asyncio.create_subprocess_exec(
            *args,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        now = time.time()
        self._state = BrowserSessionState(
            running=True,
            pid=self._proc.pid,
            profile_dir=str(profile_dir),
            started_at=now,
            last_activity_at=now,
            last_url=target_url,
            warning_sent=False,
            extended_until=None,
        )
        logger.info("Launched managed browser PID=%s", self._proc.pid)
        return self._state

    async def _open_url_in_running(self, profile_dir: Path, url: str) -> None:
        env = os.environ.copy()
        env["DISPLAY"] = self._config.display
        xauth = self._config.xauthority or str(Path.home() / ".Xauthority")
        if Path(xauth).is_file():
            env["XAUTHORITY"] = xauth
        proc = await asyncio.create_subprocess_exec(
            self._config.binary,
            "--profile",
            str(profile_dir),
            "--new-tab",
            url,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        if proc.returncode:
            raise RuntimeError("Firefox rejected the new tab")

    async def stop(self) -> bool:
        if not self._refresh_process_alive() or self._proc is None:
            return False
        pid = self._proc.pid
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            self._proc.terminate()
        try:
            await asyncio.wait_for(self._proc.wait(), timeout=8.0)
        except TimeoutError:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await self._proc.wait()
        self._proc = None
        self._state.running = False
        self._state.pid = None
        self._state.warning_sent = False
        self._state.extended_until = None
        logger.info("Gracefully stopped managed browser PID=%s", pid)
        return True

    async def check_idle_seconds(self) -> float | None:
        """Return real idle seconds based on X11 user input and active VNC/noVNC viewers."""
        if not self._refresh_process_alive():
            return None
        now = time.time()
        if self._state.extended_until and now < self._state.extended_until:
            return 0.0

        xauth = self._config.xauthority or str(Path.home() / ".Xauthority")
        x11_idle = await asyncio.to_thread(query_x11_idle_seconds, self._config.display, xauth)
        vnc_connected = await asyncio.to_thread(has_active_vnc_connections, self._config.vnc_ports)

        if x11_idle is not None:
            # If X11 recorded recent input, refresh last_activity_at
            inferred_last = now - x11_idle
            if self._state.last_activity_at is None or inferred_last > self._state.last_activity_at:
                self._state.last_activity_at = inferred_last
            # When someone is actively viewing via noVNC with recent input (< 60s), treat as active
            if vnc_connected and x11_idle < 60.0:
                self._state.last_activity_at = now
                return 0.0
            return max(0.0, now - (self._state.last_activity_at or now))

        # Fallback if X11 query unavailable: check VNC socket activity + last launch/extend
        if vnc_connected:
            return 0.0
        return max(0.0, now - (self._state.last_activity_at or self._state.started_at or now))

    def extend_session(self, extra_minutes: int) -> None:
        now = time.time()
        self._state.last_activity_at = now
        self._state.extended_until = now + (extra_minutes * 60)
        self._state.warning_sent = False


class DryRunBrowserRuntime:
    """In-memory mock browser runtime for dry-run mode and deterministic tests."""

    def __init__(self, config: BrowserConfig) -> None:
        self._config = config
        self._state = BrowserSessionState(running=False, profile_dir=config.profile_dir)
        self.simulated_idle_seconds: float = 0.0

    def get_state(self) -> BrowserSessionState:
        return self._state

    async def launch(self, url: str | None = None) -> BrowserSessionState:
        now = time.time()
        self._state = BrowserSessionState(
            running=True,
            pid=999999,
            profile_dir=self._config.profile_dir,
            started_at=now,
            last_activity_at=now,
            last_url=url or "about:blank",
            warning_sent=False,
            extended_until=None,
        )
        self.simulated_idle_seconds = 0.0
        return self._state

    async def stop(self) -> bool:
        if not self._state.running:
            return False
        self._state.running = False
        self._state.pid = None
        self._state.warning_sent = False
        return True

    async def check_idle_seconds(self) -> float | None:
        if not self._state.running:
            return None
        if self._state.extended_until and time.time() < self._state.extended_until:
            return 0.0
        return self.simulated_idle_seconds

    def extend_session(self, extra_minutes: int) -> None:
        self._state.extended_until = time.time() + extra_minutes * 60
        self._state.warning_sent = False
        self.simulated_idle_seconds = 0.0
