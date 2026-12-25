import os
import shutil
import tempfile
from pathlib import Path

import pytest

from hq import runs
from hq.store import AGENTS

# Backstop: every place HQ writes points at a throwaway folder for the whole session, and
# alerts are off. Fixtures override these with monkeypatch; if a test ever calls
# monkeypatch.undo(), the values fall back to these, never to the real vault, ~/dev or Slack.
_SESSION = Path(tempfile.mkdtemp(prefix="hq-tests-"))
for _name in ("HQ_RUNS", "HQ_WORKTREES", "HQ_EMPLOYEES", "HQ_STATE", "HQ_HOME", "HQ_VAULT"):
    os.environ[_name] = str(_SESSION / _name.lower())
os.environ["HQ_NOTIFY"] = "0"
# Command tests use this project list, not the one this machine really runs.
_PROJECTS = _SESSION / "projects.toml"
_PROJECTS.write_text("[projects.pricing-app]\nagent_tasks = true\n\n[projects.personal]\nagent_tasks = false\n")
os.environ["HQ_PROJECTS"] = str(_PROJECTS)
_ROSTER = _SESSION / "roster.yaml"
_ROSTER.write_text("employees:\n  pricing-analyst:\n    role: test\n")
os.environ["HQ_ROSTER"] = str(_ROSTER)
# Git: ignore the owner's global/system config (a global pushurl could send a test push somewhere
# real) and only allow local transports.
os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
os.environ["GIT_ALLOW_PROTOCOL"] = "file"
# The suite is often started from an agent's session; history must not depend on that.
for _name in ("GH_REPO", "GH_TOKEN", "GITHUB_TOKEN", *(var for var, _ in AGENTS)):
    os.environ.pop(_name, None)


@pytest.fixture
def owner_confirms(monkeypatch):
    """The owner at a terminal, typing the right card number."""
    from hq import cli
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli, "confirm", lambda command, card, effect: None)


@pytest.fixture(autouse=True)
def fake_project_brief(tmp_path, monkeypatch):
    """No test reads the real vault: runs get a stand-in project-brief script (D15).
    Tests that need another brief patch runs.BRIEF_SCRIPT again."""
    f = tmp_path / "fake-brief.py"
    f.write_text('import sys\nprint("BRIEF for", sys.argv[1], sys.argv[2])\n')
    monkeypatch.setattr(runs, "BRIEF_SCRIPT", f)


@pytest.fixture
def stand_in_sandbox(tmp_path_factory, monkeypatch):
    """For tests of HQ's flow that only need project commands to run. macOS refuses a sandbox inside
    HQ's own, so inside the gate a stand-in runs the command as it is: the outer sandbox still holds
    it. Anywhere else the real sandbox-exec is used. Tests of the sandbox itself must not use this;
    they are skipped in the gate."""
    if not os.environ.get("HQ_SANDBOXED"):
        if not shutil.which("sandbox-exec"):
            pytest.skip("needs macOS sandbox-exec")
        return
    folder = tmp_path_factory.mktemp("stand-in")
    exe = folder / "sandbox-exec"
    exe.write_text('#!/bin/sh\n[ "$1" = "-f" ] && [ -f "$2" ] || exit 64\nshift 2\nexec "$@"\n')
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
