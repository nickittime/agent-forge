"""Retry and escalation ladder. Pure functions, easy to test."""
from __future__ import annotations

from dataclasses import dataclass

from agent_forge.models import Failure


@dataclass(frozen=True)
class Action:
    kind: str            # "retry" | "escalate" | "replan" | "abandon"
    role: str            # role name for the next implementer call ("" for replan/abandon)
    fresh_worktree: bool


def next_action(history: list[Failure], replans_used: int, max_replans: int = 1) -> Action:
    """Decide what to do after the latest failure in `history`.

    attempt 1 failed -> retry (sonnet, keep worktree, with structured feedback)
    attempt 2 failed, or same failure twice -> escalate (opus high, fresh worktree)
    attempt 3 failed -> replan once, then abandon
    merge/integration failures always restart from the new integration tip.
    """
    n = len(history)
    last = history[-1]
    forces_fresh = last.stage in ("merge", "integration")
    repeated = n >= 2 and history[-1].signature() == history[-2].signature()
    if n == 1 and not repeated:
        return Action("retry", "implementer", forces_fresh)
    if n <= 2:
        return Action("escalate", "implementer_escalated", True)
    if replans_used < max_replans:
        return Action("replan", "", True)
    return Action("abandon", "", True)
