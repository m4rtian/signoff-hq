import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest

from hq import runs, workspace
from hq.runners import ClaudeCliRunner, FakeRunner, RunRequest, RunResult, parse_claude_output
from hq.store import HQError, Store, parse


@pytest.fixture
def setup(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    for cmd in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    (repo / "app.py").write_text("print('hi')\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    monkeypatch.setenv("HQ_WORKTREES", str(tmp_path / "wt"))
    monkeypatch.setenv("HQ_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("HQ_NOTIFY", "0")
    monkeypatch.setenv("HQ_LIMITS", str(tmp_path / "no-limits.json"))
    store = Store(tmp_path / "hq", tmp_path / "state", clock=lambda: datetime(2026, 12, 12, 10, 0))
    projects = {"demo": {"repo": str(repo), "agent_tasks": True},
                "notes": {"agent_tasks": False}}
    return store, projects, repo


def fake_brief(tmp_path, body: str) -> Path:
    f = tmp_path / "fake-brief-custom.py"
    f.write_text("import sys\n" + body + "\n")
    return f


def ready_card(store, title="add a greeting", project="demo", **kw):
    card = store.create(title, project, kind="agent", **kw)
    store.ready(card.id)
    return card


def edit_and_finish(req: RunRequest) -> RunResult:
    (req.worktree / "greeting.py").write_text("print('hello')\n")
    return RunResult("done", summary="added greeting.py", files_changed=["greeting.py"],
                     session_id="s-1", cost_usd=0.12, tokens_total=1500, turns=4, duration_ms=90000)


def test_successful_run_commits_in_worktree_and_needs_review(setup):
    store, projects, repo = setup
    card = ready_card(store)
    runner = FakeRunner(edit_and_finish)
    runs.start(store, card.id, projects, detach=False, runner=runner)
    fm, _, body = parse(store.get(card.id).path.read_text())
    assert fm["status"] == "needs_you" and fm["needs"] == "result_review"
    assert fm["branch"] == "hq/1" and fm["session_id"] == "s-1" and fm["cost_usd_est"] == 0.12
    assert "## Run 1" in body and "greeting.py" in body and body.index("## Run 1") < body.index("## History")
    wt = workspace.worktree_path(repo, card.id)
    log = subprocess.run(["git", "-C", str(wt), "log", "--oneline", "-1"], capture_output=True, text=True).stdout
    assert "hq: #1 add a greeting (attempt 1)" in log
    assert not (repo / "greeting.py").exists()  # main checkout untouched
    record = json.loads((runs.run_dir(card.id) / "1.json").read_text())
    assert record["changed"] == ["greeting.py"] and record["base_sha"] and record["head_sha"]


def test_prompt_and_request_carry_employee_brief_and_sandbox(setup):
    store, projects, _ = setup
    card = ready_card(store, employee="pricing-analyst")
    runner = FakeRunner(RunResult("done", summary="ok"))
    runs.start(store, card.id, projects, detach=False, runner=runner)
    req = runner.requests[0]
    assert req.prompt.startswith("/pricing-analyst HQ task #1 for project demo")
    # HQ loaded the brief itself, for the explicit project (D15, D32)
    assert "<project-brief>\nBRIEF for pricing-analyst demo\n</project-brief>" in req.prompt
    assert "First load the project" not in req.prompt and "project-brief.py" not in req.prompt
    assert req.settings["sandbox"]["enabled"] and req.settings["sandbox"]["network"]["strictAllowlist"]
    assert req.env["HQ_PORT"] == str(workspace.port_for(card.id))
    assert {"Read(./secrets/**)", "Read(**/*.pem)", "Read(**/.env*)"} <= set(req.disallowed_tools)


def test_runs_stay_in_their_folder_and_never_see_credentials(monkeypatch):
    for k in list(os.environ):
        monkeypatch.delenv(k)
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setenv("SHOP_API_KEY", "value-one")
    monkeypatch.setenv("DATABASE_URL", "postgres://me:value-two@localhost/db")
    monkeypatch.setenv("DOCS_URL", "https://example.com/a:b")
    s = workspace.sandbox_settings({"read_paths": ["~/tools/.venv"]})
    assert s["permissions"] == {"blockReadsOutsideWorkingDirectories": True, "blockWritesOutsideWorkingDirectories": True}
    assert s["sandbox"]["credentials"]["envVars"] == [{"name": "DATABASE_URL", "mode": "deny"},
                                                      {"name": "SHOP_API_KEY", "mode": "deny"}]
    assert "value-" not in json.dumps(s)  # the settings are a command-line argument, visible in `ps`
    assert s["sandbox"]["filesystem"]["allowRead"] == ["/home/someone/tools/.venv"]
    assert workspace.sandbox_settings({})["sandbox"]["filesystem"] == {"allowRead": [], "denyWrite": []}


def test_a_run_cannot_write_the_repositorys_git_folder(setup):
    """Refused git commands are matched by text, so a script could still commit and move main."""
    store, projects, repo = setup
    card = ready_card(store)
    runner = FakeRunner(edit_and_finish)
    runs.start(store, card.id, projects, detach=False, runner=runner)
    assert runner.requests[0].settings["sandbox"]["filesystem"]["denyWrite"] == [str(repo / ".git")]
    assert store.get(card.id).get("needs") == "result_review"  # HQ itself still commits the work


@pytest.mark.parametrize("result,status,needs", [
    (RunResult("needs_decision", summary="?", questions=["which market?"]), "needs_you", "decision"),
    (RunResult("blocked", reason="no data"), "blocked", None),
    (RunResult("error", reason="login expired"), "needs_you", "interrupted"),
    (RunResult("timeout", reason="timed out after 30 min"), "needs_you", "interrupted"),
])
def test_outcomes_map_to_card_states(setup, result, status, needs):
    store, projects, _ = setup
    card = ready_card(store)
    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(result))
    c = store.get(card.id)
    assert c.status == status and c.get("needs") == needs


def test_failure_shows_redacted_log_tail(setup):
    store, projects, _ = setup
    card = ready_card(store)

    class Leaky(FakeRunner):
        def start(self, req, log_path):
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text("starting\nAPI_KEY=sk-abcdefghijklmnopqrstuvwx\ncrashed\n")
            return RunResult("error", reason="exit 1")

    runs.start(store, card.id, projects, detach=False, runner=Leaky(None))
    body = store.get(card.id).body
    assert "crashed" in body and "sk-abcdef" not in body and "[redacted]" in body


def test_cancelled_card_publishes_nothing(setup):
    store, projects, _ = setup
    card = ready_card(store)

    def cancel_mid_run(req):
        # The owner drags the card to Cancelled on the phone while the run works
        path = store.get(card.id).path
        fm, order, body = parse(path.read_text())
        fm["status"] = "cancelled"
        from hq.store import dump
        path.write_text(dump(fm, order, body))
        store.sync()
        return RunResult("done", summary="done anyway")

    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(cancel_mid_run))
    c = store.get(card.id)
    assert c.status == "cancelled" and "## Run 1" not in c.body
    assert "nothing published" in c.body


def test_preflight_rules(setup):
    store, projects, _ = setup
    human = store.create("x", "demo", kind="human")
    with pytest.raises(HQError, match="only agent cards"):
        runs.start(store, human.id, projects, detach=False, runner=FakeRunner(RunResult("done")))
    inbox = store.create("y", "demo", kind="agent")
    with pytest.raises(HQError, match="hq ready"):
        runs.start(store, inbox.id, projects, detach=False, runner=FakeRunner(RunResult("done")))
    other = ready_card(store, project="notes")
    with pytest.raises(HQError, match="doesn't take agent runs"):
        runs.start(store, other.id, projects, detach=False, runner=FakeRunner(RunResult("done")))


def test_needs_you_limit_asks_to_clear_first(setup):
    store, projects, _ = setup
    for i in range(3):
        c = ready_card(store, title=f"t{i}")
        runs.start(store, c.id, projects, detach=False, runner=FakeRunner(RunResult("done", summary="ok")))
    nxt = ready_card(store, title="fourth")
    with pytest.raises(HQError, match="clear them first"):
        runs.start(store, nxt.id, projects, detach=False, runner=FakeRunner(RunResult("done")))
    runs.start(store, nxt.id, projects, force=True, detach=False, runner=FakeRunner(RunResult("done", summary="ok")))


def test_recover_marks_dead_runs_interrupted(setup):
    store, projects, _ = setup
    card = ready_card(store)
    store.update(store.get(card.id), lambda c: store.set_status(c, "running"))
    runs.run_dir(card.id).mkdir(parents=True)
    runs.pid_file(card.id).write_text("999999\n")  # no such process
    assert runs.recover(store) == [f"#{card.id} was running but its process is gone; moved to needs you"]
    c = store.get(card.id)
    assert c.status == "needs_you" and c.get("needs") == "interrupted"


def test_stop_kills_the_process_group_and_keeps_card(setup):
    store, projects, _ = setup
    card = ready_card(store)
    store.update(store.get(card.id), lambda c: store.set_status(c, "running"))
    proc = subprocess.Popen(["sh", "-c", "sleep 60 & sleep 60"], start_new_session=True)
    runs.run_dir(card.id).mkdir(parents=True)
    runs.pid_file(card.id).write_text(f"{proc.pid}\n")
    assert runs.stop(store, card.id) is True
    proc.wait(5)
    c = store.get(card.id)
    assert c.status == "needs_you" and c.get("needs") == "interrupted" and "hq stop" in c.body
    assert not runs.pid_file(card.id).exists()


def test_detached_run_uses_the_worker(setup, monkeypatch):
    store, projects, _ = setup
    card = ready_card(store)
    started = {}

    class P:
        pid = 4242

    monkeypatch.setattr(runs.subprocess, "Popen", lambda cmd, **kw: started.update(cmd=cmd, kw=kw) or P())
    runs.start(store, card.id, projects)
    assert started["cmd"][-3:] == ["_worker", str(card.id), "1"] and started["kw"]["start_new_session"]
    assert runs.pid_file(card.id).read_text().strip() == "4242"
    assert store.get(card.id).status == "running"


# ---- claude output parsing and command

def test_parse_claude_success():
    out = json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
                      "total_cost_usd": 0.5, "session_id": "abc", "duration_ms": 60000,
                      "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 5,
                                "cache_creation_input_tokens": 1},
                      "modelUsage": {"claude-opus-5-5": {}}, "permission_denials": [{"tool_name": "Bash"}],
                      "structured_output": {"status": "done", "summary": "ok", "files_changed": ["a"]}})
    r = parse_claude_output(out, 0)
    assert (r.status, r.session_id, r.tokens_total, r.denials, r.models) == ("done", "abc", 36, ["Bash"], ["claude-opus-5-5"])


