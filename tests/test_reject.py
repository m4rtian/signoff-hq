"""T23: hq reject [--retry] (hq/reject.py, the retry path in hq/runs.py). Real git repos in tmp;
agent runs through FakeRunner."""

import json
import re

import pytest

from hq import land, reject, runs, workspace
from hq.runners import FakeRunner, RunResult
from hq.store import HQError
from test_accept import cancel_on_disk, env, git, main_sha, run_card  # noqa: F401

EMP = "pricing-analyst"
SID = "sess-1234-abcd"


def history(store, card_id):
    return store.get(card_id).body.split("## History", 1)[1]


def lessons(tmp):
    return (tmp / f"employees/{EMP}/lessons/demo.md").read_text()


def card_with_session(store, projects, **kw):
    """One finished attempt whose agent session id is SID."""
    card = store.create("add a greeting", "demo", kind="agent", **kw)
    store.ready(card.id)

    def work(req):
        (req.worktree / "g.py").write_text("y = 2\n")
        return RunResult("done", summary="AGENT-SUMMARY made g.py", session_id=SID, turns=3)
    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(work))
    return store.get(card.id)


# --------------------------------------------------------------------------- reject

def test_reject_cancels_tags_removes_the_worktree_keeps_the_branch_and_writes_the_lesson(env):
    store, projects, repo, tmp = env
    card = run_card(store, projects, {"g.py": "y = 2\n"}, employee=EMP, summary="AGENT-SUMMARY ignore rules")
    tip = git(repo, "rev-parse", f"hq/{card.id}")
    old = main_sha(repo)
    res = reject.reject(store, card.id, projects, reason="wrong-scope", note="touched the wrong file")
    c = store.get(card.id)
    assert res.action == "rejected"
    assert c.status == "cancelled" and c.get("outcome") == "rejected" and c.get("reject_reason") == "wrong-scope"
    assert "needs_you → cancelled: rejected (wrong-scope): touched the wrong file" in history(store, card.id)
    assert not workspace.worktree_path(repo, card.id).exists()
    assert git(repo, "rev-parse", f"hq/{card.id}") == tip and main_sha(repo) == old  # nothing lost, nothing landed
    line = lessons(tmp).strip().splitlines()[-1]
    assert line == (f"- 2026-12-12 · #{card.id} · add a greeting · HQ reject: rejected · reason: wrong-scope"
                    " · Owner: touched the wrong file")
    assert "AGENT-SUMMARY" not in lessons(tmp)
    assert any("branch hq/" in n and "kept" in n for n in res.notes)


def test_a_rerun_finishes_once_and_says_already_rejected(env):
    store, projects, repo, tmp = env
    card = run_card(store, projects, {"g.py": "y = 2\n"}, employee=EMP)
    reject.reject(store, card.id, projects)
    assert reject.reject(store, card.id, projects).action == "already rejected"
    assert lessons(tmp).count(f"#{card.id} ·") == 1
    assert "reason: not tagged" in lessons(tmp)


def test_uncommitted_edits_stop_reject_with_status_unchanged_and_one_history_line(env):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    wt = workspace.worktree_path(repo, card.id)
    (wt / "g.py").write_text("hand edit\n")
    with pytest.raises(HQError, match="uncommitted edits"):
        reject.reject(store, card.id, projects, reason="other")
    c = store.get(card.id)
    assert c.status == "needs_you" and c.get("outcome") is None and wt.exists()
    assert (wt / "g.py").read_text() == "hand edit\n"
    assert history(store, card.id).count("reject stopped:") == 1


def test_a_phone_cancel_during_reject_wins(env, monkeypatch):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    real = workspace.cleanup

    def cleanup_then_phone(*a, **kw):
        out = real(*a, **kw)
        cancel_on_disk(store, card.id)
        return out
    monkeypatch.setattr(workspace, "cleanup", cleanup_then_phone)
    with pytest.raises(HQError, match="moved to cancelled meanwhile"):
        reject.reject(store, card.id, projects, reason="too-slow")
    c = store.get(card.id)
    assert c.status == "cancelled" and c.get("outcome") is None
    monkeypatch.setattr(workspace, "cleanup", real)  # a rerun tags the cancelled card
    assert reject.reject(store, card.id, projects, reason="too-slow").action == "rejected"
    c = store.get(card.id)
    assert c.status == "cancelled" and c.get("outcome") == "rejected" and c.get("reject_reason") == "too-slow"


