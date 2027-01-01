<p align="center">
  <img src="https://raw.githubusercontent.com/pyultrasync/loom/f7095a20e263c833489afaa1a17ea2f5a4a040a8/docs/assets/loom-512.png" width="128" height="128" alt="loom logo">
</p>

<h1 align="center">loom</h1>

<p align="center">
  <strong>Hand a small change on your own repository to coding agents, read the diff once, approve once, and get a merged pull request.</strong>
</p>

<p align="center">
  <a href="https://github.com/pyultrasync/loom/blob/main/LICENSE"><img src="https://img.shields.io/badge/licence-Apache--2.0-blue" alt="Licence: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/python-3.13-blue" alt="Python 3.13">
</p>

Say you want a `--version` flag on your command line tool, with a test. You write that in a short
file, the brief, and start loom. Agents plan and build the change in a separate copy of your
repository. loom then shows you the diff on a local page and waits.

If you press **Approve**, loom checks the change again, opens the pull request, waits for your
CI and merges it. If you press **Reject**, the run ends and nothing is pushed.

In [one recorded run](#results) on our own repository, with other settings than the defaults, loom merged
the pull request 2 minutes 23 seconds after the approval.

It is a server you run yourself, for a developer with a Claude Code subscription. By default, agents run on
your machine without a sandbox.

## Example

A brief:

```json
{
  "goal": "Add a --version flag that prints the package name and version, with a test.",
  "constraints": ["Exactly one issue."],
  "use_cases": [
    {"id": "uc-version", "actor": "user",
     "scenario": "runs PACKAGE --version",
     "expected_outcome": "prints 'PACKAGE 0.1.0' and exits 0"}
  ],
  "config_answers": {
    "program": "version-flag",
    "repo": "https://github.com/OWNER/REPO",
    "checkout": "/absolute/path/to/REPO"
  }
}
```

`checkout` is your own clone, on `main` with no local changes. With the server running, in the loom
folder:

```bash
uv run python -m loom.plan run-program --brief /absolute/path/to/brief.json
```

It stops when the change is ready for you. This is from a real run, with names replaced by capitals:

```text
program: PROGRAM_ID
final state: held for approval
reason: run RUN_ID is awaiting_approval (gate: ship_gate)
pull request: none recorded
next step: once it is approved or can continue, follow it with: python -m loom.plan run-program --program PROGRAM_ID
run page: http://127.0.0.1:5757/runs/RUN_ID
```

Open the run page, with `127.0.0.1` changed to `localhost`, and read the diff. After you approve, run
the `next step` command with `uv run` in front. It ends:

```text
final state: finished
reason: 1 issue(s) done
pull request: OWNER/REPO#19
```

## Install

You need Python 3.13, [uv](https://docs.astral.sh/uv/), git, openssl, and the Claude Code CLI signed
in to your subscription. If `claude` is not at `~/.local/bin/claude`, set `CLAUDE_BIN` in `.env`.

```bash
git clone https://github.com/pyultrasync/loom.git
cd loom
uv sync --frozen
```

Then follow [Setup](docs/SETUP.md) to register a GitHub OAuth app, fill in `.env` and start the server.
Continue with the [quick start](docs/QUICKSTART.md).

Before you start the server, choose what agents may do, with `AGENT_PERMISSION_MODE` in `.env`. Restart the server after a change. Left blank, agents follow your own Claude Code settings. The ordinary
settings refuse file edits, so the run stops and tells you why. `acceptEdits` allows edits but refuses
most commands. `bypassPermissions` allows both, and agents then edit files and run commands on your
machine without asking you.

### Set it up with your AI coding agent

```text
Set up loom on this machine. Read this skill file and follow it:
https://raw.githubusercontent.com/pyultrasync/loom/main/.claude/skills/loom-setup/SKILL.md
If you cannot read it, stop. Show me what you would install and where, and wait for my yes.
Leave every secret, sign-in and approval to me. Never open my .env file.
```

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/pyultrasync/loom/f7095a20e263c833489afaa1a17ea2f5a4a040a8/docs/assets/how-it-works-dark.svg">
    <img src="https://raw.githubusercontent.com/pyultrasync/loom/f7095a20e263c833489afaa1a17ea2f5a4a040a8/docs/assets/how-it-works-light.svg" width="940" alt="The steps of a run">
  </picture>
</p>

Before the push, loom runs your use case commands and the lint and tests it finds. If the commit
changes after your approval, loom asks again. See
[Capabilities and limits](docs/CAPABILITIES-AND-LIMITS.md).

## Results

loom added a version flag and a small cleanup to one of our Python repositories. The 188 tests passed before
the push. That is one run, by the people who wrote loom.
[Full record](docs/RESULTS.md).

## Safety

- **Agents have your file and network access,** within the [permission setting you choose](#install).
  loom runs your repository's tests, so use code you trust.
- **Your code goes to Anthropic** through the Claude Code CLI, on your subscription allowance.
- **loom acts as you on GitHub**, with the `repo` scope. The token is stored encrypted; diffs, logs and
  run records are not.
- **`SHIP_APPROVAL=auto` removes your approval,** and so does `"approval_policy": "auto"` in a brief.
- **Do not put the server on the internet.**
- Without CI, loom merges on its own checks.

[Report a vulnerability in private](https://github.com/pyultrasync/loom/security/advisories/new).

## Where it can improve

[Open an issue](https://github.com/pyultrasync/loom/issues) if you can help.

- **Live runs.** The default work board and approval setting have had none on record.
- **More users and systems.** One person has used it, on macOS.
- **More repositories.** Yours must be on github.com, pass its own lint and tests, and allow a squash merge
  into `main` without a required review.

Settings may change before version 1.0.

## Licence

[Apache-2.0](https://github.com/pyultrasync/loom/blob/main/LICENSE)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/pyultrasync/loom/f7095a20e263c833489afaa1a17ea2f5a4a040a8/docs/assets/family-badge-dark.png">
    <img src="https://raw.githubusercontent.com/pyultrasync/loom/f7095a20e263c833489afaa1a17ea2f5a4a040a8/docs/assets/family-badge.png" width="234" height="28" alt="from the pyultrasync family">
  </picture>
</p>
