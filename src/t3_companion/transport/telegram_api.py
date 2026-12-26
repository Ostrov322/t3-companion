"""Official Telegram Bot API HTTPS client using Python standard library only."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import ssl
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from t3_companion.core.types import OutgoingMessage
from t3_companion.logging_setup import GLOBAL_REDACTOR
from t3_companion.transport.base import TelegramAPIError, split_telegram_message

logger = logging.getLogger(__name__)


class TelegramAPIClient:
    """Async-friendly official Telegram Bot API client with rate-limit retry and redaction."""

    def __init__(
        self,
        bot_token: str,
        *,
        base_url: str = "https://api.telegram.org",
        request_timeout: float = 40.0,
        max_retries: int = 3,
    ) -> None:
        self._token = bot_token
        GLOBAL_REDACTOR.register(bot_token)
        self._base_url = base_url.rstrip("/")
        self._timeout = request_timeout
        self._max_retries = max_retries
        self._ssl_ctx = ssl.create_default_context()

    def _endpoint(self, method: str) -> str:
        return f"{self._base_url}/bot{self._token}/{method}"

    def _sync_json_request(
        self, method: str, payload: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url=self._endpoint(method),
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        return self._execute_request(req, timeout)

    def _sync_multipart_request(
        self,
        method: str,
        fields: dict[str, str],
        file_field: str,
        file_path: Path,
        timeout: float,
    ) -> dict[str, Any]:
        boundary = f"----T3Companion{uuid.uuid4().hex}"
        chunks: list[bytes] = []
        for k, v in fields.items():
            chunks.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n".encode("utf-8")
            )
        mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        data = file_path.read_bytes()
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        )
        chunks.append(data)
        chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(chunks)
        req = urllib.request.Request(
            url=self._endpoint(method),
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        return self._execute_request(req, timeout)

    def _execute_request(self, req: urllib.request.Request, timeout: float) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=self._ssl_ctx) as resp:
                raw = resp.read().decode("utf-8")
                parsed = json.loads(raw)
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw_err = ""
            try:
                raw_err = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            retry_after: float | None = None
            desc = raw_err or str(exc)
            try:
                err_json = json.loads(raw_err)
                desc = str(err_json.get("description") or desc)
                params = err_json.get("parameters") or {}
                if "retry_after" in params:
                    retry_after = float(params["retry_after"])
            except Exception:
                pass
            raise TelegramAPIError(
                GLOBAL_REDACTOR.redact(f"Telegram API HTTP {status}: {desc}"),
                status_code=status,
                retry_after=retry_after,
            ) from None
        except urllib.error.URLError as exc:
            raise TelegramAPIError(
                GLOBAL_REDACTOR.redact(f"Telegram network error: {exc.reason}"),
                status_code=0,
            ) from None

        if not isinstance(parsed, dict) or not parsed.get("ok"):
            desc = str(parsed.get("description", "unknown error")) if isinstance(parsed, dict) else "invalid response"
            raise TelegramAPIError(GLOBAL_REDACTOR.redact(f"Telegram API error: {desc}"))
        return parsed

    async def call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        effective_timeout = timeout if timeout is not None else self._timeout
        attempt = 0
        while True:
            attempt += 1
            try:
                res = await asyncio.to_thread(
                    self._sync_json_request, method, payload or {}, effective_timeout
                )
                return res.get("result")
            except TelegramAPIError as exc:
                if exc.status_code == 429 and exc.retry_after and attempt <= self._max_retries:
                    wait_s = min(60.0, exc.retry_after + 0.5)
                    logger.warning("Telegram 429 rate limit on %s; waiting %.1fs", method, wait_s)
                    await asyncio.sleep(wait_s)
                    continue
                if exc.status_code in {0, 500, 502, 503, 504} and attempt <= self._max_retries:
                    await asyncio.sleep(min(10.0, 0.75 * (2 ** (attempt - 1))))
                    continue
                raise

    async def get_me(self) -> dict[str, Any]:
        result = await self.call("getMe")
        return dict(result) if isinstance(result, dict) else {}

    async def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout: int = 30,
        allowed_updates: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": allowed_updates or ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        result = await self.call("getUpdates", payload, timeout=max(self._timeout, timeout + 10))
        return list(result) if isinstance(result, list) else []

    async def set_webhook(
        self,
        *,
        url: str,
        secret_token: str,
        allowed_updates: list[str] | None = None,
        max_connections: int = 20,
    ) -> bool:
        payload: dict[str, Any] = {
            "url": url,
            "secret_token": secret_token,
            "max_connections": max_connections,
            "allowed_updates": allowed_updates or ["message", "callback_query"],
        }
        return bool(await self.call("setWebhook", payload))

    async def delete_webhook(self, *, drop_pending_updates: bool = False) -> bool:
        return bool(
            await self.call("deleteWebhook", {"drop_pending_updates": drop_pending_updates})
        )

    async def send_message(self, chat_id: int, message: OutgoingMessage) -> list[int]:
        chunks = split_telegram_message(message.text)
        sent_ids: list[int] = []
        for idx, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": message.disable_web_page_preview,
            }
            if message.parse_mode:
                payload["parse_mode"] = message.parse_mode
            if idx == len(chunks) - 1 and message.buttons:
                payload["reply_markup"] = {
                    "inline_keyboard": [
                        [btn.to_telegram() for btn in row] for row in message.buttons
                    ]
                }
            res = await self.call("sendMessage", payload)
            if isinstance(res, dict) and "message_id" in res:
                sent_ids.append(int(res["message_id"]))
        return sent_ids

    async def edit_message(
        self, chat_id: int, message_id: int, message: OutgoingMessage
    ) -> None:
        chunks = split_telegram_message(message.text)
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": chunks[0],
            "disable_web_page_preview": message.disable_web_page_preview,
        }
        if message.parse_mode:
            payload["parse_mode"] = message.parse_mode
        if message.buttons:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [btn.to_telegram() for btn in row] for row in message.buttons
                ]
            }
        await self.call("editMessageText", payload)
        for extra in chunks[1:]:
            await self.send_message(chat_id, OutgoingMessage(text=extra))

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        await self.call("answerCallbackQuery", payload)

    async def send_document(
        self, chat_id: int, file_path: Path, caption: str = ""
    ) -> int:
        fields = {"chat_id": str(chat_id)}
        if caption:
            fields["caption"] = caption[:1024]
        res = await asyncio.to_thread(
            self._sync_multipart_request,
            "sendDocument",
            fields,
            "document",
            file_path,
            self._timeout,
        )
        result = res.get("result")
        return int(result["message_id"]) if isinstance(result, dict) and "message_id" in result else 0

    async def send_photo(self, chat_id: int, file_path: Path, caption: str = "") -> int:
        fields = {"chat_id": str(chat_id)}
        if caption:
            fields["caption"] = caption[:1024]
        res = await asyncio.to_thread(
            self._sync_multipart_request,
            "sendPhoto",
            fields,
            "photo",
            file_path,
            self._timeout,
        )
        result = res.get("result")
        return int(result["message_id"]) if isinstance(result, dict) and "message_id" in result else 0
