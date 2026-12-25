"""`hq doctor`: check the tools, logins, config and disk HQ depends on. Results are
saved so the daily note can show the latest flags without re-running slow checks."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

MIN_FREE_GB = 20
WORKTREES = Path("~/dev/.hq-worktrees").expanduser()


@dataclass
class Check:
    level: str  # ok | warn | fail
    name: str
    detail: str


CLAUDE_MIN = (2, 1, 314)


def _run(cmd: list[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, "not installed"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f}s"


def claude_too_old(version: str) -> bool:
    """Older versions ignore the settings that keep a run in its folder (workspace.sandbox_settings)."""
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    return not m or tuple(map(int, m.groups())) < CLAUDE_MIN


def check_tools() -> list[Check]:
    out = []
    for name, cmd, required in (
        ("git", ["git", "--version"], True),
        ("claude", ["claude", "--version"], True),
        ("codex", ["codex", "--version"], False),
        ("gh", ["gh", "--version"], False),
    ):
        code, text = _run(cmd)
        first = text.splitlines()[0] if text else ""
        if code == 0 and name == "claude" and claude_too_old(first):
            out.append(Check("fail", name, f"{first}: runs need {'.'.join(map(str, CLAUDE_MIN))} or later to stay in their folder"))
        elif code == 0:
            out.append(Check("ok", name, first))
        else:
            out.append(Check("fail" if required else "warn", name, first or f"exit {code}"))
    py = sys.version_info
    out.append(Check("ok" if py >= (3, 11) else "fail", "python", f"{py.major}.{py.minor}.{py.micro}"))
    return out


def check_logins() -> list[Check]:
    out = []
    code, text = _run(["gh", "auth", "status"], timeout=15)
    if code == 127:
        out.append(Check("warn", "gh login", "gh not installed (needed for hq pr in M3)"))
    else:
        out.append(Check("ok" if code == 0 else "warn", "gh login",
                         "logged in" if code == 0 else "not logged in: run `gh auth login`"))
    code, text = _run(["codex", "login", "status"], timeout=15)
    if code != 127:
        out.append(Check("ok" if code == 0 else "warn", "codex login",
                         (text.splitlines() or ["?"])[0] if code == 0 else "not logged in: run `codex login`"))
    return out


def check_config(projects_path: Path, roster: Path, home: Path) -> list[Check]:
    out = []
    try:
        with open(projects_path, "rb") as fh:
            projects = tomllib.load(fh).get("projects", {})
        out.append(Check("ok", "projects.toml", f"{len(projects)} projects"))
        for name, p in projects.items():
            repo = p.get("repo")
            if repo and not Path(repo).expanduser().is_dir():
                out.append(Check("warn", f"project {name}", f"repo {repo} not found"))
            if p.get("agent_tasks") and not repo:
                out.append(Check("fail", f"project {name}", "takes agent tasks but has no repo"))
            elif p.get("consult_tasks") and not repo:
                out.append(Check("fail", f"project {name}", "takes consult tasks but has no repo"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        out.append(Check("fail", "projects.toml", str(e)))
    out.append(Check("ok" if roster.exists() else "warn", "roster.yaml",
                     "found" if roster.exists() else f"missing at {roster}"))
    out.append(Check("ok" if (home / "tasks").is_dir() else "fail", "vault",
                     str(home) if (home / "tasks").is_dir() else f"{home}/tasks missing"))
    return out


def check_disk(active_ids: set[int], worktrees: Path = WORKTREES) -> list[Check]:
    out = []
    free_gb = shutil.disk_usage(Path.home()).free / 1e9
    out.append(Check("ok" if free_gb >= MIN_FREE_GB else "warn", "disk",
                     f"{free_gb:.0f} GB free" + ("" if free_gb >= MIN_FREE_GB else f" (under {MIN_FREE_GB} GB)")))
    leftovers = []
    if worktrees.is_dir():
        for d in sorted(p for p in worktrees.iterdir() if not p.name.startswith(".")):
            tail = d.name.rsplit("-", 1)[-1]
            if d.is_dir() and not (tail.isdigit() and int(tail) in active_ids):
                leftovers.append(d.name)
    out.append(Check("warn" if leftovers else "ok", "worktrees",
                     f"leftover: {', '.join(leftovers)}" if leftovers else "none left over"))
    return out


def run_all(projects_path: Path, roster: Path, home: Path, active_ids: set[int],
            include_logins: bool = True) -> list[Check]:
    checks = check_tools() + check_config(projects_path, roster, home) + check_disk(active_ids)
    if include_logins:
        checks += check_logins()
    return checks


def save(checks: list[Check], state: Path) -> None:
    state.mkdir(parents=True, exist_ok=True)
    data = {"when": datetime.now().strftime("%Y-%m-%dT%H:%M"), "checks": [asdict(c) for c in checks]}
    (state / "doctor.json").write_text(json.dumps(data, indent=1))


def load(state: Path) -> dict | None:
    try:
        return json.loads((state / "doctor.json").read_text())
    except (OSError, json.JSONDecodeError):
        return None
