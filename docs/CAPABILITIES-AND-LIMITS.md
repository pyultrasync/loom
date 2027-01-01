# Capabilities and limits

The detail behind the [README](../README.md). What to know before you run loom is
on the README under [Safety](../README.md#safety) and
[Where it can improve](../README.md#where-it-can-improve); this page has the rest.

## Steps in detail

A *brief* is a goal, constraints and a repository. A *run* is one issue of the brief being
built. A *program* is the set of runs that came from one brief.

| Step | What happens |
| --- | --- |
| Plan | The brief becomes one or more issues. Each gets a contract: its objective, the files it may change and the files it must leave alone. |
| Build | An agent, started through the Claude Code CLI, edits a git worktree that belongs to this run. Your own clone is not edited: planning fetches and fast-forwards it, and the build happens in the worktree. |
| Check | loom runs the repository's linter, an import check and a review of the diff against the contract. |
| Show the diff | The run waits. Its page shows the contract, the review result, the files changed, the diff and the commit. No pull request exists yet. |
| Approve | You press Approve or Reject. An approval is recorded once, with the commit you were shown. A second signal for the same wait is recorded as already applied and does not resume the run again. |
| Check again | A second, separate review reads the diff, an independent gate checks it against the contract, and loom runs the repository's own linter and full test suite plus the commands of the brief's use cases. A blocking review finding gets one repair round by the builder, and a failing lint or test gets up to 3. |
| Push | The approved commit is pushed and the pull request is opened with it as the head. |
| CI | loom waits for the repository's checks. By default a red check gets one repair round by the builder, pushed to the same branch. |
| Merge | Squash merge into `main`. |
| Proof | When the brief declares use cases, a later server pass runs their commands on the merged commit in a fresh checkout and writes a file that lists the merged pull request and each command with its exit status. |

A new commit after your approval is not delivered unseen. Before the push it can come from the
repair after the second review, the lint and test repair or the frozen-file guard's restore;
after the push, from the repair of a failed CI check on the pushed branch. Either way the run
is held and its page asks you again.

When the brief declares use cases, the program page waits for the proof: a finished program
reads "waiting for completion check" until the proof is written. Each step's page names its
pull request.

## What is built

Every capability in the [PRODUCT.md](PRODUCT.md) manifest, by its title and `id`. All are
built and unit-tested. The live evidence is the
[one approval run](RESULTS.md#measured-results), with its
[limits](RESULTS.md#what-these-results-do-not-show); other runs are not reported here.

| Capability | id | Code |
| --- | --- | --- |
| Delivery orchestration graph | `orchestration-graph` | `loom.core.graph` |
| Multi-node program execution | `program-execution` | `loom.plan.executor` |
| Use-case battery authoring | `battery-authoring` | `loom.plan.battery_author` |
| Typed event ledger | `event-ledger` | `loom.core.events` |
| Fernet-encrypted secret vault | `secret-vault` | `loom.auth.vault` |
| Per-user run admission and quota | `run-admission` | `loom.runner.runner` |
| Merge-policy tier decision | `merge-policy` | `loom.ship.merge_policy` |
| Worktree isolation | `worktree-isolation` | `loom.workspace.worktrees` |
| Fleet drain-and-restart | `fleet-drain` | `loom.fleet_drain` |
| Plane work-state client | `plane-client` | `loom.plane.client` |
| Dashboard and API server | `dashboard-server` | `loom.server.app` |
| Typed hand-off contracts | `typed-contracts` | `loom.core.contracts` |
| Independent second gate | `second-gate` | `loom.gate2.checks` |

## Known limits

- **The check before the push finds the linter and the tests from the repository's own
  files:** ruff when `pyproject.toml` has a `[tool.ruff]` table, pytest when it has a
  pytest table, each when the worktree's `.venv` has the tool, and the `lint` and `test`
  scripts of a `package.json`. A declared tool that is missing there is skipped. A
  repository that declares none of these gets no such check, and the repository's CI is
  then what stands between the change and the merge.
- **loom trusts the repository's CI as it is.** A CI file that hides failures passes.
- **The pull request targets `main` and is merged by squash.** Neither is a setting.
- **The approval page shows up to 200,000 characters of diff** and says when it cuts.
- **One operator.** Sign-in, per-user quota and the secret vault are built for several
  users, and no run has had more than one.
- **Run pages show raw detail,** such as the pending gate as JSON and the last ledger lines.
- **macOS is where it has run.** The unit tests also run on Linux in CI. The service files
  under `deploy/launchd` are for macOS.
- **Agents use your Claude subscription allowance.** Each run draws on it.

## The agent sandbox

By default loom starts the Claude Code CLI directly on the host, with your user's file and
network access and no sandbox. The agent's process gets a short list of environment
variables, such as `PATH`, `HOME` and `USER`, and not the rest of the server's environment.

With `AGENT_SANDBOX=true` each agent runs in a Docker container as a non-root user, with all
capabilities dropped, no new privileges, limits on memory, processors and process count, the
run's checkout and its git mirror as the mounts, and traffic through a proxy you run. It
needs three steps:

1. Build the image with
   `docker build -t loom-agent-sandbox:latest -f deploy/agent-sandbox/Dockerfile deploy/agent-sandbox`.
2. Set `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`).
3. Run an HTTP proxy at `AGENT_SANDBOX_PROXY` (default `http://host.docker.internal:3128`).

If the runtime or the image is missing, the run is held and does not fall back to the host.
The sandbox is built and unit-tested and has had no live run.
