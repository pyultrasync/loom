"""B30 slice — refuses NEWLY declared dependency names that are near misses of a well-known name.

Always on, no setting; no network, no lockfiles. A dependency name the build declares that was
not declared at the run's base sha, and that is one edit (or one delimiter difference) away from
a curated well-known package name, is a near miss. Unparseable manifests are SKIPPED loudly with
a typed ``dependency_guard_manifest_skipped`` event, never raised into the run.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from loom.core.events import (
    event_dependency_guard_manifest_skipped,
    event_dependency_registry_unknown,
    event_dependency_registry_unreachable,
    event_dependency_too_young_refused,
)
from loom.workspace.git import GitError, run_git

#: Curated well-known PyPI names, already PEP 503-normalized.
PYPI_WELL_KNOWN: frozenset[str] = frozenset({
    "requests", "urllib3", "certifi", "charset-normalizer", "idna", "numpy", "pandas",
    "scipy", "scapy", "matplotlib", "scikit-learn", "django", "flask", "fastapi",
    "starlette", "uvicorn", "gunicorn", "httpx", "httpcore", "aiohttp", "pydantic",
    "pydantic-core", "sqlalchemy", "sqlmodel", "alembic", "psycopg2", "psycopg2-binary",
    "pymysql", "redis", "celery", "boto3", "botocore", "pyyaml", "jinja2", "markupsafe",
    "click", "typer", "rich", "colorama", "python-dotenv", "python-dateutil", "setuptools",
    "wheel", "packaging", "attrs", "cryptography", "pyopenssl", "paramiko", "pillow", "lxml",
    "beautifulsoup4", "selenium", "pytest", "pytest-cov", "pytest-mock", "pytest-xdist",
    "pytest-timeout", "pytest-asyncio", "coverage", "black", "flake8", "isort", "pylint",
    "openai", "anthropic", "langchain", "langgraph", "langgraph-checkpoint-sqlite", "authlib",
    "datastar-py", "protobuf", "grpcio", "tensorflow", "torch", "transformers", "networkx",
    "websockets", "tomli", "filelock", "platformdirs", "virtualenv", "poetry", "hatchling",
})

#: Curated well-known npm names (lowercase).
NPM_WELL_KNOWN: frozenset[str] = frozenset({
    "react", "react-dom", "preact", "express", "lodash", "axios", "moment", "typescript",
    "webpack", "@babel/core", "eslint", "prettier", "jest", "mocha", "chalk", "commander",
    "yargs", "dotenv", "debug", "uuid", "socket.io", "mongoose", "nodemon", "ts-node", "tslib",
    "rxjs", "underscore", "request", "bluebird", "classnames", "styled-components",
    "tailwindcss", "postcss", "autoprefixer", "svelte", "rollup", "esbuild", "jquery",
    "@types/node",
})

_MIN_WELL_KNOWN_LEN = 5
_PEP508_NAME = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_NPM_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")


class ManifestParseError(ValueError):
    """A dependency manifest could not be parsed."""


@dataclass(frozen=True)
class NearMiss:
    manifest: str
    declared: str
    resembles: str


class NearMissDependencyError(RuntimeError):
    """One or more newly declared dependencies are near misses of well-known names."""

    def __init__(self, near_misses: list[NearMiss]) -> None:
        self.near_misses = near_misses
        super().__init__("; ".join(
            f"{m.manifest}: newly declared dependency {m.declared!r} is a near miss of "
            f"well-known {m.resembles!r}" for m in near_misses))

    def as_detail(self) -> list[dict[str, str]]:
        return [{"manifest": m.manifest, "declared": m.declared, "resembles": m.resembles}
                for m in self.near_misses]


#: Minimum age, in days, of a newly declared dependency's FIRST release on its public registry.
#: Fixed at 14 days: one constant, no setting (planted packages are typically days old).
MIN_DEPENDENCY_AGE_DAYS: int = 14
_SECONDS_PER_DAY = 86400.0
#: Single bounded attempt per lookup: no retries, no backoff, no cache.
_REGISTRY_TIMEOUT_SEC = 10.0
_REGISTRY_URLS: dict[str, str] = {
    "pypi": "https://pypi.org/pypi/{name}/json",
    "npm": "https://registry.npmjs.org/{name}",
}


class RegistryUnknownPackage(LookupError):
    """The registry reports the name as unknown (or lists no dated release). Report only."""


class RegistryUnreachable(RuntimeError):
    """The registry could not be reached (timeout, connection error, non-success). Report only."""


#: (ecosystem, normalized name) -> first-release POSIX timestamp; raises the two errors above.
RegistryLookup = Callable[[str, str], float]


@dataclass(frozen=True)
class NewDependency:
    manifest: str
    ecosystem: str
    declared: str


@dataclass(frozen=True)
class TooYoung:
    manifest: str
    ecosystem: str
    declared: str
    age_days: int


class TooYoungDependencyError(RuntimeError):
    """One or more newly declared dependencies were first released < MIN_DEPENDENCY_AGE_DAYS ago."""

    def __init__(self, too_young: list[TooYoung]) -> None:
        self.too_young = too_young
        super().__init__("; ".join(
            f"{m.manifest}: newly declared dependency {m.declared!r} was first released "
            f"{m.age_days} day(s) ago, younger than the {MIN_DEPENDENCY_AGE_DAYS}-day minimum"
            for m in too_young))

    def as_detail(self) -> list[dict[str, Any]]:
        return [{"manifest": m.manifest, "ecosystem": m.ecosystem, "declared": m.declared,
                 "age_days": m.age_days} for m in self.too_young]


def manifest_ecosystem(rel_path: str) -> str | None:
    """Manifest kind by exact basename tests (no regex on paths)."""
    basename = rel_path.rsplit("/", 1)[-1]
    if basename == "pyproject.toml":
        return "pypi"
    if basename == "package.json":
        return "npm"
    if basename.startswith("requirements") and basename.endswith(".txt"):
        return "pypi"
    return None


def normalize(name: str, ecosystem: str) -> str:
    if ecosystem == "pypi":
        return re.sub(r"[-_.]+", "-", name).lower()
    return name.lower()


def _pep508_name(spec: str) -> str | None:
    m = _PEP508_NAME.match(spec)
    return m.group(1) if m else None


def _pyproject_names(text: str) -> set[str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestParseError(f"pyproject.toml: {exc}") from exc
    lists: list[Any] = []
    project = data.get("project")
    if isinstance(project, dict):
        lists.append(project.get("dependencies"))
        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            lists.extend(optional.values())
    groups = data.get("dependency-groups")
    if isinstance(groups, dict):
        lists.extend(groups.values())
    names: set[str] = set()
    for entries in lists:
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, str):
                continue  # e.g. {include-group = "..."}
            name = _pep508_name(entry)
            if name is not None:
                names.add(name)
    return names


def _requirements_names(text: str) -> set[str]:
    names: set[str] = set()
    for raw in text.splitlines():
        line = raw
        if line.lstrip().startswith("#"):
            continue
        idx = line.find(" #")
        if idx != -1:
            line = line[:idx]
        line = line.strip()
        if line.endswith("\\"):
            line = line[:-1].strip()
        if not line or line.startswith("-") or "://" in line:
            continue
        if line.startswith((".", "/")):
            continue
        name = _pep508_name(line)
        if name is not None:
            names.add(name)
    return names


def _package_json_names(text: str) -> set[str]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestParseError(f"package.json: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestParseError("package.json: top level is not an object")
    names: set[str] = set()
    for section in _NPM_SECTIONS:
        block = data.get(section)
        if isinstance(block, dict):
            names.update(str(k) for k in block)
    return names


def declared_names(text: str, rel_path: str) -> frozenset[str]:
    """RAW (unnormalized) dependency names declared by one manifest's text."""
    basename = rel_path.rsplit("/", 1)[-1]
    if basename == "pyproject.toml":
        return frozenset(_pyproject_names(text))
    if basename == "package.json":
        return frozenset(_package_json_names(text))
    if basename.startswith("requirements") and basename.endswith(".txt"):
        return frozenset(_requirements_names(text))
    return frozenset()


