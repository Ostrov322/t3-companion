"""Tests for config loading, validation invariants, and secret redaction."""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from t3_companion.config import CompanionConfig, ConfigError, load_config
from t3_companion.core.storage import SQLiteStorage
from t3_companion.logging_setup import RedactingFilter, SecretRedactor


class ConfigAndRedactionTests(unittest.TestCase):
    def test_example_config_is_valid(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        cfg = load_config(repo_root / "config.example.toml", require_secrets=False)
        self.assertEqual(cfg.app.timezone, "Europe/Berlin")
        self.assertEqual(cfg.telegram.transport, "polling")
        self.assertFalse(cfg.ai.enabled)

    def test_rejects_invalid_timezone(self) -> None:
        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [42]
        cfg.app.timezone = "Mars/Olympus"
        with self.assertRaises(ConfigError):
            cfg.validate()

    def test_rejects_public_webhook_bind_host(self) -> None:
        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [42]
        cfg.telegram.transport = "webhook"
        cfg.telegram.webhook_listen_host = "0.0.0.0"
        with self.assertRaises(ConfigError):
            cfg.validate()

    def test_rejects_credentials_in_browser_urls(self) -> None:
        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [42]
        cfg.browser.novnc_url = "https://user:secret@example.com/tools/browser/vnc.html"
        with self.assertRaises(ConfigError):
            cfg.validate()

        cfg.browser.novnc_url = "https://example.com/tools/browser/vnc.html?password=123"
        with self.assertRaises(ConfigError):
            cfg.validate()

    def test_rejects_non_readonly_gmail_scope(self) -> None:
        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [42]
        cfg.gmail.scopes = ["https://www.googleapis.com/auth/gmail.send"]
        with self.assertRaises(ConfigError):
            cfg.validate()

    def test_rejects_invalid_gmail_latest_limit(self) -> None:
        cfg = CompanionConfig()
        cfg.telegram.allowed_user_ids = [42]
        cfg.gmail.latest_messages_limit = 0
        with self.assertRaises(ConfigError):
            cfg.validate()
        cfg.gmail.latest_messages_limit = 100
        with self.assertRaises(ConfigError):
            cfg.validate()

    def test_secret_redactor_scrubs_logs_and_audit(self) -> None:
        redactor = SecretRedactor()
        fake_bot_token = "987654321:AAFakeSecretTokenValue1234567890abcd"
        fake_custom = "super-secret-custom-value-999"
        redactor.register(fake_bot_token)
        redactor.register(fake_custom)

        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Failed calling https://api.telegram.org/bot%s/getUpdates Bearer ya29.abcdefghijklmnopqrstuvwx %s",
            args=(fake_bot_token, fake_custom),
            exc_info=None,
        )
        filt = RedactingFilter(redactor)
        self.assertTrue(filt.filter(record))
        rendered = record.getMessage()
        self.assertNotIn(fake_bot_token, rendered)
        self.assertNotIn(fake_custom, rendered)
        self.assertNotIn("ya29.", rendered)
        self.assertIn("[REDACTED]", rendered)

        # Audit log must also never persist tokens or secrets
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStorage(Path(tmp) / "test.db")
            try:
                store.record_audit(
                    user_id=1,
                    action="auth_check",
                    permission="READ",
                    outcome="error",
                    details={
                        "token": fake_bot_token,
                        "api_key": "sk-1234567890abcdefghijklmnop",
                        "note": f"authorization=Bearer {fake_bot_token}",
                    },
                )
                rows = store.recent_audit(limit=5)
                self.assertEqual(len(rows), 1)
                dumped = rows[0]["details_json"]
                self.assertNotIn(fake_bot_token, dumped)
                self.assertNotIn("sk-1234567890", dumped)
                self.assertIn("[REDACTED]", dumped)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
