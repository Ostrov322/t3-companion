"""Tests for SQLite migrations, restart persistence, FTS5 memory, dedup, and backup."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from t3_companion.core.storage import ScheduledJobRecord, SQLiteStorage


class StorageAndMemoryTests(unittest.TestCase):
    def test_persistence_across_restart_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            bkp_path = Path(tmp) / "backup.db"

            store1 = SQLiteStorage(db_path)
            self.assertTrue(store1.mark_update_processed(101))
            self.assertFalse(store1.mark_update_processed(101))  # duplicate rejected
            self.assertEqual(store1.get_last_update_id(), 101)

            store1.set_setting("timezone", "Europe/Moscow")
            m1 = store1.add_memory("Не беспокоить по выходным утром")
            m2 = store1.add_memory("Оплата VPS netcup 15 числа")
            store1.upsert_job(
                ScheduledJobRecord(
                    id="rem:restart1",
                    kind="once",
                    handler="reminders.fire",
                    payload={"text": "check server"},
                    next_run_at=time.time() + 60,
                    interval_seconds=None,
                    daily_hhmm=None,
                    timezone=None,
                    enabled=True,
                    retry_count=0,
                    max_retries=3,
                    last_error=None,
                )
            )
            store1.backup_to(bkp_path)
            store1.close()

            # Simulate restart by opening a fresh SQLiteStorage against the same DB
            store2 = SQLiteStorage(db_path)
            try:
                self.assertEqual(store2.get_last_update_id(), 101)
                self.assertFalse(store2.mark_update_processed(101))
                self.assertEqual(store2.get_setting("timezone"), "Europe/Moscow")

                found = store2.search_memories("netcup")
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0].id, m2.id)

                jobs = store2.list_jobs()
                self.assertEqual(len(jobs), 1)
                self.assertEqual(jobs[0].id, "rem:restart1")

                self.assertTrue(store2.delete_memory(m1.id))
                self.assertEqual(len(store2.list_memories()), 1)

                exported = store2.export_user_data()
                self.assertEqual(exported["settings"]["timezone"], "Europe/Moscow")
                self.assertEqual(len(exported["memories"]), 1)

                cleared = store2.clear_memories()
                self.assertEqual(cleared, 1)
                self.assertEqual(store2.list_memories(), [])
            finally:
                store2.close()

            # Verify online backup file is valid and complete
            bkp_store = SQLiteStorage(bkp_path)
            try:
                self.assertEqual(len(bkp_store.list_memories()), 2)
            finally:
                bkp_store.close()


if __name__ == "__main__":
    unittest.main()
