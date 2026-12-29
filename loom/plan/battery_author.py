"""B60 battery-authoring plan-CLI stage: author + red-verify per-use-case scenarios.

Runs inside `python -m loom.plan run` AFTER the ProgramBrief loads and BEFORE
run_planning (loom/plan/__main__.py). For each brief UseCase it drives the SAME
injectable model transport the planner uses with a typed, schema-validated response
contract (AuthoredScenario — B49f prompt discipline: the scenario-file contract is
stated verbatim in the prompt; model output is never free-text parsed), writes one
executable scenario file under battery/<program>/, then RED-verifies each authored
scenario against the target-repo checkout by reusing the shipped pilot runner
(loom.battery.scenario.run_scenario, consumed as-is). A scenario that reports GREEN
before any implementation exists violates the P42 red-green identity rule and raises a
loud, classified RedGateError naming the offending file and use-case id — never a
silent skip. Missing checkout/program config is an ENVIRONMENT-class block, not a pass
(failure taxonomy).
"""

from __future__ import annotations

import ast
import importlib.util
import posixpath
import subprocess
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from loom.battery.authoring_gate import (
    declared_command_tokens,
    normalize_declared_commands,
    scan_declared_programs,
    scan_scenario_source,
)
from loom.battery.command_runner import run_declared_command
from loom.battery.scenario import Scenario, ScenarioResult, run_scenario
from loom.config import config
from loom.core.events import (
    EventLedger,
    event_battery_author_command_evidence_requested,
    event_battery_binding_name_dropped,
    event_battery_checkout_provisioned,
    event_battery_declared_command_missing,
    event_battery_declared_commands_normalized,
    event_battery_declared_commands_recorded,
    event_battery_declared_commands_unavailable,
    event_battery_existing_selector_unreadable,
    event_battery_library_binding_refused,
    event_battery_library_test_bound,
    event_battery_scenario_reauthored,
    event_battery_scenario_tests_emitted,
    event_grounding_gate_reauthor,
    event_red_gate_reauthor,
)
from loom.gate2.evidence import _exclude_from_census
from loom.jsonrepair import extract_balanced_json
from loom.plan.contracts import ProgramBrief, UseCase
from loom.plan.pipeline import Transport
from loom.plan.shape_prompt import render_shape_rules
from loom.workspace.git import run_git

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

_AUTHOR_RETRIES = 1  # bounded one re-ask on a validation failure (mirrors pipeline._PARSE_RETRIES).

#: (scenario_file, checkout_path) -> typed red/green row. The pilot's real shape
#: (loom.battery.scenario.run_scenario) — tests inject a fake of THIS shape.
Verifier = Callable[[Path, Path], ScenarioResult]


#: battery-verify-timeout-typed-knob: run a Verifier under a hard seconds limit,
#: raising subprocess.TimeoutExpired on exceed. Tests inject a fake of THIS shape to
#: trigger the timeout instantly (injectable-waits).
RunVerify = Callable[[Verifier, Path, Path, float], ScenarioResult]


#: (checkout_path, repo_url) -> None. Provision a target-repo checkout absent at battery-
#: authoring bootstrap. Tests inject a fake of THIS shape (create the dir / raise / no-op)
#: to exercise the apply-once-then-escalate remedy hermetically.
Provisioner = Callable[[Path, str], None]


def _default_provision(checkout_path: Path, repo_url: str) -> None:
    """Production provisioner: shallow-clone the target repo into the configured checkout
    path through loom's ONE git seam. run_git raises GitError on failure, captured by
    _ensure_checkout as escalation evidence (apply-once-then-escalate)."""
    run_git(["clone", "--depth", "1", repo_url, str(checkout_path)])


class AuthoredScenario(BaseModel):
    """Typed model response for one authored scenario (B49f: schema-validated, never
    free-text parsed). `module_source` is the full executable scenario-file body.
    `declared_commands` lists the exact command lines `check` runs against the target, e.g.
    "greet Ada"; optional, normalized at the boundary."""

    model_config = ConfigDict(extra="forbid")

    use_case_id: str
    scenario_id: str
    theme: str
    module_source: str
    declared_commands: list[str] = Field(default_factory=list)
    _declared_normalized: bool = PrivateAttr(default=False)

    @field_validator("declared_commands", mode="before")
    @classmethod
    def _normalize_declared(cls, value: object) -> object:
        return normalize_declared_commands(value)

    @model_validator(mode="wrap")
    @classmethod
    def _track_declared_normalization(cls, data: Any, handler: Any) -> AuthoredScenario:
        raw = data.get("declared_commands", []) if isinstance(data, dict) else []
        model = handler(data)
        model._declared_normalized = raw != model.declared_commands
        return model


class BatteryStageError(Exception):
    """Base for a loud battery-stage block — run_planning is never reached."""


class BatteryEnvironmentError(BatteryStageError):
    """ENVIRONMENT-class block: the stage cannot run because its checkout/program
    config is absent — never silently skipped, never blamed on the work."""


class RedGateError(BatteryStageError):
    """P42 red-green identity block: an authored scenario reported GREEN pre-build."""


class AuthoringGateError(BatteryStageError):
    """Behavior-not-text block: an authored scenario reads the target's *.py/*.html
    files as text without executing a target entrypoint (source-grep token-pinning,
    program 3452da34 failure class) — run_planning is never reached."""


class DeclaredCommandGateError(AuthoringGateError):
    """battery-author-declared-commands: an authored scenario's code never invokes a program
    it declared in declared_commands (BATTERY_DECLARED_COMMANDS_GATE on). Typed fields carry
    the refusal; run_planning is never reached."""

    def __init__(self, *, scenario_file: str, use_case_id: str,
                 missing_programs: tuple[str, ...], reason: str) -> None:
        self.scenario_file = scenario_file
        self.use_case_id = use_case_id
        self.missing_programs = missing_programs
        self.reason = reason
        super().__init__(
            f"battery authoring gate: scenario file {scenario_file} for use case "
            f"{use_case_id!r} refused by the declared-commands gate: {reason} — "
            f"run_planning not reached"
        )


class RedVerifyInfraError(BatteryStageError):
    """Red-verify refusal: an authored scenario's RED is an INFRASTRUCTURE failure
    (target could not be imported / command not found / permission denied), not a
    behavioural red — an invalid, never-can-turn-green scenario, refused loud rather
    than laundered as a passing red-verify. run_planning is never reached."""


#: (needle, reason) infra-failure shapes matched against a red-verify exception's text
#: (str(exc)). Pinned to REAL CPython error strings, not assumed substrings:
#: ModuleNotFoundError -> "No module named X"; missing command/interpreter ->
#: "[Errno 2] No such file or directory"; PermissionError -> "[Errno 13] Permission denied".
_INFRA_FAILURE_SHAPES: tuple[tuple[str, str], ...] = (
    ("No module named", "the target could not be imported (ModuleNotFoundError)"),
    ("No such file or directory", "the command was not found (FileNotFoundError)"),
    ("Permission denied", "the command was not executable (PermissionError)"),
)


def _classify_infra_failure(text: str) -> str | None:
    """Return the infra-failure reason when `text` (a red-verify exception's str) matches a
    known import / command-not-found / permission shape, else None. Empty or whitespace
    text is NEVER classified as infra (degenerate case: cannot prove the red is
    non-behavioural); an unmatched shape returns None so the caller fails loud."""
    if not text.strip():
        return None
    for needle, reason in _INFRA_FAILURE_SHAPES:
        if needle in text:
            return reason
    return None


class BatteryIdentityError(BatteryStageError):
    """Identity block: an authored SCENARIO.program_id is not the brief's program slug,
    or scenario_id is not the use case's id. The satisfied-probe keys on
    scenario_id == use_case.id and resolves the battery dir by program slug, so a
    mismatch makes a built program un-provable — a loud block, never run_planning."""


class BatteryTargetError(BatteryStageError):
    """Behavior-target block: an authored scenario runs `python -m <pkg>` for a package
    absent from the target checkout's discovered entry points (a guessed package name).
    Its RED would be an infra failure, not a behavior signal (2026-09-05
    red-for-the-wrong-reason class) — run_planning is never reached."""


