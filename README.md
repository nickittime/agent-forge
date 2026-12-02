# agent-forge

Orchestrates [Claude Code](https://code.claude.com) agents on a git repository with **model routing,
independent verification and error recovery**. Standard library only.

> The implementer agent never gets to say "done". The orchestrator runs the project's own checks,
> a read-only reviewer inspects the diff, and only then does the change reach the integration branch.

## How a run works

```
goal -> retriever (Haiku, low) -> planner (Opus, high) -> DAG of subtasks
   each subtask, in its own git worktree, in parallel when independent:
   implementer (Sonnet) -> commit -> scope guard -> checks (run by the orchestrator)
      -> reviewer (read-only) -> merge into forge/<run>/integration -> integration check
   on failure: structured feedback -> retry -> escalate to Opus -> re-plan once -> abandon + rollback
```

| Role | Model | Effort | Why |
|---|---|---|---|
| planner | Opus | high | decomposition and architecture are where reasoning matters |
| implementer | Sonnet | medium | most edits |
| implementer (escalated) | Opus | high | after two failed attempts |
| retriever | Haiku | low | cheap file and symbol lookups |
| reviewer | Sonnet | medium | read-only by tool list and permission mode |

## Safety properties (each has a test)

- **No self-reported success.** Checks run in the worktree by the orchestrator; an agent that claims
  "all checks pass" while failing them is never merged.
- **Scope guard.** Edits to `tests/`, CI, config or `.claude/` are rejected unless the subtask lists
  them, and added `# noqa` / `# type: ignore` lines are rejected.
- **Read-only reviewer.** `git status` is compared before and after the review; any change fails it.
- **Integration check.** After a merge the checks run again; failure resets the branch to the SHA before the merge.
- **Rollback.** A failed run resets `forge/<run>/integration` to the checkpoint tag. Your branch is never touched.
- **Budget and timeouts.** Spend is reserved before each call; the CLI process group is killed on timeout.
- **Parallel without races.** One git worktree per subtask, all git calls behind one lock.

## Usage

```bash
pip install -e ".[dev]"
python -m pytest                      # 23 tests, no network, no API key

# real agents (needs the claude CLI, logged in)
agent-forge run --repo ../freight-cost-watcher --goal "Fix all ruff errors" \
  --check "ruff check ." --check "python -m pytest -q" --max-usd 5
# --single: skip planning, one subtask.  --env KEY=VALUE: env for the check commands
# (the checks run in a fresh git worktree, so gitignored files like .env are absent)

# deterministic demo with no LLM: ruff --fix as the "implementer"
python examples/demo_ruff_fix.py ../freight-cost-watcher
```

Each run writes `.forge/<run>.jsonl` (every decision) and `.forge/<run>.md` (report).

## Layout

`models.py` dataclasses and budget, `roles.py` model routing and prompts, `runners.py` Claude CLI /
fake / shell runners, `workspace.py` git, `verify.py` checks and scope guard, `policy.py`
retry ladder, `orchestrator.py` scheduler and state machine, `events.py` / `report.py` logging.

## A real run (evidence)

Run `run10` against [freight-cost-watcher](../freight-cost-watcher), goal: fix the F401/I001 ruff
errors without suppressing them; checks: `ruff check --select F401,I001 .` and `python -m pytest -q`
(with `--env LLM_PROVIDER=stub`).

| | |
|---|---|
| Result | SUCCESS, 1 subtask DONE, merged to `forge/run10/integration` |
| Spend | $1.05 of a $2 cap |
| Calls | Haiku 3 (context retrieval), Sonnet 4 (implement, review), Opus 2 (planning, escalated implement) |
| Models the CLI reported using | identical to the calls routed: Haiku 3, Sonnet 4, Opus 2 |
| Recovery shown | 2 scope-guard rejections, retry, escalation to Opus, failed check, replan, then pass |
| Final diff | 4 files, +3/-5, imports only, no `noqa`, no config change; 61 tests pass |

Earlier runs (7, 8) failed and are why the baseline guard exists: every check runs once on the
untouched repo first, and any check except the goal check must already pass, otherwise the run
aborts before spending anything. Run 9 caught the missing `.env` this way at $0.00.

## Honest limits

One live run succeeded; it is a demonstration, not a benchmark. Flags such as `--effort` and
`--max-turns` are used only when the installed CLI lists them in `--help`. Each CLI call carries
about $0.12 of fixed context cost, so the budget floor per call is $0.15. Per-subtask checks run
over the whole repo, so independent subtasks only work when each can pass the checks alone.
