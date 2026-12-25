"""Checks HQ runs after every agent run, before the card reaches the owner (D27, D29):

- tests: the project's test command (and an optional negative check that must fail),
  run under macOS sandbox-exec (writes only in the worktree and temp, never the worktree's .git;
  your home closed except the worktree, the repo's git data and `read_paths`; network off
  unless allowed; a scrubbed environment with no secrets);
- secret scan of every line the run added, file names, commit messages, plus .env-style files;
- CI guard: changes to CI config;
- warnings (never a block): changes to agent instructions or deploy files, and tests that were
  removed, renamed, skipped, or didn't run (beyond the project's `expected_skips`). The owner sees them on the card, in the PR and before confirming.

Failed tests, a secret hit or a CI hit block push and accept; the Codex review (M3,
hq/review.py) is advisory and gets its diff from `review_diff` here."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from hq import workspace
from hq.store import HQError

TEST_TIMEOUT_S = 900
SAFE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM", "USER", "SHELL")

SECRET_PATTERNS = [
    ("api key", re.compile(r"\b(sk|rk)-(ant-|proj-|live-)?[A-Za-z0-9_-]{20,}")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("aws key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("slack webhook", re.compile(r"https://hooks\.slack\.com/services/\S+")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    # `key = "value"` and JSON's `"key": "value"` (the key may be quoted).
    ("assigned secret", re.compile(
        r"(?i)\b(api[_-]?key|(?:client[_-]?)?secret|password|passwd|(?:access[_-]?|refresh[_-]?|auth[_-]?)?token|"
        r"private[_-]?key)\b['\"]?\s*[:=]\s*['\"][^'\"\s]{12,}['\"]")),
]
ENV_FILE = re.compile(r"(^|/)\.env(\.[^/]*)?$")
ENV_OK = re.compile(r"\.(example|sample|template|dist)$")
CI_PATHS = re.compile(r"^(\.github/|\.gitlab-ci\.yml$|\.circleci/|\.buildkite/|Jenkinsfile$|\.travis\.yml$|azure-pipelines\.yml$)")

# Warnings. Case-insensitive because macOS opens agents.md as AGENTS.md.
# An employee's own files count too (skill, references, reviewer, trials); its lessons are facts it may add.
RULE_PATHS = re.compile(
    r"^employees/[^/]+/(?!lessons/)|(^|/)((AGENTS|CLAUDE|GEMINI)(\.[^/]+)?\.md$|SKILL\.md$|claude-subagent\.md$|\.mcp\.json$|\.cursorrules$|"
    r"\.(claude|codex|agents|cursor)/|hq/(contract\.md|projects\.toml)$)", re.I)
DEPLOY_PATHS = re.compile(
    r"(^|/)(vercel\.json$|railway\.(toml|json)$|netlify\.toml$|fly\.toml$|render\.ya?ml$|nixpacks\.toml$|"
    r"wrangler\.(toml|jsonc?)$|Procfile$|Dockerfile[^/]*$|(docker-)?compose[^/]*\.ya?ml$|launchd/|launchers/)", re.I)
# Only names a test runner collects: renaming test_a.py to a.py removes its tests.
TEST_PATHS = re.compile(
    r"(^|/)(test[^/]*\.py|[^/]*_test\.py|conftest\.py|[^/]*\.(test|spec)\.[cm]?[jt]sx?|"
    r"__tests__/.*\.[cm]?[jt]sx?|[^/]*Tests?\.swift)$")
TEST_CONFIG = re.compile(r"(^|/)(pytest\.ini|pyproject\.toml|setup\.cfg|tox\.ini|conftest\.py)$")
TEST_DEF = re.compile(
    r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(|^[\s\w@]*\bfunc\s+(test\w*)\s*\(|"
    r"^\s*(?:it|test)\s*\(\s*['\"`](.+?)['\"`]\s*,")
TEST_SKIP = re.compile(
    r"\bpytest\.(mark\.)?(skip|skipif|xfail|importorskip)\b|\bunittest\.(skip\w*|expectedFailure|SkipTest)\b|"
    r"^\s*@(skip\w*|expectedFailure)\b|\.skipTest\(|\b(it|test|describe)\.(skip|only|todo)\b|"
    r"\bx(it|describe)\s*\(|\bXCTSkip|\.disabled\(")
TEST_IGNORE = re.compile(r"--(ignore|deselect)\b|\b(collect_ignore\w*|norecursedirs|testpaths)\b")


@dataclass
class GateResult:
    tests: str = "none"  # pass | fail | none
    tests_output: str = ""
    skipped: int = 0  # tests the runner said it skipped: a pass doesn't cover these
    expected_skips: int = 0  # how many the project always skips here (projects.toml)
    negative: str = "none"  # pass (it failed, as it should) | fail | none
    secret_scan: str = "clean"  # clean | hit | error (the scan could not run: blocks, D14)
    secret_hits: list = field(default_factory=list)  # "file:line (kind)", never the value
    secret_error: str = ""
    ci_guard: str = "clean"  # clean | hit | error
    ci_files: list = field(default_factory=list)
    rule_files: list = field(default_factory=list)  # agent instructions changed (warning)
    deploy_files: list = field(default_factory=list)  # deploy or background-job files changed (warning)
    tests_removed: list = field(default_factory=list)  # test names gone, renamed ones included (warning)
    tests_skipped: list = field(default_factory=list)  # "file:line" that skips or ignores tests (warning)
    base_sha: str | None = None
    head_sha: str | None = None

    @property
    def warnings(self) -> list[str]:
        """What the owner should look at before signing off. Names are cleaned: an agent picks them."""
        out = []
        if self.skipped > self.expected_skips:
            out.append(f"{self.skipped} tests did not run (skipped)"
                       + (f"; this project normally skips {self.expected_skips}" if self.expected_skips else "")
                       + ": run them yourself if this change touches what they cover")
        return out + [f"{label}: {_names(items)}" for label, items in (
            ("agent instructions changed", self.rule_files),
            ("deploy files changed", self.deploy_files),
            ("tests removed or renamed", self.tests_removed),
            ("tests skipped or ignored", self.tests_skipped)) if items]

    @property
    def blocking(self) -> list[str]:
        out = []
        if self.tests == "fail":
            out.append("tests failed")
        if self.negative == "fail":
            out.append("the negative check passed when it should fail")
        if self.secret_scan == "hit":
            out.append("possible secret in the changes")
        if self.secret_scan not in ("clean", "hit"):
            out.append("secret scan could not run")
        if self.ci_guard == "hit":
            out.append("CI config changed (needs hq pr --allow-ci)")
        if self.ci_guard not in ("clean", "hit"):
            out.append("CI guard could not run")
        return out

    def to_dict(self) -> dict:
        d = asdict(self)
        d["blocking"] = self.blocking
        return d


# The runner's own last line: pytest "3 passed, 2 skipped in 1.2s", unittest "OK (skipped=2)",
# jest "Tests: 2 skipped, 3 passed", vitest "Tests  3 passed | 2 skipped".
SKIPPED = re.compile(r"(?m)^(?:=+ )?(?:\d+ \w+, )*(\d+) skipped\b.* in [\d.]+s|^(?:OK|FAILED) \(.*?skipped=(\d+)"
                     r"|^\s*Tests:?\s.*?(\d+) skipped")


def count_skipped(output: str) -> int:
    plain = re.sub(r"\x1b\[[0-9;]*m", "", output)
    return sum(int(next(filter(None, m))) for m in SKIPPED.findall(plain))


def _names(items: list[str], limit: int = 10) -> str:
    shown = ["".join(c if c.isprintable() and c != "`" else "?" for c in s)[:160] for s in items[:limit]]
    return ", ".join(shown) + (f" and {len(items) - limit} more" if len(items) > limit else "")


def _quoted(p: Path | str) -> str:
    return '"' + str(p).replace("\\", "\\\\").replace('"', '\\"') + '"'


def sandbox_profile(worktree: Path, network: bool, extra_writes: list[str], extra_reads: list[str] = ()) -> str:
    """Writes: the worktree and temp, except the worktree's .git. Reads: the home folder is closed
    apart from the worktree, its repository's .git, git's own settings and what the project lists
    (`read_paths`, `test_allow_write`)."""
    tree, home = worktree.resolve(), Path.home().resolve()

    def paths(items) -> list[Path]:
        # both spellings: a virtualenv is often reached through a link
        found = [Path(os.path.abspath(Path(p).expanduser())) for p in items]
        return list(dict.fromkeys([*found, *(p.resolve() for p in found)]))
    writes = [tree, "/private/tmp", "/private/var/folders", "/dev", *paths(extra_writes)]
    reads = [tree, *paths(extra_writes), *paths(extra_reads)]
    try:
        found = workspace.git_dir(worktree)
        if found:  # <repo>/.git/worktrees/<name>: history and config live two folders up
            reads.append(found[1].resolve().parent.parent)
    except HQError:
        pass  # not readable then; HQ's own git call reports it
    settings = [home / ".gitconfig", *(home / ".config/git" / n for n in ("config", "ignore", "attributes"))]
    # programs look up each folder on the way to a file they open; this shows no names or contents
    above = dict.fromkeys(a for p in [*reads, *settings] for a in (p, *Path(p).parents))
    allow = " ".join(f"(subpath {_quoted(w)})" for w in writes)
    return ("(version 1)\n(allow default)\n"
            + ("" if network else
               # localhost stays open so test servers work; every outside host is blocked
               "(deny network*)\n(allow network* (local unix-socket))\n"
               '(allow network-bind (local ip "localhost:*"))\n'
               '(allow network-inbound (local ip "localhost:*"))\n'
               '(allow network-outbound (remote ip "localhost:*"))\n')
            + f"(deny file-write*)\n(allow file-write* {allow})\n"
            # the run must not repoint .git, nor swap the whole folder for one with another .git
            + f"(deny file-write* (subpath {_quoted(tree / '.git')}))\n"
            + f"(deny file-write-unlink file-write-create (literal {_quoted(tree)}))\n"
            + f"(deny file-read* (subpath {_quoted(home)}))\n"
            + "(allow file-read-metadata " + " ".join(f"(literal {_quoted(a)})" for a in above) + ")\n"
            + "(allow file-read* " + " ".join(f"(subpath {_quoted(r)})" for r in reads)
            + " " + " ".join(f"(literal {_quoted(s)})" for s in settings) + ")\n")


def run_sandboxed(cmd: str, worktree: Path, project: dict, timeout: float = TEST_TIMEOUT_S,
                  env: dict | None = None) -> tuple[int, str]:
    """Run a project command in the worktree under sandbox-exec with a scrubbed env (plus `env`)."""
    extra = env or {}
    env = {k: os.environ[k] for k in SAFE_ENV if k in os.environ}
    env.update({k: str(v) for k, v in (project.get("test_env") or {}).items()})
    env["HQ_PORT"] = env.get("HQ_PORT", "")
    env.update(extra)
    env["HQ_SANDBOXED"] = "1"  # sandbox-exec can't nest; HQ's own tests skip sandbox cases
    profile = sandbox_profile(worktree, bool(project.get("test_network")), project.get("test_allow_write") or [],
                              project.get("read_paths") or [])
    with tempfile.NamedTemporaryFile("w", suffix=".sb", delete=False) as fh:
        fh.write(profile)
        profile_path = fh.name
    try:
        p = subprocess.run(["sandbox-exec", "-f", profile_path, "/bin/sh", "-c", cmd], cwd=worktree,
                           env=env, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f}s"
    finally:
        os.unlink(profile_path)


class ScanError(Exception):
    """The secret scan could not read the diff; the run is blocked, never passed (D14)."""


_C_ESCAPES = {ord("a"): 7, ord("b"): 8, ord("t"): 9, ord("n"): 10, ord("v"): 11, ord("f"): 12, ord("r"): 13,
              ord('"'): 34, ord("\\"): 92}


def unquote_path(raw: bytes) -> bytes:
    """Undo git's C-style path quoting (b'"b/caf\\303\\251.py"' -> b'b/caf\xc3\xa9.py'); plain paths pass
    through. Works on bytes so a path that is not UTF-8 can't break the scan."""
    if not (len(raw) >= 2 and raw[:1] == raw[-1:] == b'"'):
        return raw
    body, out, i = raw[1:-1], bytearray(), 0
    while i < len(body):
        if body[i] != 92:  # backslash
            out.append(body[i])
            i += 1
        elif len(body[i + 1:i + 4]) == 3 and body[i + 1:i + 4].isdigit():
            out.append(int(body[i + 1:i + 4], 8) & 0xFF)
            i += 4
        elif i + 1 < len(body) and body[i + 1] in _C_ESCAPES:
            out.append(_C_ESCAPES[body[i + 1]])
            i += 2
        else:
            raise ScanError(f"unreadable quoted path in diff: {raw[:120]!r}")
    return bytes(out)


