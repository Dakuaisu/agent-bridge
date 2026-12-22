"""The engine-facing interface every backend implements (docs/DESIGN.md 4.1)."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

from agent_bridge.config import RoleConfig
from agent_bridge.protocol import SENTINEL, normalize
from agent_bridge.waits import is_wait_line

READ_ONLY_ENFORCED = "enforced: --tools Read,Grep,Glob"
READ_ONLY_BY_INSTRUCTION = "read-only by instruction only"

SHELL_TOOLS = {"bash", "shell", "interactive_bash"}
FILE_WRITE_TOOLS = {"write", "edit", "multiedit", "patch", "apply_patch", "notebookedit", "lsp_rename"}
MUTATING_TOOLS = SHELL_TOOLS | FILE_WRITE_TOOLS | {"task"}
OPENCODE_READ_TOOLS = {
    "read", "grep", "glob", "list", "webfetch", "websearch", "lsp_diagnostics", "lsp_goto_definition",
    "lsp_find_references", "lsp_symbols", "lsp_prepare_rename",
}
_PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+)$", re.MULTILINE)


class BackendError(Exception):
    retryable = True

    def __init__(self, message: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.cost_usd: float | None = None
        self.usage: dict[str, int] = {}
        self.tool_calls: list[ToolCall] = []


class RateLimited(BackendError):
    def __init__(self, message: str = "", reset_at: datetime | None = None) -> None:
        super().__init__(message)
        self.reset_at = reset_at


class SessionLimit(BackendError):
    def __init__(self, message: str = "", reset_at: datetime | None = None) -> None:
        super().__init__(message)
        self.reset_at = reset_at


class AuthFailed(BackendError):
    retryable = False


class BillingFailed(BackendError):
    """The account cannot pay for the turn (no credit); retrying cannot help."""

    retryable = False


class Timeout(BackendError):
    def __init__(self, message: str = "", partial: str = "") -> None:
        super().__init__(message)
        self.partial = partial


class QuestionAsked(BackendError):
    def __init__(self, questions: list[str]) -> None:
        super().__init__(f"the agent called an interactive question tool: {questions}")
        self.questions = questions


class Cancelled(BackendError):
    """The turn was aborted because the owner asked for `stop --now`."""


class Unsupported(BackendError):
    retryable = False


class TransientError(BackendError):
    pass


class SessionMissing(BackendError):
    """The backend explicitly says the session being resumed does not exist."""


class MessageTooLarge(BackendError):
    retryable = False


_MISSING_SESSION = re.compile(
    r"no conversation found with session ID\b|\b(?:unknown|no such) session\b|"
    r"\bsession (?:[\w-]+ )?(?:not found|does not exist)\b", re.IGNORECASE
)


def session_missing(text: str) -> bool:
    return bool(_MISSING_SESSION.search(text))


@dataclass(frozen=True)
class Capabilities:
    read_only: str
    question_guard: str
    live_attach: str | None = None
    write_guard: str = ""


@dataclass(frozen=True)
class Health:
    ok: bool
    detail: str
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolCall:
    name: str
    summary: str = ""
    ok: bool = True
    command: str | None = field(default=None, repr=False)
    paths: tuple[str, ...] = field(default=(), repr=False)

    @classmethod
    def from_input(cls, name: str, summary: str, data: dict[str, Any], *, ok: bool = True) -> ToolCall:
        tool = name.lower()
        command = next((data[k] for k in ("command", "tmux_command") if isinstance(data.get(k), str)), None)
        paths = [data[k] for k in ("filePath", "path", "file_path", "notebook_path") if isinstance(data.get(k), str)]
        if tool in {"patch", "apply_patch"}:
            for key in ("patchText", "patch", "diff", "text"):
                if isinstance(data.get(key), str):
                    paths.extend(m[1].rstrip("\r") for m in _PATCH_FILE.finditer(data[key]))
        return cls(name, summary, ok, command, tuple(dict.fromkeys(paths)))

    @property
    def mutating(self) -> bool:
        return self.name.lower() in MUTATING_TOOLS


@dataclass(frozen=True)
class Event:
    kind: str  # text | tool | step | status | error
    text: str = ""
    tool: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Reply:
    text: str
    session_id: str
    served_models: set[str] = field(default_factory=set)
    tool_calls: list[ToolCall] = field(default_factory=list)
    context_tokens: int | None = None
    duration_s: float = 0.0
    raw_path: Path | None = None
    steps: list[str] = field(default_factory=list)
    cost_usd: float | None = None
    usage: dict[str, int] = field(default_factory=dict)


def select_text(reply: Reply, markers: tuple[str, ...]) -> str:
    """Select the last form step (DESIGN 5.5), preserving split supervisor headers."""
    if not reply.steps:
        return reply.text
    if "REPLY:" in markers:
        return _select_supervisor_text(reply)
    chosen = next((i for i in range(len(reply.steps) - 1, -1, -1) if any(m in reply.steps[i] for m in markers)), None)
    return reply.text if chosen is None else reply.steps[chosen]


def _supervisor_header_field(line: str) -> str:
    for label in ("VERDICT:", "SCOPE:", "PHASE COMPLETE:", "ESCALATE:"):
        if line.startswith(label):
            return label
    if line.startswith(("REPLAN:", "REPLAN(", "REPLAN ")):
        return "REPLAN"
    if line == "NO WAIT" or is_wait_line(line):
        return "WAIT"
    return "ROTATE BUILDER" if line == "ROTATE BUILDER" else ""


def _select_supervisor_text(reply: Reply) -> str:
    headings: dict[str, list[str]] = {}
    current = ""
    selected: str | None = None
    for step in reply.steps:
        lines = step.splitlines()
        normalized = [normalize(line) for line in lines]
        body_at = next((i for i, line in enumerate(normalized) if line.startswith("REPLY:")), None)
        if body_at is not None or (selected is None and SENTINEL in normalized):
            present = {_supervisor_header_field(line) for line in normalized[:body_at]}
            carried = ["\n".join(block) for field, block in headings.items() if field not in present]
            selected = "\n\n".join([*carried, step])
            headings.clear()
        if selected is not None:
            # Without a new REPLY marker, later steps may still be part of this form's body.
            continue
        for raw, line in zip(lines, normalized):
            field = _supervisor_header_field(line)
            if field:
                headings[field] = [raw]
                current = field if line == "SCOPE:" or field == "REPLAN" else ""
            elif current and line:
                headings[current].append(raw)
            else:
                current = ""
    return reply.text if selected is None else selected


class CancelToken(Protocol):
    def is_set(self) -> bool: ...


class NeverCancel:
    def is_set(self) -> bool:
        return False


class Backend(ABC):
    engine = "?"

    def __init__(self, role_cfg: RoleConfig, *, repo: Path, project: str) -> None:
        self.cfg = role_cfg
        self.role = role_cfg.role
        self.repo = repo
        self.project = project
        self._session_id: str | None = None
        self._title = f"{project} {self.role}"
        self.system_prompt: str | None = None
        self.on_process: Callable[[Any], None] | None = None
        self.quiet_after = 1800.0

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def start_session(self, title: str) -> None:
        self._session_id = None
        self._title = title

    def resume(self, session_id: str) -> None:
        self._session_id = session_id

    def describe(self) -> str:
        return f"{self.engine} {self.cfg.engine_model()}"

    @property
    def workdir(self) -> Path:
        """Where the agent CLI runs; it decides where the engine files the session."""
        return self.repo

    @abstractmethod
    def version_check(self) -> str: ...

    @abstractmethod
    def health_check(self) -> Health: ...

    @abstractmethod
    def capabilities(self) -> Capabilities: ...

    @abstractmethod
    def send(
        self,
        message: str,
        *,
        timeout: float,
        on_event: Callable[[Event], None],
        cancel: CancelToken,
        on_session: Callable[[str], None],
        raw_path: Path | None = None,
    ) -> Reply: ...

    def _quiet(self, on_event: Callable[[Event], None], seconds: float) -> None:
        on_event(Event("status", f"no output for {int(seconds // 60)} minutes; still running", data={"quiet_s": int(seconds)}))

    def abort(self) -> None:
        """Stop the in-flight turn for real (server-side where there is a server)."""

    def session_directory(self, session_id: str) -> str | None:
        """Where this session belongs, for the repo binding check; None if unknown."""
        return None
