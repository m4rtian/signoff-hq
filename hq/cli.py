"""The `hq` command. COMMANDS is the single command table: `hq help` and the cheat
sheet in HQ Home.md are both generated from it."""

from __future__ import annotations

import argparse
import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from datetime import date, timedelta

from hq import __version__, alerts, doctor, land, lessons, notes, reject, review, runs, session, usage
from hq.store import KINDS, OWNER, REPEATS, STATUSES, HQError, Store, actor, parse_date

REPO = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Command:
    name: str
    usage: str
    does: str
    example: str
    milestone: str
    built: bool = False


COMMANDS = (
    Command("add", 'hq add <project> "title" [--human | --consult [--source S]] [--employee x] [--due D] [--repeat R] '
            '[--blocked-by N] [--note "text"] [--run [--plan]]',
            "new card in Inbox; --run: approve and start it right away; --consult: a read-only report run (no code; data from the project's consult_fetch, "
            "--source names what to fetch)", 'hq add personal "apply to the partner network" --human --due 2027-01-15', "M1", True),
    Command("ready", "hq ready <id> [--force]", "approve a card (the human gate); at most 3 of your own in Ready",
            "hq ready 3", "M1", True),
    Command("done", "hq done <id>", "finish a human card; repeating cards make the next one",
            "hq done 3", "M1", True),
    Command("ls", "hq ls [--project p] [--status s] [--all]", "list cards (hides done and cancelled unless --all)",
            "hq ls --project pricing-app", "M1", True),
    Command("board", "hq board", "the board in the terminal, one column per status", "hq board", "M1", True),
    Command("show", "hq show <id>", "a card's fields and history", "hq show 3", "M1", True),
    Command("help", "hq help [--all]", "this cheat sheet (--all adds commands not built yet)", "hq help", "M1", True),
    Command("today", "hq today [--slack]", "one screen: needs you, running, due today, focus; daily note; --slack posts counts to #hq",
            "hq today --slack", "M1", True),
    Command("doctor", "hq doctor", "check tools, logins, config, disk and leftover worktrees", "hq doctor", "M1", True),
    Command("run", "hq run <id> | --next [--plan] [--force]", "start an agent run in its own worktree, in the background (queued if one is running)",
            "hq run 3", "M2", True),
    Command("approve-plan", "hq approve-plan <id>", "run a card with its approved plan", "hq approve-plan 3", "M2", True),
    Command("stop", "hq stop <id> | --all", "kill switch: stop runs, mark interrupted, keep the worktree",
            "hq stop --all", "M2", True),
    Command("mode", "hq mode [leave|normal]", "hold banners and Slack alerts for the daily note", "hq mode leave",
            "M2", True),
    Command("accept", 'hq accept <id> --minutes N --useful 1-5 [--note "text"] [--miss name] (or --no-rate)',
            "finish agent work: merge into main (tested first), or confirm a hand or GitHub merge (re-tested); rates it; --miss names what the employee got wrong, so a repeat shows", "hq accept 3 --minutes 10 --useful 4", "M3", True),
    Command("reject", 'hq reject <id> [--reason tag] [--note "text"] [--miss name] [--retry ["notes"] | --discard]',
            "close agent work you don't want (worktree removed, branch kept), or send it back with notes "
            "for another attempt; --discard throws away uncommitted edits", 'hq reject 3 --retry "keep the old API"',
            "M3", True),
    Command("open", "hq open <id> [--finish]", "take over a card's worktree in an interactive Claude session; "
            "when it ends, your edits become a new attempt and the checks run again (--finish: hand back what a "
            "closed terminal left)", "hq open 3", "M3", True),
    Command("pr", "hq pr <id> [--allow-ci]", "GitHub projects: check every commit and the merge with main, "
            "then push hq/<id> and open (or update) its PR", "hq pr 3", "M3", True),
    Command("review", "hq review <id>", "advisory Codex review of the latest tested change (read-only; uses your "
            "ChatGPT allowance)", "hq review 3", "M3", True),
    Command("revert", "hq revert <id>", "undo an accepted card with a revert commit (local projects; GitHub "
            "projects revert on GitHub)", "hq revert 3", "M3", True),
    Command("ask", 'hq ask <employee> [project] "q"', "quick read-only answer", 'hq ask pricing-analyst "..."', "M5"),
    Command("eval", "hq eval <employee>", "rerun an employee's golden tasks", "hq eval pricing-analyst", "M5"),
    Command("stats", "hq stats --export", "write the portfolio numbers", "hq stats --export", "M5"),
)


