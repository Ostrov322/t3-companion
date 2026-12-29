"""Official read-only Gmail REST API + OAuth 2.0 integration and sensitive data scrubber."""

from __future__ import annotations

import asyncio
import base64
import email.header
import email.utils
import html
import json
import os
import re
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Protocol

from t3_companion.config import GmailConfig
from t3_companion.logging_setup import GLOBAL_REDACTOR

GMAIL_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GMAIL_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"

# Patterns for automatic scrubbing of OTP codes, tokens, and sensitive credentials from email previews.
_OTP_PATTERN = re.compile(
    r"(?i)((?:code|код|otp|pin|verification|подтверждения|пароль|passcode|token)[^0-9A-Za-z]{0,20})([0-9]{4,8})\b"
)
_HEX_SECRET_PATTERN = re.compile(r"\b[A-Fa-f0-9]{32,64}\b")
_CARD_PATTERN = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "head"}:
            self._skip_depth += 1
        elif tag in {"p", "br", "div", "li", "tr"} and self._skip_depth == 0:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self._parts))
        lines = [line.strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def html_to_plain_text(html_body: str) -> str:
    """Safely convert HTML email body to readable plain text without executing scripts."""
    parser = _HTMLTextExtractor()
    parser.feed(html_body)
    parser.close()
    return parser.get_text()


def decode_mime_header(value: str) -> str:
    """Decode RFC 2047 MIME encoded-word headers across arbitrary charsets."""
    if not value:
        return ""
    decoded_parts: list[str] = []
    for chunk, charset in email.header.decode_header(value):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                decoded_parts.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                decoded_parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            decoded_parts.append(chunk)
    return "".join(decoded_parts).strip()


def scrub_sensitive_text(text: str) -> str:
    """Remove OTP verification codes, tokens, and card-like sequences before Telegram output."""
    if not text:
        return ""
    scrubbed = GLOBAL_REDACTOR.redact(text)
    scrubbed = _OTP_PATTERN.sub(r"\1[КОД СКРЫТ]", scrubbed)
    scrubbed = _HEX_SECRET_PATTERN.sub("[ТОКЕН СКРЫТ]", scrubbed)
    scrubbed = _CARD_PATTERN.sub("[РЕКВИЗИТЫ СКРЫТЫ]", scrubbed)
    return scrubbed


@dataclass(slots=True, frozen=True)
class GmailMessage:
    """Normalized read-only email representation."""

    message_id: str
    thread_id: str
    sender_name: str
    sender_email: str
    subject: str
    snippet: str
    body_text: str
    received_at: float
    labels: list[str] = field(default_factory=list)
    list_unsubscribe: bool = False

    @property
    def gmail_web_url(self) -> str:
        return f"https://mail.google.com/mail/u/0/#inbox/{self.thread_id}"


class GmailClientProtocol(Protocol):
    """Read-only Gmail client protocol."""

    def is_configured(self) -> bool: ...

    async def list_unread_messages(
        self, *, max_results: int = 20, query: str = "is:unread"
    ) -> list[GmailMessage]: ...

    async def list_recent_messages(
        self, *, after_epoch: int | None = None, max_results: int = 30
    ) -> list[GmailMessage]: ...


def _decode_base64url(data: str, charset: str = "utf-8") -> str:
    padded = data + "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _extract_body_from_payload(payload: dict[str, Any]) -> str:
    mime_type = str(payload.get("mimeType", "")).lower()
    headers = {
        str(h.get("name", "")).lower(): str(h.get("value", ""))
        for h in (payload.get("headers") or [])
    }
    charset = "utf-8"
    ct = headers.get("content-type", "")
    m = re.search(r"charset=[\"']?([A-Za-z0-9._-]+)", ct, flags=re.IGNORECASE)
    if m:
        charset = m.group(1)

    body_data = (payload.get("body") or {}).get("data")
    if isinstance(body_data, str) and body_data:
        decoded = _decode_base64url(body_data, charset)
        if mime_type == "text/html":
            return html_to_plain_text(decoded)
        return decoded

    parts = payload.get("parts") or []
    plain_candidates: list[str] = []
    html_candidates: list[str] = []
    for part in parts:
        pmime = str(part.get("mimeType", "")).lower()
        extracted = _extract_body_from_payload(part)
        if not extracted:
            continue
        if pmime == "text/plain":
            plain_candidates.append(extracted)
        elif pmime == "text/html":
            html_candidates.append(extracted)
        else:
            plain_candidates.append(extracted)
    if plain_candidates:
        return "\n".join(plain_candidates).strip()
    if html_candidates:
        return "\n".join(html_candidates).strip()
    return ""


def parse_gmail_api_message(raw: dict[str, Any]) -> GmailMessage:
    """Parse a Gmail API `messages.get(format=full)` JSON payload into GmailMessage."""
    payload = raw.get("payload") or {}
    headers = {
        str(h.get("name", "")).lower(): decode_mime_header(str(h.get("value", "")))
        for h in (payload.get("headers") or [])
    }
    from_raw = headers.get("from", "")
    sender_name, sender_email = email.utils.parseaddr(from_raw)
    sender_email = sender_email.lower().strip()
    sender_name = sender_name.strip() or sender_email or "Unknown"

    subject = headers.get("subject", "(без темы)").strip() or "(без темы)"
    internal_ms = raw.get("internalDate")
    received_at = float(internal_ms) / 1000.0 if internal_ms and str(internal_ms).isdigit() else time.time()
    snippet = html.unescape(str(raw.get("snippet", ""))).strip()
    body_text = _extract_body_from_payload(payload) or snippet
    labels = [str(lb) for lb in (raw.get("labelIds") or [])]
    has_unsub = "list-unsubscribe" in headers

    return GmailMessage(
        message_id=str(raw.get("id", "")),
        thread_id=str(raw.get("threadId", raw.get("id", ""))),
        sender_name=sender_name,
        sender_email=sender_email,
        subject=subject,
        snippet=snippet,
        body_text=body_text[:4000],
        received_at=received_at,
        labels=labels,
        list_unsubscribe=has_unsub,
    )


class OfficialGmailClient:
    """Official read-only Gmail REST API client using OAuth 2.0 refresh tokens."""

    def __init__(self, config: GmailConfig) -> None:
        self._config = config
        self._token_path = Path(config.token_file).expanduser()
        self._ssl_ctx = ssl.create_default_context()
        self._token_lock = threading.Lock()
        self._access_token: str = ""
        self._expires_at: float = 0.0

    def is_configured(self) -> bool:
        return (
            self._config.enabled
            and bool(self._config.get_client_id())
            and bool(self._config.get_client_secret())
            and self._token_path.is_file()
        )

    def build_authorization_url(self, redirect_uri: str = "http://127.0.0.1:8085/callback") -> str:
        """Build the Google OAuth 2.0 consent URL strictly requesting read-only scopes."""
        params = {
            "client_id": self._config.get_client_id(),
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(self._config.scopes),
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{GMAIL_AUTH_URL}?{urllib.parse.urlencode(params)}"

    def exchange_code_and_save(
        self, code: str, redirect_uri: str = "http://127.0.0.1:8085/callback"
    ) -> Path:
        """Exchange an OAuth authorization code for tokens and persist with 0600 permissions."""
        data = urllib.parse.urlencode(
            {
                "code": code.strip(),
                "client_id": self._config.get_client_id(),
                "client_secret": self._config.get_client_secret(),
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            GMAIL_TOKEN_URL,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20, context=self._ssl_ctx) as resp:
                token_data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError:
            raise RuntimeError("Gmail OAuth request failed") from None
        token_data["expires_at"] = time.time() + float(token_data.get("expires_in", 3500)) - 60
        for key in ("access_token", "refresh_token"):
            if key in token_data:
                GLOBAL_REDACTOR.register(str(token_data[key]))
        self._save_token_file(token_data)
        return self._token_path

    def _save_token_file(self, data: dict[str, Any]) -> None:
        self._token_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._token_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._token_path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def _ensure_access_token_sync(self) -> str:
        with self._token_lock:
            return self._refresh_if_needed()

    def _refresh_if_needed(self) -> str:
        if self._access_token and time.time() < self._expires_at:
            return self._access_token
        if not self._token_path.is_file():
            raise RuntimeError("Gmail OAuth token file is missing. Run 't3-companion gmail-auth'.")
        stored = json.loads(self._token_path.read_text(encoding="utf-8"))
        for key in ("access_token", "refresh_token"):
            if key in stored:
                GLOBAL_REDACTOR.register(str(stored[key]))
        if stored.get("access_token") and float(stored.get("expires_at", 0)) > time.time():
            self._access_token = str(stored["access_token"])
            self._expires_at = float(stored["expires_at"])
            return self._access_token

        refresh_token = str(stored.get("refresh_token", ""))
        if not refresh_token:
            raise RuntimeError("Gmail OAuth token file lacks refresh_token.")

        data = urllib.parse.urlencode(
            {
                "client_id": self._config.get_client_id(),
                "client_secret": self._config.get_client_secret(),
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            GMAIL_TOKEN_URL,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20, context=self._ssl_ctx) as resp:
                refreshed = json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError:
            raise RuntimeError("Gmail OAuth request failed") from None
        self._access_token = str(refreshed["access_token"])
        GLOBAL_REDACTOR.register(self._access_token)
        self._expires_at = time.time() + float(refreshed.get("expires_in", 3500)) - 60
        stored["access_token"] = self._access_token
        stored["expires_at"] = self._expires_at
        self._save_token_file(stored)
        return self._access_token

    def _api_get_sync(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        token = self._ensure_access_token_sync()
        url = f"{GMAIL_API_BASE}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=20, context=self._ssl_ctx) as resp:
                return dict(json.loads(resp.read().decode("utf-8")))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                GLOBAL_REDACTOR.redact(f"Gmail API HTTP {exc.code}: {exc.reason}")
            ) from None
        except urllib.error.URLError:
            raise RuntimeError("Network request failed") from None

    def _fetch_messages_sync(self, query: str, max_results: int) -> list[GmailMessage]:
        listing = self._api_get_sync(
            "messages",
            {"q": query, "maxResults": str(max(1, min(50, max_results)))},
        )
        ids = [str(m["id"]) for m in (listing.get("messages") or []) if "id" in m]
        messages: list[GmailMessage] = []
        for msg_id in ids:
            detail = self._api_get_sync(f"messages/{msg_id}", {"format": "full"})
            messages.append(parse_gmail_api_message(detail))
        return messages

    async def list_unread_messages(
        self, *, max_results: int = 20, query: str = "is:unread -in:spam -in:trash"
    ) -> list[GmailMessage]:
        return await asyncio.to_thread(self._fetch_messages_sync, query, max_results)

    async def list_recent_messages(
        self, *, after_epoch: int | None = None, max_results: int = 30
    ) -> list[GmailMessage]:
        query = "-in:spam -in:trash"
        if after_epoch and after_epoch > 0:
            query = f"after:{after_epoch} {query}"
        return await asyncio.to_thread(self._fetch_messages_sync, query, max_results)
