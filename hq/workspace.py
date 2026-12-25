"""Worktrees for agent runs: create, commit (HQ commits, never the agent: D18), diff,
setup/cleanup commands, a port per run, and the sandbox settings passed to Claude."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from hq.store import HQError

BASE_PORT = 41000
SECRET_ENV_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH", re.I)
URL_LOGIN = re.compile(r"://[^/\s:@]*:[^/\s@]+@")  # scheme://user:password@host


def worktrees_root() -> Path:
    return Path(os.environ.get("HQ_WORKTREES", "~/dev/.hq-worktrees")).expanduser()


# Git settings that name a program to run. HQ's own git calls in a worktree switch them off: the
# agent can edit a tracked hook, and what git starts here is outside the sandbox.
NO_PROGRAMS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


class Tampered(HQError):
    """The worktree's .git no longer points where HQ made it point."""


def _records() -> Path:
    """Where HQ keeps what each worktree's .git file said when it was made. Beside the worktrees,
    never inside one: a run can write only in its own folder."""
    return worktrees_root() / ".gitdirs"


def _hq_worktree(cwd: Path) -> Path | None:
    """The HQ worktree `cwd` is (in), or None for any other folder. The path is compared as given:
    a worktree swapped for a link must not turn into "some other folder" here."""
    root, p = worktrees_root().resolve(), Path(os.path.abspath(Path(cwd).expanduser()))
    return next((c for c in (p, *p.parents) if c.parent.resolve() == root), None)


def add_worktree(cwd: Path, path: Path, *args: str) -> None:
    """`git worktree add <args>` for a folder under worktrees_root, and record where its .git points
    before anything else can run there. args hold the path; no repo hooks run."""
    record = _records() / path.name
    record.unlink(missing_ok=True)
    git(cwd, *NO_PROGRAMS, "worktree", "add", *args, timeout=120)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_bytes((path / ".git").read_bytes())


def _adopt(repo: Path, path: Path) -> None:
    """Record a worktree made before HQ kept records, from the repository's own list of worktrees."""
    if (_records() / path.name).exists():
        return
    common = Path(os.path.join(repo, git(repo, "rev-parse", "--git-common-dir"))).resolve()
    for link in common.glob("worktrees/*/gitdir"):
        if Path(link.read_text().strip()).parent.resolve() == path.resolve():
            _records().mkdir(parents=True, exist_ok=True)
            (_records() / path.name).write_text(f"gitdir: {link.parent}\n")
            return


def git_dir(cwd: Path) -> tuple[Path, Path] | None:
    """(worktree, git folder) for an HQ worktree, from HQ's record; None for any other folder.
    Raises Tampered when its .git file is not the one HQ made."""
    tree = _hq_worktree(cwd)
    if tree is None:
        return None
    dot = tree / ".git"
    try:
        want = (_records() / tree.name).read_bytes()
    except OSError:
        raise Tampered(f"HQ has no record of the worktree {tree}, so it won't run git there")
    try:
        same = not tree.is_symlink() and not dot.is_symlink() and dot.is_file() and dot.read_bytes() == want
    except OSError:
        same = False
    if not same:
        raise Tampered(f"the .git file in {tree} was changed or removed during a run, so HQ won't run git there; "
                       "look at what the run did, then hq reject it (its commits stay on the branch)")
    return tree, Path(os.fsdecode(want).removeprefix("gitdir:").strip())


def git_cmd(cwd: Path) -> list[str]:
    """The start of every git command HQ runs. In a worktree it names the git folder itself, so
    git never reads the .git file, even one swapped after the check."""
    found = git_dir(cwd)
    if found is None:
        return ["git", "-C", str(cwd)]
    tree, gitdir = found
    return ["git", "-C", str(cwd), f"--git-dir={gitdir}", f"--work-tree={tree}", *NO_PROGRAMS]


