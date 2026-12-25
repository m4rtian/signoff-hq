"""Plan usage from the status-line sensor (~/.claude/usage/limits.json, written by
~/.claude/statusline.sh). The sensor only updates while an interactive session is
open, so every reading carries its age, and a run's share of the 5-hour window is
shown only when both readings were fresh (D25)."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

FRESH_S = 5 * 60


def limits_path() -> Path:
    return Path(os.environ.get("HQ_LIMITS", "~/.claude/usage/limits.json")).expanduser()


@dataclass
class Reading:
    updated: float
    five_hour: float | None
    five_hour_reset: float | None
    seven_day: float | None
    seven_day_reset: float | None

    def age_s(self, now: float | None = None) -> float:
        return (now or time.time()) - self.updated

    def fresh(self, now: float | None = None) -> bool:
        return self.age_s(now) <= FRESH_S


def read() -> Reading | None:
    try:
        d = json.loads(limits_path().read_text())
    except (OSError, json.JSONDecodeError):
        return None
    fh, sd = d.get("five_hour") or {}, d.get("seven_day") or {}
    return Reading(float(d.get("updated") or 0), fh.get("pct"), fh.get("resets_at"),
                   sd.get("pct"), sd.get("resets_at"))


def share_of_window(before: Reading | None, after: Reading | None,
                    started: float, finished: float) -> float | None:
    """Estimated % of the 5-hour window a run used, or None when it can't be trusted:
    a reading older than 5 minutes at the run's start or end, a missing value, or the
    window resetting during the run (D25)."""
    if not before or not after:
        return None
    if started - before.updated > FRESH_S or finished - after.updated > FRESH_S:
        return None
    if before.five_hour is None or after.five_hour is None:
        return None
    if before.five_hour_reset != after.five_hour_reset:
        return None
    return max(0.0, float(after.five_hour) - float(before.five_hour))


def describe(r: Reading | None, now: float | None = None) -> str:
    if not r:
        return "no reading yet (the status line writes one while a Claude session is open)"
    now = now or time.time()
    parts = []
    if r.five_hour is not None:
        reset = f", resets {datetime.fromtimestamp(r.five_hour_reset):%H:%M}" if r.five_hour_reset else ""
        parts.append(f"5h {r.five_hour:.0f}%{reset}")
    if r.seven_day is not None:
        reset = f", resets {datetime.fromtimestamp(r.seven_day_reset):%a}" if r.seven_day_reset else ""
        parts.append(f"7d {r.seven_day:.0f}%{reset}")
    age = r.age_s(now)
    when = "just now" if age < 90 else f"{age / 60:.0f} min ago" if age < 5400 else f"{age / 3600:.0f} h ago"
    return " · ".join(parts) + f" (read {when})"
