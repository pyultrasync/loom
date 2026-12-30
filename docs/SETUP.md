# loom setup — document of record

This is the single setup document for bringing loom up on a fresh machine. It
describes the tree as it is; it never asks you to edit a runtime file.

Markup convention: outside fenced code blocks, every inline code span in this
document carries exactly one prefix naming what it refers to. The prefixes are
path (a repo-relative file that exists in the tree), make (a Makefile target),
launchd (a Label from a plist under deploy/launchd), knob (a knob declared in
the env registry), and cmd (shell text, not checked against the tree). The
prefix is written before a colon, so a file reference looks like
`cmd:path:<file>` with the leading word being the prefix. Commands that span
several lines go in fenced blocks, which the guard test does not parse. The
test in tests/test_setup_doc.py checks every tagged reference against the
tree, so a stale name fails CI instead of misleading the next reader.

## 1. Prerequisites

- Python 3.13, pinned in `path:.python-version`.
- uv. Dependencies are declared in `path:pyproject.toml`; install them with
  `cmd:uv sync`.
- git.
- The sqlite3 CLI. It is used by `make:deploy-restart` and by
  `path:scripts/loom-watchdog.sh`.
- openssl, for generating secrets.
- Docker plus colima, needed only when you choose the Plane board. They host
  the self-hosted Plane instance; see `path:deploy/plane/README.md`. To run
  without Plane, see section 6.
- The Claude Code CLI. Its binary location is read from `knob:CLAUDE_BIN`.

## 2. Outside accounts and registrations

Set these up in this order, because each one depends on the previous.

### 2a. Claude Code subscription login

Run `cmd:claude login` and complete the subscription sign-in. The Claude Code
CLI is the execution substrate for every agent invocation. There are no API
keys and no direct SDK calls anywhere in loom.

### 2b. Self-hosted Plane (optional)

Plane is one of the two work boards loom accepts; it is not the default. When you choose it, Plane
owns work state. To run without Plane, skip 2b and 2d and follow section 6.
Plane runs from `path:deploy/plane/docker-compose.yml`.
Copy `path:deploy/plane/plane.env.example` to plane.env beside it and fill in
the values, then bring the stack up as described in
`path:deploy/plane/README.md`.

Once Plane is serving, create the admin account through its web UI and create
a workspace whose slug matches `knob:PLANE_WORKSPACE_SLUG`. The instance URL
loom talks to is `knob:PLANE_BASE_URL`. From the Plane profile settings, mint
a personal API token and record it as `knob:PLANE_API_TOKEN`.

### 2c. GitHub OAuth app

Register a GitHub OAuth app for user sign-in. Its authorization callback URL is
http://localhost:5757/auth/callback. The port in that URL must equal
`knob:SERVER_PORT`. Record the app's client id as `knob:GITHUB_CLIENT_ID` and
its client secret as `knob:GITHUB_CLIENT_SECRET`.

### 2d. Plane webhook

In the Plane workspace settings, add a webhook pointing at
http://host.docker.internal:5757/webhooks/plane so the Plane container can
reach the loom server on the host. Set its signing secret and record the same
value as `knob:PLANE_WEBHOOK_SECRET`.

Both external registrations (the GitHub OAuth callback and the Plane webhook
target) are recorded in `path:catalog.yaml` under external_registrations,
because no config loom owns contains them and they drift silently otherwise.

## 3. Configuration

Create the local environment file with `cmd:cp .env.example .env`. The source
of record for every knob is `path:env-registry.yaml`; the template you copied
is `path:.env.example`, which is a partial rendering of that registry.

Set at least the following in the new file:

- `knob:LOOM_SECRET_KEY`. Generate it with `cmd:openssl rand -hex 32`. It
  encrypts user tokens at rest.
- `knob:LOOM_HOME`. The directory for loom's runtime state.
- `knob:DATABASE_URL`. The loom database location.
- `knob:COOKIE_SECURE`. Set to false only for plain-http localhost; anything
  reachable over a network keeps it true.
- `knob:ISOLATION`. The workspace isolation mode; clone is the one-flip
  fallback from worktrees.
- `knob:SHIP_APPROVAL`. Whether ship waits for a person to move the issue to
  Approved on the configured board (Plane or local), or approves itself when
  set to auto.
- `knob:AGENT_PERMISSION_MODE`. The Claude Code permission mode loom passes to
  every agent, in and out of the container sandbox. While it is blank, loom
  passes nothing and agents follow your own Claude Code permission settings.
  Ordinary settings refuse file edits and commands, so the first build stops
  as a setup problem and its message names this setting.
  `cmd:acceptEdits` allows file edits but still refuses most commands;
  `cmd:bypassPermissions` allows both. The risk: a wider mode lets agents edit
  files and run commands on your machine without asking you. Decide before the
  first run. Restart the server after a change.

