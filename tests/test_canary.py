"""scripts/canary.py: break a change on purpose, see whether the tests notice."""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("canary", Path(__file__).parent.parent / "scripts" / "canary.py")
canary = importlib.util.module_from_spec(_spec)
sys.modules["canary"] = canary
_spec.loader.exec_module(canary)


def test_each_kind_of_break_gives_valid_python():
    src = ('def f(a, b):\n    é = "é" if a else ""\n    if a == 1 and b is not None:\n'
           '        return True\n    return (a) < b or a in b\n').encode()
    got = canary.breaks("m.py", src, set(range(1, 6)))
    assert {b.what for b in got} == {"condition flipped", "== became !=", "is not became is", "and became or",
                                     "True became False", "in became not in", "or became and"}
    for b in got:
        new = canary.apply(src, b)
        compile(new, "m.py", "exec")
        assert new != src


def test_only_changed_lines_are_broken():
    src = b"def f(a):\n    if a:\n        return True\n    return False\n"
    assert [b.line for b in canary.breaks("m.py", src, {4})] == [4]


def test_spread_covers_the_whole_change():
    assert canary.spread(list(range(3)), 8) == [0, 1, 2]
    assert canary.spread(list(range(100)), 4) == [0, 25, 50, 75]


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    (r / "tests").mkdir(parents=True)

    def commit(msg):
        for cmd in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg]):
            subprocess.run(["git", "-C", str(r), *cmd], check=True)

    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    (r / "m.py").write_text("X = 1\n")
    commit("one")
    subprocess.run(["git", "-C", str(r), "checkout", "-qb", "change"], check=True)
    (r / "m.py").write_text("X = 1\n\n\ndef big(n):\n    return n > 10\n\n\ndef small(n):\n    return n < 3\n")
    (r / "tests" / "test_m.py").write_text("import m\nassert True == True\nassert m.big(11) and not m.big(10)\n")
    commit("two")
    return r


@pytest.mark.usefixtures("stand_in_sandbox")
def test_a_caught_and_a_missed_break(repo):
    said = []
    cmd = f"PYTHONPATH=. '{sys.executable}' tests/test_m.py"
    assert canary.check(repo, "main", "change", cmd, 8, 60, said.append) == 1
    out = "\n".join(said)
    assert "caught  m.py:5" in out and "MISSED  m.py:9" in out and "1 of 2 breaks caught" in out
    assert "tests/test_m.py" not in out  # the tests themselves are never broken
    assert "n > 10" in (repo / "m.py").read_text()
    assert not subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True).stdout


@pytest.mark.usefixtures("stand_in_sandbox")
def test_failing_tests_stop_the_check(repo, capsys):
    assert canary.main(["--repo", str(repo), "--head", "change", "--tests", "exit 1"]) == 2
    assert "fail before anything is broken" in capsys.readouterr().err
