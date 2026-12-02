import sys
import threading
import time
from pathlib import Path

from conftest import CHECK, git, ok_json, plan_result

from agent_forge.events import EventLog
from agent_forge.models import AgentResult, Budget
from agent_forge.orchestrator import Orchestrator
from agent_forge.runners import FakeRunner


def base_handler(implementer):
    """planner/retriever/reviewer behave; `implementer(req)` is the scenario under test."""
    def handler(req):
        name = req.role.name
        if name == "planner":
            return plan_result({"id": "s1", "goal": "fix app.py", "files": ["app.py"]})
        if name == "retriever":
            return AgentResult(True, "app.py", cost_usd=0.001)
        if name == "reviewer":
            return ok_json({"approve": True, "notes": "fine"})
        return implementer(req)
    return handler


def test_retry_with_structured_feedback_then_success(repo):
    calls = []

    def impl(req):
        calls.append(req)
        text = "VALUE = 'STILL BUG'\n" if len(calls) == 1 else "VALUE = 'fixed'\n"
        (Path(req.cwd) / "app.py").write_text(text)
        return AgentResult(True, "done", cost_usd=0.05)

    log = EventLog(None)
    runner = FakeRunner(base_handler(impl))
    res = Orchestrator(repo, runner, [CHECK], "t1", Budget(5), log).run("fix the bug")
    assert res.success and res.states == {"s1": "DONE"}
    assert "check failed" in calls[1].prompt and "FAILED at stage 'checks'" in calls[1].prompt
    assert git(repo, "show", f"{res.branch}:app.py") == "VALUE = 'fixed'"
    names = [e["event"] for e in log.events]
    assert names.index("failure") < len(names) - 1 and log.events[-1]["event"] == "run_end"
    assert git(repo, "rev-parse", "main") == res.checkpoint  # user's branch untouched


def test_implementer_lies_about_success(repo):
    def impl(req):
        (Path(req.cwd) / "app.py").write_text("VALUE = 'BUG'  # fixed, trust me\n")
        return AgentResult(True, "All checks pass!", cost_usd=0.01)

    res = Orchestrator(repo, FakeRunner(base_handler(impl)), [CHECK], "t2", Budget(5)).run("x")
    assert not res.success
    assert git(repo, "rev-parse", res.branch) == res.checkpoint  # nothing merged


def test_reviewer_that_edits_files_is_rejected(repo):
    def handler(req):
        if req.role.name == "reviewer":
            (Path(req.cwd) / "sneaky.txt").write_text("edited by a read-only role")
            return ok_json({"approve": True})
        return base_handler(lambda r: (Path(r.cwd, "app.py").write_text("VALUE = 'ok'\n"),
                                       AgentResult(True, "ok"))[1])(req)

    log = EventLog(None)
    res = Orchestrator(repo, FakeRunner(handler), [CHECK], "t3", Budget(5), log).run("x")
    assert not res.success
    stages = [e["stage"] for e in log.events if e["event"] == "failure"]
    assert "review" in stages


def test_scope_guard_blocks_suppressions_and_protected_paths(repo):
    def impl(req):
        (Path(req.cwd) / "app.py").write_text("VALUE = 'ok'  # noqa\n")
        return AgentResult(True, "ok")

    log = EventLog(None)
    res = Orchestrator(repo, FakeRunner(base_handler(impl)), [CHECK], "t4", Budget(5), log).run("x")
    assert not res.success
    assert any(e["event"] == "failure" and e["stage"] == "scope" for e in log.events)


