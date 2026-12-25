"""T17: hq pr (hq/land.py). A real bare origin in tmp and a fake gh on PATH."""

import json
import os
import stat
import sys

import pytest

from hq import cli, land, runs
from hq.store import HQError
from test_accept import FAKE_KEY, cancel_on_disk, env, git, history, run_card  # noqa: F401

FAKE_GH = r'''#!PYTHON
import json, os, sys
args = sys.argv[1:]
body = sys.stdin.read() if "--body-file" in args else None
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(json.dumps({"args": args, "body": body}) + "\n")
if os.environ.get("FAKE_GH_FAIL") and args[:2] == os.environ["FAKE_GH_FAIL"].split():
    print("HTTP 502: bad gateway", file=sys.stderr); sys.exit(1)
if args[:2] == ["pr", "list"]:
    print(os.environ.get("FAKE_GH_LIST", "[]"))
elif args[:2] == ["pr", "create"]:
    print("https://github.com/x/demo/pull/9")
'''


@pytest.fixture
def gh_env(env, tmp_path, monkeypatch):
    store, projects, repo, _ = env
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "main")
    projects["demo"]["remote"] = "github"
    projects["demo"]["github"] = "x/demo"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH.replace("PYTHON", sys.executable))
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    log = tmp_path / "gh.jsonl"
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    monkeypatch.delenv("FAKE_GH_FAIL", raising=False)
    monkeypatch.delenv("FAKE_GH_LIST", raising=False)

    def calls():
        return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    return store, projects, repo, origin, calls


def remote_branch(origin, card_id):
    return git(origin, "for-each-ref", "--format=%(objectname)", f"refs/heads/hq/{card_id}")


def test_pr_pushes_the_tested_head_and_creates_the_pr_with_the_checks(gh_env):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"}, employee="pricing-analyst")
    head = card.get("tested_head_sha")
    res = land.pr(store, card.id, projects)
    assert res.action == "created" and res.url == "https://github.com/x/demo/pull/9"
    assert remote_branch(origin, card.id) == head
    create = [c for c in calls() if c["args"][:2] == ["pr", "create"]][0]
    assert ["--base", "main"] == create["args"][4:6] and f"hq: #{card.id} add a greeting" in create["args"]
    body = create["body"]
    assert f"tested head: `{head}`" in body and "per-commit scan: 1 outgoing commit(s), no secrets" in body
    assert "secret scan **clean**" in body and ["--repo", "x/demo"] == create["args"][2:4] and f"hq accept {card.id}" in body and "did it" not in body
    c = store.get(card.id)
    assert c.get("pushed_sha") == head and c.get("pr_url") == res.url and c.status == "needs_you"
    assert "PR created: https://github.com/x/demo/pull/9" in c.body


def test_secret_added_then_removed_across_attempts_blocks_the_push(gh_env, monkeypatch):
    """The backstop: HQ normally squashes such a branch after the run (S13); if it didn't, the push stops."""
    store, projects, repo, origin, calls = gh_env
    monkeypatch.setattr(runs.gates, "squash_secret_history", lambda *a, **k: None)
    card = run_card(store, projects, {"cfg.py": f"KEY = '{FAKE_KEY}'\n"})
    card = run_card(store, projects, {"cfg.py": "KEY = os.environ['KEY']\n"}, card=card)
    assert card.get("tested_head_sha") and card.status == "needs_you"
    with pytest.raises(HQError, match="a later commit removing it is not enough"):
        land.pr(store, card.id, projects)
    assert remote_branch(origin, card.id) == "" and not calls()
    assert "pr stopped: possible secret" in history(store, card.id)


