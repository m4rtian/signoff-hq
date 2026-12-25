import subprocess
import sys

import pytest

from hq import __version__
from hq.cli import COMMANDS, help_text, main


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HQ_HOME", str(tmp_path / "vault" / "hq"))
    monkeypatch.setenv("HQ_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("HQ_LIMITS", str(tmp_path / "no-limits.json"))
    monkeypatch.setenv("HQ_RUNS", str(tmp_path / "runs"))
    return tmp_path / "vault" / "hq"


def test_version_flag_prints_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"hq {__version__}"


def test_bare_hq_prints_cheat_sheet():
    result = subprocess.run([sys.executable, "-m", "hq.cli"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "hq add" in result.stdout and "hq ask" not in result.stdout


def test_help_all_lists_every_command():
    text = help_text(show_all=True)
    for c in COMMANDS:
        assert f"hq {c.name}" in text


def test_unbuilt_command_says_so(env, capsys):
    assert main(["ask", "x", "q"]) == 2
    assert "planned for M5" in capsys.readouterr().err


def test_add_ready_done_flow_and_generated_notes(env, capsys):
    assert main(["add", "personal", "apply to the partner network", "--human"]) == 0
    assert "added #1" in capsys.readouterr().out
    assert main(["ready", "1"]) == 0
    assert main(["done", "1"]) == 0
    assert main(["ls", "--all"]) == 0
    out = capsys.readouterr().out
    assert "#1" in out and "done" in out
    home = (env / "HQ Home.md").read_text()
    for c in COMMANDS:
        if c.built:
            assert c.usage.replace("|", "\\|") in home  # cheat sheet generated from the command table
    assert "![[HQ.base]]" in home
    base = (env / "HQ.base").read_text()
    assert "type: kanban" in base and "- needs_you" in base
    assert (env / "templates" / "New HQ card.md").exists()


def test_add_rejects_unknown_project(env, capsys):
    assert main(["add", "nope", "x"]) == 1
    assert "unknown project" in capsys.readouterr().err


def test_a_missing_project_list_is_explained(env, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HQ_PROJECTS", str(tmp_path / "none.toml"))
    assert main(["add", "personal", "x"]) == 1
    assert "no project list at" in capsys.readouterr().err


def test_add_rejects_unknown_employee(env, capsys):
    assert main(["add", "pricing-app", "x", "--employee", "nobody"]) == 1
    assert "unknown employee" in capsys.readouterr().err


def test_done_refuses_agent_cards(env, capsys):
    main(["add", "pricing-app", "price tonight's slate"])
    assert main(["done", "1"]) == 1
    assert "hq accept" in capsys.readouterr().err


def test_first_command_of_the_day_writes_the_daily_note(env, capsys):
    main(["add", "personal", "call the bank", "--human", "--due", "2000-01-01"])
    daily = list((env / "daily").glob("*.md"))
    assert len(daily) == 1
    text = daily[0].read_text()
    assert "## Due today or overdue" in text and "[[1-call-the-bank|#1 call the bank]]" in text
    assert "overdue" in text and "## Try this" in text


def test_today_shows_sections_and_focus(env, capsys):
    for t in ("a", "b"):
        main(["add", "personal", t, "--human"])
    main(["ready", "1"])
    capsys.readouterr()
    assert main(["today"]) == 0
    out = capsys.readouterr().out
    assert "YOUR CARDS IN READY" in out and "1/3 of your cards in Ready" in out
    assert "INBOX" in out and "1 card(s) to triage: #2" in out


def test_today_counts_scheduled_cards_apart_from_ones_to_triage(env, capsys):
    main(["add", "personal", "undated", "--human"])
    main(["add", "personal", "later", "--human", "--due", "2099-02-01"])
    main(["add", "personal", "sooner", "--human", "--due", "2099-01-01"])
    main(["add", "personal", "late", "--human", "--due", "2020-01-01"])
    capsys.readouterr()
    main(["today"])
    out = capsys.readouterr().out
    assert "1 card(s) to triage: #1\n" in out and "2 scheduled, next #3 on 2099-01-01" in out


def test_add_run_approves_and_starts_the_card(env, capsys, monkeypatch):
    started = []
    monkeypatch.setattr("hq.cli.runs.start", lambda store, card_id, projects, **kw: started.append(
        (card_id, store.get(card_id).status, kw["plan"])) or 1)
    assert main(["add", "pricing-app", "fix it", "--note", "the bug", "--run"]) == 0
    assert main(["add", "pricing-app", "plan it", "--run", "--plan"]) == 0
    assert started == [(1, "ready", False), (2, "ready", True)]
    for extra in (["--run", "--human"], ["--run", "--due", "2099-01-01"], ["--plan"]):
        assert main(["add", "pricing-app", "no", *extra]) != 0
    capsys.readouterr()
    main(["ls", "--all"])
    assert "#3" not in capsys.readouterr().out  # refused before a card was made


def test_focus_limit_blocks_a_fourth_ready_card_unless_forced(env, capsys):
    for i in range(4):
        main(["add", "personal", f"task {i}", "--human"])
    for i in (1, 2, 3):
        assert main(["ready", str(i)]) == 0
    capsys.readouterr()
    assert main(["ready", "4"]) == 1
    assert "3 of your own cards in Ready" in capsys.readouterr().err
    assert main(["ready", "4", "--force"]) == 0


def test_add_note_goes_into_the_card_body(env):
    main(["add", "personal", "x", "--human", "--note", "check the fee table"])
    text = next((env / "tasks").glob("1-*.md")).read_text()
    assert "## Notes\n\ncheck the fee table" in text and text.index("## Notes") < text.index("## History")


def test_tip_rotates_to_unused_commands(env):
    from hq.cli import make_store, pick_tip
    from datetime import date
    store = make_store()
    store.state.mkdir(parents=True)
    (store.state / "commands.log").write_text(f"{date.today().isoformat()} add\n")
    assert "hq add" not in pick_tip(store, date.today())


def test_mode_and_held_alerts_in_today(env, tmp_path, capsys):
    from hq import alerts
    state = tmp_path / "state"

    def hq(*args):
        return main(list(args))

    assert hq("mode", "leave") == 0
    assert "leave mode on" in capsys.readouterr().out
    alerts.hold(state, {"at": "2026-12-12T23:10", "card": 4, "project": "demo", "outcome": "blocked"})
    assert hq("today") == 0
    out = capsys.readouterr().out
    assert "leave mode is on" in out and "#4 blocked (demo)" in out
    assert alerts.held(state)  # still holding: leave mode, so not cleared
    assert hq("mode", "normal") == 0
    assert "1 held alert(s)" in capsys.readouterr().out


# S13: accept needs a rating (or --no-rate on purpose)

def _acc(**kw):
    from types import SimpleNamespace
    return SimpleNamespace(**{"minutes": None, "useful": None, "note": None, "miss": None, "no_rate": False, **kw})


def test_accept_without_a_rating_and_no_terminal_is_refused():
    from hq.cli import ask_rating
    from hq.store import HQError
    with pytest.raises(HQError, match="--minutes N --useful 1-5"):
        ask_rating(_acc(minutes=5), tty=False)


def test_flags_or_no_rate_need_no_terminal():
    from hq.cli import ask_rating
    r = ask_rating(_acc(minutes=5, useful=4), tty=False)
    assert (r.minutes_saved, r.usefulness, r.skipped) == (5, 4, False)
    assert ask_rating(_acc(no_rate=True), tty=False).skipped


def test_the_prompt_asks_again_until_answered(monkeypatch):
    from hq.cli import ask_rating
    answers = iter(["", "x", "12", "9", "", "3", "fine"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    r = ask_rating(_acc(), tty=True)
    assert (r.minutes_saved, r.usefulness, r.note) == (12, 3, "fine")


def test_ctrl_c_at_the_prompt_accepts_nothing(monkeypatch):
    from hq.cli import ask_rating
    from hq.store import HQError

    def interrupt(_):
        raise KeyboardInterrupt
    monkeypatch.setattr("builtins.input", interrupt)
    with pytest.raises(HQError, match="not accepted"):
        ask_rating(_acc(), tty=True)


def test_a_skipped_rating_is_recorded_on_the_card():
    from hq import land
    from pathlib import Path
    from hq.store import Card
    c = Card(Path("1.md"), {"id": 1}, ["id"], "")
    land._rate(c, land.Rating(skipped=True))
    assert c.get("rating") == "skipped"
    rated = Card(Path("2.md"), {"id": 2, "usefulness": 4}, ["id"], "")
    land._rate(rated, land.Rating(skipped=True))
    assert rated.get("rating") is None  # an earlier rating stands


# Sign-off: accept, pr and revert belong to the owner, and history says who really ran a command

@pytest.mark.parametrize("var,name", [("CLAUDECODE", "Claude session"), ("CODEX_THREAD_ID", "Codex session"),
                                      ("HQ_RUN", "HQ agent")])
def test_history_names_the_agent_that_ran_a_command(tmp_path, monkeypatch, var, name):
    from hq.store import Store, signed
    store = Store(tmp_path / "hq", tmp_path / "state")
    assert signed("add") == "Owner (hq add)"
    mine = store.create("mine", "personal", kind="human")
    monkeypatch.setenv(var, "1")
    theirs = store.create("theirs", "personal", kind="human")
    store.ready(theirs.id)
    assert "Owner (hq add) · created in inbox" in store.get(mine.id).body
    body = store.get(theirs.id).body
    assert f"{name} (hq add) · created in inbox" in body and f"{name} (hq ready) · inbox → ready" in body
    assert "The owner" not in body


@pytest.mark.parametrize("command", ["accept", "pr", "revert"])
def test_sign_off_is_refused_for_agents_and_scripts_before_anything_runs(tmp_path, monkeypatch, capsys, command):
    from hq import cli
    from hq.store import Store
    store = Store(tmp_path / "hq", tmp_path / "state")
    card = store.create("work", "personal", kind="agent")
    before = store.get(card.id).body
    monkeypatch.setattr(cli, "make_store", lambda: store)
    monkeypatch.setattr(cli.land, command, lambda *a, **k: pytest.fail("it ran"))
    argv = [command, str(card.id)] + (["--minutes", "5", "--useful", "4"] if command == "accept" else [])
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert cli.main(argv) == 1 and "needs a terminal" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _: "yes")  # anything but the card number
    assert cli.main(argv) == 1 and "not confirmed; nothing was changed" in capsys.readouterr().err
    monkeypatch.setenv("CLAUDECODE", "1")  # an agent with a fake terminal is refused before the question
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("it asked"))
    assert cli.main(argv) == 1 and "this is a Claude session" in capsys.readouterr().err
    assert store.get(card.id).body == before


def test_the_right_card_number_confirms(monkeypatch):
    from types import SimpleNamespace
    from hq.cli import confirm
    monkeypatch.setattr("builtins.input", lambda _: " #7 ")
    confirm("accept", SimpleNamespace(id=7, title="t"), "effect")