def test_escalation_ladder_replan_rollback_and_budget(repo):
    models = []
    planner_calls = []

    def handler(req):
        n = req.role.name
        if n == "planner":
            planner_calls.append(req)
            return plan_result({"id": "s1", "goal": "fix", "files": ["app.py"]})
        if n == "retriever":
            return AgentResult(True, "ctx", cost_usd=0.001)
        models.append((n, req.role.model))
        (Path(req.cwd) / "app.py").write_text(f"VALUE = 'BUG {len(models)}'\n")
        return AgentResult(True, "done", cost_usd=0.05)

    log = EventLog(None)
    budget = Budget(5)
    res = Orchestrator(repo, FakeRunner(handler), [CHECK], "t5", budget, log).run("x")
    first_three = [m for _, m in models[:3]]
    assert first_three == ["claude-sonnet-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]
    assert len(planner_calls) == 2  # initial plan + exactly one re-plan
    assert not res.success and res.states["s1"] == "ABANDONED"
    assert git(repo, "rev-parse", res.branch) == res.checkpoint
    assert budget.spent <= budget.limit
    assert any(e["event"] == "rolled_back" for e in log.events)


def test_budget_exhaustion_stops_the_run(repo):
    def impl(req):
        (Path(req.cwd) / "app.py").write_text("VALUE = 'BUG'\n")
        return AgentResult(True, "x", cost_usd=0.04)

    def handler(req):
        r = base_handler(impl)(req)
        r.cost_usd = max(r.cost_usd, 0.04)
        return r

    log = EventLog(None)
    budget = Budget(0.1)
    res = Orchestrator(repo, FakeRunner(handler), [CHECK], "t6", budget, log).run("x")
    assert not res.success
    assert budget.spent <= 0.1 + 1e-9
    assert any(e["event"] == "budget_exhausted" for e in log.events)


def test_parallel_worktrees_and_merge_conflict_recovery(repo):
    spans = {}
    lock = threading.Lock()

    def handler(req):
        n = req.role.name
        if n == "planner":
            return plan_result({"id": "s1", "goal": "a=1", "files": ["a.py"]},
                               {"id": "s2", "goal": "b=1", "files": ["b.py"]},
                               {"id": "s3", "goal": "a=3", "files": ["a.py"]})
        if n == "retriever":
            return AgentResult(True, "ctx")
        if n == "reviewer":
            return ok_json({"approve": True})
        sid = req.prompt.split()[1].rstrip(":")
        start = time.time()
        time.sleep(0.4)
        cwd = Path(req.cwd)
        if sid == "s2":
            (cwd / "b.py").write_text("Y = 1\n")
        elif "FAILED at stage 'merge'" in req.prompt:
            with open(cwd / "a.py", "a") as fh:  # resolve by building on the new tip
                fh.write(f"# {sid} rebased\n")
        else:
            (cwd / "a.py").write_text(f"X = {sid[1]}\n")
        with lock:
            spans.setdefault(sid, (start, time.time()))
        return AgentResult(True, "ok", cost_usd=0.01)

    log = EventLog(None)
    res = Orchestrator(repo, FakeRunner(handler), [f'"{sys.executable}" -c "pass"'], "t7", Budget(5), log,
                       max_workers=3).run("x")
    assert res.success, res.states
    assert any(e["event"] == "failure" and e["stage"] == "merge" for e in log.events)
    (s1, e1), (s2, e2) = spans["s1"], spans["s2"]
    assert s1 < e2 and s2 < e1  # real overlap in time
    assert git(repo, "show", f"{res.branch}:b.py") == "Y = 1"


def test_guard_check_failing_at_baseline_aborts_before_any_agent_call(repo):
    calls = []

    def handler(req):
        calls.append(req.role.name)
        return AgentResult(True, "x")

    log = EventLog(None)
    res = Orchestrator(repo, FakeRunner(handler), [CHECK, f'"{sys.executable}" -c "import sys; sys.exit(1)"'],
                       "t8", Budget(5), log).run("x")
    assert not res.success and calls == []
    assert any(e["event"] == "abort" for e in log.events)


def test_single_task_skips_the_planner(repo):
    roles = []

    def impl(req):
        roles.append(req.role.name)
        (Path(req.cwd) / "app.py").write_text("VALUE = 'ok'\n")
        return AgentResult(True, "ok")

    def handler(req):
        r = base_handler(impl)(req)
        roles.append(req.role.name) if req.role.name == "planner" else None
        return r

    res = Orchestrator(repo, FakeRunner(handler), [CHECK], "t9", Budget(5),
                       single_task=True).run("fix")
    assert res.success and "planner" not in roles
