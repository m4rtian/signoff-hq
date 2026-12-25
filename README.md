# Signoff HQ

A human-in-the-loop orchestrator for coding agents. The command is `hq`, and the docs call it HQ. You queue work as Markdown cards; agents do it in
isolated git worktrees; nothing reaches `main` until it passes the project's tests, a secret scan and a
CI-config guard, *and* you accept it. HQ then records what each card cost and whether it was worth it.

**Read first:** [the case study](docs/case-study.md), with real numbers and what went wrong.

This is a personal tool shared as a portfolio piece: it works, it is tested, and it is shaped around one
person's setup (macOS, Obsidian, Claude Code, Codex as a second reviewer). It is not a supported product.

## Try it in a minute

macOS, git and Python 3.11+. No model, no account, no network, and nothing outside a temp folder.

```bash
python3 -m hq.demo.run_demo          # two cards through every gate, one with a leaked key
python3 -m hq.demo.run_demo --keep   # keep the temp folder and look around
```

## Run the tests

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q
```

The gates run under macOS `sandbox-exec`, so the suite is meant for a Mac.

## Use it on a real project

1. Copy `hq/projects.example.toml` to `hq/projects.toml` and describe your repositories.
2. Optional: copy `roster.example.yaml` to `roster.yaml` if you have skills that act as named employees.
3. `hq doctor` checks the tools and the settings; `hq help` lists every command.
4. `hq add`, `hq ready`, `hq run`, then `hq accept` or `hq reject --retry "what to change"`.

`hq accept`, `hq pr` and `hq revert` ask you to type the card number at a terminal, and refuse inside a
Claude Code or Codex session. Card history names who ran each command. This stops accidents; it is not a
security boundary. An agent running outside HQ with your account can still get around it.
[SECURITY.md](SECURITY.md) lists what HQ protects you from and what it does not.

Cards live in `~/vault/hq` by default; set `HQ_HOME` to put them somewhere else.

## Where things are

| Path | What |
|---|---|
| `hq/store.py` | Cards as Markdown files: states, locking, history |
| `hq/runs.py`, `hq/runners.py`, `hq/workspace.py` | Agent runs, one worktree and branch per card |
| `hq/gates.py` | Sandboxed tests (your home folder closed to them), secret scan, CI-config guard |
| `hq/land.py`, `hq/reject.py`, `hq/session.py` | Accept, pull request, revert, send back, take over by hand |
| `hq/consult.py` | Read-only advice cards: HQ fetches the data, the agent stays offline |
| `hq/review.py` | Second review by another vendor's model |
| `scripts/live-sandbox-check.py` | One real agent run that tries to get past its limits |
| `scripts/canary.py` | Breaks changed lines on purpose and lists what the tests miss |

Comments carry short codes such as D27 or R4. They point at entries in the private design log.

## Licence

[MIT](LICENSE).
