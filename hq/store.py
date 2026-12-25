"""Card store: one markdown file per card in <HQ_HOME>/tasks/ (design: Card contract).

Cards are the single source of truth. Obsidian (desktop and phone) edits the same
files, so every write re-reads the file first, writes atomically, and happens under
one advisory lock. Only the standard library is used.
"""

from __future__ import annotations

import calendar
import fcntl
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator

STATUSES = ("inbox", "ready", "running", "needs_you", "blocked", "done", "cancelled")
NEEDS = ("plan_review", "result_review", "decision", "interrupted", "conflict")
KINDS = ("agent", "human", "consult", "train")
REPEATS = ("daily", "weekly", "monthly")

# Schema v1 (D11): flat, additions allowed, renames not. Written in this order.
SCHEMA = (
    "id", "uid", "hq_status", "title", "project", "kind", "employee", "engine", "model",
    "effort", "status", "needs", "due", "repeat", "blocked_by", "parent", "created",
    "updated", "branch", "pr_url", "session_id", "outcome", "tests", "secret_scan",
    "review", "cost_usd_est", "tokens_total", "turns", "duration_min", "retries",
    "minutes_saved", "usefulness", "reject_reason", "tested_base_sha", "tested_head_sha",
    "branch_base_sha", "repeated_as", "ci_guard", "five_h_share_est", "run_mode", "resume_session",
)
# Fields every new card starts with, so the board and the phone template agree.
CORE = ("id", "uid", "hq_status", "title", "project", "kind", "employee", "status",
        "needs", "due", "repeat", "blocked_by", "parent", "created", "updated")

HISTORY_HEADING = "## History"
OWNER = "Owner"
# Variables the agents set for the commands they run. HQ_RUN is HQ's own unattended runs.
AGENTS = (("HQ_RUN", "HQ agent"), ("CLAUDECODE", "Claude session"), ("CODEX_THREAD_ID", "Codex session"),
          ("CODEX_SANDBOX", "Codex session"))
LOCK_TIMEOUT_S = 10.0
FOCUS_LIMIT = 3  # at most 3 of the owner's own cards in Ready (design: Focus limits)


def actor() -> str:
    """Who is running this command, for card history: the owner, or the agent whose session it is.
    A label, not proof: an agent that hides its variables looks like the owner."""
    return next((name for var, name in AGENTS if os.environ.get(var)), OWNER)


def signed(command: str) -> str:
    return f"{actor()} (hq {command})"


class HQError(Exception):
    """A problem the user can fix; the CLI prints it without a traceback."""


class WriteConflict(Exception):
    """The file changed on disk between our read and our write."""


class StatusConflict(HQError):
    """A status change was based on a status that is no longer on disk (a phone move synced
    in between). The change is not applied: the newer status wins (CEO-R9, T16)."""

    def __init__(self, card_id, on_disk, wanted):
        super().__init__(f"#{card_id} is {on_disk} on disk now (changed meanwhile), so it was not "
                         f"moved to {wanted}; nothing was changed")
        self.on_disk, self.wanted = on_disk, wanted


# --------------------------------------------------------------------------- frontmatter

_KEY = re.compile(r"^([A-Za-z_][\w-]*):(?:\s+(.*?))?\s*$")
_ITEM = re.compile(r"^\s*-\s*(.*?)\s*$")
_INT = re.compile(r"^[-+]?\d+$")
_FLOAT = re.compile(r"^[-+]?(\d+\.\d*|\.\d+|\d+(\.\d*)?[eE][-+]?\d+)$")
_SPECIAL_START = set("-?:,[]{}#&*!|>'\"%@`")


