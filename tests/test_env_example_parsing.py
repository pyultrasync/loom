"""`.env.example` must parse to the values it appears to declare.

Ported from the predecessor (PR #111) after the same defect was found here: a key
with an EMPTY value and a trailing comment —

    LOOM_SECRET_KEY=          # openssl rand -hex 32 ...

— parses under python-dotenv as the literal comment string, not as "". In
the predecessor this made `gh` send a comment as a bearer token (401 on every
credential preflight). Here it was worse in kind: `LOOM_SECRET_KEY` would have
become a constant committed in the repo, and the vault's Fernet key is a raw
sha256 of that value — a public, guessable key that is long enough to pass the
entropy-length check in loom/auth/vault.py.

Rule: a comment for an intentionally-empty key goes on its OWN line above it.
"""

from pathlib import Path

import pytest
from dotenv import dotenv_values

pytestmark = pytest.mark.unit

ENV_EXAMPLE = Path(__file__).resolve().parent.parent / ".env.example"

# Keys that ship blank and MUST parse blank — every one is a credential.
BLANK_BY_DESIGN = (
    "PLANE_API_TOKEN",
    "PLANE_WEBHOOK_SECRET",
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "LOOM_SECRET_KEY",
)


def test_no_value_is_actually_a_comment():
    poisoned = {
        key: value
        for key, value in dotenv_values(ENV_EXAMPLE).items()
        if value and value.lstrip().startswith("#")
    }
    assert not poisoned, (
        "these keys parse to their trailing comment instead of a value — move the "
        f"comment to its own line above the key: {poisoned}"
    )


@pytest.mark.parametrize("key", BLANK_BY_DESIGN)
def test_credentials_parse_blank(key):
    value = dotenv_values(ENV_EXAMPLE)[key]
    assert value == "", f"{key} must parse to the empty string, got {value!r}"


def test_secret_key_placeholder_would_not_pass_the_vault_entropy_floor():
    """Defense in depth: even if the template regressed, the shipped placeholder
    must never be a usable vault key."""
    from loom.auth.vault import validate_secret_key

    with pytest.raises(ValueError):
        validate_secret_key(dotenv_values(ENV_EXAMPLE)["LOOM_SECRET_KEY"])


def test_valued_keys_keep_their_value_without_the_comment():
    values = dotenv_values(ENV_EXAMPLE)
    assert values["ISOLATION"] == "worktree"  # not 'worktree  # worktree | clone'
    assert values["SHIP_APPROVAL"] == "plane"
    assert values["COOKIE_SECURE"] == "true"


def test_board_backend_blank_default_is_local_in_template_and_registry(tmp_path):
    """SIMULATION.md E14: the template ships BOARD_BACKEND blank, the registry records default local, and blank resolves to local."""
    import yaml

    from loom.board_backend import resolve_board_backend
    from loom.core.events import EventLedger

    assert dotenv_values(ENV_EXAMPLE)["BOARD_BACKEND"] == ""
    registry = yaml.safe_load((ENV_EXAMPLE.parent / "env-registry.yaml").read_text())
    assert registry["knobs"]["BOARD_BACKEND"]["default"] == "local"
    assert resolve_board_backend("", EventLedger(tmp_path / "e.jsonl"), run_id="r") == registry["knobs"]["BOARD_BACKEND"]["default"]


PROGRAM_SWITCHES_DEFAULT_ON = (
    ("COMPLETION_ATTEMPT_REDISPATCH_STALE", "completion_attempt_redispatch_stale"),
    ("PROGRAM_ADVANCE_NONBLOCKING", "program_advance_nonblocking"),
    ("PROGRAM_IDENTIFIER_UNIQUE", "program_identifier_unique"),
    ("PROGRAM_SAVE_RETRY_ADOPT", "program_save_retry_adopt"),
)


@pytest.mark.parametrize(("key", "attr"), PROGRAM_SWITCHES_DEFAULT_ON)
def test_program_switch_default_on_in_template_registry_and_code(key, attr, monkeypatch):
    """SIMULATION.md E14: template ships the switch blank, registry records default true, unset resolves on."""
    import yaml

    from loom.config import Config

    assert dotenv_values(ENV_EXAMPLE)[key] == ""
    registry = yaml.safe_load((ENV_EXAMPLE.parent / "env-registry.yaml").read_text())
    assert registry["knobs"][key]["default"] is True
    monkeypatch.delenv(key, raising=False)
    assert getattr(Config(), attr) is True
    monkeypatch.setenv(key, "")
    assert getattr(Config(), attr) is True
    monkeypatch.setenv(key, "off")
    assert getattr(Config(), attr) is False
