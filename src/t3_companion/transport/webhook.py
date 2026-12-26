"""Opt-in loopback Webhook transport verifying X-Telegram-Bot-Api-Secret-Token."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging

from t3_companion.transport.base import UpdateHandler, parse_telegram_update
from t3_companion.transport.telegram_api import TelegramAPIClient

logger = logging.getLogger(__name__)


class WebhookTransport:
    """Loopback-only HTTP webhook receiver designed to sit behind Cloudflare Tunnel or Nginx.

    Security controls:
    - Binds strictly to loopback (127.0.0.1 / ::1).
    - Requires exact X-Telegram-Bot-Api-Secret-Token verified via hmac.compare_digest.
    - Enforces maximum request body size and responds immediately with 200 OK after enqueueing.
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8787,
        path: str = "/telegram/webhook",
        secret_token: str,
        public_url: str = "",
        client: TelegramAPIClient | None = None,
        max_body_bytes: int = 262_144,
        max_queue_size: int = 128,
        max_concurrent_updates: int = 4,
    ) -> None:
        if host not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("WebhookTransport must bind to loopback only")
        if not secret_token:
            raise ValueError("WebhookTransport requires a non-empty secret_token")
        self._host = host
        self._port = port
        self._path = path
        self._secret_token = secret_token
        self._public_url = public_url
        self._client = client
        self._max_body_bytes = max_body_bytes
        self._queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=max_queue_size)
        self._max_concurrent = max_concurrent_updates
        self._server: asyncio.Server | None = None
        self._workers: list[asyncio.Task[None]] = []
        self._bound_port: int = port

    @property
    def bound_port(self) -> int:
        return self._bound_port

    async def start(self, on_update: UpdateHandler) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_connection, host=self._host, port=self._port
        )
        sockets = self._server.sockets
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])
        for idx in range(self._max_concurrent):
            self._workers.append(
                asyncio.create_task(
                    self._worker_loop(on_update), name=f"t3-webhook-worker-{idx}"
                )
            )
        if self._client and self._public_url:
            await self._client.set_webhook(
                url=self._public_url, secret_token=self._secret_token
            )
            logger.info("Registered Telegram webhook endpoint: %s", self._public_url)
        logger.info("Webhook listener active on http://%s:%d%s", self._host, self._bound_port, self._path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
            self._workers.clear()

    async def _worker_loop(self, on_update: UpdateHandler) -> None:
        while True:
            raw = await self._queue.get()
            try:
                parsed = parse_telegram_update(raw)
                if parsed is not None:
                    await on_update(parsed)
            except Exception as exc:
                logger.exception("Webhook update processing failed: %s", exc)
            finally:
                self._queue.task_done()

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not request_line:
                return
            parts = request_line.decode("latin-1").strip().split(" ")
            if len(parts) < 2:
                await self._write_response(writer, 400, "Bad Request")
                return
            method, target = parts[0].upper(), parts[1].split("?", 1)[0]

            headers: dict[str, str] = {}
            for _ in range(64):
                line = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if line in {b"\r\n", b"\n", b""}:
                    break
                decoded = line.decode("latin-1").strip()
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if target == "/healthz" and method == "GET":
                await self._write_response(writer, 200, "OK", body=b'{"ok":true}')
                return

            if target != self._path or method != "POST":
                await self._write_response(writer, 404, "Not Found")
                return

            provided_secret = headers.get("x-telegram-bot-api-secret-token", "")
            if not hmac.compare_digest(provided_secret, self._secret_token):
                logger.warning("Rejected webhook request with invalid secret token")
                await self._write_response(writer, 401, "Unauthorized")
                return

            try:
                content_length = int(headers.get("content-length", "0"))
            except ValueError:
                await self._write_response(writer, 400, "Invalid Content-Length")
                return
            if content_length <= 0 or content_length > self._max_body_bytes:
                await self._write_response(writer, 413, "Payload Too Large")
                return

            body = await asyncio.wait_for(reader.readexactly(content_length), timeout=10.0)
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                await self._write_response(writer, 400, "Invalid JSON")
                return
            if not isinstance(payload, dict):
                await self._write_response(writer, 400, "Expected JSON object")
                return

            try:
                self._queue.put_nowait(payload)
            except asyncio.QueueFull:
                await self._write_response(writer, 503, "Service Busy")
                return

            await self._write_response(writer, 200, "OK", body=b'{"ok":true}')
        except TimeoutError:
            await self._write_response(writer, 408, "Request Timeout")
        except Exception as exc:
            logger.debug("Webhook connection error: %s", exc)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _write_response(
        writer: asyncio.StreamWriter,
        status_code: int,
        reason: str,
        body: bytes = b"",
    ) -> None:
        resp = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + body
        writer.write(resp)
        await writer.drain()