def git(cwd: Path, *args: str, check: bool = True, timeout: float = 60) -> str:
    p = subprocess.run([*git_cmd(cwd), *args], capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise HQError(f"git {' '.join(args)} failed: {(p.stderr or p.stdout).strip()}")
    return p.stdout.strip()


def default_branch(repo: Path) -> str:
    for name in ("main", "master"):
        if git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False):
            return name
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD")


def worktree_path(repo: Path, card_id: int) -> Path:
    return worktrees_root() / f"{repo.name}-{card_id}"


def branch_name(card_id: int) -> str:
    return f"hq/{card_id}"


def create(repo: Path, card_id: int) -> tuple[Path, str]:
    """Create (or reuse, on a retry) the worktree on branch hq/<id>. Returns (path, base sha)."""
    repo = repo.expanduser()
    if not (repo / ".git").exists():
        raise HQError(f"{repo} is not a git repository")
    path = worktree_path(repo, card_id)
    base_branch = default_branch(repo)
    base = git(repo, "rev-parse", base_branch)
    branch = branch_name(card_id)
    if path.exists():
        _adopt(repo, path)
        return path, base
    path.parent.mkdir(parents=True, exist_ok=True)
    if git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False):
        add_worktree(repo, path, str(path), branch)
    else:
        add_worktree(repo, path, "-b", branch, str(path), base_branch)
    return path, base


def catch_up(path: Path, repo: Path) -> list[str]:
    """Merge the current main into the card's branch (S13: a retry after `needs: conflict` must
    run on the new main, as accept's hint says). Returns the conflicted paths; on a conflict the
    merge is left in progress with its markers for the agent to resolve, and commit_all concludes
    it. The repo's own git hooks don't run."""
    main = default_branch(repo.expanduser())
    p = subprocess.run([*git_cmd(path), "-c", "commit.gpgsign=false",
                        "merge", "--no-edit", "-m", f"hq: catch up with {main}", main],
                       capture_output=True, text=True, timeout=120)
    if p.returncode == 0:
        return []
    files = [l for l in git(path, "diff", "--name-only", "--diff-filter=U", check=False).splitlines() if l]
    if not files:  # not a content conflict: don't leave a half-done merge behind
        git(path, "merge", "--abort", check=False)
        raise HQError(f"could not merge {main} into the card's branch: "
                      f"{((p.stderr or p.stdout).strip().splitlines() or ['?'])[-1][:200]}")
    return files


def commit_all(path: Path, message: str) -> str | None:
    """HQ commits whatever the agent changed. Returns the new sha, or None if nothing changed.
    Refuses a git repository inside the worktree: `git add` and `git status` would run the
    programs that repository's own config names, outside the sandbox."""
    nested = [f for f in _gitlinks(path) if os.path.lexists(path / f / ".git")]
    if not nested:
        known = set(_gitlinks(path))
        git(path, "add", "-A")
        nested = [f for f in _gitlinks(path) if f not in known]
        if nested:
            git(path, "rm", "-r", "-f", "-q", "--cached", "--", *nested)  # the index only, no files
    if nested:
        raise HQError(f"the run left a git repository inside the worktree ({', '.join(nested[:5])}); "
                      "HQ does not commit those: remove it, or hq reject the card")
    if not git(path, "status", "--porcelain", "--ignore-submodules=dirty"):
        return None
    git(path, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)
    return git(path, "rev-parse", "HEAD")


def _gitlinks(path: Path) -> list[str]:
    """Paths the index holds as nested repositories (submodules)."""
    out = git(path, "ls-files", "-s", "-z")
    return [e.split("\t", 1)[1] for e in out.split("\0") if e.startswith("160000 ")]


def diff_stat(path: Path, base: str) -> str:
    return git(path, "diff", "--stat", f"{base}...HEAD", check=False)


def changed_files(path: Path, base: str) -> list[str]:
    out = git(path, "diff", "--name-only", f"{base}...HEAD", check=False)
    return [l for l in out.splitlines() if l]


def remove(repo: Path, path: Path, delete_branch: bool = False, card_id: int | None = None) -> None:
    repo = repo.expanduser()
    remove_worktree(repo, path)
    if delete_branch and card_id is not None:
        git(repo, "branch", "-D", branch_name(card_id), check=False)


