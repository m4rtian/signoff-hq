"""T23: `hq reject <id> [--reason tag] [--note "text"] [--retry ["notes"]]`.

Reject closes an agent card the owner doesn't want (M3 contract):
1. Refuse what reject can't close: human cards, a running card, an accepted card (hq revert
   undoes that), a card that already landed.
2. Remove the card's worktree, never over uncommitted work unless the owner says --discard (R10,
   T19). The branch hq/<id> is kept: its commits are not in main. An hq open session holding
   the card refuses reject; a stale one (its hq process gone) goes only with --discard.
3. Move the card to cancelled with outcome rejected and the reason tag, only if it is still
   the status HQ read (a phone move wins: T16, R9).
4. Write the employee's lessons line from HQ fields and the owner's note, never agent text (R5).

A failure leaves the status as it was, adds one History line and is printed (R4); a rerun on
the cancelled card finishes the remaining steps.

`--retry` sends the result back instead: the card runs again with the owner's notes, resuming the
agent's session when it is still there, otherwise as a fresh attempt with the notes and the
last summary (R4 fallback; hq/runs.py)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from hq import land, runs, workspace
from hq.runners import Runner
from hq.store import Card, HQError, StatusConflict, Store, actor, signed

REASONS = ("wrong-scope", "broke-tests", "misread-task", "too-slow", "other")
REJECTABLE = ("needs_you", "blocked")


@dataclass
class RejectResult:
    card_id: int
    action: str  # rejected | already rejected | retrying
    attempt: int | None = None
    notes: list[str] = field(default_factory=list)


def reject(store: Store, card_id: int, projects: dict, reason: str | None = None, note: str = "",
           retry: str | None = None, detach: bool = True, runner: Runner | None = None,
           discard: bool = False, miss: str | None = None) -> RejectResult:
    from hq import session
    if reason is not None and reason not in REASONS:
        raise land.Refusal(f"unknown reason {reason!r}; use one of {', '.join(REASONS)}")
    token = land._CMD.set("reject")
    try:
        with land._card_lock(store, card_id):
            card = store.get(card_id)
            _refuse(card)
            if discard and retry is not None:
                raise land.Refusal("--discard goes with a plain reject: it throws the edits away with the worktree")
            if discard:
                session.discard_note(card_id)  # a live session still refuses
            else:
                session.guard(card_id, "hq reject")
            if retry is not None:
                return _retry(store, card, projects, retry, reason, note, detach, runner, miss)
            try:
                return _reject(store, card, projects, reason, note.strip(), discard, miss)
            except (land.Refusal, land.AcceptStopped):
                raise
            except HQError as e:
                raise land._fail(store, card_id, str(e)[:300])
            except (OSError, subprocess.TimeoutExpired) as e:
                raise land._fail(store, card_id, f"{type(e).__name__}: {str(e)[:250]}")
    finally:
        land._CMD.reset(token)


def _refuse(card: Card) -> None:
    if card.kind == "human":
        raise land.Refusal(f"#{card.id} is a human card; cancel it on the board, or hq done {card.id}")
    if card.status == "running":
        raise land.Refusal(f"#{card.id} is still running; wait for it or hq stop {card.id}")
    if card.status == "done":
        raise land.Refusal(f"#{card.id} was accepted; hq revert {card.id} undoes it")
    if card.get("merged_sha"):
        raise land.Refusal(f"#{card.id} already landed as {str(card.get('merged_sha'))[:10]}; "
                           f"hq revert {card.id} undoes it")
    if card.get("accept_step"):
        raise land.Refusal(f"#{card.id} is partway through hq accept (step {card.get('accept_step')}); "
                           f"rerun hq accept {card.id} to finish it")
    pid = runs.read_pid(card.id)
    if pid and runs.alive(pid):
        raise land.Refusal(f"#{card.id}'s run process is still finishing; try again in a moment")


# --------------------------------------------------------------------------- reject

def _reject(store: Store, card: Card, projects: dict, reason: str | None, note: str,
            discard: bool = False, miss: str | None = None) -> RejectResult:
    if card.status not in REJECTABLE + ("cancelled",):
        raise land.Refusal(f"#{card.id} is {card.status}; only cards in Needs you or Blocked can be rejected "
                           "(cancel an Inbox or Ready card on the board)")
    rerun = card.status == "cancelled" and card.get("outcome") == "rejected"
    notes: list[str] = []
    project = projects.get(card.get("project")) or {}
    repo = Path(project["repo"]).expanduser() if project.get("repo") else None
    if repo is not None:
        _remove_worktree(store, card.id, repo, project, notes, discard, card.status)
    elif discard:
        from hq import session
        session.clear_marker(card.id)

    if card.status != "cancelled" or card.get("outcome") != "rejected":
        def close(c: Card) -> None:
            if c.status != card.status:  # a phone move after the check below: it wins (T16)
                raise _Moved(c.status)
            c.fm["outcome"] = "rejected"
            c.fm["open_session"] = None
            if reason:
                c.fm["reject_reason"] = reason
            what = "rejected" + (f" ({reason})" if reason else "") + (f": {note}" if note else "")
            if c.status == "cancelled":  # cancelled on the board earlier: tag it, keep the status
                c.add_history(store.now(), signed("reject"), what)
            else:
                store.set_status(c, "cancelled", signed("reject"), note=what)
        with store.lock():
            fresh = store.get(card.id)
            if fresh.status != card.status:
                raise HQError(f"#{card.id} moved to {fresh.status} meanwhile; nothing was rejected")
            try:
                store.update(fresh, close)
            except _Moved as e:
                raise HQError(f"#{card.id} moved to {e.status} meanwhile; nothing was rejected")
            except StatusConflict as e:
                raise HQError(str(e))

    final = store.get(card.id)
    line = reject_line(final, store.now().date(), note, miss)
    land.record_lesson(store, final, land.Rating(note=note), notes, line=line, key="HQ reject: rejected")
    if final.get("pr_url"):
        notes.append(f"its PR is still open on GitHub: close it there ({final.get('pr_url')})")
    return RejectResult(card.id, "already rejected" if rerun else "rejected", notes=notes)


class _Moved(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


def _remove_worktree(store: Store, card_id: int, repo: Path, project: dict, notes: list[str],
                     discard: bool = False, status: str | None = None) -> None:
    """Never over uncommitted work (R10) unless the owner said --discard; the branch and its commits stay."""
    from hq import session
    path = workspace.worktree_path(repo, card_id)
    lost = land.uncommitted_work(path, repo) if path.exists() else []
    if lost and not discard:
        raise land._fail(store, card_id, f"the worktree {path} has uncommitted edits ({', '.join(lost[:5])}); "
                                         f"commit them (hq open {card_id} hands edits back as a new attempt) or "
                                         f"throw them away with hq reject {card_id} --discard (nothing was removed)")
    if path.exists():
        # Removal loses only uncommitted edits: never a commit made off hq/<id> (detached HEAD,
        # another branch) or a half-done merge or rebase.
        try:
            session._check_worktree(path, card_id)
        except HQError as e:
            raise land._fail(store, card_id, f"{e} (nothing was removed)")
    if discard and lost:
        with store.lock():  # a phone move wins before anything is thrown away (T16)
            now = store.get(card_id).status
        if now != status:
            raise HQError(f"#{card_id} moved to {now} meanwhile; nothing was discarded or rejected")
        land._note(store, card_id, f"discarding {len(lost)} uncommitted file(s) with hq reject --discard: "
                                   + ", ".join(lost[:10]) + (" …" if len(lost) > 10 else ""))
        notes.append(f"discarded {len(lost)} uncommitted file(s)")
    if path.exists():
        ok, out = workspace.cleanup(repo, card_id, project, delete_branch=False, discard=discard)
        if not ok:
            notes.append("the project's cleanup command failed: " + (out.strip().splitlines() or ["?"])[-1][:160])
        if path.exists():
            raise land._fail(store, card_id, f"could not remove the worktree {path}; hq doctor lists it")
        notes.append("worktree removed")
    if discard:
        session.clear_marker(card_id)  # only once the worktree (and the stale session's edits) is gone
    branch = workspace.branch_name(card_id)
    if land._ref_exists(repo, f"refs/heads/{branch}"):
        tip = land._git(repo, "rev-parse", f"refs/heads/{branch}")
        notes.append(f"branch {branch} kept at {tip[:10]} (git branch -D {branch} deletes it)")


def reject_line(card: Card, day, note: str, miss: str | None = None) -> str:
    """HQ fields + the owner's note only, never agent text (R5). Carries #<id> (D8)."""
    parts = [f"{day:%Y-%m-%d}", f"#{card.id}", str(card.title).replace("\n", " "), "HQ reject: rejected",
             f"reason: {card.get('reject_reason')}" if card.get("reject_reason") else "reason: not tagged"]
    if miss:
        parts.append(f"miss: {miss}")
    if note:
        parts.append(f"{actor()}: {_one_line(note)}")
    return "- " + " · ".join(parts)


