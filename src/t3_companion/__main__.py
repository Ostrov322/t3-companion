"""CLI entry point for T3 Companion."""

from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import os
import signal
import sys
import time
from pathlib import Path

from t3_companion import __version__
from t3_companion.config import CompanionConfig, ConfigError, load_config
from t3_companion.core.engine import build_engine_from_config
from t3_companion.integrations.gmail_client import OfficialGmailClient
from t3_companion.logging_setup import setup_logging
from t3_companion.transport.dry_run import DryRunTransport
from t3_companion.transport.local_notify import LocalNotifyServer, post_notification


def _load_or_default_config(path: str | None, *, require_secrets: bool, dry_run: bool) -> CompanionConfig:
    if path:
        cfg = load_config(path, require_secrets=require_secrets and not dry_run)
    else:
        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [123456789]
    if dry_run:
        cfg.app.dry_run = True
        cfg.telegram.transport = "dry_run"
        if not cfg.telegram.allowed_user_ids:
            cfg.telegram.allowed_user_ids = [123456789]
    cfg.validate(require_secrets=require_secrets and not dry_run)
    return cfg


async def _run_daemon(config: CompanionConfig) -> int:
    engine = build_engine_from_config(config)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    hook = None
    if config.local_notify.enabled:
        hook = LocalNotifyServer(config, engine.notifications, engine.storage)
    try:
        await engine.start()
        if hook:
            await hook.start()
        await stop_event.wait()
    finally:
        if hook:
            await hook.stop()
        await engine.stop()
        engine.storage.close()
    return 0


async def _run_dry_run(config: CompanionConfig, commands: list[str]) -> int:
    engine = build_engine_from_config(config, dry_run_echo=True)
    assert isinstance(engine.transport, DryRunTransport)
    user_id = config.telegram.allowed_user_ids[0]
    await engine.start()
    try:
        if commands:
            for cmd in commands:
                print(f"\n>>> USER: {cmd}")
                if cmd.startswith("cb:"):
                    await engine.transport.inject_callback(
                        cmd[3:], user_id=user_id, chat_id=user_id
                    )
                else:
                    await engine.transport.inject_text(cmd, user_id=user_id, chat_id=user_id)
            return 0

        print(
            f"T3 Companion v{__version__} — Dry-Run Mode (offline, no secrets required).\n"
            "Type a bot command (e.g. /start, /status, /processes, /health, /remind 5m test), "
            "'cb:<data>' for callback, or 'quit' to exit."
        )
        while True:
            try:
                line = await asyncio.to_thread(input, "\nyou> ")
            except (EOFError, KeyboardInterrupt):
                break
            line = line.strip()
            if not line or line in {"quit", "exit"}:
                break
            if line.startswith("cb:"):
                await engine.transport.inject_callback(line[3:], user_id=user_id, chat_id=user_id)
            else:
                await engine.transport.inject_text(line, user_id=user_id, chat_id=user_id)
        return 0
    finally:
        await engine.stop()
        engine.storage.close()


async def _run_benchmark(duration_seconds: float = 3.0) -> int:
    cfg = CompanionConfig()
    cfg.app.dry_run = True
    cfg.app.data_dir = ":memory:"
    cfg.telegram.transport = "dry_run"
    cfg.telegram.allowed_user_ids = [123456789]
    engine = build_engine_from_config(cfg, dry_run_echo=False)
    await engine.start()
    try:
        # Exercise representative commands once to warm up SQLite, /proc reader, and skills
        assert isinstance(engine.transport, DryRunTransport)
        await engine.transport.inject_text("/start")
        await engine.transport.inject_text("/status")
        await engine.transport.inject_text("/health")

        t0_cpu = time.process_time()
        t0_wall = time.monotonic()
        await asyncio.sleep(duration_seconds)
        dt_cpu = time.process_time() - t0_cpu
        dt_wall = time.monotonic() - t0_wall
        cpu_pct = (dt_cpu / dt_wall) * 100.0 if dt_wall > 0 else 0.0

        rss_kb = 0
        pss_kb = 0
        try:
            for line in Path("/proc/self/smaps_rollup").read_text(encoding="utf-8").splitlines():
                if line.startswith("Pss:"):
                    pss_kb = int(line.split()[1])
                elif line.startswith("Rss:"):
                    rss_kb = int(line.split()[1])
        except OSError:
            pass

        print(f"T3 Companion v{__version__} Resource Measurement (PID {os.getpid()})")
        print(f"Idle window: {dt_wall:.2f}s")
        print(f"Idle CPU:    {cpu_pct:.3f}% (process CPU time {dt_cpu*1000:.2f} ms)")
        print(f"Memory RSS:  {rss_kb / 1024:.2f} MiB ({rss_kb} KiB)")
        print(f"Memory PSS:  {pss_kb / 1024:.2f} MiB ({pss_kb} KiB)")
        return 0
    finally:
        await engine.stop()
        engine.storage.close()