@pytest.mark.parametrize("stdout,reason", [
    ("", "no JSON result"),
    ("not json", "no JSON result"),
    (json.dumps({"subtype": "error_max_turns", "is_error": True}), "error_max_turns"),
    (json.dumps({"subtype": "success", "is_error": False, "structured_output": {"status": "maybe"}}), "valid structured result"),
])
def test_parse_claude_failures(stdout, reason):
    r = parse_claude_output(stdout, 1)
    assert r.status == "error" and reason in r.reason


def test_claude_command_is_locked_down(tmp_path):
    req = RunRequest(card_id=1, prompt="do it", worktree=tmp_path, settings={"sandbox": {"enabled": True}},
                     model="sonnet")
    cmd = ClaudeCliRunner().build_command(req)
    assert cmd[:2] == ["caffeinate", "-i"]
    for flag in ("--output-format", "--json-schema", "--permission-prompts", "--strict-mcp-config",
                 "--append-system-prompt", "--settings", "--disallowedTools"):
        assert flag in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
    assert "Bash(git push *)" in cmd and "--model" in cmd
    assert "--setting-sources" not in cmd  # agent runs keep the project's own settings
    plan = ClaudeCliRunner(keep_awake=False).build_command(RunRequest(1, "p", tmp_path, plan_mode=True))
    assert plan[0] == "claude" and plan[plan.index("--permission-mode") + 1] == "plan"


