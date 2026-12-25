"""The February M4 gate count in hq today and the daily note (D8)."""

from datetime import date, datetime

from hq import notes
from hq.store import Store

TODAY = date(2026, 12, 15)


def make(store, status, **fm):
    return store.create("card", "demo", status=status, **fm)


def new_store(tmp_path):
    return Store(tmp_path / "hq", tmp_path / "state", clock=lambda: datetime(2026, 12, 15, 9, 0))


def test_gate_counts_rated_cards_and_the_rest_apart(tmp_path):
    store = new_store(tmp_path)
    make(store, "done", outcome="accepted", minutes_saved=30, usefulness=4, cost_usd_est=1.25)
    make(store, "done", outcome="accepted", minutes_saved=10, usefulness=5, cost_usd_est=0.5)
    make(store, "done", minutes_saved=60, usefulness=3)
    make(store, "done", rating="skipped", cost_usd_est=0.25)  # skipped does not count, its run cost does
    make(store, "done", minutes_saved=20)  # half-rated does not count
    make(store, "done", cost_usd_est=0.5)  # unrated does not count, its run cost does
    make(store, "done", minutes_saved="lots", usefulness=4)  # not numeric
    make(store, "done", minutes_saved=5, usefulness=7)  # usefulness outside 1-5
    make(store, "needs_you", minutes_saved=45, usefulness=4)  # not done
    make(store, "done", outcome="reverted", minutes_saved=15, usefulness=4, cost_usd_est=1.0)
    make(store, "cancelled", outcome="rejected", reject_reason="wrong", cost_usd_est=2.0)
    make(store, "cancelled", outcome="rejected")
    make(store, "cancelled")  # cancelled on the board

    g = notes.gate_count(store.load_all())
    assert g == {"rated": 3, "rejected": 2, "reverted": 1, "cancelled": 1,
                 "median_usefulness": 4, "cost": 5.5}
    line = "Gate: 3/15 rated (rejected 2, reverted 1, cancelled 1; median usefulness 4; total run cost $5.50)"
    assert notes.gate_line(g) == line

    s = notes.summarize(store.load_all(), TODAY)
    today = notes.render_today(s, TODAY, "", None)
    assert "M4 GATE" in today and f"  {line}" in today
    daily = notes.render_daily(s, TODAY, "", None)
    assert f"## M4 gate\n\n- {line}\n" in daily


def test_median_usefulness_over_rated_cards(tmp_path):
    store = new_store(tmp_path)
    for u in (2, 3, 5, 5):
        make(store, "done", minutes_saved=10, usefulness=u)
    make(store, "done", outcome="reverted", minutes_saved=10, usefulness=1)  # not in the median
    assert notes.gate_count(store.load_all())["median_usefulness"] == 4


def test_gate_line_with_no_rated_cards(tmp_path):
    store = new_store(tmp_path)
    make(store, "done", rating="skipped")
    g = notes.gate_count(store.load_all())
    assert notes.gate_line(g) == ("Gate: 0/15 rated (rejected 0, reverted 0, cancelled 0; "
                                  "median usefulness -; total run cost $0.00)")


def test_nan_and_infinity_are_not_measurements(tmp_path):
    store = new_store(tmp_path)
    for bad in ("NaN", "Infinity", "-inf", float("nan"), float("inf")):
        make(store, "done", minutes_saved=bad, usefulness=4, cost_usd_est=bad)
    make(store, "done", minutes_saved=5, usefulness=4, cost_usd_est=1.0)
    g = notes.gate_count(store.load_all())
    assert g["rated"] == 1 and g["cost"] == 1.0
