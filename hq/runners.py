"""Runners turn a run request into a RunResult. ClaudeCliRunner uses `claude -p` on the
subscription; FakeRunner returns canned results so tests never spend usage.

Reviewers (M3, CEO-R12) turn a ReviewRequest into the reviewer's raw final message:
CodexReviewer runs `codex exec -s read-only` (the other vendor reviews Claude's work and can't
edit it); FakeReviewer returns canned text. hq/review.py builds the request and judges the output."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

CONTRACT = Path(__file__).with_name("contract.md")

RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["done", "blocked", "needs_decision"]},
        "summary": {"type": "string"},
        "files_changed": {"type": "array", "items": {"type": "string"}},
        "tests_run": {"type": "array", "items": {"type": "string"}},
        "questions": {"type": "array", "items": {"type": "string"}},
        "next_steps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "summary"],
}

# The agent edits files and runs sandboxed commands; it never commits, pushes or reads secrets.
DEFAULT_ALLOWED = ("Read", "Grep", "Glob", "Edit", "Write", "MultiEdit", "TodoWrite")
DEFAULT_DISALLOWED = (
    "Bash(git commit *)", "Bash(git push *)", "Bash(git reset *)", "Bash(git rebase *)",
    "Bash(git checkout *)", "Bash(git switch *)", "Bash(git branch *)", "Bash(git tag *)",
    "Bash(git remote *)", "Read(./.env*)", "Read(**/.env*)", "Read(./.secrets/**)",
    "Read(./secrets/**)", "Read(**/*.pem)", "Read(**/*.p8)", "Read(**/*.key)",
    "Edit(./.github/**)", "Write(./.github/**)", "WebFetch", "WebSearch",
)


# Planning runs read only: no edits, no shell (on top of --permission-mode plan).
PLAN_ALLOWED = ("Read", "Grep", "Glob", "TodoWrite")
PLAN_DISALLOWED = DEFAULT_DISALLOWED + ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")


@dataclass
class RunRequest:
    card_id: int
    prompt: str
    worktree: Path
    model: str | None = None
    effort: str | None = None
    plan_mode: bool = False
    allowed_tools: tuple[str, ...] = DEFAULT_ALLOWED
    disallowed_tools: tuple[str, ...] = DEFAULT_DISALLOWED
    settings: dict = field(default_factory=dict)
    timeout_s: float = 1800
    env: dict = field(default_factory=dict)
    resume_session: str | None = None
    setting_sources: str | None = None  # e.g. "user": skip the project's own settings and hooks
    read_dirs: tuple[Path, ...] = ()  # folders outside the worktree the run may read, never change


@dataclass
class RunResult:
    status: str  # done | blocked | needs_decision | error | timeout
    summary: str = ""
    files_changed: list = field(default_factory=list)
    tests_run: list = field(default_factory=list)
    questions: list = field(default_factory=list)
    next_steps: list = field(default_factory=list)
    session_id: str | None = None
    cost_usd: float = 0.0
    tokens_total: int = 0
    tokens: dict = field(default_factory=dict)
    models: list = field(default_factory=list)
    turns: int = 0
    duration_ms: int = 0
    denials: list = field(default_factory=list)
    reason: str = ""  # one line for failures (D14)
    exit_code: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class Runner:
    name = "base"

    def start(self, req: RunRequest, log_path: Path) -> RunResult:  # pragma: no cover
        raise NotImplementedError


class FakeRunner(Runner):
    """Canned results for tests: pass a RunResult, or a function that may also edit
    files in the worktree to simulate the agent's changes."""

    name = "fake"

    def __init__(self, result: RunResult | Callable[[RunRequest], RunResult]):
        self.result = result
        self.requests: list[RunRequest] = []

    def start(self, req: RunRequest, log_path: Path) -> RunResult:
        self.requests.append(req)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(f"fake run for #{req.card_id}\n")
        return self.result(req) if callable(self.result) else self.result


def _usage_totals(data: dict) -> tuple[int, dict]:
    u = data.get("usage") or {}
    parts = {
        "input": int(u.get("input_tokens") or 0),
        "output": int(u.get("output_tokens") or 0),
        "cache_read": int(u.get("cache_read_input_tokens") or 0),
        "cache_write": int(u.get("cache_creation_input_tokens") or 0),
    }
    return sum(parts.values()), parts