Also fill in the GitHub values recorded in section 2, plus the Plane values
when you chose the Plane board.

## 4. Starting the services

### Foreground

Run `make:serve` to start the loom server in the foreground. This is the
right mode for a first run and for debugging.

### Daemonized under launchd

The plists `path:deploy/launchd/com.loom.server.plist` and
`path:deploy/launchd/com.loom.watchdog.plist` carry two placeholders,
__LOOM_ROOT__ and __HOME__, that must be rendered for your machine. Render
both files into ~/Library/LaunchAgents:

```
mkdir -p ~/Library/LaunchAgents
for p in com.loom.server com.loom.watchdog; do
  sed -e "s|__LOOM_ROOT__|$(pwd)|g" -e "s|__HOME__|$HOME|g" \
    "deploy/launchd/$p.plist" > "$HOME/Library/LaunchAgents/$p.plist"
done
```

Then load the server agent with
`cmd:launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.loom.server.plist`
and the watchdog with
`cmd:launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.loom.watchdog.plist`.

The resulting launchd Labels are `launchd:com.loom.server` and
`launchd:com.loom.watchdog`.

The safe way to restart a running instance after pulling is
`make:deploy-restart`. The watchdog that keeps the server up is
`path:scripts/loom-watchdog.sh`.

## 5. Verification

Run each of these and confirm the expected result:

- `cmd:curl -fsS http://localhost:5757/healthz` returns HTTP 200 from the loom
  server.
- `cmd:curl -fsS http://localhost:8091/` returns the Plane front page (Plane
  board only).
- `cmd:launchctl list | grep com.loom` lists both loom agents when running
  daemonized.
- `cmd:uv run ruff check --no-cache .` reports no lint findings.
- `cmd:uv run pytest -q -m unit` passes the hermetic suite.

Finally, open http://localhost:5757/ui/ in a browser and sign in through the
GitHub OAuth flow. A successful sign-in proves the OAuth app, the callback
port and the cookie settings agree.

## 6. Running without Plane

The local board is the default. `knob:BOARD_BACKEND` accepts plane and local;
a blank value means local, so a fresh install keeps the work board in loom's
own database with no Plane instance. Any other value is refused and the
server will not start. To make the choice explicit, set
`cmd:BOARD_BACKEND=local` in your environment file. The Plane preflight
checks are skipped, with a typed event recorded for each skip, only when the
value is exactly local, so set it explicitly as shown.

Two owner actions that Plane's UI would otherwise cover each have their own
switch. Both are on by default; set a switch to false to turn it off:

- Escalation answers: `knob:ESCALATION_ANSWER`. Enables
  `cmd:python -m loom.plan answer-escalation` and the run page's answer
  form. On by default.
- Command-line resume: `knob:OWNER_RESUME_BLOCKED`. Enables
  `cmd:python -m loom.plan resume-blocked` for a run paused on a Blocked
  issue. On by default.

Ship approval on the local board. Ship waits until each issue reaches
Approved on the configured board. On the local board no Plane webhook moves
an issue there, so approval comes one of two ways:

- `knob:SHIP_APPROVAL` set to auto. Ship approves itself and no person is
  asked. The default value, plane, means a person approves, even on the local
  board.
- The run page. While a run waits at the ship gate,
  the run page shows its owner an Approve button. Pressing it records Approved
  on the local board and resumes the run exactly once.
  Beside it, Reject asks for confirmation, takes an optional reason and ends the
  run without delivering the waiting change.

A program
brief that declares its own approval policy overrides the global setting for
that project.

## 7. Running a program brief in one command

`cmd:python -m loom.plan run-program --brief brief.json` plans the brief, starts the
program, follows it, and then prints its state, the reason and every recorded pull
request. A running loom server delivers the program; with no server running, this
process does.
While it follows, each run's issue, id and status go to standard error when the run is
first seen and each time its status changes; the closing lines go to standard output.

The command never approves anything. A program waiting for approval ends the follow
as held for approval. The exit status is 0 finished, 1 failed or cancelled, 3 held,
4 refused, 5 not picked up, and 130 interrupted (nothing is cancelled). With no server
running, a run whose process ended without a final status is reported as failed; its row
stays as it was, and the next server start recovers it.

For a first run from brief to merged pull request, follow [the quick start](QUICKSTART.md).