def test_claude_raw_output_does_not_overwrite_the_run_record(tmp_path):
    # Regression: raw output used to be <attempt>.json, the same name as HQ's run record.
    script = tmp_path / "fake-claude"
    script.write_text("#!/bin/sh\necho '{\"subtype\":\"success\",\"is_error\":false,"
                      "\"structured_output\":{\"status\":\"done\",\"summary\":\"ok\"}}'\n")
    script.chmod(0o755)
    runner = ClaudeCliRunner(binary=str(script), keep_awake=False)
    log = tmp_path / "runs" / "1.log"
    result = runner.start(RunRequest(1, "p", tmp_path), log)
    assert result.status == "done"
    assert (tmp_path / "runs" / "1.claude.json").exists() and not (tmp_path / "runs" / "1.json").exists()


@pytest.mark.usefixtures("stand_in_sandbox")
def test_setup_runs_in_the_worktree_with_its_port(setup):
    store, projects, repo = setup
    projects["demo"]["setup"] = 'echo "$HQ_PORT" > .hq-port'
    card = ready_card(store)
    seen = {}

    def check(req):
        seen["port"] = (req.worktree / ".hq-port").read_text().strip()
        return RunResult("done", summary="ok")

    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(check))
    assert seen["port"] == str(workspace.port_for(card.id))