class BatteryVerifyTimeoutError(BatteryStageError):
    """battery-verify-timeout-typed-knob: an authored scenario's red-verify exceeded the
    configured BATTERY_VERIFY_TIMEOUT_SEC limit (a legitimately slow full-suite scenario),
    converted to a TYPED stage failure carrying the scenario file, use-case id, and the
    numeric limit on typed fields (no-silent-seams) — never an unhandled
    subprocess.TimeoutExpired crash, never an auto-retry. run_planning is never reached."""

    def __init__(self, *, scenario_file: str, use_case_id: str, limit_sec: float) -> None:
        self.scenario_file = scenario_file
        self.use_case_id = use_case_id
        self.limit_sec = limit_sec
        super().__init__(
            f"battery red-verify: scenario file {scenario_file} for use case "
            f"{use_case_id!r} exceeded the {limit_sec}s BATTERY_VERIFY_TIMEOUT_SEC limit "
            f"(a legitimately slow scenario) — a typed timeout block, not a crash; "
            f"run_planning not reached"
        )


LIBRARY_NO_TEST_PROGRAM = "library_target_no_test_program"
LIBRARY_FOREIGN_PROGRAM = "library_scenario_foreign_program"
LIBRARY_NO_SELECTOR = "library_scenario_no_selector"
LIBRARY_SHELL_LAUNCH = "library_scenario_shell_launch"
LIBRARY_UNREADABLE_LAUNCH = "library_scenario_unreadable_launch"
LIBRARY_DIRECT_LAUNCH = "library_scenario_direct_launch"
LIBRARY_DIRECTORY_SELECTOR = "library_scenario_directory_selector"
LIBRARY_FILE_ONLY_SELECTOR = "library_scenario_file_only_selector"
LIBRARY_MULTIPLE_TESTS = "library_scenario_multiple_tests"
LIBRARY_REPEATED_TEST = "library_scenario_repeated_test"
_LIBRARY_REAUTHOR_REASON = "library_binding_undeclared"
_LIBRARY_TEST_PROGRAM = "pytest"


class LibraryBindingError(BatteryStageError):
    """library-battery-test-program-binding (BATTERY_LIBRARY_TEST_BINDING on + brief
    library_deliverable): a target naming no test program, or a scenario invoking a program
    other than it / carrying no selector. Typed fields carry the refusal; run_planning is
    never reached."""

    def __init__(self, *, scenario_file: str, use_case_id: str, reason: str,
                 detail: str) -> None:
        self.scenario_file = scenario_file
        self.use_case_id = use_case_id
        self.reason = reason
        self.detail = detail
        super().__init__(
            f"battery library binding refused ({reason}): scenario file {scenario_file!r} "
            f"use case {use_case_id!r}: {detail} — run_planning not reached"
        )


class LibraryTestBinding(BaseModel):
    """Typed library binding: the target's test program + one non-empty selector per
    declared command."""

    model_config = ConfigDict(extra="forbid")

    test_program: str
    selectors: list[str]


SCENARIO_FILE_CONTRACT = (
    render_shape_rules(AuthoredScenario, title="AUTHORED SCENARIO") + "\n"
    "`module_source` is the FULL Python source of ONE executable battery scenario "
    "file. It MUST define exactly a module-level `SCENARIO`:\n"
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id=..., scenario_id=..., theme=..., "
    "check=lambda path: <observable outcome check>)\n"
    "`check(path)` receives the target-repo checkout Path and returns True ONLY when "
    "the use case's expected observable holds. It MUST return False (RED) against the "
    "current pre-implementation checkout: a scenario that passes before the work is "
    "built violates the red-green identity rule and is rejected.\n"
    "BEHAVIOR NOT TEXT — `check` MUST exercise the target by executing an entrypoint: "
    "invoke its CLI as a subprocess against the checkout, or import its app factory and "
    "assert on the output (rendered HTML, CLI stdout/stderr, exit codes). It MUST NOT "
    "read the target's *.py or *.html files as text and grep/regex them for tokens; a "
    "scenario that globs source or templates and pattern-matches their contents without "
    "running an entrypoint is rejected by the authoring gate (source-grep token-pinning)."
)


_COMMAND_EVIDENCE_INSTRUCTION = (
    "\n\nCOMMAND EVIDENCE — `check` MUST return "
    "`ScenarioOutcome(passed=<bool>, exit_code=<the command's return code>, "
    "output=<its captured stdout and stderr>)` (from loom.battery.scenario import "
    "ScenarioOutcome) instead of a bare bool: run the command with "
    "subprocess.run(..., capture_output=True) so a RED carries the exit code and "
    "captured output of the command it ran."
)


_DECLARED_COMMANDS_INSTRUCTION = (
    "\n\nDECLARED COMMANDS — set `declared_commands` to the exact command line(s) `check` "
    "runs against the target, one string per command, program first (e.g. \"greet Ada\"). "
    "Every declared program MUST appear by name as a string literal in module_source "
    "(e.g. subprocess.run([\"greet\", \"Ada\"]) or shutil.which(\"greet\")); a scenario "
    "that never invokes a declared program is rejected by the authoring gate."
)


_DECLARED_RUNNER_INSTRUCTION = (
    "\n\nDECLARED COMMAND RUNNER — run every declared command ONLY through loom's "
    f"runner: `from {run_declared_command.__module__} import "
    f"{run_declared_command.__name__}` then `{run_declared_command.__name__}(path, "
    "\"<program>\", \"<arg>\", ...)` with the program name and each argument as separate "
    f"string literals (e.g. {run_declared_command.__name__}(path, \"greet\", \"Ada\")). It "
    "resolves the program inside the checkout only and returns a ScenarioOutcome whose "
    "exit_code and output you assert on; never search for the program with shutil.which "
    "or the host PATH."
)


def _discover_entrypoints(checkout_path: Path) -> frozenset[str]:
    """Deterministically read the target checkout's real invocation surface from its
    pyproject.toml: [project.scripts] keys, [tool.hatch.build.targets.wheel].packages,
    and the normalized [project].name. Missing/unparseable pyproject yields an EMPTY set
    — the target gate then does not fire (never a false reject). tomllib parse only."""
    pyproject = Path(checkout_path) / "pyproject.toml"
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return frozenset()
    project = data.get("project") or {}
    tokens: set[str] = set()
    scripts = project.get("scripts")
    if isinstance(scripts, dict):
        tokens.update(str(k) for k in scripts)
    name = project.get("name")
    if isinstance(name, str) and name.strip():
        tokens.add(name.strip().replace("-", "_"))
    tool = data.get("tool") or {}
    wheel = ((((tool.get("hatch") or {}).get("build") or {}).get("targets") or {})
             .get("wheel") or {})
    pkgs = wheel.get("packages")
    if isinstance(pkgs, list):
        tokens.update(str(p).split("/")[-1] for p in pkgs if isinstance(p, str))
    return frozenset(t for t in tokens if t)


def _discover_test_program(checkout_path: Path) -> tuple[str | None, str]:
    """(test_program, miss_reason) for a library target: 'pytest' iff `pytest.ini` is a file
    or pyproject [tool.pytest.ini_options] is a table. Misses: 'pyproject_absent',
    'pyproject_unreadable' (OSError/UnicodeDecodeError/TOMLDecodeError), 'no_pytest_config'
    (incl. an empty pyproject). tomllib + is_file only."""
    root = Path(checkout_path)
    if (root / "pytest.ini").is_file():
        return _LIBRARY_TEST_PROGRAM, ""
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return None, "pyproject_absent"
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None, "pyproject_unreadable"
    ini = ((data.get("tool") or {}).get("pytest") or {}).get("ini_options")
    if isinstance(ini, dict):
        return _LIBRARY_TEST_PROGRAM, ""
    return None, "no_pytest_config"


_PHANTOM_NAME_REASON = "no_module_or_package_in_checkout"