def remove_worktree(repo: Path, path: Path) -> None:
    """Remove one of HQ's worktrees and its record. A changed .git file is put back first, or git
    would refuse and leave the folder behind."""
    record = _records() / path.name
    if path.exists() and not path.is_symlink():
        try:
            git_dir(path)
        except Tampered:
            dot = path / ".git"
            if record.exists():
                if dot.is_dir() and not dot.is_symlink():
                    shutil.rmtree(dot)
                else:
                    dot.unlink(missing_ok=True)
                dot.write_bytes(record.read_bytes())
        git(repo, *NO_PROGRAMS, "worktree", "remove", "--force", str(path), check=False, timeout=120)
    git(repo, "worktree", "prune", check=False)
    if not path.exists():
        record.unlink(missing_ok=True)


def run_hook(cmd: str | None, cwd: Path, project: dict, card_id: int, timeout: float = 600) -> tuple[bool, str]:
    """Run a project's setup/cleanup command in the worktree. It gets the test command's sandbox and
    scrubbed environment: it may start scripts or packages the agent has just edited."""
    if not cmd:
        return True, ""
    from hq import gates
    code, out = gates.run_sandboxed(cmd, cwd, {**project, "test_network": project.get("setup_network")}, timeout,
                                    env={"HQ_PORT": str(port_for(card_id)), "HQ_CARD": str(card_id)})
    return code == 0, out[-2000:]


def port_for(card_id: int) -> int:
    """Each run gets its own 10-port range (HQ_PORT .. HQ_PORT+9)."""
    return BASE_PORT + (card_id % 100) * 10


def secret_env_names() -> list[str]:
    """Variables that look like credentials, by name or by a login inside a URL. Names only."""
    return sorted(k for k, v in os.environ.items() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
                  and (SECRET_ENV_NAME.search(k) or URL_LOGIN.search(v)))


def sandbox_settings(project: dict) -> dict:
    """Claude Code settings for a run: Bash sandboxed (writes only in the worktree and
    temp), no unsandboxed retries, refuse to start without a sandbox, network limited to
    the project's allowlist (keys verified in the Claude Code docs, 2026-12-12).

    The two permission blocks keep the file tools in the run's folder too; the read block also
    closes the home folder to Bash, except skills and the repository's .git. `read_paths` opens
    what a project's commands need there, such as a virtualenv (docs and a live probe, 2026-12-23).

    The repository's .git is read-only: Claude Code opens it to a worktree, and the refused git
    commands are matched by their text, so a script could commit and move main past the owner's
    sign-off (live probe, 2026-12-24). HQ makes the commits, after the run."""
    return {
        "permissions": {
            "blockReadsOutsideWorkingDirectories": True,
            "blockWritesOutsideWorkingDirectories": True,
        },
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": True,
            "filesystem": {
                "allowRead": [str(Path(p).expanduser()) for p in project.get("read_paths") or []],
                "denyWrite": [str(Path(project["repo"]).expanduser() / ".git")] if project.get("repo") else [],
            },
            "credentials": {"envVars": [{"name": n, "mode": "deny"} for n in secret_env_names()]},
            "network": {
                "allowedDomains": list(project.get("allowed_hosts", [])),
                "strictAllowlist": True,
            },
        }
    }


def cleanup(repo: Path, card_id: int, project: dict, delete_branch: bool = False,
            discard: bool = False) -> tuple[bool, str]:
    """Run the project's cleanup command, then remove the worktree (on accept or reject)."""
    from hq import session
    if discard:
        session.discard_note(card_id)  # hq reject --discard: only a live session still refuses
    else:
        session.guard(card_id, "removing its worktree")
    path = worktree_path(repo.expanduser(), card_id)
    ok, out = True, ""
    if path.exists():
        ok, out = run_hook(project.get("cleanup"), path, project, card_id)
    remove(repo, path, delete_branch=delete_branch, card_id=card_id)
    return ok, out
