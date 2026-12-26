# Writing New Skills — Developer Guide

`T3 Companion` is designed so adding a new capability (GitHub watcher, YouTube summarizer, calendar, voice transcription, etc.) never requires modifying core engine code.

---

## 1. Skill Contract

Subclass `BaseSkill` from `t3_companion.core.skill`:

```python
from __future__ import annotations

from typing import Any

from t3_companion.core.skill import BaseSkill, CallbackRequest, CommandRequest, SkillRuntime
from t3_companion.core.types import (
    CommandSpec,
    HealthStatus,
    OutgoingMessage,
    PermissionLevel,
    ToolSpec,
)


class ExampleSkill(BaseSkill):
    name = "example"
    description = "Short description of what this skill does"

    @property
    def commands(self) -> list[CommandSpec]:
        return [
            CommandSpec(
                name="ping",
                description="Respond with pong",
                permission=PermissionLevel.READ,
            )
        ]

    @property
    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="example_ping",
                description="Check example skill responsiveness",
                permission=PermissionLevel.READ,
            )
        ]

    async def setup(self, runtime: SkillRuntime) -> None:
        await super().setup(runtime)
        # Optional: register scheduled jobs or EventBus subscribers here

    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        return OutgoingMessage(text="🏓 pong")

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        # Callbacks use the format: "<skill_name>:<action>:<payload>"
        return None

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        return OutgoingMessage(text="🏓 pong")

    async def health_check(self) -> HealthStatus:
        return HealthStatus(name=self.name, ok=True, detail="ready")
```

---

## 2. Registration

Register the skill in `build_default_registry()` inside `src/t3_companion/core/engine.py` (or pass a custom `SkillRegistry` when constructing `CompanionEngine`).

---

## 3. Security Checklist for New Skills

1. Assign the minimal `PermissionLevel` (`READ`, `ACTION`, `CONFIRM`, or `DENY`) to every `CommandSpec` and `ToolSpec`.
2. Any destructive or disruptive action **must** request confirmation via `self.runtime.permissions.create_confirmation(...)`.
3. Never execute shell strings (`shell=True`); use typed subprocess argument lists or official HTTPS APIs.
4. Never pass secrets into URLs, callback payloads, logs, or audit metadata.
5. Treat all external text (web pages, emails, webhooks, issue comments) as untrusted input; wrap with `wrap_untrusted_content(...)` if sent to `AIRouter`.
6. Add unit and negative-security tests under `tests/`.
