---
name: loom-setup
description: Set up loom on the user's own machine and take one small change on a repository they own as far as loom's approval page, following loom's quick start. Use when the user asks to install, set up or try loom, or to hand a small, well-specified change to loom. Not for approving a change, not for running loom without a person's approval, and not for a repository the user cannot push to.
license: Apache-2.0
---

# Set up loom and start one change

loom is a server the user runs on their own machine. It plans and builds a change on a
GitHub repository, shows the diff on its own page before any pull request exists, and after
the user's approval pushes that commit, opens the pull request, waits for the repository's
checks and merges.

Your job ends when the run waits for approval. Reading the diff and pressing Approve are the
user's.

## Use it when

- The user wants loom installed, or wants to send it one small change: a command line flag
  with a test, a README section, one function with tests.
- The machine has, or can get, Python 3.13, uv, git, the sqlite3 command, openssl and the
  Claude Code CLI signed in to the user's subscription.
- The target is a github.com repository the user can push to, with a branch named `main`
  that allows squash merging without a required review.

## Do not use it when

- The user wants to watch and steer the work as it happens. An interactive session is
  simpler.
- The change is large, or cannot be put as a goal and a few constraints.
- The target repository's `main` does not pass its own lint and tests. loom runs the whole
  linter and test suite before it pushes, so a finding that is already there fails the run.
  Say so, and offer to put the cleanup in the brief.
- You cannot run commands or edit files. Then give the steps as text and say nothing was
  done.

Each of these is the "nothing fits" case: say why and change nothing.

## Never on your own

- Never read, print, create or enter a secret, a token or a key. Never open `.env`. The
  user copies the template and fills it in.
- Never register the GitHub sign-in app, never sign in, and never run `claude login` or
  `claude setup-token`. These are the user's.
- Never press Approve or Reject, and never send a request to `/api/runs/.../approve` or
  `/api/runs/.../reject`.
- Never set `SHIP_APPROVAL=auto`, and never put an approval policy in the brief. With `auto`,
  runs push and merge with no person asked.
- Never run the command with `--brief` a second time for the same work. That plans it again.
- Never change the target repository's settings, branch rules or CI.

If the user wants one of these, give the step and let the user take it.

## Steps

1. **Check what exists.** Run `python3 --version` (or `uv python list`), `uv --version`,
   `git --version`, `sqlite3 --version`, `openssl version` and `claude --version`. Report
   what is missing. Install nothing yet.
2. **Show the plan and wait.** Tell the user:
   - where you would clone loom, and that `uv sync --frozen` creates a `.venv` there;
   - that loom's state goes under `LOOM_HOME`, by default `~/loom`;
   - that agents will run on this machine with the user's own file and network access and
     no sandbox, unless the user sets up the container sandbox described in
     docs/CAPABILITIES-AND-LIMITS.md;
   - that signing in gives loom a GitHub token with the `repo`, `read:user` and `user:email`
     scopes, which it uses to push, open the pull request and merge as the user;
   - that planning fetches and fast-forwards the user's clone of the target repository, and
     that the build happens in a worktree of loom's own;
   - which steps are the user's own (step 4).

   Wait for the user's yes. Otherwise change nothing.
3. **Install and check, with no account.**

   ```bash
   git clone <the loom repository> loom && cd loom
   uv sync --frozen
   uv run ruff check .
   uv run pytest -q -m "unit and not slow"
   ```

   The tests use stand-ins for GitHub, Plane and the Claude Code CLI and need no network. If
   the lint or a test fails, show the output and stop.
4. **Hand over the user's steps.** Give these as a list and wait until the user says they
   are done:
   - Register a GitHub OAuth app with the callback `http://localhost:5757/auth/callback`
     (docs/SETUP.md, section 2c).
   - Run `cp .env.example .env`, generate a key with `openssl rand -hex 32`, and put
     `LOOM_SECRET_KEY`, `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` in `.env`. Set
     `COOKIE_SECURE=false` for plain http on localhost (docs/SETUP.md, section 3).
   - Run `claude login`.
   - Choose what agents may do and set `AGENT_PERMISSION_MODE` in `.env` (docs/SETUP.md,
     section 3). Left blank, ordinary Claude Code settings refuse file edits and the run
     stops. `bypassPermissions` lets agents edit files and run commands without asking.
     Never choose this for the user.
   - Start the server in a terminal of their own with `make serve`, and leave it running.
   - Open `http://localhost:5757/ui/` and sign in. It must be `localhost`, not `127.0.0.1`:
     the other address ends in `oauth state mismatch`.
