# Signoff HQ: a human-in-the-loop orchestrator for coding agents (case study)

**One line:** I queue work as cards in my notes app; agents do it in isolated git worktrees; nothing
reaches `main` until it passes tests, a secret scan and a CI guard, *and* I accept it. Then HQ records
what it cost and whether it was worth it.

Run it yourself (macOS, Python 3.11+, git; no model, no account, no network):
`python -m hq.demo.run_demo` (see `hq/demo/run_demo.py`).

## The problem

I run several projects alone. Coding agents can do a lot of the work, but in practice:
- reviewing their output is the bottleneck, not generating it;
- a terminal per agent means babysitting, and a board that drifts from what actually merged;
- "the tests passed" is easy to fake by accident (a run that tests a different commit than the one that merges);
- agents occasionally paste a credential, then "fix" it in a later commit, which leaves it in history.

## What HQ does

- **Cards are Markdown files** in an Obsidian vault (a Bases view renders the kanban on desktop and phone). Human tasks and agent tasks share one board.
- **One card, one worktree, one branch** (`hq/<id>`). The agent (Claude Code headless; Codex as a reviewer) never touches the main checkout.
- **Gates HQ runs itself**, after the agent finishes, under macOS `sandbox-exec` with the home folder closed: the project's tests, a fail-closed secret scan, and a CI-config guard. The exact tested commit is recorded.
- **Accept is a real merge path**: merge into `main` in a throwaway worktree, re-run the gates on the merge result, re-check that `main` didn't move, then fast-forward. GitHub projects get `hq pr` instead, and `hq accept` re-tests what actually merged.
- **Every command fails safe**: the card keeps its status, the reason goes into its history, and a rerun finishes the job. Six named failure cases each have a fallback and a test.
- **Reject teaches**: a reason tag plus a note becomes a "lessons" line the agent reads next time; `--retry` starts a new attempt with that feedback.
- **Hand-off both ways**: `hq open` drops me into the agent's session in its worktree; on exit HQ commits my edits as a new attempt and re-runs the checks.
- **Consult cards**: read-only advice runs with no tools that write and no network; HQ fetches the data first, caps it and secret-scans it.

## Results (first week of real use, 12-17 December 2026)

Small numbers, one user, and I rated my own cards. Read them as a log, not a benchmark.

| | Cards | Accepted | Needed more than one attempt | Estimated usage |
|---|---|---|---|---|
| Code and docs cards | 13 | 13 | 5 | $19.27 |
| Read-only consult cards | 6 | 6 | 1 | $3.89 |
| **Real cards** | **19** | **19** | **6** | **$23.16** |
| Test drills (revert, reject, GitHub round trip) | 3 | not counted | | $1.14 |

- **Cost per real card:** median $0.80, from $0.35 to $5.13 (usage estimates, not invoices).
- **Value, by my own estimate at accept time:** 17 of the 19 cards were rated: 278 minutes saved, median usefulness 4 out of 5. The other two are left out, not counted as zero.
- **Every real card was accepted in the end, which says as much about the cards as the agents:** they were small and specific, and six needed another attempt first.
- **Passing tests were not enough.** I had a second vendor's model review HQ's own changes, including cards I had already accepted with green tests. It reported 12 problems and all 12 were real. A script that breaks the changed code on purpose then showed the tests for one card caught 23 of 30 breaks.
- **Failures found by using it, each now covered by a test:** a squash merge on GitHub; a branch left behind after a merge; a "frozen" terminal during the hand-back; and, found while writing the public demo, **a secret removed in a later attempt that local accept would have merged into history**. HQ now blocks that commit by commit and squashes the branch once the secret is gone.
- **An agent that said no:** a read-only consult on a paper-trading project refused to invent statistics from a thin export and noticed that its totals mixed real and paper results. With a fixed export, the second attempt was usable.
- The first three milestones took about four working sessions. The suite is now 460 tests, 447 of them in this public copy.

## Before showing it to anyone: an outside security scan (23-24 December)

I had another vendor's security scanner read a copy of the code. It reported seven problems, all rated high.
Claude reproduced all seven in throwaway repositories and found an eighth. The test suite had been passing
with all eight in place.

- **The worst one:** test code could swap the worktree's `.git` file for its own, and HQ's next commit there
  would have run that code *outside* the sandbox.
- **Others:** tests could read private files in my home folder; a secret added while resolving a merge
  conflict, then removed, passed the scan; so did a secret in a commit message or a file name.
- **All eight are fixed**, with 27 new tests. 26 of them fail on the old code; the other one guards against
  false alarms.
- **Then a secret scan with TruffleHog**, run without network access: nothing found in the public copy or in
  the private repository's full history. It did find the fake keys I planted to check that it was working.

**Still open:** tests can read files outside the home folder, such as temp files. I haven't checked whether they
can reach the macOS keychain. HQ is built to stop accidents and careless agents; I don't claim it would hold
against a determined attacker.

## Teaching an agent without letting it grade itself

Some cards go to named "employees": agent skills with their own rules and a file of past lessons. One of them
repeated a mistake while the lesson about it was loaded. It drafted sales calls whose value formula needed
numbers that no question asked the client for.

So I tested a change to the skill itself, old version against new, with the pass rule fixed before the first run:

| Drafts that ask for every number they need | Old skill | Changed skill |
|---|---|---|
| All four tasks, three runs each | 1 of 12 | 11 of 12 |
| Only the two tasks the change wasn't written for | 1 of 6 | 6 of 6 |

- **What it cost:** about $18 of estimated usage. The drafts also got denser: about 18 separate asks per call,
  up from 14.
- **What it doesn't show:** that clients answer, or that more work is won. It was one change, on one model.
- **A test can also say no.** In a second test, on a pricing skill, my first draft of a new rule did worse than
  the old skill on one of five cases: it called a bet good when it should have passed. I rewrote the rule.

HQ now works this way: an employee may add facts to its lessons, but changing its rules takes my approval. The
ratings I give stay out of what it reads. When I name a mistake and it happens again, HQ tells me to change
the skill instead of writing another lesson.

## What I'd say I learned

- Treat agent output like a pull request from a stranger: gate the exact commit, not the description of it.
- The cheap part is generating code; the scarce part is attention. Every feature was judged by "does this reduce what I have to look at?"
- Green tests show that the tests pass, not that the change is right. A second reviewer and a deliberate break each found what the suite missed, and so did a security scan.
- A lesson in a file is a hint. If the mistake comes back, change the rule and test old against new.
- Value has to be measured at the moment of review (minutes saved, usefulness) or it is never measured at all. HQ asks for it on accept.

*Stack: Python 3 (standard library only), git worktrees, Claude Code CLI, Codex CLI (review only), Obsidian Bases, Slack webhook. All local; no server.*
