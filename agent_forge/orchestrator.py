"""The orchestrator: plan -> (parallel) implement -> verify -> review -> merge -> integrate.

Merges go only into an integration branch `forge/<run>/integration`, never into the user's branch.
Rolling back means resetting that branch to the checkpoint tag.
"""
from __future__ import annotations

import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from agent_forge import roles as R
from agent_forge.events import EventLog
from agent_forge.models import (
    AgentRequest,
    AgentResult,
    Budget,
    BudgetExhausted,
    Failure,
    Plan,
    PlanError,
    Subtask,
    Verdict,
)
from agent_forge.policy import next_action
from agent_forge.runners import Runner
from agent_forge.verify import PROTECTED_PREFIXES, run_check, scope_violations
from agent_forge.workspace import Git


class InfraError(RuntimeError):
    """Unrecoverable (CLI missing, auth failure). Stops the whole run."""


@dataclass
class RunResult:
    run_id: str
    branch: str
    checkpoint: str
    states: dict[str, str] = field(default_factory=dict)
    spent_usd: float = 0.0

    @property
    def success(self) -> bool:
        return bool(self.states) and all(s == "DONE" for s in self.states.values())


class Orchestrator:
    def __init__(self, repo: Path, runner: Runner, checks: list[str], run_id: str = "run1",
                 budget: Budget | None = None, events: EventLog | None = None,
                 max_workers: int = 2, protected: tuple[str, ...] = PROTECTED_PREFIXES,
                 check_timeout: int = 600, check_env: dict | None = None,
                 single_task: bool = False):
        self.repo = repo.resolve()
        self.runner, self.checks, self.run_id = runner, checks, run_id
        self.budget = budget or Budget(5.0)
        self.events = events or EventLog(None)
        self.max_workers, self.protected, self.check_timeout = max_workers, protected, check_timeout
        self.check_env, self.single_task = check_env or {}, single_task
        self.git = Git(self.repo)
        self.branch = f"forge/{run_id}/integration"
        self.tag = f"forge/{run_id}/checkpoint"
        self.workdir = Path(tempfile.mkdtemp(prefix=f"forge-{run_id}-"))
        self.int_wt = self.workdir / "integration"
        self.merge_lock = threading.Lock()
        self.states: dict[str, str] = {}
        self._states_lock = threading.Lock()

    # ----- agent calls with budget accounting -----
    def _call(self, role_name: str, prompt: str, cwd: Path, want_json: bool = False) -> AgentResult:
        role = R.ROLES[role_name]
        granted = self.budget.reserve(role.max_usd)
        self.events.emit("agent_call", role=role_name, model=role.model, effort=role.effort,
                         max_usd=granted)
        res = self.runner.run(AgentRequest(role, prompt, cwd, granted, want_json))
        # Unknown cost is charged in full only for timeouts; an ordinary CLI error costs what it reports.
        cost = None if res.error == "timeout" else res.cost_usd
        self.budget.settle(granted, cost)
        if res.error == "malformed_json" and want_json:  # one free re-ask
            self.events.emit("reask_json", role=role_name)
            res = self.runner.run(AgentRequest(role, prompt + "\nReply with JSON only.", cwd,
                                               granted, want_json))
        self.events.emit("agent_result", role=role_name, ok=res.ok, error=res.error,
                         cost_usd=res.cost_usd, turns=res.turns,
                         text=(res.text or "")[:600] if not res.ok or want_json else "",
                         session_id=res.session_id, models_used=list(res.models_used))
        if res.error == "infra":
            raise InfraError(res.text)
        return res

    def _set(self, sid: str, state: str) -> None:
        with self._states_lock:
            self.states[sid] = state
        self.events.emit("state", subtask=sid, state=state)

    # ----- planning -----
    def _plan(self, goal: str, history: str = "") -> Plan:
        if self.single_task and not history:
            return Plan([Subtask("s1", goal)])
        ctx = self._call("retriever", R.RETRIEVER_PROMPT.format(goal=goal), self.int_wt).text
        res = self._call("planner", R.PLANNER_PROMPT.format(goal=goal, context=ctx,
                                                            history=history),
                         self.int_wt, want_json=True)
        try:
            items = (res.data or {})["subtasks"]
            plan = Plan([Subtask(s["id"], s["goal"], tuple(s.get("files", [])),
                                 tuple(s.get("deps", []))) for s in items])
            plan.layers()  # validates ids, deps, cycles
            return plan
        except (KeyError, TypeError, PlanError) as exc:
            self.events.emit("plan_fallback", reason=str(exc), planner_said=(res.text or "")[:600])
            return Plan([Subtask("s1", goal)])

    # ----- one subtask -----
    def _attempt(self, st: Subtask, role_name: str, wt: Path, base: str, feedback: str,
                 context: str) -> Failure | None:
        self._set(st.id, "IMPLEMENTING")
        prompt = R.IMPLEMENTER_PROMPT.format(id=st.id, goal=st.goal, files=", ".join(st.files) or "any",
                                             context=context, feedback=feedback)
        res = self._call(role_name, prompt, wt)
        if not res.ok:
            return Failure("agent", f"agent error: {res.error}", res.text)
        self.git.commit_all(wt, f"forge: {st.id}")
        if self.git.head(wt) == base:  # nothing differs from the base at all
            return Failure("agent", "no changes were made", "")
        # a retry that adds nothing new is fine: the earlier commit is still there, just re-check it

        self._set(st.id, "CHECKING")
        diff = self.git.diff(wt, base)
        problems = scope_violations(self.git.changed_files(wt, base), st.files, diff, self.protected)
        if problems:
            return Failure("scope", "scope violation", "\n".join(problems))
        verdict = Verdict(checks=[run_check(c, wt, self.check_timeout, self.check_env) for c in self.checks])
        for c in verdict.checks:
            self.events.emit("check", subtask=st.id, cmd=c.cmd, returncode=c.returncode,
                             tail=c.tail[-800:])
        failed = [c for c in verdict.checks if not c.passed]
        if failed:
            return Failure("checks", f"check failed: {failed[0].cmd}", failed[0].tail)

        self._set(st.id, "REVIEWING")
        before = self.git.status(wt)
        rev = self._call("reviewer", R.REVIEWER_PROMPT.format(goal=st.goal, diff=diff[:12000]),
                         wt, want_json=True)
        if self.git.status(wt) != before:  # a "read-only" reviewer touched files
            self.git.run("reset", "--hard", "HEAD", cwd=wt)
            self.git.run("clean", "-fd", cwd=wt)
            return Failure("review", "reviewer modified files", self.git.status(wt))
        data = rev.data or {}
        if not rev.ok or not data.get("approve", False):
            return Failure("review", "reviewer rejected the change", str(data.get("notes", rev.text)))
        return None

    def _merge(self, st: Subtask, branch: str) -> Failure | None:
        self._set(st.id, "MERGING")
        with self.merge_lock:
            before = self.git.head(self.int_wt)
            if not self.git.ok("merge", "--no-ff", "-m", f"forge: merge {st.id}", branch,
                               cwd=self.int_wt):
                self.git.run("merge", "--abort", cwd=self.int_wt, check=False)
                return Failure("merge", "merge conflict", f"{st.id} conflicts with the integration branch")
            self._set(st.id, "INTEGRATION_CHECK")
            for cmd in self.checks:
                r = run_check(cmd, self.int_wt, self.check_timeout, self.check_env)
                if not r.passed:
                    self.git.run("reset", "--hard", before, cwd=self.int_wt)
                    return Failure("integration", f"integration check failed: {cmd}", r.tail)
        return None

    def _run_subtask(self, st: Subtask, goal_ctx: str, depth: int) -> str:
        sbranch = f"forge/{self.run_id}/task-{st.id}"
        wt = self.workdir / st.id
        history: list[Failure] = []
        role_name, replans = "implementer", 0
        context = self._call("retriever", R.RETRIEVER_PROMPT.format(goal=st.goal),
                             self.int_wt).text or goal_ctx
        fresh = True
        try:
            while True:
                if fresh:
                    self.git.remove_worktree(wt, sbranch)
                    base = self.git.head(self.int_wt)
                    self.git.add_worktree(wt, sbranch, self.branch)
                feedback = history[-1].to_feedback() if history else ""
                failure = self._attempt(st, role_name, wt, base, feedback, context)
                if failure is None:
                    failure = self._merge(st, sbranch)
                if failure is None:
                    self._set(st.id, "DONE")
                    return "DONE"
                history.append(failure)
                self.events.emit("failure", subtask=st.id, stage=failure.stage,
                                 summary=failure.summary, signature=failure.signature())
                action = next_action(history, replans if depth == 0 else 99)
                self.events.emit("policy", subtask=st.id, action=action.kind, role=action.role)
                if action.kind in ("retry", "escalate"):
                    role_name, fresh = action.role, action.fresh_worktree
                    self._set(st.id, "RETRYING")
                    continue
                if action.kind == "replan":
                    replans += 1
                    hist = "\nPrevious attempts failed:\n" + "\n".join(
                        f"- {f.stage}: {f.summary}" for f in history)
                    children = self._plan(st.goal, hist).subtasks
                    self._set(st.id, "REPLANNED")
                    child_states = self._run_layers(
                        [[Subtask(f"{st.id}.{c.id}", c.goal, c.files, ()) for c in children]],
                        goal_ctx, depth + 1)
                    return "DONE" if all(s == "DONE" for s in child_states.values()) else "ABANDONED"
                self._set(st.id, "ABANDONED")
                return "ABANDONED"
        except BudgetExhausted as exc:
            self.events.emit("budget_exhausted", subtask=st.id, detail=str(exc))
            self._set(st.id, "ABANDONED")
            return "ABANDONED"
        finally:
            self.git.remove_worktree(wt, sbranch)

    def _run_layers(self, layers: list[list[Subtask]], goal_ctx: str, depth: int) -> dict[str, str]:
        out: dict[str, str] = {}
        for layer in layers:
            runnable = []
            for st in layer:
                if any(out.get(d, "DONE") != "DONE" for d in st.deps):
                    self._set(st.id, "BLOCKED")
                    out[st.id] = "BLOCKED"
                else:
                    runnable.append(st)
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                futures = {st.id: pool.submit(self._run_subtask, st, goal_ctx, depth) for st in runnable}
                for sid, fut in futures.items():
                    out[sid] = fut.result()
        return out

    def _baseline_guard(self) -> None:
        """Run every check once on the untouched code, BEFORE spending on agents.

        checks[0] is the goal check and is allowed to fail (that is the work to do).
        Every other check is a guard and must already pass, otherwise no agent could ever
        satisfy it and the run would only burn money.
        """
        for i, cmd in enumerate(self.checks):
            r = run_check(cmd, self.int_wt, self.check_timeout, self.check_env)
            self.events.emit("baseline", cmd=cmd, returncode=r.returncode, tail=r.tail[-800:],
                             role="goal" if i == 0 else "guard")
            if i > 0 and not r.passed:
                self.events.emit("abort", detail=f"guard check fails before any change: {cmd}")
                raise InfraError(f"guard check already fails on the untouched repo: {cmd}\n{r.tail}")
        if not self.checks:
            raise InfraError("no checks given")

    # ----- public entry point -----
    def run(self, goal: str) -> RunResult:
        git = self.git
        git.run("worktree", "prune")
        git.run("tag", "-f", self.tag)
        checkpoint = git.head()
        if git.ok("rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch}"):
            raise InfraError(f"branch {self.branch} already exists: use a new --run-id, or delete "
                             f"it with: git branch -D {self.branch}")
        git.add_worktree(self.int_wt, self.branch, "HEAD")
        self.events.emit("run_start", run=self.run_id, goal=goal, checkpoint=checkpoint,
                         checks=self.checks, models={n: r.model for n, r in R.ROLES.items()})
        result = RunResult(self.run_id, self.branch, checkpoint)
        try:
            self._baseline_guard()
            plan = self._plan(goal)
            self.events.emit("plan", subtasks=[s.id for s in plan.subtasks])
            result.states = self._run_layers(plan.layers(), "", 0)
        except InfraError as exc:
            self.events.emit("infra_error", detail=str(exc))
            result.states = {"run": "INFRA_ERROR"}
        except BudgetExhausted as exc:
            self.events.emit("budget_exhausted", detail=str(exc))
            result.states = {"run": "ABANDONED"}
        finally:
            result.spent_usd = round(self.budget.spent, 4)
            if not result.success:  # roll the integration branch back to the checkpoint
                git.run("reset", "--hard", checkpoint, cwd=self.int_wt, check=False)
                self.events.emit("rolled_back", to=checkpoint)
            self.events.emit("run_end", success=result.success, states=result.states,
                             spent_usd=result.spent_usd, head=git.head(self.int_wt))
            git.run("worktree", "remove", "--force", str(self.int_wt), check=False)
            shutil.rmtree(self.workdir, ignore_errors=True)
        return result