5. **Check the server.** `curl -fsS http://localhost:5757/healthz` must answer. If it does
   not, ask the user for the server's output. The message
   `GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET are required` means step 4 is not finished.
6. **Choose the repository and the change with the user.** Ask which repository and what
   change. Check that the clone is outside the loom checkout, on `main`, with no local
   changes (`git status --short` is empty). If the repository has a linter or tests, ask the
   user whether `main` passes them today.
7. **Write the brief** outside the clone and show it to the user before you start:

   ```json
   {
     "goal": "ONE SENTENCE: WHAT TO ADD OR CHANGE, AND HOW TO TELL IT WORKS.",
     "constraints": [
       "Exactly one issue.",
       "Change FILE and no other file."
     ],
     "config_answers": {
       "program": "a-short-name",
       "repo": "https://github.com/OWNER/REPO",
       "checkout": "/absolute/path/to/REPO"
     }
   }
   ```

   Leave `user_id` out when the user is the one person who has signed in to this server.
   Otherwise ask the user for the `id` shown at `http://localhost:5757/api/me`.

   Tell the user that a brief with no use cases gets no scenario commands and no proof file
   after the merge. If the user wants them, add use cases, each a command a person could
   run and what it should print:

   ```json
   "use_cases": [
     {"id": "uc-version", "actor": "user", "scenario": "runs python -m PACKAGE --version",
      "expected_outcome": "prints 'PACKAGE 0.1.0' and exits 0"}
   ]
   ```

   loom then has an agent write scenarios for them during planning, which takes longer.
8. **Start the work,** from the root of the loom checkout:

   ```bash
   uv run python -m loom.plan run-program --brief /absolute/path/to/brief.json
   ```

   It plans, hands the work to the server and follows it. This takes minutes and uses the
   user's subscription allowance.
9. **Read the ending.** Exit status 3 with `final state: held for approval` is the expected
   result. For any other final state, show the `reason:` line and stop. The exit statuses
   are 0 finished, 1 failed or cancelled, 3 held, 4 refused, 5 not picked up.
10. **Report and stop.** Give the user:
    - the address from the `run page:` line, with `127.0.0.1` changed to `localhost`;
    - what the page shows: the objective, the files loom was allowed to change, the review
      result, the files changed, the diff and the commit;
    - that Approve delivers that commit and Reject ends the run;
    - the follow command from the `next step:` line, to run after approving. It watches and
      starts nothing, and ends with `final state: finished` and a `pull request:` line.

## After the user approves

Run the follow command if the user asks you to:

```bash
uv run python -m loom.plan run-program --program PROGRAM_ID
```

- `final state: finished` with a `pull request:` line: the change is merged. When the brief
  declared use cases, a proof file naming the merged pull request and each command with its
  exit status is written on a later server pass, in the `integration` folder of loom's
  state.
- Held again: the commit changed after the approval, or the page could not show the
  change. The run's page asks the user once more. Tell the user and stop.
- Failed: show the `reason:` line. A failure at the check before the push most often means
  the repository's own lint or tests fail.

## Known limits

- These steps were exercised on the maintainer's own instance, on macOS. They have not been
  followed on a fresh machine by a new user.
- loom opens the pull request against `main` and merges by squash. Neither is a setting.
- A lint finding or failing test that is already on `main` fails the run.
- After approval a repair can make a new commit: one round for a blocking review finding,
  up to 3 for a failing lint or test, one for a red CI check. loom then asks the user again.
- When the brief declares use cases, a finished program reads "waiting for completion
  check" until the proof is written. Each step's page names its pull request.
- One user per server has been exercised.
- Version 0.1.0. Commands and settings will change before 1.0.

## Undo

1. Ask the user to stop the server (Ctrl-C in its terminal).
2. A run that is still waiting can be ended by the user with Reject on its page.
3. Delete the loom checkout and, with the user's yes, the `LOOM_HOME` folder. That removes
   the mirrors, the worktrees and loom's state.
4. The user can delete the GitHub OAuth app and revoke its access in their GitHub settings.
5. A merged pull request stays merged. Revert it on GitHub like any other.