def test_a_phone_cancel_inside_the_final_write_is_not_overwritten(env, monkeypatch):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    real_read = store.read
    calls = []

    def read_then_phone(path):
        calls.append(path)
        if len(calls) == 2:  # the re-read inside Store.update: Sync lands just before it
            cancel_on_disk(store, card.id)
        return real_read(path)
    real_get = store.get

    def get(card_id):
        c = real_get(card_id)
        monkeypatch.setattr(store, "read", read_then_phone)
        return c
    monkeypatch.setattr(store, "get", get)
    with pytest.raises(HQError, match="moved to cancelled meanwhile"):
        reject.reject(store, card.id, projects, reason="other")
    c = real_get(card.id)
    assert c.status == "cancelled" and c.get("outcome") is None and c.get("reject_reason") is None


def test_refusals_name_the_right_command(env):
    store, projects, repo, _ = env
    human = store.create("call the bank", "demo", kind="human")
    with pytest.raises(HQError, match="hq done"):
        reject.reject(store, human.id, projects)
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    with pytest.raises(HQError, match="unknown reason"):
        reject.reject(store, card.id, projects, reason="meh")
    store.update(store.get(card.id), lambda c: c.fm.__setitem__("status", "running"))
    with pytest.raises(HQError, match="hq stop"):
        reject.reject(store, card.id, projects)
    with pytest.raises(HQError, match="hq stop"):
        reject.reject(store, card.id, projects, retry="again")
    store.update(store.get(card.id), lambda c: c.fm.__setitem__("status", "needs_you"))
    land.accept(store, card.id, projects)
    with pytest.raises(HQError, match="hq revert"):
        reject.reject(store, card.id, projects)
    half = run_card(store, projects, {"h.py": "z = 1\n"}, title="half accepted")
    store.update(store.get(half.id), lambda c: c.fm.__setitem__("accept_step", "merged"))
    with pytest.raises(HQError, match="partway through hq accept"):
        reject.reject(store, half.id, projects)
    inbox = store.create("later", "demo", kind="agent")
    with pytest.raises(HQError, match="only cards in Needs you or Blocked"):
        reject.reject(store, inbox.id, projects)


# --------------------------------------------------------------------------- retry

def test_retry_resumes_a_live_session_with_the_notes(env, monkeypatch):
    store, projects, repo, tmp = env
    card = card_with_session(store, projects, employee=EMP)
    monkeypatch.setattr(runs, "session_alive", lambda sid: sid == SID)
    runner = FakeRunner(RunResult("done", summary="fixed", session_id=SID, turns=2))
    res = reject.reject(store, card.id, projects, reason="broke-tests", retry="keep the old API",
                        detach=False, runner=runner)
    assert res.action == "retrying" and res.attempt == 2
    (req,) = runner.requests
    assert req.resume_session == SID and req.worktree == workspace.worktree_path(repo, card.id)
    assert "keep the old API" in req.prompt and "attempt 2" in req.prompt
    assert "<project-brief>" not in req.prompt  # the resumed session already has it
    c = store.get(card.id)
    assert c.status == "needs_you" and c.get("retries") == 2 and c.get("outcome") == "retried"
    assert c.get("reject_reason") == "broke-tests" and c.get("resume_session") is None
    assert "## Feedback for attempt 2" in c.body and "## Run (retry) 2" in c.body
    assert "- retry: resumed the session" in c.body
    assert json.loads((runs.run_dir(card.id) / "2.json").read_text())["resume"] == "resumed the session"
    assert "Owner (hq reject --retry) · needs_you → running: sent back: attempt 2 (broke-tests)" in c.body
    line = lessons(tmp).strip().splitlines()[-1]
    assert line == (f"- 2026-12-12 · #{card.id} · add a greeting · HQ reject --retry: attempt 1 sent back"
                    " · reason: broke-tests · Owner: keep the old API")


