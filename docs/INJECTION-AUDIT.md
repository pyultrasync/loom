# Injection Audit — loom-inject-exclude-by-construction

## 1. Workspace prep (`loom/workspace/worktrees.py`)

Injection site exists: `add_worktree` writes loom machinery files into every
run/build workspace it creates.  Exclude-by-construction applied: immediately
after `git worktree add` succeeds, the three exact injected path strings are
appended verbatim to `<worktree>/.git/info/exclude`:

- `loom_injected_env.json`
- `loom_injected_credentials.env`
- `loom_injected_material/`

Branch taken: **fixed** (exclude-by-construction append added at injection site).

## 2. Config propagation (`loom/config.py`)

No write into run/build workspaces found.  `config.py` is read-only at workspace
boundaries — it exposes `Config` fields consumed by callers; it does not open or
write any file inside a run workspace.  A module-level note records this finding.

Branch taken: **no-seam** (no write found; note added to module docstring).

## 3. Credential/material provisioning (`loom/core/graph.py`)

No write of credentials or material files directly into run/build workspaces found
in `graph.py`.  Provisioning is read-only at workspace boundaries — credentials are
passed as env-injection arguments to `run_agent()`, not written as files into the
checked-out workspace tree.  A module-level note records this finding.

Branch taken: **no-seam** (no write found; note added to module docstring).

## 4. Conclusion

One injection seam found and fixed (worktrees.py `add_worktree`).
Two candidate seams audited with no write found (config.py, graph.py).

The exclude-by-construction invariant is regression-locked by `tests/test_workspace_worktree.py::test_injected_files_excluded_from_diff`.

## 5. Locked-env provisioning (`loom/workspace/env_provision.py`, always on)

Injection site: `provision_locked_env` installs the target repo's locked env into
`<workspace>/.venv`. Exclude-by-construction: BEFORE the install, `ENV_EXCLUDE_LINE`
(`.venv/`, derived from `ENV_DIR`) is appended to the path `git rev-parse --git-path
info/exclude` resolves (the common dir for worktrees, `.git/info/exclude` for clones).
An unwritable exclude refuses the install (typed `workspace_env_provision_failed`,
reason `exclude_unwritable`). Regression-locked by
`tests/test_workspace_env_provision.py`.
