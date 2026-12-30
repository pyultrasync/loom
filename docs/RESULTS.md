# Results

The evidence behind the [README](../README.md): what one live run recorded, what was measured
and what it does not show. What loom does at each step is in [Capabilities and
limits](CAPABILITIES-AND-LIMITS.md#steps-in-detail).

## Approval record excerpt

The one live run of the approval path so far was on 29 December 2026 (times in UTC), on a small
Python command line repository of ours. The brief asked for a `--version` flag with a test,
plus a cleanup: one unused import removed and two stale tests renamed and corrected. It
declared three use cases. In the excerpts here and under [Proof file](#proof-file), identifiers
and the repository name are replaced by words in capitals and the package name is replaced by
PACKAGE; nothing else is changed.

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

## Proof file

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

## Measured results

One live run of the approval path, on 29 December 2026. The repository is private, so its
pull request is not linked.

| Step | Measured (UTC) |
| --- | --- |
| Wait | By 04:54:36, on the commit shown, which was the worktree head and branch tip. |
| Approve | Recorded at 05:03:33. A second signal at 05:03:35 was recorded as already applied. |
| Check before the push | 05:04:55 to 05:05:14: the version command, `ruff check .` and the full `pytest` (188 passed), all exit 0, with no repair round. |
| Push and CI | Pull request opened at 05:05:22 with the approved commit as its head; its one check passed at 05:05:44. |
| Merge | 05:05:56, 2 minutes 23 seconds after the approval. |
| Proof | A later server pass ran the three use case commands on the merged commit, all exit 0. |

## What these results do not show

- One small change on one repository, by the people who wrote loom.
- **The CI pass adds nothing here.** That repository's CI file hides command failures. The
  evidence is the three commands loom ran before the push and again after the merge.
- No repair round ran and no commit changed after the approval, so the path where loom asks
  again was not exercised.
- An earlier run there failed before the push on findings already on `main`, so this brief
  included the cleanup. The times are no promise. The agent sandbox was off.
- **The run used other settings than the defaults.** It used the Plane board, with the server
  set to `SHIP_APPROVAL=auto` and the wait set by the brief's own approval policy, so the
  default board and approval setting were not exercised.
- Nobody has tried the quick start on a fresh machine.
- loom has also merged small changes in runs without an owner approval, mostly on practice
  repositories; this page gives no results for them.
