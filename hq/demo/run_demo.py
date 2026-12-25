"""Public HQ demo (T10, D34): the whole card loop on a throwaway sample project.

    python -m hq.demo.run_demo            # prints the story, cleans up after itself
    python -m hq.demo.run_demo --keep     # keeps the temp folder so you can look around

Everything lives in one temp folder: the sample git repo, the board (card files), run records and
worktrees. HQ's real board, projects list and vault are never read: every HQ_* path is pointed into
the temp folder before HQ starts. The "agent" is FakeRunner, so no model is called and it costs
nothing. HQ's test gate uses macOS sandbox-exec; elsewhere the demo runs without the test gate.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HQ_PATHS = ("HQ_HOME", "HQ_STATE", "HQ_WORKTREES", "HQ_RUNS", "HQ_EMPLOYEES", "HQ_LIMITS",
            "HQ_PROJECTS", "HQ_ROSTER")
FAKE_KEY = "sk-ant-" + "DEMOkey0000notReal1234x"  # shaped like a key so the scan catches it


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _say(text: str = "") -> None:
    print(text, flush=True)


def isolate(root: Path) -> None:
    """Point every HQ path into `root` and switch off Slack and Mac notifications."""
    for name in HQ_PATHS:
        os.environ[name] = str(root / name.lower().removeprefix("hq_"))
    os.environ["HQ_NOTIFY"] = "0"


def sample_repo(root: Path) -> Path:
    repo = root / "sample-app"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "demo@example.com")
    _git(repo, "config", "user.name", "Demo")
    (repo / ".gitignore").write_text("__pycache__/\n")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "test_app.py").write_text(
        "import unittest\nfrom app import add\n\n\nclass T(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n\n"
        "if __name__ == '__main__':\n    unittest.main()\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "sample app")
    return repo


def run(root: Path) -> dict:
    """The story. Returns the final card states (used by the test)."""
    isolate(root)
    from hq import land, reject, runs  # imported after isolate(): nothing reads the real paths
    from hq.runners import FakeRunner, RunResult
    from hq.store import Store

    repo = sample_repo(root)
    project = {"repo": str(repo), "agent_tasks": True, "remote": "none"}
    if shutil.which("sandbox-exec"):
        project["test_command"] = "python3 -m unittest -q"
    projects = {"sample-app": project}
    store = Store(Path(os.environ["HQ_HOME"]), Path(os.environ["HQ_STATE"]))

    def agent(files: dict, summary: str) -> FakeRunner:
        def work(req):
            for name, text in files.items():
                (req.worktree / name).write_text(text)
            return RunResult("done", summary=summary, files_changed=list(files),
                             tests_run=["python3 -m unittest"], cost_usd=0.0)
        return FakeRunner(work)

    def show(card_id: int) -> None:
        c = store.get(card_id)
        fm = c.fm
        _say(f"   card #{card_id}: status={c.status}, needs={fm.get('needs') or '-'}, "
             f"tests={fm.get('tests') or '-'}, secret scan={fm.get('secret_scan') or '-'}")

    _say("HQ demo: a sample project, two agent cards, every gate. No model is called.\n")

    _say("1. Card #1, 'Add a subtract() helper'. The owner approves it and HQ runs the agent in its own")
    _say("   git worktree on branch hq/1, then runs the project's tests and a secret scan.")
    one = store.create("Add a subtract() helper", "sample-app", kind="agent")
    store.ready(one.id)
    runs.start(store, one.id, projects, detach=False, force=True, runner=agent(
        {"app.py": "def add(a, b):\n    return a + b\n\n\ndef subtract(a, b):\n    return a - b\n"},
        "Added subtract() next to add()."))
    show(one.id)
    _say("   The owner reads the result card and accepts: HQ merges into main in a temp worktree,")
    _say("   re-runs the checks on the merge, then moves main. The rating is given at the same time.")
    res = land.accept(store, one.id, projects, land.Rating(minutes_saved=10, usefulness=4))
    _say(f"   -> {res.how}, landed as {str(res.merged_sha)[:10]}")
    show(one.id)

    _say("\n2. Card #2, 'Add a config loader'. The agent pastes an API key into the code.")
    two = store.create("Add a config loader", "sample-app", kind="agent")
    store.ready(two.id)
    runs.start(store, two.id, projects, detach=False, force=True, runner=agent(
        {"config.py": f"API_KEY = '{FAKE_KEY}'\n"}, "Added config.py with the key inline."))
    show(two.id)
    try:
        land.accept(store, two.id, projects)
    except (land.Refusal, land.AcceptStopped) as e:
        _say(f"   accept refused: {e}")
    _say("   The owner rejects it with a note; --retry starts attempt 2 with that note in the prompt.")
    reject.reject(store, two.id, projects, reason="other", detach=False,
                  retry="Read the key from the API_KEY environment variable; never write it in code.",
                  runner=agent({"config.py": "import os\n\nAPI_KEY = os.environ.get('API_KEY', '')\n"},
                               "Reads API_KEY from the environment."))
    _say("   Attempt 2's net change is clean, but attempt 1's commit still holds the key, so merging")
    _say("   the branch would put it in main's history. HQ sees that and squashes the branch into one")
    _say("   clean commit before re-running every check (it never rewrites what a remote already has).")
    show(two.id)
    res = land.accept(store, two.id, projects, land.Rating(minutes_saved=5, usefulness=3))
    _say(f"   -> {res.how}, landed as {str(res.merged_sha)[:10]}")
    _say(f"   the key is nowhere in main's history: {FAKE_KEY not in _git(repo, 'log', '-p', 'main')}")

    _say("\n3. A week later card #1 turns out to be unwanted: hq revert undoes exactly that merge")
    _say("   with a revert commit (history is never rewritten), after the same checks.")
    res = land.revert(store, one.id, projects)
    show(one.id)
    _say(f"   main now: {_git(repo, 'log', '--oneline', '-4', 'main').replace(chr(10), ' | ')}")

    final = {c: store.get(c) for c in (one.id, two.id)}
    _say("\nThe board is plain Markdown files (an Obsidian Base shows them as a kanban):")
    for c in final.values():
        _say(f"   {c.path.name}: status={c.status}, outcome={c.fm.get('outcome')}")
    return {c.id: {"status": c.status, "outcome": c.fm.get("outcome")} for c in final.values()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hq.demo.run_demo")
    ap.add_argument("--keep", action="store_true", help="keep the temp folder")
    a = ap.parse_args(argv)
    root = Path(tempfile.mkdtemp(prefix="hq-demo-"))
    try:
        run(root)
    finally:
        if a.keep:
            _say(f"\nkept: {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
