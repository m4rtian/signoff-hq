"""Everything that moves `main` (eng review 2, D1). T13: `hq accept`.

Accept, per the M3 contract:
1. Resolve the latest attempt's tested head (R6): a full commit SHA. head == base means
   nothing to merge.
2. Already in main or origin/main (merged by hand, R2)? Locate it exactly: the merge whose
   second parent is the head, or the head itself on main's first-parent line (a hand
   fast-forward), or "merged indirectly" (no revert target). Then finish.
3. Otherwise (remote = "none" only): merge --no-ff in a temporary worktree off current
   main and run the gates there (R3, D2). Tests are reused only for the same tree and a
   recorded pass for that exact head (D5, D13); the secret scan and CI guard always run.
4. Revalidate right before the move (R9): the card is still waiting on the same tested head
   (a phone cancel wins), main is still at the expected SHA (one redo, which first checks
   whether the head got merged meanwhile: R4), no worktree has main checked out but the
   primary, no worktree is mid-merge/rebase. Then ff-only in the primary checkout (refusing
   to overwrite local files git would consider expendable), with every branch snapshotted
   so a wrong-branch move is put back, files included (D6); or update-ref with the old SHA.
5. Finish, one recorded step at a time (accept_step merged -> cleaned -> lessons -> done),
   re-reading the card before each destructive step, so a rerun after a crash resumes and a
   cancel after the move keeps the card cancelled with an undo note (D8, D10).

A failure leaves the card's status as it was, adds one History line and raises HQError
with the reason (R4). The lessons line is built from HQ fields and the owner's note only (R5).
"""

from __future__ import annotations

import contextvars
import fcntl
import hashlib
import shutil
import json
import os
import re
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from hq import gates, lessons, runs, workspace
from hq.store import Card, HQError, Store, actor, signed

ACCEPTABLE_NEEDS = ("result_review", "conflict")
STEPS = ("merged", "cleaned", "lessons", "done")
SHA = re.compile(r"[0-9a-f]{40}")
NO_HOOKS = ("-c", "core.hooksPath=/dev/null")  # the temp worktree runs none of the repo's hooks
_CMD = contextvars.ContextVar("hq_land_cmd", default="accept")  # names the command in History lines


@dataclass
class Rating:
    minutes_saved: int | None = None
    usefulness: int | None = None  # 1-5
    note: str = ""
    skipped: bool = False  # hq accept --no-rate: recorded, so an unrated card is a choice, not an omission
    miss: str | None = None  # a short name for what the employee got wrong (hq/lessons.py counts repeats)


@dataclass
class Result:
    card_id: int
    merged_sha: str | None
    how: str  # merged by HQ | merged outside HQ | merged indirectly | nothing to merge |
    #           already accepted | cancelled after landing
    notes: list[str] = field(default_factory=list)


class Refusal(HQError):
    """accept won't start (wrong status, kind or config): nothing to record on the card."""


class AcceptStopped(HQError):
    """accept stopped partway; the reason is already in the card's History (R4)."""


def lessons_root() -> Path:
    return runs.employees_dir()


# Test seams at the points where a real race can happen (no-ops in production).
def _before_move() -> None:
    pass


def _before_ff() -> None:
    pass


# --------------------------------------------------------------------------- git helpers

def _git(cwd: Path, *args: str, check: bool = True) -> str:
    return workspace.git(cwd, *args, check=check, timeout=120)


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([*workspace.git_cmd(cwd), *args], capture_output=True, text=True, timeout=120)


def _is_ancestor(repo: Path, sha: str, ref: str) -> bool:
    return _run(repo, "merge-base", "--is-ancestor", sha, ref).returncode == 0


def _ref_exists(repo: Path, ref: str) -> bool:
    return bool(_git(repo, "rev-parse", "--verify", "--quiet", ref, check=False))


def main_branch(repo: Path) -> str:
    for name in ("main", "master"):
        if _ref_exists(repo, f"refs/heads/{name}"):
            return name
    raise Refusal(f"{repo} has no main or master branch; HQ only lands on one of those")


def find_merge(repo: Path, ref: str, head: str) -> str | None:
    """The first-parent merge on `ref` whose second parent is `head` (D8): exact, never
    'some merge that contains head'. Whole history, no limit."""
    out = _git(repo, "log", "--first-parent", "--merges", "--format=%H %P", ref, check=False)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == head:
            return parts[0]
    return None


def _main_refs(repo: Path, branch: str) -> list[str]:
    return [r for r in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}") if _ref_exists(repo, r)]


def locate(repo: Path, head: str, branch: str) -> tuple[str | None, str | None]:
    """Where the tested head landed: (sha, kind). kind = merge (sha = that merge),
    ff (sha = head, on main's first-parent line), indirect (sha None: in main through
    another commit, no exact revert target) or None (not in main)."""
    refs = [r for r in _main_refs(repo, branch) if _is_ancestor(repo, head, r)]
    for ref in refs:
        m = find_merge(repo, ref, head)
        if m:
            return m, "merge"
    for ref in refs:
        if head in _git(repo, "rev-list", "--first-parent", ref, check=False).split():
            return head, "ff"
    return (None, "indirect") if refs else (None, None)


def merged_state(repo: Path, head: str | None, branch: str = "main", network: bool = False) -> str | None:
    """Board hint (T15): the main ref that already holds the tested head, or None. Local git
    only (D4); `network` is reserved for the gh check (T18)."""
    if not head:
        return None
    return next((r for r in _main_refs(repo, branch) if _is_ancestor(repo, head, r)), None)


def merged_hints(cards, projects: dict) -> set[int]:
    """Cards waiting in Needs you whose tested head is already in main or origin/main
    (merged by hand): the board and hq today say "merged outside HQ — run hq accept <id>"
    (CEO-R2, T15). Read-only and local git only: no gh, no fetch (D4). Anything that
    can't be checked simply gets no hint."""
    out = set()
    for c in cards:
        if c.id is None or c.status != "needs_you" or c.kind not in ("agent", None) \
                or c.get("needs") == "plan_review":
            continue
        repo = (projects.get(c.get("project")) or {}).get("repo")
        try:
            base, head = tested_shas(c)
            if not repo or not head or head == base:
                continue
            repo_path = Path(repo).expanduser()
            if merged_state(repo_path, head, main_branch(repo_path)):
                out.add(c.id)
        except (HQError, OSError, subprocess.SubprocessError):
            continue
    return out


def worktrees(repo: Path) -> list[dict]:
    """`git worktree list --porcelain` as dicts; the first entry is the primary checkout."""
    out, cur = [], {}
    for line in _git(repo, "worktree", "list", "--porcelain").splitlines():
        if not line.strip():
            if cur:
                out.append(cur)
            cur = {}
            continue
        key, _, val = line.partition(" ")
        cur[key] = val or True
    if cur:
        out.append(cur)
    return out


def _op_in_progress(checkout: Path) -> str | None:
    p = _run(checkout, "rev-parse", "--absolute-git-dir")
    if p.returncode != 0:
        return None
    gitdir = Path(p.stdout.strip())
    for name, what in (("MERGE_HEAD", "a merge"), ("rebase-merge", "a rebase"), ("rebase-apply", "a rebase"),
                       ("CHERRY_PICK_HEAD", "a cherry-pick"), ("REVERT_HEAD", "a revert")):
        if (gitdir / name).exists():
            return what
    return None


def _branch_snapshot(repo: Path) -> dict[str, str]:
    out = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)


# --------------------------------------------------------------------------- card helpers

def _records(card_id: int) -> list[dict]:
    """Every numbered run record; an unreadable one stops accept rather than being skipped
    (skipping could pick an older attempt)."""
    d = runs.run_dir(card_id)
    recs = []
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        if not f.stem.isdigit():
            continue
        try:
            recs.append(json.loads(f.read_text()))
        except (OSError, json.JSONDecodeError):
            raise Refusal(f"run record {f} is unreadable; fix or remove it, then rerun hq accept")
    return recs


def record_for_head(card_id: int, head: str) -> dict | None:
    return next((r for r in _records(card_id) if (r.get("gates") or {}).get("head_sha") == head), None)


def sign_off_warnings(card: Card) -> list[str]:
    """What the checks on the tested head flagged for the owner, shown before accept and pr."""
    _, head = tested_shas(card)
    if not head:
        return []
    g = (record_for_head(card.id, head) or {}).get("gates") or {}
    if "rule_files" not in g:
        return ["these checks ran before HQ flagged instruction, deploy and test changes; look at the diff"]
    return gates.GateResult(**{k: v for k, v in g.items() if k != "blocking"}).warnings