def _scalar(raw: str):
    raw = raw.strip()
    if raw == "" or raw in ("null", "~", "Null", "NULL"):
        return None
    if raw[0] == '"' and raw.endswith('"') and len(raw) >= 2:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw[1:-1]
    if raw[0] == "'" and raw.endswith("'") and len(raw) >= 2:
        return raw[1:-1].replace("''", "'")
    if raw[0] == "[" and raw.endswith("]"):
        inner = raw[1:-1].strip()
        return [_scalar(p) for p in _split_flow(inner)] if inner else []
    if " #" in raw:  # YAML comment after an unquoted value
        raw = raw.split(" #", 1)[0].rstrip()
    if raw in ("true", "True"):
        return True
    if raw in ("false", "False"):
        return False
    if _INT.match(raw):
        return int(raw)
    if _FLOAT.match(raw):
        return float(raw)
    return raw


def _split_flow(s: str) -> list[str]:
    parts, buf, quote = [], [], None
    for ch in s:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch == ",":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def parse(text: str) -> tuple[dict, list[str], str]:
    """Split a card into (frontmatter, key order, body). Handles the YAML subset that
    HQ and Obsidian write: scalars, quoted strings, flow lists and block lists."""
    if not text.startswith("---"):
        return {}, [], text
    lines = text.split("\n")
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None:
        return {}, [], text
    fm: dict = {}
    order: list[str] = []
    i = 1
    while i < end:
        m = _KEY.match(lines[i])
        if not m:
            i += 1
            continue
        key, raw = m.group(1), m.group(2) or ""
        i += 1
        if raw == "":
            items = []
            while i < end and _ITEM.match(lines[i]) and lines[i].lstrip().startswith("-"):
                items.append(_scalar(_ITEM.match(lines[i]).group(1)))
                i += 1
            value = items if items else None
        else:
            value = _scalar(raw)
        if key not in fm:
            order.append(key)
        fm[key] = value
    body = "\n".join(lines[end + 1:])
    if body.startswith("\n"):  # the blank line dump() writes after the header
        body = body[1:]
    return fm, order, body


def _needs_quotes(s: str) -> bool:
    if s == "" or s != s.strip() or "\n" in s:
        return True
    if s[0] in _SPECIAL_START or ": " in s or " #" in s or s.endswith(":"):
        return True
    return not isinstance(_scalar(s), str)


def _format(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    return json.dumps(s, ensure_ascii=False) if _needs_quotes(s) else s


def dump(fm: dict, order: list[str], body: str) -> str:
    keys = [k for k in SCHEMA if k in fm] + [k for k in order if k in fm and k not in SCHEMA]
    keys += [k for k in fm if k not in keys]
    out = ["---"]
    for k in keys:
        v = fm[k]
        if isinstance(v, list):
            if not v:
                out.append(f"{k}: []")
            else:
                out.append(f"{k}:")
                out.extend(f"  - {_format(x)}" for x in v)
        else:
            text = _format(v)
            out.append(f"{k}: {text}" if text else f"{k}:")
    out.append("---")
    rest = body.lstrip("\n")
    return "\n".join(out) + "\n" + ("\n" + rest if rest else "")


# --------------------------------------------------------------------------- cards


@dataclass
class Card:
    path: Path
    fm: dict
    order: list[str]
    body: str
    raw: str = ""

    @property
    def id(self) -> int | None:
        v = self.fm.get("id")
        return v if isinstance(v, int) else None

    @property
    def status(self):
        return self.fm.get("status")

    @property
    def kind(self):
        return self.fm.get("kind")

    @property
    def title(self) -> str:
        return str(self.fm.get("title") or self.path.stem)

    def get(self, key, default=None):
        v = self.fm.get(key)
        return default if v is None else v

    def text(self) -> str:
        return dump(self.fm, self.order, self.body)

    def add_history(self, when: datetime, who: str, what: str) -> None:
        line = f"- {when:%Y-%m-%d %H:%M} · {who} · {what}"
        body = self.body.rstrip("\n")
        idx = _heading_index(body, HISTORY_HEADING)
        if idx is None:
            self.body = (body + "\n\n" if body.strip() else "\n") + f"{HISTORY_HEADING}\n\n{line}\n"
            return
        nxt = _next_heading(body, idx + len(HISTORY_HEADING))
        if nxt is None:
            self.body = body + "\n" + line + "\n"
        else:
            head, tail = body[:nxt].rstrip("\n"), body[nxt:]
            self.body = head + "\n" + line + "\n\n" + tail + "\n"


def _heading_index(body: str, heading: str) -> int | None:
    m = re.search(rf"(?m)^{re.escape(heading)}\s*$", body)
    return m.start() if m else None


def _next_heading(body: str, start: int) -> int | None:
    m = re.compile(r"(?m)^## ").search(body, start)
    return m.start() if m else None


def slugify(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return s[:50].rstrip("-") or "card"


def add_period(d: date, repeat: str) -> date:
    if repeat == "daily":
        return d + timedelta(days=1)
    if repeat == "weekly":
        return d + timedelta(days=7)
    if repeat == "monthly":
        y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))
    raise HQError(f"unknown repeat {repeat!r} (use {', '.join(REPEATS)})")