@pytest.mark.usefixtures("stand_in_sandbox")
def test_failed_setup_blocks_the_card_without_running(setup):
    store, projects, _ = setup
    projects["demo"]["setup"] = "echo missing tool >&2; exit 1"
    card = ready_card(store)
    runner = FakeRunner(RunResult("done"))
    runs.start(store, card.id, projects, detach=False, runner=runner)
    c = store.get(card.id)
    assert c.status == "blocked" and "setup failed" in c.body and runner.requests == []


@pytest.mark.usefixtures("stand_in_sandbox")
def test_cleanup_runs_the_hook_then_removes_the_worktree(setup, tmp_path):
    store, projects, repo = setup
    marker = tmp_path / "cleaned"
    projects["demo"]["cleanup"] = f"touch {marker}"
    card = ready_card(store)
    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(RunResult("done", summary="ok")))
    path = workspace.worktree_path(repo, card.id)
    assert path.exists()
    ok, _ = workspace.cleanup(repo, card.id, projects["demo"], delete_branch=True)
    assert ok and marker.exists() and not path.exists()
    branches = subprocess.run(["git", "-C", str(repo), "branch"], capture_output=True, text=True).stdout
    assert "hq/1" not in branches


def test_plan_then_approve(setup):
    store, projects, repo = setup
    card = ready_card(store)
    seen = []

    def planner(req):
        seen.append(req)
        return RunResult("done", summary="1. add greeting.py\n2. print hello", questions=["english only?"])

    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(planner), plan=True)
    c = store.get(card.id)
    assert c.status == "needs_you" and c.get("needs") == "plan_review" and c.get("retries") == 1
    assert "## Plan 1" in c.body and "1. add greeting.py" in c.body and "english only?" in c.body
    assert seen[0].plan_mode and "Edit" in seen[0].disallowed_tools and "Edit" not in seen[0].allowed_tools
    assert "PLANNING run" in seen[0].prompt and "'Guess:'" in seen[0].prompt
    assert (runs.run_dir(card.id) / "1.json").exists()

    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(lambda r: (seen.append(r), edit_and_finish(r))[1]),
               approved=True)
    c = store.get(card.id)
    assert c.status == "needs_you" and c.get("needs") == "result_review" and c.get("retries") == 2
    assert not seen[1].plan_mode and "The owner approved this plan" in seen[1].prompt and "1. add greeting.py" in seen[1].prompt
    assert "'Guess:'" not in seen[1].prompt  # the planning rules stay out of the run that builds it
    assert "## Run (approved plan) 2" in c.body and "## Plan 1" in c.body
    assert (runs.run_dir(card.id) / "1.json").exists() and (runs.run_dir(card.id) / "2.json").exists()


