"""hq run queues a ready card while another card runs; the finishing worker starts it (task #14)."""

import argparse
import re

import pytest

from hq import cli, runs
from hq.runners import FakeRunner, RunResult
from test_runs import ready_card, setup  # noqa: F401


def make_running(store, card):
    store.update(store.get(card.id), lambda c: store.set_status(c, "running"))


def test_run_while_another_runs_queues_the_card_fifo(setup):
    store, projects, _ = setup
    busy, first, second = ready_card(store, title="busy"), ready_card(store, title="a"), ready_card(store, title="b")
    make_running(store, busy)
    with pytest.raises(runs.Busy):  # without queue=True the refusal stands (approve-plan, retry)
        runs.start(store, first.id, projects, detach=False, runner=FakeRunner(RunResult("done")))
    assert runs.start(store, second.id, projects, queue=True) == 0
    assert runs.start(store, first.id, projects, queue=True, plan=True) == 0
    assert runs.start(store, second.id, projects, queue=True) == 0  # queuing again keeps its place
    q = runs.queued_cards(store.load_all())
    assert [c.id for c in q] == [second.id, first.id]
    assert all(c.status == "ready" for c in q) and q[1].get("queued_plan") is True
    assert "queued (plan only)" in store.get(first.id).body
    assert " queued " in cli.card_line(store.get(first.id))


def test_queued_card_starts_after_the_current_run(setup):
    store, projects, _ = setup
    current, queued = ready_card(store, title="current"), ready_card(store, title="queued")
    order = []

    def work(req):
        order.append(req.card_id)
        if req.card_id == current.id:  # hq run on the second card while the first one runs
            assert runs.start(store, queued.id, projects, queue=True) == 0
        return RunResult("done", summary=f"did {req.card_id}")

    runs.start(store, current.id, projects, detach=False, runner=FakeRunner(work))
    assert order == [current.id, queued.id]
    assert store.get(current.id).get("needs") == "result_review"
    q = store.get(queued.id)
    assert q.status == "needs_you" and q.get("needs") == "result_review"
    assert q.get("queued") is None and "(from the queue)" in q.body
    assert runs.queued_cards(store.load_all()) == []


def test_queued_card_that_fails_preflight_is_not_started_and_stays_ready(setup):
    store, projects, repo = setup
    projects["other"] = {"repo": str(repo), "agent_tasks": True}
    current = ready_card(store, title="current", project="other")
    bad, good = ready_card(store, title="bad"), ready_card(store, title="good", project="other")
    order = []

    def work(req):
        order.append(req.card_id)
        if req.card_id == current.id:
            runs.start(store, bad.id, projects, queue=True)
            runs.start(store, good.id, projects, queue=True)
            projects["demo"]["agent_tasks"] = False  # bad's project stops taking runs meanwhile
        return RunResult("done", summary="ok")

    runs.start(store, current.id, projects, detach=False, runner=FakeRunner(work))
    assert order == [current.id, good.id]  # bad was skipped, the next queued card ran
    b = store.get(bad.id)
    assert b.status == "ready" and b.get("queued") is None
    assert "not started from the queue" in b.body and "doesn't take agent runs" in b.body
    assert store.get(good.id).status == "needs_you"


def test_stop_does_not_start_the_queue(setup):
    store, projects, _ = setup
    current, queued = ready_card(store, title="current"), ready_card(store, title="queued")
    order = []

    def work(req):
        order.append(req.card_id)
        if req.card_id == current.id:
            runs.start(store, queued.id, projects, queue=True)
            runs.pid_file(current.id).unlink()  # the in-process worker's pid is pytest's own
            runs.stop(store, current.id)  # The owner stops the run: nothing is published
        return RunResult("done", summary="ok")

    runs.start(store, current.id, projects, detach=False, runner=FakeRunner(work))
    assert order == [current.id]
    assert store.get(current.id).get("needs") == "interrupted"
    q = store.get(queued.id)
    assert q.status == "ready" and q.get("queued") == 1  # still queued for hq run --next