# --------------------------------------------------------------------------- config

def make_store() -> Store:
    home = Path(os.environ.get("HQ_HOME", "~/vault/hq")).expanduser()
    state = Path(os.environ.get("HQ_STATE", "~/.local/state/hq")).expanduser()
    return Store(home, state)


def load_projects() -> dict:
    path = projects_path()
    if not path.exists():
        raise HQError(f"no project list at {path}: create it (see projects.example.toml) or set HQ_PROJECTS")
    with open(path, "rb") as fh:
        return tomllib.load(fh).get("projects", {})


def load_employees() -> set[str]:
    roster = roster_path()
    if not roster.exists():
        return set()
    return set(re.findall(r"(?m)^  ([a-z0-9][a-z0-9-]*):\s*$", roster.read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- output

def help_text(show_all: bool = False) -> str:
    shown = [c for c in COMMANDS if c.built or show_all]
    width = min(max(len(c.usage) for c in shown), 42)  # a long usage gets its own line
    lines = [f"hq {__version__}: a board for coding agents. Cards live in ~/vault/hq/tasks.", ""]
    for c in shown:
        tag = "" if c.built else f"  [{c.milestone}]"
        if len(c.usage) > width:
            lines += [f"  {c.usage}", f"  {'':{width}}  {c.does}{tag}"]
        else:
            lines.append(f"  {c.usage.ljust(width)}  {c.does}{tag}")
    if not show_all:
        lines += ["", "More commands are on the way: hq help --all"]
    return "\n".join(lines)


def card_line(c) -> str:
    due = f"  due {c.get('due')}" if c.get("due") else ""
    who = "you" if c.kind == "human" else (c.get("employee") or c.kind)
    status = "queued" if c.status == "ready" and isinstance(c.get("queued"), int) else str(c.status)
    return f"#{c.id:<4} {status:<10} {str(c.get('project', '-')):<13} {who:<22} {c.title}{due}"


# --------------------------------------------------------------------------- commands

def cmd_add(store: Store, a) -> None:
    projects = load_projects()
    if a.project not in projects:
        raise HQError(f"unknown project {a.project!r}; known: {', '.join(sorted(projects))} (add it to hq/projects.toml)")
    if a.consult and a.human:
        raise HQError("a card is either --human or --consult")
    kind = "human" if a.human else "consult" if a.consult else a.kind
    if a.source and kind != "consult":
        raise HQError("--source is for consult cards (--consult)")
    if a.employee:
        employees = load_employees()
        if employees and a.employee not in employees:
            raise HQError(f"unknown employee {a.employee!r}; roster has {', '.join(sorted(employees))}")
    if a.plan and not a.run:
        raise HQError("--plan goes with --run")
    if a.run and (kind == "human" or a.due or a.repeat or a.blocked_by):
        raise HQError("--run starts an agent now, so it doesn't go with --human, --due, --repeat or --blocked-by")
    if a.due and not parse_date(a.due):
        raise HQError("--due must be a date like 2027-01-15")
    blocked = [int(x) for x in a.blocked_by] if a.blocked_by else []
    if blocked:
        for b in blocked:
            store.get(b)  # raises if missing
    card = store.create(a.title, a.project, kind=kind, employee=a.employee, due=a.due,
                        repeat=a.repeat, blocked_by=blocked, parent=a.parent,
                        consult_sources=list(a.source) if a.source else None)
    if a.note:
        card = store.update(card, lambda c: setattr(c, "body", f"## Notes\n\n{a.note}\n\n" + c.body))
    print(f"added #{card.id} to inbox: {card.title}  ({card.path.name})")
    if a.run:
        cmd_ready(store, argparse.Namespace(id=card.id, force=False))
        cmd_run(store, argparse.Namespace(id=card.id, next=False, plan=a.plan, force=False))


def cmd_ready(store: Store, a) -> None:
    card = store.ready(a.id, force=a.force)
    if card.status == "blocked":
        print(f"#{card.id} waits on open cards, so it is blocked; it moves to ready when they are done")
    else:
        print(f"#{card.id} is ready: {card.title}")


def cmd_done(store: Store, a) -> None:
    card, nxt = store.done(a.id)
    print(f"#{card.id} done: {card.title}")
    if nxt:
        print(f"next repeat: #{nxt.id} due {nxt.get('due')}")


def cmd_ls(store: Store, a) -> None:
    cards = [c for c in store.load_all() if c.id is not None]
    if a.project:
        cards = [c for c in cards if c.get("project") == a.project]
    if a.status:
        cards = [c for c in cards if c.status == a.status]
    elif not a.all:
        cards = [c for c in cards if c.status not in ("done", "cancelled")]
    if not cards:
        print("no cards")
        return
    for c in sorted(cards, key=lambda c: c.id):
        print(card_line(c))


def cmd_board(store: Store, a) -> None:
    cards = [c for c in store.load_all() if c.id is not None]
    merged = merged_hints(cards)
    queue = runs.queued_cards(cards)  # shown in line order after RUNNING, not under READY
    for status in STATUSES:
        col = sorted((c for c in cards if c.status == status and c not in queue), key=lambda c: c.id)
        if status in ("done", "cancelled"):
            print(f"{status.upper()} ({len(col)})")
            continue
        print(f"{status.upper()} ({len(col)})")
        for c in col:
            extra = f" [{c.get('needs')}]" if c.get("needs") else ""
            if c.id in merged:
                extra += " · " + notes.MERGED_HINT.format(id=c.id)
            print(f"  #{c.id} {c.title} ({c.get('project')}){extra}")
        if status == "running" and queue:
            print(f"QUEUED ({len(queue)})")
            for n, c in enumerate(queue, 1):
                print(f"  {n}. #{c.id} {c.title} ({c.get('project')})")
    other = [c for c in cards if c.status not in STATUSES]
    if other:
        print(f"UNKNOWN STATUS ({len(other)}): " + ", ".join(f"#{c.id}" for c in other))


def cmd_show(store: Store, a) -> None:
    card = store.get(a.id)
    print(f"#{card.id} {card.title}")
    print(f"file: {card.path}")
    for k, v in card.fm.items():
        if k in ("id", "title") or v in (None, "", []):
            continue
        print(f"  {k}: {v}")
    body = card.body.strip()
    if body:
        print()
        print(body)


def projects_path() -> Path:
    return Path(os.environ.get("HQ_PROJECTS", REPO / "hq" / "projects.toml")).expanduser()


def roster_path() -> Path:
    return Path(os.environ.get("HQ_ROSTER", REPO / "roster.yaml")).expanduser()


def log_command(store: Store, name: str) -> None:
    store.state.mkdir(parents=True, exist_ok=True)
    with open(store.state / "commands.log", "a") as fh:
        fh.write(f"{date.today().isoformat()} {name}\n")


def pick_tip(store: Store, today: date) -> str:
    """One command the owner hasn't used in two weeks, rotating daily (design: Commands)."""
    recent = set()
    try:
        cutoff = (today - timedelta(days=14)).isoformat()
        for line in (store.state / "commands.log").read_text().splitlines():
            day, _, name = line.partition(" ")
            if day >= cutoff:
                recent.add(name)
    except OSError:
        pass
    pool = [c for c in COMMANDS if c.built and c.name != "help" and c.name not in recent]
    pool = pool or [c for c in COMMANDS if c.built and c.name != "help"]
    c = pool[today.toordinal() % len(pool)]
    return f"`{c.example}`: {c.does}"


def write_daily(store: Store, force: bool = False) -> Path | None:
    today = store.now().date()
    path = store.home / "daily" / f"{today.isoformat()}.md"
    if path.exists() and not force:
        return None
    s = summary(store, today)
    return notes.write_daily(store.home, s, today, pick_tip(store, today), doctor.load(store.state),
                             usage.describe(usage.read()))


def merged_hints(cards) -> set[int]:
    try:
        return land.merged_hints(cards, load_projects())
    except (OSError, tomllib.TOMLDecodeError):
        return set()


def summary(store: Store, today) -> dict:
    cards = store.load_all()
    s = notes.summarize(cards, today)
    s["merged"] = merged_hints(cards)
    s["cost_today"] = runs.cost_on(today)
    s["held"] = alerts.held_lines(store.state)
    s["mode"] = alerts.mode(store.state)
    s["lessons"] = lessons.due(runs.employees_dir())
    return s


def cmd_today(store: Store, a) -> None:
    today = store.now().date()
    s = summary(store, today)
    usage_line = usage.describe(usage.read())
    print(notes.render_today(s, today, pick_tip(store, today), doctor.load(store.state), usage_line))
    write_daily(store, force=True)
    if a.slack:
        print("slack: " + alerts.send_slack(alerts.daily_summary(s, s["held"], usage_line, today)))
    # The owner reading hq today outside quiet hours counts as seeing the held alerts; the
    # scheduled 08:30 run (no terminal) doesn't, so they stay in the list.
    if s["held"] and sys.stdout.isatty() and \
            not alerts.holding(store.state, runs.hq_settings().get("quiet_hours"), store.now()):
        alerts.clear_held(store.state)


def cmd_mode(store: Store, a) -> None:
    if a.mode is None:
        print(f"mode: {alerts.mode(store.state)} · quiet hours: {runs.hq_settings().get('quiet_hours') or 'off'}")
        return
    alerts.set_mode(store.state, a.mode)
    if a.mode == "leave":
        print("leave mode on: banners and Slack alerts are held for the daily note. End it with hq mode normal.")
    else:
        n = len(alerts.held(store.state))
        print("back to normal: alerts resume" + (f"; {n} held alert(s) show in hq today" if n else "") + ".")


def cmd_doctor(store: Store, a) -> None:
    active = {c.id for c in store.load_all() if c.id and c.status in ("running", "needs_you")}
    checks = doctor.run_all(projects_path(), roster_path(), store.home, active)
    doctor.save(checks, store.state)
    mark = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL"}
    for c in checks:
        print(f"{mark[c.level]}  {c.name}: {c.detail}")
    bad = [c for c in checks if c.level != "ok"]
    print(f"\n{len(bad)} flag(s); they appear in today's daily note." if bad else "\nall good")
    write_daily(store, force=True)
    return 1 if any(c.level == "fail" for c in checks) else 0


def cmd_run(store: Store, a) -> None:
    plan, force = a.plan, a.force
    if a.next:  # queued cards first (FIFO), then Ready by id
        cards = store.load_all()
        queue = runs.queued_cards(cards)
        ready = sorted((c for c in cards if c.status == "ready" and c.kind in ("agent", "consult")),
                       key=lambda c: c.id)
        if not queue and not ready:
            raise HQError("no agent cards in Ready")
        nxt = queue[0] if queue else ready[0]
        card_id = nxt.id
        if queue:
            plan, force = plan or bool(nxt.get("queued_plan")), force or bool(nxt.get("queued_force"))
    elif a.id is None:
        raise HQError("give a card id, or --next")
    else:
        card_id = a.id
    attempt = runs.start(store, card_id, load_projects(), force=force, plan=plan, queue=True)
    if not attempt:
        queue = [c.id for c in runs.queued_cards(store.load_all())]
        if card_id not in queue:  # the other run ended in between, and its worker took this card
            print(f"#{card_id} was queued and has already left the queue; see hq ls.")
            return
        place = queue.index(card_id) + 1
        running = ", ".join(f"#{c.id}" for c in store.load_all() if c.status == "running")
        print(f"#{card_id} is queued ({place} in line): {running} is running; it starts when that run ends.")
        print("  queue: hq ls   leave the queue: move the card out of Ready")
        return
    print(f"#{card_id} is {'planning' if plan else 'running'} in the background (attempt {attempt}).")
    print(f"  watch: hq show {card_id}   stop: hq stop {card_id}   log: {runs.run_dir(card_id)}/")


def confirm_guesses(card) -> None:
    """A guess doesn't stop a planning run the way a question does, so show each one before the plan
    is approved. A plan without guesses runs as before, also from a script."""
    guesses = runs.plan_guesses(card)
    if not guesses:
        return
    listed = "\n".join([f"This plan rests on {len(guesses)} guess{'es' if len(guesses) > 1 else ''}:",
                        *(f"  {n}. {g}" for n, g in enumerate(guesses, 1))])
    fix = f"to correct a guess, write the answer in the card's Notes, then hq ready {card.id} and hq run {card.id} --plan"
    if not sys.stdin.isatty():
        raise HQError(f"{listed}\nnot approved: a plan with guesses needs a yes at a terminal; {fix}")
    try:
        yes = input(f"{listed}\nApprove with these? (y/n) ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        yes = False
    if not yes:
        raise HQError(f"plan not approved; nothing was changed. {fix[0].upper()}{fix[1:]}")


def cmd_approve_plan(store: Store, a) -> None:
    card = store.get(a.id)
    if card.status == "needs_you" and card.get("needs") == "plan_review":  # otherwise start() says why not
        confirm_guesses(card)
    attempt = runs.start(store, a.id, load_projects(), force=a.force, approved=True)
    print(f"#{a.id} is running with its approved plan (attempt {attempt}).")
    print(f"  watch: hq show {a.id}   stop: hq stop {a.id}")


def cmd_stop(store: Store, a) -> None:
    if a.all:
        ids = [c.id for c in store.load_all() if c.status == "running"]
    elif a.id is not None:
        ids = [a.id]
    else:
        raise HQError("give a card id, or --all")
    if not ids:
        print("nothing is running")
    for i in ids:
        killed = runs.stop(store, i)
        print(f"#{i} stopped{'' if killed else ' (its process was already gone)'}; worktree kept for inspection")


def miss_name(text: str) -> str:
    if not lessons.MISS_NAME.fullmatch(text):
        raise argparse.ArgumentTypeError("use a short name like value-inputs (lowercase letters, digits, dashes)")
    return text


def ask_rating(a, tty: bool | None = None) -> land.Rating:
    """Value rating (design: Value rating; S13: required, because unrated cards left Scorecards and
    the case study with no numbers). Flags win; at a terminal HQ asks until both are given; with no
    terminal, accept refuses without them. `--no-rate` skips on purpose and the card records that."""
    r = land.Rating(a.minutes, a.useful, a.note or "", miss=a.miss)
    if a.no_rate:
        r.skipped = True
        return r
    if r.minutes_saved is not None and r.usefulness is not None:
        return r
    if not (sys.stdin.isatty() if tty is None else tty):
        raise HQError(f"hq accept needs a rating: --minutes N --useful 1-5 (or --no-rate to skip on purpose)")
    try:
        while r.minutes_saved is None:
            v = input("Minutes this saved you (0 if none): ").strip()
            r.minutes_saved = int(v) if v.isdigit() else None
        while r.usefulness is None:
            v = input("Usefulness 1-5: ").strip()
            r.usefulness = int(v) if v in ("1", "2", "3", "4", "5") else None
        if not r.note:
            r.note = input("A note for the lessons line (optional): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        raise HQError(f"not accepted: no rating (rerun with --minutes N --useful 1-5, or --no-rate)")
    return r


def need_owner(command: str, tty: bool | None = None) -> None:
    """accept, pr and revert are the owner's sign-off, so an agent's session or a script is refused
    before anything happens. A guardrail against accidents, not a lock: see store.actor()."""
    if actor() != OWNER:
        raise HQError(f"hq {command} is the owner's sign-off and this is a {actor()}: run it yourself in a normal terminal window")
    if not (sys.stdin.isatty() if tty is None else tty):
        raise HQError(f"hq {command} asks for a typed confirmation, so it needs a terminal")


def confirm(command: str, card, effect: str) -> None:
    try:
        typed = input(f"#{card.id} {card.title}\n{effect}\nType {card.id} to confirm: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        typed = ""
    if typed.lstrip("#") != str(card.id):
        raise HQError(f"hq {command} not confirmed; nothing was changed")


def _with_warnings(card, effect: str) -> str:
    return "\n".join([effect, *(f"  ⚠ {w}" for w in land.sign_off_warnings(card))])


def cmd_accept(store: Store, a) -> None:
    card = store.get(a.id)
    if card.status != "done":  # a rerun on a finished card only reports
        need_owner("accept")
    rated = card.get("rating") == "skipped" or (card.get("minutes_saved") is not None
                                                 and card.get("usefulness") is not None)
    # Done, rated already, or a rerun after accept stopped partway: the first rating stands.
    rating = land.Rating() if card.status == "done" or rated or card.get("accept_step") else ask_rating(a)
    if card.status != "done":
        confirm("accept", card, "Accepts this report; no code changes." if card.kind == "consult"
                else _with_warnings(card, f"Accepts this work for {card.get('project')}. HQ checks it and lands it "
                                          "on main if it is not there yet."))
    res = land.accept(store, a.id, load_projects(), rating)
    if res.how == "already accepted":
        print(f"#{a.id} was already accepted" + (f" (landed as {res.merged_sha[:10]})" if res.merged_sha else ""))
        return
    if res.how == "cancelled after landing":
        print(f"#{a.id} stays cancelled; it had already landed as {str(res.merged_sha)[:10]}")
    else:
        landed = (f"landed as {res.merged_sha[:10]}" if res.merged_sha
                  else "report kept on the card, no git" if res.how == "consult report accepted"
                  else "no revert target recorded" if res.how == "merged indirectly" else "nothing to merge")
        print(f"#{a.id} accepted ({res.how}): {landed}")
    for n in res.notes:
        print(f"  {n}")


def cmd_pr(store: Store, a) -> None:
    need_owner("pr")
    card = store.get(a.id)
    confirm("pr", card, _with_warnings(card, "Pushes this branch to GitHub and opens or updates its pull request."
                                       + (" CI config changes are allowed." if a.allow_ci else "")))
    res = land.pr(store, a.id, load_projects(), allow_ci=a.allow_ci)
    if res.url:
        print(f"#{a.id} PR {res.action}: {res.url} (pushed {res.pushed_sha[:10]})")
    else:
        print(f"#{a.id} {res.action}: pushed {res.pushed_sha[:10]}")
    for n in res.notes:
        print(f"  {n}")
    return 0 if res.ok else 1


def cmd_review(store: Store, a) -> None:
    res = review.review_card(store, a.id, load_projects())
    extra = f": {res.reason}" if res.reason else ""
    if res.review == "findings":
        extra = f": {len(res.findings)} finding(s)" + (" (partial)" if res.partial else "")
    print(f"#{a.id} review {res.review}{extra}" + (" — see the card's Review section" if res.findings else ""))
    return 0  # advisory: an unavailable review is not a command failure


def cmd_revert(store: Store, a) -> None:
    need_owner("revert")
    confirm("revert", store.get(a.id), "Undoes this card's change on main with a revert commit.")
    res = land.revert(store, a.id, load_projects())
    if res.how == "already reverted":
        print(f"#{a.id} was already reverted" + (f" ({res.merged_sha[:10]})" if res.merged_sha else ""))
    else:
        print(f"#{a.id} reverted on main: {res.merged_sha[:10]}")
    for n in res.notes:
        print(f"  {n}")


def ask_reason(a) -> str | None:
    """Rejection reason tag (design: Rejection patterns): the flag wins; otherwise one prompt at
    a terminal. No terminal or Ctrl-C leaves it untagged and reject goes on."""
    if a.reason or a.no_ask or not sys.stdin.isatty():
        return a.reason
    choices = ", ".join(f"{i} {r}" for i, r in enumerate(reject.REASONS, 1))
    try:
        v = input(f"Reason ({choices}; Enter to skip): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if v.isdigit() and 1 <= int(v) <= len(reject.REASONS):
        return reject.REASONS[int(v) - 1]
    return v if v in reject.REASONS else None


def cmd_reject(store: Store, a) -> None:
    card = store.get(a.id)
    reason = a.reason if card.status in ("done", "running") else ask_reason(a)
    res = reject.reject(store, a.id, load_projects(), reason=reason, note=a.note or "", retry=a.retry,
                        discard=a.discard, miss=a.miss)
    if res.action == "retrying":
        print(f"#{a.id} sent back: attempt {res.attempt} is running in the background.")
        print(f"  watch: hq show {a.id}   stop: hq stop {a.id}   log: {runs.run_dir(a.id)}/")
    else:
        tag = store.get(a.id).get("reject_reason")
        print(f"#{a.id} {res.action}" + (f" ({tag})" if tag else " (no reason tag)"))
    for n in res.notes:
        print(f"  {n}")


def cmd_open(store: Store, a) -> None:
    res = session.open_card(store, a.id, load_projects(), finish_only=a.finish)
    if res.action == "no edits":
        print(f"#{a.id} closed with no edits; the card is unchanged")
    elif res.attempt:
        print(f"#{a.id} {res.action}: your edits are attempt {res.attempt} ({str(res.head_sha)[:10]})")
    else:
        print(f"#{a.id} {res.action}")
    for n in res.notes:
        print(f"  {n}")


HANDLERS = {"open": cmd_open, "reject": cmd_reject, "accept": cmd_accept, "pr": cmd_pr, "review": cmd_review, "revert": cmd_revert, "mode": cmd_mode, "approve-plan": cmd_approve_plan, "run": cmd_run, "stop": cmd_stop, "today": cmd_today, "doctor": cmd_doctor, "add": cmd_add, "ready": cmd_ready, "done": cmd_done, "ls": cmd_ls,
            "board": cmd_board, "show": cmd_show}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hq", add_help=False)
    p.add_argument("--version", action="version", version=f"hq {__version__}")
    sub = p.add_subparsers(dest="cmd")
    h = sub.add_parser("help")
    h.add_argument("--all", action="store_true")
    add = sub.add_parser("add")
    add.add_argument("project")
    add.add_argument("title")
    add.add_argument("--human", action="store_true")
    add.add_argument("--kind", choices=KINDS, default="agent")
    add.add_argument("--consult", action="store_true")
    add.add_argument("--source", action="append", metavar="S")
    add.add_argument("--employee")
    add.add_argument("--due")
    add.add_argument("--repeat", choices=REPEATS)
    add.add_argument("--blocked-by", nargs="+", metavar="ID")
    add.add_argument("--parent", type=int)
    add.add_argument("--note")
    add.add_argument("--run", action="store_true")
    add.add_argument("--plan", action="store_true")
    for name in ("ready", "done", "show"):
        sp = sub.add_parser(name)
        sp.add_argument("id", type=lambda s: int(s.lstrip("#")))
        if name == "ready":
            sp.add_argument("--force", action="store_true")
    today_p = sub.add_parser("today")
    today_p.add_argument("--slack", action="store_true")
    mode_p = sub.add_parser("mode")
    mode_p.add_argument("mode", nargs="?", choices=alerts.MODES)
    sub.add_parser("doctor")
    run = sub.add_parser("run")
    run.add_argument("id", nargs="?", type=lambda s: int(s.lstrip("#")))
    run.add_argument("--next", action="store_true")
    run.add_argument("--force", action="store_true")
    run.add_argument("--plan", action="store_true")
    ap = sub.add_parser("approve-plan")
    ap.add_argument("id", type=lambda s: int(s.lstrip("#")))
    ap.add_argument("--force", action="store_true")
    stop = sub.add_parser("stop")
    stop.add_argument("id", nargs="?", type=lambda s: int(s.lstrip("#")))
    stop.add_argument("--all", action="store_true")
    worker = sub.add_parser("_worker")
    worker.add_argument("id", type=int)
    worker.add_argument("attempt", type=int)
    ls = sub.add_parser("ls")
    ls.add_argument("--project")
    ls.add_argument("--status", choices=STATUSES)
    ls.add_argument("--all", action="store_true")
    sub.add_parser("board")
    acc = sub.add_parser("accept")
    acc.add_argument("id", type=lambda s: int(s.lstrip("#")))
    acc.add_argument("--minutes", type=int)
    acc.add_argument("--useful", type=int, choices=range(1, 6))
    acc.add_argument("--note")
    acc.add_argument("--miss", type=miss_name, metavar="NAME")
    acc.add_argument("--no-rate", action="store_true")
    rej = sub.add_parser("reject")
    rej.add_argument("id", type=lambda s: int(s.lstrip("#")))
    rej.add_argument("--reason", choices=reject.REASONS)
    rej.add_argument("--note")
    rej.add_argument("--miss", type=miss_name, metavar="NAME")
    rej.add_argument("--retry", nargs="?", const="", metavar="NOTES")
    rej.add_argument("--no-ask", action="store_true")
    rej.add_argument("--discard", action="store_true", help="throw away uncommitted edits in the worktree")
    opn = sub.add_parser("open")
    opn.add_argument("id", type=lambda s: int(s.lstrip("#")))
    opn.add_argument("--finish", action="store_true", help="only hand back what a stale session left")
    rev = sub.add_parser("revert")
    rev.add_argument("id", type=lambda s: int(s.lstrip("#")))
    rvp = sub.add_parser("review")
    rvp.add_argument("id", type=lambda s: int(s.lstrip("#")))
    prp = sub.add_parser("pr")
    prp.add_argument("id", type=lambda s: int(s.lstrip("#")))
    prp.add_argument("--allow-ci", action="store_true", help="push even though the branch changes CI config")
    for c in COMMANDS:
        if not c.built and c.name not in sub.choices:
            sub.add_parser(c.name, add_help=False).add_argument("rest", nargs=argparse.REMAINDER)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    a = parser.parse_args(argv)
    if a.cmd == "_worker":  # the detached run process started by hq run
        runs.run_worker(make_store(), a.id, a.attempt, load_projects(), reload=load_projects)
        return 0
    if a.cmd in (None, "help"):
        print(help_text(show_all=getattr(a, "all", False)))
        return 0
    cmd = next(c for c in COMMANDS if c.name == a.cmd)
    if not cmd.built:
        print(f"hq {cmd.name} isn't built yet (planned for {cmd.milestone}).", file=sys.stderr)
        return 2
    store = make_store()
    try:
        report = store.sync()
        for msg in report.messages + runs.recover(store):
            print(f"hq: {msg}")
        log_command(store, a.cmd)
        rc = HANDLERS[a.cmd](store, a) or 0
        for msg in store.sync().messages:  # e.g. a card unblocked by this command
            print(f"hq: {msg}")
        write_daily(store)  # the first hq command of the day writes the daily note
        notes.refresh(store.home, COMMANDS)
    except HQError as e:
        print(f"hq: error: {e}", file=sys.stderr)
        return 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
