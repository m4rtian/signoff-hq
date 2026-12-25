"""Rules for the lessons an employee reads (employees propose, the owner approves):

- ratings stay on the card: new lines never carry them, and `without_ratings` hides the ones in
  older lines when a brief is printed (old lines are only edited with the owner's OK);
- the same miss twice means a proposed skill change, not a third lesson;
- a lessons file is reviewed and condensed at REVIEW_AT entries.

A miss is named by its own ` · miss: <name> · ` part (hq accept/reject --miss, or typed into a line), or by
the reason tag of a rejected card. A later ` · settled: <name>` part closes it: the skill was changed, or
the owner decided not to. HQ only says what is due; it never edits a skill or an old lesson.
Only the standard library is used (scripts/project-brief.py imports this)."""

from __future__ import annotations

import re
from pathlib import Path

REVIEW_AT = 20  # a guess to revisit, not a number from a source
MISS_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
ENTRY = re.compile(r"^- (\d{4}-\d{2}-\d{2})\b")
FOLLOWUP = re.compile(r"^\s+- (\d{4}-\d{2}-\d{2})?")
MARK = re.compile(r"^(miss|settled|reason): ([a-z0-9][a-z0-9-]*)$", re.I)
VAGUE = ("other",)  # a reason tag that doesn't name a miss
RATINGS = re.compile(r" · (?:saved|useful): not rated(?= · |$)| · saved \d+ min(?= · |$)| · useful \d/5(?= · |$)", re.M)
RATING_IN_TEXT = re.compile(r"\baccepted \d+ min / useful \d(?:/5)?")


def without_ratings(text: str) -> str:
    return RATING_IN_TEXT.sub("accepted", RATINGS.sub("", text))


def _read(path: Path) -> tuple[int, list[tuple[str, str, str]]]:
    """(entries, [(date, miss|settled, name)]) of one lessons file."""
    entries, marks, day = 0, [], ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = ENTRY.match(line)
        if m:
            entries, day = entries + 1, m.group(1)
        else:
            m = FOLLOWUP.match(line)
            if not m or not day:
                continue
        when = m.group(1) or day
        for part in line.split(" · "):
            found = MARK.match(part.strip())
            if found:
                kind, name = found.group(1).lower(), found.group(2).lower()
                if kind != "reason" or name not in VAGUE:
                    marks.append((when, "settled" if kind == "settled" else "miss", name))
    return entries, marks


def due(employees_dir: Path, employee: str | None = None) -> list[str]:
    """What the lessons call for, one line each: a skill change to propose, a file to review."""
    out = []
    for folder in sorted(Path(employees_dir).glob(f"{employee or '*'}/lessons")):
        name, marks = folder.parent.name, []
        for f in sorted(folder.glob("*.md")):
            try:
                entries, found = _read(f)
            except OSError as e:
                out.append(f"{name}: could not read its {f.stem} lessons ({e.strerror})")
                continue
            marks += found
            if entries >= REVIEW_AT:
                out.append(f"{name}: {entries} lessons for {f.stem}, time to review and condense them "
                           f"(at {REVIEW_AT}; the owner approves the edits)")
        still_open: dict[str, list[str]] = {}
        for when, kind, miss in sorted(marks, key=lambda m: m[0]):  # stable: same day keeps file order
            if kind == "settled":
                still_open.pop(miss, None)
            else:
                still_open.setdefault(miss, []).append(when)
        for miss, days in still_open.items():
            if len(days) > 1:
                out.append(f"{name}: same miss {len(days)} times ({miss}: {', '.join(days)}). Propose a skill change "
                           "instead of another lesson")
    return out
