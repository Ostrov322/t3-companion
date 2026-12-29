"""Minimal zero-dependency RFC 6455 asyncio WebSocket client for Discord Gateway."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import ssl
import struct
from urllib.parse import urlparse

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


class WebSocketClosed(ConnectionError):
    """Raised when the remote peer closes the WebSocket connection."""

    def __init__(self, code: int = 1000, reason: str = "") -> None:
        super().__init__(f"WebSocket closed (code={code}, reason={reason!r})")
        self.code = code
        self.reason = reason


def encode_client_frame(opcode: int, payload: bytes) -> bytes:
    """Encode a masked RFC 6455 client-to-server WebSocket frame."""
    first = 0x80 | (opcode & 0x0F)
    length = len(payload)
    mask_key = os.urandom(4)

    header = bytearray([first])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)

    masked = bytes(b ^ mask_key[idx & 3] for idx, b in enumerate(payload))
    return bytes(header) + masked


def compute_accept_key(sec_key: str) -> str:
    digest = hashlib.sha1((sec_key + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


class AsyncWebSocketClient:
    """Lightweight RFC 6455 TLS/plaintext WebSocket client using Python stdlib asyncio."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._write_lock = asyncio.Lock()
        self._closed = False

    @classmethod
    async def connect(cls, url: str, *, timeout: float = 15.0) -> AsyncWebSocketClient:
        parsed = urlparse(url)
        if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
            raise ValueError(f"Invalid WebSocket URL: {url!r}")
        use_tls = parsed.scheme == "wss"
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        ssl_ctx = ssl.create_default_context() if use_tls else None
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                host=parsed.hostname,
                port=port,
                ssl=ssl_ctx,
                server_hostname=parsed.hostname if use_tls else None,
            ),
            timeout=timeout,
        )

        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = parsed.hostname if (port in {80, 443}) else f"{parsed.hostname}:{port}"
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {sec_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "User-Agent: t3-companion/0.1\r\n\r\n"
        ).encode("ascii")
        writer.write(handshake)
        await writer.drain()

        status_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if b"101" not in status_line:
            writer.close()
            raise ConnectionError(
                f"WebSocket handshake failed: {status_line.decode('latin-1', errors='replace').strip()}"
            )

        headers: dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if line in {b"\r\n", b"\n", b""}:
                break
            decoded = line.decode("latin-1").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        expected_accept = compute_accept_key(sec_key)
        if headers.get("sec-websocket-accept") != expected_accept:
            writer.close()
            raise ConnectionError("WebSocket Sec-WebSocket-Accept mismatch")

        return cls(reader, writer)

    async def send_text(self, text: str) -> None:
        if self._closed:
            raise WebSocketClosed(1006, "socket already closed")
        frame = encode_client_frame(OP_TEXT, text.encode("utf-8"))
        async with self._write_lock:
            self._writer.write(frame)
            await self._writer.drain()

    async def send_pong(self, payload: bytes = b"") -> None:
        if self._closed:
            return
        frame = encode_client_frame(OP_PONG, payload[:125])
        async with self._write_lock:
            self._writer.write(frame)
            await self._writer.drain()

    async def recv_text(self, *, max_payload_bytes: int = 4 * 1024 * 1024) -> str:
        """Read the next complete text message, automatically handling pings and fragmentation."""
        fragments: list[bytes] = []
        while True:
            head = await self._reader.readexactly(2)
            fin = bool(head[0] & 0x80)
            opcode = head[0] & 0x0F
            masked = bool(head[1] & 0x80)
            length = head[1] & 0x7F

            if length == 126:
                length = struct.unpack("!H", await self._reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self._reader.readexactly(8))[0]
            if length > max_payload_bytes:
                await self.close(1009, "payload too large")
                raise WebSocketClosed(1009, "payload too large")

            mask_key = await self._reader.readexactly(4) if masked else b""
            payload = await self._reader.readexactly(length) if length > 0 else b""
            if masked:
                payload = bytes(b ^ mask_key[idx & 3] for idx, b in enumerate(payload))

            if opcode == OP_PING:
                await self.send_pong(payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                code = 1000
                reason = ""
                if len(payload) >= 2:
                    code = struct.unpack("!H", payload[:2])[0]
                    reason = payload[2:].decode("utf-8", errors="replace")
                self._closed = True
                raise WebSocketClosed(code, reason)

            if opcode in {OP_TEXT, OP_CONTINUATION, OP_BINARY}:
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            self._writer.close()
            return
        self._closed = True
        try:
            payload = struct.pack("!H", code) + reason.encode("utf-8")[:100]
            async with self._write_lock:
                self._writer.write(encode_client_frame(OP_CLOSE, payload))
                await asyncio.wait_for(self._writer.drain(), 2)
        except Exception:
            pass
        try:
            self._writer.close()
            await asyncio.wait_for(self._writer.wait_closed(), 2)
        except Exception:
            pass
