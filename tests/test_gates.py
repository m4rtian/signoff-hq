import os
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from hq import gates, runs
from hq.runners import FakeRunner, RunResult
from hq.store import Store, parse

needs_sandbox = pytest.mark.skipif(bool(os.environ.get("HQ_SANDBOXED")),
                                   reason="sandbox-exec cannot run inside another sandbox")

FAKE_KEY = "sk-ant-" + "a1B2c3D4e5F6g7H8i9J0k1L2"  # built at runtime so this file holds no key-shaped literal


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@t")
    git(r, "config", "user.name", "t")
    (r / "app.py").write_text("x = 1\n")
    git(r, "add", ".")
    git(r, "commit", "-q", "-m", "init")
    return r


def commit(repo, files: dict):
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    for name, text in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    return base


def test_secret_scan_reports_location_not_value(repo):
    base = commit(repo, {"cfg.py": f"x = 2\nKEY = '{FAKE_KEY}'\n", ".env": "A=b\n", ".env.example": "A=\n"})
    g = gates.run_gates(repo, base, {})
    assert g.secret_scan == "hit"
    assert "cfg.py:2 (api key)" in g.secret_hits and ".env (.env file)" in g.secret_hits
    assert not any(".env.example" in h for h in g.secret_hits)
    assert not any(FAKE_KEY in h for h in g.secret_hits)
    assert "possible secret in the changes" in g.blocking


def test_ordinary_code_is_clean(repo):
    base = commit(repo, {"auth.py": "token = request.headers['x']\npassword = get_password()\n"})
    g = gates.run_gates(repo, base, {})
    assert g.secret_scan == "clean" and g.blocking == []


def test_ci_guard(repo):
    base = commit(repo, {".github/workflows/ci.yml": "on: push\n"})
    g = gates.run_gates(repo, base, {})
    assert g.ci_guard == "hit" and g.ci_files == [".github/workflows/ci.yml"]
    assert any("CI config" in b for b in g.blocking)


@pytest.mark.usefixtures("stand_in_sandbox")
def test_tests_pass_and_fail_are_recorded(repo):
    base = commit(repo, {"a.py": "y = 1\n"})
    assert gates.run_gates(repo, base, {"test_command": "true"}).tests == "pass"
    g = gates.run_gates(repo, base, {"test_command": "echo boom; exit 3"})
    assert g.tests == "fail" and "boom" in g.tests_output and "tests failed" in g.blocking
    assert gates.run_gates(repo, base, {"test_command": "false"}, run_tests=False).tests == "none"


@pytest.mark.usefixtures("stand_in_sandbox")
def test_negative_check_must_fail(repo):
    base = commit(repo, {"a.py": "y = 1\n"})
    assert gates.run_gates(repo, base, {"negative_command": "false"}).negative == "pass"
    assert gates.run_gates(repo, base, {"negative_command": "true"}).negative == "fail"