def _osa_distance(a: str, b: str) -> int:
    """Optimal-string-alignment Damerau-Levenshtein distance (all edits cost 1)."""
    la, lb = len(a), len(b)
    d = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        d[i][0] = i
    for j in range(lb + 1):
        d[0][j] = j
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[la][lb]


def _strip_delims(s: str) -> str:
    return s.replace("-", "").replace("_", "").replace(".", "")


def resembles(name: str, ecosystem: str) -> str | None:
    """The well-known name ``name`` is a near miss of, or None (exact well-known never flags)."""
    n = normalize(name, ecosystem)
    well = PYPI_WELL_KNOWN if ecosystem == "pypi" else NPM_WELL_KNOWN
    if n in well:
        return None
    for w in sorted(well):
        if len(w) < _MIN_WELL_KNOWN_LEN:
            continue
        if _osa_distance(n, w) == 1 or _strip_delims(n) == _strip_delims(w):
            return w
    return None


def near_miss_additions(base_text: str | None, post_text: str, rel_path: str) -> list[NearMiss]:
    """PURE: near-miss names declared in ``post_text`` but not in ``base_text``.

    ``base_text`` None means the manifest is absent at base (every name is new).
    ManifestParseError propagates."""
    eco = manifest_ecosystem(rel_path)
    if eco is None:
        return []
    base: set[str] = (
        {normalize(x, eco) for x in declared_names(base_text, rel_path)}
        if base_text is not None else set())
    out: list[NearMiss] = []
    for raw in sorted(declared_names(post_text, rel_path)):
        if normalize(raw, eco) in base:
            continue
        hit = resembles(raw, eco)
        if hit:
            out.append(NearMiss(rel_path, raw, hit))
    return out


