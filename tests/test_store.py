import multiprocessing
from datetime import datetime

import pytest

from hq.store import (HQError, Store, WriteConflict, add_period, dump, manual_move_allowed,
                      parse)
from datetime import date

NOW = datetime(2026, 12, 12, 9, 30)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "hq", tmp_path / "state", clock=lambda: NOW)


def phone_edit(card_path, **changes):
    """Simulate Obsidian rewriting frontmatter fields (block-style lists, no quotes)."""
    fm, order, body = parse(card_path.read_text())
    fm.update(changes)
    card_path.write_text(dump(fm, order, body))


# ---- frontmatter

def test_parse_handles_obsidian_style_values():
    text = ("---\ntitle: \"Grade picks: #83-87\"\nplain: v2 # a comment\nid: 4\nblocked_by:\n  - 1\n  - 2\ndue: 2027-01-15\n"
            "tags: [a, 'b c']\nempty:\nquoted: \"x: y\"\n---\nbody text\n")
    fm, order, body = parse(text)
    assert fm["title"] == "Grade picks: #83-87" and fm["plain"] == "v2"
    assert fm["id"] == 4 and fm["blocked_by"] == [1, 2] and fm["due"] == "2027-01-15"
    assert fm["tags"] == ["a", "b c"] and fm["empty"] is None and fm["quoted"] == "x: y"
    assert body == "body text\n"


def test_dump_round_trips_and_quotes_risky_strings():
    fm = {"id": 7, "title": "fix: the thing", "project": "pricing-app", "blocked_by": [3],
          "due": "2027-01-15", "note": "123", "custom": "kept"}
    text = dump(fm, list(fm), "body\n")
    again, _, body = parse(text)
    assert again == fm and body == "body\n"
    assert 'title: "fix: the thing"' in text and 'note: "123"' in text


def test_unknown_fields_survive_a_write(store):
    card = store.create("t", "personal", kind="human")
    phone_edit(card.path, color="blue")
    store.ready(card.id)
    assert parse(card.path.read_text())[0]["color"] == "blue"


# ---- ids, files, lock

def test_ids_are_sequential_and_filenames_never_change(store):
    a = store.create("first card", "personal")
    b = store.create("second card", "personal")
    assert (a.id, b.id) == (1, 2)
    assert a.path.name == "1-first-card.md"
    store.ready(a.id)
    assert a.path.exists()


def test_ids_are_not_reused_after_a_card_is_deleted(store):
    store.create("a", "personal")
    b = store.create("b", "personal")
    b.path.unlink()
    assert store.create("c", "personal").id == 3


def test_phone_card_is_registered_without_renaming(store):
    store.ensure_dirs()
    p = store.tasks_dir / "Buy diapers.md"
    p.write_text("---\ntitle: Buy diapers\nproject: personal\nstatus: inbox\n---\n")
    report = store.sync()
    assert p.exists() and len(list(store.tasks_dir.glob("*.md"))) == 1
    fm = parse(p.read_text())[0]
    assert fm["id"] == 1 and fm["kind"] == "human" and fm["hq_status"] == "inbox" and fm["uid"]
    assert any("registered" in m for m in report.messages)


def test_phone_card_with_odd_status_starts_in_inbox(store):
    store.ensure_dirs()
    p = store.tasks_dir / "idea.md"
    p.write_text("---\nstatus: running\n---\n")
    store.sync()
    fm = parse(p.read_text())[0]
    assert fm["status"] == "inbox" and fm["title"] == "idea"


def test_write_refuses_a_file_changed_since_read(store):
    card = store.create("t", "personal")
    stale = store.read(card.path)
    phone_edit(card.path, status="ready")
    stale.fm["title"] = "mine"
    with pytest.raises(WriteConflict):
        store.write(stale)