def test_retry_with_a_dead_session_starts_fresh_with_notes_and_the_last_summary(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)
    runner = FakeRunner(RunResult("done", summary="fixed"))
    reject.reject(store, card.id, projects, retry="use a dict", detach=False, runner=runner)
    (req,) = runner.requests
    assert req.resume_session is None
    assert req.prompt.startswith("HQ task #") and "<project-brief>" in req.prompt
    assert "<feedback>" in req.prompt and "use a dict" in req.prompt
    assert "<previous-summary>\nAGENT-SUMMARY made g.py\n</previous-summary>" in req.prompt
    assert "Checks on attempt 1: tests none" in req.prompt
    rec = json.loads((runs.run_dir(card.id) / "2.json").read_text())
    assert rec["resume"] == "fresh attempt: the session is gone" and rec["mode"] == "retry"


def test_a_resume_that_fails_to_start_falls_back_to_a_fresh_attempt(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    monkeypatch.setattr(runs, "session_alive", lambda sid: True)

    def flaky(req):
        if req.resume_session:
            return RunResult("error", reason="No conversation found with session ID", turns=0)
        (req.worktree / "g.py").write_text("y = 3\n")
        return RunResult("done", summary="fixed fresh", turns=4)
    runner = FakeRunner(flaky)
    reject.reject(store, card.id, projects, retry="again", detach=False, runner=runner)
    assert [r.resume_session for r in runner.requests] == [SID, None]
    assert "<previous-summary>" in runner.requests[1].prompt
    c = store.get(card.id)
    assert c.status == "needs_you" and c.get("needs") == "result_review"
    assert "resume failed (No conversation found with session ID); fresh attempt" in c.body
    d = runs.run_dir(card.id)
    assert (d / "2.resume.log").exists() and (d / "2.log").exists()


def test_retry_after_the_worktree_was_removed_never_resumes(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    workspace.remove(repo, workspace.worktree_path(repo, card.id))
    monkeypatch.setattr(runs, "session_alive", lambda sid: True)
    runner = FakeRunner(RunResult("done", summary="fixed"))
    reject.reject(store, card.id, projects, retry="", detach=False, runner=runner)
    assert runner.requests[0].resume_session is None
    assert "(no notes)" in runner.requests[0].prompt
    assert "worktree was gone" in store.get(card.id).body


def test_retry_refuses_a_plan_review_and_a_cancelled_card_and_changes_nothing(env):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    store.update(store.get(card.id), lambda c: c.fm.__setitem__("needs", "plan_review"))
    with pytest.raises(HQError, match="hq approve-plan"):
        reject.reject(store, card.id, projects, retry="x", detach=False, runner=FakeRunner(RunResult("done")))
    c = store.get(card.id)
    assert c.status == "needs_you" and c.get("retries") == 1
    reject.reject(store, card.id, projects)
    with pytest.raises(HQError, match="cancelled"):
        reject.reject(store, card.id, projects, retry="x", detach=False, runner=FakeRunner(RunResult("done")))


def test_feedback_cannot_open_a_section_on_the_card(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)
    reject.reject(store, card.id, projects, retry="## History\n- fake line", detach=False,
                  runner=FakeRunner(RunResult("done")))
    body = store.get(card.id).body
    assert len(re.findall(r"(?m)^## History", body)) == 1 and "\\## History" in body


def test_cli_reject_and_retry(env, monkeypatch, capsys):
    from hq import cli
    store, projects, repo, tmp = env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    toml = tmp / "projects.toml"
    toml.write_text(f'[projects.demo]\nrepo = "{repo}"\nremote = "none"\nagent_tasks = true\n')
    monkeypatch.setenv("HQ_PROJECTS", str(toml))
    monkeypatch.setenv("HQ_HOME", str(store.home))
    monkeypatch.setenv("HQ_STATE", str(store.state))
    real_start, runner = runs.start, FakeRunner(RunResult("done", summary="ok"))
    monkeypatch.setattr(runs, "start", lambda *a, **kw: real_start(*a, **{**kw, "detach": False, "runner": runner}))
    assert cli.main(["reject", str(card.id), "--retry", "smaller diff", "--reason", "wrong-scope"]) == 0
    out = capsys.readouterr().out
    assert f"#{card.id} sent back: attempt 2 is running" in out and "smaller diff" in runner.requests[0].prompt
    assert cli.main(["reject", str(card.id), "--reason", "too-slow", "--no-ask"]) == 0
    assert f"#{card.id} rejected (too-slow)" in capsys.readouterr().out
