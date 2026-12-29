"""Server Monitor skill: /status, /processes (PSS), and proactive threshold/service alerts (EN/RU)."""

from __future__ import annotations

from typing import Any

from t3_companion.core.i18n import Lang
from t3_companion.core.skill import BaseSkill, CommandRequest, SkillRuntime
from t3_companion.core.types import (
    CommandSpec,
    HealthStatus,
    OutgoingMessage,
    PermissionLevel,
    Priority,
    ToolSpec,
)
from t3_companion.integrations.system_metrics import (
    HostSnapshot,
    LinuxSystemMetrics,
    SystemMetricsProvider,
)


def _fmt_gib(kb: int) -> str:
    return f"{kb / (1024 * 1024):.1f}"


def _fmt_bytes_gb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 ** 3):.1f}"


def _fmt_uptime(seconds: float, lang: Lang) -> str:
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if lang == "en":
        if days > 0:
            return f"{days}d {hours}h"
        if hours > 0:
            return f"{hours}h {mins}m"
        return f"{mins}m"
    if days > 0:
        return f"{days} дн. {hours} ч."
    if hours > 0:
        return f"{hours} ч. {mins} мин."
    return f"{mins} мин."


class ServerMonitorSkill(BaseSkill):
    """Lightweight read-only VPS monitor with PSS process aggregation and hysteresis alerts."""

    name = "server_monitor"
    description = "VPS CPU, RAM, disk, PSS process monitor and systemd service alerts"

    def __init__(self, metrics: SystemMetricsProvider | None = None) -> None:
        super().__init__()
        self._metrics: SystemMetricsProvider = metrics or LinuxSystemMetrics()

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec("status", "VPS resources and watched service status", PermissionLevel.READ),
            CommandSpec("processes", "Top memory-consuming process groups (PSS)", PermissionLevel.READ),
        ]

    @property
    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="get_vps_status",
                description="Get current VPS CPU, RAM, disk, uptime, and service health status",
                permission=PermissionLevel.READ,
            ),
            ToolSpec(
                name="get_top_processes",
                description="List top memory-consuming processes on the VPS using PSS aggregation",
                permission=PermissionLevel.READ,
            ),
        ]

    async def setup(self, runtime: SkillRuntime) -> None:
        await super().setup(runtime)
        runtime.scheduler.register_handler("monitor.check", self._scheduled_check)
        cfg = runtime.config.monitor
        if cfg.enabled and cfg.proactive_alerts_enabled and cfg.check_interval_seconds > 0:
            runtime.scheduler.schedule_interval(
                job_id="sys:monitor_check",
                handler="monitor.check",
                interval_seconds=cfg.check_interval_seconds,
            )
        else:
            runtime.scheduler.cancel_job("sys:monitor_check")

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        if req.command == "status":
            return await self.render_status()
        if req.command == "processes":
            return await self.render_processes()
        return OutgoingMessage(text=self.t(en="Unknown monitor command.", ru="Неизвестная команда мониторинга."))

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        if tool_name == "get_vps_status":
            return await self.render_status()
        if tool_name == "get_top_processes":
            return await self.render_processes()
        raise NotImplementedError(tool_name)

    async def render_status(self) -> OutgoingMessage:
        assert self.runtime is not None
        cfg = self.runtime.config.monitor
        snap = await self._metrics.snapshot(cfg.watched_services)
        return OutgoingMessage(text=self._format_snapshot(snap))

    def _format_snapshot(self, snap: HostSnapshot) -> str:
        assert self.runtime is not None
        gib_unit = self.t(en="GiB", ru="ГиБ")
        gb_unit = self.t(en="GB", ru="ГБ")
        swap_str = (
            f"{_fmt_gib(snap.swap_used_kb)} / {_fmt_gib(snap.swap_total_kb)} {gib_unit}"
            if snap.swap_total_kb > 0
            else self.t(en="none (0 B)", ru="нет (0 Б)")
        )
        jobs_count = len(self.runtime.scheduler.list_jobs())
        svc_lines: list[str] = []
        for svc in snap.services:
            icon = "🟢" if svc.active else "🔴"
            label = svc.name.removesuffix(".service")
            svc_lines.append(f"{icon} {label} ({svc.state})")
        svc_lines.append("🟢 T3 Companion (active)")
        browser_line = (
            self.t(en="🟡 Firefox — running", ru="🟡 Firefox — запущен")
            if snap.firefox_running
            else self.t(en="⚪ Firefox — stopped", ru="⚪ Firefox — остановлен")
        )
        svc_lines.append(browser_line)

        disk_pct = (
            round(100.0 * snap.disk_used_bytes / snap.disk_total_bytes, 1)
            if snap.disk_total_bytes > 0
            else 0.0
        )

        return self.t(
            en=(
                "🖥 VPS Status\n\n"
                f"CPU: {snap.cpu_percent:.1f}% (load {snap.load_avg[0]:.2f}, {snap.load_avg[1]:.2f}, {snap.load_avg[2]:.2f})\n"
                f"RAM: {_fmt_gib(snap.mem_used_kb)} / {_fmt_gib(snap.mem_total_kb)} {gib_unit} "
                f"(available {_fmt_gib(snap.mem_available_kb)} {gib_unit})\n"
                f"Swap: {swap_str}\n"
                f"Disk: {_fmt_bytes_gb(snap.disk_used_bytes)} / {_fmt_bytes_gb(snap.disk_total_bytes)} {gb_unit} ({disk_pct:.1f}%)\n"
                f"Uptime: {_fmt_uptime(snap.uptime_seconds, 'en')}\n"
                f"Active assistant jobs: {jobs_count}\n\n"
                + "\n".join(svc_lines)
            ),
            ru=(
                "🖥 VPS — состояние\n\n"
                f"CPU: {snap.cpu_percent:.1f}% (load {snap.load_avg[0]:.2f}, {snap.load_avg[1]:.2f}, {snap.load_avg[2]:.2f})\n"
                f"RAM: {_fmt_gib(snap.mem_used_kb)} / {_fmt_gib(snap.mem_total_kb)} {gib_unit} "
                f"(доступно {_fmt_gib(snap.mem_available_kb)} {gib_unit})\n"
                f"Swap: {swap_str}\n"
                f"Диск: {_fmt_bytes_gb(snap.disk_used_bytes)} / {_fmt_bytes_gb(snap.disk_total_bytes)} {gb_unit} ({disk_pct:.1f}%)\n"
                f"Uptime: {_fmt_uptime(snap.uptime_seconds, 'ru')}\n"
                f"Активных задач ассистента: {jobs_count}\n\n"
                + "\n".join(svc_lines)
            ),
        )

    async def render_processes(self, limit: int = 10) -> OutgoingMessage:
        groups = await self._metrics.top_processes(limit=limit)
        if not groups:
            return OutgoingMessage(
                text=self.t(
                    en="Unable to read process list.",
                    ru="Не удалось получить список процессов.",
                )
            )
        header = self.t(
            en="📊 Top Processes by Memory (PSS / Grouped):\n",
            ru="📊 Топ процессов по памяти (PSS / агрегация по группам):\n",
        )
        lines = [header]
        mib_unit = self.t(en="MiB", ru="МиБ")
        for idx, g in enumerate(groups, start=1):
            mem_mb = g.pss_kb / 1024.0
            metric_tag = "PSS" if g.used_pss else "RSS"
            proc_word = self.t(
                en=f"{g.pids} procs" if g.pids > 1 else "1 proc",
                ru=f"{g.pids} проц." if g.pids > 1 else "1 проц.",
            )
            lines.append(f"{idx}. {g.name} — {mem_mb:.1f} {mib_unit} ({metric_tag}, {proc_word})")
        return OutgoingMessage(text="\n".join(lines))

    async def _scheduled_check(self, payload: dict[str, Any]) -> None:
        assert self.runtime
        cfg = self.runtime.config.monitor
        if cfg.enabled and cfg.proactive_alerts_enabled and cfg.check_interval_seconds > 0:
            await self.evaluate_alerts()

    async def evaluate_alerts(self, *, now_ts: float | None = None) -> list[str]:
        """Run one threshold & service evaluation cycle with hysteresis and recovery notices."""
        assert self.runtime is not None
        cfg = self.runtime.config.monitor
        snap = await self._metrics.snapshot(cfg.watched_services)
        notif = self.runtime.notifications
        outcomes: list[str] = []

        avail_mb = snap.mem_available_kb / 1024.0
        outcomes.append(
            await notif.evaluate_threshold_alert(
                alert_key="vps:low_ram",
                breached=avail_mb < cfg.mem_available_mb_threshold,
                recovered=avail_mb >= cfg.mem_recovery_mb_threshold,
                hysteresis_samples=cfg.hysteresis_samples,
                alert_text=self.t(
                    en=(
                        f"⚠️ Low available RAM on VPS!\n"
                        f"Available: {avail_mb:.0f} MiB (threshold < {cfg.mem_available_mb_threshold} MiB).\n"
                        "Inspect with /processes."
                    ),
                    ru=(
                        f"⚠️ Мало доступной оперативной памяти на VPS!\n"
                        f"Доступно: {avail_mb:.0f} МиБ (порог: < {cfg.mem_available_mb_threshold} МиБ).\n"
                        "Проверьте /processes."
                    ),
                ),
                recovery_text=self.t(
                    en=f"✅ Available RAM recovered: {avail_mb:.0f} MiB.",
                    ru=f"✅ Оперативная память восстановилась: доступно {avail_mb:.0f} МиБ.",
                ),
                priority=Priority.CRITICAL,
                now_ts=now_ts,
            )
        )

        disk_pct = (
            100.0 * snap.disk_used_bytes / snap.disk_total_bytes
            if snap.disk_total_bytes > 0
            else 0.0
        )
        outcomes.append(
            await notif.evaluate_threshold_alert(
                alert_key="vps:high_disk",
                breached=disk_pct >= cfg.disk_used_percent_threshold,
                recovered=disk_pct <= cfg.disk_recovery_percent_threshold,
                hysteresis_samples=2,
                alert_text=self.t(
                    en=f"⚠️ Disk usage exceeded threshold: {disk_pct:.1f}% (limit {cfg.disk_used_percent_threshold:.0f}%).",
                    ru=f"⚠️ Заполнение диска превысило порог: {disk_pct:.1f}% (порог {cfg.disk_used_percent_threshold:.0f}%).",
                ),
                recovery_text=self.t(
                    en=f"✅ Disk usage back to normal: {disk_pct:.1f}%.",
                    ru=f"✅ Заполнение диска в норме: {disk_pct:.1f}%.",
                ),
                priority=Priority.HIGH,
                now_ts=now_ts,
            )
        )

        outcomes.append(
            await notif.evaluate_threshold_alert(
                alert_key="vps:high_cpu",
                breached=snap.cpu_percent >= cfg.cpu_percent_threshold,
                recovered=snap.cpu_percent <= cfg.cpu_recovery_percent_threshold,
                hysteresis_samples=cfg.hysteresis_samples,
                alert_text=self.t(
                    en=f"⚠️ Sustained high CPU usage: {snap.cpu_percent:.1f}% (load {snap.load_avg[0]:.2f}).",
                    ru=f"⚠️ Длительная высокая нагрузка CPU: {snap.cpu_percent:.1f}% (load {snap.load_avg[0]:.2f}).",
                ),
                recovery_text=self.t(
                    en=f"✅ CPU usage back to normal: {snap.cpu_percent:.1f}%.",
                    ru=f"✅ Нагрузка CPU вернулась в норму: {snap.cpu_percent:.1f}%.",
                ),
                priority=Priority.HIGH,
                now_ts=now_ts,
            )
        )

        for svc in snap.services:
            outcomes.append(
                await notif.evaluate_threshold_alert(
                    alert_key=f"svc:{svc.name}",
                    breached=not svc.active,
                    recovered=svc.active,
                    hysteresis_samples=2,
                    alert_text=self.t(
                        en=f"🔴 Service {svc.name} is unavailable (state: {svc.state}).",
                        ru=f"🔴 Сервис {svc.name} недоступен (статус: {svc.state}).",
                    ),
                    recovery_text=self.t(
                        en=f"🟢 Service {svc.name} recovered.",
                        ru=f"🟢 Сервис {svc.name} восстановил работу.",
                    ),
                    priority=Priority.CRITICAL,
                    now_ts=now_ts,
                )
            )
        return outcomes

    async def health_check(self) -> HealthStatus:
        return HealthStatus(name=self.name, ok=True, detail="Linux /proc monitor ready")
