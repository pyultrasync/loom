# Quick start: your first merged pull request

Start here once a loom server is running and you can sign in to it. If that is not
true yet, follow [the setup document](SETUP.md) first, through its verification
section.

**First: register your own GitHub sign-in app.** The loom server does not start without
one. Register a GitHub OAuth app as [setup section 2c](SETUP.md#2c-github-oauth-app)
describes, with the callback `http://localhost:5757/auth/callback`, and put its client id
and client secret in your environment file as `GITHUB_CLIENT_ID` and
`GITHUB_CLIENT_SECRET`. Without them the server stops at once with
`GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET are required`. The app costs nothing and needs
only your GitHub account.

**Open loom at `http://localhost:5757`, not `http://127.0.0.1:5757`.** The sign-in callback is on
`localhost`, and the browser keeps the sign-in check per address, so starting at `127.0.0.1` ends
in `oauth state mismatch`. A link that points at `127.0.0.1` has the same problem: change it to
`localhost` before you open it. After you sign in, loom shows its home page, not the page the link
named; open the link again to reach that run.

You will give loom one small change to make on a GitHub repository you own, approve
it, and end with a merged pull request. The agents use your Claude subscription
allowance. On 29 December 2026, one full run of one small change, on a repository of our
own, went from Approve on the run page to a merged pull request of the approved commit.

## Steps

1. **Pick and clone a repository.** Use a GitHub repository you can push to. It needs a
   `README.md`, a branch named `main`, and settings that allow squash merging into
   `main` without a required review. Clone it outside the loom checkout and leave the
   clone on `main` with no local changes:

   ```
   git clone https://github.com/OWNER/REPO.git /absolute/path/to/REPO
   ```

2. **Get your loom user id.** Sign in at <http://localhost:5757/ui/> with the GitHub
   account that can push to that repository. Then open
   <http://localhost:5757/api/me> and copy the `id` value.
   If you are the only person who has signed in to this server, you can leave `user_id`
   out of the brief. Otherwise a missing or unknown id is refused before any planning.

3. **Write the brief.** Save this as `/absolute/path/to/brief.json`, outside the clone,
   and replace the `repo`, `checkout` and `user_id` values with your own:

   ```json
   {
     "goal": "Add a short Getting started section to README.md that says what this repository is for.",
     "constraints": [
       "Exactly one issue.",
       "Change only README.md."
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

   The use case gets a scenario command during planning, and after the merge a later
   server pass runs it on the merged commit and writes a proof file naming what merged and
   which commands ran. A brief with no `use_cases` gets neither.

4. **Choose what agents may do.** Agents follow your own Claude Code permission settings,
   and ordinary settings refuse file edits and commands, so the build stops. To change that,
   set `AGENT_PERMISSION_MODE` in the `.env` of the loom checkout and restart the server.
   `acceptEdits` allows file edits but still refuses most commands; `bypassPermissions`
   allows both. The risk: a wider mode lets agents edit files and run commands on your
   machine without asking you. While the setting is blank, loom passes nothing. It applies
   in and out of the container sandbox. The choice is yours.

5. **Start the work.** Run this from the root of the loom checkout, the same one the
   server runs from:

   ```
   uv run python -m loom.plan run-program --brief /absolute/path/to/brief.json
   ```

   The command plans the change, hands it to the running server and follows it.
   While it follows, it prints one line when a run is first seen and one each time that
   run's status changes, naming the issue, the run and the status.

6. **Wait for the command to stop.** With the default settings it ends with
   `final state: held for approval` and exit status 3. That is expected: loom is waiting
   for you, and the server keeps the work. Do not run the command with `--brief` again:
   that plans the work a second time. The line starting with `next step:` is the command
   that follows this same program after you approve it, and each `run page:` line after
   it is the address of a run waiting for your approval. For any other final state, read
   the `reason:` line.

7. **Approve the change.** Open <http://localhost:5757/runs>, open the newest run,
   read what it reports and press **Approve**. The pull request does not exist yet; loom
   opens it only after the approval. If the page shows **Answer escalation** instead,
   type your answer and press that button, then come back when the run waits again.
   Pressing the button returns you to the run's page. Then follow the program from the root
   of the loom checkout, with the id from the `next step:` line:

   ```
   uv run python -m loom.plan run-program --program PROGRAM_ID
   ```

   This only watches; it plans and starts nothing. loom opens the pull request, waits for
   the repository's checks and merges it, and the command ends with
   `final state: finished` and a `pull request:` line. If the commit changed after the
   approval, or the page could not show the change, the command ends as held once more
   and its reason names the gate `merge_policy_hold`. Read the run page, press
   **Approve** again and run the same follow command again.

8. **Confirm the merge.** On GitHub, open your repository's pull requests and select the
   closed ones. The newest one has a title starting with `loom:` and is marked
   **Merged**. Your new README section is on `main`.

## If your server approves by itself

When `SHIP_APPROVAL` is set to `auto`, loom asks for no approval, so skip step 7.
The command keeps following until it prints `final state: finished` and a
`pull request:` line naming the merged pull request.

For the settings behind the approvals and the full list of exit statuses, see sections 6
and 7 of [the setup document](SETUP.md).