def test_leaving_ready_leaves_the_queue(setup):
    store, projects, _ = setup
    busy, card = ready_card(store, title="busy"), ready_card(store, title="queued")
    make_running(store, busy)
    runs.start(store, card.id, projects, queue=True)
    store.update(store.get(card.id), lambda c: store.set_status(c, "inbox"))
    assert store.get(card.id).get("queued") is None


def test_run_next_prefers_the_queue(setup, monkeypatch):
    store, projects, _ = setup
    early, queued, busy = ready_card(store, title="early"), ready_card(store, title="queued"), ready_card(store, title="busy")
    make_running(store, busy)
    runs.start(store, queued.id, projects, queue=True, plan=True)
    store.update(store.get(busy.id), lambda c: store.set_status(c, "needs_you", needs="interrupted"))
    started = {}
    monkeypatch.setattr(cli, "load_projects", lambda: projects)
    monkeypatch.setattr(runs, "start", lambda s, cid, p, **kw: started.update(cid=cid, kw=kw) or 1)
    cli.cmd_run(store, argparse.Namespace(next=True, id=None, force=False, plan=False))
    assert started["cid"] == queued.id != early.id and started["kw"]["plan"] is True


# --------------------------------------------------------------------------- task #17: board and daily note

def test_board_and_daily_note_show_queued_cards_with_their_place(setup, monkeypatch, capsys):
    from datetime import date

    from hq import notes
    store, projects, _ = setup
    busy, first, second = ready_card(store, title="busy"), ready_card(store, title="first"), ready_card(store, title="second")
    other = ready_card(store, title="just ready")
    make_running(store, busy)
    runs.start(store, second.id, projects, queue=True)
    runs.start(store, first.id, projects, queue=True)
    monkeypatch.setattr(cli, "merged_hints", lambda cards: set())

    cli.cmd_board(store, argparse.Namespace())
    out = capsys.readouterr().out
    assert "QUEUED (2)" in out
    assert out.index("RUNNING (1)") < out.index(f"#{busy.id} busy") < out.index("QUEUED (2)") \
        < out.index(f"1. #{second.id} second") < out.index(f"2. #{first.id} first") < out.index("NEEDS_YOU")
    assert "READY (1)" in out and f"#{other.id} just ready" in out  # queued cards are not listed twice

    s = notes.summarize(store.load_all(), date(2026, 12, 15))
    today = notes.render_today(s, date(2026, 12, 15), "", None)
    assert "QUEUED (2)" in today and today.index("RUNNING") < today.index("QUEUED (2)")
    assert f"1. #{second.id} second" in today and f"2. #{first.id} first" in today
    daily = notes.render_daily(s, date(2026, 12, 15), "", None)
    assert "## Queued (2)" in daily and daily.index("## Running") < daily.index("## Queued (2)") < daily.index("## Due")
    assert f"- 1. [[{store.get(second.id).path.stem}|#{second.id} second]]" in daily
    agent_ready = daily.split("## Agent cards in Ready")[1].split("##")[0]
    assert "just ready" in agent_ready and "first" not in agent_ready


def test_board_and_daily_note_show_nothing_when_the_queue_is_empty(setup, monkeypatch, capsys):
    from datetime import date

    from hq import notes
    store, projects, _ = setup
    make_running(store, ready_card(store, title="busy"))
    ready_card(store, title="just ready")
    monkeypatch.setattr(cli, "merged_hints", lambda cards: set())
    cli.cmd_board(store, argparse.Namespace())
    assert "QUEUED" not in capsys.readouterr().out
    s = notes.summarize(store.load_all(), date(2026, 12, 15))
    assert "QUEUED" not in notes.render_today(s, date(2026, 12, 15), "", None)
    assert "Queued" not in notes.render_daily(s, date(2026, 12, 15), "", None)


# --- found by the Codex review of #14 (2026-12-18) ---

def move_in_obsidian(store, card_id, new):
    p = store.get(card_id).path
    p.write_text(re.sub(r"(?m)^status: .*$", f"status: {new}", p.read_text(), count=1))
    store.sync()


