"""Verification the orchestrator performs ITSELF. Agent claims are never trusted."""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

from agent_forge.models import CheckResult

PROTECTED_PREFIXES = ("tests/", ".github/", ".claude/", "pyproject.toml", "setup.cfg", "ruff.toml")
SUPPRESSION = re.compile(r"#\s*(noqa|type:\s*ignore|pylint:\s*disable|pragma:\s*no cover)", re.IGNORECASE)


def run_check(cmd: str, cwd: Path, timeout: int = 600,
              extra_env: dict | None = None) -> CheckResult:
    start = time.time()
    env = {**os.environ, **(extra_env or {}), "PYTHONPATH": str(cwd)}  # import the worktree, not another checkout
    try:
        p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                           timeout=timeout, env=env, check=False)
        out, code = p.stdout + p.stderr, p.returncode
    except subprocess.TimeoutExpired:
        out, code = f"timed out after {timeout}s", 124
    tail = "\n".join(out.strip().splitlines()[-60:])
    return CheckResult(cmd, code, tail, round(time.time() - start, 2))


def scope_violations(changed: list[str], allowed: tuple[str, ...], diff_text: str,
                     protected: tuple[str, ...] = PROTECTED_PREFIXES) -> list[str]:
    """Protected paths may only change if the subtask lists them. New suppressions are rejected."""
    problems = []
    for f in changed:
        if f.startswith(protected) and not any(f == a or f.startswith(a) for a in allowed):
            problems.append(f"protected path changed without being listed: {f}")
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++") and SUPPRESSION.search(line):
            problems.append(f"added suppression: {line[1:].strip()[:80]}")
    return problems
