# Security

Signoff HQ runs coding agents without permission prompts, then checks their work before you merge it. This page says what that protects you from and what it does not. It describes one person using it on their own Mac. It is not built for untrusted users or for a shared server.

## What it protects

| Risk | What HQ does |
|---|---|
| An agent changes your main branch | Each card runs in its own git worktree and branch. The repository's `.git` folder is read-only to it, so neither the agent nor a script it runs can commit or move `main`. HQ makes the commits, and only an accepted card is merged. |
| An agent reads or writes outside its folder | The run uses Claude Code's sandbox: writes only in the worktree and temp folders, your home folder closed to shell commands except the skills folder, the repository's `.git` and any `read_paths` you list. The run refuses to start without the sandbox. |
| An agent sends data out | Shell commands reach only the hosts in the project's `allowed_hosts`, which is empty by default. Web tools and MCP servers are off. Environment variables with names like `KEY`, `TOKEN` or `PASSWORD`, or with a login in a web address, are hidden from its commands. |
| Code the agent wrote attacks you when the tests run | Tests, setup and cleanup run under macOS `sandbox-exec`, with writes limited to the worktree and temp folders, most of your home folder closed, no network beyond localhost, and an environment stripped of your keys. A project can open the network for its tests with `test_network`, or for setup and cleanup with `setup_network`. |
| A key ends up in your history | HQ scans added lines, file names and commit messages for keys and `.env` files. A hit, or a scan that cannot finish, blocks the merge. |
| Changed CI runs code you did not read | Changes to CI files block a merge. For a GitHub pull request you can allow them with `--allow-ci`. Changes to agent instructions, deploy files or removed tests show a warning. |
| A merge you did not mean | `accept`, `pr` and `revert` need a terminal and the card number typed in. They refuse to run inside an agent's session. |

## What it does not protect

- **The sign-off check stops accidents, not attackers.** It recognises an agent's session by its environment variables. A program running as you, outside HQ, can hide them, or edit the card files directly.
- **Prompt injection.** Text in your repository, card notes or fetched data can still steer an agent. The limits above reduce the damage. They do not stop bad code being written, so read the diff.
- **The model provider.** What the agent reads goes to Anthropic. If you use the optional second review, the diff goes to OpenAI and that reviewer can read every tracked file in the repository.
- **Test code can read some things.** That includes the repository's `.git` folder and files outside your home folder, such as temp folders and other disks. Do not keep a token in a git remote address. Access to the macOS keychain has not been tested.
- **The secret scan knows common key formats only.** It can miss a password that looks like ordinary text.
- **Commands you configure for fetching data are trusted.** `consult_fetch` runs with your full account and environment, outside any sandbox. So does anything you start by hand from a worktree.
- **Dependencies.** HQ itself uses only the Python standard library. It does not check your project's packages for known problems.
- **Other systems.** The test sandbox is macOS only.

## Before your first real run

1. Run the demo. It uses a throwaway project and calls no model.
2. Start with a repository that has a backup and no production keys in it.
3. Run `scripts/live-sandbox-check.py`, and again after each Claude Code update. It starts one real agent run (about $0.25) that tries to break the limits above.
4. Leave `allowed_hosts`, `read_paths`, `test_network`, `setup_network` and `test_env` unset until a project needs them. Each one opens a gap.
5. Run `python3 -m pytest -q tests/test_containment.py` in a normal terminal. It tries to break out of the test sandbox on your machine.

## How it was checked

In December 2026 an AI-assisted review of the code found eight problems. All eight were fixed, and the escape attempts became the tests in `tests/test_containment.py`. A live check the next day found a ninth: a script started by an agent could move `main`. That is fixed too, and `scripts/live-sandbox-check.py` now tests for it. No outside person has audited HQ.

## Reporting a problem

Use **Report a vulnerability** on the repository's Security tab. If that button is missing, open an issue that says you have a security report, without the details.