def _phantom_project_name(checkout_path: Path) -> str | None:
    """BATTERY_BINDING_DROP_PHANTOM_NAME: the normalized [project].name token that
    _discover_entrypoints adds, iff it is NOT also a [project.scripts] key or wheel package
    basename AND no module/package of that exact token exists in the checkout
    (`<t>.py`, `<t>/__init__.py` or `<t>/__main__.py`, at the root or under src/).
    None otherwise, including a missing/unparseable pyproject. tomllib + is_file only."""
    pyproject = Path(checkout_path) / "pyproject.toml"
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    project = data.get("project") or {}
    name = project.get("name")
    if not (isinstance(name, str) and name.strip()):
        return None
    token = name.strip().replace("-", "_")
    scripts = project.get("scripts")
    if isinstance(scripts, dict) and token in {str(k) for k in scripts}:
        return None
    tool = data.get("tool") or {}
    wheel = ((((tool.get("hatch") or {}).get("build") or {}).get("targets") or {})
             .get("wheel") or {})
    pkgs = wheel.get("packages")
    if isinstance(pkgs, list) and token in {
            str(p).split("/")[-1] for p in pkgs if isinstance(p, str)}:
        return None
    for base in (Path(checkout_path), Path(checkout_path) / "src"):
        if ((base / f"{token}.py").is_file() or (base / token / "__init__.py").is_file()
                or (base / token / "__main__.py").is_file()):
            return None
    return token


def _is_interpreter_token(node: ast.AST) -> bool:
    """True when `node` is a captured python-interpreter argv token: `sys.executable`
    (Attribute with attr 'executable'), a 'python'/'python3' string literal or a path
    ending in one, or a local Name bound to the interpreter ('python'/'python3'). Pinned
    to the shapes real battery scenarios capture (battery/.../scenario_02_sc-cli-twin-
    status-parity.py uses `sys.executable`; the other scenario uses a `python = sys.executable`
    local and literal 'python'), not an assumed shape."""
    if isinstance(node, ast.Attribute):
        return node.attr == "executable"
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.rsplit("/", 1)[-1] in {"python", "python3"}
    if isinstance(node, ast.Name):
        return node.id in {"python", "python3"}
    return False


def _invoked_modules(source: str) -> set[str]:
    """Top-level package of every `python -m <module>` the scenario runs as a subprocess,
    from the parsed AST: for each list literal, a \"-m\" string constant that IMMEDIATELY
    FOLLOWS a python-interpreter token (sys.executable, a 'python'/'python3' literal or
    path, or a local bound to one) marks the NEXT element as the module. A '-m' not
    preceded by an interpreter (e.g. pytest's `-m <marker>` selection, or '-m' as the
    first argv token) is NOT a module invocation. Deterministic AST walk, no substring
    scan."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    mods: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.List):
            continue
        elts = node.elts
        for i in range(1, len(elts) - 1):
            prev, e, nxt = elts[i - 1], elts[i], elts[i + 1]
            if (isinstance(e, ast.Constant) and e.value == "-m"
                    and isinstance(nxt, ast.Constant) and isinstance(nxt.value, str)
                    and _is_interpreter_token(prev)):
                mods.add(nxt.value.split(".")[0])
    return mods


def _argv_programs(source: str) -> set[str]:
    """Programs a scenario runs, from the AST: the 2nd positional str literal of a
    run_declared_command(...) call, and argv[0] str literal (non-interpreter) of a list passed
    as 1st arg to a call named run/Popen/check_output/check_call/call. SyntaxError -> empty."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    progs: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        a = node.args
        if (name == run_declared_command.__name__ and len(a) >= 2
                and isinstance(a[1], ast.Constant) and isinstance(a[1].value, str)):
            progs.add(a[1].value)
        elif (name in {"run", "Popen", "check_output", "check_call", "call"} and a
                and isinstance(a[0], ast.List) and a[0].elts
                and isinstance(a[0].elts[0], ast.Constant)
                and isinstance(a[0].elts[0].value, str)
                and not _is_interpreter_token(a[0].elts[0])):
            progs.add(a[0].elts[0].value)
    return progs


_LAUNCH_FUNCS = frozenset({"run", "Popen", "check_output", "check_call", "call"})
_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_RESOLVE_HOPS = 4

#: name -> every (value, binder) binding made directly in one scope; value is the right-hand
#: side of a single-Name `x = v` / `x: T = v`, else None.
_Bindings = dict[str, list[tuple[ast.AST | None, ast.AST]]]


def _scope_bindings(scope: ast.AST) -> _Bindings:
    """Every name binding made directly in `scope` (nested def/lambda/class bodies excluded).
    Only a single-Name `x = v` / `x: T = v` carries a value; a parameter, import, def, or
    loop/with/unpack/augmented target binds with value None (never resolvable)."""
    simple: dict[int, ast.AST] = {}
    out: _Bindings = {}
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            simple[id(node.targets[0])] = node.value
        elif (isinstance(node, ast.AnnAssign) and node.value is not None
              and isinstance(node.target, ast.Name)):
            simple[id(node.target)] = node.value
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            out.setdefault(node.id, []).append((simple.get(id(node)), node))
        elif isinstance(node, ast.arg):
            out.setdefault(node.arg, []).append((None, node))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                out.setdefault((alias.asname or alias.name).split(".")[0], []).append(
                    (None, node))
        elif isinstance(node, (*_SCOPE_NODES, ast.ClassDef)):
            if not isinstance(node, ast.Lambda):
                out.setdefault(node.name, []).append((None, node))
            continue
        stack.extend(ast.iter_child_nodes(node))
    return out


def _resolve_name(node: ast.AST, scope_b: _Bindings, module_b: _Bindings) -> ast.AST | None:
    """Follow a Name through at most _RESOLVE_HOPS single simple bindings (innermost scope
    first, else module scope); a non-Name node returns as-is. None when the name is unbound,
    rebound, or bound by anything but `x = v`."""
    for _ in range(_RESOLVE_HOPS):
        if not isinstance(node, ast.Name):
            return node
        binds = scope_b.get(node.id) or module_b.get(node.id) or []
        if len(binds) != 1 or binds[0][0] is None:
            return None
        node = binds[0][0]
    return None if isinstance(node, ast.Name) else node


def _const_str(node: ast.AST | None) -> str | None:
    """The value of a str literal node, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _argv_program(elts: list[ast.expr], scope_b: _Bindings,
                  module_b: _Bindings) -> str | None:
    """The program an argv list launches: argv[0]; for a python-interpreter argv[0], the
    top-level module after '-m', else argv[1] (a script or flag). None when unresolvable."""
    vals = [None if isinstance(e, ast.Starred) else _resolve_name(e, scope_b, module_b)
            for e in elts[:3]]
    if not vals:
        return None
    if _is_interpreter_token(elts[0]) or (vals[0] is not None
                                          and _is_interpreter_token(vals[0])):
        rest = [_const_str(v) for v in vals[1:]]
        if rest[:1] == ["-m"]:
            return rest[1].split(".")[0] if len(rest) == 2 and rest[1] else None
        return rest[0] if rest else None
    return _const_str(vals[0])


def _resolve_launches(source: str, *, direct: list[str] | None = None,
                      ) -> tuple[set[str], list[str], list[str]]:
    """Switch-on library gate launch scan, static (source only, never executed). For every
    subprocess.<run|Popen|check_output|check_call|call> call (via `import subprocess [as x]`
    or `from subprocess import ...`) and every run_declared_command(...) call, resolve the
    launched program from literal argv, a module-level constant, or one simple same-scope
    `x = v` binding. Returns (programs, shell_launches, unreadable_launches), the latter two
    as 'line N: <call>: why' strings; a source that does not parse is one unreadable entry.
    When `direct` is given, every subprocess-family launch (any call that is not
    run_declared_command) appends its 'line N: <call>' location to it."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return set(), [], [f"line {exc.lineno}: scenario source does not parse"]
    parents: dict[int, ast.AST] = {}
    aliases: set[str] = set()
    from_imports: set[str] = set()
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
        if isinstance(node, ast.Import):
            aliases |= {a.asname or a.name for a in node.names if a.name == "subprocess"}
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            from_imports |= {a.asname or a.name for a in node.names if a.name in _LAUNCH_FUNCS}
    module_b = _scope_bindings(tree)
    cache: dict[int, _Bindings] = {id(tree): module_b}
    programs: set[str] = set()
    shell: list[str] = []
    unreadable: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        scope = parents.get(id(node))
        while scope is not None and not isinstance(scope, _SCOPE_NODES):
            scope = parents.get(id(scope))
        scope = scope or tree
        if id(scope) not in cache:
            cache[id(scope)] = _scope_bindings(scope)
        scope_b = cache[id(scope)]
        f = node.func
        fname = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        where = f"line {node.lineno}: {fname}"
        if fname == run_declared_command.__name__:
            prog = _const_str(_resolve_name(node.args[1], scope_b, module_b)
                              if len(node.args) >= 2 else None)
            if prog is None:
                unreadable.append(f"{where}: program argument not statically resolvable")
            else:
                programs.add(prog)
            continue
        launch = (isinstance(f, ast.Attribute) and f.attr in _LAUNCH_FUNCS
                  and isinstance(f.value, ast.Name) and f.value.id in aliases) or (
            isinstance(f, ast.Name) and f.id in from_imports
            and all(isinstance(b, ast.ImportFrom)
                    for _, b in scope_b.get(f.id) or module_b.get(f.id) or []))
        if not launch:
            continue
        if direct is not None:
            direct.append(where)
        kw = {k.arg: k.value for k in node.keywords if k.arg is not None}
        if "shell" in kw:
            flag = _resolve_name(kw["shell"], scope_b, module_b)
            if not (isinstance(flag, ast.Constant) and isinstance(flag.value, bool)):
                unreadable.append(f"{where}: shell= not statically resolvable")
                continue
            if flag.value:
                shell.append(f"{where}: shell=True")
                continue
        argv = node.args[0] if node.args else kw.get("args")
        resolved = None if argv is None else _resolve_name(argv, scope_b, module_b)
        if _const_str(resolved) is not None:
            shell.append(f"{where}: string command")
        elif isinstance(resolved, (ast.List, ast.Tuple)):
            prog = _argv_program(resolved.elts, scope_b, module_b)
            if prog is None:
                unreadable.append(f"{where}: argv program not statically resolvable")
            else:
                programs.add(prog)
        else:
            unreadable.append(f"{where}: argv not a statically resolvable list")
    return programs, shell, unreadable