PLAN_WITH_GUESSES = """**Decisions this plan rests on**

1. **What counts as old?** Guess: 30 days since `updated`.
   If 30 is wrong, one constant changes.
2. Where do they go? `hq/archive` (hq/store.py:40), so no guess is needed.
3. **Guess:** it runs automatically.
Guess: titles are fine to show.

1. add archive.py"""


def planned(store, projects, summary):
    card = ready_card(store)
    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(RunResult("done", summary=summary)), plan=True)
    return store.get(card.id)


def test_plan_guesses_reads_only_the_newest_plan(setup):
    store, projects, _ = setup
    card = planned(store, projects, PLAN_WITH_GUESSES)
    assert runs.plan_guesses(card) == [
        "What counts as old? Guess: 30 days since updated. If 30 is wrong, one constant changes.",
        "Guess: it runs automatically.", "Guess: titles are fine to show."]
    runs.insert_section(card, "## Plan 2\n\nThe card leaves nothing open.\n\n1. add archive.py\n")
    assert runs.plan_guesses(card) == []


def test_approve_plan_shows_the_guesses_and_needs_a_yes(setup, monkeypatch):
    from types import SimpleNamespace

    from hq import cli
    store, projects, _ = setup
    card = planned(store, projects, PLAN_WITH_GUESSES)
    before = card.path.read_text()
    started, asked = [], []
    monkeypatch.setattr(cli, "load_projects", lambda: projects)
    monkeypatch.setattr(cli.runs, "start", lambda *a, **k: started.append(k) or 2)
    args = SimpleNamespace(id=card.id, force=False)

    def closed(prompt):
        raise EOFError

    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    for answer in (lambda p: "n", lambda p: "", closed):
        monkeypatch.setattr("builtins.input", answer)
        with pytest.raises(HQError, match="not approved"):
            cli.cmd_approve_plan(store, args)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    with pytest.raises(HQError, match="(?s)3 guesses.*30 days.*terminal"):
        cli.cmd_approve_plan(store, args)
    assert started == [] and card.path.read_text() == before

    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda p: asked.append(p) or "Y")
    cli.cmd_approve_plan(store, args)
    assert len(started) == 1 and "1. What counts as old?" in asked[0] and "3. Guess: titles" in asked[0]


def test_a_turned_down_plan_can_be_planned_again(setup):
    store, projects, _ = setup
    card = planned(store, projects, PLAN_WITH_GUESSES)
    text = store.get(card.id).path.read_text()
    card.path.write_text(text.replace("## Plan 1", "## Notes\n\nOld means 14 days.\n\n## Plan 1"))
    store.ready(card.id)
    c = store.get(card.id)
    assert c.status == "ready" and not c.get("needs")
    seen = []
    runs.start(store, card.id, projects, detach=False, plan=True,
               runner=FakeRunner(lambda r: seen.append(r) or RunResult("done", summary="1. add archive.py")))
    c = store.get(card.id)
    assert "Old means 14 days." in seen[0].prompt and "## Plan 2" in c.body and runs.plan_guesses(c) == []


def test_only_a_waiting_plan_goes_back_to_ready(setup):
    store, projects, _ = setup
    card = ready_card(store)
    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(edit_and_finish))
    with pytest.raises(HQError, match="only inbox cards"):  # finished work is accepted or rejected
        store.ready(card.id)


def test_approve_plan_without_guesses_asks_nothing(setup, monkeypatch):
    from types import SimpleNamespace

    from hq import cli
    store, projects, _ = setup
    card = planned(store, projects, "The card leaves nothing open.\n\n1. add archive.py")
    started = []
    monkeypatch.setattr(cli, "load_projects", lambda: projects)
    monkeypatch.setattr(cli.runs, "start", lambda *a, **k: started.append(k) or 2)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("it asked"))
    cli.cmd_approve_plan(store, SimpleNamespace(id=card.id, force=False))
    assert len(started) == 1


