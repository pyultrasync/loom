from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

B55_ZERO_READER = "B55: env-registry knob has zero code readers"
B55_COHERENCE = "B55: declared knob value disagrees with deploy artifact"
B55_UNDECLARED_READER = "B55: config.py reads a knob the env-registry does not declare"
_ENV_READERS = frozenset({"_env", "_env_int", "_env_int_or_none", "_env_float"})
_HP_KNOB = {"--host": "SERVER_HOST", "--port": "SERVER_PORT"}


def registry_knobs(registry_path: Path) -> dict[str, dict]:
    """Parse the knobs: mapping. Missing file OR empty/absent knobs -> {} (degenerate: non-crash)."""
    if not registry_path.exists():
        return {}
    data = yaml.safe_load(registry_path.read_text()) or {}
    return dict(data.get("knobs") or {})


def package_env_readers(pkg_root: Path) -> set[str]:
    """Every env-name-shaped token appearing as a QUOTED string literal in any *.py under pkg_root.
    Census scope is the package only: tests/ (not under pkg_root) and the *.yaml registries (not .py)
    are excluded by construction, so a knob counts as read only when live code names it (risk-note #4).
    Deterministic exact-name match on quoted uppercase tokens, no free-text heuristic."""
    names: set[str] = set()
    if not pkg_root.exists():
        return names
    pat = re.compile(r'["\']([A-Z][A-Z0-9_]+)["\']')
    for py in pkg_root.rglob("*.py"):
        names.update(pat.findall(py.read_text()))
    return names


def zero_reader_failures(knobs: dict, readers: set[str]) -> list[str]:
    return [f"{B55_ZERO_READER}: {name}" for name in sorted(knobs) if name not in readers]


def _flag_values(tokens: list[str]):
    for i, t in enumerate(tokens):
        if t in _HP_KNOB and i + 1 < len(tokens):
            yield _HP_KNOB[t], re.sub(r"<[^>]*>", "", tokens[i + 1])


def deploy_host_port_values(catalog_path: Path, plist_dir: Path) -> list[tuple[str, str, str]]:
    """(source, knob, value) triples for every --host/--port embedded in catalog service start
    commands and launchd plist ProgramArguments. Missing catalog / no start / missing plist dir ->
    that source contributes nothing (degenerate: non-crash)."""
    out: list[tuple[str, str, str]] = []
    if catalog_path.exists():
        cat = yaml.safe_load(catalog_path.read_text()) or {}
        for name, svc in (cat.get("services") or {}).items():
            for knob, val in _flag_values(str(svc.get("start", "")).split()):
                out.append((f"catalog:{name}", knob, val))
    if plist_dir.exists():
        for plist in sorted(plist_dir.glob("*.plist")):
            for knob, val in _flag_values(plist.read_text().split()):
                out.append((f"plist:{plist.name}", knob, val))
    return out


def coherence_failures(knobs: dict, deploy_values: list[tuple[str, str, str]]) -> list[str]:
    fails = []
    for source, knob, value in deploy_values:
        declared = (knobs.get(knob) or {}).get("default")
        if declared is not None and str(declared) != str(value):
            fails.append(
                f"{B55_COHERENCE}: {knob} env-registry default {declared!r} != {source} {value!r}"
            )
    return fails


def config_env_reads(config_path: Path) -> set[str]:
    """Every knob name config.py reads via an _env*() helper — the first string-literal
    arg to _env/_env_int/_env_int_or_none/_env_float. Deterministic AST walk; no import,
    no os.environ touch. config.py is the SINGLE module permitted to read os.environ
    (config.py docstring), so this is the whole code-read knob set. Missing file -> set()
    (degenerate: non-crash)."""
    names: set[str] = set()
    if not config_path.exists():
        return names
    tree = ast.parse(config_path.read_text())
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _ENV_READERS
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            names.add(node.args[0].value)
    return names


def undeclared_reader_failures(reads: set[str], knobs: dict) -> list[str]:
    """A knob config.py reads that the registry does not declare surfaces by name; a fully
    declared read knob is never named. Exact-name set membership, sorted (deterministic)."""
    return [f"{B55_UNDECLARED_READER}: {name}" for name in sorted(reads) if name not in knobs]


def undeclared_reader_report(root: Path) -> list[str]:
    """Standalone doctor report: every knob config.py reads that env-registry.yaml does not
    declare. Deliberately NOT part of run_config_coherence's must-be-empty gate — the repo
    carries a real read-but-undeclared gap today and registration is a separate decision
    (out of scope). Degenerate missing files -> [] via the callees."""
    reads = config_env_reads(root / "loom" / "config.py")
    knobs = registry_knobs(root / "env-registry.yaml")
    return undeclared_reader_failures(reads, knobs)


def run_config_coherence(root: Path) -> list[str]:
    """Combined B55 sweep over a repo root; [] == coherent. Consumed by catalog-doctor.sh and gated
    in CI by tests/test_config_doctor.py."""
    knobs = registry_knobs(root / "env-registry.yaml")
    readers = package_env_readers(root / "loom")
    deploy = deploy_host_port_values(root / "catalog.yaml", root / "deploy" / "launchd")
    return zero_reader_failures(knobs, readers) + coherence_failures(knobs, deploy)


VAULT_EMPTY_WARNING = "vault-empty: active user has zero vaulted rows while secrets-class knobs are declared"


def secret_knob_names(knobs: dict) -> list[str]:
    """Sorted names of secrets-class knobs (secret: true) in the registry mapping.
    No secret knobs -> [] (degenerate: non-crash)."""
    return sorted(n for n, spec in knobs.items() if (spec or {}).get("secret") is True)


def vault_emptiness_warnings(knobs: dict, engine, *, now: float) -> list[str]:
    """WARNING (never a hard failure) per active user owning zero UserSecret rows while the
    registry declares secrets-class knobs. 'Active' == a live (non-expired) AuthSession
    (offboarding revokes sessions via revoke_user_sessions, so offboarded users are excluded).
    No secret knobs / no active users / absent DB tables -> [] (degenerate: non-crash)."""
    declared = secret_knob_names(knobs)
    if not declared:
        return []
    from sqlalchemy.exc import SQLAlchemyError
    from sqlmodel import Session as DBSession
    from sqlmodel import select

    from loom.storage import AuthSession, UserSecret

    try:
        with DBSession(engine) as db:
            active = sorted({
                s.user_id
                for s in db.exec(select(AuthSession).where(AuthSession.expires_ts > now)).all()
            })
            warnings = []
            for user_id in active:
                rows = db.exec(select(UserSecret).where(UserSecret.user_id == user_id)).all()
                if not rows:
                    warnings.append(
                        f"{VAULT_EMPTY_WARNING}: {user_id} (declared: {', '.join(declared)})"
                    )
            return warnings
    except SQLAlchemyError:
        return []
