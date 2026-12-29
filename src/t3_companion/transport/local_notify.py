"""Authenticated loopback-only bridge from local agents to the notification manager."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import json
import logging
import os
import secrets
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from t3_companion.config import CompanionConfig, ConfigError
from t3_companion.core.notifications import NotificationManager
from t3_companion.core.storage import SQLiteStorage
from t3_companion.core.types import InlineButton, Priority
from t3_companion.integrations.github_pr import PRRef
from t3_companion.logging_setup import GLOBAL_REDACTOR

logger = logging.getLogger(__name__)
_ENDPOINT = '/api/v1/notify'


def local_token(config: CompanionConfig, *, create: bool = False) -> str:
    cfg = config.local_notify
    token = '' if cfg.token_file else os.environ.get(cfg.token_env, '').strip()
    if not token:
        path = (Path(cfg.token_file) if cfg.token_file else
                Path(config.app.data_dir) / 'local_notify.token').expanduser()
        if create and not cfg.token_file and not path.exists():
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as stream:
                stream.write(secrets.token_urlsafe(32) + '\n')
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
            raise ConfigError('Local notify requires a private token file (0600)')
        token = path.read_text().strip()
    if len(token) < 32 or not token.isascii() or not token.isprintable() or ' ' in token:
        raise ConfigError('Local notify token must contain at least 32 non-space ASCII characters')
    GLOBAL_REDACTOR.register(token)
    return token


def post_notification(config: CompanionConfig, payload: dict[str, str]) -> dict[str, Any]:
    """CLI client: never start another engine or open the bot database."""
    cfg = config.local_notify
    if not cfg.enabled or cfg.listen_host != '127.0.0.1':
        raise ConfigError('Local notify is disabled or not on loopback')
    body = json.dumps(payload, ensure_ascii=False).encode()
    if len(body) > cfg.max_body_bytes:
        raise ConfigError('Notification payload too large')
    token = local_token(config)
    conn = http.client.HTTPConnection('127.0.0.1', cfg.listen_port, timeout=30)
    try:
        conn.request('POST', _ENDPOINT, body, {'Content-Type': 'application/json',
                                              'Authorization': f'Bearer {token}'})
        response = conn.getresponse()
        if response.status != 200:
            raise ConfigError(f'Local notify rejected: HTTP {response.status}')
        return json.loads(response.read(1024))
    finally:
        conn.close()


def _content(payload: dict[str, str]) -> tuple[str, str, Priority, str, list[list[InlineButton]]]:
    limits = {'category': 12, 'priority': 10, 'title': 180, 'message': 3000,
              'url': 1024, 'url_label': 60, 'dedup_key': 250, 'pr': 255}
    for key, value in payload.items():
        if key not in limits or not isinstance(value, str) or len(value) > limits[key]:
            raise ValueError('invalid field')
    category = payload.get('category', 'pr')
    if category not in {'pr', 't3', 'general'} or not payload.get('message', '').strip():
        raise ValueError('invalid notification')
    priority = Priority(payload.get('priority', 'normal').upper())
    title = payload.get('title', '').strip()
    url = payload.get('url', '')
    if payload.get('pr'):
        ref = PRRef.parse(payload['pr'])
        if category != 'pr' or (url and PRRef.parse(url) != ref):
            raise ValueError('inconsistent PR')
        url = ref.url
        if not title:
            title = ref.key
    buttons = []
    if url:
        parts = urlsplit(url)
        if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.query or '\\' in url
                or not url.isprintable() or ' ' in url or GLOBAL_REDACTOR.redact(url) != url):
            raise ValueError('invalid URL')
        if category == 'pr':
            url = PRRef.parse(url).url
        label = GLOBAL_REDACTOR.redact(payload.get('url_label') or ('GitHub PR' if category == 'pr' else '🔗'))
        buttons = [[InlineButton(label, url=url)]]
    text = GLOBAL_REDACTOR.redact(f"{title}\n{payload['message'].strip()}".strip())
    text = text.replace('@', '@\u200b')
    key = payload.get('dedup_key') or 'hook:' + hashlib.sha256(f'{url}\n{text}'.encode()).hexdigest()
    return text, category, priority, key, buttons


class LocalNotifyServer:
    def __init__(self, config: CompanionConfig, alerts: NotificationManager, storage: SQLiteStorage) -> None:
        self.cfg = config.local_notify
        if self.cfg.listen_host != '127.0.0.1' or not self.cfg.enabled:
            raise ConfigError('Local notify requires enabled loopback config')
        self._secret = ('Bearer ' + local_token(config, create=True)).encode()
        self._alerts = alerts
        self._storage = storage
        self._recent: deque[float] = deque()
        self._server: asyncio.Server | None = None
        self._handlers: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, '127.0.0.1', self.cfg.listen_port, limit=8192)
        logger.info('Local notify listening on loopback port %d', self.cfg.listen_port)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            for task in self._handlers:
                task.cancel()
            await asyncio.gather(*self._handlers, return_exceptions=True)
            await self._server.wait_closed()

    async def _read(self, reader: asyncio.StreamReader) -> tuple[int, dict[str, Any]]:
        head = await reader.readuntil(b'\r\n\r\n')
        first, *lines = head[:-4].split(b'\r\n')
        method, path, _version = first.split(b' ')
        headers: dict[bytes, bytes] = {}
        for line in lines:
            name, value = line.split(b':', 1)
            name = name.strip().lower()
            if name in headers:
                return 400, {}
            headers[name] = value.strip()
        if b'origin' in headers or b'transfer-encoding' in headers:
            return 403, {}
        if method == b'GET' and path == b'/healthz':
            return 200, {}
        if method != b'POST' or path != _ENDPOINT.encode():
            return 404, {}
        if not hmac.compare_digest(headers.get(b'authorization', b''), self._secret):
            return 401, {}
        size = int(headers.get(b'content-length', b'0'))
        if not 0 < size <= self.cfg.max_body_bytes:
            return 413, {}
        if headers.get(b'content-type', b'').split(b';')[0].strip().lower() != b'application/json':
            return 415, {}
        payload = json.loads((await reader.readexactly(size)).decode())
        if not isinstance(payload, dict):
            return 400, {}
        return 0, payload

    async def _request(self, reader: asyncio.StreamReader) -> tuple[int, dict[str, Any]]:
        try:
            async with asyncio.timeout(5):
                status, payload = await self._read(reader)
            if status:
                return status, {'ok': status == 200}
            text, category, priority, key, buttons = _content(payload)
        except (ValueError, RecursionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return 400, {'ok': False}
        now = time.monotonic()
        while self._recent and now - self._recent[0] >= 60:
            self._recent.popleft()
        if len(self._recent) >= 20:
            return 429, {'ok': False}
        self._recent.append(now)
        reason = await self._alerts.notify_result(text, category=category, priority=priority,
                                                 dedup_key=key, buttons=buttons)
        self._storage.record_audit(user_id=None, action='local_notify', permission='ACTION',
                                   outcome=reason, details={'category': category, 'priority': priority.value})
        return 200, {'ok': True, 'delivered': reason == 'sent', 'reason': reason}

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task
        self._handlers.add(task)
        try:
            try:
                if len(self._handlers) > 16:
                    status, payload = 503, {'ok': False}
                else:
                    status, payload = await self._request(reader)
            except TimeoutError:
                status, payload = 408, {'ok': False}
            except Exception as exc:
                logger.error('Local notification failed: %s', type(exc).__name__)
                status, payload = 500, {'ok': False}
            body = json.dumps(payload).encode()
            writer.write(f'HTTP/1.1 {status} {http.client.responses[status]}\r\nContent-Type: application/json\r\n'
                         f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'.encode() + body)
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            self._handlers.discard(task)