def tested_shas(card: Card) -> tuple[str | None, str | None]:
    """(base, head) of the latest attempt (R6). Cards from before the tested-SHA fields fall
    back to the latest run record. Only full commit SHAs count, never a branch name."""
    base, head = card.get("tested_base_sha"), card.get("tested_head_sha")
    if not head:
        rec = max(_records(card.id), key=lambda r: int(r.get("attempt", 0)), default={})
        base, head = rec.get("base_sha"), rec.get("head_sha")
    for v in (base, head):
        if v is not None and not SHA.fullmatch(str(v)):
            raise Refusal(f"#{card.id} records {v!r} as a tested commit; that is not a full commit SHA")
    return base, head


def _fail(store: Store, card_id: int, reason: str, needs: str | None = None) -> AcceptStopped:
    """R4: status unchanged, one History line, the reason raised for the CLI to print."""
    def note(c: Card) -> None:
        if needs and c.status == "needs_you":
            c.fm["needs"] = needs
            c.fm["updated"] = store.stamp()
        c.add_history(store.now(), f"HQ (hq {_CMD.get()})", f"{_CMD.get()} stopped: {reason}")
    with store.lock():
        store.update(store.get(card_id), note)
    return AcceptStopped(reason)


def _note(store: Store, card_id: int, text: str) -> None:
    with store.lock():
        store.update(store.get(card_id), lambda c: c.add_history(store.now(), f"HQ (hq {_CMD.get()})", text))