def _show(b: bytes) -> str:
    """Bytes for display and matching; the secret patterns are ASCII, so replacement can't hide one."""
    return b.decode("utf-8", errors="replace")


def _git_strict(worktree: Path, *args: str) -> bytes:
    """Raw git output as bytes: text mode would turn a bare CR into a line break and detach the text
    after it from its '+' marker. A non-zero exit raises ScanError (fail closed, D14)."""
    try:
        cmd = workspace.git_cmd(worktree)
    except HQError as e:
        raise ScanError(str(e))
    p = subprocess.run([*cmd, "-c", "core.quotepath=off", *args],
                       capture_output=True, timeout=120)
    if p.returncode != 0:
        msg = _show(p.stderr or p.stdout).strip()[:200]
        raise ScanError(f"git {args[0]} failed (exit {p.returncode}): {msg}")
    return p.stdout


def changed_files_strict(worktree: Path, base: str, head: str = "HEAD") -> list[str]:
    """Changed paths, NUL-separated so no quoting is involved; a git error raises ScanError."""
    out = _git_strict(worktree, "diff", "--name-only", "-z", "--no-renames", f"{base}...{head}")
    return [_show(f) for f in out.split(b"\0") if f]


def added_lines(worktree: Path, base: str, head: str = "HEAD") -> list[tuple[str, int, str]]:
    """(file, line number, text) for every line the run added."""
    return diff_lines(worktree, base, head)[0]