def newly_declared(base_text: str | None, post_text: str, rel_path: str) -> list[str]:
    """PURE: sorted RAW names declared in ``post_text`` whose normalized form is not declared in
    ``base_text`` (None = absent at base). Same set near_miss_additions judges.
    ManifestParseError propagates."""
    eco = manifest_ecosystem(rel_path)
    if eco is None:
        return []
    base: set[str] = (
        {normalize(x, eco) for x in declared_names(base_text, rel_path)}
        if base_text is not None else set())
    return [raw for raw in sorted(declared_names(post_text, rel_path))
            if normalize(raw, eco) not in base]


def near_misses_among(new: list[NewDependency]) -> list[NearMiss]:
    """Near misses among already-derived new dependencies (order preserved)."""
    out: list[NearMiss] = []
    for dep in new:
        hit = resembles(dep.declared, dep.ecosystem)
        if hit:
            out.append(NearMiss(dep.manifest, dep.declared, hit))
    return out


def _error_text(exc: Exception, ws_path: str) -> str:
    """Skip-event error text with the workspace's absolute path elided, so the ledger row is
    identical for the same failure in any workspace location."""
    return str(exc).replace(ws_path, "<workspace>")[:500]


def workspace_new_dependencies(ws_path: str, base_sha: str, *,
                               emit: Callable[[str, dict[str, Any]], None]
                               ) -> list[NewDependency]:
    """Dependencies newly declared in the workspace vs ``base_sha``, one walk.

    Every unjudgeable input (unresolvable base, failed listing, unparseable manifest) emits
    exactly one ``dependency_guard_manifest_skipped`` event and is skipped."""
    if not base_sha:
        emit(event_dependency_guard_manifest_skipped,
             {"manifest": "*", "side": "base", "reason": "base_unresolved", "error": ""})
        return []
    try:
        run_git(["-C", ws_path, "rev-parse", "--verify", f"{base_sha}^{{commit}}"])
    except GitError as exc:
        emit(event_dependency_guard_manifest_skipped,
             {"manifest": "*", "side": "base", "reason": "base_unresolved",
              "error": _error_text(exc, ws_path)})
        return []
    try:
        listing = run_git(
            ["-C", ws_path, "ls-files", "--cached", "--others", "--exclude-standard"]
        ).stdout.splitlines()
    except GitError as exc:
        emit(event_dependency_guard_manifest_skipped,
             {"manifest": "*", "side": "post", "reason": "listing_failed",
              "error": _error_text(exc, ws_path)})
        return []
    out: list[NewDependency] = []
    for rel in sorted(set(listing)):
        eco = manifest_ecosystem(rel)
        if eco is None:
            continue
        post_path = Path(ws_path) / rel
        if not post_path.is_file():
            continue
        try:
            base_text: str | None = run_git(
                ["-C", ws_path, "show", f"{base_sha}:{rel}"]).stdout
        except GitError:
            base_text = None  # absent at base: every name is new
        try:
            post_text = post_path.read_text(encoding="utf-8")
            out.extend(NewDependency(rel, eco, raw)
                       for raw in newly_declared(base_text, post_text, rel))
        except (ManifestParseError, UnicodeDecodeError) as exc:
            emit(event_dependency_guard_manifest_skipped,
                 {"manifest": rel, "side": "post_or_base", "reason": "unparseable",
                  "error": _error_text(exc, ws_path)})
            continue
    return out


