"""SQLite state storage with versioned migrations, FTS5 memory, dedup, and redacted audit log."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from t3_companion.logging_setup import GLOBAL_REDACTOR, redact_dict

_MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS kv_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS processed_updates (
            update_id INTEGER PRIMARY KEY,
            processed_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS memory_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL DEFAULT 'preference',
            content TEXT NOT NULL,
            created_at REAL NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
            content,
            category,
            content='memory_entries',
            content_rowid='id'
        );

        CREATE TRIGGER IF NOT EXISTS memory_entries_ai AFTER INSERT ON memory_entries BEGIN
            INSERT INTO memory_fts(rowid, content, category) VALUES (new.id, new.content, new.category);
        END;

        CREATE TRIGGER IF NOT EXISTS memory_entries_ad AFTER DELETE ON memory_entries BEGIN
            INSERT INTO memory_fts(memory_fts, rowid, content, category) VALUES('delete', old.id, old.content, old.category);
        END;

        CREATE TABLE IF NOT EXISTS scheduled_jobs (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            handler TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            next_run_at REAL NOT NULL,
            interval_seconds INTEGER,
            daily_hhmm TEXT,
            timezone TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            retry_count INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 3,
            last_error TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            due_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS gmail_messages (
            message_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            sender TEXT NOT NULL,
            subject TEXT NOT NULL,
            category TEXT NOT NULL,
            received_at REAL NOT NULL,
            notified_at REAL,
            snippet TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS gmail_rules (
            sender_pattern TEXT PRIMARY KEY,
            rule_type TEXT NOT NULL,
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS alert_states (
            alert_key TEXT PRIMARY KEY,
            active INTEGER NOT NULL DEFAULT 0,
            breach_count INTEGER NOT NULL DEFAULT 0,
            last_notified_at REAL NOT NULL DEFAULT 0,
            last_message TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS t3_thread_snapshots (
            thread_id TEXT PRIMARY KEY,
            project_name TEXT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL,
            link TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL NOT NULL,
            user_id INTEGER,
            action TEXT NOT NULL,
            permission TEXT NOT NULL,
            outcome TEXT NOT NULL,
            details_json TEXT NOT NULL
        );
        """,
    ),
    (
        2,
        """
        CREATE TABLE IF NOT EXISTS news_seen_items (
            item_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            seen_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS x_user_cache (
            handle TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            last_tweet_id TEXT,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS x_daily_usage (
            day_utc TEXT PRIMARY KEY,
            posts_read INTEGER NOT NULL DEFAULT 0
        );
        """,
    ),
    (
        3,
        """
        CREATE TABLE IF NOT EXISTS news_subscriptions (
            kind TEXT NOT NULL,
            target TEXT NOT NULL,
            label TEXT NOT NULL,
            state TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (kind, target)
        );
        """,
    ),
    (4, "ALTER TABLE t3_thread_snapshots ADD COLUMN run_id TEXT NOT NULL DEFAULT '';"),
    (5, """
        CREATE TABLE IF NOT EXISTS pr_watches (
            pr_key TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            state TEXT NOT NULL,
            thread_link TEXT NOT NULL DEFAULT '',
            agent_watching INTEGER NOT NULL DEFAULT 0,
            snapshot_json TEXT NOT NULL DEFAULT '{}',
            updated_at REAL NOT NULL DEFAULT 0
        );
    """),
    # Old rows had no source. Discord snowflakes exceed the respective Telegram ID ranges.
    (6, """
        ALTER TABLE processed_updates RENAME TO legacy_updates;
        CREATE TABLE processed_updates (
            channel TEXT NOT NULL,
            update_id INTEGER NOT NULL,
            processed_at REAL NOT NULL,
            PRIMARY KEY(channel, update_id)
        ) WITHOUT ROWID;
        INSERT INTO processed_updates SELECT
            CASE WHEN update_id > 2147483647 THEN 'discord' ELSE 'telegram' END,
            update_id, processed_at FROM legacy_updates;
        DROP TABLE legacy_updates;
        ALTER TABLE reminders ADD COLUMN channel TEXT NOT NULL DEFAULT 'telegram';
        UPDATE reminders SET channel = 'discord' WHERE user_id >= 4503599627370496;
    """),
    (7, "ALTER TABLE gmail_messages ADD COLUMN digest_seen INTEGER NOT NULL DEFAULT 1;"),
]