def _one_line(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + " …"


# --------------------------------------------------------------------------- retry

def _retry(store: Store, card: Card, projects: dict, notes_text: str, reason: str | None, note: str,
           detach: bool, runner: Runner | None, miss: str | None = None) -> RejectResult:
    if card.status == "cancelled":
        raise land.Refusal(f"#{card.id} is cancelled; move it back to Inbox and hq ready it to run it again")
    prev = card.get("retries")
    # force: The owner is clearing this card from Needs you, so the Needs-you limit doesn't apply.
    try:
        attempt = runs.start(store, card.id, projects, force=True, detach=detach, runner=runner,
                             retry=runs.Retry(notes_text, reason))
    except HQError as e:  # R4: status unchanged, one History line
        raise land._fail(store, card.id, str(e)[:300])
    res = RejectResult(card.id, "retrying", attempt)
    fresh = store.get(card.id)
    line = retry_line(fresh, store.now().date(), int(prev or attempt - 1), reason, note or notes_text, miss)
    land.record_lesson(store, fresh, land.Rating(note=note), res.notes, line=line,
                       key=f"HQ reject --retry: attempt {int(prev or attempt - 1)} sent back")
    return res


def retry_line(card: Card, day, sent_back: int, reason: str | None, note: str, miss: str | None = None) -> str:
    """The tag given with this retry, not an older one still on the card."""
    parts = [f"{day:%Y-%m-%d}", f"#{card.id}", str(card.title).replace("\n", " "),
             f"HQ reject --retry: attempt {sent_back} sent back",
             f"reason: {reason}" if reason else "reason: not tagged"]
    if miss:
        parts.append(f"miss: {miss}")
    if note.strip():
        parts.append(f"{actor()}: {_one_line(note)}")
    return "- " + " · ".join(parts)
