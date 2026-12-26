"""Permission enforcement and single-use time-limited confirmation tokens."""

from __future__ import annotations

import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from t3_companion.core.i18n import Lang, tr
from t3_companion.core.storage import SQLiteStorage
from t3_companion.core.types import OutgoingMessage, PermissionLevel

ConfirmCallback = Callable[[], Awaitable[OutgoingMessage]]

# Explicitly blocked action classes that may never be executed.
HARD_DENIED_ACTIONS: frozenset[str] = frozenset(
    {
        "shell_exec",
        "run_shell",
        "exec_command",
        "read_secrets",
        "delete_workspace_files",
        "gmail_send",
        "gmail_delete",
        "gmail_modify",
        "modify_system_service",
    }
)


@dataclass(slots=True)
class PendingConfirmation:
    token: str
    user_id: int
    chat_id: int
    action: str
    description: str
    expires_at: float
    callback: ConfirmCallback


class PermissionErrorDenied(PermissionError):
    """Raised when an operation is explicitly denied by policy."""


class PermissionManager:
    """Enforces READ / ACTION / CONFIRM / DENY policy and manages single-use confirmations."""

    def __init__(
        self,
        storage: SQLiteStorage,
        *,
        confirmation_ttl_seconds: int = 120,
    ) -> None:
        self._storage = storage
        self._ttl = confirmation_ttl_seconds
        self._pending: dict[str, PendingConfirmation] = {}

    def check(
        self,
        *,
        user_id: int,
        action: str,
        level: PermissionLevel,
        details: dict[str, Any] | None = None,
    ) -> PermissionLevel:
        """Evaluate permission level and write an audit log entry for DENY decisions."""
        if action in HARD_DENIED_ACTIONS or level == PermissionLevel.DENY:
            self._storage.record_audit(
                user_id=user_id,
                action=action,
                permission=PermissionLevel.DENY.value,
                outcome="denied",
                details=details,
            )
            raise PermissionErrorDenied(f"Action '{action}' is prohibited by security policy.")
        return level

    def create_confirmation(
        self,
        *,
        user_id: int,
        chat_id: int,
        action: str,
        description: str,
        callback: ConfirmCallback,
    ) -> PendingConfirmation:
        """Issue a single-use cryptographic confirmation token with bounded TTL."""
        self.prune_expired()
        token = secrets.token_urlsafe(12)
        pending = PendingConfirmation(
            token=token,
            user_id=user_id,
            chat_id=chat_id,
            action=action,
            description=description,
            expires_at=time.monotonic() + self._ttl,
            callback=callback,
        )
        self._pending[token] = pending
        self._storage.record_audit(
            user_id=user_id,
            action=action,
            permission=PermissionLevel.CONFIRM.value,
            outcome="confirmation_requested",
            details={"description": description},
        )
        return pending

    async def consume_confirmation(
        self,
        *,
        token: str,
        user_id: int,
        chat_id: int,
        approved: bool,
        lang: Lang = "ru",
    ) -> OutgoingMessage:
        """Validate, consume (single-use), and optionally execute a pending confirmation."""
        self.prune_expired()
        pending = self._pending.pop(token, None)
        if pending is None:
            return OutgoingMessage(
                text=tr(
                    lang,
                    en="⏳ Confirmation request has expired or was already used.",
                    ru="⏳ Запрос на подтверждение истёк или уже был использован.",
                )
            )
        if pending.user_id != user_id or pending.chat_id != chat_id:
            self._storage.record_audit(
                user_id=user_id,
                action=pending.action,
                permission=PermissionLevel.CONFIRM.value,
                outcome="tamper_rejected",
                details={"expected_user": pending.user_id},
            )
            return OutgoingMessage(
                text=tr(
                    lang,
                    en="⛔ Confirmation ownership check failed.",
                    ru="⛔ Ошибка проверки владельца подтверждения.",
                )
            )

        if time.monotonic() > pending.expires_at:
            self._storage.record_audit(
                user_id=user_id,
                action=pending.action,
                permission=PermissionLevel.CONFIRM.value,
                outcome="expired",
            )
            return OutgoingMessage(
                text=tr(
                    lang,
                    en="⏳ Confirmation request has expired.",
                    ru="⏳ Срок действия подтверждения истёк.",
                )
            )

        if not approved:
            self._storage.record_audit(
                user_id=user_id,
                action=pending.action,
                permission=PermissionLevel.CONFIRM.value,
                outcome="cancelled",
            )
            return OutgoingMessage(
                text=tr(
                    lang,
                    en=f"❌ Action cancelled: {pending.description}",
                    ru=f"❌ Действие отменено: {pending.description}",
                )
            )

        self._storage.record_audit(
            user_id=user_id,
            action=pending.action,
            permission=PermissionLevel.CONFIRM.value,
            outcome="approved",
        )
        return await pending.callback()

    def cancel_all_for_user(self, user_id: int) -> int:
        """Cancel all pending confirmations belonging to user_id."""
        to_remove = [tok for tok, p in self._pending.items() if p.user_id == user_id]
        for tok in to_remove:
            self._pending.pop(tok, None)
        return len(to_remove)

    def prune_expired(self) -> int:
        now = time.monotonic()
        expired = [tok for tok, p in self._pending.items() if now > p.expires_at]
        for tok in expired:
            self._pending.pop(tok, None)
        return len(expired)

    @property
    def pending_count(self) -> int:
        self.prune_expired()
        return len(self._pending)