def test_update_reapplies_on_top_of_a_concurrent_edit(store):
    card = store.create("t", "personal")
    calls = []

    def fn(c):
        calls.append(1)
        if len(calls) == 1:  # the phone writes between our read and our write
            phone_edit(card.path, color="red")
        c.fm["title"] = "renamed"

    store.update(card, fn)
    fm = parse(card.path.read_text())[0]
    assert fm["title"] == "renamed" and fm["color"] == "red" and len(calls) == 2


def _hold_lock(home, state, ready, release):
    s = Store(home, state)
    with s.lock():
        ready.set()
        release.wait(5)


def test_lock_blocks_a_second_process(store, monkeypatch):
    import hq.store as mod
    monkeypatch.setattr(mod, "LOCK_TIMEOUT_S", 0.3)
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_hold_lock, args=(store.home, store.state, ready, release))
    proc.start()
    try:
        assert ready.wait(10)
        with pytest.raises(HQError, match="lock"):
            with store.lock():
                pass
    finally:
        release.set()
        proc.join(5)
    with store.lock():  # free again
        pass


# ---- status rules (D9)

@pytest.mark.parametrize("kind,old,new,ok", [
    ("agent", "inbox", "ready", True), ("agent", "ready", "inbox", True),
    ("agent", "running", "cancelled", True), ("human", "ready", "done", True),
    ("agent", "ready", "done", False), ("agent", "ready", "running", False),
    ("agent", "inbox", "needs_you", False), ("human", "cancelled", "inbox", False),
])
def test_manual_move_rules(kind, old, new, ok):
    assert manual_move_allowed(kind, old, new) is ok


def test_allowed_phone_move_is_accepted_and_logged(store):
    card = store.create("t", "personal")
    phone_edit(card.path, status="ready")
    report = store.sync()
    fm, _, body = parse(card.path.read_text())
    assert fm["status"] == fm["hq_status"] == "ready"
    assert "Owner (Obsidian) · inbox → ready" in body
    assert report.messages == ["#1 moved inbox → ready in Obsidian"]


def test_illegal_phone_move_is_reverted_and_logged(store):
    card = store.create("t", "pricing-app")
    phone_edit(card.path, status="running")
    store.sync()
    fm, _, body = parse(card.path.read_text())
    assert fm["status"] == "inbox"
    assert "reverted manual move inbox → running" in body


def test_dragging_to_an_unknown_column_is_reverted(store):
    card = store.create("t", "personal")
    phone_edit(card.path, status=None)
    store.sync()
    assert parse(card.path.read_text())[0]["status"] == "inbox"


def test_sync_is_quiet_when_nothing_changed(store):
    store.create("t", "personal")
    store.sync()
    card_text = next(store.tasks_dir.glob("*.md")).read_text()
    assert store.sync().messages == []
    assert next(store.tasks_dir.glob("*.md")).read_text() == card_text


def test_duplicate_uid_is_reported(store):
    card = store.create("t", "personal")
    (store.tasks_dir / "1-t (conflicted copy).md").write_text(card.path.read_text())
    msgs = store.sync().messages
    assert any("duplicate: id 1" in m for m in msgs)
    assert any("duplicate: uid" in m for m in msgs)
    assert any("conflict copy" in m for m in msgs)
    with pytest.raises(HQError, match="more than one file"):
        store.get(1)


# ---- dependencies

def test_ready_with_open_blocker_becomes_blocked_then_unblocks(store):
    a = store.create("a", "personal", kind="human")
    b = store.create("b", "personal", kind="human", blocked_by=[a.id])
    assert store.ready(b.id).status == "blocked"
    store.ready(a.id)
    store.done(a.id)
    msgs = store.sync().messages
    assert "#2 unblocked → ready" in msgs
    assert store.get(b.id).status == "ready"


def test_a_block_without_dependencies_is_left_alone(store):
    card = store.create("t", "pricing-app")
    store.update(card, lambda c: store.set_status(c, "blocked", note="run reported a blocker"))
    store.sync()
    assert store.get(card.id).status == "blocked"


