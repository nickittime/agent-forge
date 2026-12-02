"""Human-readable run report built from the event log."""
from __future__ import annotations


def build_report(events: list[dict]) -> str:
    start = next((e for e in events if e["event"] == "run_start"), {})
    end = next((e for e in reversed(events) if e["event"] == "run_end"), {})
    calls = [e for e in events if e["event"] == "agent_call"]
    costs = [f"{e['role']}=${e.get('cost_usd', 0):.3f}" for e in events if e["event"] == "agent_result"]
    actual: dict[str, int] = {}
    for e in events:
        if e["event"] == "agent_result":
            for m in e.get("models_used") or []:
                actual[m] = actual.get(m, 0) + 1
    by_model: dict[str, int] = {}
    for c in calls:
        by_model[c["model"]] = by_model.get(c["model"], 0) + 1
    lines = [f"# agent-forge run {start.get('run', '?')}", "",
             f"- Goal: {start.get('goal', '?')}",
             f"- Result: {'SUCCESS' if end.get('success') else 'FAILED / ROLLED BACK'}",
             f"- Subtasks: {end.get('states', {})}",
             f"- Spent: ${end.get('spent_usd', 0)}",
             f"- Agent calls by model: {by_model}",
             f"- Models Claude actually reported using: {actual or 'n/a'}",
             f"- Cost per call: {', '.join(costs)}",
             f"- Checkpoint: {start.get('checkpoint', '?')[:10]}", "", "## Failures and recovery"]
    errors = [e for e in events if e["event"] == "agent_result" and not e.get("ok")]
    items = [e for e in events if e["event"] in ("failure", "policy", "rolled_back",
                                                 "budget_exhausted", "plan_fallback", "infra_error")]
    lines += [f"- {e['event']}: " + ", ".join(f"{k}={v}" for k, v in e.items()
                                              if k not in ("ts", "event")) for e in items] or ["- none"]
    lines += ["", "## Agent errors"] + ([f"- {e['role']}: {e.get('error')}: {e.get('text', '')}"
                                          for e in errors] or ["- none"])
    return "\n".join(lines) + "\n"