_PYTEST_VALUE_FLAGS = frozenset({
    "-k", "-m", "-p", "-c", "-o", "-n", "-W", "--maxfail", "--deselect", "--ignore",
    "--ignore-glob", "--rootdir", "--confcutdir", "--basetemp", "--junitxml", "--tb",
    "--durations", "--dist", "--import-mode", "--override-ini", "--log-level",
})


def _has_selector(args: list[str]) -> bool:
    """True when declared test-program args carry at least one selector: a positional token
    (not a `-` flag, not the value consumed by a _PYTEST_VALUE_FLAGS flag) whose path part
    (before any `::`) ends in `.py` or contains `/` — a test file, a directory under the
    tests root, or a `path::name` node-id. Shape only; never checks disk."""
    skip = False
    for tok in args:
        if skip:
            skip = False
            continue
        if tok.startswith("-"):
            skip = tok in _PYTEST_VALUE_FLAGS
            continue
        path = tok.split("::", 1)[0]
        if path.endswith(".py") or "/" in path:
            return True
    return False


def _positional_selectors(args: list[str]) -> list[str]:
    """library-scenario-selector-names-one-test: the positional tokens of declared test-program
    args (same skip rule as _has_selector: `-` flags and the value a _PYTEST_VALUE_FLAGS flag
    consumes are not selectors)."""
    out: list[str] = []
    skip = False
    for tok in args:
        if skip:
            skip = False
            continue
        if tok.startswith("-"):
            skip = tok in _PYTEST_VALUE_FLAGS
            continue
        out.append(tok)
    return out


def _test_key(token: str) -> str:
    """Distinctness key of a named-test node-id: path part posix-normalized (`./`, `//`,
    `a/../` collapse) and the parametrize id dropped, so cosmetic variants compare equal."""
    path, _, rest = token.partition("::")
    return f"{posixpath.normpath(path)}::{rest.split('[', 1)[0]}"


def _scenario_test_keys(commands: list[str]) -> set[str]:
    """The _test_key of every positional selector across a scenario's declared commands."""
    return {_test_key(tok) for c in commands if c
            for tok in _positional_selectors(declared_command_tokens(c)[1:])}


def _one_named_test_refusal(commands: list[str],
                            named: dict[str, str]) -> tuple[str, str] | None:
    """Switch-on narrowing: every positional selector MUST be `path.py::[Class::]test_name`.
    A path part not ending in `.py` is a directory; a missing `::` part, or a last `::` segment
    (before any `[param]`) not starting with `test`, names no test (file-only or bare class).
    The scenario MUST name exactly one test, and that test MUST NOT already be bound by an
    earlier use case in `named` (key -> use_case_id). Shape only; never checks disk."""
    for c in commands:
        if not c:
            continue
        for tok in _positional_selectors(declared_command_tokens(c)[1:]):
            path, sep, rest = tok.partition("::")
            if not path.endswith(".py"):
                return (LIBRARY_DIRECTORY_SELECTOR,
                        f"selector {tok!r} names a directory, not one 'path.py::test_name'")
            if not sep or not rest.split("[", 1)[0].split("::")[-1].startswith("test"):
                return (LIBRARY_FILE_ONLY_SELECTOR,
                        f"selector {tok!r} names no test (want 'path.py::test_name')")
    keys = sorted(_scenario_test_keys(commands))
    if len(keys) > 1:
        return LIBRARY_MULTIPLE_TESTS, f"selectors name {keys}, not exactly one test"
    if keys and keys[0] in named:
        return (LIBRARY_REPEATED_TEST,
                f"test {keys[0]!r} is already bound by use case {named[keys[0]]!r}")
    return None


def _command_test_selectors(tokens: list[str]) -> list[str]:
    """The test selectors of one command's tokens: the positional tokens after the first exact
    'pytest' token that _has_selector accepts ([] when the command does not run pytest)."""
    if _LIBRARY_TEST_PROGRAM not in tokens:
        return []
    args = tokens[tokens.index(_LIBRARY_TEST_PROGRAM) + 1:]
    return [tok for tok in _positional_selectors(args) if _has_selector([tok])]


