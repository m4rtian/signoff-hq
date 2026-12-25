from pathlib import Path

import pytest

from hq import doctor


def test_leftover_worktrees_are_flagged(tmp_path):
    wt = tmp_path / "wt"
    (wt / "pricing-app-4").mkdir(parents=True)
    (wt / "pricing-app-9").mkdir()
    checks = {c.name: c for c in doctor.check_disk({4}, worktrees=wt)}
    assert checks["worktrees"].level == "warn" and "pricing-app-9" in checks["worktrees"].detail
    assert "pricing-app-4" not in checks["worktrees"].detail


def test_config_flags_missing_repo_and_agent_project_without_repo(tmp_path):
    p = tmp_path / "projects.toml"
    p.write_text('[projects.a]\nrepo = "/nope/a"\n[projects.b]\nagent_tasks = true\n')
    (tmp_path / "hq" / "tasks").mkdir(parents=True)
    checks = doctor.check_config(p, tmp_path / "roster.yaml", tmp_path / "hq")
    levels = {c.name: c.level for c in checks}
    assert levels["project a"] == "warn" and levels["project b"] == "fail"
    assert levels["roster.yaml"] == "warn" and levels["vault"] == "ok"


def test_config_flags_consult_project_without_repo(tmp_path):
    p = tmp_path / "projects.toml"
    p.write_text('[projects.c]\nconsult_tasks = true\n')
    (tmp_path / "hq" / "tasks").mkdir(parents=True)
    checks = doctor.check_config(p, tmp_path / "roster.yaml", tmp_path / "hq")
    assert [(c.level, c.detail) for c in checks if c.name == "project c"] == [
        ("fail", "takes consult tasks but has no repo")]


def test_missing_tool_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(doctor, "_run", lambda cmd, timeout=10: (127, "not installed"))
    checks = {c.name: c for c in doctor.check_tools()}
    assert checks["git"].level == "fail" and checks["codex"].level == "warn"


def test_save_and_flags_round_trip(tmp_path):
    from hq.notes import doctor_flags
    doctor.save([doctor.Check("ok", "git", "2.4"), doctor.Check("warn", "disk", "5 GB free")], tmp_path)
    assert doctor_flags(doctor.load(tmp_path)) == ["disk: 5 GB free"]
    assert "has not run" in doctor_flags(None)[0]


@pytest.mark.parametrize("version,old", [("2.1.313 (Claude Code)", True), ("2.1.314 (Claude Code)", False),
                                         ("3.0.0", False), ("unreadable", True)])
def test_an_old_claude_fails_the_check(version, old):
    assert doctor.claude_too_old(version) is old