def diff_lines(worktree: Path, base: str, head: str = "HEAD") -> tuple[list[tuple[str, int, str]],
                                                                       list[tuple[str, str]]]:
    """(added, removed): (file, line number, text) and (file, text). Raises ScanError rather than
    returning a short list: an unreadable diff must block, not look clean.
    --text: binary files and `-diff` attributes still show their content. Fixed prefixes:
    diff.noprefix or diff.srcPrefix in a user's config can't change the headers."""
    diff = _git_strict(worktree, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-textconv",
                       "--text", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/", f"{base}...{head}")
    out, removed, current, old, lineno, in_hunk = [], [], None, None, 0, False
    for line in diff.split(b"\n"):  # git's own delimiter; CR and form feed stay inside the line
        if line.startswith(b"diff --git "):
            in_hunk, current, old = False, None, None
        elif line.startswith(b"+++ ") and not in_hunk:
            target = line[4:].rstrip(b"\t")  # git adds a tab after a path with a space
            if target == b"/dev/null":
                current = None
            else:
                path = unquote_path(target)
                if not path.startswith(b"b/"):
                    raise ScanError(f"unexpected diff header: {line[:120]!r}")
                current = _show(path[2:])
        elif line.startswith(b"--- ") and not in_hunk:
            source = unquote_path(line[4:].rstrip(b"\t"))
            old = _show(source[2:]) if source.startswith(b"a/") else None  # /dev/null: a new file
        elif line.startswith(b"@@"):
            m = re.search(rb"\+(\d+)", line)
            if not m:
                raise ScanError(f"unexpected hunk header: {line[:120]!r}")
            lineno, in_hunk = int(m.group(1)), True
        elif in_hunk and line.startswith(b"+") and current:
            out.append((current, lineno, _show(line[1:])))
            lineno += 1
        elif in_hunk and line.startswith(b"-") and old:
            removed.append((old, _show(line[1:])))
    return out, removed


def test_changes(added: list[tuple[str, int, str]], removed: list[tuple[str, str]]) -> tuple[list[str], list[str]]:
    """(tests gone, "file:line" of new skips or ignores). A test or skip line that only moved counts
    as neither. It reads names and markers, so a test whose checks were weakened is not noticed."""
    def names(lines) -> Counter:
        found = (TEST_DEF.search(text) for f, text in lines if TEST_PATHS.search(f))
        return Counter(next(g for g in m.groups() if g) for m in found if m)

    def skips(f: str, text: str) -> bool:
        return bool((TEST_PATHS.search(f) and TEST_SKIP.search(text))
                    or (TEST_CONFIG.search(f) and TEST_IGNORE.search(text)))
    gone = names(removed) - names((f, text) for f, _, text in added)
    moved = Counter(text.strip() for f, text in removed if skips(f, text))
    new = []
    for f, n, text in added:
        if skips(f, text):
            if moved[text.strip()] > 0:
                moved[text.strip()] -= 1
            else:
                new.append(f"{f}:{n}")
    return sorted(gone.elements()), new


def scan_secrets(worktree: Path, base: str, changed: list[str], head: str = "HEAD") -> list[str]:
    """Secrets in the names and added lines of a change. Never shows the value, also not when it is
    part of a file name."""
    return _secret_hits(changed, added_lines(worktree, base, head))


def _secret_hits(changed: list[str], added: list[tuple[str, int, str]]) -> list[str]:
    hits = []
    for f in changed:
        if ENV_FILE.search(f) and not ENV_OK.search(f):
            hits.append(f"{hide_secrets(f)} (.env file)")
        hits += [f"{hide_secrets(f)} ({kind} in the file name)" for kind in scan_text(f)[:1]]
    for f, n, text in added:
        hits += [f"{hide_secrets(f)}:{n} ({kind})" for kind in scan_text(text)[:1]]
    return hits


def hide_secrets(text: str) -> str:
    for _, pat in SECRET_PATTERNS:
        text = pat.sub("[hidden]", text)
    return text


def scan_messages(repo: Path, *revs: str) -> list[str]:
    """Secrets in commit messages (HQ puts the card's title there), as "<sha10> commit message (kind)"."""
    out = _show(_git_strict(repo, "log", "--format=%H%n%B%x00", *revs))
    hits = []
    for entry in filter(None, (e.strip() for e in out.split("\0"))):
        sha, _, message = entry.partition("\n")
        hits += [f"{sha[:10]} commit message ({kind})" for kind in scan_text(message)[:1]]
    return hits


def _commit_changes(repo: Path, commit: str) -> tuple[list[str], list[tuple[str, int, str]]]:
    """(changed paths, added lines) of one commit. For a merge: only what is in none of its parents,
    such as text typed while resolving a conflict; the rest belongs to commits scanned on their own."""
    parents = _show(_git_strict(repo, "rev-list", "--parents", "--max-count=1", commit)).split()[1:]
    if not parents:  # a root commit: compare with the empty tree
        parents = [_show(_git_strict(repo, "hash-object", "-t", "tree", "/dev/null")).strip()]
    changed = [changed_files_strict(repo, p, commit) for p in parents]
    added = [added_lines(repo, p, commit) for p in parents]
    others = [set(a) for a in added[1:]]
    return ([f for f in changed[0] if all(f in c for c in changed[1:])],
            [line for line in added[0] if all(line in a for a in others)])


def scan_outgoing(repo: Path, head: str, remote: str = "origin",
                  exclude: list[str] | None = None) -> tuple[int, list[str], list[str]]:
    """Scan every commit a push of `head` would send: those not reachable from any of
    `remote`'s branches as last fetched, one commit at a time (CEO-R7). A secret added in one
    attempt and removed in the next is gone from the net diff but still inside a commit the
    push publishes; the same goes for a CI file added and removed (D12). Returns (commits
    scanned, secret hits as "<sha10> file:line (kind)", CI files touched). Messages and file names
    are published too, so they are scanned, and so is what a merge commit itself adds.
    Raises ScanError if git can't list or diff them. `exclude` replaces the remote's branches as
    what is already published (local accept passes main: what main would gain)."""
    out = _git_strict(repo, "rev-list", "--reverse", *(revs := [
        head, "--not", *(exclude if exclude is not None else [f"--remotes={remote}"])]))
    commits = [c for c in _show(out).split() if c]
    hits, ci = scan_messages(repo, *revs), []
    for c in commits:
        changed, added = _commit_changes(repo, c)
        hits += [f"{c[:10]} {h}" for h in _secret_hits(changed, added)]
        ci += [f for f in changed if CI_PATHS.search(f) and f not in ci]
    return len(commits), hits, ci


def squash_secret_history(path: Path, base: str, message: str) -> str | None:
    """If a commit on this card's branch added a secret that the final tree no longer has, fold
    the branch's unpublished commits into one, so the secret leaves the history too (S13: a
    `hq reject --retry` or hand edit that removes it would otherwise stay blocked at accept).
    Only HQ's own commits since the branch left main, or since what origin already has of
    hq/<id>, are folded. A branch that caught up with main keeps that: it is folded onto the main
    it merged, unless a remote already has part of it. Returns a note for the card,
    or None (nothing to do, or git couldn't say: the accept-time scan still blocks)."""
    if scan_text(message):
        return None  # the card's title holds it: a new commit would carry it again
    try:
        point = left = merge_base_strict(path, base, "HEAD")
        branch = _show(_git_strict(path, "symbolic-ref", "--short", "HEAD")).strip()
        pushed = _show(_git_strict(path, "for-each-ref", "--format=%(objectname)",
                                   f"refs/remotes/*/{branch}")).split()
        for sha in pushed:  # never rewrite what a remote already holds
            if _ancestor(path, point, sha) and _ancestor(path, sha, "HEAD"):
                point = sha
        if point != left and _show(_git_strict(path, "rev-list", "--merges", f"{point}..HEAD")).strip():
            return None
        n, hits, _ = scan_outgoing(path, "HEAD", exclude=[point])
        if n < 2 or not hits:
            return None
        if scan_secrets(path, point, changed_files_strict(path, point, "HEAD"), "HEAD"):
            return None  # still in the final tree: the normal gate blocks it
        workspace.git(path, "reset", "-q", "--soft", point)
        workspace.git(path, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", message)
    except (ScanError, HQError, subprocess.TimeoutExpired, OSError):
        return None
    return (f"squashed {n} commits into one: a secret an earlier commit added "
            f"({len(hits)} hit(s)) is gone from the final tree, and now from the branch history")


def _ancestor(path: Path, a: str, b: str) -> bool:
    return subprocess.run([*workspace.git_cmd(path), "merge-base", "--is-ancestor", a, b],
                          capture_output=True).returncode == 0


def merge_base_strict(repo: Path, a: str, b: str) -> str:
    """The commit where `b`'s branch left `a` (D16: the reviewer's diff starts here, so a main
    that moved on between attempts adds nothing to it). A git error raises ScanError."""
    sha = _show(_git_strict(repo, "merge-base", a, b)).strip()
    if not sha:
        raise ScanError(f"no common ancestor for {a[:10]} and {b[:10]}")
    return sha


def review_diff(repo: Path, base: str, head: str) -> str:
    """The exact change the reviewer judges: `base..head` with fixed a/ b/ prefixes, no external
    diff or textconv drivers and no renames, so a user's git config can't alter what it is shown.
    Raises ScanError rather than returning a partial diff."""
    return _show(_git_strict(repo, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
                             "--src-prefix=a/", "--dst-prefix=b/", base, head))


def scan_text(text: str) -> list[str]:
    """Secret kinds found in outbound text (PR bodies, Slack, vault notes: D31)."""
    return [kind for kind, pat in SECRET_PATTERNS if pat.search(text)]


def run_gates(worktree: Path, base: str, project: dict, run_tests: bool = True) -> GateResult:
    g = GateResult(base_sha=base, head_sha=workspace.git(worktree, "rev-parse", "HEAD", check=False))
    head = g.head_sha or "HEAD"  # scan exactly the commit that gets recorded as tested
    try:
        changed = changed_files_strict(worktree, base, head)
        g.secret_hits = scan_secrets(worktree, base, changed, head) + scan_messages(worktree, f"{base}..{head}")
        g.secret_scan = "hit" if g.secret_hits else "clean"
        g.rule_files = [f for f in changed if RULE_PATHS.search(f)]
        g.deploy_files = [f for f in changed if DEPLOY_PATHS.search(f)]
        g.tests_removed, g.tests_skipped = test_changes(*diff_lines(worktree, base, head))
    except (ScanError, subprocess.TimeoutExpired, OSError) as e:
        # fail closed: the CI guard can't trust the file list either
        changed = []
        g.secret_scan, g.secret_error = "error", str(e)[:300]
        g.ci_guard = "error"
    g.ci_files = [f for f in changed if CI_PATHS.search(f)]
    if g.ci_guard != "error":
        g.ci_guard = "hit" if g.ci_files else "clean"
    test_cmd = project.get("test_command") if run_tests else None
    if test_cmd:
        code, out = run_sandboxed(test_cmd, worktree, project)
        g.tests = "pass" if code == 0 else "fail"
        g.tests_output = "\n".join(out.strip().splitlines()[-15:])
        g.skipped, g.expected_skips = count_skipped(out), int(project.get("expected_skips") or 0)
    neg = project.get("negative_command") if run_tests else None
    if neg:
        code, _ = run_sandboxed(neg, worktree, project)
        g.negative = "pass" if code != 0 else "fail"
    return g


def describe(g: GateResult) -> list[str]:
    lines = [f"- checks: tests **{g.tests}**{f' ({g.skipped} skipped)' if g.skipped else ''} · secret scan **{g.secret_scan}** · CI guard **{g.ci_guard}**"
             + (f" · negative check **{g.negative}**" if g.negative != "none" else "")]
    if g.secret_hits:
        lines.append("- possible secrets at: " + ", ".join(g.secret_hits[:10]))
    if g.secret_error:
        lines.append("- secret scan error: " + g.secret_error)
    if g.ci_files:
        lines.append("- CI files changed: " + ", ".join(g.ci_files))
    lines += [f"- ⚠ {w}" for w in g.warnings]
    if g.blocking:
        lines.append("- ⛔ blocks push and accept: " + "; ".join(g.blocking))
    if g.tests == "fail" and g.tests_output:
        lines += ["", "Test output (last lines):", "", "```", g.tests_output, "```"]
    return lines