@needs_sandbox
def test_sandbox_blocks_writes_outside_and_network_and_secrets(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_SECRET", "hunter2")
    import uuid
    outside = Path.home() / f".hq-sandbox-probe-{uuid.uuid4().hex}"  # temp dirs are allowed, home is not
    try:
        code, out = gates.run_sandboxed(f"touch inside.txt && touch {outside}", repo, {})
        assert (repo / "inside.txt").exists() and not outside.exists() and code != 0
    finally:
        outside.unlink(missing_ok=True)
    code, out = gates.run_sandboxed("echo ${FAKE_SECRET:-scrubbed}", repo, {})
    assert out.strip() == "scrubbed"
    code, _ = gates.run_sandboxed("curl -s -m 5 https://example.com", repo, {})
    assert code != 0


def test_scan_text_for_outbound_messages():
    assert gates.scan_text(f"deploy with {FAKE_KEY}") == ["api key"]
    assert gates.scan_text("HQ #3 done: add docstring") == []


@pytest.mark.usefixtures("stand_in_sandbox")
def test_run_with_a_leaked_secret_is_flagged_on_the_card(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("HQ_WORKTREES", str(tmp_path / "wt"))
    monkeypatch.setenv("HQ_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("HQ_NOTIFY", "0")
    store = Store(tmp_path / "hq", tmp_path / "state", clock=lambda: datetime(2026, 12, 12, 10, 0))
    projects = {"demo": {"repo": str(repo), "agent_tasks": True, "test_command": "true"}}
    card = store.create("wire the api", "demo", kind="agent")
    store.ready(card.id)

    def leak(req):
        (req.worktree / "client.py").write_text(f"KEY = '{FAKE_KEY}'\n")
        return RunResult("done", summary="wired it")

    runs.start(store, card.id, projects, detach=False, runner=FakeRunner(leak))
    fm, _, body = parse(store.get(card.id).path.read_text())
    assert fm["tests"] == "pass" and fm["secret_scan"] == "hit" and fm["ci_guard"] == "clean"
    assert fm["tested_head_sha"] and fm["tested_base_sha"]
    assert "⛔ blocks push and accept: possible secret" in body and "client.py:1 (api key)" in body
    assert FAKE_KEY not in body
    assert "checks failed: possible secret" in body


@needs_sandbox
def test_sandbox_allows_localhost_servers_but_no_outside_host(repo):
    server = ("import socket,threading;s=socket.socket();s.bind(('127.0.0.1',0));s.listen(1);"
              "p=s.getsockname()[1];threading.Thread(target=lambda:s.accept(),daemon=True).start();"
              "c=socket.create_connection(('127.0.0.1',p),timeout=5);print('local-ok')")
    code, out = gates.run_sandboxed(f'python3 -c "{server}"', repo, {})
    assert code == 0 and "local-ok" in out
    for cmd in ("curl -s -m 5 http://1.1.1.1", "curl -s -m 5 https://example.com"):
        assert gates.run_sandboxed(cmd, repo, {})[0] != 0


def test_quoted_key_json_secret_is_found(repo):
    value = "Zq" + "8xW3vB7nK2mP5rT9"  # built at runtime
    base = commit(repo, {"conf.json": f'{{\n  "client_secret": "{value}",\n  "access_token": "{value}"\n}}\n',
                         "ok.json": '{"token": "short", "password_hint": "use the manager"}\n'})
    g = gates.run_gates(repo, base, {})
    assert "conf.json:2 (assigned secret)" in g.secret_hits and "conf.json:3 (assigned secret)" in g.secret_hits
    assert not any("ok.json" in h for h in g.secret_hits) and not any(value in h for h in g.secret_hits)


# T24 / D14: the secret scan fails closed

def test_secret_in_non_ascii_filename_is_found(repo):
    base = commit(repo, {"café/clé.py": f"KEY = '{FAKE_KEY}'\n"})
    g = gates.run_gates(repo, base, {})
    assert g.secret_scan == "hit" and "café/clé.py:1 (api key)" in g.secret_hits


def test_secret_in_filename_git_always_quotes_is_found(repo):
    # a tab or a double quote is C-quoted even with core.quotepath=off
    base = commit(repo, {'we"ird\tname.py': f"KEY = '{FAKE_KEY}'\n"})
    g = gates.run_gates(repo, base, {})
    assert g.secret_scan == "hit" and 'we"ird\tname.py:1 (api key)' in g.secret_hits


def test_diff_failure_blocks_instead_of_passing(repo):
    commit(repo, {"cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    g = gates.run_gates(repo, "0" * 40, {})
    assert g.secret_scan == "error" and g.ci_guard == "error"
    assert "secret scan could not run" in g.blocking and "CI guard could not run" in g.blocking
    assert g.secret_error and FAKE_KEY not in g.secret_error
    assert any("secret scan error" in l for l in gates.describe(g))


def test_added_line_that_looks_like_a_header_does_not_hide_the_next_one(repo):
    base = commit(repo, {"notes.md": f"++ b/elsewhere.md\nKEY = '{FAKE_KEY}'\n"})
    g = gates.run_gates(repo, base, {})
    assert g.secret_scan == "hit" and g.secret_hits == ["notes.md:2 (api key)"]


def test_form_feed_does_not_hide_the_rest_of_a_line(repo):
    base = commit(repo, {"cfg.py": f"x = 1\x0cKEY = '{FAKE_KEY}'\n"})
    g = gates.run_gates(repo, base, {})
    assert g.secret_hits == ["cfg.py:1 (api key)"]


def test_non_utf8_content_is_still_scanned(repo):
    base = commit(repo, {"a.py": "x = 1\n"})
    (repo / "latin.py").write_bytes(b"# caf\xe9\nKEY = '" + FAKE_KEY.encode() + b"'\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "latin")
    g = gates.run_gates(repo, base, {})
    assert g.secret_scan == "hit" and "latin.py:2 (api key)" in g.secret_hits


def test_unquote_path():
    assert gates.unquote_path(b"b/plain.py") == b"b/plain.py"
    assert gates.unquote_path(b'"b/caf\\303\\251.py"') == "b/café.py".encode()
    assert gates.unquote_path(b'"b/a\\tb\\"c\\\\d"') == b'b/a\tb"c\\d'
    assert gates.unquote_path(b'"b/raw\xff\\t.py"') == b"b/raw\xff\t.py"  # not UTF-8: no crash
    with pytest.raises(gates.ScanError):
        gates.unquote_path(b'"b/bad\\q"')


def test_bare_carriage_return_does_not_hide_the_rest_of_a_line(repo):
    base = commit(repo, {"a.py": "x = 1\n"})
    (repo / "cr.py").write_bytes(b"x = 1\rKEY = '" + FAKE_KEY.encode() + b"'\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "cr")
    assert gates.run_gates(repo, base, {}).secret_hits == ["cr.py:1 (api key)"]


def test_diff_attribute_and_binary_files_are_still_scanned(repo):
    base = commit(repo, {".gitattributes": "*.py -diff\n", "hidden.py": f"KEY = '{FAKE_KEY}'\n"})
    (repo / "blob.dat").write_bytes(b"\x00\x01" + f"KEY = '{FAKE_KEY}'".encode() + b"\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "bin")
    hits = gates.run_gates(repo, base, {}).secret_hits
    assert "hidden.py:1 (api key)" in hits and "blob.dat:1 (api key)" in hits


def test_user_diff_prefix_config_does_not_break_the_scan(repo):
    git(repo, "config", "diff.noprefix", "true")
    base = commit(repo, {"ok.py": "x = 2\n", "cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    g = gates.run_gates(repo, base, {})
    assert g.secret_scan == "hit" and g.secret_hits == ["cfg.py:1 (api key)"]


def test_path_with_a_space_is_reported_without_the_trailing_tab(repo):
    base = commit(repo, {"my cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    assert gates.run_gates(repo, base, {}).secret_hits == ["my cfg.py:1 (api key)"]


def test_scan_covers_the_recorded_head(repo):
    base = commit(repo, {"cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    g = gates.run_gates(repo, base, {})
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert g.head_sha == head and g.secret_hits == ["cfg.py:1 (api key)"]
    # a later commit is not what was scanned
    commit(repo, {"later.py": f"KEY = '{FAKE_KEY}'\n"})
    assert gates.added_lines(repo, base, head) == [("cfg.py", 1, f"KEY = '{FAKE_KEY}'")]


# S13: a secret an earlier attempt added and a later one removed is folded out of the history

def _on_card_branch(repo):
    git(repo, "checkout", "-q", "-b", "hq/7")
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "main"], capture_output=True, text=True).stdout.strip()


def _count(repo, rng):
    return int(subprocess.run(["git", "-C", str(repo), "rev-list", "--count", rng],
                              capture_output=True, text=True).stdout)


def test_secret_removed_later_is_squashed_out_of_the_branch(repo):
    base = _on_card_branch(repo)
    commit(repo, {"cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    commit(repo, {"cfg.py": "import os\nKEY = os.environ['KEY']\n", "b.py": "y = 2\n"})
    note = gates.squash_secret_history(repo, base, "hq: #7 squashed")
    assert note and "squashed 2 commits" in note and FAKE_KEY not in note
    assert _count(repo, f"{base}..HEAD") == 1
    assert gates.scan_outgoing(repo, "HEAD", exclude=[base])[1] == []
    assert (repo / "b.py").read_text() == "y = 2\n" and "environ" in (repo / "cfg.py").read_text()


def test_no_squash_when_the_secret_is_still_there_or_never_was(repo):
    base = _on_card_branch(repo)
    commit(repo, {"a.py": "a = 1\n"})
    commit(repo, {"b.py": "b = 1\n"})
    assert gates.squash_secret_history(repo, base, "m") is None  # no secret at all
    commit(repo, {"cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    assert gates.squash_secret_history(repo, base, "m") is None  # still in the tree: the gate blocks
    assert _count(repo, f"{base}..HEAD") == 3


def test_squash_never_rewrites_what_a_remote_already_has(repo):
    base = _on_card_branch(repo)
    commit(repo, {"cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    pushed = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    git(repo, "update-ref", "refs/remotes/origin/hq/7", pushed)
    commit(repo, {"cfg.py": "KEY = None\n"})
    commit(repo, {"b.py": "b = 1\n"})
    assert gates.squash_secret_history(repo, base, "m") is None  # the key is already out there
    assert _count(repo, f"{base}..HEAD") == 3


def test_squash_leaves_a_caught_up_branch_alone_once_a_remote_has_part_of_it(repo):
    base = _on_card_branch(repo)
    commit(repo, {"a.py": "a = 1\n"})
    git(repo, "update-ref", "refs/remotes/origin/hq/7", "HEAD")
    commit(repo, {"cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    git(repo, "checkout", "-q", "main")
    commit(repo, {"m.py": "m = 1\n"})
    git(repo, "checkout", "-q", "hq/7")
    git(repo, "merge", "-q", "--no-edit", "main")
    commit(repo, {"cfg.py": "KEY = None\n"})
    assert gates.squash_secret_history(repo, base, "m") is None


# --------------------------------------------------------------------------- warnings: shown, never a block

def test_instruction_and_deploy_changes_warn_without_blocking(repo):
    base = commit(repo, {"AGENTS.md": "x\n", "sub/claude.md": "x\n", ".claude/settings.json": "{}\n",
                         "railway.toml": "x\n", "compose.yaml": "x\n", "launchers/My Job": "x\n",
                         "docs/agents-guide.md": "x\n", "deploy_notes.md": "x\n"})
    g = gates.run_gates(repo, base, {})
    assert set(g.rule_files) == {"AGENTS.md", "sub/claude.md", ".claude/settings.json"}
    assert set(g.deploy_files) == {"railway.toml", "compose.yaml", "launchers/My Job"}
    assert g.blocking == []
    text = "\n".join(gates.describe(g))
    assert "⚠ agent instructions changed" in text and "⚠ deploy files changed" in text


def test_a_deleted_instruction_file_is_flagged(repo):
    commit(repo, {"AGENTS.md": "rules\n"})
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    git(repo, "rm", "-q", "AGENTS.md")
    git(repo, "commit", "-q", "-m", "drop")
    assert gates.run_gates(repo, base, {}).rule_files == ["AGENTS.md"]


def test_removed_commented_out_and_uncollected_tests_are_flagged(repo):
    commit(repo, {"tests/test_a.py": "def test_one():\n    pass\n\ndef test_two():\n    pass\n",
                  "tests/test_b.py": "def test_three():\n    pass\n"})
    base = commit(repo, {"tests/test_a.py": "# def test_one():\n#    pass\n\ndef test_two():\n    pass\n"})
    git(repo, "mv", "tests/test_b.py", "tests/b.py")  # pytest no longer collects it
    git(repo, "commit", "-q", "-m", "hide")
    g = gates.run_gates(repo, base, {})
    assert g.tests_removed == ["test_one", "test_three"] and g.blocking == []


def test_moved_and_edited_tests_are_not_flagged(repo):
    skip = "@pytest.mark.skip" + "\n"
    commit(repo, {"tests/test_a.py": skip + "def test_one():\n    assert 1\n"})
    base = commit(repo, {"tests/test_b.py": skip + "def test_one():\n    assert 2\n", "tests/test_a.py": ""})
    g = gates.run_gates(repo, base, {})
    assert g.tests_removed == [] and g.tests_skipped == [] and g.warnings == []


def test_new_skips_and_ignores_are_flagged_with_their_line(repo):
    base = commit(repo, {"tests/test_a.py": "import pytest\n@pytest.mark." + "skip\ndef test_one():\n    pass\n",
                         "pytest.ini": "[pytest]\naddopts = --ignore=tests/slow\n",
                         "web/a.test.ts": "it.skip('works', () => {})\n",
                         "app.py": "pytest.skip('not a test file')\n"})
    assert set(gates.run_gates(repo, base, {}).tests_skipped) == {"tests/test_a.py:2", "pytest.ini:2", "web/a.test.ts:1"}


def test_warning_names_are_cleaned_and_capped():
    g = gates.GateResult(rule_files=["a\n# x`y`/CLAUDE.md"], tests_removed=[f"test_{i}" for i in range(12)])
    assert g.warnings == ["agent instructions changed: a?# x?y?/CLAUDE.md",
                          "tests removed or renamed: " + ", ".join(f"test_{i}" for i in range(10)) + " and 2 more"]


@pytest.mark.parametrize("output, n", [
    ("....\n399 passed, 30 skipped in 118.26s (0:01:58)\n", 30), ("== 2 failed, 1 skipped, 3 warnings in 0.10s ==", 1),
    ("4 skipped in 0.02s", 4), ("Ran 499 tests in 7.6s\n\nOK (skipped=1)\n", 1),
    ("FAILED (failures=2, skipped=3)", 3), ("Tests:       2 skipped, 5 passed, 7 total", 2),
    ("\x1b[2m      Tests \x1b[22m 3 passed | 2 skipped (5)", 2), ("Ran 46 tests in 0.4s\n\nOK\n", 0),
    ("10 passed in 1.0s", 0), ("test_one: 9 skipped rows are fine", 0)])
def test_count_skipped_reads_the_runners_own_summary(output, n):
    assert gates.count_skipped(output) == n


@pytest.mark.usefixtures("stand_in_sandbox")
def test_skipped_tests_show_and_warn_beyond_what_the_project_expects(repo):
    base = commit(repo, {"a.py": "a = 1\n"})
    project = {"test_command": "echo '5 passed, 2 skipped in 0.1s'"}
    g = gates.run_gates(repo, base, project)
    assert g.tests == "pass" and g.blocking == [] and "2 tests did not run" in g.warnings[0]
    assert "tests **pass** (2 skipped)" in gates.describe(g)[0]
    quiet = gates.run_gates(repo, base, {**project, "expected_skips": 2})
    assert quiet.warnings == [] and "(2 skipped)" in gates.describe(quiet)[0]
    assert "normally skips 1" in gates.run_gates(repo, base, {**project, "expected_skips": 1}).warnings[0]


def test_an_employees_own_files_warn_but_its_lessons_do_not(repo):
    base = commit(repo, {f"employees/pricer/{f}": "x\n" for f in (
        "references/core.md", "STANDARD.md", "knowledge/CORE.md", "TRIALS.md", "lessons/demo.md")}
        | {"docs/employees/pricer/notes.md": "x\n"})
    assert set(gates.run_gates(repo, base, {}).rule_files) == {
        "employees/pricer/references/core.md", "employees/pricer/STANDARD.md",
        "employees/pricer/knowledge/CORE.md", "employees/pricer/TRIALS.md"}