def _source_test_selectors(source: str) -> list[str]:
    """Test selectors a scenario file on disk binds, static (AST only, never executed): every
    argv list/tuple literal and every run_declared_command(path, ...) call that runs pytest,
    each element resolved as a literal or a simple module/same-scope binding. An element that
    does not resolve contributes nothing; a source that does not parse yields []."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    parents = {id(child): node for node in ast.walk(tree)
               for child in ast.iter_child_nodes(node)}
    module_b = _scope_bindings(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            elts = node.elts
        elif isinstance(node, ast.Call) and run_declared_command.__name__ in (
                getattr(node.func, "id", None), getattr(node.func, "attr", None)):
            elts = node.args[1:]
        else:
            continue
        scope = parents.get(id(node))
        while scope is not None and not isinstance(scope, _SCOPE_NODES):
            scope = parents.get(id(scope))
        scope_b = module_b if scope is None else _scope_bindings(scope)
        found += _command_test_selectors(
            [_const_str(_resolve_name(e, scope_b, module_b)) or "" for e in elts])
    return list(dict.fromkeys(found))


def _scenario_test_selectors(scenario: AuthoredScenario) -> list[str]:
    """Test selectors an authored reply binds: from its declared_commands, else (none declared
    there) from its module_source."""
    found = [sel for c in scenario.declared_commands if c
             for sel in _command_test_selectors(declared_command_tokens(c))]
    return list(dict.fromkeys(found)) or _source_test_selectors(scenario.module_source)


def _authoring_context(constraints: list[str], siblings: dict[str, list[str]]) -> str:
    """Author-payload block: the brief's constraints verbatim, then the test selectors the
    OTHER scenarios already bind (use_case_id -> selectors). A part with nothing to state is
    omitted; '' when both are empty."""
    stated = [c for c in constraints if c.strip()]
    bound = [f"- {sel} (use case {uc_id!r})" for uc_id, sels in siblings.items() for sel in sels]
    block = ""
    if stated:
        block += (
            "\n\nBRIEF CONSTRAINTS (verbatim) — these bind the deliverable: everything your "
            "scenario requires the deliverable to contain MUST stay within them.\n"
            + "\n".join(f"- {c}" for c in stated)
        )
    if bound:
        block += (
            "\n\nTEST SELECTORS ALREADY BOUND by the other scenarios of this battery — never "
            "bind a listed test again.\n" + "\n".join(bound)
        )
    if stated and bound:
        block += (
            "\nWhen the brief constraints limit how many test files the deliverable may have, "
            "name your test inside a test file already listed above, never in a new one."
        )
    return block


def _library_binding_target(test_program: str) -> str:
    """BINDING TARGET text for the switch-on + library_deliverable path ONLY."""
    return (
        f"\nBINDING TARGET (LIBRARY) — the deliverable is a library: `check` MUST run ONLY "
        f"the target's test program {test_program!r} with a test selector, e.g. "
        f"[sys.executable, '-m', {test_program!r}, 'tests/test_x.py::test_y'], never a "
        f"packaging entry point or any other program. Set `declared_commands` to one "
        f"'{test_program} <selector>' line per command, each with a non-empty selector."
    )


def _library_runner_target(test_program: str) -> str:
    """BINDING TARGET text for library_deliverable with BATTERY_DECLARED_COMMAND_RUNNER also
    on: the runner is the only route for the test program."""
    return (
        f"\nBINDING TARGET (LIBRARY) — the deliverable is a library: `check` MUST run ONLY "
        f"the target's test program {test_program!r} with a test selector, and ONLY through "
        f"loom's runner: {run_declared_command.__name__}(path, {test_program!r}, "
        f"'tests/test_x.py::test_y'), never a subprocess launch, a packaging entry point or "
        f"any other program. Set `declared_commands` to one '{test_program} <selector>' line "
        f"per command, each with a non-empty selector."
    )


def _author_prompt(use_case: UseCase, *, program_id: str,
                   entrypoints: frozenset[str],
                   test_program: str | None = None,
                   context: str = "") -> dict[str, str]:
    """{system_brief, user_payload} pair. Binding identity (program_id, scenario_id ==
    use_case.id) and discovered entry points are stated explicitly; author_battery gates
    them post-authoring. `context` is the _authoring_context block; '' adds nothing."""
    system_brief = (
        "You are the BATTERY SCENARIO AUTHOR. Turn ONE acceptance use case into one "
        "executable battery scenario file whose check encodes the use case's expected "
        "observable outcome.\n\n" + SCENARIO_FILE_CONTRACT
    )
    if config().battery_author_report_command_evidence:
        system_brief += _COMMAND_EVIDENCE_INSTRUCTION
    if config().battery_declared_commands_gate:
        system_brief += _DECLARED_COMMANDS_INSTRUCTION
    if config().battery_declared_command_runner:
        system_brief += _DECLARED_RUNNER_INSTRUCTION
    binding = (
        f"\n\nBINDING IDENTITY — the SCENARIO you author MUST set EXACTLY "
        f"program_id={program_id!r} and scenario_id={use_case.id!r} (the satisfied-probe "
        f"keys on these; any other value makes the built program un-provable)."
    )
    if test_program is not None:
        binding += (_library_runner_target(test_program)
                    if config().battery_declared_command_runner
                    else _library_binding_target(test_program))
    elif entrypoints:
        binding += (
            f"\nBINDING TARGET — invoke the target ONLY through an entry point that exists "
            f"in the checkout: one of {sorted(entrypoints)} (e.g. `python -m <pkg>` or the "
            f"console script). Never invent a package name."
        )
    elif config().battery_binding_drop_phantom_name:
        binding += (
            "\nBINDING TARGET — no entry point exists in the checkout yet: take the "
            "command to invoke from the use case itself. Never invent a package name."
        )
    user_payload = (
        f"USE CASE:\n{use_case.model_dump_json()}{binding}{context}\n\n"
        "Produce the AuthoredScenario JSON now."
    )
    return {"system_brief": system_brief, "user_payload": user_payload}


def _load_scenario(path: Path) -> Scenario:
    """Load the module-level SCENARIO from an authored scenario file (same importlib
    loader shape as loom.battery.__main__ / loom.battery.red_record)."""
    spec = importlib.util.spec_from_file_location(f"authored_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SCENARIO


def _default_verify(scenario_file: Path, checkout_path: Path) -> ScenarioResult:
    """Production red-verifier: load the authored file and run it against the checkout
    through the shipped pilot runner (consumed as-is)."""
    return run_scenario(_load_scenario(scenario_file), checkout_path=Path(checkout_path))


def _default_run_verify(
    verify: Verifier,
    scenario_file: Path,
    checkout_path: Path,
    timeout_sec: float,
) -> ScenarioResult:
    """Run *verify* under a hard wall-clock limit.

    Uses a ``ThreadPoolExecutor`` (not ``ProcessPoolExecutor``) because the
    ``Verifier`` callable may capture a lambda/closure that is not picklable
    (e.g. the inline ``Scenario.check`` passed in tests).  On timeout the
    thread is abandoned and ``subprocess.TimeoutExpired`` is raised so callers
    get a uniform ``TimeoutError`` shape regardless of substrate.
    """
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(verify, scenario_file, checkout_path)
        try:
            return future.result(timeout=timeout_sec)
        except FuturesTimeout:
            raise subprocess.TimeoutExpired(
                cmd=str(scenario_file),
                timeout=timeout_sec,
            )


def _scenario_path(battery_dir: Path, index: int, use_case_id: str) -> Path:
    """Canonical scenario-file path for the use case at 1-based `index`, keyed on the
    brief's use_case_id (deterministic pre-model) so a re-plan finds the file it wrote
    last run and skips re-authoring. SINGLE source of the naming pattern for both the
    existence check and the write."""
    return battery_dir / f"scenario_{index:02d}_{use_case_id}.py"


def _default_emit(kind: str, detail: dict[str, Any]) -> None:
    """Production sink for the re-author divergence event: append it to loom's standard
    events ledger (no-silent-seams — the stale-artifact overwrite is always observable).
    Injectable so tests pass a spy and never touch the real ledger. run_id is the program
    slug, plan_slug the scenario file — keying the operator to the exact artifact."""
    ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    ledger.append(
        kind=kind,
        run_id=str(detail.get("program_id", "")),
        plan_slug=str(detail.get("scenario_file", "")),
        detail=detail,
    )


def _stale_existing_reason(path: Path, program_id: str, use_case_id: str) -> str | None:
    """Classify a PRE-EXISTING scenario file for in-place re-authoring. Returns
    'malformed' when it cannot be loaded/parsed to a SCENARIO (degenerate empty/corrupt/
    identity-unreadable case), 'mismatch' when its SCENARIO identity is not the
    (program_id, scenario_id) binding, else None (reuse it as-is). Deterministic: exact
    identity equality; the load exception is caught ONLY to classify, never swallowed —
    the caller re-authors and emits a typed event either way."""
    try:
        loaded = _load_scenario(path)
    except Exception:  # noqa: BLE001 — any load failure classifies as malformed
        return "malformed"
    if loaded.program_id != program_id or loaded.scenario_id != use_case_id:
        return "mismatch"
    return None


def _try_validate(raw: str) -> tuple[AuthoredScenario | None, ValidationError | None]:
    """Validate one raw body as AuthoredScenario, routing prose-prefix / EOF-truncated /
    no-JSON shapes through the shared jsonrepair pass BEFORE reporting failure (same
    wiring as loom/plan/pipeline.py:232). Returns (scenario, None) on success, (None, exc)
    on a still-invalid body carrying the validation error for the bounded re-ask."""
    try:
        return AuthoredScenario.model_validate_json(raw), None
    except ValidationError as exc:
        repaired = extract_balanced_json(raw)
        if repaired is not None and repaired != raw:
            try:
                return AuthoredScenario.model_validate_json(repaired), None
            except ValidationError:
                pass
        return None, exc


def _retry_prompt(prompt: dict[str, str], exc: ValidationError) -> dict[str, str]:
    """Compose the ONE bounded re-ask by appending the validation error to the author's
    existing user_payload — mirrors loom/plan/pipeline.py:_amended_prompt (error appended,
    fresh transport call). The system_brief schema contract is unchanged."""
    addendum = (
        "\n\nSCHEMA REPAIR — your previous response failed AuthoredScenario validation. "
        "Fix these errors and re-emit ONLY the AuthoredScenario JSON:\n" + str(exc)
    )
    return {
        "system_brief": prompt["system_brief"],
        "user_payload": prompt["user_payload"] + addendum,
    }


def _grounding_reauthor_prompt(prompt: dict[str, str], finding: str) -> dict[str, str]:
    """Append the behavior-not-text grounding-gate refusal finding to the author's
    user_payload for ONE bounded re-author round (mirrors _retry_prompt). The
    system_brief contract is unchanged; the author re-emits a scenario that fixes the
    named finding by executing a target entrypoint."""
    addendum = (
        "\n\nGROUNDING REPAIR — your previous scenario was REFUSED by the behavior-not-"
        "text authoring gate for this reason:\n" + finding + "\nRe-author so the check "
        "EXECUTES a target entrypoint (subprocess CLI or imported app factory) and "
        "asserts on its observable output instead of reading source as text. Re-emit "
        "ONLY the AuthoredScenario JSON."
    )
    return {
        "system_brief": prompt["system_brief"],
        "user_payload": prompt["user_payload"] + addendum,
    }


def _red_gate_reauthor_prompt(prompt: dict[str, str], finding: str) -> dict[str, str]:
    """Append the green-before-build (P42 red-green identity) finding to the author's
    user_payload for ONE bounded re-author round (mirrors _grounding_reauthor_prompt). The
    system_brief contract is unchanged; the author re-emits a scenario whose check asserts
    the specific not-yet-built behaviour so it is RED against the current checkout."""
    addendum = (
        "\n\nRED-GREEN REPAIR — your previous scenario was GREEN against the current "
        "pre-implementation checkout, which violates the red-green identity rule:\n"
        + finding + "\nRe-author so the check asserts the SPECIFIC observable outcome "
        "this use case adds (not yet present), making it RED now. Re-emit ONLY the "
        "AuthoredScenario JSON."
    )
    return {
        "system_brief": prompt["system_brief"],
        "user_payload": prompt["user_payload"] + addendum,
    }


def _author_one(transport: Transport, use_case: UseCase, *, program_id: str,
                entrypoints: frozenset[str],
                test_program: str | None = None,
                finding: str | None = None,
                reauthor_prompt: Callable[[dict[str, str], str], dict[str, str]]
                = _grounding_reauthor_prompt,
                context: str = "") -> AuthoredScenario:
    """Drive the transport for one AuthoredScenario with exactly ONE bounded re-ask on a
    validation failure (mirrors pipeline._PARSE_RETRIES): the retry prompt carries the
    validation error. A second failure raises BatteryStageError with the final evidence —
    the fail-loud disposition, never a third attempt, never a silent skip."""
    prompt = _author_prompt(use_case, program_id=program_id, entrypoints=entrypoints,
                            test_program=test_program, context=context)
    if finding is not None:
        prompt = reauthor_prompt(prompt, finding)
    scenario, exc, raw = None, None, ""
    for attempt in range(_AUTHOR_RETRIES + 1):
        raw = transport(prompt)
        scenario, exc = _try_validate(raw)
        if scenario is not None:
            return scenario
        if attempt < _AUTHOR_RETRIES:
            prompt = _retry_prompt(prompt, exc)
    raise BatteryStageError(
        f"battery authoring: model response for use case {use_case.id!r} failed "
        f"AuthoredScenario validation after {_AUTHOR_RETRIES} retry: {exc}; "
        f"raw sample: {raw!r}"
    ) from exc


def _track_declared(emit: Callable[[str, dict[str, Any]], None],
                    declared: dict[str, list[str]], scenario: AuthoredScenario, *,
                    program_id: str, path: Path, uc: UseCase) -> None:
    """Record the typed declaration for `uc` (switch on); one typed normalized event when
    the boundary normalizer changed the raw value."""
    declared[uc.id] = list(scenario.declared_commands)
    if scenario._declared_normalized:
        emit(event_battery_declared_commands_normalized, {
            "program_id": program_id, "scenario_file": path.name,
            "use_case_id": uc.id, "declared_commands": list(scenario.declared_commands),
        })


def _declared_gate(emit: Callable[[str, dict[str, Any]], None],
                   declared: dict[str, list[str]], source: str, *,
                   program_id: str, path: Path, uc: UseCase) -> None:
    """Switch-on declared-commands gate. A reused file (no authored declaration) emits a
    typed unavailable event and is not gated; a refusal emits the typed missing event then
    raises DeclaredCommandGateError."""
    if uc.id not in declared:
        emit(event_battery_declared_commands_unavailable, {
            "program_id": program_id, "scenario_file": path.name,
            "use_case_id": uc.id, "reason": "reused_existing_scenario",
        })
        return
    verdict = scan_declared_programs(source, declared[uc.id])
    if verdict.ok:
        return
    emit(event_battery_declared_command_missing, {
        "program_id": program_id, "scenario_file": path.name, "use_case_id": uc.id,
        "missing_programs": list(verdict.missing), "reason": verdict.reason,
    })
    raise DeclaredCommandGateError(scenario_file=path.name, use_case_id=uc.id,
                                   missing_programs=verdict.missing, reason=verdict.reason)


def _library_gate(emit: Callable[[str, dict[str, Any]], None], commands: list[str],
                  source: str, test_program: str, *, program_id: str, path: Path,
                  uc: UseCase, named: dict[str, str] | None = None) -> LibraryTestBinding:
    """Switch-on library gate: every program the scenario declares or runs (declared token 0,
    `python -m` modules, argv/runner literals, and launch programs statically resolved through
    module constants / same-scope simple variables) MUST equal test_program; a shell-string
    launch and a launch whose program cannot be statically resolved are refused with their own
    reasons; every declared command MUST carry a selector (test file path, directory or
    node-id; flags-only lines are refused). A refusal emits the typed refused event then
    raises LibraryBindingError. With BATTERY_DECLARED_COMMAND_RUNNER also on, any launch
    outside run_declared_command (including a direct interpreter launch) is refused with
    LIBRARY_DIRECT_LAUNCH. Every selector MUST then name exactly one test
    ('path.py::[Class::]test_name'): a directory, a file-only/bare-class selector, several
    tests, or a test already bound by an earlier use case in `named` is refused with
    LIBRARY_DIRECTORY_SELECTOR / LIBRARY_FILE_ONLY_SELECTOR / LIBRARY_MULTIPLE_TESTS /
    LIBRARY_REPEATED_TEST."""
    declared_progs = {declared_command_tokens(c)[0] for c in commands if c}
    direct: list[str] = []
    launched, shell, unreadable = _resolve_launches(source, direct=direct)
    foreign = sorted((declared_progs | _invoked_modules(source) | _argv_programs(source)
                      | launched) - {test_program})
    selectors = [" ".join(declared_command_tokens(c)[1:]) for c in commands if c]
    reason, detail = None, ""
    if foreign:
        reason = LIBRARY_FOREIGN_PROGRAM
        detail = f"scenario invokes {foreign}, not the test program {test_program!r}"
    elif shell:
        reason = LIBRARY_SHELL_LAUNCH
        detail = f"scenario launches through a shell {shell}; run {test_program!r} as an argv list"
    elif unreadable:
        reason = LIBRARY_UNREADABLE_LAUNCH
        detail = f"scenario launch program not statically resolvable {unreadable}"
    elif direct and config().battery_declared_command_runner:
        reason = LIBRARY_DIRECT_LAUNCH
        detail = (f"scenario launches {test_program!r} outside loom's runner {direct}; run it "
                  f"only through {run_declared_command.__name__}(path, {test_program!r}, "
                  f"'<selector>')")
    elif not selectors or not all(_has_selector(declared_command_tokens(c)[1:])
                                  for c in commands if c):
        reason = LIBRARY_NO_SELECTOR
        detail = f"declared_commands {commands!r} carry no '{test_program} <selector>' line"
    elif (narrowed := _one_named_test_refusal(commands, named or {})) is not None:
        reason, detail = narrowed
    if reason is not None:
        emit(event_battery_library_binding_refused, {
            "program_id": program_id, "scenario_file": path.name, "use_case_id": uc.id,
            "reason": reason, "detail": detail,
        })
        raise LibraryBindingError(scenario_file=path.name, use_case_id=uc.id,
                                  reason=reason, detail=detail)
    return LibraryTestBinding(test_program=test_program, selectors=selectors)


def author_battery(
    brief: ProgramBrief,
    program_id: str,
    transport: Transport,
    *,
    checkout_path: Path,
    battery_root: Path,
    verify: Verifier = _default_verify,
    run_verify: RunVerify = _default_run_verify,
    verify_timeout_sec: float | None = None,
    emit: Callable[[str, dict[str, Any]], None] = _default_emit,
) -> list[Path]:
    """Author one scenario file per brief use case under battery_root/<program_id>/, then
    RED-verify each against `checkout_path`. Returns the written paths in index order.
    Raises RedGateError (naming file + use-case id) on the first GREEN. The identity
    (program_id/scenario_id binding) and behavior-target (`python -m` entry-point) gates
    run before red-verify."""
    battery_dir = Path(battery_root) / program_id
    test_program: str | None = None
    if config().battery_library_test_binding and brief.library_deliverable:
        test_program, miss = _discover_test_program(Path(checkout_path))
        if test_program is None:
            emit(event_battery_library_binding_refused, {
                "program_id": program_id, "scenario_file": "", "use_case_id": "",
                "reason": LIBRARY_NO_TEST_PROGRAM, "detail": miss,
            })
            raise LibraryBindingError(scenario_file="", use_case_id="",
                                      reason=LIBRARY_NO_TEST_PROGRAM, detail=miss)
    entrypoints = _discover_entrypoints(Path(checkout_path))
    if config().battery_binding_drop_phantom_name:
        phantom = _phantom_project_name(Path(checkout_path))
        if phantom is not None:
            entrypoints = entrypoints - {phantom}
            emit(event_battery_binding_name_dropped, {
                "program_id": program_id,
                "dropped_name": phantom,
                "reason": _PHANTOM_NAME_REASON,
            })
    if config().battery_author_report_command_evidence:
        emit(event_battery_author_command_evidence_requested, {
            "program_id": program_id,
            "use_case_count": len(brief.use_cases),
        })
    timeout_sec = (
        config().battery_verify_timeout_sec
        if verify_timeout_sec is None
        else verify_timeout_sec
    )
    declared_on = config().battery_declared_commands_gate
    track = declared_on or test_program is not None
    declared: dict[str, list[str]] = {}
    authored: list[tuple[Path, UseCase]] = []
    named_tests: dict[str, str] = {}
    # Selectors each use case's CURRENT scenario binds, seeded from the files already on disk
    # that belong to this program, then replaced as scenarios are (re-)authored in order.
    bound_selectors: dict[str, list[str]] = {}
    stale_on_disk: dict[Path, str | None] = {}
    for i, uc in enumerate(brief.use_cases, start=1):
        path = _scenario_path(battery_dir, i, uc.id)
        if not path.exists():
            continue
        stale_on_disk[path] = _stale_existing_reason(path, program_id, uc.id)
        if stale_on_disk[path] is not None:
            continue
        bound_selectors[uc.id] = _source_test_selectors(path.read_text(encoding="utf-8"))
        if test_program is not None and not bound_selectors[uc.id]:
            emit(event_battery_existing_selector_unreadable, {
                "program_id": program_id, "scenario_file": path.name, "use_case_id": uc.id,
                "reason": "no_statically_readable_test_selector",
            })

    def _context(own: UseCase) -> str:
        return _authoring_context(brief.constraints, {
            u.id: bound_selectors.get(u.id, []) for u in brief.use_cases if u.id != own.id})

    for i, uc in enumerate(brief.use_cases, start=1):
        path = _scenario_path(battery_dir, i, uc.id)
        stale = stale_on_disk.get(path)
        if stale is None and test_program is not None and path.exists():
            stale = _LIBRARY_REAUTHOR_REASON  # a reused file carries no declared binding
        if stale is not None:
            # SELF-HEAL: a pre-existing file whose SCENARIO identity mismatches the
            # program being planned ('mismatch') or which cannot be parsed to a SCENARIO
            # ('malformed') is RE-AUTHORED in place — the divergence is a typed event,
            # never a halt and never a silent overwrite.
            emit(event_battery_scenario_reauthored, {
                "program_id": program_id,
                "scenario_file": path.name,
                "use_case_id": uc.id,
                "reason": stale,
            })
        if not path.exists() or stale is not None:
            # REUSE: an existing red-verified MATCHING file skips model authoring
            # entirely (existence + identity match is the reuse signal). Absent OR stale
            # drives the transport, with exactly one bounded validation re-ask.
            scenario = _author_one(transport, uc, program_id=program_id,
                                   entrypoints=entrypoints, test_program=test_program,
                                   context=_context(uc))
            bound_selectors[uc.id] = _scenario_test_selectors(scenario)
            battery_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(scenario.module_source, encoding="utf-8")
            if track:
                _track_declared(emit, declared, scenario, program_id=program_id, path=path,
                                uc=uc)
        authored.append((path, uc))

    max_rounds = config().battery_grounding_reauthor_max
    red_max = config().battery_red_reauthor_max
    for path, uc in authored:
        rounds = 0
        while True:
            source = path.read_text(encoding="utf-8")
            verdict = scan_scenario_source(source)
            if verdict.ok:
                break
            if rounds >= max_rounds:
                raise AuthoringGateError(
                    f"battery authoring gate: scenario file {path.name} for use case "
                    f"{uc.id!r} violates the behavior-not-text doctrine after {rounds} "
                    f"grounding re-author round(s): {verdict.reason} — run_planning not "
                    f"reached"
                )
            emit(event_grounding_gate_reauthor, {
                "program_id": program_id,
                "scenario_file": path.name,
                "use_case_id": uc.id,
                "round": rounds + 1,
                "finding": verdict.reason,
            })
            scenario = _author_one(transport, uc, program_id=program_id,
                                   entrypoints=entrypoints, finding=verdict.reason,
                                   test_program=test_program, context=_context(uc))
            bound_selectors[uc.id] = _scenario_test_selectors(scenario)
            battery_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(scenario.module_source, encoding="utf-8")
            if track:
                _track_declared(emit, declared, scenario, program_id=program_id, path=path,
                                uc=uc)
            rounds += 1
        if declared_on:
            _declared_gate(emit, declared, source, program_id=program_id, path=path, uc=uc)
        if test_program is not None:
            _library_gate(emit, declared.get(uc.id, []), source, test_program,
                          program_id=program_id, path=path, uc=uc, named=named_tests)
        unknown = ({m for m in _invoked_modules(source) if m not in entrypoints}
                   if test_program is None else set())
        if entrypoints and unknown:
            raise BatteryTargetError(
                f"battery authoring: scenario file {path.name} for use case {uc.id!r} "
                f"runs `python -m` module(s) {sorted(unknown)} absent from the target "
                f"checkout entry points {sorted(entrypoints)} (guessed package) — "
                f"run_planning not reached"
            )
        loaded = _load_scenario(path)
        if loaded.program_id != program_id or loaded.scenario_id != uc.id:
            raise BatteryIdentityError(
                f"battery authoring: scenario file {path.name} SCENARIO identity "
                f"(program_id={loaded.program_id!r}, scenario_id={loaded.scenario_id!r}) "
                f"!= binding (program_id={program_id!r}, scenario_id={uc.id!r}); the "
                f"satisfied-probe cannot key on it — run_planning not reached"
            )
        red_rounds = 0
        while True:
            try:
                result = run_verify(verify, path, Path(checkout_path), timeout_sec)
            except subprocess.TimeoutExpired:
                raise BatteryVerifyTimeoutError(
                    scenario_file=path.name,
                    use_case_id=uc.id,
                    limit_sec=timeout_sec,
                )
            except Exception as exc:  # classify at the gate boundary; re-raise the rest loud
                reason = _classify_infra_failure(str(exc))
                if reason is None:
                    raise
                raise RedVerifyInfraError(
                    f"battery red-verify: scenario file {path.name} for use case {uc.id!r} "
                    f"is RED only because {reason} — an invalid, never-can-turn-green "
                    f"scenario, refused (not a passing red-verify); run_planning not reached"
                ) from exc
            if result.status != "green":
                break
            finding = (
                f"scenario file {path.name} for use case {uc.id!r} returned GREEN against "
                f"the current pre-implementation checkout, but a battery scenario MUST be "
                f"RED before the work is built (P42 red-green identity). Re-author the "
                f"check so it asserts the SPECIFIC observable outcome this use case adds — "
                f"which does NOT hold yet — so it is RED now and turns GREEN only once the "
                f"work ships."
            )
            if red_rounds >= red_max:
                raise RedGateError(
                    f"battery red-verify: scenario file {path.name} for use case {uc.id!r} "
                    f"still reported GREEN pre-implementation after {red_rounds} bounded "
                    f"re-author round(s) (P42 red-green identity: already built or "
                    f"fictional) — escalated to the operator; run_planning not reached"
                )
            emit(event_red_gate_reauthor, {
                "program_id": program_id,
                "scenario_file": path.name,
                "use_case_id": uc.id,
                "round": red_rounds + 1,
                "finding": finding,
            })
            scenario = _author_one(transport, uc, program_id=program_id,
                                   entrypoints=entrypoints, finding=finding,
                                   reauthor_prompt=_red_gate_reauthor_prompt,
                                   test_program=test_program, context=_context(uc))
            bound_selectors[uc.id] = _scenario_test_selectors(scenario)
            battery_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(scenario.module_source, encoding="utf-8")
            if track:
                _track_declared(emit, declared, scenario, program_id=program_id, path=path,
                                uc=uc)
            red_rounds += 1
        if test_program is not None:
            bound = _library_gate(emit, declared.get(uc.id, []),
                                  path.read_text(encoding="utf-8"), test_program,
                                  program_id=program_id, path=path, uc=uc,
                                  named=named_tests)
            emit(event_battery_library_test_bound, {
                "program_id": program_id, "scenario_file": path.name, "use_case_id": uc.id,
                "test_program": bound.test_program, "selectors": list(bound.selectors),
            })
            for key in _scenario_test_keys(declared.get(uc.id, [])):
                named_tests[key] = uc.id
        if declared_on and uc.id in declared:
            emit(event_battery_declared_commands_recorded, {
                "program_id": program_id, "scenario_file": path.name,
                "use_case_id": uc.id, "declared_commands": list(declared[uc.id]),
            })
    return [p for p, _ in authored]


def _ensure_checkout(
    checkout: str,
    *,
    repo_url: object,
    program_id: str,
    provision: Provisioner,
    emit: Callable[[str, dict[str, Any]], None],
) -> Path:
    """Resolve the target-repo checkout, SELF-PROVISIONING it exactly ONCE when the
    configured path is absent (self-provision-battery-checkout). An existing directory is
    returned untouched. An absent directory with a configured repo is provisioned once —
    the remedy emitting event_battery_checkout_provisioned BEFORE any escalation — then
    re-checked; a still-missing checkout OR a provision failure is a loud
    BatteryEnvironmentError carrying the captured evidence, never retried, never a silent
    skip. A missing repo leaves nothing to provision and blocks loud."""
    checkout_path = Path(checkout)
    if checkout_path.is_dir():
        return checkout_path
    if not isinstance(repo_url, str) or not repo_url.strip():
        raise BatteryEnvironmentError(
            f"battery authoring: target-repo checkout {checkout!r} is absent and "
            f"config_answers has no 'repo' to provision it from — an environment "
            f"failure, never a passed gate"
        )
    failure: str | None = None
    try:
        provision(checkout_path, repo_url)
    except Exception as exc:  # noqa: BLE001 — capture provision evidence for escalation
        failure = f"{type(exc).__name__}: {exc}"
    emit(event_battery_checkout_provisioned, {
        "program_id": program_id,
        "checkout": checkout,
        "repo": repo_url,
        "failure": failure,
    })
    if failure is not None or not checkout_path.is_dir():
        raise BatteryEnvironmentError(
            f"battery authoring: self-provision of the absent target-repo checkout "
            f"{checkout!r} did not yield a directory after one attempt "
            f"(failure={failure!r}) — an environment failure escalated to the operator, "
            f"never retried unbounded"
        )
    return checkout_path


def _discover_testpaths(checkout_path: Path) -> str:
    """First entry of the target checkout's [tool.pytest.ini_options].testpaths (resolved
    against the ACTUAL checkout, planner-target-checkout-view kin), default 'tests' when
    absent/unparseable. Deterministic tomllib parse only (mirrors _discover_entrypoints)."""
    pyproject = Path(checkout_path) / "pyproject.toml"
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return "tests"
    ini = (((data.get("tool") or {}).get("pytest") or {}).get("ini_options") or {})
    paths = ini.get("testpaths")
    if isinstance(paths, list) and paths and isinstance(paths[0], str) and paths[0].strip():
        return paths[0].strip()
    return "tests"


def _sanitize_ident(stem: str) -> str:
    """Every non-alnum/underscore char -> '_' so a hyphenated use-case id yields a valid
    pytest test-function identifier. Stdlib-only, deterministic."""
    return "".join(c if (c.isalnum() or c == "_") else "_" for c in stem)


def _render_scenario_test(scenario_file: Path, checkout_path: Path, func_name: str) -> str:
    """Body of one pytest-collectible case wrapping an authored SCENARIO. Module-level
    imports are stdlib ONLY so the file collects in ANY environment; the loom import is
    deferred into the test body (collect-only never imports loom)."""
    return (
        "# Auto-generated by loom battery_author.emit_scenario_tests — DO NOT EDIT.\n"
        "import importlib.util\n"
        "from pathlib import Path\n\n"
        f"_SCENARIO_FILE = {str(scenario_file)!r}\n"
        f"_CHECKOUT = {str(checkout_path)!r}\n\n\n"
        f"def {func_name}():\n"
        "    from loom.battery.scenario import run_scenario\n"
        "    spec = importlib.util.spec_from_file_location('authored_scenario', _SCENARIO_FILE)\n"
        "    module = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(module)\n"
        "    result = run_scenario(module.SCENARIO, checkout_path=Path(_CHECKOUT))\n"
        "    assert result.status == 'green'\n"
    )


def emit_scenario_tests(
    authored: list[Path],
    *,
    program_id: str,
    checkout_path: Path,
    emit: Callable[[str, dict[str, Any]], None] = _default_emit,
) -> dict[str, str]:
    """Write one pytest-collectible test case per AUTHORED scenario file into the target
    checkout's test tree (<testpaths>/battery/, resolved from the checkout) and emit ONE
    typed event carrying the scenario->test mapping + count (no-silent-seams). Each written
    path is appended to the checkout's .git/info/exclude at write time (INJECTION-AUDIT:
    diff-invisible by construction). Returns {scenario_file_name: rel_test_path}."""
    checkout = Path(checkout_path)
    test_dir = checkout / _discover_testpaths(checkout) / "battery"
    test_dir.mkdir(parents=True, exist_ok=True)
    mapping: dict[str, str] = {}
    for scenario_file in authored:
        func_name = "test_" + _sanitize_ident(scenario_file.stem)
        test_path = test_dir / f"{func_name}.py"
        test_path.write_text(
            _render_scenario_test(scenario_file, checkout, func_name), encoding="utf-8"
        )
        rel = test_path.relative_to(checkout).as_posix()
        _exclude_from_census(checkout, rel)
        mapping[scenario_file.name] = rel
    emit(event_battery_scenario_tests_emitted, {
        "program_id": program_id,
        "count": len(mapping),
        "mapping": mapping,
    })
    return mapping


def run_battery_authoring(
    brief: ProgramBrief,
    transport: Transport,
    *,
    verify: Verifier | None = None,
    battery_root: Path | None = None,
    provision: Provisioner | None = None,
    emit: Callable[[str, dict[str, Any]], None] = _default_emit,
) -> list[Path]:
    """Plan-CLI entry: resolve the battery program id + target-repo checkout from the
    brief's config_answers (both REQUIRED when use_cases is non-empty — absence is an
    ENVIRONMENT block, never a silent skip), then author + red-verify. `verify=`/
    `battery_root=` are the injectable test seams. Empty use_cases is a no-op."""
    if not brief.use_cases:
        return []
    answers = brief.config_answers
    program_id = answers.get("program")
    if not isinstance(program_id, str) or not program_id.strip():
        raise BatteryEnvironmentError(
            "battery authoring: brief config_answers has no non-empty 'program' — "
            "cannot resolve the battery/<program>/ directory"
        )
    checkout = answers.get("checkout")
    if not isinstance(checkout, str) or not checkout.strip():
        raise BatteryEnvironmentError(
            "battery authoring: brief config_answers has no non-empty 'checkout' — the "
            "red-verify gate needs a target-repo checkout path to resolve or provision; a "
            "missing checkout is an environment failure, never a passed gate"
        )
    checkout_path = _ensure_checkout(
        checkout,
        repo_url=answers.get("repo"),
        program_id=program_id,
        provision=provision or _default_provision,
        emit=emit,
    )
    authored = author_battery(
        brief,
        program_id,
        transport,
        checkout_path=checkout_path,
        battery_root=(
            Path(battery_root) if battery_root is not None else _REPO_ROOT / "battery"
        ),
        verify=verify or _default_verify,
    )
    if config().battery_emit_scenario_tests:
        emit_scenario_tests(
            authored, program_id=program_id, checkout_path=checkout_path, emit=emit,
        )
    return authored
