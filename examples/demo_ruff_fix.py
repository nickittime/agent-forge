"""Deterministic end-to-end demo: fix the fixable ruff errors in a real project.

The implementer is `ruff --fix` (no LLM), but everything else is the real orchestrator:
git worktrees, scope guard, independent checks, merge, integration check, event log, report.

Usage: python examples/demo_ruff_fix.py /path/to/git/repo
"""
import sys
from pathlib import Path

from agent_forge.events import EventLog
from agent_forge.models import Budget
from agent_forge.orchestrator import Orchestrator
from agent_forge.report import build_report
from agent_forge.runners import ShellRunner

SELECT = "F401,I001"  # the auto-fixable rules
FILES = ["src/evaluation/eval_harness.py", "src/evaluation/repro_check.py",
         "src/rag/verifier.py", "tests/conftest.py"]  # tests/ is protected: it must be listed

repo = Path(sys.argv[1])
plan = {"subtasks": [{"id": "s1", "goal": "fix import lint", "files": FILES}]}
runner = ShellRunner(f"ruff check --fix --select {SELECT} .", plan)
checks = [f"ruff check --select {SELECT} .", f"{sys.executable} -m pytest -q"]
log = EventLog(repo / ".forge" / "demo.jsonl")
result = Orchestrator(repo, runner, checks, "demo", Budget(1.0), log).run("fix import lint errors")
print(build_report(log.events))
print("integration branch:", result.branch)
sys.exit(0 if result.success else 1)
