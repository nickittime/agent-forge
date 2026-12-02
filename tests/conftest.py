import json
import subprocess
import sys

import pytest

from agent_forge.models import AgentResult

PY = f'"{sys.executable}"'


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "target"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "app.py").write_text("VALUE = 'BUG'\n")
    (r / "a.py").write_text("X = 0\n")
    (r / "b.py").write_text("Y = 0\n")
    (r / "check.py").write_text(
        "import sys, pathlib\n"
        "sys.exit(1 if 'BUG' in pathlib.Path('app.py').read_text() else 0)\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


CHECK = f"{PY} check.py"


def ok_json(data):
    return AgentResult(True, json.dumps(data), data=data, cost_usd=0.01)


def plan_result(*subtasks):
    return ok_json({"subtasks": list(subtasks)})
