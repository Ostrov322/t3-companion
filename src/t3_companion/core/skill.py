"""Skill contract and central SkillRegistry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from t3_companion.core.i18n import Lang, resolve_lang, tr
from t3_companion.core.types import CommandSpec, HealthStatus, OutgoingMessage, ToolSpec

if TYPE_CHECKING:
    from t3_companion.config import CompanionConfig
    from t3_companion.core.event_bus import EventBus
    from t3_companion.core.notifications import NotificationManager
    from t3_companion.core.permissions import PermissionManager
    from t3_companion.core.scheduler import Scheduler
    from t3_companion.core.storage import SQLiteStorage


# Includes callbacks and AI tools that invoke skills without a CommandRequest.
request_channel: ContextVar[str] = ContextVar("request_channel", default="telegram")


@dataclass(slots=True)
class SkillRuntime:
    """Shared core services injected into skills during setup."""

    config: CompanionConfig
    storage: SQLiteStorage
    permissions: PermissionManager
    event_bus: EventBus
    scheduler: Scheduler
    notifications: NotificationManager
    registry: SkillRegistry


@dataclass(slots=True)
class CommandRequest:
    """Parsed user command passed to a skill."""

    command: str
    args_text: str
    args: list[str]
    chat_id: int
    user_id: int
    username: str
    message_id: int


@dataclass(slots=True)
class CallbackRequest:
    """Parsed inline button callback routed to a skill."""

    skill_name: str
    action: str
    payload: str
    chat_id: int
    user_id: int
    message_id: int
    callback_id: str


class BaseSkill(ABC):
    """Base contract implemented by every T3 Companion skill."""

    name: str = ""
    description: str = ""
    version: str = "0.1.0"

    def __init__(self) -> None:
        self.runtime: SkillRuntime | None = None

    @property
    def lang(self) -> Lang:
        if self.runtime is None:
            return "en"
        return resolve_lang(self.runtime.storage, self.runtime.config)

    def t(self, *, en: str, ru: str) -> str:
        return tr(self.lang, en=en, ru=ru)

    @property
    def commands(self) -> list[CommandSpec]:
        return []

    @property
    def tools(self) -> list[ToolSpec]:
        return []

    async def setup(self, runtime: SkillRuntime) -> None:
        """Called once on daemon startup to register scheduled jobs and event handlers."""
        self.runtime = runtime

    async def shutdown(self) -> None:
        """Called during graceful daemon shutdown."""
        return None

    @abstractmethod
    async def handle_command(self, req: CommandRequest) -> OutgoingMessage:
        """Handle a command declared in `self.commands`."""

    async def handle_callback(self, req: CallbackRequest) -> OutgoingMessage | None:
        """Handle a skill-scoped callback (`<skill>:<action>:<payload>`)."""
        return None

    async def invoke_tool(
        self, tool_name: str, arguments: dict[str, Any], *, chat_id: int, user_id: int
    ) -> OutgoingMessage:
        """Handle a structured tool call routed from AIRouter."""
        raise NotImplementedError(f"Tool '{tool_name}' is not implemented by skill '{self.name}'")

    async def health_check(self) -> HealthStatus:
        return HealthStatus(name=self.name, ok=True, detail="ok")


class SkillRegistry:
    """Manages registered skills, command dispatch table, and allowlisted AI tools."""

    def __init__(self) -> None:
        self._skills: dict[str, BaseSkill] = {}
        self._commands: dict[str, tuple[BaseSkill, CommandSpec]] = {}
        self._tools: dict[str, tuple[BaseSkill, ToolSpec]] = {}

    def register(self, skill: BaseSkill) -> None:
        if not skill.name:
            raise ValueError("Skill must define a non-empty 'name'")
        if skill.name in self._skills:
            raise ValueError(f"Duplicate skill name: {skill.name}")
        self._skills[skill.name] = skill
        for cmd in skill.commands:
            if cmd.name in self._commands:
                raise ValueError(f"Duplicate command '/{cmd.name}'")
            self._commands[cmd.name] = (skill, cmd)
        for tool in skill.tools:
            if tool.name in self._tools:
                raise ValueError(f"Duplicate tool '{tool.name}'")
            self._tools[tool.name] = (skill, tool)

    def get_skill(self, name: str) -> BaseSkill | None:
        return self._skills.get(name)

    def all_skills(self) -> list[BaseSkill]:
        return list(self._skills.values())

    def resolve_command(self, name: str) -> tuple[BaseSkill, CommandSpec] | None:
        return self._commands.get(name.lower().lstrip("/"))

    def all_commands(self) -> list[CommandSpec]:
        return [spec for _, spec in self._commands.values()]

    def resolve_tool(self, name: str) -> tuple[BaseSkill, ToolSpec] | None:
        return self._tools.get(name)

    def all_tools(self) -> list[ToolSpec]:
        return [spec for _, spec in self._tools.values()]

    async def setup_all(self, runtime: SkillRuntime) -> None:
        for skill in self._skills.values():
            await skill.setup(runtime)

    async def shutdown_all(self) -> None:
        for skill in reversed(list(self._skills.values())):
            await skill.shutdown()

    async def health_all(self) -> list[HealthStatus]:
        statuses: list[HealthStatus] = []
        for skill in self._skills.values():
            statuses.append(await skill.health_check())
        return statuses
