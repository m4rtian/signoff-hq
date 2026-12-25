#!/usr/bin/env python3
"""Canary check: break a change on purpose and see whether the tests notice.

A suite that stays green when the code is wrong proves nothing about the change. For the Python lines
changed between --base and --head, this makes one small break at a time (a flipped condition, a swapped
comparison, and/or, True/False) in a throwaway clone, runs the tests, and lists every break they missed.

    scripts/canary.py --base main --head hq/27
    scripts/canary.py --base main --tests ".venv/bin/python -m pytest -q tests/test_consult.py"   # faster

Broken code runs under HQ's test sandbox (no outside network, writes only in the clone and temp folders).
The repository itself is only read. Exit 0: every break was caught. 1: some were missed. 2: could not run.
A missed break is a question, not always a bug: the break may not change what the code does."""

from __future__ import annotations

import argparse
import ast
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from hq import gates  # noqa: E402

SWAP = {ast.Eq: "!=", ast.NotEq: "==", ast.Lt: ">=", ast.GtE: "<", ast.Gt: "<=", ast.LtE: ">",
        ast.In: "not in", ast.NotIn: "in", ast.Is: "is not", ast.IsNot: "is"}


@dataclass(frozen=True)
class Break:
    path: str
    line: int
    start: int   # byte offsets in the file
    end: int
    new: str
    what: str


def git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if p.returncode:
        raise CannotRun(f"git {args[0]} failed: {p.stderr.strip()[:300]}")
    return p.stdout


class CannotRun(Exception):
    """The check could not run (exit 2)."""


def changed_lines(repo: Path, base: str, head: str) -> dict[str, set[int]]:
    """Added or edited lines per Python file, without the tests themselves."""
    out: dict[str, set[int]] = {}
    path = None
    for line in git(repo, "-c", "core.quotePath=false", "diff", "-U0", "--no-ext-diff", "--no-color",
                    "--diff-filter=AMR", f"{base}...{head}", "--", "*.py").splitlines():
        if line.startswith("+++ "):
            path = line[6:]
        elif m := re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line):
            if path and not re.search(r"(^|/)(tests?/|test_|conftest)", path):
                n = int(m[1])
                out.setdefault(path, set()).update(range(n, n + int(m[2] or 1)))
    return out


def breaks(path: str, source: bytes, lines: set[int]) -> list[Break]:
    starts = [0]
    for raw in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(raw))

    def at(line: int, col: int) -> int:  # ast columns are UTF-8 byte offsets
        return starts[line - 1] + col

    found: list[Break] = []

    def add(node, start: int, end: int, new: str, what: str):
        found.append(Break(path, node.lineno, start, end, new, what))

    for node in ast.walk(ast.parse(source)):
        if getattr(node, "lineno", None) not in lines:
            continue
        if isinstance(node, (ast.If, ast.While, ast.IfExp)):
            a, b = at(node.test.lineno, node.test.col_offset), at(node.test.end_lineno, node.test.end_col_offset)
            add(node.test, a, b, f"(not ({source[a:b].decode()}))", "condition flipped")
        elif isinstance(node, ast.Compare) and len(node.ops) == 1:
            a = at(node.left.end_lineno, node.left.end_col_offset)
            b = at(node.comparators[0].lineno, node.comparators[0].col_offset)
            gap = source[a:b].decode()
            m = re.fullmatch(r"(\s*)(==|!=|<=|>=|<|>|not\s+in|in|is\s+not|is)(\s*)", gap)
            if m:  # brackets or comments between the operands: leave it alone
                new = SWAP[type(node.ops[0])]
                add(node, a, b, f"{m[1] or ' '}{new}{m[3] or ' '}", f"{m[2]} became {new}")
        elif isinstance(node, ast.BoolOp):
            a = at(node.values[0].end_lineno, node.values[0].end_col_offset)
            b = at(node.values[1].lineno, node.values[1].col_offset)
            old, new = ("and", "or") if isinstance(node.op, ast.And) else ("or", "and")
            gap = source[a:b].decode()
            if len(node.values) == 2 and gap.split() == [old]:
                add(node, a, b, gap.replace(old, new), f"{old} became {new}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            a, b = at(node.lineno, node.col_offset), at(node.end_lineno, node.end_col_offset)
            add(node, a, b, str(not node.value), f"{node.value} became {not node.value}")
    return sorted(set(found), key=lambda b: (b.path, b.start, b.end))


def spread(items: list, n: int) -> list:
    """At most n items, evenly spaced, so a long change is sampled from start to end."""
    if len(items) <= n:
        return items
    return [items[i * len(items) // n] for i in range(n)]


def apply(source: bytes, b: Break) -> bytes:
    return source[:b.start] + b.new.encode() + source[b.end:]


def replace_file(root: Path, rel: str, data: bytes) -> None:
    """Write root/rel as a new file, never through a link: the tests just ran in there and could have
    left one that points at a file of yours. Each folder is opened from the one above it, so a swap
    halfway changes nothing."""
    *folders, name = Path(rel).parts
    here = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for folder in folders:
            below = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=here)
            os.close(here)
            here = below
        mode = 0o644
        try:
            mode = stat.S_IMODE(os.stat(name, dir_fd=here, follow_symlinks=False).st_mode)
            os.unlink(name, dir_fd=here)  # the name only: a hard link's other file keeps its text
        except FileNotFoundError:
            pass
        with os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode,
                               dir_fd=here), "wb") as f:
            f.write(data)
    except OSError as e:
        raise CannotRun(f"the tests replaced {rel} or its folder in the copy: {e.strerror}")
    finally:
        os.close(here)