class _StatusChanged(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


def _write(store: Store, card_id: int, fn) -> Card:
    """Update under the lock with the precondition (still needs_you) checked on the fresh
    read, so a phone edit between our read and write is never overwritten (R9)."""
    with store.lock():
        def guarded(c: Card) -> None:
            if c.status != "needs_you":
                raise _StatusChanged(c.status)
            fn(c)
        return store.update(store.get(card_id), guarded)


@contextmanager
def _card_lock(store: Store, card_id: int) -> Iterator[None]:
    """One hq accept or hq pr per card at a time (they share the temp worktree)."""
    store.ensure_dirs()
    fh = open(store.state / f"accept-{card_id}.lock", "a+")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal(f"another hq accept or hq pr for #{card_id} is running")
        yield
    finally:
        fh.close()


# --------------------------------------------------------------------------- accept

@contextmanager
def _no_replace_objects() -> Iterator[None]:
    """Every git call reads the real objects, never replacement refs: what HQ checks is what
    lands or is pushed."""
    saved = os.environ.get("GIT_NO_REPLACE_OBJECTS")
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("GIT_NO_REPLACE_OBJECTS", None)
        else:
            os.environ["GIT_NO_REPLACE_OBJECTS"] = saved


def accept(store: Store, card_id: int, projects: dict, rating: Rating | None = None) -> Result:
    with _no_replace_objects(), _card_lock(store, card_id):
        try:
            return _accept(store, card_id, projects, rating or Rating())
        except (Refusal, AcceptStopped):
            raise
        except HQError as e:  # a git failure: still one History line, status unchanged (R4)
            raise _fail(store, card_id, str(e)[:300])
        except (OSError, subprocess.TimeoutExpired) as e:
            raise _fail(store, card_id, f"{type(e).__name__}: {str(e)[:250]}")


def _accept(store: Store, card_id: int, projects: dict, rating: Rating) -> Result:
    from hq import session
    session.guard(card_id, "hq accept")
    card = store.get(card_id)
    step = card.get("accept_step")
    if card.status == "done":
        return Result(card_id, card.get("merged_sha"), "already accepted")
    if card.kind == "human":
        raise Refusal(f"#{card_id} is a human card; finish it with hq done {card_id}")
    if card.kind == "consult":
        return _accept_consult(store, card, rating)
    project = projects.get(card.get("project")) or {}
    if not project.get("repo"):
        raise Refusal(f"project {card.get('project')!r} has no repo in projects.toml")
    repo = Path(project["repo"]).expanduser()

    if card.status == "cancelled":
        return _cancelled(store, card, repo)
    if card.status == "running":
        raise Refusal(f"#{card_id} is still running; wait for it or hq stop {card_id}")
    if card.status != "needs_you":
        raise Refusal(f"#{card_id} is {card.status}; only cards waiting in Needs you can be accepted")
    if card.get("needs") == "plan_review":
        raise Refusal(f"#{card_id} has a plan waiting; hq approve-plan {card_id} runs it")
    if card.get("needs") not in ACCEPTABLE_NEEDS and not step:
        raise Refusal(f"#{card_id} needs {card.get('needs')}; answer that first")

    main = main_branch(repo)
    if step in ("cleaned", "lessons"):  # a rerun past cleanup: only the lesson and done remain
        return _finish(store, card_id, repo, project, main, card.get("merged_sha"), rating,
                       card.get("merged_how") or "merged by HQ")
    base, head = tested_shas(card)
    if not head:
        raise _fail(store, card_id, "no tested head recorded for this card (was it ever run?)")
    if _run(repo, "cat-file", "-e", f"{head}^{{commit}}").returncode != 0:
        raise _fail(store, card_id, f"the tested head {head[:10]} is not in {repo}")

    remote = project.get("remote")
    fetch_error = None
    if remote == "github":  # see GitHub's main as it is now; offline, a local hand merge still works
        f = _net(repo, "fetch", "--quiet", "--no-tags", "origin")
        if f.returncode != 0:
            fetch_error = ((f.stderr or f.stdout).strip().splitlines() or ["?"])[0][:200]

    if step == "merged":  # a rerun: the merge already happened
        if remote == "github" and card.get("merged_sha") and not card.get("merged_check"):
            _check_merged(store, card_id, repo, project, card.get("merged_sha"),
                          card.get("merged_head") or head)  # it crashed before the check
        return _finish(store, card_id, repo, project, main, card.get("merged_sha"), rating,
                       card.get("merged_how") or "merged by HQ")
    if head == base:
        _record_merge(store, card_id, None)
        return _finish(store, card_id, repo, project, main, None, rating, "nothing to merge")

    if remote == "github" and locate(repo, head, main)[1] == "indirect":
        # In main only through a commit HQ didn't check (say, one added to the PR on GitHub):
        # only an exact-head PR merge counts (D11).
        if fetch_error:
            raise _fail(store, card_id, f"origin could not be fetched to check GitHub ({fetch_error}); rerun when online")
        landed = _landed_on_github(store, card_id, repo, project, main, head)
        if not landed:
            raise _fail(store, card_id, f"{head[:10]} reached {main} only through commits HQ did not check, and no "
                                        "merged PR has it as its head; look at what was merged, then finish the card "
                                        "by hand or retry it")
    else:
        landed = _landed_outside(store, card_id, repo, main, head, base, github=remote == "github")
    if not landed and remote == "github" and fetch_error:
        raise _fail(store, card_id, f"hq/{card_id} is not in local {main}, and origin could not be fetched "
                                    f"to check GitHub ({fetch_error}); rerun when online")
    if not landed and remote == "github":
        landed = _landed_on_github(store, card_id, repo, project, main, head)
    if landed:
        if remote == "github":
            if fetch_error:
                _note(store, card_id, f"origin could not be fetched ({fetch_error}); checked local {main} only")
            if landed[0]:
                _check_merged(store, card_id, repo, project, landed[0], head)
            else:
                _note(store, card_id, "merged indirectly: no merge commit to re-test")
        return _finish(store, card_id, repo, project, main, landed[0], rating, landed[1])

    if remote == "github":
        raise _fail(store, card_id, f"hq/{card_id} is not merged yet: hq pr {card_id} opens its PR; merge it on "
                                    "GitHub (or by hand), then rerun hq accept"
                                    + ("" if shutil.which("gh") else " (install gh so squash merges are seen)"))
    if remote != "none":
        raise Refusal(f"project {card.get('project')!r} has remote = {remote!r}; HQ lands locally only "
                      'with remote = "none" (or set "github")')
    merged = _land(store, card, repo, project, main, base, head)
    if merged is None:  # merged by someone else while we were checking
        landed = _landed_outside(store, card_id, repo, main, head, base)
        if not landed:
            raise _fail(store, card_id, "the tested head is already in main but could not be located; rerun")
        return _finish(store, card_id, repo, project, main, landed[0], rating, landed[1])
    return _finish(store, card_id, repo, project, main, merged, rating, "merged by HQ")


def _accept_consult(store: Store, card: Card, rating: Rating) -> Result:
    """A consult card has a report, not a branch (R11): accept = lessons line + done, no git."""
    card_id = card.id
    if card.status == "running":
        raise Refusal(f"#{card_id} is still running; wait for it or hq stop {card_id}")
    if card.status != "needs_you":
        raise Refusal(f"#{card_id} is {card.status}; only cards waiting in Needs you can be accepted")
    if card.get("needs") != "result_review" and not card.get("accept_step"):
        raise Refusal(f"#{card_id} needs {card.get('needs')}; answer that first")
    notes: list[str] = []
    how = "consult report accepted"
    try:
        if card.get("accept_step") != "lessons":
            record_lesson(store, card, rating, notes)

            def lessons(c: Card) -> None:
                c.fm["accept_step"] = "lessons"
                _rate(c, rating)
            _write(store, card_id, lessons)

        def done(c: Card) -> None:
            c.fm["outcome"] = "accepted"
            _rate(c, rating)
            c.fm["accept_step"] = "done"
            store.set_status(c, "done", signed("accept"), note=how + (f": {rating.note}" if rating.note else ""))
        _write(store, card_id, done)
    except _StatusChanged as e:
        notes.append(f"the card moved to {e.status} while finishing; stopped there")
    return Result(card_id, None, how, notes)


def _landed_outside(store: Store, card_id: int, repo: Path, main: str, head: str,
                    base: str | None, github: bool = False) -> tuple[str | None, str] | None:
    """If the head is already in main, record where (R2) and return (merged_sha, how)."""
    sha, kind = locate(repo, head, main)
    if kind is None:
        return None
    if kind == "merge":
        subject = _git(repo, "log", "-1", "--format=%s", sha, check=False)
        pr = re.match(rf"Merge pull request #(\d+) from \S+/hq/{card_id}$", subject) if github else None
        how = ("merged by HQ" if subject.startswith(f"hq: #{card_id} ")
               else "merged on GitHub" if pr else "merged outside HQ")
        # A GitHub PR merge commit (found here by local git, before gh is asked): same record as
        # _landed_on_github, so the squash/revert logic that reads merged_how treats it alike.
        _record_merge(store, card_id, sha, how=how, head=head, extra=f"PR #{pr.group(1)}" if pr else None)
    elif kind == "ff":  # no merge commit: revert works on the range (D2)
        how = "merged outside HQ"
        _record_merge(store, card_id, sha, how=how, head=head,
                      extra=f"landed by fast-forward; hq revert reverts {str(base)[:10]}..{head[:10]}")
    else:
        how = "merged indirectly"
        _record_merge(store, card_id, None, how=how, head=head,
                      extra=f"{head[:10]} reached {main} through another commit; no exact revert target")
    return sha, how


def _cancelled(store: Store, card: Card, repo: Path) -> Result:
    """A cancelled card that may still have landed (a crash after the move, then a cancel)."""
    sha = card.get("merged_sha")
    if not card.get("accept_step"):
        _, head = tested_shas(card)
        found, kind = locate(repo, head, main_branch(repo)) if head else (None, None)
        if kind == "merge" and _git(repo, "log", "-1", "--format=%s", found, check=False) \
                .startswith(f"hq: #{card.id} "):
            _record_merge(store, card.id, found)
            sha = found
        else:
            raise Refusal(f"#{card.id} is cancelled; only cards waiting in Needs you can be accepted")
    _undo_note(store, card.id, sha)
    return Result(card.id, sha, "cancelled after landing",
                  [f"#{card.id} was cancelled after it landed as {sha}; hq revert {card.id} undoes it"])


def _undo_note(store: Store, card_id: int, sha: str | None) -> None:
    text = f"landed as {sha} before the cancel — hq revert {card_id} to undo"
    with store.lock():
        card = store.get(card_id)
        if text not in card.body:
            store.update(card, lambda c: c.add_history(store.now(), "HQ (hq accept)", text))


def _land(store: Store, card: Card, repo: Path, project: dict, main: str, base: str, head: str) -> str | None:
    """Temp-worktree merge + gates, then revalidate and move main. Returns the merge SHA, or
    None when the head turned out to be in main already."""
    notes: list[str] = []
    # Like hq pr (R7): a secret added in one attempt and removed in the next is clean in the net
    # diff but would still sit in main's history (and in any push of main). Found by the T10 demo.
    try:
        _, hits, _ = gates.scan_outgoing(repo, head, exclude=[f"refs/heads/{main}"])
    except (gates.ScanError, subprocess.TimeoutExpired) as e:
        raise _fail(store, card.id, f"the per-commit scan could not run ({str(e)[:160]}); main was not changed")
    if hits:
        raise _fail(store, card.id, f"possible secret in {len(hits)} place(s) across the branch's commits "
                                    f"({', '.join(hits[:5])}); a later commit removing it is not enough, since "
                                    f"main would keep it in its history. Rotate the key if it is real, then "
                                    f"hq reject {card.id} --retry \"remove the key\" or fix it in hq open {card.id}: "
                                    f"once the key is gone from the tree, HQ squashes hq/{card.id} into one clean "
                                    f"commit and re-runs the checks")
    for attempt in (1, 2):  # main moved between merge and move: one redo, then stop (R4)
        if attempt == 2 and locate(repo, head, main)[1]:
            return None
        old = _git(repo, "rev-parse", f"refs/heads/{main}")
        merged, _ = _merge_and_check(store, card, repo, project, old, head, notes)
        if merged is None:
            return None
        _before_move()
        if _revalidate_and_move(store, card, repo, main, old, merged, head):
            for n in notes:
                _note(store, card.id, n)
            return merged
    raise _fail(store, card.id, f"{main} moved twice while accepting; rerun hq accept")


def _temp_path(repo: Path, card_id: int) -> Path:
    tag = hashlib.sha1(str(repo.resolve()).encode()).hexdigest()[:6]
    return workspace.worktrees_root() / f"{repo.name}-{card_id}-accept-{tag}"


@contextmanager
def _temp_checkout(repo: Path, card_id: int, sha: str, project: dict) -> Iterator[Path]:
    """A detached throwaway worktree at `sha` (no repo hooks), removed afterwards with the
    project's cleanup hook. One per card at a time: the card lock rules out a live twin, so a
    leftover is from a crash and is replaced."""
    tmp = _temp_path(repo, card_id)
    workspace.remove_worktree(repo, tmp)
    tmp.parent.mkdir(parents=True, exist_ok=True)
    workspace.add_worktree(repo, tmp, "--detach", str(tmp), sha)
    try:
        yield tmp
    finally:
        if tmp.exists():
            workspace.run_hook(project.get("cleanup"), tmp, project, card_id)
        workspace.remove_worktree(repo, tmp)


def _gate_checkout(store: Store, card: Card, tmp: Path, project: dict, base: str, head: str,
                   notes: list[str], reuse_tests: bool) -> gates.GateResult:
    """Setup hook, then the gates on the commit checked out in `tmp` (diffed against `base`).
    Tests are reused only for the tested head's own tree with a recorded pass (D5, D13)."""
    want = _git(tmp, "rev-parse", "HEAD")
    ok, out = workspace.run_hook(project.get("setup"), tmp, project, card.id)
    if not ok:
        raise _fail(store, card.id, "setup failed in the check worktree: "
                                    + (out.strip().splitlines() or ["?"])[-1][:160])
    if _git(tmp, "rev-parse", "HEAD") != want or _git(tmp, "status", "--porcelain", "--untracked-files=no",
                                                          "--ignore-submodules=dirty"):
        raise _fail(store, card.id, "the project's setup command changed tracked files or HEAD in the "
                                    "check worktree, so the checks would not test what lands")
    same_tree = _git(tmp, "rev-parse", "HEAD^{tree}") == _git(tmp, "rev-parse", f"{head}^{{tree}}")
    rec = record_for_head(card.id, head) or {}
    g_rec = rec.get("gates") or {}
    neg_ok = g_rec.get("negative") == "pass" or (not project.get("negative_command")
                                                 and g_rec.get("negative", "none") == "none")
    reuse = reuse_tests and same_tree and g_rec.get("tests") == "pass" and neg_ok
    g = gates.run_gates(tmp, base, project, run_tests=not reuse)
    if g.head_sha != want:
        raise _fail(store, card.id, "the check worktree moved during the checks; rerun")
    if reuse:
        g.skipped, g.expected_skips = g_rec.get("skipped", 0), g_rec.get("expected_skips", 0)
        notes.append(f"tests reused from run {rec.get('attempt')} (same tree as the tested head)")
    elif project.get("test_command"):
        notes.append(f"tests at {_CMD.get()}: {g.tests}")
    return g


def _merge_and_check(store: Store, card: Card, repo: Path, project: dict, old: str, head: str,
                     notes: list[str], allow_ci: bool = False,
                     reuse_tests: bool = True) -> tuple[str | None, gates.GateResult | None]:
    with _temp_checkout(repo, card.id, old, project) as tmp:
        msg = f"hq: #{card.id} {card.title}"
        p = _run(tmp, *NO_HOOKS, "-c", "commit.gpgsign=false", "merge", "--no-ff", "--no-edit", "-m", msg,
                 "-m", f"Accepted with hq accept. Tested head {head}.", head)
        if p.returncode != 0:
            conflicts = _git(tmp, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
            _run(tmp, *NO_HOOKS, "merge", "--abort")
            files = ", ".join(conflicts[:8]) or ((p.stdout + p.stderr).strip().splitlines() or ["?"])[-1][:160]
            raise _fail(store, card.id, f"merge conflict with current main ({files}); "
                                        f"hq reject {card.id} --retry reruns it on the new main", needs="conflict")
        merged = _git(tmp, "rev-parse", "HEAD")
        if merged == old:  # "already up to date": the head is in main now
            return None, None
        g = _gate_checkout(store, card, tmp, project, old, head, notes, reuse_tests)
        blocking = [b for b in g.blocking if not (allow_ci and b.startswith("CI config changed"))]
        if blocking:
            raise _fail(store, card.id, "checks failed on the merge result: " + "; ".join(blocking)
                        + (f" ({', '.join(g.secret_hits[:5])})" if g.secret_hits else "")
                        + (f" ({', '.join(g.ci_files[:5])})" if g.ci_guard == "hit" else ""))
        return merged, g


# --------------------------------------------------------------------------- GitHub merges (T18)

def _github_slug(repo: Path, project: dict) -> str | None:
    if project.get("github"):
        return project["github"]
    url = _git(repo, "remote", "get-url", "origin", check=False)
    m = GITHUB_URL.search(url) if url else None
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _landed_on_github(store: Store, card_id: int, repo: Path, project: dict, main: str,
                      head: str) -> tuple[str, str] | None:
    """A PR merged on GitHub (squash and rebase merges included, which local git can't see).
    It counts only if its head was the tested head, it came from this repo and went into main;
    merged_sha is GitHub's mergeCommit, which must be in origin/main as just fetched (D11)."""
    slug = _github_slug(repo, project)
    if not slug or not shutil.which("gh"):
        return None
    branch = workspace.branch_name(card_id)
    p = _gh(repo, "pr", "list", "--repo", slug, "--head", branch, "--base", main, "--state", "merged",
            "--json", "number,url,state,headRefOid,mergeCommit,isCrossRepository,baseRefName", "--limit", "100")
    if p.returncode != 0:
        raise HQError("gh could not list the merged PRs: "
                      + ((p.stderr or p.stdout).strip().splitlines() or ["?"])[-1][:160])
    try:
        prs = json.loads(p.stdout or "[]")
    except json.JSONDecodeError:
        raise HQError("gh returned unreadable PR data")
    if not isinstance(prs, list):
        raise HQError("gh returned unreadable PR data")
    # Every field must say so explicitly: missing data never counts as "same repo, into main".
    mine = [x for x in prs if isinstance(x, dict) and x.get("isCrossRepository") is False
            and x.get("state") == "MERGED" and x.get("baseRefName") == main]
    candidates = [x for x in mine if x.get("headRefOid") == head]
    match = next((x for x in candidates if isinstance(x.get("mergeCommit"), dict)
                  and SHA.fullmatch(str(x["mergeCommit"].get("oid") or ""))
                  and _is_ancestor(repo, x["mergeCommit"]["oid"], f"refs/remotes/origin/{main}")), None)
    if not match and candidates:
        raise _fail(store, card_id, f"PR #{candidates[0].get('number')} merged the tested head, but its merge commit "
                                    f"is missing or not in origin/{main} as fetched; rerun hq accept in a minute")
    if not match:
        if mine:
            other = mine[0]
            raise _fail(store, card_id, f"PR #{other.get('number')} was merged at "
                                        f"{str(other.get('headRefOid'))[:10]}, not at the tested head {head[:10]}: "
                                        "GitHub merged code HQ did not check. Look at it, then retry the card "
                                        f"(hq reject {card_id} --retry) or finish it by hand")
        return None
    mc = match["mergeCommit"]["oid"]
    _record_merge(store, card_id, mc, how="merged on GitHub", head=head,
                  extra=f"merged on GitHub as PR #{match.get('number')} ({match.get('url')})")
    return mc, "merged on GitHub"


def _check_merged(store: Store, card_id: int, repo: Path, project: dict, merged: str, head: str) -> list[str]:
    """CEO-R8: re-run the gates on main as it was right after the merge. A failure keeps the
    card waiting with needs: decision; `hq accept` again keeps it, `hq revert` undoes it.
    The CI guard is skipped: whatever CI config landed is already on main."""
    card = store.get(card_id)
    notes: list[str] = []
    parent = _git(repo, "rev-parse", f"{merged}^1")
    with _temp_checkout(repo, card_id, merged, project) as tmp:
        g = _gate_checkout(store, card, tmp, project, parent, head, notes, reuse_tests=True)
    failing = [b for b in g.blocking if not b.startswith("CI ")]
    if failing:
        reason = (f"merged main fails: {'; '.join(failing)}"
                  + (f" ({', '.join(g.secret_hits[:5])})" if g.secret_hits else "")
                  + f". hq revert {card_id} undoes the merge; hq accept {card_id} again keeps it")

        def flag(c: Card) -> None:
            c.fm["needs"] = "decision"
            c.fm["merged_check"] = "fail"
            c.fm["updated"] = store.stamp()
            c.add_history(store.now(), "HQ (hq accept)", reason)
        try:
            _write(store, card_id, flag)
        except _StatusChanged:
            return notes  # cancelled (or moved) meanwhile: _finish keeps it so, with the undo note
        raise AcceptStopped(reason)

    def passed(c: Card) -> None:
        c.fm["merged_check"] = "pass"
        c.fm["updated"] = store.stamp()
        for n in notes:
            c.add_history(store.now(), "HQ (hq accept)", f"merged main: {n}")
    try:
        _write(store, card_id, passed)
    except _StatusChanged:
        pass  # _finish handles the card's new status
    return notes


def _revalidate_and_move(store: Store, card: Card, repo: Path, main: str, old: str, merged: str,
                         head: str | None, statuses: tuple = ("needs_you",), on_moved=None) -> bool:
    """R9 checks, then the move. False = main moved (redo); raises on any other refusal.
    `on_moved` records the move (default: accept's merge record); it runs under the same lock."""
    with store.lock():
        fresh = store.get(card.id)
        if fresh.status not in statuses:  # a phone cancel (or anything else) wins before the move
            raise Refusal(f"#{card.id} is now {fresh.status}; nothing was moved")
        if head is not None and tested_shas(fresh)[1] != head:
            raise _fail(store, card.id, "a newer attempt finished while accepting; rerun hq accept to land it")
        if _git(repo, "rev-parse", f"refs/heads/{main}") != old:
            return False
        wts = worktrees(repo)
        primary = Path(wts[0]["worktree"])
        for w in wts:  # a rebase of main detaches HEAD, so check every checkout, not just main's
            busy = _op_in_progress(Path(w["worktree"])) if Path(w["worktree"]).exists() else None
            if busy:
                raise _fail(store, card.id, f"{busy} is in progress in {w['worktree']}; finish it and rerun")
        holders = [Path(w["worktree"]) for w in wts if w.get("branch") == f"refs/heads/{main}"]
        if any(h != primary for h in holders):
            others = ", ".join(str(h) for h in holders if h != primary)
            raise _fail(store, card.id, f"{main} is checked out in another worktree ({others}); "
                                        "switch it off main and rerun")
        if holders:
            if not _ff_primary(store, card, primary, main, old, merged):
                return False
        else:
            p = _run(repo, "update-ref", f"refs/heads/{main}", merged, old)
            if p.returncode != 0:
                if _git(repo, "rev-parse", f"refs/heads/{main}") != old:
                    return False
                raise _fail(store, card.id, f"git could not move {main}: {(p.stderr or p.stdout).strip()[:200]}")
            claimed = [w["worktree"] for w in worktrees(repo) if w.get("branch") == f"refs/heads/{main}"]
            if claimed:
                _note(store, card.id, f"{main} was checked out in {', '.join(claimed)} during the move; "
                                      "that checkout's files are from the old tip: check it")
        # The move is the cancel cutoff (D10): record it before anything else.
        if on_moved:
            on_moved()
        else:
            _record_merge(store, card.id, merged, how="merged by HQ", head=head)
        return True


def _ff_primary(store: Store, card: Card, primary: Path, main: str, old: str, merged: str) -> bool:
    """Fast-forward main in the primary checkout. False = main moved first (redo)."""
    want = f"refs/heads/{main}"
    if _git(primary, "symbolic-ref", "-q", "HEAD", check=False) != want:
        raise _fail(store, card.id, f"the checkout at {primary} is no longer on {main}; rerun")
    added = [f for f in _git(primary, "diff", "--name-only", "-z", "--diff-filter=A", "--no-renames",
                             old, merged, check=False).split("\0") if f]
    clobber = [f for f in added if os.path.lexists(primary / f)]
    if clobber:  # git would overwrite an ignored file there without asking
        raise _fail(store, card.id, f"the merge adds files that already exist in {primary} "
                                    f"({', '.join(clobber[:5])}); move them aside and rerun")
    snap = _branch_snapshot(primary)
    head_before = _git(primary, "rev-parse", "HEAD")
    if snap.get(want) != old:
        return False
    _before_ff()  # the race window D6 guards
    p = _run(primary, "merge", "--ff-only", "--quiet", merged)
    after = _git(primary, "symbolic-ref", "-q", "HEAD", check=False)
    main_now = _git(primary, "rev-parse", want)
    if p.returncode == 0 and main_now == merged and after == want:
        return True
    # Something else moved: put every other branch (and a detached HEAD) back, files included.
    put_back, failed = [], []
    for ref, sha in snap.items():
        if ref == want or _git(primary, "rev-parse", ref, check=False) == sha:
            continue
        r = _run(primary, "reset", "--keep", sha) if ref == after else _run(primary, "update-ref", ref, sha)
        (put_back if r.returncode == 0 else failed).append(f"{ref} -> {sha[:10]}")
    if not after and _git(primary, "rev-parse", "HEAD") not in (head_before, main_now):
        r = _run(primary, "reset", "--keep", head_before)
        (put_back if r.returncode == 0 else failed).append(f"detached HEAD -> {head_before[:10]}")
    if failed:
        raise _fail(store, card.id, f"the checkout switched during the move and HQ could not put back: "
                                    f"{', '.join(failed)}; fix by hand (git reset --keep / update-ref)")
    if main_now == merged:  # main did land; the switch came after the move
        if put_back:
            _note(store, card.id, "the checkout switched during the move; put back " + ", ".join(put_back))
        return True
    if put_back or after != want:
        raise _fail(store, card.id, f"the checkout switched to {after or 'a detached HEAD'} during the move; "
                                    + (f"put back {', '.join(put_back)}; " if put_back else "")
                                    + f"{main} is unchanged; rerun")
    why = (p.stderr or p.stdout).strip().replace("\n", " ")[:300]
    raise _fail(store, card.id, f"the checkout at {primary} is busy (git refused the fast-forward: {why}); "
                                "commit or stash those files and rerun")


def _record_merge(store: Store, card_id: int, merged: str | None, extra: str | None = None,
                  how: str | None = None, head: str | None = None) -> None:
    """Write merged_sha, accept_step=merged, how it landed and the head that landed, in one
    write (a crash can't leave half of it). If a cancel landed meanwhile, keep it cancelled
    and say how to undo (D10)."""
    with store.lock():
        card = store.get(card_id)

        def apply(c: Card) -> None:
            c.fm["merged_sha"] = merged
            c.fm["accept_step"] = "merged"
            if how:
                c.fm["merged_how"] = how
            if head:
                c.fm["merged_head"] = head
            c.fm["updated"] = store.stamp()
            if c.status == "cancelled":
                c.add_history(store.now(), "HQ (hq accept)",
                              f"landed as {merged} before the cancel — hq revert {card_id} to undo")
            else:
                c.add_history(store.now(), "HQ (hq accept)", f"landed as {merged}" if merged else "nothing to merge")
            if extra:
                c.add_history(store.now(), "HQ (hq accept)", extra)
        store.update(card, apply)


# --------------------------------------------------------------------------- finish

def _finish(store: Store, card_id: int, repo: Path, project: dict, main: str, merged: str | None,
            rating: Rating, how: str) -> Result:
    notes: list[str] = []
    card = store.get(card_id)
    merged = card.get("merged_sha") or merged
    try:
        if card.get("accept_step") == "merged":
            _ensure_waiting(store, card_id)
            # A PR merged on GitHub whose head was verified as the tested head (D11) has landed even
            # when a squash leaves that commit outside main's history.
            landed_head = card.get("merged_head") if card.get("merged_how") == "merged on GitHub" else None
            _cleanup(store, card_id, repo, project, main, merged, notes, landed_head)
            _write(store, card_id, lambda c: c.fm.__setitem__("accept_step", "cleaned"))

        if store.get(card_id).get("accept_step") == "cleaned":
            _ensure_waiting(store, card_id)
            record_lesson(store, store.get(card_id), rating, notes)

            def lessons(c: Card) -> None:
                c.fm["accept_step"] = "lessons"
                _rate(c, rating)
            _write(store, card_id, lessons)

        def done(c: Card) -> None:
            c.fm["outcome"] = "accepted"
            _rate(c, rating)
            c.fm["accept_step"] = "done"
            store.set_status(c, "done", signed("accept"), note=how + (f": {rating.note}" if rating.note else ""))
        _write(store, card_id, done)
    except _StatusChanged as e:
        if e.status == "cancelled":
            _undo_note(store, card_id, merged)
            return Result(card_id, merged, "cancelled after landing",
                          notes + [f"the card was cancelled after it landed as {merged}; "
                                   f"hq revert {card_id} undoes it"])
        notes.append(f"the card moved to {e.status} while finishing; stopped there")
    return Result(card_id, merged, how, notes)


def _ensure_waiting(store: Store, card_id: int) -> None:
    status = store.get(card_id).status
    if status != "needs_you":
        raise _StatusChanged(status)


def _rate(c: Card, rating: Rating) -> None:
    """The first recorded rating stands (a rerun after a crash doesn't change it)."""
    if rating.minutes_saved is not None and c.get("minutes_saved") is None:
        c.fm["minutes_saved"] = rating.minutes_saved
    if rating.usefulness is not None and c.get("usefulness") is None:
        c.fm["usefulness"] = rating.usefulness
    if rating.skipped and c.get("minutes_saved") is None and c.get("usefulness") is None:
        c.fm["rating"] = "skipped"


def _cleanup(store: Store, card_id: int, repo: Path, project: dict, main: str, merged: str | None,
             notes: list[str], landed_head: str | None = None) -> None:
    path = workspace.worktree_path(repo, card_id)
    if path.exists():
        lost = uncommitted_work(path, repo)
        if lost:
            raise _fail(store, card_id, f"the worktree {path} has uncommitted edits ({', '.join(lost[:5])}); "
                                        "commit or discard them, then rerun hq accept (nothing was removed)")
        wt_head = _git(path, "rev-parse", "HEAD")
        if wt_head != landed_head and not any(_is_ancestor(repo, wt_head, r) for r in _main_refs(repo, main)):
            raise _fail(store, card_id, f"the worktree {path} is at {wt_head[:10]}, which is not in {main}; "
                                        "land or save that commit, then rerun hq accept (nothing was removed)")
        ok, out = workspace.cleanup(repo, card_id, project, delete_branch=False)
        if not ok:
            notes.append("the project's cleanup command failed: " + (out.strip().splitlines() or ["?"])[-1][:160])
        if path.exists():
            raise _fail(store, card_id, f"could not remove the worktree {path}; hq doctor lists it")
    branch = workspace.branch_name(card_id)
    if _ref_exists(repo, f"refs/heads/{branch}"):
        tip = _git(repo, "rev-parse", f"refs/heads/{branch}")
        if tip == landed_head or any(_is_ancestor(repo, tip, r) for r in _main_refs(repo, main)):
            _run(repo, "update-ref", "-d", f"refs/heads/{branch}", tip)  # merged: nothing is lost
        else:
            notes.append(f"kept branch {branch}: its tip {tip[:10]} is not in {main}")
    if project.get("remote") == "github":
        _delete_remote_branch(repo, main, branch, landed_head, notes)


def _delete_remote_branch(repo: Path, main: str, branch: str, landed_head: str | None,
                          notes: list[str]) -> None:
    """Best effort, never blocks accept: delete origin's hq/<id> only when its tip is the landed
    head or already in origin's main, with a lease on that tip (a newer push there is kept)."""
    try:
        tip = _remote_heads(repo, branch).get(branch)
    except (HQError, OSError, subprocess.TimeoutExpired) as e:
        notes.append(f"could not check origin's {branch} ({str(e)[:120]}); delete it on GitHub if it is still there")
        return
    if not tip:
        return
    if tip != landed_head and not _is_ancestor(repo, tip, f"refs/remotes/origin/{main}"):
        notes.append(f"kept origin's {branch}: its tip {tip[:10]} is not in origin/{main}")
        return
    try:
        p = _net(repo, "push", "--porcelain", f"--force-with-lease=refs/heads/{branch}:{tip}",
                 "origin", f":refs/heads/{branch}")
    except (OSError, subprocess.TimeoutExpired) as e:
        notes.append(f"could not delete origin's {branch} ({str(e)[:120]}); delete it on GitHub")
        return
    if p.returncode == 0:
        notes.append(f"deleted origin's {branch}")
    else:
        notes.append(f"could not delete origin's {branch}: " + (p.stderr or p.stdout).strip().replace("\n", " ")[:160])


def uncommitted_work(path: Path, primary: Path) -> list[str]:
    """What removing the card's worktree would lose. Modified tracked files always count. An
    untracked file counts unless it is byte-identical to the same path in the primary checkout
    (tool config copied into every checkout, e.g. .codex/): removing that loses nothing.
    If git can't say, that is an error, never 'clean'."""
    p = _run(path, "-c", "core.quotepath=off", "status", "--porcelain", "-z", "--untracked-files=all",
             "--ignore-submodules=dirty")
    if p.returncode != 0:
        raise HQError(f"could not read the status of {path}: {(p.stderr or p.stdout).strip()[:200]}")
    lost = []
    for entry in filter(None, p.stdout.split("\0")):
        code, rel = entry[:2], entry[3:]
        if code == "??":
            twin = primary / rel
            try:
                if twin.is_file() and twin.read_bytes() == (path / rel).read_bytes():
                    continue
            except OSError:
                pass
        lost.append(rel)
    return lost


def lesson_line(card: Card, rating: Rating, day) -> str:
    """HQ fields + the owner's note only, never agent text (R5). Carries #<id> (D8). No rating: the employee
    reads this file, and ratings stay on the card."""
    parts = [f"{day:%Y-%m-%d}", f"#{card.id}", str(card.title).replace("\n", " "), "HQ accept: accepted"]
    if card.get("reject_reason"):
        parts.append(f"earlier reject: {card.get('reject_reason')}")
    if rating.miss:
        parts.append(f"miss: {rating.miss}")
    if rating.note:
        parts.append(f"{actor()}: {rating.note.strip()}")
    return "- " + " · ".join(parts)


def record_lesson(store: Store, card: Card, rating: Rating, notes: list[str], line: str | None = None,
                  key: str = "HQ accept") -> None:
    """Write the line and tell the owner, with anything this employee's lessons now call for."""
    if write_lesson(store, card, rating, store.now().date(), line=line, key=key):
        notes.append(f"lessons line written for {card.get('employee')}")
        notes += lessons.due(lessons_root(), str(card.get("employee")))


def write_lesson(store: Store, card: Card, rating: Rating, day, line: str | None = None,
                 key: str = "HQ accept") -> str | None:
    """Append the line to employees/<employee>/lessons/<project>.md once (a rerun skips it),
    atomically and under the store lock, so two accepts never drop each other's line.
    `line`/`key`: another HQ outcome's line (hq reject), found again by `key` on a rerun."""
    employee, project = card.get("employee"), card.get("project")
    if not employee or not runs.EMPLOYEE_NAME.fullmatch(str(employee)):
        return None
    path = lessons_root() / str(employee) / "lessons" / f"{project}.md"
    marker = f" · #{card.id} · "
    with store.lock():
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        if any(marker in l and key in l for l in existing.splitlines()):
            return None
        line = line or lesson_line(card, rating, day)
        if not existing:
            path.parent.mkdir(parents=True, exist_ok=True)
            existing = (f"# {employee} × {project} — lessons\n\n"
                        "One line per use, newest last: date · task · what it advised · did it hold up.\n\n")
        tmp = path.with_name(f".{path.name}.hq-tmp")
        tmp.write_text(existing.rstrip("\n") + "\n" + line + "\n", encoding="utf-8")
        os.replace(tmp, path)
    return line


# --------------------------------------------------------------------------- hq pr (T17)

GITHUB_URL = re.compile(r"github\.com[:/]+([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")


@dataclass
class PRResult:
    card_id: int
    url: str | None
    pushed_sha: str
    action: str  # created | reopened | updated | pushed (gh failed: rerun hq pr) | pushed before the cancel
    notes: list[str] = field(default_factory=list)
    ok: bool = True


def _net_env() -> dict:
    """Never wait for a password prompt (the push runs under the store lock), and read the
    real objects, never replacement refs (what the scan reads is what the push sends)."""
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh") + " -o BatchMode=yes"}


def _net(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=120,
                          stdin=subprocess.DEVNULL, env=_net_env())


def _gh(repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], cwd=repo, input=stdin, capture_output=True, text=True, timeout=120)


def _remote_heads(repo: Path, *branches: str) -> dict[str, str]:
    """{branch: sha} on origin right now (absent branches are left out)."""
    p = _net(repo, "ls-remote", "origin", *[f"refs/heads/{b}" for b in branches])
    if p.returncode != 0:
        raise HQError(f"could not read origin: {(p.stderr or p.stdout).strip()[:200]}")
    out = {}
    for line in p.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/"):
            out[ref[len("refs/heads/"):]] = sha
    return out


def _body_path(card_id: int, head: str) -> Path:
    return runs.run_dir(card_id) / f"pr-body-{head}.md"


def _clean(name: str) -> str:
    """A file name as inert PR text: no control characters, no markdown breakouts."""
    return "`" + re.sub(r"[\x00-\x1f\x7f`]", "?", name)[:120] + "`"


def pr(store: Store, card_id: int, projects: dict, allow_ci: bool = False) -> PRResult:
    """Push the latest attempt's tested head to hq/<id> on origin and open, reopen or update
    its PR (R7, R8). Nothing is pushed unless every outgoing commit scans clean (secrets and
    CI files) and the gates pass on a temp merge with origin's main as just fetched. The push
    is the cancel cutoff (E-R8). A rerun after a gh failure resumes at the PR step."""
    token = _CMD.set("pr")
    saved_replace = os.environ.get("GIT_NO_REPLACE_OBJECTS")
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"  # the scans and the temp merge read real objects
    try:
        with _card_lock(store, card_id):
            try:
                return _pr(store, card_id, projects, allow_ci)
            except (Refusal, AcceptStopped):
                raise
            except HQError as e:
                raise _fail(store, card_id, str(e)[:300])
            except (OSError, subprocess.TimeoutExpired) as e:
                raise _fail(store, card_id, f"{type(e).__name__}: {str(e)[:250]}")
    finally:
        _CMD.reset(token)
        if saved_replace is None:
            os.environ.pop("GIT_NO_REPLACE_OBJECTS", None)
        else:
            os.environ["GIT_NO_REPLACE_OBJECTS"] = saved_replace


def _pr(store: Store, card_id: int, projects: dict, allow_ci: bool) -> PRResult:
    from hq import session
    session.guard(card_id, "hq pr")
    card = store.get(card_id)
    if card.kind in ("human", "consult"):
        raise Refusal(f"#{card_id} is a {card.kind} card; there is no branch to push")
    project = projects.get(card.get("project")) or {}
    if project.get("remote") != "github":
        raise Refusal(f"project {card.get('project')!r} is not a GitHub project (remote = "
                      f"{project.get('remote')!r}); land it with hq accept {card_id}")
    if not project.get("repo"):
        raise Refusal(f"project {card.get('project')!r} has no repo in projects.toml")
    repo = Path(project["repo"]).expanduser()
    if card.status != "needs_you" or card.get("needs") not in ACCEPTABLE_NEEDS:
        raise Refusal(f"#{card_id} is {card.status}" + (f" ({card.get('needs')})" if card.get("needs") else "")
                      + "; only cards waiting on a result review can get a PR")
    fetch_urls = _git(repo, "remote", "get-url", "--all", "origin", check=False).splitlines()
    push_urls = _git(repo, "remote", "get-url", "--push", "--all", "origin", check=False).splitlines()
    if not fetch_urls:
        raise Refusal(f"{repo} has no origin remote")
    if len(push_urls) != 1 or push_urls != fetch_urls[:1]:
        raise Refusal("origin must push to exactly one URL, the one it fetches from "
                      f"(push: {', '.join(push_urls) or 'none'}); HQ checks what it pushes against that repo")
    m = GITHUB_URL.search(push_urls[0])
    gh_repo = project.get("github") or (f"{m.group(1)}/{m.group(2)}" if m else None)
    if not gh_repo:
        raise Refusal(f"origin ({push_urls[0]}) is not a github.com URL; set github = \"owner/name\" for "
                      f"{card.get('project')!r} in projects.toml")
    if not shutil.which("gh"):
        raise Refusal("the GitHub CLI (gh) is not installed; brew install gh, then gh auth login")
    main = main_branch(repo)
    base, head = tested_shas(card)
    if not head or head == base:
        raise _fail(store, card_id, "nothing to push: the latest attempt made no commits")
    if _run(repo, "cat-file", "-e", f"{head}^{{commit}}").returncode != 0:
        raise _fail(store, card_id, f"the tested head {head[:10]} is not in {repo}")
    branch = workspace.branch_name(card_id)

    f = _net(repo, "fetch", "--quiet", "--no-tags", "origin")
    if f.returncode != 0:
        raise _fail(store, card_id, f"could not fetch origin: {(f.stderr or f.stdout).strip()[:200]}")
    if not _ref_exists(repo, f"refs/remotes/origin/{main}"):
        raise _fail(store, card_id, f"origin has no {main} branch")
    if locate(repo, head, main)[1]:
        raise _fail(store, card_id, f"the tested head is already in {main}; finish with hq accept {card_id}")

    # A rerun after a gh failure: the exact head is already HQ's push on origin.
    saved = _body_path(card_id, head)
    if card.get("pushed_sha") == head and saved.exists() \
            and _remote_heads(repo, branch).get(branch) == head:
        return _after_push(store, card_id, repo, main, gh_repo, branch, head, card.title, saved.read_text(),
                           ["resumed at the PR step: this head was already pushed and checked"])

    # R7 + D12: every outgoing commit, not just the net diff.
    try:
        n_commits, hits, ci_files = gates.scan_outgoing(repo, head)
    except (gates.ScanError, subprocess.TimeoutExpired) as e:
        raise _fail(store, card_id, f"the per-commit scan could not run ({str(e)[:160]}); nothing was pushed")
    if hits:
        raise _fail(store, card_id, f"possible secret in {len(hits)} place(s) across the commits a push would "
                                    f"send ({', '.join(hits[:5])}); a later commit removing it is not enough: "
                                    "rebuild the branch as one clean commit (or hq reject --retry), then rerun hq pr")
    if ci_files and not allow_ci:
        raise _fail(store, card_id, f"the commits change CI config ({', '.join(ci_files[:5])}); "
                                    f"look at them, then hq pr {card_id} --allow-ci")

    # R8: the gates on the integration candidate, always with the tests (no reuse for a push).
    notes: list[str] = []
    old = _git(repo, "rev-parse", f"refs/remotes/origin/{main}")
    merged, g = _merge_and_check(store, card, repo, project, old, head, notes, allow_ci=allow_ci, reuse_tests=False)
    if merged is None:
        raise _fail(store, card_id, f"the tested head is already in {main}; finish with hq accept {card_id}")
    body = pr_body(card, base, head, old, g, notes, n_commits, ci_files if allow_ci else [])
    title = f"hq: #{card_id} {card.title}"
    leaked = gates.scan_text(body + "\n" + title)
    if leaked:
        raise _fail(store, card_id, f"the PR title or body would contain a possible secret ({', '.join(leaked)}); "
                                    "check the card title")
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(body, encoding="utf-8")

    with store.lock():  # the push is the cancel cutoff (E-R8): revalidate right before it
        fresh = store.get(card_id)
        if fresh.status != "needs_you":
            raise Refusal(f"#{card_id} is now {fresh.status}; nothing was pushed")
        if tested_shas(fresh)[1] != head:
            raise _fail(store, card_id, "a newer attempt finished meanwhile; rerun hq pr to push it")
        prev = fresh.get("pushed_sha") or ""
        remote = _remote_heads(repo, main, branch)
        if remote.get(main) != old:
            raise _fail(store, card_id, f"origin's {main} moved during the checks; rerun hq pr to check the new {main}")
        current = remote.get(branch, "")
        if current == head:
            pass  # already there (a crash after an earlier push): nothing to send
        elif current != prev:
            raise _fail(store, card_id, f"origin's {branch} is at {current[:10]}, not where HQ last pushed it "
                                        f"({prev[:10] or 'absent'}); look at it on GitHub, nothing was overwritten")
        else:
            p = _net(repo, "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
                     f"--force-with-lease=refs/heads/{branch}:{prev}", "origin", f"{head}:refs/heads/{branch}")
            if p.returncode != 0:
                raise _fail(store, card_id, "push failed: " + (p.stderr or p.stdout).strip().replace("\n", " ")[:240])

        def pushed(c: Card) -> None:
            c.fm["pushed_sha"] = head
            c.fm["pr_checked_main"] = old
            c.fm["updated"] = store.stamp()
            c.add_history(store.now(), "HQ (hq pr)", f"pushed {branch} at {head[:10]} (checks passed on the "
                                                       f"merge with origin/{main} {old[:10]})")
        store.update(fresh, pushed)
    return _after_push(store, card_id, repo, main, gh_repo, branch, head, card.title, body, notes)


def _after_push(store: Store, card_id: int, repo: Path, main: str, gh_repo: str, branch: str, head: str,
                title: str, body: str, notes: list[str]) -> PRResult:
    def cancelled() -> bool:
        if store.get(card_id).status != "cancelled":
            return False
        _note(store, card_id, f"pushed {branch} before the cancel; close the PR or delete the branch on GitHub")
        return True
    if cancelled():  # a cancel synced right after the push: no PR
        return PRResult(card_id, None, head, "pushed before the cancel", notes)
    res = _open_pr(store, card_id, repo, main, gh_repo, branch, head, title, body, notes)
    if res.url and cancelled():  # a cancel synced while gh was working
        res.action, res.notes = f"{res.action}, then the card was cancelled", res.notes + [
            "the card was cancelled meanwhile; close the PR on GitHub if it should not stay open"]
    return res


def _open_pr(store: Store, card_id: int, repo: Path, main: str, gh_repo: str, branch: str, head: str,
             title: str, body: str, notes: list[str]) -> PRResult:
    """Create, reopen or update the PR in gh_repo. A gh failure leaves the push: rerun hq pr."""
    def gh_failed(p: subprocess.CompletedProcess, what: str) -> PRResult:
        why = ((p.stderr or p.stdout).strip().splitlines() or ["?"])[-1][:160]
        _note(store, card_id, f"pushed, but gh could not {what} the PR ({why}); rerun hq pr {card_id}")
        return PRResult(card_id, None, head, "pushed (gh failed: rerun hq pr)",
                        notes + [f"gh could not {what} the PR: {why}"], ok=False)

    p = _gh(repo, "pr", "list", "--repo", gh_repo, "--head", branch, "--base", main, "--state", "all",
            "--json", "number,url,state,isCrossRepository,headRefName,baseRefName", "--limit", "20")
    if p.returncode != 0:
        return gh_failed(p, "look up")
    try:
        prs = json.loads(p.stdout or "[]")
    except json.JSONDecodeError:
        prs = None
    if not isinstance(prs, list):
        return gh_failed(subprocess.CompletedProcess([], 1, "", "unreadable gh output"), "look up")
    ours = [x for x in prs if isinstance(x, dict) and not x.get("isCrossRepository")
            and x.get("headRefName", branch) == branch and x.get("baseRefName", main) == main]
    live = next((x for x in ours if x.get("state") == "OPEN"), None) \
        or next((x for x in ours if x.get("state") == "CLOSED"), None)
    if live:
        num = str(live["number"])
        action = "updated"
        if live.get("state") == "CLOSED":
            p = _gh(repo, "pr", "reopen", num, "--repo", gh_repo)
            if p.returncode != 0:
                return gh_failed(p, "reopen")
            action = "reopened"
        p = _gh(repo, "pr", "edit", num, "--repo", gh_repo, "--body-file", "-", stdin=body)
        if p.returncode != 0:
            return gh_failed(p, "update")
        url = live.get("url")
    else:
        p = _gh(repo, "pr", "create", "--repo", gh_repo, "--base", main, "--head", branch,
                "--title", f"hq: #{card_id} {title}", "--body-file", "-", stdin=body)
        if p.returncode != 0:
            return gh_failed(p, "create")
        url, action = (p.stdout.strip().splitlines() or [None])[-1], "created"

    def record(c: Card) -> None:
        c.fm["pr_url"] = url
        c.fm["updated"] = store.stamp()
        c.add_history(store.now(), "HQ (hq pr)", f"PR {action}: {url}")
    with store.lock():
        store.update(store.get(card_id), record)
    return PRResult(card_id, url, head, action, notes)


def pr_body(card: Card, base: str | None, head: str, main_sha: str, g, notes: list[str],
            n_commits: int, allowed_ci: list[str]) -> str:
    """HQ fields and check results only, never agent text (R5's rule, applied to GitHub). File
    names are escaped: an agent picks them."""
    lines = [f"HQ card **#{card.id}** · project `{card.get('project')}`"
             + (f" · employee `{card.get('employee')}`" if card.get("employee") else ""),
             "", f"- tested head: `{head}` (base `{base}`)",
             f"- per-commit scan: {n_commits} outgoing commit(s), no secrets"
             + (", CI changes allowed below" if allowed_ci else ", no CI changes"),
             f"- checks on the merge with origin's main (`{main_sha[:10]}`): tests **{g.tests}** · "
             f"secret scan **{g.secret_scan}** · CI guard **{g.ci_guard}**"
             + (f" · negative check **{g.negative}**" if g.negative != "none" else "")]
    lines += [f"- {n}" for n in notes]
    lines += [f"- ⚠ {w}" for w in g.warnings]
    if allowed_ci:
        lines.append(f"- CI config changes allowed by Owner (hq pr --allow-ci): "
                     + ", ".join(_clean(f) for f in allowed_ci[:10]) + (" …" if len(allowed_ci) > 10 else ""))
    lines += ["", f"Opened by `hq pr`. Merge it here, then run `hq accept {card.id}` to finish the card."]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- hq revert (T22)

REVERTABLE = ("done", "cancelled", "needs_you")


def revert(store: Store, card_id: int, projects: dict) -> Result:
    """Undo an accepted card on main with a revert commit, never rewriting history (D26).
    It reverts exactly merged_sha (CEO-R6): `-m 1` for a merge commit, the base..head range for
    a hand fast-forward, a plain revert for a squash. Same temp worktree, checks and revalidated
    move as accept. GitHub projects revert on GitHub."""
    token = _CMD.set("revert")
    try:
        with _no_replace_objects(), _card_lock(store, card_id):
            try:
                return _revert(store, card_id, projects)
            except (Refusal, AcceptStopped):
                raise
            except HQError as e:
                raise _fail(store, card_id, str(e)[:300])
            except (OSError, subprocess.TimeoutExpired) as e:
                raise _fail(store, card_id, f"{type(e).__name__}: {str(e)[:250]}")
    finally:
        _CMD.reset(token)


def _trailer(card_id: int, merged: str) -> str:
    return f"HQ-Revert: #{card_id} {merged}"


def find_revert(repo: Path, tip: str, merged: str, card_id: int | None = None, trailer_only: bool = False) -> str | None:
    """A commit on `tip`'s first-parent line that reverts `merged`: HQ's own trailer, or (unless
    trailer_only) git's "This reverts commit <merged>" line from a hand revert."""
    out = _git(repo, "log", "--first-parent", "--format=%H%x00%B%x01", tip, check=False)
    for entry in out.split("\x01"):
        sha, _, body = entry.strip().partition("\x00")
        if card_id is not None and _trailer(card_id, merged) in body:
            return sha
        if not trailer_only and f"This reverts commit {merged}" in body:
            return sha
    return None


def _revert_plan(card: Card, repo: Path, merged: str) -> tuple[str, str | None]:
    """('merge', None): revert the merge commit against its first parent (D2).
    ('range', base): undo the net change base..merged in one commit (a hand fast-forward, D2;
    works even when the range holds merges). Anything else: no exact target, so refuse."""
    parents = _git(repo, "rev-list", "--parents", "-n", "1", merged).split()[1:]
    base = card.get("tested_base_sha")
    landed_head = card.get("merged_head") or card.get("tested_head_sha")
    is_ff = merged == landed_head and card.get("merged_how") != "merged on GitHub"
    if is_ff:
        if base and SHA.fullmatch(str(base)) and base != merged and _is_ancestor(repo, base, merged):
            return "range", base
        raise Refusal(f"#{card.id} landed as a fast-forward to {merged[:10]}, but its start commit isn't "
                      "known for sure, so the exact range to undo isn't either; revert it by hand")
    if len(parents) == 2:
        return "merge", None
    raise Refusal(f"#{card.id}'s merge commit {merged[:10]} has {len(parents)} parent(s) and isn't a known "
                  "fast-forward; revert it by hand rather than undo part of it")


def _revert(store: Store, card_id: int, projects: dict) -> Result:
    card = store.get(card_id)
    if card.kind in ("human", "consult"):
        raise Refusal(f"#{card_id} is a {card.kind} card; there is nothing on main to revert")
    if card.get("reverted_sha"):
        return Result(card_id, card.get("reverted_sha"), "already reverted")
    merged = card.get("merged_sha")
    landed = card.get("accept_step") in STEPS
    if card.status not in REVERTABLE or not landed or (card.status == "needs_you" and card.get("needs") != "decision"):
        raise Refusal(f"#{card_id} has not landed on main (status {card.status}); nothing to revert. If it "
                      f"landed before a crash or a cancel, hq accept {card_id} records that first")
    if not merged:
        raise Refusal(f"#{card_id} has no recorded merge commit ({card.get('merged_how') or 'nothing to merge'}); "
                      "there is no exact revert target, so HQ won't guess")
    project = projects.get(card.get("project")) or {}
    if not project.get("repo"):
        raise Refusal(f"project {card.get('project')!r} has no repo in projects.toml")
    repo = Path(project["repo"]).expanduser()
    if project.get("remote") == "github":
        two = len(_git(repo, "rev-list", "--parents", "-n", "1", merged, check=False).split()) == 3
        raise Refusal(f"#{card_id} is on GitHub's main, so revert it there: the merged PR's Revert button, or "
                      f"git revert --no-edit {'-m 1 ' if two else ''}{merged} on a new branch and a PR. "
                      "HQ can't record a GitHub revert yet")
    if project.get("remote") != "none":
        raise Refusal(f"project {card.get('project')!r} has remote = {project.get('remote')!r}; HQ reverts "
                      'locally only with remote = "none"')
    main = main_branch(repo)
    kind, base = _revert_plan(card, repo, merged)
    title = str(card.title).replace("\n", " ")
    message = (f"hq: revert #{card_id} {title}\n\n"
               + (f"This reverts commit {merged}, reversing changes made to its first parent.\n"
                  if kind == "merge" else f"Undoes the net change {base}..{merged} (a fast-forward).\n")
               + f"\n{_trailer(card_id, merged)}\n")

    notes: list[str] = []
    for attempt in (1, 2):  # main moved between the revert and the move: one redo (R4)
        old = _git(repo, "rev-parse", f"refs/heads/{main}")
        # Judge every attempt against this exact tip: someone may have reverted it meanwhile.
        if not _is_ancestor(repo, merged, old):
            raise _fail(store, card_id, f"{merged[:10]} is not in {main}; nothing to revert")
        done = find_revert(repo, old, merged, card_id, trailer_only=(kind == "range"))
        if done:  # reverted already (by hand, or HQ crashed after the move)
            _record_revert(store, card_id, done, "found on main")
            return Result(card_id, done, "already reverted", [f"{done[:10]} on {main} already reverts it"])
        with _temp_checkout(repo, card_id, old, project) as tmp:
            if kind == "merge":
                p = _run(tmp, *NO_HOOKS, "revert", "--no-commit", "-m", "1", merged)
            else:  # the net reverse of base..merged onto the tip, as a 3-way tree merge: changes
                # already gone merge cleanly, later edits to the same lines conflict
                p = _run(tmp, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                         f"--merge-base={merged}", old, base)
                if p.returncode == 0:
                    _git(tmp, "read-tree", "--reset", "-u", p.stdout.split()[0])
                elif p.returncode == 1:
                    files = p.stdout.split()[1:]
                    raise _fail(store, card_id, f"the revert conflicts with later changes on {main} "
                                                f"({', '.join(files[:8])}); nothing was changed: revert by hand")
            if p.returncode != 0:
                conflicts = _git(tmp, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
                if kind == "merge":
                    _run(tmp, *NO_HOOKS, "revert", "--abort")
                why = ((p.stdout + p.stderr).strip().splitlines() or ["?"])[-1][:160]
                raise _fail(store, card_id, (f"the revert conflicts with later changes on {main} "
                                             f"({', '.join(conflicts[:8])})" if conflicts
                                             else f"git could not prepare the revert ({why})")
                            + "; nothing was changed: revert by hand")
            if not _git(tmp, "diff", "--cached", "--name-only"):
                raise _fail(store, card_id, "the revert changes nothing (already undone?); nothing was moved")
            _git(tmp, *NO_HOOKS, "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", message)
            new = _git(tmp, "rev-parse", "HEAD")
            g = _gate_checkout(store, card, tmp, project, old, new, notes, reuse_tests=False)
            failing = [b for b in g.blocking if not b.startswith("CI ")]
            if failing:
                raise _fail(store, card_id, "the revert fails the checks: " + "; ".join(failing)
                            + "; nothing was moved")
        _before_move()
        if _revalidate_and_move(store, card, repo, main, old, new, None, statuses=REVERTABLE,
                                on_moved=lambda new=new: _record_revert(store, card_id, new, "reverted")):
            return Result(card_id, new, "reverted", notes)
    raise _fail(store, card_id, f"{main} moved twice while reverting; rerun hq revert")


def _record_revert(store: Store, card_id: int, sha: str, how: str) -> None:
    """reverted_sha + outcome in one write. A card waiting on the decision closes as cancelled."""
    with store.lock():
        def apply(c: Card) -> None:
            c.fm["reverted_sha"] = sha
            c.fm["outcome"] = "reverted"
            c.fm["updated"] = store.stamp()
            if c.status == "needs_you":
                store.set_status(c, "cancelled", signed("revert"), note=f"reverted in {sha[:10]}")
            else:
                c.add_history(store.now(), signed("revert"), f"{how}: {c.get('merged_sha')} undone by {sha}")
        store.update(store.get(card_id), apply)