def workspace_near_misses(ws_path: str, base_sha: str, *,
                          emit: Callable[[str, dict[str, Any]], None]) -> list[NearMiss]:
    """Near-miss dependencies newly declared in the workspace vs ``base_sha``.

    Every unjudgeable input (unresolvable base, failed listing, unparseable manifest) emits
    exactly one ``dependency_guard_manifest_skipped`` event and is skipped."""
    return near_misses_among(workspace_new_dependencies(ws_path, base_sha, emit=emit))


def _parse_ts(text: object) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _first_release_from_payload(ecosystem: str, payload: object) -> float | None:
    """First-release POSIX timestamp from a registry JSON payload, or None when none is dated.
    pypi: min upload_time_iso_8601 over every file of every release; npm: time.created."""
    if not isinstance(payload, dict):
        return None
    if ecosystem == "pypi":
        releases = payload.get("releases")
        if not isinstance(releases, dict):
            return None
        stamps = [ts for files in releases.values() if isinstance(files, list)
                  for f in files if isinstance(f, dict)
                  if (ts := _parse_ts(f.get("upload_time_iso_8601"))) is not None]
        return min(stamps) if stamps else None
    if ecosystem == "npm":
        times = payload.get("time")
        return _parse_ts(times.get("created")) if isinstance(times, dict) else None
    return None


def default_registry_lookup(ecosystem: str, name: str, *,
                            transport: httpx.BaseTransport | None = None) -> float:
    """REAL network lookup (used only when no fake is injected): one bounded-timeout GET.
    200 -> first-release timestamp; 404 or no dated release -> RegistryUnknownPackage;
    any other status, transport error or non-JSON body -> RegistryUnreachable."""
    template = _REGISTRY_URLS.get(ecosystem)
    if template is None:
        raise RegistryUnknownPackage(f"unsupported_ecosystem:{ecosystem}")
    url = template.format(name=quote(name, safe="@"))
    try:
        with httpx.Client(transport=transport, timeout=_REGISTRY_TIMEOUT_SEC,
                          follow_redirects=True) as client:
            resp = client.get(url)
    except httpx.HTTPError as exc:
        raise RegistryUnreachable(f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code == 404:
        raise RegistryUnknownPackage("not_found")
    if resp.status_code != 200:
        raise RegistryUnreachable(f"http_{resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise RegistryUnreachable(f"invalid_json: {exc}") from exc
    first = _first_release_from_payload(ecosystem, payload)
    if first is None:
        raise RegistryUnknownPackage("no_release_dates")
    return first


def too_young_among(new: list[NewDependency], *, lookup: RegistryLookup, now: float,
                    emit: Callable[[str, dict[str, Any]], None]) -> list[TooYoung]:
    """Look up each NEW dependency once per (ecosystem, normalized name). First release younger
    than MIN_DEPENDENCY_AGE_DAYS (read at call time) -> ONE dependency_too_young_refused event and
    a TooYoung entry. Unknown -> dependency_registry_unknown; unreachable ->
    dependency_registry_unreachable; neither refuses."""
    out: list[TooYoung] = []
    seen: set[tuple[str, str]] = set()
    for dep in new:
        key = (dep.ecosystem, normalize(dep.declared, dep.ecosystem))
        if key in seen:
            continue
        seen.add(key)
        base = {"manifest": dep.manifest, "ecosystem": dep.ecosystem, "package": dep.declared}
        try:
            first = lookup(*key)
        except RegistryUnknownPackage as exc:
            emit(event_dependency_registry_unknown, {**base, "reason": str(exc)})
            continue
        except RegistryUnreachable as exc:
            emit(event_dependency_registry_unreachable, {**base, "error": str(exc)[:500]})
            continue
        age_sec = now - first
        if age_sec < MIN_DEPENDENCY_AGE_DAYS * _SECONDS_PER_DAY:
            age_days = max(0, int(age_sec // _SECONDS_PER_DAY))
            emit(event_dependency_too_young_refused,
                 {**base, "age_days": age_days, "min_age_days": MIN_DEPENDENCY_AGE_DAYS})
            out.append(TooYoung(dep.manifest, dep.ecosystem, dep.declared, age_days))
    return out