def parse_claude_output(stdout: str, exit_code: int) -> RunResult:
    """Map `claude -p --output-format json` output to a RunResult (D14 failure rules)."""
    try:
        data = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else None
    except (json.JSONDecodeError, IndexError):
        data = None
    if not isinstance(data, dict):
        tail = stdout.strip().splitlines()[-1:] or [""]
        return RunResult("error", reason=f"no JSON result (exit {exit_code}): {tail[0][:200]}", exit_code=exit_code)
    total, parts = _usage_totals(data)
    base = dict(
        session_id=data.get("session_id"),
        cost_usd=float(data.get("total_cost_usd") or 0.0),
        tokens_total=total,
        tokens=parts,
        models=sorted((data.get("modelUsage") or {}).keys()),
        turns=int(data.get("num_turns") or 0),
        duration_ms=int(data.get("duration_ms") or 0),
        denials=[d.get("tool_name", str(d)) if isinstance(d, dict) else str(d)
                 for d in data.get("permission_denials") or []],
        exit_code=exit_code,
    )
    out = data.get("structured_output")
    if data.get("is_error") or data.get("subtype") != "success":
        msg = data.get("result") or data.get("subtype") or "error"
        return RunResult("error", reason=f"{data.get('subtype')}: {str(msg)[:200]}", **base)
    if not isinstance(out, dict) or out.get("status") not in ("done", "blocked", "needs_decision"):
        return RunResult("error", reason="run finished without a valid structured result", **base)
    return RunResult(
        status=out["status"], summary=str(out.get("summary", "")),
        files_changed=list(out.get("files_changed") or []), tests_run=list(out.get("tests_run") or []),
        questions=list(out.get("questions") or []), next_steps=list(out.get("next_steps") or []),
        **base,
    )


