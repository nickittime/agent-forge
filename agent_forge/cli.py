"""agent-forge run --repo R --goal G --check "pytest -q" [--runner claude|shell]"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from agent_forge.events import EventLog
from agent_forge.models import Budget
from agent_forge.orchestrator import Orchestrator
from agent_forge.report import build_report
from agent_forge.runners import ClaudeCliRunner, ShellRunner


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agent-forge")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a goal against a git repository")
    r.add_argument("--repo", type=Path, required=True)
    r.add_argument("--goal", required=True)
    r.add_argument("--check", action="append", required=True, help="verification command (repeatable)")
    r.add_argument("--runner", choices=["claude", "shell"], default="claude")
    r.add_argument("--fix-cmd", help="command the shell runner executes as the implementer")
    r.add_argument("--max-usd", type=float, default=5.0)
    r.add_argument("--run-id", default="run1")
    r.add_argument("--workers", type=int, default=1)
    r.add_argument("--env", action="append", default=[], help="KEY=VALUE for check commands")
    r.add_argument("--single", action="store_true", help="skip planning: one subtask for the whole goal")
    a = p.parse_args(argv)

    if a.runner == "shell":
        if not a.fix_cmd:
            p.error("--fix-cmd is required with --runner shell")
        runner = ShellRunner(a.fix_cmd)
    else:
        runner = ClaudeCliRunner()
    log = EventLog(a.repo / ".forge" / f"{a.run_id}.jsonl", echo=True)
    env = dict(kv.split("=", 1) for kv in a.env)
    orch = Orchestrator(a.repo, runner, a.check, a.run_id, Budget(a.max_usd), log, a.workers,
                        check_env=env, single_task=a.single)
    result = orch.run(a.goal)
    report = build_report(log.events)
    (a.repo / ".forge" / f"{a.run_id}.md").write_text(report, encoding="utf-8")
    print(report)
    print(f"integration branch: {result.branch}")
    return 0 if result.success else 1


if __name__ == "__main__":
    sys.exit(main())
