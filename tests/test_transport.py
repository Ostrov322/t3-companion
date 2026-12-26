"""Tests for Telegram message chunking, update parsing, and Webhook secret_token auth."""

from __future__ import annotations

import asyncio
import json
import unittest

from t3_companion.core.types import IncomingUpdate
from t3_companion.transport.base import parse_telegram_update, split_telegram_message
from t3_companion.transport.webhook import WebhookTransport


async def _raw_http_post(
    port: int, path: str, body: bytes, headers: dict[str, str]
) -> tuple[int, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        hdr_lines = [
            f"POST {path} HTTP/1.1",
            f"Host: 127.0.0.1:{port}",
            f"Content-Length: {len(body)}",
            "Content-Type: application/json",
            *(f"{k}: {v}" for k, v in headers.items()),
            "",
            "",
        ]
        writer.write("\r\n".join(hdr_lines).encode("latin-1") + body)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(4096), timeout=5.0)
        head, _, resp_body = raw.partition(b"\r\n\r\n")
        status_code = int(head.split(b" ")[1])
        return status_code, resp_body
    finally:
        writer.close()
        await writer.wait_closed()


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def test_split_long_message_under_limit(self) -> None:
        text = "\n\n".join(f"Paragraph {i} " + ("x" * 100) for i in range(60))
        chunks = split_telegram_message(text, max_len=1000)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 1000 for c in chunks))

    def test_parse_message_and_callback_updates(self) -> None:
        u1 = parse_telegram_update(
            {
                "update_id": 10,
                "message": {
                    "message_id": 1,
                    "date": 1700000000,
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42, "username": "alice"},
                    "text": "/status",
                },
            }
        )
        self.assertIsNotNone(u1)
        assert u1 is not None and u1.message is not None
        self.assertEqual(u1.message.text, "/status")

        u2 = parse_telegram_update(
            {
                "update_id": 11,
                "callback_query": {
                    "id": "cb1",
                    "from": {"id": 42, "username": "alice"},
                    "message": {"message_id": 5, "chat": {"id": 42, "type": "private"}},
                    "data": "core:cmd:status",
                },
            }
        )
        self.assertIsNotNone(u2)
        assert u2 is not None and u2.callback is not None
        self.assertEqual(u2.callback.data, "core:cmd:status")

    async def test_webhook_secret_token_enforcement_and_delivery(self) -> None:
        received: list[IncomingUpdate] = []
        done = asyncio.Event()

        async def on_update(u: IncomingUpdate) -> None:
            received.append(u)
            done.set()

        transport = WebhookTransport(
            host="127.0.0.1",
            port=0,  # ephemeral port
            path="/telegram/webhook",
            secret_token="top-secret-webhook-token",
            max_body_bytes=4096,
        )
        await transport.start(on_update)
        try:
            payload = json.dumps(
                {
                    "update_id": 77,
                    "message": {
                        "message_id": 2,
                        "date": 1700000001,
                        "chat": {"id": 42, "type": "private"},
                        "from": {"id": 42, "username": "owner"},
                        "text": "/health",
                    },
                }
            ).encode("utf-8")

            # Missing or wrong secret token -> 401
            code_bad, _ = await _raw_http_post(
                transport.bound_port,
                "/telegram/webhook",
                payload,
                {"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            )
            self.assertEqual(code_bad, 401)
            self.assertEqual(len(received), 0)

            # Oversized payload -> 413
            code_big, _ = await _raw_http_post(
                transport.bound_port,
                "/telegram/webhook",
                b"a" * 5000,
                {"X-Telegram-Bot-Api-Secret-Token": "top-secret-webhook-token"},
            )
            self.assertEqual(code_big, 413)

            # Valid secret token -> 200 & delivered asynchronously
            code_ok, _ = await _raw_http_post(
                transport.bound_port,
                "/telegram/webhook",
                payload,
                {"X-Telegram-Bot-Api-Secret-Token": "top-secret-webhook-token"},
            )
            self.assertEqual(code_ok, 200)
            await asyncio.wait_for(done.wait(), timeout=2.0)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0].update_id, 77)
        finally:
            await transport.stop()


if __name__ == "__main__":
    unittest.main()
