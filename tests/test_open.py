"""T19: hq open (hq/session.py) and hq reject --discard. Real git repos in tmp; the interactive
session is a fake launcher that edits the worktree the way the owner would."""

import json
import subprocess

import pytest

from hq import land, reject, review, runs, session, workspace
from test_accept import FAKE_KEY, cancel_on_disk, env, git, main_sha, run_card  # noqa: F401

SID = "sess-1234-abcd"


def dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def body(store, card_id):
    return store.get(card_id).body


def history(store, card_id):
    return body(store, card_id).split("## History", 1)[1]


def card_with_session(store, projects, files=None, **kw):
    card = run_card(store, projects, files or {"g.py": "y = 2\n"}, summary="AGENT-SUMMARY made g.py", **kw)
    store.update(store.get(card.id), lambda c: c.fm.__setitem__("session_id", SID))
    return store.get(card.id)


def edit(files: dict, calls: list | None = None):
    def launcher(cmd, cwd, env, started=None):
        if calls is not None:
            calls.append((cmd, cwd, env))
        for name, text in files.items():
            (cwd / name).write_text(text)
        return 0
    return launcher


def stale_marker(card_id, head="0" * 40, status="needs_you"):
    session.marker_path(card_id).parent.mkdir(parents=True, exist_ok=True)
    session.marker_path(card_id).write_text(json.dumps({"pid": dead_pid(), "head": head, "status": status,
                                                        "started": "2026-12-12T09:00:00"}))


# --------------------------------------------------------------------------- the main path