def _run_gmail_auth(config: CompanionConfig) -> int:
    client = OfficialGmailClient(config.gmail)
    if not config.gmail.get_client_id() or not config.gmail.get_client_secret():
        print(
            "Error: set Gmail OAuth client ID and secret env vars first "
            f"({config.gmail.client_id_env}, {config.gmail.client_secret_env}).",
            file=sys.stderr,
        )
        return 1
    url = client.build_authorization_url()
    print("1. Open this URL in your browser and authorize READ-ONLY Gmail access:")
    print(f"\n   {url}\n")
    print("2. Copy the 'code' query parameter from the redirect URL and paste it below.")
    code = input("Authorization code: ").strip()
    if not code:
        print("Cancelled.", file=sys.stderr)
        return 1
    saved = client.exchange_code_and_save(code)
    print(f"Saved OAuth token (chmod 600) to: {saved}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="t3-companion",
        description="Lightweight personal autonomous AI assistant for self-hosted T3 Code VPS.",
    )
    parser.add_argument("--version", action="version", version=f"t3-companion {__version__}")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_run = sub.add_parser("run", help="Run the assistant daemon")
    p_run.add_argument("-c", "--config", required=True, help="Path to config.toml")

    p_check = sub.add_parser("check-config", help="Validate config.toml without starting")
    p_check.add_argument("-c", "--config", required=True, help="Path to config.toml")
    p_check.add_argument(
        "--require-secrets",
        action="store_true",
        help="Also verify required runtime secrets are present",
    )

    p_dry = sub.add_parser("dry-run", help="Run offline dry-run mode without Telegram/Gmail tokens")
    p_dry.add_argument("-c", "--config", default=None, help="Optional config.toml path")
    p_dry.add_argument(
        "--cmd",
        action="append",
        default=[],
        help="Execute one or more commands non-interactively and exit",
    )

    p_gmail = sub.add_parser("gmail-auth", help="Run read-only Gmail OAuth 2.0 setup")
    p_gmail.add_argument("-c", "--config", required=True, help="Path to config.toml")

    notify = sub.add_parser("notify", help="Send a local agent notification via the running daemon")
    notify.add_argument("-c", "--config", default=os.environ.get("T3_COMPANION_CONFIG", "config.toml"))
    notify.add_argument("--category", choices=("pr", "general", "t3"), default="pr")
    notify.add_argument("--priority", choices=("low", "normal", "high", "critical"), default="normal")
    for option in ("title", "url", "url-label", "dedup-key", "pr", "message"):
        notify.add_argument("--" + option)
    notify.add_argument("text", nargs="?")

    p_bkp = sub.add_parser("backup", help="Perform an online SQLite database backup")
    p_bkp.add_argument("-c", "--config", required=True, help="Path to config.toml")
    p_bkp.add_argument("-o", "--output", required=True, help="Backup destination .db path")

    p_bench = sub.add_parser("benchmark", help="Measure real idle RAM (RSS/PSS) and CPU usage")
    p_bench.add_argument("--seconds", type=float, default=3.0, help="Idle measurement window")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.subcommand == "notify":
            cfg = load_config(args.config)
            message = args.message if args.message is not None else args.text
            if message in (None, "-"):
                if sys.stdin.isatty():
                    parser.error("provide a message or pipe text via stdin")
                message = sys.stdin.read(cfg.local_notify.max_body_bytes + 1)
            fields = ("category", "priority", "title", "url", "url_label", "dedup_key", "pr")
            payload = {key: getattr(args, key) for key in fields if getattr(args, key)}
            try:
                result = post_notification(cfg, dict(payload, message=message))
            except (OSError, http.client.HTTPException, ValueError) as exc:
                print(f"Local notify unavailable: {type(exc).__name__}", file=sys.stderr)
                return 1
            print(json.dumps(result))
            return 0

        if args.subcommand == "check-config":
            cfg = _load_or_default_config(
                args.config, require_secrets=args.require_secrets, dry_run=False
            )
            print(
                f"Config OK (env={cfg.app.environment}, tz={cfg.app.timezone}, "
                f"transport={cfg.telegram.transport}, ai={cfg.ai.enabled})"
            )
            return 0

        if args.subcommand == "run":
            cfg = _load_or_default_config(args.config, require_secrets=True, dry_run=False)
            setup_logging(
                level=cfg.app.log_level,
                log_file=cfg.app.log_file,
                max_bytes=cfg.app.log_max_bytes,
                backup_count=cfg.app.log_backup_count,
            )
            return asyncio.run(_run_daemon(cfg))

        if args.subcommand == "dry-run":
            cfg = _load_or_default_config(args.config, require_secrets=False, dry_run=True)
            setup_logging(level="WARNING")
            return asyncio.run(_run_dry_run(cfg, args.cmd))

        if args.subcommand == "gmail-auth":
            cfg = _load_or_default_config(args.config, require_secrets=False, dry_run=False)
            return _run_gmail_auth(cfg)

        if args.subcommand == "backup":
            cfg = _load_or_default_config(args.config, require_secrets=False, dry_run=False)
            from t3_companion.core.storage import SQLiteStorage

            store = SQLiteStorage(cfg.app.db_path)
            try:
                dst = store.backup_to(args.output)
            finally:
                store.close()
            print(f"SQLite backup written to: {dst}")
            return 0

        if args.subcommand == "benchmark":
            setup_logging(level="WARNING")
            return asyncio.run(_run_benchmark(args.seconds))

    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
