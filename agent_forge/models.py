"""Plain dataclasses shared by every module."""
from __future__ import annotations

import hashlib
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal


class PlanError(ValueError):
    """The plan is malformed (cycle, unknown dependency, duplicate id)."""


class BudgetExhausted(RuntimeError):
    """No money left to start another agent call."""


@dataclass(frozen=True)
class RoleSpec:
    name: str
    model: str
    effort: str
    allowed_tools: tuple[str, ...]
    permission_mode: str
    max_turns: int
    timeout_s: int
    max_usd: float
    read_only: bool = False


@dataclass
class AgentRequest:
    role: RoleSpec
    prompt: str
    cwd: Path
    max_usd: float
    want_json: bool = False


@dataclass
class AgentResult:
    ok: bool
    text: str = ""
    data: dict | None = None
    cost_usd: float = 0.0
    turns: int = 0
    session_id: str | None = None
    models_used: tuple[str, ...] = ()
    error: Literal["timeout", "malformed_json", "cli_error", "infra"] | None = None


@dataclass(frozen=True)
class Subtask:
    id: str
    goal: str
    files: tuple[str, ...] = ()
    deps: tuple[str, ...] = ()


@dataclass
class Plan:
    subtasks: list[Subtask]

    def layers(self) -> list[list[Subtask]]:
        """Kahn's algorithm. Subtasks in one layer are independent and may run in parallel."""
        ids = [s.id for s in self.subtasks]
        if len(set(ids)) != len(ids):
            raise PlanError("duplicate subtask ids")
        for s in self.subtasks:
            for d in s.deps:
                if d not in ids:
                    raise PlanError(f"{s.id} depends on unknown subtask {d}")
        done: set[str] = set()
        remaining = list(self.subtasks)
        out: list[list[Subtask]] = []
        while remaining:
            layer = [s for s in remaining if all(d in done for d in s.deps)]
            if not layer:
                raise PlanError("dependency cycle")
            out.append(layer)
            done.update(s.id for s in layer)
            remaining = [s for s in remaining if s.id not in done]
        return out


@dataclass
class CheckResult:
    cmd: str
    returncode: int
    tail: str
    seconds: float

    @property
    def passed(self) -> bool:
        return self.returncode == 0


@dataclass
class Failure:
    stage: Literal["agent", "checks", "scope", "review", "merge", "integration"]
    summary: str
    detail: str = ""

    def signature(self) -> str:
        lines = [re.sub(r"\d+", "N", ln.strip()) for ln in self.detail.splitlines() if ln.strip()]
        return hashlib.sha1((self.stage + "|".join(lines[:5])).encode()).hexdigest()[:12]

    def to_feedback(self) -> str:
        return (f"Your previous attempt FAILED at stage '{self.stage}': {self.summary}\n"
                f"Details (last lines):\n{self.detail[-2500:]}\n"
                "Fix the root cause. Do not suppress warnings, edit tests, or change lint config.")


@dataclass
class Verdict:
    checks: list[CheckResult] = field(default_factory=list)
    scope_violations: list[str] = field(default_factory=list)
    review_ok: bool = True
    review_notes: str = ""

    @property
    def passed(self) -> bool:
        return (all(c.passed for c in self.checks) and not self.scope_violations
                and self.review_ok)


class Budget:
    """Thread-safe spend tracker. reserve() before a call, settle() after."""

    MIN_GRANT = 0.15

    def __init__(self, limit_usd: float):
        self.limit = limit_usd
        self.spent = 0.0
        self._reserved = 0.0
        self._lock = threading.Lock()

    def reserve(self, usd: float) -> float:
        with self._lock:
            available = self.limit - self.spent - self._reserved
            grant = min(usd, available)
            # a CLI call carries ~$0.12 of fixed context cost, and the CLI rejects a cap of 0.00
            if grant < self.MIN_GRANT:
                raise BudgetExhausted(f"budget {self.limit:.2f} USD exhausted")
            self._reserved += grant
            return grant

    def settle(self, reserved: float, actual: float | None) -> None:
        with self._lock:
            self._reserved -= reserved
            # unknown cost: charge the whole reservation (pessimistic)
            self.spent += reserved if actual is None else min(actual, reserved)