def test_edits_become_a_new_tested_attempt_and_the_session_is_resumed(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    old_head = card.get("tested_head_sha")
    monkeypatch.setattr(runs, "session_alive", lambda sid: sid == SID)
    calls = []
    res = session.open_card(store, card.id, projects, launcher=edit({"g.py": "y = 3\n"}, calls))
    cmd, cwd, env_ = calls[0]
    assert cmd == ["claude", "--resume", SID] and cwd == workspace.worktree_path(repo, card.id)
    assert env_["HQ_CARD"] == str(card.id)
    c = store.get(card.id)
    head = git(repo, "rev-parse", f"hq/{card.id}")
    assert res.action == "handed back" and res.attempt == 2 and res.head_sha == head != old_head
    assert c.status == "needs_you" and c.get("needs") == "result_review" and c.get("retries") == 2
    assert c.get("tested_head_sha") == head and c.get("secret_scan") == "clean"
    assert c.get("branch_base_sha") == main_sha(repo) and not c.get("open_session")
    assert "## Hand edits 2" in c.body and "edited by hand: attempt 2" in history(store, card.id)
    assert "edited by hand" in git(repo, "log", "-1", "--format=%s", f"hq/{card.id}")
    rec = json.loads((runs.run_dir(card.id) / "2.json").read_text())
    assert rec["mode"] == "open" and rec["head_sha"] == head and rec["previous_head"] == old_head
    assert not session.marker_path(card.id).exists()
    # the new attempt lands, not the old one
    land.accept(store, card.id, projects)
    assert git(repo, "show", "main:g.py") == "y = 3"


def test_hand_removing_a_secret_squashes_it_out_of_the_branch(env, monkeypatch):
    """S13: the hand-back folds the branch once the key is gone, so accept can land it."""
    store, projects, repo, _ = env
    card = card_with_session(store, projects, {"cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    monkeypatch.setattr(runs, "session_alive", lambda sid: sid == SID)
    session.open_card(store, card.id, projects, launcher=edit({"cfg.py": "import os\nKEY = os.environ['KEY']\n"}))
    c = store.get(card.id)
    assert "history: squashed 2 commits into one" in c.body and c.get("secret_scan") == "clean"
    assert c.get("tested_head_sha") == git(repo, "rev-parse", f"hq/{card.id}")
    land.accept(store, card.id, projects)
    assert FAKE_KEY not in git(repo, "log", "-p", "main")


def test_a_dead_session_opens_fresh_with_notes_and_last_summary_and_no_edits_change_nothing(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    store.update(card, lambda c: setattr(c, "body", "## Notes\n\nkeep it tiny\n\n" + c.body))
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)
    before = store.get(card.id)
    calls = []
    res = session.open_card(store, card.id, projects, launcher=edit({}, calls))
    cmd = calls[0][0]
    assert cmd[0] == "claude" and "--resume" not in cmd
    assert "keep it tiny" in cmd[1] and "AGENT-SUMMARY made g.py" in cmd[1] and "<previous-summary>" in cmd[1]
    c = store.get(card.id)
    assert res.action == "no edits"
    assert (c.status, c.get("needs"), c.get("retries"), c.get("tested_head_sha")) == \
        (before.status, before.get("needs"), before.get("retries"), before.get("tested_head_sha"))
    assert "fresh session" in history(store, card.id) and "closed with no edits" in history(store, card.id)
    assert not session.marker_path(card.id).exists()


def test_commits_made_inside_the_session_also_count_as_a_new_attempt(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)

    def commits(cmd, cwd, env_, *_):
        (cwd / "h.py").write_text("z = 1\n")
        git(cwd, "add", "h.py")
        git(cwd, "commit", "-q", "-m", "by hand")
        return 0
    res = session.open_card(store, card.id, projects, launcher=commits)
    c = store.get(card.id)
    assert res.action == "handed back" and c.get("tested_head_sha") == git(repo, "rev-parse", f"hq/{card.id}")
    assert c.get("retries") == 2


def test_the_checks_run_again_on_the_hand_edit_a_secret_blocks_accept(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    assert card.get("secret_scan") == "clean"
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)
    session.open_card(store, card.id, projects, launcher=edit({"cfg.py": f"KEY = '{FAKE_KEY}'\n"}))
    c = store.get(card.id)
    assert c.get("secret_scan") == "hit" and "checks failed" in history(store, card.id)
    old = main_sha(repo)
    with pytest.raises(land.HQError):
        land.accept(store, card.id, projects)
    assert main_sha(repo) == old


# --------------------------------------------------------------------------- the marker blocks

def test_while_open_accept_pr_reject_review_retry_and_cleanup_refuse(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)
    seen = {}

    def try_everything(cmd, cwd, env_, *_):
        hist = history(store, card.id)
        for name, call in {
            "accept": lambda: land.accept(store, card.id, projects),
            "pr": lambda: land.pr(store, card.id, {"demo": {**projects["demo"], "remote": "github"}}),
            "reject": lambda: reject.reject(store, card.id, projects),
            "discard": lambda: reject.reject(store, card.id, projects, discard=True),
            "retry": lambda: reject.reject(store, card.id, projects, retry="again"),
            "review": lambda: review.review_card(store, card.id, projects),
            "cleanup": lambda: workspace.cleanup(repo, card.id, projects["demo"]),
            "open": lambda: session.open_card(store, card.id, projects, launcher=edit({})),
        }.items():
            with pytest.raises(land.Refusal) as e:
                call()
            seen[name] = str(e.value)
        assert history(store, card.id) == hist  # refusals leave no History line
        assert cwd.exists() and store.get(card.id).status == "needs_you"
        return 0
    session.open_card(store, card.id, projects, launcher=try_everything)
    assert set(seen) == {"accept", "pr", "reject", "discard", "retry", "review", "cleanup", "open"}
    assert all("open" in v for v in seen.values())


def test_a_stale_marker_blocks_and_finish_hands_the_edits_back(env):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    wt = workspace.worktree_path(repo, card.id)
    (wt / "g.py").write_text("left behind\n")
    stale_marker(card.id, head=git(wt, "rev-parse", "HEAD"))
    with pytest.raises(land.Refusal, match=f"hq open {card.id} --finish"):
        land.accept(store, card.id, projects)
    with pytest.raises(land.Refusal, match="--discard"):
        reject.reject(store, card.id, projects)
    res = session.open_card(store, card.id, projects, finish_only=True, launcher=edit({}))
    assert res.action == "finished (stale)" and res.attempt == 2
    assert git(repo, "show", f"hq/{card.id}:g.py") == "left behind"
    assert not session.marker_path(card.id).exists()
    with pytest.raises(land.Refusal, match="no hq open session to finish"):
        session.open_card(store, card.id, projects, finish_only=True, launcher=edit({}))


def test_finish_without_a_stale_marker_and_a_live_second_open_refuse(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)

    def nested(cmd, cwd, env_, *_):
        with pytest.raises(land.Refusal, match="already open"):
            session.open_card(store, card.id, projects, launcher=edit({}))
        return 0
    session.open_card(store, card.id, projects, launcher=nested)


# --------------------------------------------------------------------------- reject --discard

def test_discard_throws_away_a_stale_sessions_edits_and_keeps_the_branch(env):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    wt = workspace.worktree_path(repo, card.id)
    tip = git(repo, "rev-parse", f"hq/{card.id}")
    (wt / "g.py").write_text("unwanted\n")
    (wt / "scratch.txt").write_text("junk\n")
    stale_marker(card.id, head=tip)
    res = reject.reject(store, card.id, projects, reason="other", discard=True)
    c = store.get(card.id)
    assert res.action == "rejected" and c.status == "cancelled" and not wt.exists()
    assert git(repo, "rev-parse", f"hq/{card.id}") == tip
    assert "discarding 2 uncommitted file(s) with hq reject --discard: g.py, scratch.txt" in history(store, card.id)
    assert not session.marker_path(card.id).exists()


def test_without_discard_uncommitted_edits_still_stop_reject(env):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    wt = workspace.worktree_path(repo, card.id)
    (wt / "g.py").write_text("hand edit\n")
    with pytest.raises(land.HQError, match=f"hq reject {card.id} --discard"):
        reject.reject(store, card.id, projects)
    assert (wt / "g.py").read_text() == "hand edit\n" and store.get(card.id).status == "needs_you"


def test_discard_does_not_go_with_retry(env):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    with pytest.raises(land.Refusal, match="plain reject"):
        reject.reject(store, card.id, projects, retry="x", discard=True)


# --------------------------------------------------------------------------- refusals and races

def test_human_consult_running_and_done_cards_cannot_be_opened(env):
    store, projects, repo, _ = env
    human = store.create("call the bank", "demo", kind="human")
    with pytest.raises(land.Refusal, match="human card"):
        session.open_card(store, human.id, projects, launcher=edit({}))
    consult = store.create("what is the edge", "demo", kind="consult")
    with pytest.raises(land.Refusal, match="consult card"):
        session.open_card(store, consult.id, projects, launcher=edit({}))
    card = card_with_session(store, projects)
    land.accept(store, card.id, projects)
    with pytest.raises(land.Refusal, match="landed"):
        session.open_card(store, card.id, projects, launcher=edit({}))
    assert not session.marker_path(card.id).exists()


def test_a_phone_cancel_during_the_session_keeps_the_edits_but_the_cancel_stands(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)

    def cancel_then_edit(cmd, cwd, env_, *_):
        cancel_on_disk(store, card.id)
        (cwd / "g.py").write_text("y = 9\n")
        return 0
    res = session.open_card(store, card.id, projects, launcher=cancel_then_edit)
    c = store.get(card.id)
    assert c.status == "cancelled" and res.attempt == 2
    assert git(repo, "show", f"hq/{card.id}:g.py") == "y = 9"
    assert "the card stays cancelled" in history(store, card.id)
    assert not session.marker_path(card.id).exists()


def test_a_worktree_left_on_another_branch_keeps_the_marker_and_changes_nothing(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)

    def switch(cmd, cwd, env_, *_):
        git(cwd, "checkout", "-q", "-b", "elsewhere")
        (cwd / "g.py").write_text("y = 5\n")
        return 0
    with pytest.raises(land.HQError, match="not on hq/"):
        session.open_card(store, card.id, projects, launcher=switch)
    assert session.marker_path(card.id).exists()  # now stale: commands keep refusing
    assert store.get(card.id).get("retries") == 1
    assert (workspace.worktree_path(repo, card.id) / "g.py").read_text() == "y = 5\n"


# --------------------------------------------------------------------------- review fixes

def test_hq_killed_alone_with_the_session_still_running_counts_as_open(env):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    wt = workspace.worktree_path(repo, card.id)
    (wt / "g.py").write_text("still being edited\n")
    child = subprocess.Popen(["sleep", "30"])
    try:
        session.marker_path(card.id).parent.mkdir(parents=True, exist_ok=True)
        session.marker_path(card.id).write_text(json.dumps({"pid": dead_pid(), "child": child.pid,
                                                            "head": "0" * 40, "status": "needs_you"}))
        with pytest.raises(land.Refusal, match="open in an hq open session"):
            reject.reject(store, card.id, projects, discard=True)
        assert (wt / "g.py").read_text() == "still being edited\n"
    finally:
        child.kill()
        child.wait()


def test_the_real_launcher_records_the_session_pid_in_the_marker(tmp_path):
    seen = []
    code = session.launch(["true"], tmp_path, {}, seen.append)
    assert code == 0 and len(seen) == 1 and isinstance(seen[0], int)


def test_discard_refuses_when_the_worktree_is_off_its_branch(env):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    wt = workspace.worktree_path(repo, card.id)
    git(wt, "checkout", "-q", "--detach")
    (wt / "h.py").write_text("hand commit\n")
    git(wt, "add", "h.py")
    git(wt, "commit", "-q", "-m", "detached hand commit")
    (wt / "g.py").write_text("dirty\n")
    stale_marker(card.id)
    with pytest.raises(land.HQError, match="not on hq/"):
        reject.reject(store, card.id, projects, discard=True)
    assert wt.exists() and store.get(card.id).status == "needs_you"
    assert session.marker_path(card.id).exists()


def test_a_phone_move_before_discard_throws_nothing_away(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    wt = workspace.worktree_path(repo, card.id)
    (wt / "g.py").write_text("keep me\n")
    real = session._check_worktree

    def check_then_phone(*a, **kw):
        real(*a, **kw)
        cancel_on_disk(store, card.id)
    monkeypatch.setattr(session, "_check_worktree", check_then_phone)
    with pytest.raises(land.HQError, match="nothing was discarded"):
        reject.reject(store, card.id, projects, discard=True)
    assert (wt / "g.py").read_text() == "keep me\n" and store.get(card.id).status == "cancelled"


def test_a_failed_cleanup_keeps_the_stale_marker(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    (workspace.worktree_path(repo, card.id) / "g.py").write_text("x\n")
    stale_marker(card.id)
    monkeypatch.setattr(workspace, "remove", lambda *a, **kw: None)  # the worktree survives
    with pytest.raises(land.HQError, match="could not remove"):
        reject.reject(store, card.id, projects, discard=True)
    assert session.marker_path(card.id).exists()


def test_a_commit_made_before_opening_is_handed_back_even_with_no_session_edits(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    wt = workspace.worktree_path(repo, card.id)
    (wt / "h.py").write_text("fix\n")
    git(wt, "add", "h.py")
    git(wt, "commit", "-q", "-m", "committed by hand before hq open")
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)
    res = session.open_card(store, card.id, projects, launcher=edit({}))
    assert res.action == "handed back" and store.get(card.id).get("tested_head_sha") == git(wt, "rev-parse", "HEAD")


def test_a_replayed_finish_does_not_record_the_attempt_twice(env, monkeypatch):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    monkeypatch.setattr(runs, "session_alive", lambda sid: False)
    session.open_card(store, card.id, projects, launcher=edit({"g.py": "y = 4\n"}))
    stale_marker(card.id)  # as if hq died after the card write, before removing the marker
    res = session.open_card(store, card.id, projects, finish_only=True, launcher=edit({}))
    c = store.get(card.id)
    assert res.action == "finished (stale)" and c.get("retries") == 2 and c.body.count("## Hand edits") == 1


def test_a_marker_that_is_not_an_object_still_blocks(env):
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    session.marker_path(card.id).parent.mkdir(parents=True, exist_ok=True)
    session.marker_path(card.id).write_text("null")
    with pytest.raises(land.Refusal, match="ended without handing back"):
        land.accept(store, card.id, projects)


def test_ctrl_c_during_the_hand_back_says_how_to_finish_and_keeps_the_marker(env, monkeypatch, capsys):
    """The owner pressed Ctrl-C while the silent checks ran: say what's happening, and on
    Ctrl-C leave the marker for hq open --finish instead of a bare traceback."""
    store, projects, repo, _ = env
    card = card_with_session(store, projects)
    real = session.finish
    monkeypatch.setattr(session, "finish", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(SystemExit) as e:
        session.open_card(store, card.id, projects, launcher=edit({"g.py": "y = 3\n"}))
    out = capsys.readouterr().out
    assert e.value.code == 130 and "handing #" in out and f"hq open {card.id} --finish" in out
    assert session.marker_path(card.id).exists()
    m = json.loads(session.marker_path(card.id).read_text())  # hq has exited by now (in a real run)
    m["pid"] = m["child"] = dead_pid()
    session.marker_path(card.id).write_text(json.dumps(m))
    monkeypatch.setattr(session, "finish", real)
    res = session.open_card(store, card.id, projects, finish_only=True, launcher=edit({}))
    assert res.action == "finished (stale)" and res.attempt == 2