class ClaudeCliRunner(Runner):
    name = "claude"

    def __init__(self, binary: str = "claude", keep_awake: bool = True):
        self.binary = binary
        self.keep_awake = keep_awake

    def build_command(self, req: RunRequest) -> list[str]:
        cmd = [self.binary, "-p", req.prompt,
               "--output-format", "json",
               "--json-schema", json.dumps(RESULT_SCHEMA),
               "--permission-mode", "plan" if req.plan_mode else "acceptEdits",
               "--permission-prompts", "none",
               "--strict-mcp-config",  # no MCP servers in runs (D20)
               "--append-system-prompt", CONTRACT.read_text(encoding="utf-8"),
               "--settings", json.dumps(req.settings)]
        denied = req.disallowed_tools
        for d in req.read_dirs:  # --add-dir also grants writes; the deny rules (// = absolute path) take them back
            cmd += ["--add-dir", str(d)]
            denied += (f"Edit(/{d}/**)", f"Write(/{d}/**)")
        if req.allowed_tools:
            cmd += ["--allowedTools", *req.allowed_tools]
        if denied:
            cmd += ["--disallowedTools", *denied]
        if req.model:
            cmd += ["--model", req.model]
        if req.effort:
            cmd += ["--effort", req.effort]
        if req.resume_session:
            cmd += ["--resume", req.resume_session]
        if req.setting_sources:
            cmd += ["--setting-sources", req.setting_sources]
        if self.keep_awake:
            cmd = ["caffeinate", "-i", *cmd]  # keep the Mac awake for the run (D19)
        return cmd

    def start(self, req: RunRequest, log_path: Path) -> RunResult:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, **req.env, "HQ_RUN": "1"}
        out_path = log_path.with_name(f"{log_path.stem}.claude.json")  # raw output; <attempt>.json is HQ's record
        with open(out_path, "w") as out, open(log_path, "w") as err:
            proc = subprocess.Popen(self.build_command(req), cwd=req.worktree, env=env,
                                    stdout=out, stderr=err, stdin=subprocess.DEVNULL)
            # time.monotonic stops while the Mac sleeps, so the timeout counts awake time (D19)
            deadline = time.monotonic() + req.timeout_s
            while proc.poll() is None:
                if time.monotonic() > deadline:
                    proc.send_signal(signal.SIGTERM)
                    try:
                        proc.wait(15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    return RunResult("timeout", reason=f"timed out after {req.timeout_s / 60:.0f} min",
                                     exit_code=proc.returncode)
                time.sleep(1)
        return parse_claude_output(out_path.read_text(encoding="utf-8", errors="replace"), proc.returncode)


# --------------------------------------------------------------------------- reviewers (T21)

@dataclass
class ReviewRequest:
    card_id: int
    prompt: str  # goes to the reviewer on stdin, never as an argument (size, and `ps` shows arguments)
    worktree: Path
    schema: dict
    base_sha: str
    head_sha: str
    model: str | None = None
    timeout_s: float = 900


@dataclass
class ReviewOutput:
    text: str | None  # the reviewer's final message; None when it produced none
    exit_code: int | None = None
    reason: str = ""  # one line when the reviewer could not run
    tokens_total: int = 0


class FakeReviewer:
    """Canned reviewer output for tests: a string, a ReviewOutput, or a function of the request."""

    name = "fake"

    def __init__(self, output: str | ReviewOutput | Callable[[ReviewRequest], str | ReviewOutput]):
        self.output = output
        self.requests: list[ReviewRequest] = []

    def review(self, req: ReviewRequest, log_path: Path) -> ReviewOutput:
        self.requests.append(req)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(f"fake review for #{req.card_id} at {req.head_sha}\n")
        out = self.output(req) if callable(self.output) else self.output
        return out if isinstance(out, ReviewOutput) else ReviewOutput(out, exit_code=0)


def _codex_tokens(jsonl: str) -> int:
    """Tokens from the last usage event in `codex exec --json` output; 0 if there is none
    (the count is for the per-attempt record, D33, and never decides anything)."""
    total = 0
    for line in jsonl.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        usage = event.get("usage") if isinstance(event, dict) else None
        if isinstance(usage, dict):
            # cached input is part of input_tokens in OpenAI's accounting, so it is not added again
            total = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
    return total


class CodexReviewer:
    """`codex exec` in a read-only sandbox, in the tested worktree: it can read files and run
    read-only commands for context, but not edit, and its commands get no network (D28)."""

    name = "codex"

    def __init__(self, binary: str = "codex"):
        self.binary = binary

    def build_command(self, req: ReviewRequest, schema_path: Path, last_path: Path) -> list[str]:
        cmd = [self.binary, "exec",
               "--sandbox", "read-only",
               "--cd", str(req.worktree),
               "--ephemeral",  # no saved session: nothing to resume, nothing left behind
               "--color", "never",
               "--json",  # events on stdout, for the log and the token count
               "--output-schema", str(schema_path),
               "--output-last-message", str(last_path)]
        if req.model:
            cmd += ["--model", req.model]
        return cmd + ["-"]  # the prompt comes on stdin

    def review(self, req: ReviewRequest, log_path: Path) -> ReviewOutput:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        schema_path = log_path.with_suffix(".schema.json")
        last_path = log_path.with_suffix(".last.txt")
        schema_path.write_text(json.dumps(req.schema))
        last_path.unlink(missing_ok=True)
        try:
            p = subprocess.run(self.build_command(req, schema_path, last_path), input=req.prompt,
                               capture_output=True, text=True, timeout=req.timeout_s, cwd=req.worktree)
        except FileNotFoundError:
            return ReviewOutput(None, reason=f"{self.binary} is not installed")
        except subprocess.TimeoutExpired:
            return ReviewOutput(None, reason=f"the reviewer timed out after {req.timeout_s / 60:.0f} min")
        except OSError as e:
            return ReviewOutput(None, reason=f"the reviewer could not start: {e}")
        log_path.write_text(p.stdout + ("\n--- stderr ---\n" + p.stderr if p.stderr else ""))
        text = last_path.read_text(encoding="utf-8", errors="replace") if last_path.exists() else None
        reason = ""
        if p.returncode != 0:
            tail = ((p.stderr or p.stdout).strip().splitlines() or ["no output"])[-1]
            reason = f"codex exited {p.returncode}: {tail[:200]}"
        return ReviewOutput(text, exit_code=p.returncode, reason=reason, tokens_total=_codex_tokens(p.stdout))