@dataclass(slots=True)
class PRWatch:
    key: str
    source: str
    state: str = "active"
    thread_link: str = ""
    agent_watching: bool = False
    snapshot: dict[str, Any] = field(default_factory=dict)
    updated_at: float = 0.0


@dataclass(slots=True, frozen=True)
class MemoryEntry:
    id: int
    category: str
    content: str
    created_at: float


@dataclass(slots=True, frozen=True)
class ScheduledJobRecord:
    id: str
    kind: str  # once | interval | daily
    handler: str
    payload: dict[str, Any]
    next_run_at: float
    interval_seconds: int | None
    daily_hhmm: str | None
    timezone: str | None
    enabled: bool
    retry_count: int
    max_retries: int
    last_error: str | None


@dataclass(slots=True, frozen=True)
class ReminderRecord:
    id: int
    job_id: str
    chat_id: int
    user_id: int
    text: str
    due_at: float
    status: str
    channel: str


def backup_database(source: Path, destination: str | Path) -> Path:
    """Snapshot a live database without running this release's migrations on it."""
    dst = Path(destination).expanduser().resolve()
    if dst == source.resolve() or (dst.exists() and dst.samefile(source)):
        raise ValueError("Backup destination cannot be the source database")
    dst.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        with tempfile.TemporaryDirectory(dir=dst.parent) as tmp:
            snapshot = Path(tmp) / "snapshot.db"
            with closing(sqlite3.connect(snapshot)) as out:
                src.backup(out)
            snapshot.chmod(0o600)
            snapshot.replace(dst)
    return dst


