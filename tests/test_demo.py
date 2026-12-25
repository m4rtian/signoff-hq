"""T10: the public demo runs the whole loop with no private repo, board or vault access."""
import os

import pytest

from hq.demo import run_demo


@pytest.mark.usefixtures("stand_in_sandbox")
def test_demo_runs_the_loop_inside_its_own_folder(tmp_path, monkeypatch):
    home = tmp_path / "home"  # defaults like ~/vault/hq resolve here if anything leaks
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HQ_NOTIFY", "0")
    for name in run_demo.HQ_PATHS:
        monkeypatch.setenv(name, "/nonexistent/should-be-overridden")
    root = tmp_path / "demo"
    root.mkdir()
    final = run_demo.run(root)
    assert final == {1: {"status": "done", "outcome": "reverted"}, 2: {"status": "done", "outcome": "accepted"}}
    assert all(os.environ[n].startswith(str(root)) for n in run_demo.HQ_PATHS)
    assert list(home.iterdir()) == []  # nothing written under the (fake) home: no vault, no state