def check(repo: Path, base: str, head: str, command: str, limit: int, timeout: float, say=print,
          reads: list[str] = ()) -> int:
    changed = changed_lines(repo, base, head)
    with tempfile.TemporaryDirectory(prefix="canary-") as tmp:
        clone = Path(tmp).resolve() / "repo"
        sha = git(repo, "rev-parse", "--verify", f"{head}^{{commit}}").strip()
        git(repo, "clone", "-q", "--no-hardlinks", str(repo), str(clone))
        git(clone, "checkout", "-q", "--detach", sha)
        git(clone, "remote", "remove", "origin")  # broken code has nowhere to push
        # read before any test runs, and never again from the copy
        sources = {p: (clone / p).read_bytes() for p in changed}
        everything = [b for p, lines in sorted(changed.items()) for b in breaks(p, sources[p], lines)]
        picked = spread(everything, limit)
        if not picked:
            say("No changed Python line has anything to break (conditions, comparisons, and/or, True/False).")
            return 0

        def run(limit_s: float) -> tuple[int, str]:
            return gates.run_sandboxed(command, clone, {"test_env": {"PYTHONDONTWRITEBYTECODE": "1"},
                                                        "read_paths": [sys.prefix, sys.base_prefix, *reads]}, limit_s)

        began = time.monotonic()
        code, out = run(timeout)
        # a break can make the code loop forever: allow a few times the normal run, not the full timeout
        patience = min(timeout, max(30.0, 4 * (time.monotonic() - began)))
        if code:
            raise CannotRun("the tests fail before anything is broken:\n" + "\n".join(out.strip().splitlines()[-8:]))
        say(f"Tests pass on {sha[:9]}. Trying {len(picked)} of {len(everything)} possible breaks.")
        missed = 0
        for b in picked:
            source = sources[b.path]
            replace_file(clone, b.path, apply(source, b))
            try:
                code, _ = run(patience)
            finally:
                replace_file(clone, b.path, source)
            missed += code == 0
            verdict = "MISSED" if code == 0 else "caught (tests hung)" if code == 124 else "caught"
            text = source.splitlines()[b.line - 1].decode().strip()
            say(f"{verdict:7} {b.path}:{b.line}  {b.what}  | {text[:90]}")
        say(f"{len(picked) - missed} of {len(picked)} breaks caught." +
            (" Add a test for each missed one, or note why the break changes nothing." if missed else ""))
        return 1 if missed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", type=Path, default=REPO)
    ap.add_argument("--base", default="main")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--tests", help="test command (default: this repository's whole suite, stopping at the first failure)")
    ap.add_argument("--max", type=int, default=8, help="breaks to try (default 8)")
    ap.add_argument("--timeout", type=float, default=gates.TEST_TIMEOUT_S,
                    help="seconds for the unbroken run; each break gets at most 4 times what that took (30 s minimum)")
    ap.add_argument("--read", action="append", default=[], metavar="FOLDER",
                    help="a folder in your home the tests need, such as a virtualenv (repeatable)")
    a = ap.parse_args(argv)
    command = a.tests or f"'{sys.executable}' -m pytest -q -x -p no:cacheprovider"
    try:
        return check(a.repo.resolve(), a.base, a.head, command, max(1, a.max), a.timeout,
                     say=lambda s: print(s, flush=True), reads=a.read)
    except (CannotRun, SyntaxError) as e:
        print(f"canary could not run: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
