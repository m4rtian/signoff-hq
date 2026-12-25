"""The rules for the lessons an employee reads (hq/lessons.py) and the places HQ applies them."""

import argparse
from datetime import datetime

import pytest

from hq import cli, land, lessons, notes, reject
from hq.runners import FakeRunner, RunResult
from test_accept import env, run_card  # noqa: F401  (env is a fixture)

EMP = "pricing-analyst"


def write(root, text, emp="pricer", proj="demo"):
    d = root / emp / "lessons"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{proj}.md").write_text("# lessons\n\nintro\n\n" + text)


def test_ratings_are_hidden_and_the_facts_stay():
    old = ("- 2026-01-05 · #1 · pick a color · HQ accept: accepted · saved 45 min · useful 2/5 · suggested blue\n"
           "- 2026-01-06 · #2 · name the app · HQ accept: accepted · saved: not rated · useful: not rated\n"
           "- 2026-01-07 · #3 · plan a picnic · held up? yes: sunny; accepted 30 min / useful 5). Rain ignored\n"
           "- 2026-01-08 · useful 3-step plan · saved 20 minutes of calls\n")
    assert lessons.without_ratings(old) == (
        "- 2026-01-05 · #1 · pick a color · HQ accept: accepted · suggested blue\n"
        "- 2026-01-06 · #2 · name the app · HQ accept: accepted\n"
        "- 2026-01-07 · #3 · plan a picnic · held up? yes: sunny; accepted). Rain ignored\n"
        "- 2026-01-08 · useful 3-step plan · saved 20 minutes of calls\n")


def test_the_same_miss_twice_asks_for_a_skill_change_until_settled(tmp_path):
    write(tmp_path, "- 2026-12-01 · a · miss: value-inputs\n- 2026-12-02 · b · miss: too-long\n")
    assert lessons.due(tmp_path) == []
    write(tmp_path, "- 2026-12-05 · c\n  - 2026-12-06 · result · miss: Value-Inputs\n", proj="other")  # any project
    (line,) = lessons.due(tmp_path)
    assert "pricer: same miss 2 times (value-inputs: 2026-12-01, 2026-12-06)" in line and "skill change" in line
    write(tmp_path, "- 2026-12-07 · skill changed · settled: value-inputs\n", proj="later")
    assert lessons.due(tmp_path) == []
    write(tmp_path, "- 2026-12-08 · d · miss: value-inputs\n- 2026-12-09 · e · miss: value-inputs\n", proj="again")
    assert "2026-12-08, 2026-12-09" in lessons.due(tmp_path)[0]


def test_reject_reasons_count_as_misses_except_vague_ones_and_prose(tmp_path):
    write(tmp_path, "- 2026-12-01 · #1 · t · reason: other\n- 2026-12-02 · #2 · t · reason: other\n"
                    "- 2026-12-03 · #3 · t · reason: not tagged\n- 2026-12-04 · #4 · t · reason: not tagged\n"
                    "- 2026-12-05 · held up? a miss: the close\n- 2026-12-06 · held up? a miss: the close\n"
                    "- 2026-12-07 · #5 · t · reason: misread-task\n- 2026-12-08 · #5 · accepted · earlier reject: misread-task\n")
    assert lessons.due(tmp_path) == []
    write(tmp_path, "- 2026-12-09 · #6 · t · reason: misread-task\n", proj="p2")
    assert "misread-task" in lessons.due(tmp_path)[0]


def test_review_is_due_at_twenty_entries_and_follow_ups_do_not_count(tmp_path):
    entry = "- 2026-12-01 · task\n  - 2026-12-02 result: fine\n"
    write(tmp_path, entry * 19)
    write(tmp_path, entry * 20, emp="ops")
    assert [f.split(":")[0] for f in lessons.due(tmp_path)] == ["ops"]
    assert "20 lessons for demo" in lessons.due(tmp_path, "ops")[0] and lessons.due(tmp_path, "pricer") == []


def test_accept_and_reject_name_the_miss_and_say_when_it_repeats(env):  # noqa: F811
    store, projects, _, tmp = env
    first = run_card(store, projects, {"a.py": "a = 1\n"}, employee=EMP)
    res = land.accept(store, first.id, projects, land.Rating(5, 3, "ok", miss="value-inputs"))
    assert not any("same miss" in n for n in res.notes)
    second = run_card(store, projects, {"b.py": "b = 1\n"}, employee=EMP)
    res = reject.reject(store, second.id, projects, reason="other", miss="value-inputs")
    assert any("same miss 2 times (value-inputs" in n for n in res.notes)
    text = (tmp / f"employees/{EMP}/lessons/demo.md").read_text()
    assert text.count(" · miss: value-inputs") == 2 and "saved" not in text and "useful" not in text
    assert store.get(first.id).get("minutes_saved") == 5 and store.get(first.id).get("usefulness") == 3


def test_the_daily_note_flags_what_is_due(env, monkeypatch):  # noqa: F811
    store, _, _, tmp = env
    write(tmp / "employees", "- 2026-12-01 · task\n" * 20)
    today = datetime(2026, 12, 12).date()
    s = cli.summary(store, today)
    assert "20 lessons for demo" in notes.render_today(s, today, "", {"checks": []})


def test_a_miss_needs_a_short_name():
    assert cli.miss_name("value-inputs") == "value-inputs"
    for bad in ("Two words", "a · settled: b", ""):
        with pytest.raises(argparse.ArgumentTypeError):
            cli.miss_name(bad)


def test_sending_a_card_back_can_name_the_miss(env):  # noqa: F811
    store, projects, _, tmp = env
    card = run_card(store, projects, {"a.py": "a = 1\n"}, employee=EMP)
    reject.reject(store, card.id, projects, retry="ask for the rate", miss="value-inputs", detach=False,
                  runner=FakeRunner(RunResult("done", summary="ok")))
    line = (tmp / f"employees/{EMP}/lessons/demo.md").read_text().strip().splitlines()[-1]
    assert line.endswith("attempt 1 sent back · reason: not tagged · miss: value-inputs · Owner: ask for the rate")