def test_ci_change_blocks_until_allow_ci(gh_env):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    wt = runs.workspace.worktree_path(repo, card.id)
    (wt / ".github").mkdir()
    (wt / ".github" / "ci.yml").write_text("on: push\n")
    git(wt, "add", ".")
    git(wt, "commit", "-q", "-m", "ci")
    head = git(wt, "rev-parse", "HEAD")
    store.update(store.get(card.id), lambda c: c.fm.__setitem__("tested_head_sha", head))
    with pytest.raises(HQError, match=r"commits change CI config \(\.github/ci\.yml\)"):
        land.pr(store, card.id, projects)
    assert remote_branch(origin, card.id) == ""
    land.pr(store, card.id, projects, allow_ci=True)
    assert remote_branch(origin, card.id) == head
    body = [c for c in calls() if c["args"][:2] == ["pr", "create"]][0]["body"]
    assert "CI config changes allowed by Owner (hq pr --allow-ci): `.github/ci.yml`" in body


def test_gh_failure_after_push_is_finished_by_a_rerun(gh_env, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    monkeypatch.setenv("FAKE_GH_FAIL", "pr create")
    res = land.pr(store, card.id, projects)
    assert res.url is None and "rerun hq pr" in res.action
    assert remote_branch(origin, card.id) == card.get("tested_head_sha")
    assert f"rerun hq pr {card.id}" in history(store, card.id)
    monkeypatch.delenv("FAKE_GH_FAIL")
    res = land.pr(store, card.id, projects)  # same SHA: the push is a no-op, the PR gets created
    assert res.action == "created" and store.get(card.id).get("pr_url")


def test_an_open_pr_is_updated_and_a_closed_one_reopened(gh_env, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    monkeypatch.setenv("FAKE_GH_LIST", json.dumps([{"number": 4, "url": "u4", "state": "OPEN"}]))
    assert land.pr(store, card.id, projects).action == "updated"
    assert [c["args"][:3] for c in calls()][-1] == ["pr", "edit", "4"]
    monkeypatch.setenv("FAKE_GH_LIST", json.dumps([{"number": 4, "url": "u4", "state": "CLOSED"}]))
    assert land.pr(store, card.id, projects).action == "reopened"
    assert ["pr", "reopen", "4"] in [c["args"][:3] for c in calls()]


def test_a_retry_after_a_push_updates_the_remote_branch(gh_env):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    land.pr(store, card.id, projects)
    card = run_card(store, projects, {"g.py": "y = 3\n"}, card=card)
    land.pr(store, card.id, projects)
    assert remote_branch(origin, card.id) == card.get("tested_head_sha")


def test_someone_elses_remote_branch_is_never_overwritten(gh_env, tmp_path):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(other))
    git(other, "config", "user.email", "o@o")
    git(other, "config", "user.name", "o")
    git(other, "commit", "-q", "--allow-empty", "-m", "someone else")
    git(other, "push", "-q", "origin", f"HEAD:refs/heads/hq/{card.id}")
    theirs = remote_branch(origin, card.id)
    with pytest.raises(HQError, match="not where HQ last pushed it .*nothing was overwritten"):
        land.pr(store, card.id, projects)
    assert remote_branch(origin, card.id) == theirs and not store.get(card.id).get("pushed_sha")


def test_cancel_before_the_push_pushes_nothing(gh_env, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    real = land.pr_body

    def body_then_cancel(*a, **k):
        cancel_on_disk(store, card.id)
        return real(*a, **k)
    monkeypatch.setattr(land, "pr_body", body_then_cancel)
    with pytest.raises(land.Refusal, match="now cancelled; nothing was pushed"):
        land.pr(store, card.id, projects)
    assert remote_branch(origin, card.id) == ""


def test_refusals(gh_env, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    projects["demo"]["remote"] = "none"
    with pytest.raises(land.Refusal, match="land it with hq accept"):
        land.pr(store, card.id, projects)
    projects["demo"]["remote"] = "github"
    real_which = land.shutil.which
    monkeypatch.setattr(land.shutil, "which", lambda *_: None)
    with pytest.raises(land.Refusal, match="gh\\) is not installed"):
        land.pr(store, card.id, projects)
    monkeypatch.setattr(land.shutil, "which", real_which)  # never undo(): it resets the env fixtures too
    empty = run_card(store, projects, {})
    with pytest.raises(HQError, match="nothing to push"):
        land.pr(store, empty.id, projects)
    git(repo, "merge", "--no-ff", "-q", "-m", "hand", f"hq/{card.id}")
    with pytest.raises(HQError, match=f"finish with hq accept {card.id}"):
        land.pr(store, card.id, projects)
    assert remote_branch(origin, card.id) == ""


def test_cli_pr(gh_env, monkeypatch, capsys, owner_confirms):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    monkeypatch.setattr(cli, "make_store", lambda: store)
    monkeypatch.setattr(cli, "load_projects", lambda: projects)
    assert cli.main(["pr", str(card.id)]) in (0, None)
    assert f"#{card.id} PR created: https://github.com/x/demo/pull/9" in capsys.readouterr().out



# --------------------------------------------------------------------------- review fixes

def test_an_unpushed_local_commit_outside_the_tested_range_is_scanned(gh_env):
    """The card's base is a local main commit that never reached origin and holds a secret."""
    store, projects, repo, origin, calls = gh_env
    (repo / "cfg.py").write_text(f"KEY = '{FAKE_KEY}'\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "local only")
    (repo / "cfg.py").write_text("KEY = None\n")
    git(repo, "commit", "-qam", "removed again")
    card = run_card(store, projects, {"g.py": "y = 2\n"})  # base = local main, above both
    with pytest.raises(HQError, match="possible secret"):
        land.pr(store, card.id, projects)
    assert remote_branch(origin, card.id) == ""


def test_the_merge_is_checked_against_origin_main_and_a_move_stops_the_push(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(other))
    git(other, "config", "user.email", "o@o")
    git(other, "config", "user.name", "o")
    real = land.pr_body

    def move_origin_main(*a, **k):
        git(other, "commit", "-q", "--allow-empty", "-m", "merged on GitHub meanwhile")
        git(other, "push", "-q", "origin", "HEAD:main")
        return real(*a, **k)
    monkeypatch.setattr(land, "pr_body", move_origin_main)
    with pytest.raises(HQError, match="origin's main moved during the checks"):
        land.pr(store, card.id, projects)
    assert remote_branch(origin, card.id) == ""
    monkeypatch.setattr(land, "pr_body", real)
    land.pr(store, card.id, projects)  # rerun: fetches the new main and checks against it
    assert git(origin, "rev-parse", "main")[:10] in store.get(card.id).body


def test_a_crash_after_the_push_is_finished_by_a_rerun(gh_env, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    real = store.update
    hits = {"n": 0}

    def crash_on_record(c, fn):
        if getattr(fn, "__name__", "") == "pushed" and not hits["n"]:
            hits["n"] += 1
            raise RuntimeError("killed")
        return real(c, fn)
    monkeypatch.setattr(store, "update", crash_on_record)
    with pytest.raises(RuntimeError):
        land.pr(store, card.id, projects)
    head = card.get("tested_head_sha")
    assert remote_branch(origin, card.id) == head and not store.get(card.id).get("pushed_sha")
    res = land.pr(store, card.id, projects)  # origin already has exactly our head: adopt it
    assert res.action == "created" and store.get(card.id).get("pushed_sha") == head


def test_a_rerun_after_a_gh_failure_skips_the_checks(gh_env, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    monkeypatch.setenv("FAKE_GH_FAIL", "pr create")
    land.pr(store, card.id, projects)
    monkeypatch.delenv("FAKE_GH_FAIL")
    monkeypatch.setattr(land, "_merge_and_check", lambda *a, **k: pytest.fail("checks ran again"))
    res = land.pr(store, card.id, projects)
    assert res.action == "created" and "resumed at the PR step" in res.notes[0]


def test_cross_repo_and_other_base_prs_are_never_touched(gh_env, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    monkeypatch.setenv("FAKE_GH_LIST", json.dumps([
        {"number": 5, "url": "fork", "state": "OPEN", "isCrossRepository": True, "headRefName": f"hq/{card.id}",
         "baseRefName": "main"},
        {"number": 6, "url": "dev", "state": "OPEN", "isCrossRepository": False, "headRefName": f"hq/{card.id}",
         "baseRefName": "develop"}]))
    assert land.pr(store, card.id, projects).action == "created"
    assert not [c for c in calls() if c["args"][:2] in (["pr", "edit"], ["pr", "reopen"])]


def test_a_second_push_url_is_refused(gh_env):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    git(repo, "remote", "set-url", "--add", "--push", "origin", str(origin))
    git(repo, "remote", "set-url", "--add", "--push", "origin", "git@github.com:x/mirror.git")
    with pytest.raises(land.Refusal, match="exactly one URL"):
        land.pr(store, card.id, projects)


def test_ci_file_added_and_removed_across_commits_still_needs_allow_ci(gh_env):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    wt = runs.workspace.worktree_path(repo, card.id)
    (wt / ".github").mkdir()
    (wt / ".github" / "x.yml").write_text("on: push\n")
    git(wt, "add", ".")
    git(wt, "commit", "-q", "-m", "add ci")
    git(wt, "rm", "-q", ".github/x.yml")
    git(wt, "commit", "-q", "-m", "drop ci")
    store.update(store.get(card.id), lambda c: c.fm.__setitem__("tested_head_sha", git(wt, "rev-parse", "HEAD")))
    with pytest.raises(HQError, match=r"commits change CI config \(\.github/x\.yml\)"):
        land.pr(store, card.id, projects)


def test_pr_body_escapes_agent_chosen_file_names():
    from types import SimpleNamespace
    card = SimpleNamespace(id=4, get=lambda k, d=None: {"project": "demo"}.get(k, d))
    g = land.gates.GateResult()
    body = land.pr_body(card, "a" * 40, "b" * 40, "c" * 40, g, [], 2, [".github/x\n# Approved `now`.yml"])
    assert "\n# Approved" not in body and "`.github/x?# Approved ?now?.yml`" in body


def test_cli_exits_nonzero_when_gh_fails_after_the_push(gh_env, monkeypatch, capsys, owner_confirms):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    monkeypatch.setattr(cli, "make_store", lambda: store)
    monkeypatch.setattr(cli, "load_projects", lambda: projects)
    monkeypatch.setenv("FAKE_GH_FAIL", "pr create")
    assert cli.main(["pr", str(card.id)]) == 1
    assert "rerun hq pr" in capsys.readouterr().out



# --------------------------------------------------------------------------- T18: accept after a GitHub merge

def github_merge(tmp_path, origin, card_id, squash=True, extra=None):
    """What pressing Merge on GitHub does to origin: returns the new main commit."""
    gh_side = tmp_path / f"gh-side-{card_id}"
    if not gh_side.exists():
        git(tmp_path, "clone", "-q", str(origin), str(gh_side))
        git(gh_side, "config", "user.email", "gh@gh")
        git(gh_side, "config", "user.name", "gh")
    git(gh_side, "fetch", "-q", "origin")
    git(gh_side, "checkout", "-q", "main")
    git(gh_side, "reset", "-q", "--hard", "origin/main")
    if squash:
        git(gh_side, "merge", "-q", "--squash", f"origin/hq/{card_id}")
        git(gh_side, "commit", "-q", "-m", f"squash #{card_id}")
    else:
        git(gh_side, "merge", "-q", "--no-ff", "-m", f"Merge pull request #9 from x/hq/{card_id}", f"origin/hq/{card_id}")
    if extra:
        for name, text in extra.items():
            (gh_side / name).write_text(text)
        git(gh_side, "commit", "-qam", "broke it after the merge")
    git(gh_side, "push", "-q", "origin", "main")
    return git(gh_side, "rev-parse", "HEAD")


def merged_list(card, head, oid, number=9, cross=False):
    return json.dumps([{"number": number, "url": f"https://github.com/x/demo/pull/{number}", "state": "MERGED",
                        "headRefOid": head, "mergeCommit": {"oid": oid}, "isCrossRepository": cross,
                        "baseRefName": "main"}])


@pytest.mark.usefixtures("stand_in_sandbox")
def test_squash_merge_on_github_is_found_and_retested(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    projects["demo"]["test_command"] = "test -f g.py"
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    head = card.get("tested_head_sha")
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id, squash=True)
    monkeypatch.setenv("FAKE_GH_LIST", merged_list(card, head, oid))
    res = land.accept(store, card.id, projects)
    c = store.get(card.id)
    assert res.how == "merged on GitHub" and res.merged_sha == oid and c.status == "done"
    assert c.get("merged_sha") == oid and c.get("merged_check") == "pass"
    assert "merged on GitHub as PR #9" in c.body and "merged main:" in c.body
    lookup = [x for x in calls() if x["args"][:2] == ["pr", "list"]][-1]["args"]
    assert ["--repo", "x/demo"] == lookup[2:4] and "--state" in lookup and "merged" in lookup


def test_a_pr_merged_at_another_head_does_not_count(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id)
    monkeypatch.setenv("FAKE_GH_LIST", merged_list(card, "f" * 40, oid))
    with pytest.raises(HQError, match="not at the tested head .*GitHub merged code HQ did not check"):
        land.accept(store, card.id, projects)
    c = store.get(card.id)
    assert c.status == "needs_you" and not c.get("merged_sha")


def test_fork_prs_are_ignored(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id)
    monkeypatch.setenv("FAKE_GH_LIST", merged_list(card, card.get("tested_head_sha"), oid, cross=True))
    with pytest.raises(HQError, match="is not merged yet"):
        land.accept(store, card.id, projects)


@pytest.mark.usefixtures("stand_in_sandbox")
def test_merged_main_failing_its_tests_needs_a_decision_and_a_rerun_keeps_it(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    projects["demo"]["test_command"] = "! grep -q broken app.py"
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    head = card.get("tested_head_sha")
    land.pr(store, card.id, projects)
    gh_side = tmp_path / f"gh-side-{card.id}"
    git(tmp_path, "clone", "-q", str(origin), str(gh_side))
    git(gh_side, "config", "user.email", "gh@gh")
    git(gh_side, "config", "user.name", "gh")
    (gh_side / "app.py").write_text("broken\n")  # main moved on GitHub before the merge
    git(gh_side, "commit", "-qam", "someone broke main")
    git(gh_side, "push", "-q", "origin", "main")
    oid = github_merge(tmp_path, origin, card.id, squash=True)
    monkeypatch.setenv("FAKE_GH_LIST", merged_list(card, head, oid))
    with pytest.raises(HQError, match=f"merged main fails: tests failed. hq revert {card.id} undoes"):
        land.accept(store, card.id, projects)
    c = store.get(card.id)
    assert c.status == "needs_you" and c.get("needs") == "decision" and c.get("merged_sha") == oid
    assert c.get("merged_check") == "fail"
    res = land.accept(store, card.id, projects)  # The owner decided to keep it
    assert res.how == "merged on GitHub" and store.get(card.id).status == "done"


def test_a_crash_before_the_retest_retests_on_the_rerun(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id, squash=False)  # a merge commit: found by local git
    real = land._check_merged
    monkeypatch.setattr(land, "_check_merged", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("killed")))
    with pytest.raises(RuntimeError):
        land.accept(store, card.id, projects)
    assert store.get(card.id).get("accept_step") == "merged" and not store.get(card.id).get("merged_check")
    ran = []
    monkeypatch.setattr(land, "_check_merged", lambda *a, **k: ran.append(a[4]) or real(*a, **k))
    land.accept(store, card.id, projects)
    assert ran == [oid] and store.get(card.id).status == "done"



# --------------------------------------------------------------------------- T18 review fixes

def test_a_pr_that_grew_untested_commits_is_not_accepted_as_indirect(gh_env, tmp_path, monkeypatch):
    """Someone adds a commit to the PR on GitHub and merges it: H reaches main only via U."""
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    head = card.get("tested_head_sha")
    land.pr(store, card.id, projects)
    gh_side = tmp_path / "gh-grow"
    git(tmp_path, "clone", "-q", str(origin), str(gh_side))
    git(gh_side, "config", "user.email", "gh@gh")
    git(gh_side, "config", "user.name", "gh")
    git(gh_side, "checkout", "-q", f"hq/{card.id}")
    (gh_side / "extra.py").write_text("untested = True\n")
    git(gh_side, "add", ".")
    git(gh_side, "commit", "-q", "-m", "added on GitHub")
    untested = git(gh_side, "rev-parse", "HEAD")
    git(gh_side, "checkout", "-q", "main")
    git(gh_side, "merge", "-q", "--no-ff", "-m", "Merge PR", untested)
    git(gh_side, "push", "-q", "origin", "main")
    monkeypatch.setenv("FAKE_GH_LIST", merged_list(card, untested, git(gh_side, "rev-parse", "HEAD")))
    with pytest.raises(HQError, match="GitHub merged code HQ did not check|only through commits HQ did not check"):
        land.accept(store, card.id, projects)
    c = store.get(card.id)
    assert c.status == "needs_you" and not c.get("accept_step")


def test_the_landed_head_is_recorded_with_the_merge_and_a_newer_attempt_is_not_cleaned(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    head = card.get("tested_head_sha")
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id, squash=True)
    monkeypatch.setenv("FAKE_GH_LIST", merged_list(card, head, oid))
    real = land._check_merged

    def newer_attempt_lands_meanwhile(*a, **k):
        wt = runs.workspace.worktree_path(repo, card.id)
        (wt / "h.py").write_text("newer\n")
        git(wt, "add", ".")
        git(wt, "commit", "-q", "-m", "attempt 2")
        store.update(store.get(card.id), lambda c: c.fm.__setitem__("tested_head_sha", git(wt, "rev-parse", "HEAD")))
        return real(*a, **k)
    monkeypatch.setattr(land, "_check_merged", newer_attempt_lands_meanwhile)
    with pytest.raises(HQError, match="not in main"):
        land.accept(store, card.id, projects)
    c = store.get(card.id)
    assert c.get("merged_head") == head and c.get("merged_how") == "merged on GitHub"
    assert runs.workspace.worktree_path(repo, card.id).exists()  # the newer attempt is kept


def test_a_cancel_during_the_retest_keeps_it_cancelled_with_the_undo_note(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id, squash=True)
    monkeypatch.setenv("FAKE_GH_LIST", merged_list(card, card.get("tested_head_sha"), oid))
    real = land._gate_checkout

    def cancel_while_testing(*a, **k):
        cancel_on_disk(store, card.id)
        return real(*a, **k)
    monkeypatch.setattr(land, "_gate_checkout", cancel_while_testing)
    res = land.accept(store, card.id, projects)
    c = store.get(card.id)
    assert res.how == "cancelled after landing" and c.status == "cancelled"
    assert f"hq revert {card.id} to undo" in c.body


def test_gh_data_without_explicit_fields_never_counts(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id, squash=True)
    monkeypatch.setenv("FAKE_GH_LIST", json.dumps([{"number": 3, "headRefOid": card.get("tested_head_sha"),
                                                    "mergeCommit": "not-a-dict"}]))
    with pytest.raises(HQError, match="is not merged yet"):
        land.accept(store, card.id, projects)
    assert not store.get(card.id).get("accept_step")


def test_a_later_listed_pr_with_a_valid_merge_is_used(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    head = card.get("tested_head_sha")
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id, squash=True)
    gone = json.loads(merged_list(card, head, "e" * 40, number=7))
    good = json.loads(merged_list(card, head, oid, number=8))
    monkeypatch.setenv("FAKE_GH_LIST", json.dumps(gone + good))
    res = land.accept(store, card.id, projects)
    assert res.merged_sha == oid and "PR #8" in store.get(card.id).body


def test_a_rerun_after_cleanup_needs_no_network(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id, squash=True)
    monkeypatch.setenv("FAKE_GH_LIST", merged_list(card, card.get("tested_head_sha"), oid))
    real = land.write_lesson
    monkeypatch.setattr(land, "write_lesson", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("killed")))
    with pytest.raises(RuntimeError):
        land.accept(store, card.id, projects)
    assert store.get(card.id).get("accept_step") == "cleaned"
    monkeypatch.setattr(land, "write_lesson", real)
    git(repo, "remote", "set-url", "origin", "/nonexistent/origin.git")  # offline now
    assert land.accept(store, card.id, projects).how == "merged on GitHub"
    assert store.get(card.id).status == "done"



# --------------------------------------------------------------------------- live-drill fixes

@pytest.mark.usefixtures("stand_in_sandbox")
def test_a_pr_merge_commit_found_by_local_git_is_labelled_merged_on_github(gh_env, tmp_path):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id, squash=False)
    res = land.accept(store, card.id, projects)
    c = store.get(card.id)
    assert res.how == "merged on GitHub" and c.get("merged_how") == "merged on GitHub" and c.get("merged_sha") == oid
    assert "PR #9" in c.body and c.status == "done"


@pytest.mark.usefixtures("stand_in_sandbox")
def test_accept_deletes_origins_hq_branch_after_a_github_merge(gh_env, tmp_path, monkeypatch):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    head = card.get("tested_head_sha")
    land.pr(store, card.id, projects)
    oid = github_merge(tmp_path, origin, card.id, squash=True)
    monkeypatch.setenv("FAKE_GH_LIST", merged_list(card, head, oid))
    res = land.accept(store, card.id, projects)
    assert remote_branch(origin, card.id) == "" and f"deleted origin's hq/{card.id}" in res.notes


@pytest.mark.usefixtures("stand_in_sandbox")
def test_accept_keeps_origins_hq_branch_when_it_moved_past_the_merge(gh_env, tmp_path):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    land.pr(store, card.id, projects)
    github_merge(tmp_path, origin, card.id, squash=False)
    side = tmp_path / "late-push"
    git(tmp_path, "clone", "-q", str(origin), str(side))
    git(side, "config", "user.email", "x@x")
    git(side, "config", "user.name", "x")
    git(side, "checkout", "-q", f"hq/{card.id}")
    (side / "late.txt").write_text("someone kept working\n")
    git(side, "add", "late.txt")
    git(side, "commit", "-qm", "late work")
    git(side, "push", "-q", "origin", f"hq/{card.id}")
    late = git(side, "rev-parse", "HEAD")
    res = land.accept(store, card.id, projects)
    assert remote_branch(origin, card.id) == late
    assert any(n.startswith(f"kept origin's hq/{card.id}") for n in res.notes)


def test_the_run_prompt_says_sandbox_limited_tests_are_not_failures(env):
    store, projects, repo, _ = env
    card = store.get(run_card(store, projects, {"g.py": "y = 2\n"}).id)
    assert "sandbox-limited" in runs.build_prompt(card, (True, ""))


def test_warnings_reach_the_card_the_confirmation_and_the_pr(gh_env, monkeypatch, owner_confirms):
    store, projects, repo, origin, calls = gh_env
    card = run_card(store, projects, {"AGENTS.md": "new rule\n"})
    assert "⚠ agent instructions changed: AGENTS.md" in card.body
    monkeypatch.setattr(cli, "make_store", lambda: store)
    monkeypatch.setattr(cli, "load_projects", lambda: projects)
    asked = []
    monkeypatch.setattr(cli, "confirm", lambda command, card, effect: asked.append((command, effect)))
    assert cli.main(["pr", str(card.id)]) == 0
    cli.main(["accept", str(card.id), "--no-rate"])
    assert [c for c, _ in asked] == ["pr", "accept"]
    assert all("⚠ agent instructions changed: AGENTS.md" in e for _, e in asked)
    assert "CI config changes are allowed" not in asked[0][1]  # only with --allow-ci
    body = [c for c in calls() if c["args"][:2] == ["pr", "create"]][0]["body"]
    assert "⚠ agent instructions changed: AGENTS.md" in body


def test_cards_checked_before_the_warnings_existed_say_so(gh_env, monkeypatch):
    store, projects, *_ = gh_env
    card = run_card(store, projects, {"g.py": "y = 2\n"})
    assert land.sign_off_warnings(card) == []
    monkeypatch.setattr(land, "record_for_head", lambda i, h: {"gates": {"tests": "pass"}})
    assert "look at the diff" in land.sign_off_warnings(card)[0]