def test_approve_plan_needs_a_plan_waiting(setup):
    store, projects, _ = setup
    card = ready_card(store)
    with pytest.raises(HQError, match="no plan waiting"):
        runs.start(store, card.id, projects, detach=False, runner=FakeRunner(RunResult("done")), approved=True)


def test_rerun_gets_a_new_attempt_and_a_stale_worker_publishes_nothing(setup):
    store, projects, _ = setup
    card = ready_card(store)
    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(RunResult("blocked", reason="no db")))
    store.update(store.get(card.id), lambda c: store.set_status(c, "ready", "Owner (hq ready)"))
    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(edit_and_finish))
    c = store.get(card.id)
    assert c.get("retries") == 2 and "## Run 1" in c.body and "## Run 2" in c.body
    # a late result from attempt 1 must not overwrite attempt 2
    assert runs.finalize(store, card.id, 1, RunResult("done", summary="late"), {"card": card.id}) is False


# T25 / D15: HQ embeds the project brief in every prompt

def test_plan_run_prompt_carries_the_brief(setup):
    store, projects, _ = setup
    card = ready_card(store, employee="pricing-analyst")
    runner = FakeRunner(RunResult("done", summary="1. step"))
    runs.start(store, card.id, projects, detach=False, runner=runner, plan=True)
    req = runner.requests[0]
    assert req.plan_mode and "Bash" in req.disallowed_tools  # the agent could not have run the script
    assert "BRIEF for pricing-analyst demo" in req.prompt and "PLANNING run" in req.prompt


def test_card_without_employee_gets_the_project_only_brief(setup):
    store, projects, _ = setup
    card = ready_card(store)
    runner = FakeRunner(RunResult("done", summary="ok"))
    runs.start(store, card.id, projects, detach=False, runner=runner)
    assert "BRIEF for - demo" in runner.requests[0].prompt


def test_brief_failure_is_noted_and_the_run_goes_on(setup, tmp_path, monkeypatch):
    store, projects, _ = setup
    monkeypatch.setattr(runs, "BRIEF_SCRIPT", fake_brief(tmp_path, 'sys.exit("vault not mounted")'))
    card = ready_card(store, employee="pricing-analyst")
    runner = FakeRunner(RunResult("done", summary="ok"))
    runs.start(store, card.id, projects, detach=False, runner=runner)
    prompt = runner.requests[0].prompt
    assert "Project brief: brief unavailable: exit 1: vault not mounted" in prompt
    assert "<project-brief>" not in prompt
    record = json.loads((runs.run_dir(card.id) / "1.json").read_text())
    assert record["brief"].startswith("brief unavailable: exit 1")


def test_brief_is_redacted_and_size_capped(setup, tmp_path, monkeypatch):
    store, projects, _ = setup
    key = "sk-ant-" + "Q" * 30
    monkeypatch.setattr(runs, "BRIEF_SCRIPT", fake_brief(tmp_path, f'print("{key}"); print("x" * 50000)'))
    card = ready_card(store)
    ok, text = runs.load_brief(store.get(card.id))
    assert ok and key not in text and "[redacted]" in text
    assert len(text) < runs.BRIEF_MAX_CHARS + 100 and "brief cut at" in text


def test_brief_timeout_is_noted(setup, tmp_path, monkeypatch):
    store, projects, _ = setup
    monkeypatch.setattr(runs, "BRIEF_SCRIPT", fake_brief(tmp_path, "import time; time.sleep(5)"))
    monkeypatch.setattr(runs, "BRIEF_TIMEOUT_S", 0.5)
    card = ready_card(store)
    assert runs.load_brief(store.get(card.id)) == (False, "brief unavailable: TimeoutExpired")