def test_done_only_for_human_cards(store):
    card = store.create("t", "pricing-app", kind="agent")
    with pytest.raises(HQError, match="hq accept"):
        store.done(card.id)


# ---- repeats

def test_monthly_period_clamps_to_month_end():
    assert add_period(date(2027, 1, 31), "monthly") == date(2027, 2, 28)
    assert add_period(date(2026, 12, 15), "monthly") == date(2027, 1, 15)


def test_done_repeating_card_creates_the_next_once(store):
    card = store.create("grade picks", "pricing-app", kind="human", repeat="weekly", due="2026-12-10")
    _, nxt = store.done(card.id)
    assert nxt.get("due") == "2026-12-17" and nxt.status == "ready" and nxt.get("repeat") == "weekly"
    assert store.get(card.id).get("repeated_as") == nxt.id
    assert store.sync().messages == []  # not created twice


def test_repeat_due_skips_past_dates(store):
    card = store.create("standup", "personal", kind="human", repeat="daily", due="2026-12-01")
    _, nxt = store.done(card.id)
    assert nxt.get("due") == "2026-12-13"


def test_phone_done_on_repeating_card_spawns_next(store):
    card = store.create("retro", "personal", kind="human", repeat="weekly")
    phone_edit(card.path, status="done")
    msgs = store.sync().messages
    assert any("repeats: created #2" in m for m in msgs)


def test_repeating_agent_card_goes_back_to_inbox(store):
    card = store.create("price slate", "pricing-app", kind="agent", repeat="daily")
    store.update(card, lambda c: store.set_status(c, "done"))
    store.sync()
    assert store.get(2).status == "inbox"


# ---- history

def test_history_lines_append_in_order(store):
    card = store.create("t", "personal", kind="human")
    store.ready(card.id)
    store.done(card.id)
    body = parse(card.path.read_text())[2]
    lines = [l for l in body.splitlines() if l.startswith("- ")]
    assert [l.split(" · ")[-1] for l in lines] == ["created in inbox", "inbox → ready", "ready → done"]


def test_history_keeps_sections_written_after_it(store):
    card = store.create("t", "personal", kind="human")
    text = card.path.read_text() + "\n## Notes\n\nmy notes\n"
    card.path.write_text(text)
    store.ready(card.id)
    body = parse(card.path.read_text())[2]
    assert body.index("inbox → ready") < body.index("## Notes") and "my notes" in body


# ---- T16: a status change only applies to the status the caller read (CEO-R9)

def test_status_change_over_a_phone_move_is_refused_and_the_phone_wins(store):
    from hq.store import StatusConflict
    card = store.create("agent work", "demo", kind="agent")
    store.ready(card.id)
    stale = store.get(card.id)                     # HQ read: ready
    phone_edit(stale.path, status="cancelled")      # Sync lands: cancelled
    with pytest.raises(StatusConflict, match="cancelled on disk now"):
        store.update(stale, lambda c: store.set_status(c, "running"))
    assert store.get(card.id).status == "cancelled"
    assert not list(stale.path.parent.glob(".*.hq-tmp"))  # no temp file left behind


def test_edits_that_keep_the_status_still_merge_with_a_phone_edit(store):
    card = store.create("agent work", "demo", kind="agent")
    stale = store.get(card.id)
    phone_edit(stale.path, due="2027-01-15")
    store.update(stale, lambda c: c.fm.__setitem__("branch", "hq/1"))
    fresh = store.get(card.id)
    assert fresh.get("branch") == "hq/1" and str(fresh.get("due")) == "2027-01-15"


def test_status_change_from_a_fresh_read_is_applied(store):
    card = store.create("agent work", "demo", kind="agent")
    store.update(store.get(card.id), lambda c: store.set_status(c, "ready"))
    assert store.get(card.id).status == "ready"
