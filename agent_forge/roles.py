"""Model routing: expensive models think, cheap models fetch."""
from agent_forge.models import RoleSpec

OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"

READ = ("Read", "Grep", "Glob")
WRITE = ("Read", "Grep", "Glob", "Edit", "Write", "Bash")

ROLES: dict[str, RoleSpec] = {
    # Planning and architecture: strongest model, high effort.
    "planner": RoleSpec("planner", OPUS, "high", READ, "plan", 12, 300, 2.0, read_only=True),
    # Day-to-day implementation: balanced model.
    "implementer": RoleSpec("implementer", SONNET, "medium", WRITE, "acceptEdits", 30, 900, 2.0),
    # Escalation after repeated failure: strongest model again.
    "implementer_escalated": RoleSpec("implementer_escalated", OPUS, "high", WRITE,
                                      "acceptEdits", 40, 1200, 3.0),
    # Cheap lookups (which files matter?): small model, low effort.
    "retriever": RoleSpec("retriever", HAIKU, "low", READ, "plan", 8, 120, 0.50, read_only=True),
    # Independent review: read-only by tools AND permission mode.
    "reviewer": RoleSpec("reviewer", SONNET, "medium", READ, "plan", 10, 300, 1.0,
                         read_only=True),
}

PLANNER_PROMPT = """You are the planning agent. Goal:
{goal}

Context from a cheap scan of the repo:
{context}
{history}
Every subtask is verified by the FULL check commands on the whole repo, so a subtask can only
pass if the checks pass after its change alone. If the goal check spans many files, do NOT split
it per file: use ONE subtask. Only split work that is genuinely independent and separately verifiable.
Split the goal into the smallest set of subtasks. Subtasks that touch different files should
have no dependency on each other so they can run in parallel. Reply with ONLY JSON:
{{"subtasks": [{{"id": "s1", "goal": "...", "files": ["path"], "deps": []}}]}}"""

RETRIEVER_PROMPT = """List the repository files and symbols most relevant to this task, one per
line, with a few words each. Do not edit anything.
Task: {goal}"""

IMPLEMENTER_PROMPT = """SUBTASK {id}: {goal}
Files you may change: {files}
Relevant context:
{context}
{feedback}
Make the smallest correct change. The orchestrator will run the checks itself, so do not claim
success; just make the change."""

REVIEWER_PROMPT = """You are a read-only code reviewer. Review this diff for a subtask.
Subtask: {goal}
Diff:
{diff}
Reject if it suppresses errors (noqa, type: ignore), weakens tests or config, or does not
address the subtask. Reply with ONLY JSON: {{"approve": true|false, "notes": "..."}}"""
