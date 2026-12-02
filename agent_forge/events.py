"""Thread-safe JSONL event log. Every decision the orchestrator makes is recorded."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import ClassVar


class EventLog:
    LIVE: ClassVar[dict] = {"run_start": "run started", "baseline": "baseline", "plan": "plan", "state": "state",
            "agent_call": "call", "agent_result": "result", "check": "check", "failure": "FAILURE",
            "policy": "policy", "rolled_back": "ROLLED BACK", "run_end": "run finished",
            "infra_error": "INFRA ERROR", "budget_exhausted": "BUDGET", "abort": "ABORT"}

    def __init__(self, path: Path | None, echo: bool = False):
        self.path = path
        self.echo = echo
        self.events: list[dict] = []
        self._lock = threading.Lock()
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event: str, **fields) -> None:
        rec = {"ts": round(time.time(), 3), "event": event, **fields}
        with self._lock:
            self.events.append(rec)
            if self.echo and event in self.LIVE:
                keep = {k: v for k, v in fields.items()
                        if k in ("role", "model", "subtask", "state", "ok", "error", "cost_usd",
                                 "cmd", "returncode", "stage", "summary", "action", "subtasks",
                                 "success", "spent_usd", "detail", "name")}
                print(f"[{time.strftime('%H:%M:%S')}] {self.LIVE[event]}: {keep}", flush=True)
            if self.path:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, default=str) + "\n")
