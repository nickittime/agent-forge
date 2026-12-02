"""Runners execute one agent call. Orchestration logic never knows which one is in use."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from typing import Protocol

from agent_forge.models import AgentRequest, AgentResult


class Runner(Protocol):
    def run(self, req: AgentRequest) -> AgentResult: ...


def extract_json(text: str) -> dict | None:
    """Pull a JSON object out of model text: fenced block first, then outermost braces."""
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates = [m.group(1)] if m else []
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def parse_cli_output(stdout: str, want_json: bool = False) -> AgentResult:
    """Parse `claude -p --output-format json` output. Tolerates noise before the JSON."""
    payload = None
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if payload is None:
        try:
            payload = json.loads(stdout)
        except (json.JSONDecodeError, TypeError):
            return AgentResult(False, stdout[-500:], error="malformed_json")
    if not isinstance(payload, dict):
        return AgentResult(False, str(payload)[-500:], error="malformed_json")
    text = str(payload.get("result") or "")
    if not text:  # error_max_turns / error_max_budget_usd etc. carry no result text
        text = f"[no result text] subtype={payload.get('subtype')} " \
               f"terminal_reason={payload.get('terminal_reason')} " \
               f"errors={str(payload.get('errors'))[:300]} cost={payload.get('total_cost_usd')}"
    cost = payload.get("total_cost_usd")
    res = AgentResult(ok=not payload.get("is_error", False), text=text,
                      cost_usd=float(cost) if cost is not None else 0.0,
                      turns=int(payload.get("num_turns") or 0),
                      session_id=payload.get("session_id"),
                      models_used=tuple((payload.get("modelUsage") or {}).keys()))
    if payload.get("is_error"):
        low = text.lower()
        needs_login = any(k in low for k in ("not logged in", "/login", "invalid api key",
                                             "authentication", "hit your", "usage limit",
                                             "rate limit", "resets "))
        res.error = "infra" if needs_login else "cli_error"
    elif want_json:
        res.data = extract_json(text)
        if res.data is None:
            res.ok, res.error = False, "malformed_json"
    return res


_HELP_CACHE: dict[str, str] = {}


def cli_supports(command: list[str], flag: str) -> bool:
    """Flags vary between Claude Code versions, so ask the installed CLI once."""
    key = " ".join(command)
    if key not in _HELP_CACHE:
        try:
            out = subprocess.run([*command, "--help"], capture_output=True, text=True, timeout=20, check=False)
            _HELP_CACHE[key] = out.stdout + out.stderr
        except (OSError, subprocess.TimeoutExpired):
            _HELP_CACHE[key] = ""
    return flag in _HELP_CACHE[key]


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill the process and all its children on both POSIX and Windows."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       capture_output=True, check=False)
    else:
        os.killpg(proc.pid, signal.SIGKILL)


class ClaudeCliRunner:
    """Production runner: shells out to `claude -p`, kills the whole process group on timeout."""

    def __init__(self, command: list[str] | None = None):
        self.command = command or ["claude"]
        # Windows installs often ship claude.cmd/.exe; resolve the full path once.
        found = shutil.which(self.command[0])
        if found:
            self.command[0] = found

    def build_command(self, req: AgentRequest) -> list[str]:
        r = req.role
        cmd = [*self.command, "-p", req.prompt, "--output-format", "json", "--model", r.model,
               "--permission-mode", r.permission_mode, "--allowedTools", ",".join(r.allowed_tools)]
        optional = {"--effort": r.effort, "--max-turns": str(r.max_turns),
                    "--max-budget-usd": f"{req.max_usd:.2f}"}
        for flag, value in optional.items():
            if cli_supports(self.command, flag):
                cmd += [flag, value]
        return cmd

    def run(self, req: AgentRequest) -> AgentResult:
        try:
            extra = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                     if sys.platform == "win32" else {"start_new_session": True})
            proc = subprocess.Popen(self.build_command(req), cwd=req.cwd, text=True, encoding="utf-8",
                                    errors="replace",
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, **extra)
        except OSError as exc:
            return AgentResult(False, str(exc), error="infra")
        try:
            out, err = proc.communicate(timeout=req.role.timeout_s)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            proc.communicate()
            return AgentResult(False, "timed out", error="timeout")
        if proc.returncode != 0 and not out.strip():
            low = err.lower()
            kind = "infra" if ("auth" in low or "login" in low or "not found" in low) else "cli_error"
            return AgentResult(False, err[-500:], error=kind)
        return parse_cli_output(out, req.want_json)


class FakeRunner:
    """Scripted runner for tests. `handler` may write files into req.cwd."""

    def __init__(self, handler: Callable[[AgentRequest], AgentResult]):
        self.handler = handler
        self.requests: list[AgentRequest] = []

    def run(self, req: AgentRequest) -> AgentResult:
        self.requests.append(req)
        return self.handler(req)


class ShellRunner:
    """Deterministic runner for a real end-to-end demo with no LLM.

    The implementer role runs `fix_cmd` (for example `ruff check --fix .`) in the worktree.
    """

    def __init__(self, fix_cmd: str, plan: dict | None = None):
        self.fix_cmd = fix_cmd
        self.plan = plan

    def run(self, req: AgentRequest) -> AgentResult:
        name = req.role.name
        if name == "planner":
            plan = self.plan or {"subtasks": [{"id": "s1", "goal": "run the fixer", "files": []}]}
            return AgentResult(True, json.dumps(plan), data=plan)
        if name == "retriever":
            return AgentResult(True, "(shell runner: no scan)")
        if name == "reviewer":
            data = {"approve": True, "notes": "shell runner: rule-based review only"}
            return AgentResult(True, json.dumps(data), data=data)
        subprocess.run(self.fix_cmd, check=False, shell=True, cwd=req.cwd, capture_output=True, text=True)
        return AgentResult(True, f"ran {self.fix_cmd}")
