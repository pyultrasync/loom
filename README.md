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

<p align="center">
  <a href="#set-it-up-with-your-ai-coding-agent"><img src="https://img.shields.io/badge/Set_it_up_with_your_AI_agent-copy_one_prompt-f7600e?style=for-the-badge" alt="Set it up with your AI agent: copy one prompt"></a>
</p>

Say you want a `--version` flag on your command line tool, with a test. You write that in a short
file, called a brief, and start loom. Agents plan the change and build it in a separate copy of
your repository. loom then shows you the diff on a page on your own machine and waits.

If you press **Approve**, loom checks the change again, opens the pull request, waits for your
CI and merges it. If you press **Reject**, the run ends and nothing is pushed.

loom is a server you run yourself. It is for a developer with a Claude Code subscription who wants
to hand over small jobs and still read every change before it is merged.

## Example

The brief says what you want, how to check it, and where the repository is:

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

`checkout` is your own clone, on `main` with no local changes. loom updates it to the latest `main`.

With the server running, start the work from the loom folder:

```bash
uv run python -m loom.plan run-program --brief /absolute/path/to/brief.json
```

The command stops when the change is ready for you. This output is from a real run that added such a
flag, with ids and names replaced by words in capitals:

```text
program: PROGRAM_ID
final state: held for approval
reason: run RUN_ID is awaiting_approval (gate: ship_gate)
pull request: none recorded
next step: once it is approved or can continue, follow it with: python -m loom.plan run-program --program PROGRAM_ID
run page: http://127.0.0.1:5757/runs/RUN_ID
```

Open the run page, with `127.0.0.1` changed to `localhost`, and read the diff. After you approve, the
`next step` command, run with `uv run` in front, follows the change until it is merged and ends like this:

```text
final state: finished
reason: 1 issue(s) done
pull request: OWNER/REPO#19
```

## Install

You need Python 3.13, [uv](https://docs.astral.sh/uv/), git, openssl, and the Claude Code CLI signed
in to your subscription. If `claude` is not at `~/.local/bin/claude`, set `CLAUDE_BIN` in `.env`. These
commands need no account:

```bash
git clone https://github.com/pyultrasync/loom.git
cd loom
uv sync --frozen
uv run pytest -q -m "unit and not slow"
```

Next, register a GitHub OAuth app for signing in, fill in `.env` and run `make serve`.
[Setup](docs/SETUP.md) covers these steps, and the [quick start](docs/QUICKSTART.md) takes you
to a first merged pull request.

Before you start the server, choose what agents may do, with `AGENT_PERMISSION_MODE` in `.env`. Restart
the server if you change it later. Left blank, agents follow your own Claude Code settings. The ordinary
settings refuse file edits, so the run stops and tells you why. `acceptEdits` allows edits but refuses
most commands. `bypassPermissions` allows both, and agents then edit files and run commands on your
machine without asking you.

### Set it up with your AI coding agent

Paste this prompt into your agent:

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
    <img src="https://raw.githubusercontent.com/pyultrasync/loom/f7095a20e263c833489afaa1a17ea2f5a4a040a8/docs/assets/how-it-works-light.svg" width="940" alt="Two rows of five steps. Before any pull request exists: plan, build, check, show the diff, then you press Approve. After your approval: check again, push the approved commit and open the pull request, wait for CI, merge, and a proof written on a later server pass.">
  </picture>
</p>

Each step is described in [Capabilities and limits](docs/CAPABILITIES-AND-LIMITS.md#steps-in-detail).

## Features

- **Approval of one exact commit.** If the commit changes afterwards, loom asks again.
- **Checks before the push.** loom runs your use case commands. It also runs ruff and pytest if
  `pyproject.toml` configures them and `uv.lock` installs them, or the `lint` and `test` scripts of a
  `package.json`. Anything else is skipped, and a repository with no CI is merged without it.
- **Limited repairs.** Agents get a few rounds to fix a failed check, then the run stops.
- **A record of the merge.** Some time after the merge, loom runs the use case commands again on the
  merged commit and saves the results in a file.
- **A choice of work board.** Tasks are kept in loom's own database, or in a
  [Plane](docs/SETUP.md) server you host.

## Results

On 29 December 2026 loom added a version flag and a small cleanup to one of our own Python
repositories. The 188 tests passed before the push, and the pull request was merged 2 minutes 23
seconds after the approval. That is one run, by the people who wrote loom, on the
Plane board. The default board and approval setting have had no recorded live run.
The [results page](docs/RESULTS.md) has the full record.

## When to use it

It fits small jobs you can describe in a few sentences: a flag, a README section, one function with
tests. To steer the work as it happens, use an interactive coding session.

Your repository must be on github.com. loom merges by squash into `main`, so that branch must
exist and allow a merge without a required review. Its own lint and tests must already pass, or the
run fails.

## Limits

- **Agents run on your machine without a sandbox** by default. They have your file and network access,
  within the [permission setting you choose](#install). A
  [container sandbox](docs/CAPABILITIES-AND-LIMITS.md#the-agent-sandbox) exists but has had no live run.
- **Your repository's code runs too**, when loom runs its tests. Use repositories you trust.
- **Your code goes to Anthropic** through the Claude Code CLI, and each run uses your subscription
  allowance.
- **loom acts as you on GitHub.** Signing in gives it the `repo` scope. The token is stored encrypted;
  use a random key from `openssl rand -hex 32`. Diffs, logs and run records are not encrypted.
- **`SHIP_APPROVAL=auto` removes your approval,** and so does `"approval_policy": "auto"` in a brief.
  Changes are then pushed and merged without asking.
- **Do not put the server on the internet.** It listens on `127.0.0.1`, and only one person has used it.
- Real runs have been on macOS only, and nobody has tried the setup on a fresh machine.
- Settings and commands may change before version 1.0.

## Documentation

- [Quick start](docs/QUICKSTART.md): from a brief to a merged pull request
- [Setup](docs/SETUP.md): accounts, settings, running as a service, exit codes
- [Capabilities and limits](docs/CAPABILITIES-AND-LIMITS.md): the full list

Found a problem? [Open an issue](https://github.com/pyultrasync/loom/issues). To report a
vulnerability in private, use
[the Security tab](https://github.com/pyultrasync/loom/security/advisories/new).

## Licence

[Apache-2.0](https://github.com/pyultrasync/loom/blob/main/LICENSE)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/pyultrasync/loom/f7095a20e263c833489afaa1a17ea2f5a4a040a8/docs/assets/family-badge-dark.png">
    <img src="https://raw.githubusercontent.com/pyultrasync/loom/f7095a20e263c833489afaa1a17ea2f5a4a040a8/docs/assets/family-badge.png" width="234" height="28" alt="from the pyultrasync family">
  </picture>
</p>
