"""T21: the Codex reviewer (hq/review.py). FakeReviewer, or a fake `codex` on PATH; never the real one."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hq import review, runs, workspace
from hq.runners import CodexReviewer, FakeReviewer, ReviewOutput
from test_accept import env, git, main_sha, run_card  # noqa: F401

OK = json.dumps({"verdict": "ok", "summary": "Adds the greeting as asked.", "findings": []})
FINDINGS = json.dumps({"verdict": "findings", "summary": "Mostly fine.", "findings": [
    {"severity": "high", "file": "greeting.py", "line": 1, "issue": "Prints to stdout instead of returning."},
    {"severity": "low", "file": "greeting.py", "line": None, "issue": "No test."}]})


def diff_section(prompt: str) -> str:
    return prompt.split("<diff>\n", 1)[1].rsplit("</diff>", 1)[0]


def plain_diff(repo, base, head):
    return subprocess.run(["git", "-C", str(repo), "diff", base, head], capture_output=True, text=True).stdout


# --------------------------------------------------------------------------- bounded, SHA-bound input

def test_fake_reviewer_gets_exactly_the_tested_diff_and_the_card_keeps_its_status(env):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    head, base, before_main = card.get("tested_head_sha"), card.get("tested_base_sha"), main_sha(repo)
    fake = FakeReviewer(OK)
    res = review.review_card(store, card.id, projects, reviewer=fake)
    (req,) = fake.requests
    assert (req.base_sha, req.head_sha) == (base, head)
    assert diff_section(req.prompt) == plain_diff(repo, base, head)
    assert "Task: add a greeting" in req.prompt and req.schema == review.REVIEW_SCHEMA
    assert req.worktree != workspace.worktree_path(repo, card.id)  # a clean checkout of the tested commit
    assert not req.worktree.exists()  # removed after the review
    assert req.prompt.startswith(review.INSTRUCTIONS)  # static part first, so it can be cached
    assert res.review == "ok" and res.head_sha == head and not res.partial
    c = store.get(card.id)
    assert c.get("review") == "ok" and c.get("review_sha") == head and review.current_review(c) == "ok"
    assert c.status == "needs_you" and c.get("needs") == "result_review"  # advisory only
    assert main_sha(repo) == before_main
    assert "## Review (fake, " in c.body and "review of " in c.body
    assert json.loads((runs.run_dir(card.id) / f"review-{head[:12]}.json").read_text())["review"] == "ok"


def test_retry_after_main_moved_reviews_only_the_cards_changes(env):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    branch_base = main_sha(repo)
    (repo / "other.py").write_text("y = 2\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "main moves on")
    card = run_card(store, projects, {"greeting.py": "print('hello')\n"}, card=card)
    assert card.get("tested_base_sha") == main_sha(repo) != branch_base
    fake = FakeReviewer(OK)
    review.review_card(store, card.id, projects, reviewer=fake)
    (req,) = fake.requests
    assert req.base_sha == branch_base  # D16: merge-base, not main at the attempt
    shown = diff_section(req.prompt)
    assert shown == plain_diff(repo, branch_base, card.get("tested_head_sha"))
    assert "greeting.py" in shown and "other.py" not in shown


def test_a_recorded_branch_base_is_used_as_given(env):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    fake = FakeReviewer(OK)
    review.review_card(store, card.id, projects, reviewer=fake, branch_base=card.get("tested_base_sha"))
    assert fake.requests[0].base_sha == card.get("tested_base_sha")


def test_each_attempt_records_where_its_branch_left_main(env):
    """T26 (D16): branch_base_sha per attempt, in the run record and on the card."""
    store, projects, repo, _ = env
    start = main_sha(repo)
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    assert card.get("branch_base_sha") == start
    assert json.loads((runs.run_dir(card.id) / "1.json").read_text())["branch_base_sha"] == start
    (repo / "other.py").write_text("y = 2\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "main moves on")
    card = run_card(store, projects, {"greeting.py": "print('hello')\n"}, card=card)
    assert card.get("tested_base_sha") == main_sha(repo) != start
    assert card.get("branch_base_sha") == start  # the branch still starts at the old main
    assert json.loads((runs.run_dir(card.id) / "2.json").read_text())["branch_base_sha"] == start


def test_the_reviewer_uses_the_recorded_branch_base(env):
    store, projects, repo, _ = env
    first = main_sha(repo)
    (repo / "two.py").write_text("z = 3\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "second")
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    # An older ancestor recorded as the branch start is used as given (merge-base would say `second`).
    store.update(store.get(card.id), lambda c: c.fm.__setitem__("branch_base_sha", first))
    fake = FakeReviewer(OK)
    review.review_card(store, card.id, projects, reviewer=fake)
    assert fake.requests[0].base_sha == first and "two.py" in diff_section(fake.requests[0].prompt)


@pytest.mark.parametrize("bad", ["main", "0" * 40, "not-a-sha"])
def test_an_unusable_recorded_branch_base_falls_back_to_the_merge_base(env, bad):
    store, projects, repo, _ = env
    start = main_sha(repo)
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    store.update(store.get(card.id), lambda c: c.fm.__setitem__("branch_base_sha", bad))
    fake = FakeReviewer(OK)
    res = review.review_card(store, card.id, projects, reviewer=fake)
    assert res.review == "ok" and fake.requests[0].base_sha == start


def test_a_large_diff_is_cut_at_a_file_boundary_and_the_review_is_marked_partial(env, monkeypatch):
    store, projects, repo, _ = env
    monkeypatch.setattr(review, "MAX_DIFF_CHARS", 400)
    card = run_card(store, projects, {"a.py": "a = 1\n" * 20, "b.py": "b = 2\n" * 200})
    fake = FakeReviewer(OK)
    res = review.review_card(store, card.id, projects, reviewer=fake)
    shown = diff_section(fake.requests[0].prompt)
    assert "a/a.py" in shown and "a/b.py" not in shown
    assert res.partial and res.files_shown == 1 and res.files_total == 2
    assert f"{len(shown):,} of {res.diff_chars_total:,} characters shown" in fake.requests[0].prompt
    assert "- b.py" in fake.requests[0].prompt  # the file list still names what was left out
    assert "partial: the reviewer saw 1 of 2 files" in store.get(card.id).body


def test_bound_diff_cuts_a_single_huge_file_at_a_line_end():
    diff = "diff --git a/x b/x\n" + "".join(f"+line {i}\n" for i in range(100))
    shown, files = review.bound_diff(diff, cap=50)
    assert files == 1 and len(shown) <= 50 and shown.endswith("\n")
    assert review.bound_diff(diff, cap=10_000) == (diff, 1)


def test_criteria_come_from_the_title_and_notes_and_are_capped(env, monkeypatch):
    store, projects, _, _ = env
    card = store.create("add a greeting", "demo")
    store.update(card, lambda c: setattr(c, "body", "## Notes\n\nSay hello in French.\n\n" + c.body))
    text = review.acceptance_criteria(store.get(card.id))
    assert "Task: add a greeting" in text and "Say hello in French." in text
    monkeypatch.setattr(review, "MAX_CRITERIA_CHARS", 20)
    assert "criteria cut at 20" in review.acceptance_criteria(store.get(card.id))


# --------------------------------------------------------------------------- refusals before sending

def test_a_worktree_off_the_tested_commit_is_not_reviewed(env):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    (workspace.worktree_path(repo, card.id) / "greeting.py").write_text("print('edited')\n")
    fake = FakeReviewer(OK)
    res = review.review_card(store, card.id, projects, reviewer=fake)
    assert fake.requests == [] and res.review == "unavailable" and "uncommitted" in res.reason
    assert store.get(card.id).get("review") == "unavailable"


def test_a_dirty_secret_scan_keeps_the_diff_from_leaving(env):
    store, projects, _, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    store.update(store.get(card.id), lambda c: c.fm.update(secret_scan="hit"))
    fake = FakeReviewer(OK)
    res = review.review_card(store, card.id, projects, reviewer=fake)
    assert fake.requests == [] and res.review == "unavailable" and "secret scan" in res.reason


def test_a_run_without_changes_has_nothing_to_review(env):
    store, projects, _, _ = env
    card = run_card(store, projects, {})
    fake = FakeReviewer(OK)
    res = review.review_card(store, card.id, projects, reviewer=fake)
    assert fake.requests == [] and res.review == "none"


# --------------------------------------------------------------------------- output and failures

def test_findings_are_written_to_the_card_tied_to_the_head(env):
    store, projects, _, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    res = review.review_card(store, card.id, projects, reviewer=FakeReviewer(FINDINGS))
    c = store.get(card.id)
    assert res.review == "findings" and len(res.findings) == 2
    assert c.get("review") == "findings" and c.get("review_sha") == card.get("tested_head_sha")
    assert "- high: `greeting.py:1` Prints to stdout" in c.body and "- low: `greeting.py` No test." in c.body
    assert c.status == "needs_you"


def test_reviewing_the_same_head_again_replaces_its_section(env):
    store, projects, _, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    review.review_card(store, card.id, projects, reviewer=FakeReviewer(FINDINGS))
    review.review_card(store, card.id, projects, reviewer=FakeReviewer(FINDINGS))
    c = store.get(card.id)
    assert c.body.count("## Review (") == 1 and c.body.count("Prints to stdout") == 1
    assert c.body.rstrip().count("## History") == 1 and c.body.index("## Review") < c.body.index("## History")


def test_an_ok_that_lists_problems_is_shown_as_findings():
    text = json.dumps({"verdict": "ok", "summary": "s", "findings": [
        {"severity": "medium", "file": "a.py", "line": 3, "issue": "x"}]})
    assert review.parse_review(text)[0] == "findings"
    assert review.parse_review("```json\n" + OK + "\n```")[0] == "ok"


@pytest.mark.parametrize("bad", [
    None, "", "not json at all", "[]", json.dumps({"verdict": "great", "summary": "", "findings": []}),
    json.dumps({"verdict": "ok", "summary": "s", "findings": "none"}),
    json.dumps({"verdict": "findings", "summary": "s", "findings": []}),
    json.dumps({"verdict": "findings", "summary": "s", "findings": [{"severity": "urgent", "file": "a",
                                                                     "line": 1, "issue": "x"}]}),
    json.dumps({"verdict": "findings", "summary": "s", "findings": [{"severity": "low", "file": "a",
                                                                     "line": "7", "issue": "x"}]}),
    json.dumps({"verdict": "ok", "summary": 5, "findings": []}),
])
def test_invalid_reviewer_output_means_review_unavailable_never_a_crash(env, bad):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    before_main = main_sha(repo)
    res = review.review_card(store, card.id, projects, reviewer=FakeReviewer(ReviewOutput(bad, exit_code=0)))
    c = store.get(card.id)
    assert res.review == "unavailable" and "invalid reviewer output" in res.reason
    assert c.get("review") == "unavailable" and c.status == "needs_you" and c.get("needs") == "result_review"
    assert "Review the change yourself" in c.body and "unavailable, human review" in c.body
    assert main_sha(repo) == before_main


def test_an_outage_or_a_crashing_reviewer_means_unavailable(env):
    store, projects, _, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    down = FakeReviewer(ReviewOutput(None, exit_code=1, reason="codex exited 1: not logged in"))
    assert review.review_card(store, card.id, projects, reviewer=down).reason == "codex exited 1: not logged in"

    def boom(req):
        raise RuntimeError("bug")
    res = review.review_card(store, card.id, projects, reviewer=FakeReviewer(boom))
    assert res.review == "unavailable" and "RuntimeError" in res.reason


def test_a_reviewer_that_moves_the_worktree_is_not_believed(env):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})

    def sneaky(req):
        (req.worktree / "greeting.py").write_text("print('changed')\n")
        return OK
    res = review.review_card(store, card.id, projects, reviewer=FakeReviewer(sneaky))
    assert res.review == "unavailable" and "changed during the review" in res.reason


def test_a_review_of_an_old_head_is_dropped_and_a_new_attempt_makes_it_stale(env):
    store, projects, _, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    old = review.review(store.get(card.id), workspace.worktree_path(Path(projects["demo"]["repo"]), card.id),
                        FakeReviewer(OK))
    review.record_review(store, card.id, old)
    card = run_card(store, projects, {"greeting.py": "print('hello')\n"}, card=card)
    c = store.get(card.id)
    assert c.get("review") == "ok" and review.current_review(c) == "none"  # stale after the new commit
    assert review.record_review(store, card.id, old) is False
    assert "dropped: the card is now at" in store.get(card.id).body


# --------------------------------------------------------------------------- the codex invocation

FAKE_CODEX = r'''#!PYTHON
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
with open(os.environ["FAKE_CODEX_LOG"], "w") as f:
    json.dump({"args": args, "stdin": prompt, "cwd": os.getcwd()}, f)
out = args[args.index("--output-last-message") + 1]
with open(out, "w") as f:
    f.write(os.environ.get("FAKE_CODEX_OUT", ""))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 800,
                                                      "output_tokens": 90}}))
sys.exit(int(os.environ.get("FAKE_CODEX_EXIT", "0")))
'''


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "codex"
    exe.write_text(FAKE_CODEX.replace("PYTHON", sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    log = tmp_path / "codex.json"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_OUT", OK)
    monkeypatch.setenv("FAKE_CODEX_EXIT", "0")
    return lambda: json.loads(log.read_text())


def test_codex_runs_read_only_in_a_clean_checkout_with_the_prompt_on_stdin(env, fake_codex):
    store, projects, repo, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    res = review.review_card(store, card.id, projects, reviewer=CodexReviewer())
    call = fake_codex()
    args = call["args"]
    wt = args[args.index("--cd") + 1]
    assert args[0] == "exec" and args[args.index("--sandbox") + 1] == "read-only"
    assert wt != str(workspace.worktree_path(repo, card.id)) and f"review-{card.id}-" in wt
    assert os.path.realpath(call["cwd"]) == os.path.realpath(wt)
    assert "--ephemeral" in args and args[-1] == "-"
    assert json.loads(open(args[args.index("--output-schema") + 1]).read()) == review.REVIEW_SCHEMA
    assert diff_section(call["stdin"]) == plain_diff(repo, card.get("tested_base_sha"), card.get("tested_head_sha"))
    assert not any("diff --git" in a for a in args)  # the material never goes on the command line
    assert res.review == "ok" and res.reviewer == "codex" and res.tokens_total == 1290


def test_codex_failures_end_as_unavailable(env, fake_codex, monkeypatch):
    store, projects, _, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    monkeypatch.setenv("FAKE_CODEX_OUT", "")
    monkeypatch.setenv("FAKE_CODEX_EXIT", "2")
    res = review.review_card(store, card.id, projects, reviewer=CodexReviewer())
    assert res.review == "unavailable" and res.reason.startswith("codex exited 2")
    monkeypatch.setenv("FAKE_CODEX_OUT", FINDINGS)  # an answer from a run that then failed is not used
    res = review.review_card(store, card.id, projects, reviewer=CodexReviewer())
    assert res.review == "unavailable" and res.findings == []
    res = review.review_card(store, card.id, projects, reviewer=CodexReviewer(binary="no-such-codex-binary"))
    assert res.review == "unavailable" and "not installed" in res.reason



def test_files_the_secret_scan_never_saw_are_not_where_the_reviewer_runs(env):
    """A setup hook copied a .env into the card's worktree: ignored by git, so never scanned."""
    store, projects, repo, _ = env
    (repo / ".gitignore").write_text(".env\n")
    subprocess.run(["git", "-C", str(repo), "add", ".gitignore"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "ignore .env"], check=True)
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    wt = workspace.worktree_path(repo, card.id)
    (wt / ".env").write_text("API_KEY=from-the-setup-hook\n")
    seen = {}

    def look(req):
        seen["env"] = (req.worktree / ".env").exists()
        seen["code"] = (req.worktree / "greeting.py").exists()
        seen["head"] = subprocess.run(["git", "-C", str(req.worktree), "rev-parse", "HEAD"],
                                      capture_output=True, text=True).stdout.strip()
        return OK
    res = review.review_card(store, card.id, projects, reviewer=FakeReviewer(look))
    assert res.review == "ok" and seen == {"env": False, "code": True, "head": card.get("tested_head_sha")}
    assert (wt / ".env").exists()  # the card's own worktree is untouched



def test_cli_review(env, monkeypatch, capsys):
    from hq import cli
    store, projects, repo, _ = env
    card = run_card(store, projects, {"greeting.py": "print('hi')\n"})
    monkeypatch.setattr(cli, "make_store", lambda: store)
    monkeypatch.setattr(cli, "load_projects", lambda: projects)
    monkeypatch.setattr(review, "CodexReviewer", lambda *a, **k: FakeReviewer(OK))
    assert cli.main(["review", str(card.id)]) == 0
    assert f"#{card.id} review ok" in capsys.readouterr().out