def test_brief_redacts_bearer_tokens_and_whole_pem_blocks(setup, tmp_path, monkeypatch):
    store, projects, _ = setup
    tok = "abcDEF123" * 3
    body = ("print('Authorization: Bearer " + tok + "'); "
            "print('-----BEGIN RSA PRIVATE KEY-----'); print('MIIEowIBAAKCAQEA" + "z" * 40 + "'); "
            "print('-----END RSA PRIVATE KEY-----'); print('a bearer of good news, basic functionality')")
    monkeypatch.setattr(runs, "BRIEF_SCRIPT", fake_brief(tmp_path, body))
    ok, text = runs.load_brief(store.get(ready_card(store).id))
    assert ok and tok not in text and "MIIEow" not in text and "PRIVATE KEY" not in text
    assert "a bearer of good news, basic functionality" in text  # prose survives


def test_employee_that_is_not_a_slug_never_reaches_the_script(setup):
    store, projects, _ = setup
    card = ready_card(store, employee="../../etc")
    assert runs.load_brief(store.get(card.id)) == (False, "brief unavailable: employee name is not a roster slug")


def test_nul_in_the_brief_is_dropped(setup, tmp_path, monkeypatch):
    store, projects, _ = setup
    monkeypatch.setattr(runs, "BRIEF_SCRIPT", fake_brief(tmp_path, "sys.stdout.write('a\\x00b\\n')"))
    ok, text = runs.load_brief(store.get(ready_card(store).id))
    assert ok and text == "ab"


def test_phone_cancel_synced_during_finalize_is_kept(setup, monkeypatch):
    """T16: finalize checks `running`, then a cancel syncs before its write: the cancel wins."""
    store, projects, _ = setup
    card = ready_card(store)
    real_get = store.get

    def get_then_cancel(card_id):
        c = real_get(card_id)
        if c.status == "running":  # the check sees running; the file is cancelled right after
            c.path.write_text(c.raw.replace("\nstatus: running\n", "\nstatus: cancelled\n"))
        return c
    runner = FakeRunner(edit_and_finish)
    orig_finalize = runs.finalize

    def finalize(*a, **k):
        monkeypatch.setattr(store, "get", get_then_cancel)
        try:
            return orig_finalize(*a, **k)
        finally:
            monkeypatch.setattr(store, "get", real_get)
    monkeypatch.setattr(runs, "finalize", finalize)
    runs.start(store, card.id, projects, detach=False, runner=runner)
    c = store.get(card.id)
    assert c.status == "cancelled"
    assert "finished after the card moved to cancelled; result kept in hq/runs, nothing published" in c.body


def test_an_employee_run_may_read_its_skill_folder_but_not_change_it(tmp_path, monkeypatch):
    folder = tmp_path / "employees" / "pricer"
    folder.mkdir(parents=True)
    monkeypatch.setenv("HQ_EMPLOYEES", str(tmp_path / "employees"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    assert runs.employee_dirs({"employee": "pricer"}) == (folder.resolve(),)
    link = tmp_path / "claude" / "skills" / "pricer"
    link.parent.mkdir(parents=True)
    link.symlink_to(folder)
    assert runs.employee_dirs({"employee": "pricer"}) == (folder.resolve(), link)
    for name in (None, "missing", "../employees"):
        assert runs.employee_dirs({"employee": name}) == ()
    cmd = ClaudeCliRunner().build_command(RunRequest(1, "p", tmp_path, read_dirs=(folder,)))
    assert cmd[cmd.index("--add-dir") + 1] == str(folder)
    denied = cmd[cmd.index("--disallowedTools"):]
    assert f"Edit(/{folder}/**)" in denied and "Bash(git push *)" in denied
    assert "--add-dir" not in ClaudeCliRunner().build_command(RunRequest(1, "p", tmp_path))


def test_the_agent_is_told_it_is_in_a_sandbox(setup):
    store, projects, _ = setup
    runner = FakeRunner(RunResult("done", summary="ok"))
    runs.start(store, ready_card(store).id, projects, detach=False, runner=runner)
    assert runner.requests[0].env["HQ_SANDBOXED"] == "1"