def parse_date(value) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


# Manual moves the owner may make in Obsidian (D9). Everything else is reverted.
def manual_move_allowed(kind, old, new) -> bool:
    if new == "cancelled":
        return True
    if {old, new} == {"inbox", "ready"}:
        return True
    return new == "done" and kind == "human" and old in ("inbox", "ready", "blocked")


# --------------------------------------------------------------------------- store


@dataclass
class SyncReport:
    messages: list[str] = field(default_factory=list)

    def add(self, msg: str) -> None:
        self.messages.append(msg)


QUEUE_FIELDS = ("queued", "queued_plan", "queued_force")  # the run queue (hq/runs.py, task #14)


def clear_queue_fields(card: Card) -> None:
    for k in QUEUE_FIELDS:
        if k in card.fm:
            card.fm[k] = None


class Store:
    def __init__(self, home: Path, state: Path, clock: Callable[[], datetime] | None = None):
        self.home = Path(home)
        self.state = Path(state)
        self.tasks_dir = self.home / "tasks"
        self.clock = clock or datetime.now
        self._locked = False

    # ---- paths and time
    def now(self) -> datetime:
        return self.clock().replace(second=0, microsecond=0)

    def stamp(self) -> str:
        return self.now().strftime("%Y-%m-%dT%H:%M:%S")

    def ensure_dirs(self) -> None:
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        self.state.mkdir(parents=True, exist_ok=True)

    # ---- lock (D13)
    @contextmanager
    def lock(self) -> Iterator[None]:
        if self._locked:  # re-entrant within one process
            yield
            return
        self.ensure_dirs()
        fh = open(self.state / "lock", "a+")
        deadline = time.monotonic() + LOCK_TIMEOUT_S
        try:
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise HQError("another hq command holds the lock; try again in a moment")
                    time.sleep(0.05)
            self._locked = True
            yield
        finally:
            self._locked = False
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            finally:
                fh.close()

    # ---- reading
    def read(self, path: Path) -> Card:
        raw = path.read_text(encoding="utf-8")
        fm, order, body = parse(raw)
        return Card(path=path, fm=fm, order=order, body=body, raw=raw)

    def load_all(self) -> list[Card]:
        if not self.tasks_dir.is_dir():
            return []
        cards = []
        for p in sorted(self.tasks_dir.glob("*.md")):
            try:
                cards.append(self.read(p))
            except (OSError, UnicodeDecodeError):
                continue
        return cards

    def get(self, card_id: int) -> Card:
        matches = [c for c in self.load_all() if c.id == card_id]
        if not matches:
            raise HQError(f"no card #{card_id}")
        if len(matches) > 1:
            names = ", ".join(c.path.name for c in matches)
            raise HQError(f"card #{card_id} exists in more than one file ({names}); delete the copy first")
        return matches[0]

    # ---- writing
    def write(self, card: Card) -> None:
        """Atomic write (temp + rename) that refuses to overwrite a newer file. The compare runs
        right before the rename, after the temp file is ready, so the window in which a Sync
        write (which takes no lock) could be lost is as short as the filesystem allows."""
        text = card.text()
        tmp = card.path.with_name(f".{card.path.name}.hq-tmp")
        tmp.write_text(text, encoding="utf-8")
        current = card.path.read_text(encoding="utf-8") if card.path.exists() else ""
        if current != card.raw:
            tmp.unlink(missing_ok=True)
            raise WriteConflict(card.path.name)
        os.replace(tmp, card.path)
        card.raw = text

    def update(self, card: Card, fn: Callable[[Card], None]) -> Card:
        """Apply fn to the card and write it; on a concurrent edit re-read and re-apply.
        A status change made by fn is applied only if the status on disk is still the one the
        caller read (`card.status`); otherwise StatusConflict, and nothing is written (T16)."""
        seen = card.status
        for _ in range(3):
            fresh = self.read(card.path) if card.path.exists() else card
            before = fresh.status
            fn(fresh)
            if fresh.status != before and before != seen:
                raise StatusConflict(card.id, before, fresh.status)
            try:
                self.write(fresh)
                return fresh
            except WriteConflict:
                continue
        raise HQError(f"{card.path.name} keeps changing on disk; try again")

    # ---- ids (D10)
    def next_id(self, cards: list[Card] | None = None) -> int:
        counter = self.state / "counter"
        last = int(counter.read_text().strip() or 0) if counter.exists() else 0
        seen = max((c.id or 0 for c in (cards if cards is not None else self.load_all())), default=0)
        new = max(last, seen) + 1
        counter.write_text(f"{new}\n")
        return new

    def _new_path(self, card_id: int, title: str) -> Path:
        base = f"{card_id}-{slugify(title)}"
        path = self.tasks_dir / f"{base}.md"
        n = 2
        while path.exists():
            path = self.tasks_dir / f"{base}-{n}.md"
            n += 1
        return path

    # ---- transitions made by HQ
    def set_status(self, card: Card, new: str, who: str = "HQ", needs: str | None = None,
                   note: str = "") -> None:
        if new not in STATUSES:
            raise HQError(f"unknown status {new!r}")
        old = card.status
        card.fm["status"] = new
        card.fm["hq_status"] = new
        card.fm["needs"] = needs if new == "needs_you" else None
        if new != "ready":  # a card that leaves Ready leaves the run queue too (hq run, task #14)
            clear_queue_fields(card)
        card.fm["updated"] = self.stamp()
        what = f"{old} → {new}" + (f" ({needs})" if needs and new == "needs_you" else "")
        card.add_history(self.now(), who, what + (f": {note}" if note else ""))

    def create(self, title: str, project: str, kind: str = "agent", status: str = "inbox",
               who: str | None = None, **extra) -> Card:
        if kind not in KINDS:
            raise HQError(f"kind must be one of {', '.join(KINDS)}")
        title = title.strip()
        if not title:
            raise HQError("a card needs a title")
        with self.lock():
            cards = self.load_all()
            card_id = self.next_id(cards)
            fm = {k: None for k in CORE}
            fm.update(id=card_id, uid=uuid.uuid4().hex[:12], hq_status=status, title=title,
                      project=project, kind=kind, status=status, blocked_by=[],
                      created=self.stamp(), updated=self.stamp())
            for k, v in extra.items():
                if v is not None:
                    fm[k] = v
            card = Card(path=self._new_path(card_id, title), fm=fm, order=list(fm), body="")
            card.add_history(self.now(), who or signed("add"), f"created in {status}")
            self.write(card)
            return card

    def open_blockers(self, card: Card, by_id: dict[int, Card]) -> list[int]:
        out = []
        for b in card.get("blocked_by", []) or []:
            if not isinstance(b, int):
                continue
            blocker = by_id.get(b)
            if blocker is None or blocker.status != "done":
                out.append(b)
        return out

    def my_ready(self, cards: list[Card]) -> list[Card]:
        return [c for c in cards if c.id and c.kind == "human" and c.status == "ready"]

    def ready(self, card_id: int, who: str | None = None, force: bool = False) -> Card:
        with self.lock():
            card = self.get(card_id)
            replan = card.status == "needs_you" and card.get("needs") == "plan_review"  # turned down, notes edited
            if card.status not in ("inbox", "blocked") and not replan:
                raise HQError(f"#{card_id} is {card.status}; only inbox cards and waiting plans can be made ready")
            cards = self.load_all()
            by_id = {c.id: c for c in cards if c.id}
            blockers = self.open_blockers(card, by_id)
            target = "blocked" if blockers else "ready"
            mine = self.my_ready(cards)
            if target == "ready" and card.kind == "human" and len(mine) >= FOCUS_LIMIT and not force:
                ids = ", ".join(f"#{c.id}" for c in mine)
                raise HQError(f"you already have {len(mine)} of your own cards in Ready ({ids}); "
                              f"finish or move one back first, or use --force")
            if card.status == target:
                return card
            note = "waiting on " + ", ".join(f"#{b}" for b in blockers) if blockers else ""
            return self.update(card, lambda c: self.set_status(c, target, who or signed("ready"), note=note))

    def done(self, card_id: int, who: str | None = None) -> tuple[Card, Card | None]:
        with self.lock():
            card = self.get(card_id)
            if card.kind != "human":
                raise HQError(f"#{card_id} is an {card.kind} card; agent work is finished with hq accept {card_id}")
            if card.status not in ("inbox", "ready", "blocked"):
                raise HQError(f"#{card_id} is {card.status}; it can't be marked done")
            card = self.update(card, lambda c: self.set_status(c, "done", who or signed("done")))
            nxt = self._spawn_repeat(card)
            return card, nxt

    def _spawn_repeat(self, card: Card) -> Card | None:
        repeat = card.get("repeat")
        if card.status != "done" or repeat not in REPEATS or card.get("repeated_as"):
            return None
        today = self.now().date()
        due = add_period(parse_date(card.get("due")) or today, repeat)
        while due <= today:
            due = add_period(due, repeat)
        status = "ready" if card.kind == "human" else "inbox"  # agent cards keep the human gate
        nxt = self.create(card.title, card.get("project"), kind=card.kind or "human", status=status,
                          who="HQ (repeat)", employee=card.get("employee"), repeat=repeat,
                          due=due.isoformat(), parent=card.get("parent"))
        self.update(card, lambda c: (c.fm.__setitem__("repeated_as", nxt.id),
                                     c.add_history(self.now(), "HQ", f"next repeat is #{nxt.id}")))
        return nxt

    # ---- reconcile with Obsidian edits (run at the start of every hq command)
    def sync(self) -> SyncReport:
        report = SyncReport()
        with self.lock():
            self.ensure_dirs()
            cards = self.load_all()
            self._register_new(cards, report)
            cards = self.load_all()
            self._check_duplicates(cards, report)
            for card in cards:
                if card.id is not None:
                    self._reconcile_status(card, report)
            cards = self.load_all()
            self._recheck_blocked(cards, report)
            for card in self.load_all():
                nxt = self._spawn_repeat(card)
                if nxt:
                    report.add(f"#{card.id} repeats: created #{nxt.id} due {nxt.get('due')}")
        return report

    def _register_new(self, cards: list[Card], report: SyncReport) -> None:
        for card in cards:
            if card.id is not None:
                continue

            def register(c: Card) -> None:
                c.fm["id"] = self.next_id()
                c.fm.setdefault("uid", None)
                if not c.fm.get("uid"):
                    c.fm["uid"] = uuid.uuid4().hex[:12]
                if not c.fm.get("title"):
                    c.fm["title"] = c.path.stem
                if c.fm.get("kind") not in KINDS:
                    c.fm["kind"] = "human"
                if c.fm.get("status") not in ("inbox", "ready"):
                    c.fm["status"] = "inbox"
                c.fm["hq_status"] = c.fm["status"]
                if isinstance(c.fm.get("blocked_by"), (int, str)):
                    c.fm["blocked_by"] = [c.fm["blocked_by"]]
                for k in CORE:
                    c.fm.setdefault(k, None)
                if not c.fm.get("created"):
                    c.fm["created"] = datetime.fromtimestamp(c.path.stat().st_mtime).strftime("%Y-%m-%dT%H:%M:%S")
                c.fm["updated"] = self.stamp()
                c.add_history(self.now(), "HQ", f"registered from Obsidian in {c.fm['status']}")

            new = self.update(card, register)
            report.add(f"registered {new.path.name} as #{new.id}")

    def _check_duplicates(self, cards: list[Card], report: SyncReport) -> None:
        for key in ("id", "uid"):
            groups: dict = {}
            for c in cards:
                v = c.fm.get(key)
                if v not in (None, ""):
                    groups.setdefault(v, []).append(c.path.name)
            for v, names in groups.items():
                if len(names) > 1:
                    report.add(f"possible Sync duplicate: {key} {v} is in {', '.join(names)}")
        for c in cards:
            if "conflict" in c.path.name.lower():
                report.add(f"possible Sync conflict copy: {c.path.name}")

    def _reconcile_status(self, card: Card, report: SyncReport) -> None:
        old, new = card.get("hq_status"), card.status
        if old not in STATUSES:  # hand-made card with an id: trust a valid status once
            fixed = new if new in STATUSES else "inbox"
            self.update(card, lambda c: (c.fm.__setitem__("hq_status", fixed),
                                         c.fm.__setitem__("status", fixed)))
            return
        if new == old:
            return
        if new in STATUSES and manual_move_allowed(card.kind, old, new):
            def accept(c: Card) -> None:
                c.fm["hq_status"] = new
                c.fm["needs"] = None if new != "needs_you" else c.fm.get("needs")
                if new != "ready":  # withdrawn in Obsidian: back in Ready later, it waits for a new hq run
                    clear_queue_fields(c)
                c.fm["updated"] = self.stamp()
                c.add_history(self.now(), "Owner (Obsidian)", f"{old} → {new}")
            self.update(card, accept)
            report.add(f"#{card.id} moved {old} → {new} in Obsidian")
            if new == "ready" and card.kind == "human":
                mine = self.my_ready(self.load_all())
                if len(mine) > FOCUS_LIMIT:
                    report.add(f"focus: {len(mine)} of your cards are in Ready (limit {FOCUS_LIMIT})")
        else:
            def revert(c: Card) -> None:
                c.fm["status"] = old
                c.fm["updated"] = self.stamp()
                c.add_history(self.now(), "HQ", f"reverted manual move {old} → {new} (not allowed from Obsidian)")
            self.update(card, revert)
            report.add(f"#{card.id}: moving {old} → {new} isn't allowed from Obsidian; moved it back")

    def _recheck_blocked(self, cards: list[Card], report: SyncReport) -> None:
        by_id = {c.id: c for c in cards if c.id}
        for card in cards:
            if card.status == "ready" and self.open_blockers(card, by_id):
                blockers = self.open_blockers(card, by_id)
                self.update(card, lambda c: self.set_status(
                    c, "blocked", note="waiting on " + ", ".join(f"#{b}" for b in blockers)))
                report.add(f"#{card.id} is blocked by {', '.join(f'#{b}' for b in blockers)}")
            elif (card.status == "blocked" and card.get("blocked_by")
                  and not self.open_blockers(card, by_id)):
                # Only dependency blocks clear themselves; a block a run reported stays.
                self.update(card, lambda c: self.set_status(c, "ready", note="blockers done"))
                report.add(f"#{card.id} unblocked → ready")