def test_a_card_withdrawn_in_obsidian_leaves_the_queue_for_good(setup):
    store, projects, _ = setup
    busy, card = ready_card(store, title="busy"), ready_card(store, title="a")
    make_running(store, busy)
    runs.start(store, card.id, projects, queue=True, plan=True, force=True)
    move_in_obsidian(store, card.id, "inbox")
    assert store.get(card.id).get("queued") is None
    move_in_obsidian(store, card.id, "ready")
    c = store.get(card.id)
    assert c.status == "ready" and runs.queued_cards(store.load_all()) == []
    assert not any(c.get(k) for k in runs.QUEUE_FIELDS)


@pytest.mark.parametrize("requeue", [False, True])
def test_a_card_withdrawn_before_the_claim_does_not_run_on_the_old_request(setup, monkeypatch, requeue):
    store, projects, _ = setup
    busy, card, other = (ready_card(store, title=t) for t in ("busy", "a", "b"))
    make_running(store, busy)
    runs.start(store, card.id, projects, queue=True, plan=True)
    runs.start(store, other.id, projects, queue=True)
    store.update(store.get(busy.id), lambda c: store.set_status(c, "done"))
    real, moved = runs.start, []

    def start(store_, card_id, *args, **kw):
        if not moved:  # between start_next picking the card and start taking the lock
            moved.append(card_id)
            for s in ("inbox", "ready"):
                store.update(store.get(card_id), lambda c: store.set_status(c, s))
            if requeue:  # asked for again, now as a normal run
                store.update(store.get(card_id), lambda c: c.fm.update(queued=1, queued_plan=None))
        return real(store_, card_id, *args, **kw)

    monkeypatch.setattr(runs, "start", start)
    runner = FakeRunner(RunResult("done", summary="ok"))
    assert runs.start_next(store, projects, runner=runner, detach=False) == (card.id if requeue else other.id)
    ran = [(r.card_id, bool(r.plan_mode)) for r in runner.requests]
    assert ran == ([(card.id, False), (other.id, False)] if requeue else [(other.id, False)])


def test_the_next_card_uses_the_projects_file_as_it_is_now(setup):
    store, projects, _ = setup
    current, queued = ready_card(store, title="current"), ready_card(store, title="queued")
    store.update(store.get(current.id), lambda c: (store.set_status(c, "running"), c.fm.update(retries=1)))
    runs.start(store, queued.id, projects, queue=True)
    runner = FakeRunner(RunResult("done", summary="ok"))
    now = {"demo": {"agent_tasks": True}}  # repo removed while the first card ran
    runs.run_worker(store, current.id, 1, projects, runner, detach=False, reload=lambda: now)
    assert [r.card_id for r in runner.requests] == [current.id]
    q = store.get(queued.id)
    assert q.status == "ready" and q.get("queued") is None and "has no repo" in q.body


def test_a_project_that_lost_its_repo_never_leaves_the_card_running(setup):
    store, _, _ = setup
    card = ready_card(store)
    store.update(store.get(card.id), lambda c: (store.set_status(c, "running"), c.fm.update(retries=1)))
    runs.run_worker(store, card.id, 1, {"demo": {"agent_tasks": True}}, FakeRunner(RunResult("done")))
    c = store.get(card.id)
    assert c.status == "needs_you" and "has no repo" in c.body


def test_run_reports_a_card_that_already_left_the_queue(setup, monkeypatch, capsys):
    store, projects, _ = setup
    card = ready_card(store)
    monkeypatch.setattr(cli, "load_projects", lambda: projects)
    monkeypatch.setattr(runs, "start", lambda *a, **k: 0)  # queued, then taken by the finishing worker
    cli.cmd_run(store, argparse.Namespace(id=card.id, next=False, plan=False, force=False))
    assert "already left the queue" in capsys.readouterr().out


def test_the_worker_starts_the_next_card_in_its_own_process(setup, monkeypatch):
    store, projects, _ = setup
    card = ready_card(store)
    store.update(store.get(card.id), lambda c: (store.set_status(c, "running"), c.fm.update(retries=1)))
    seen = []
    monkeypatch.setattr(runs, "start_next", lambda *a, detach, **k: seen.append(detach))
    runs.run_worker(store, card.id, 1, projects, FakeRunner(RunResult("done", summary="ok")))
    assert seen == [True]
