import dataclasses
import json
import os
import sys
import time
from pathlib import Path

import pytest

from agent_forge.models import AgentRequest, Plan, PlanError, Subtask
from agent_forge.roles import ROLES
from agent_forge.runners import ClaudeCliRunner, extract_json, parse_cli_output
from agent_forge.verify import scope_violations

GOOD = json.dumps({"result": "hi", "is_error": False, "total_cost_usd": 0.02, "num_turns": 3,
                   "session_id": "abc"})


@pytest.mark.parametrize("stdout,ok,error", [
    (GOOD, True, None),
    ("warning: noise\n" + GOOD, True, None),
    (GOOD[:30], False, "malformed_json"),
    (json.dumps({"result": "boom", "is_error": True}), False, "cli_error"),
    ("", False, "malformed_json"),
])
def test_parse_cli_output(stdout, ok, error):
    r = parse_cli_output(stdout)
    assert (r.ok, r.error) == (ok, error)


def test_parse_cli_output_fields_and_fenced_json():
    r = parse_cli_output(GOOD)
    assert (r.cost_usd, r.turns, r.session_id) == (0.02, 3, "abc")
    wrapped = json.dumps({"result": 'Plan:\n```json\n{"approve": true}\n```', "is_error": False})
    assert parse_cli_output(wrapped, want_json=True).data == {"approve": True}
    assert parse_cli_output(json.dumps({"result": "no json here"}), want_json=True).error \
        == "malformed_json"
    assert extract_json("x {\"a\": 1} y") == {"a": 1}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX os.kill(pid, 0) probe")
def test_timeout_kills_the_whole_process_group(tmp_path):
    pidfile = tmp_path / "pid"
    script = tmp_path / "fake_claude.py"
    script.write_text(
        "import sys, os, time, pathlib\n"
        "if '--help' in sys.argv:\n    print('--effort --max-turns'); sys.exit(0)\n"
        f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n")
    role = dataclasses.replace(ROLES["retriever"], timeout_s=1)
    runner = ClaudeCliRunner([sys.executable, str(script)])
    start = time.time()
    res = runner.run(AgentRequest(role, "hi", tmp_path, 0.1))
    assert res.error == "timeout" and time.time() - start < 15
    pid = int(Path(pidfile).read_text())
    time.sleep(0.3)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_missing_cli_is_an_infra_error(tmp_path):
    res = ClaudeCliRunner(["definitely-not-a-binary"]).run(
        AgentRequest(ROLES["retriever"], "hi", tmp_path, 0.1))
    assert res.error == "infra"


def test_command_uses_routing_for_model_and_effort(tmp_path):
    script = tmp_path / "c.py"
    script.write_text("import sys\nprint('--effort --max-turns --max-budget-usd')\n")
    cmd = ClaudeCliRunner([sys.executable, str(script)]).build_command(
        AgentRequest(ROLES["planner"], "p", tmp_path, 1.0))
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5"
    assert cmd[cmd.index("--effort") + 1] == "high"
    haiku = ClaudeCliRunner([sys.executable, str(script)]).build_command(
        AgentRequest(ROLES["retriever"], "p", tmp_path, 0.1))
    assert haiku[haiku.index("--model") + 1] == "claude-haiku-5-5" and haiku[haiku.index("--effort") + 1] == "low"


def test_plan_layers_and_cycle():
    p = Plan([Subtask("a", "x"), Subtask("b", "y", deps=("a",)), Subtask("c", "z")])
    assert [sorted(s.id for s in layer) for layer in p.layers()] == [["a", "c"], ["b"]]
    with pytest.raises(PlanError):
        Plan([Subtask("a", "x", deps=("b",)), Subtask("b", "y", deps=("a",))]).layers()


def test_scope_violations():
    diff = "+++ b/x\n+import os  # noqa\n"
    assert scope_violations(["tests/test_x.py"], (), "")
    assert not scope_violations(["tests/test_x.py"], ("tests/",), "")
    assert scope_violations(["x.py"], (), diff)


def test_timeout_returns_promptly_on_any_platform(tmp_path):
    script = tmp_path / "slow.py"
    script.write_text("import sys, time\nif '--help' in sys.argv:\n    sys.exit(0)\ntime.sleep(60)\n")
    role = dataclasses.replace(ROLES["retriever"], timeout_s=1)
    start = time.time()
    res = ClaudeCliRunner([sys.executable, str(script)]).run(AgentRequest(role, "hi", tmp_path, 0.1))
    assert res.error == "timeout" and time.time() - start < 20


def test_login_failure_is_classified_as_infra_so_the_run_stops():
    out = json.dumps({"result": "Not logged in \u00b7 Please run /login", "is_error": True})
    assert parse_cli_output(out).error == "infra"


def test_usage_limit_is_infra_not_retryable():
    out = '{"is_error": true, "result": "You\'ve hit your 5-hour limit · resets 8:10pm", "total_cost_usd": 0}'
    assert parse_cli_output(out, False).error == "infra"
