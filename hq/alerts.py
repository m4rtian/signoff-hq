"""Alerts: Mac banners and Slack #hq, with quiet hours and leave mode (design: Workflow 5, D7).

- Quiet hours (`[hq] quiet_hours = "21:00-08:00"` in projects.toml) and leave mode
  (`hq mode leave`) hold every alert. Held alerts go into the daily note and `hq today`;
  nothing is lost and nothing pings.
- Slack carries the card id, project and outcome only: no titles, summaries or paths,
  so nothing private or secret can leak into a channel. The text is also secret-scanned.
- Slack goes through ~/.claude/scripts/slack-notify.sh hq, which reads the webhook from
  ~/.config/hq/slack-webhook and skips quietly if there is none.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, time as dtime
from pathlib import Path

from hq import gates

MODES = ("normal", "leave")
NOTIFY_MAC = Path("~/.claude/scripts/notify-mac.sh")
SLACK_NOTIFY = Path("~/.claude/scripts/slack-notify.sh")
SLACK_CHANNEL = "hq"


# --------------------------------------------------------------------------- settings

def settings_path(state: Path) -> Path:
    return state / "settings.json"


def load_settings(state: Path) -> dict:
    try:
        return json.loads(settings_path(state).read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_settings(state: Path, settings: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    tmp = settings_path(state).with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=1))
    os.replace(tmp, settings_path(state))


def mode(state: Path) -> str:
    return load_settings(state).get("mode", "normal")


def set_mode(state: Path, new: str) -> None:
    if new not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    s = load_settings(state)
    s["mode"] = new
    save_settings(state, s)


def parse_window(text: str | None) -> tuple[dtime, dtime] | None:
    """'21:00-08:00' -> (21:00, 08:00). None or '' means no quiet hours."""
    if not text:
        return None
    try:
        start, end = (datetime.strptime(p.strip(), "%H:%M").time() for p in text.split("-"))
    except ValueError as e:
        raise ValueError(f"quiet_hours must look like 21:00-08:00, got {text!r}") from e
    return start, end


def in_window(now: datetime, window: tuple[dtime, dtime] | None) -> bool:
    if not window:
        return False
    start, end = window
    t = now.time()
    return start <= t < end if start <= end else (t >= start or t < end)  # wraps midnight


def holding(state: Path, quiet_hours: str | None, now: datetime) -> str | None:
    """Why alerts are held right now ('leave mode' / 'quiet hours'), or None."""
    if mode(state) == "leave":
        return "leave mode"
    if in_window(now, parse_window(quiet_hours)):
        return "quiet hours"
    return None


# --------------------------------------------------------------------------- held alerts

def held_path(state: Path) -> Path:
    return state / "held-alerts.jsonl"


def hold(state: Path, item: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    with open(held_path(state), "a") as fh:
        fh.write(json.dumps(item) + "\n")


def held(state: Path) -> list[dict]:
    try:
        lines = held_path(state).read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def clear_held(state: Path) -> int:
    items = held(state)
    held_path(state).unlink(missing_ok=True)
    return len(items)


def held_lines(state: Path) -> list[str]:
    return [f"{i.get('at', '')[11:16]} #{i.get('card')} {i.get('outcome')} ({i.get('project')})"
            for i in held(state)]


# --------------------------------------------------------------------------- sending

def slack_text(card_id: int, project: str, outcome: str) -> str:
    return f"HQ #{card_id} · {project} · {outcome}"


def send_slack(text: str) -> str:
    """Post via slack-notify.sh. Returns a short status; never raises."""
    if os.environ.get("HQ_NOTIFY", "1") == "0":
        return "off"
    if gates.scan_text(text):
        return "refused: looks like a secret"
    script = SLACK_NOTIFY.expanduser()
    if not script.exists():
        return "no slack-notify.sh"
    try:
        p = subprocess.run([str(script), SLACK_CHANNEL, text], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"failed: {type(e).__name__}"
    return (p.stdout + p.stderr).strip()[:120] or f"exit {p.returncode}"


def send_banner(project: str, message: str) -> None:
    if os.environ.get("HQ_NOTIFY", "1") == "0":
        return
    script = NOTIFY_MAC.expanduser()
    if not script.exists():
        return
    payload = json.dumps({"cwd": f"/{project}", "message": message[:180]})
    try:
        subprocess.run([str(script)], input=payload, text=True, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def alert(state: Path, quiet_hours: str | None, now: datetime, card_id: int, project: str,
          title: str, outcome: str) -> str:
    """Banner (with the title, local only) + Slack (id, project, outcome), or hold both."""
    why = holding(state, quiet_hours, now)
    if why:
        hold(state, {"at": now.isoformat(timespec="minutes"), "card": card_id, "project": project,
                     "outcome": outcome, "held_for": why})
        return f"held ({why})"
    send_banner(project, f"HQ #{card_id} {outcome}: {title}")
    return send_slack(slack_text(card_id, project, outcome))


DAILY_ROWS = (  # (summary key, emoji, label): one Slack line each
    ("needs_you", "🙋", "Needs you"),
    ("running", "\u2699\ufe0f", "Running"),
    ("blocked", "⛔", "Blocked"),
    ("done", "✅", "Done"),
    ("inbox", "📥", "Inbox"),
)
HELD_LIMIT = 15


def daily_summary(s: dict, held_items: list[str], usage_line: str, today=None) -> str:
    """Multi-line Slack mrkdwn: counts, usage, and held alerts as id/project/outcome lines.

    Safe for a channel: no titles, summaries or paths, only counts and card ids.
    """
    title = "*HQ daily*" + (f" · {today:%a %Y-%m-%d}" if today else "")
    lines = [title, ""]
    lines += [f"{emoji} *{label}:* {len(s[key])}" for key, emoji, label in DAILY_ROWS]
    usage_parts = []
    if usage_line and not usage_line.startswith("no reading"):
        usage_parts.append(usage_line)
    if s.get("cost_today"):
        usage_parts.append(f"HQ runs ${s['cost_today']:.2f} est.")
    lines.append(f"📊 *Usage:* {' · '.join(usage_parts) or 'no reading yet'}")
    if held_items:
        lines += ["", "*Held overnight*"]
        lines += [f"• {i}" for i in held_items[:HELD_LIMIT]]
        if len(held_items) > HELD_LIMIT:
            lines.append(f"• …and {len(held_items) - HELD_LIMIT} more (hq today)")
    return "\n".join(lines)