class SQLiteStorage:
    """Thread-safe SQLite wrapper with migrations and domain repositories."""

    def __init__(self, db_path: str | Path, *, max_audit_entries: int = 5000) -> None:
        self._path = str(db_path)
        self._max_audit_entries = max_audit_entries
        self._lock = threading.RLock()
        if self._path != ":memory:":
            Path(self._path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            if self._path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL;")
                self._conn.execute("PRAGMA synchronous = NORMAL;")
            self._apply_migrations()

    def _apply_migrations(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)"
        )
        applied = {
            int(row["version"])
            for row in self._conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        for version, sql in _MIGRATIONS:
            if version in applied:
                continue
            self._conn.executescript("BEGIN;\n" + sql)
            self._conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (version, time.time()),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def backup_to(self, target_path: str | Path) -> Path:
        """Perform an online SQLite backup to target_path."""
        dst = Path(target_path).expanduser()
        dst.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            dst_conn = sqlite3.connect(str(dst))
            try:
                self._conn.backup(dst_conn)
            finally:
                dst_conn.close()
        return dst

    # --- KV Settings ---

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        setting = self.get_setting_with_timestamp(key)
        return setting[0] if setting else default

    def get_setting_with_timestamp(self, key: str) -> tuple[str, float] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value, updated_at FROM kv_settings WHERE key = ?", (key,)
            ).fetchone()
            return (str(row["value"]), float(row["updated_at"])) if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv_settings(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, time.time()),
            )
            self._conn.commit()

    def all_settings(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM kv_settings ORDER BY key").fetchall()
            return {str(r["key"]): str(r["value"]) for r in rows}

    # --- Update Deduplication ---

    def mark_update_processed(self, update_id: int, channel: str = "telegram") -> bool:
        """Return True if update_id is new and marked processed; False if duplicate."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO processed_updates(channel, update_id, processed_at) VALUES (?, ?, ?)",
                (channel, update_id, time.time()),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def get_last_update_id(self, channel: str = "telegram") -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(update_id) AS m FROM processed_updates WHERE channel = ?", (channel,)
            ).fetchone()
            return int(row["m"]) if row and row["m"] is not None else 0

    def prune_processed_updates(self, keep_latest: int = 5000) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM processed_updates WHERE (channel, update_id) IN ("
                "SELECT channel, update_id FROM (SELECT channel, update_id, "
                "ROW_NUMBER() OVER (PARTITION BY channel ORDER BY update_id DESC) AS rank "
                "FROM processed_updates) WHERE rank > ?)",
                (keep_latest,),
            )
            self._conn.commit()
            return cur.rowcount

    # --- Explicit User Memory (SQLite + FTS5) ---

    def add_memory(self, content: str, category: str = "preference") -> MemoryEntry:
        now = time.time()
        safe_content = GLOBAL_REDACTOR.redact(content.strip())
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO memory_entries(category, content, created_at) VALUES (?, ?, ?)",
                (category.strip() or "preference", safe_content, now),
            )
            self._conn.commit()
            return MemoryEntry(
                id=int(cur.lastrowid or 0),
                category=category.strip() or "preference",
                content=safe_content,
                created_at=now,
            )

    def list_memories(self, limit: int = 50) -> list[MemoryEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, category, content, created_at FROM memory_entries "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                MemoryEntry(
                    id=int(r["id"]),
                    category=str(r["category"]),
                    content=str(r["content"]),
                    created_at=float(r["created_at"]),
                )
                for r in rows
            ]

    def search_memories(self, query: str, limit: int = 20) -> list[MemoryEntry]:
        cleaned = "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in query).strip()
        if not cleaned:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT m.id, m.category, m.content, m.created_at "
                "FROM memory_fts f JOIN memory_entries m ON m.id = f.rowid "
                "WHERE memory_fts MATCH ? ORDER BY rank LIMIT ?",
                (" ".join(f'"{word}"' for word in cleaned.split()), limit),
            ).fetchall()
            return [
                MemoryEntry(
                    id=int(r["id"]),
                    category=str(r["category"]),
                    content=str(r["content"]),
                    created_at=float(r["created_at"]),
                )
                for r in rows
            ]

    def delete_memory(self, entry_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM memory_entries WHERE id = ?", (entry_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def clear_memories(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM memory_entries")
            self._conn.commit()
            return cur.rowcount

    def export_user_data(self) -> dict[str, Any]:
        """Export non-secret user settings, memories, and mail rules."""
        return {
            "settings": {k: v for k, v in self.all_settings().items() if k != "news_pending"},
            "memories": [
                {
                    "id": m.id,
                    "category": m.category,
                    "content": m.content,
                    "created_at": m.created_at,
                }
                for m in self.list_memories(limit=500)
            ],
            "gmail_rules": self.list_gmail_rules(),
        }

    # --- Scheduled Jobs ---

    def upsert_job(self, job: ScheduledJobRecord) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO scheduled_jobs(
                    id, kind, handler, payload_json, next_run_at, interval_seconds,
                    daily_hhmm, timezone, enabled, retry_count, max_retries, last_error,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind,
                    handler=excluded.handler,
                    payload_json=excluded.payload_json,
                    next_run_at=excluded.next_run_at,
                    interval_seconds=excluded.interval_seconds,
                    daily_hhmm=excluded.daily_hhmm,
                    timezone=excluded.timezone,
                    enabled=excluded.enabled,
                    retry_count=excluded.retry_count,
                    max_retries=excluded.max_retries,
                    last_error=excluded.last_error,
                    updated_at=excluded.updated_at
                """,
                (
                    job.id,
                    job.kind,
                    job.handler,
                    json.dumps(job.payload, ensure_ascii=False),
                    job.next_run_at,
                    job.interval_seconds,
                    job.daily_hhmm,
                    job.timezone,
                    1 if job.enabled else 0,
                    job.retry_count,
                    job.max_retries,
                    job.last_error,
                    now,
                    now,
                ),
            )
            self._conn.commit()

    def list_jobs(self, *, enabled_only: bool = True) -> list[ScheduledJobRecord]:
        sql = "SELECT * FROM scheduled_jobs"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY next_run_at ASC"
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
            return [self._row_to_job(r) for r in rows]

    def get_job(self, job_id: str) -> ScheduledJobRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return self._row_to_job(row) if row else None

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM scheduled_jobs WHERE id = ?", (job_id,))
            self._conn.commit()
            return cur.rowcount > 0

    @staticmethod
    def _row_to_job(r: sqlite3.Row) -> ScheduledJobRecord:
        return ScheduledJobRecord(
            id=str(r["id"]),
            kind=str(r["kind"]),
            handler=str(r["handler"]),
            payload=json.loads(str(r["payload_json"])),
            next_run_at=float(r["next_run_at"]),
            interval_seconds=int(r["interval_seconds"]) if r["interval_seconds"] is not None else None,
            daily_hhmm=str(r["daily_hhmm"]) if r["daily_hhmm"] is not None else None,
            timezone=str(r["timezone"]) if r["timezone"] is not None else None,
            enabled=bool(r["enabled"]),
            retry_count=int(r["retry_count"]),
            max_retries=int(r["max_retries"]),
            last_error=str(r["last_error"]) if r["last_error"] is not None else None,
        )

    # --- Reminders ---

    def add_reminder(
        self, job_id: str, chat_id: int, user_id: int, text: str, due_at: float,
        channel: str = "telegram",
    ) -> ReminderRecord:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO reminders(job_id, chat_id, user_id, text, due_at, status, created_at, channel) "
                "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                (job_id, chat_id, user_id, text, due_at, now, channel),
            )
            self._conn.commit()
            return ReminderRecord(
                id=int(cur.lastrowid or 0),
                job_id=job_id,
                chat_id=chat_id,
                user_id=user_id,
                text=text,
                due_at=due_at,
                status="pending",
                channel=channel,
            )

    def list_reminders(self, status: str = "pending") -> list[ReminderRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, job_id, chat_id, user_id, text, due_at, status, channel "
                "FROM reminders WHERE status = ? ORDER BY due_at ASC",
                (status,),
            ).fetchall()
            return [
                ReminderRecord(
                    id=int(r["id"]),
                    job_id=str(r["job_id"]),
                    chat_id=int(r["chat_id"]),
                    user_id=int(r["user_id"]),
                    text=str(r["text"]),
                    due_at=float(r["due_at"]),
                    status=str(r["status"]), channel=str(r["channel"]),
                )
                for r in rows
            ]

    def update_reminder_status(self, reminder_id: int, status: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE reminders SET status = ? WHERE id = ?", (status, reminder_id)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get_reminder(self, reminder_id: int) -> ReminderRecord | None:
        with self._lock:
            r = self._conn.execute(
                "SELECT id, job_id, chat_id, user_id, text, due_at, status, channel "
                "FROM reminders WHERE id = ?",
                (reminder_id,),
            ).fetchone()
            if not r:
                return None
            return ReminderRecord(
                id=int(r["id"]),
                job_id=str(r["job_id"]),
                chat_id=int(r["chat_id"]),
                user_id=int(r["user_id"]),
                text=str(r["text"]),
                due_at=float(r["due_at"]),
                status=str(r["status"]), channel=str(r["channel"]),
            )

    # --- Gmail State & Sender Rules ---

    def is_gmail_message_seen(self, message_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM gmail_messages WHERE message_id = ? AND digest_seen = 1", (message_id,)
            ).fetchone()
            return row is not None

    def record_gmail_message(
        self,
        *,
        message_id: str,
        thread_id: str,
        sender: str,
        subject: str,
        category: str,
        received_at: float,
        snippet: str = "",
        notified: bool = False,
        digest_seen: bool = True,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO gmail_messages(
                    message_id, thread_id, sender, subject, category,
                    received_at, notified_at, snippet, digest_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    category=excluded.category,
                    digest_seen=MAX(gmail_messages.digest_seen, excluded.digest_seen),
                    notified_at=COALESCE(gmail_messages.notified_at, excluded.notified_at)
                """,
                (
                    message_id,
                    thread_id,
                    sender,
                    subject,
                    category,
                    received_at,
                    time.time() if notified else None,
                    snippet[:400],
                    int(digest_seen),
                ),
            )
            self._conn.commit()

    def get_gmail_message(self, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM gmail_messages WHERE message_id = ?", (message_id,)
            ).fetchone()
            return dict(row) if row else None

    def set_gmail_rule(self, sender_pattern: str, rule_type: str) -> None:
        """Store sender rule ('priority' or 'ignore')."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO gmail_rules(sender_pattern, rule_type, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(sender_pattern) DO UPDATE SET rule_type=excluded.rule_type",
                (sender_pattern.lower().strip(), rule_type, time.time()),
            )
            self._conn.commit()

    def list_gmail_rules(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT sender_pattern, rule_type FROM gmail_rules ORDER BY sender_pattern"
            ).fetchall()
            return {str(r["sender_pattern"]): str(r["rule_type"]) for r in rows}

    # --- Alert States ---

    def get_alert_state(self, alert_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM alert_states WHERE alert_key = ?", (alert_key,)
            ).fetchone()
            return dict(row) if row else None

    def save_alert_state(
        self,
        *,
        alert_key: str,
        active: bool,
        breach_count: int,
        last_notified_at: float,
        last_message: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO alert_states(
                    alert_key, active, breach_count, last_notified_at, last_message, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(alert_key) DO UPDATE SET
                    active=excluded.active,
                    breach_count=excluded.breach_count,
                    last_notified_at=excluded.last_notified_at,
                    last_message=excluded.last_message,
                    updated_at=excluded.updated_at
                """,
                (
                    alert_key,
                    1 if active else 0,
                    breach_count,
                    last_notified_at,
                    last_message,
                    time.time(),
                ),
            )
            self._conn.commit()

    # --- GitHub pull requests ---

    def pr_watches(self) -> dict[str, PRWatch]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM pr_watches ORDER BY rowid").fetchall()
        return {
            r["pr_key"]: PRWatch(
                r["pr_key"], r["source"], r["state"], r["thread_link"], bool(r["agent_watching"]),
                json.loads(r["snapshot_json"]), r["updated_at"],
            ) for r in rows
        }

    def save_pr_watch(self, watch: PRWatch) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO pr_watches(pr_key, source, state, thread_link, agent_watching,
                                          snapshot_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(pr_key) DO UPDATE SET source=excluded.source, state=excluded.state,
                       thread_link=excluded.thread_link, agent_watching=excluded.agent_watching,
                       snapshot_json=excluded.snapshot_json, updated_at=excluded.updated_at""",
                (watch.key, watch.source, watch.state, watch.thread_link, watch.agent_watching,
                 json.dumps(watch.snapshot, separators=(",", ":")), watch.updated_at),
            )

    # --- T3 Code Thread Snapshots ---

    def get_t3_snapshots(self) -> dict[str, dict[str, str]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM t3_thread_snapshots").fetchall()
            return {str(r["thread_id"]): {k: str(r[k]) for k in r.keys()} for r in rows}

    def save_t3_snapshot(
        self,
        *,
        thread_id: str,
        project_name: str,
        title: str,
        status: str,
        link: str,
        updated_at: str,
        run_id: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO t3_thread_snapshots(
                    thread_id, project_name, title, status, link, updated_at, run_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    project_name=excluded.project_name,
                    title=excluded.title,
                    status=excluded.status,
                    link=excluded.link,
                    updated_at=excluded.updated_at,
                    run_id=excluded.run_id
                """,
                (thread_id, project_name, title, status, link, updated_at, run_id),
            )
            self._conn.commit()

    # --- News Deduplication & Official X API v2 Cache/Budget ---

    def is_news_item_seen(self, item_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM news_seen_items WHERE item_id = ?", (item_id,)
            ).fetchone()
            return row is not None

    def record_news_item(self, *, item_id: str, source: str, title: str, url: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO news_seen_items(item_id, source, title, url, seen_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (item_id, source, title[:300], url, time.time()),
            )
            self._conn.commit()

    def get_x_user_cache(self, handle: str) -> dict[str, str | None] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT handle, user_id, last_tweet_id FROM x_user_cache WHERE handle = ?",
                (handle.lower().lstrip("@"),),
            ).fetchone()
            if not row:
                return None
            return {
                "handle": str(row["handle"]),
                "user_id": str(row["user_id"]),
                "last_tweet_id": str(row["last_tweet_id"]) if row["last_tweet_id"] else None,
            }

    def save_x_user_cache(
        self, *, handle: str, user_id: str, last_tweet_id: str | None = None
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO x_user_cache(handle, user_id, last_tweet_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(handle) DO UPDATE SET
                    user_id=excluded.user_id,
                    last_tweet_id=COALESCE(excluded.last_tweet_id, x_user_cache.last_tweet_id),
                    updated_at=excluded.updated_at
                """,
                (handle.lower().lstrip("@"), user_id, last_tweet_id, time.time()),
            )
            self._conn.commit()

    def get_x_daily_posts_read(self, day_utc: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT posts_read FROM x_daily_usage WHERE day_utc = ?", (day_utc,)
            ).fetchone()
            return int(row["posts_read"]) if row else 0

    def increment_x_daily_posts_read(self, day_utc: str, delta: int) -> int:
        if delta <= 0:
            return self.get_x_daily_posts_read(day_utc)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO x_daily_usage(day_utc, posts_read) VALUES (?, ?)
                ON CONFLICT(day_utc) DO UPDATE SET posts_read = x_daily_usage.posts_read + excluded.posts_read
                """,
                (day_utc, delta),
            )
            self._conn.commit()
            return self.get_x_daily_posts_read(day_utc)

    def upsert_news_subscription(
        self, *, kind: str, target: str, label: str, state: str = "active"
    ) -> None:
        """Persist an active or removed news subscription ('x' handle or 'rss' URL)."""
        norm_target = target.lower().lstrip("@").strip() if kind == "x" else target.strip()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO news_subscriptions(kind, target, label, state, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(kind, target) DO UPDATE SET
                    label=excluded.label,
                    state=excluded.state,
                    updated_at=excluded.updated_at
                """,
                (kind, norm_target, label.strip(), state, time.time()),
            )
            self._conn.commit()

    def list_news_subscriptions(self, *, kind: str | None = None) -> list[dict[str, str]]:
        sql = "SELECT kind, target, label, state FROM news_subscriptions"
        params: tuple[str, ...] = ()
        if kind is not None:
            sql += " WHERE kind = ?"
            params = (kind,)
        sql += " ORDER BY kind, label"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [
                {
                    "kind": str(r["kind"]),
                    "target": str(r["target"]),
                    "label": str(r["label"]),
                    "state": str(r["state"]),
                }
                for r in rows
            ]

    # --- Audit Log (Bounded & Secret-Redacted) ---

    def record_audit(
        self,
        *,
        user_id: int | None,
        action: str,
        permission: str,
        outcome: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        safe_details = redact_dict(details or {})
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit_log(timestamp, user_id, action, permission, outcome, details_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    time.time(),
                    user_id,
                    GLOBAL_REDACTOR.redact(action),
                    permission,
                    outcome,
                    json.dumps(safe_details, ensure_ascii=False),
                ),
            )
            self._conn.execute(
                "DELETE FROM audit_log WHERE id NOT IN ("
                "SELECT id FROM audit_log ORDER BY id DESC LIMIT ?)",
                (self._max_audit_entries,),
            )
            self._conn.commit()

    def recent_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, timestamp, user_id, action, permission, outcome, details_json "
                "FROM audit_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
