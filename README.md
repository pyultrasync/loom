<p align="center">
  <img src="docs/assets/loom-512.png" width="128" height="128" alt="loom logo">
</p>

<h1 align="center">loom</h1>

<p align="center">
  <strong>Hand a small change on your own repository to coding agents, read the diff once, approve once, and get a merged pull request.</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-Apache--2.0-blue" alt="Licence: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/python-3.13-blue" alt="Python 3.13">
</p>

<p align="center">
  <a href="#set-it-up-with-your-ai-coding-agent"><img src="https://img.shields.io/badge/Set_it_up_with_your_AI_agent-copy_one_prompt-f7600e?style=for-the-badge" alt="Set it up with your AI agent: copy one prompt"></a>
</p>

loom plans and builds a change on your own repository and shows you the diff on its own
page before any pull request exists. One Approve of that exact commit delivers a merged
pull request, and when the brief declares use cases a proof naming what merged and which
commands ran follows on a later server pass. loom asks again if the commit changes after
your approval or if the change could not be shown.
On 29 December 2026, one full run of one small change, on a repository of our own, went
from Approve on the run page to a merged pull request of the approved commit. See
[Measured results](#measured-results). To try it, follow the
[quick start](docs/QUICKSTART.md).

loom is a server you run on your own machine. You give it a brief: a goal, a few
constraints and the repository. Agents build the work in a separate git worktree, loom
checks it and waits for you on a page with the files, the diff and the commit. With the
default settings nothing is pushed until you press Approve.

It is for a developer with a few GitHub repositories and a Claude Code subscription who does
not merge an agent's change unread, for small, well-specified chores: a command line flag
with its test, a README section, one function with tests.

## Set it up with your AI coding agent

**Paste this prompt into your agent and it walks you through the quick start,** showing
each step before it takes it and leaving every secret, sign-in and approval to you.

```text
Set up loom on this machine. Read this skill file and follow it:
https://raw.githubusercontent.com/pyultrasync/loom/main/.claude/skills/loom-setup/SKILL.md
If you cannot read it, stop.

1. Check the prerequisites: Python 3.13, uv, git, sqlite3, openssl and the Claude Code CLI.
2. Show me what you would clone, install and create, and where. Change nothing before my yes.
3. Clone loom, run uv sync --frozen, and run the lint and the unit tests that need no account.
4. Stop and tell me the steps that are mine: the GitHub sign-in app, the environment file
   with its secret values, and the Claude Code login.
5. When I say the server is running and I am signed in, help me write one brief for a small
   change on a repository I name, and start it with the run-program command.
6. When the command ends as held for approval, give me the run page address and stop.

Rules: never read, print, create or enter a secret, a token or a key, and never open my
environment file. Never press Approve or Reject and never call the approval address. Never
set SHIP_APPROVAL=auto. One brief, one repository. If a step fails, show me the output and stop.
```

Any coding agent that can run commands and edit files will do. The skill is
[`.claude/skills/loom-setup/SKILL.md`](.claude/skills/loom-setup/SKILL.md).

## See it work

The one live run of the approval path so far, on 29 December 2026 (times in UTC), on a small
Python command line repository of ours. The brief asked for a `--version` flag with a test, plus a cleanup:
one unused import removed and two stale tests renamed and corrected. It declared three use
cases. In the excerpts, identifiers and the repository name are replaced by words in
capitals and the package name is replaced by PACKAGE; nothing else is changed.

The command planned the work and stopped when the run waited for approval:

```text
program: PROGRAM_ID
final state: held for approval
reason: run RUN_ID is awaiting_approval (gate: ship_gate)
pull request: none recorded
next step: once it is approved or can continue, follow it with: python -m loom.plan run-program --program PROGRAM_ID
run page: http://127.0.0.1:5757/runs/RUN_ID
```

After the approval, loom checked the approved commit before the push (ledger events, pytest
output shortened):

```text
05:04:55 ship_prepush_battery_command_ran  command="PACKAGE --version"  exit_code=0  output="PACKAGE 0.1.0\n"
05:04:55 ship_prepush_battery_command_ran  command="ruff check ."  exit_code=0  output="All checks passed!\n"
05:05:14 ship_prepush_battery_command_ran  command="pytest"  exit_code=0  output="... 188 passed in 16.33s ..."
```

The follow command ended like this:

```text
issue ISSUE_ID: run RUN_ID is done
program: PROGRAM_ID
final state: finished
reason: 1 issue(s) done
pull request: OWNER/REPO#19
```

A later server pass ran the use case commands again on the merged commit in a fresh
checkout and wrote the proof file, shown without its title, timestamp, commit id and
attempt history:

```text
- date: 2026-12-29
- probe: completion-battery-on-idle
- outcome: SUCCESS

## merged pull requests
- OWNER/REPO#19

## battery
- declared use_cases: uc-version, uc-lint-clean, uc-suite-green
- uc-version | green | version
  - command: PACKAGE --version | exit status: 0
- uc-lint-clean | green | lint
  - command: ruff check . | exit status: 0
- uc-suite-green | green | suite-green
  - command: pytest | exit status: 0
```

<p align="center">
  <a href="#set-it-up-with-your-ai-coding-agent">Agent setup</a> |
  <a href="#quick-start">Quick start</a> |
  <a href="#how-it-works">How it works</a> |
  <a href="#when-you-do-not-need-it">When you do not need it</a> |
  <a href="#measured-results">Measured results</a> |
  <a href="#known-limits">Known limits</a> |
  <a href="#security">Security</a>
</p>

Version 0.1.0. loom is young: settings, commands and pages will change before 1.0.

## Quick start

Read [Known limits](#known-limits) before you start: these steps have not been tried on a fresh
machine. If one fails for you, an issue that says where helps most. You need Python 3.13,
[uv](https://docs.astral.sh/uv/), git, the sqlite3 command, openssl, and the Claude Code CLI
signed in to your subscription. The full setup is in [docs/SETUP.md](docs/SETUP.md).

**1. Install, and check the install with no account.**

```bash
git clone <this repository> loom && cd loom
uv sync --frozen
uv run ruff check .
uv run pytest -q -m "unit and not slow"
```

**2. Register a GitHub sign-in app and fill in the environment file.** Register a GitHub
OAuth app with the callback `http://localhost:5757/auth/callback`
([setup section 2c](docs/SETUP.md#2c-github-oauth-app)). Then:

```bash
cp .env.example .env
openssl rand -hex 32    # the value for LOOM_SECRET_KEY
```

Put `LOOM_SECRET_KEY`, `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` in `.env`, and set
`COOKIE_SECURE=false` for plain http on localhost
([setup section 3](docs/SETUP.md#3-configuration)).

**3. Start the server and sign in.**

```bash
make serve
```

Open `http://localhost:5757/ui/` and sign in with the GitHub account that can push to your
repository. Use `localhost`, not `127.0.0.1`, or the sign-in ends in `oauth state mismatch`.

**4. Write a brief.** Pick a GitHub repository you can push to whose `main` allows squash
merging without a required review. Clone it outside the loom checkout, on `main` with no
local changes. Save this outside the clone, with your own values:

```json
{
  "goal": "Add a short Getting started section to README.md that says what this repository is for.",
  "constraints": [
    "Exactly one issue.",
    "Change README.md and no other file."
  ],
  "use_cases": [
    {"id": "uc-getting-started", "actor": "user",
     "scenario": "runs grep -c '^## Getting started' README.md",
     "expected_outcome": "prints 1 and exits 0"}
  ],
  "config_answers": {
    "program": "quick-start",
    "repo": "https://github.com/OWNER/REPO",
    "checkout": "/absolute/path/to/REPO",
    "user_id": "YOUR_LOOM_USER_ID"
  }
}
```

Your user id is the `id` at `http://localhost:5757/api/me`; if you are the one person signed
in, leave `user_id` out. The use case gets a scenario command during planning, and the proof
file records it after the merge. A brief with no `use_cases` gets neither.

**5. Start the work,** from the root of the loom checkout:

```bash
uv run python -m loom.plan run-program --brief /absolute/path/to/brief.json
```

With the default settings it ends with `final state: held for approval` and exit status 3:
loom is waiting for you. Do not run it with `--brief` again, which plans the work a second
time.

**6. Read the change and approve it.** Open the `run page:` address with `127.0.0.1`
changed to `localhost`. It shows the objective, the files loom may change, the review
result, the files changed, the diff and the commit. Press **Approve**, or **Reject** to end
the run. Then follow the program with the id from the `next step:` line:

```bash
uv run python -m loom.plan run-program --program PROGRAM_ID
```

This watches and starts nothing. loom checks the approved commit, pushes it, opens the pull
request, waits for the checks and merges, and the command ends with `final state: finished`
and a `pull request:` line. **7.** On GitHub, the newest closed pull request has a title
starting with `loom:` and is marked Merged. When a run asks a question or is held again,
see [docs/QUICKSTART.md](docs/QUICKSTART.md).

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/how-it-works-dark.svg">
    <img src="docs/assets/how-it-works-light.svg" width="940" alt="Two rows of five steps. Before any pull request exists: plan, build, check, show the diff, then you press Approve. After your approval: check again, push the approved commit and open the pull request, wait for CI, merge, and a proof written on a later server pass.">
  </picture>
</p>

A *brief* is a goal, constraints and a repository. A *run* is one issue of it being built.
A *program* is the set of runs from one brief.

Each step, with its checks and repair rounds, is set out in
[Capabilities and limits](docs/CAPABILITIES-AND-LIMITS.md#steps-in-detail).

Two rules hold the approval to what you saw:

- loom asks for your approval on a change that its check before the push will accept, and
  on no other.
- A new commit after your approval is not delivered unseen. Before the push it can come
  from the repair after the second review, the lint and test repair or the frozen-file
  guard's restore; after the push, from the repair of a failed CI check on the pushed
  branch. Either way the run is held and its page asks you again.

By default every run waits for your Approve. `SHIP_APPROVAL=auto` turns that off: runs then
ship with no owner approval. A brief can set an approval policy of its own, and loom's
merge check follows the policy that run resolved, not the server's setting.

Work state lives on a board, set by `BOARD_BACKEND`: `local` (loom's own database, the
default when unset) or `plane` (a self-hosted Plane instance). Plane is optional. loom's
own approval interface is built and on by default, and has had one live run. Ship waits for an
Approved state on the configured board unless `SHIP_APPROVAL=auto`.

The design contract is [docs/DESIGN.md](docs/DESIGN.md).

## When you do not need it

- **You are at the keyboard anyway.** An interactive coding session is simpler. loom is for
  handing a change over and coming back to a diff.
- **The change is not small or not specified.** loom builds what the brief says, not a
  design you are still exploring.
- **Your main branch does not pass its own lint and tests.** loom runs the whole suite
  before it pushes, so a finding that is already on `main` fails the run.
- **You want a hosted service or a team tool.** More than one user is designed for and never
  exercised.
- **You do not use the Claude Code CLI,** or your repository is not on github.com, has no
  `main` branch or requires a review before merging. loom starts agents through that CLI and
  merges into `main` itself.

## Measured results

One live run of the approval path, on 29 December 2026. The repository is private, so its
pull request is not linked. The excerpts are in [See it work](#see-it-work).

| Step | Measured (UTC) |
| --- | --- |
| Wait | By 04:54:36, on the commit shown, which was the worktree head and branch tip. |
| Approve | Recorded at 05:03:33. A second signal at 05:03:35 was recorded as already applied. |
| Check before the push | 05:04:55 to 05:05:14: the version command, `ruff check .` and the full `pytest` (188 passed), all exit 0, with no repair round. |
| Push and CI | Pull request opened at 05:05:22 with the approved commit as its head; its one check passed at 05:05:44. |
| Merge | 05:05:56, 2 minutes 23 seconds after the approval. |
| Proof | A later server pass ran the three use case commands on the merged commit, all exit 0. |

What this does not show:

- One small change on one repository, by the people who wrote loom.
- **The CI pass adds nothing here.** That repository's CI file hides command failures. The
  evidence is the three commands loom ran before the push and again after the merge.
- No repair round ran and no commit changed after the approval, so the path where loom asks
  again was not exercised.
- An earlier run there failed before the push on findings already on `main`, so this brief
  included the cleanup. The times are no promise. The agent sandbox was off.

## What is built

All 13 capabilities in the [docs/PRODUCT.md](docs/PRODUCT.md) manifest are built and
unit-tested; their table is in [Capabilities and limits](docs/CAPABILITIES-AND-LIMITS.md).
loom has also merged small changes in runs without an owner approval, mostly on practice
repositories; this page gives no results for them.

## Known limits

Read these before you run loom. The full list is in
[Capabilities and limits](docs/CAPABILITIES-AND-LIMITS.md#known-limits).

- **One live run of the approval path, with other settings.** It used the Plane board, with the server set to
  `SHIP_APPROVAL=auto` and the wait set by the brief's own approval policy, so the default
  board and approval setting were not exercised. Nobody has tried the quick start on a fresh
  machine.
- **A finding that is already on your main branch fails the run.** The check before the
  push runs the repository's whole linter and test suite, and loom does not yet set aside
  findings that were there before its change. Make `main` pass before you start, or put the
  cleanup in the brief.
- **The proof needs declared use cases.** A brief with none gets no proof file. The proof is
  written on a later server pass, not at the merge, with no time promised.
- **The program page waits for the proof.** When the brief declares use cases, a finished
  program reads "waiting for completion check" until the proof is written. Each step's page
  names its pull request.

## Security

- **Agents run on your machine with your own permissions.** By default the Claude Code CLI
  runs on the host with your file and network access, no sandbox, and a short list of
  environment variables such as `PATH` and `HOME`.
- **An optional container sandbox,** `AGENT_SANDBOX=true`, is built and unit-tested with
  no live run; see [Capabilities and limits](docs/CAPABILITIES-AND-LIMITS.md#the-agent-sandbox).
- **Your repository's code runs on your machine.** The checks execute its linter, tests and
  use case commands. Use loom on repositories you trust.
- **The GitHub sign-in asks for the `repo`, `read:user` and `user:email` scopes,** and loom
  pushes and merges as you. The token is encrypted with a key from `LOOM_SECRET_KEY`; a weak
  key makes it readable, so use `openssl rand -hex 32`.
- **Approve and Reject work for the run's owner, signed in.** Anyone else gets the answer
  for a run that does not exist.
- **`make serve` listens on 127.0.0.1.** Keep `COOKIE_SECURE` true on a network, and do
  not expose the server to the internet.
- **`SHIP_APPROVAL=auto` removes the person.** Runs then push and merge with no approval.
- **No API keys.** Every agent call goes through the Claude Code CLI and your subscription
  login.

To report a vulnerability in private, use the Security tab of this repository and choose
"Report a vulnerability". Please do not open a public issue for one.

## Work on the project

```bash
uv sync --frozen
uv run ruff check .
uv run pytest -q -m "unit and not slow"
uv run pytest -q -m "unit and slow"
```

The tests use no network and no credentials.

## Licence

Apache License 2.0. See [LICENSE](LICENSE).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/family-badge-dark.png">
    <img src="docs/assets/family-badge.png" width="234" height="28" alt="from the pyultrasync family">
  </picture>
</p>
