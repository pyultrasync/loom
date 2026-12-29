import os
import subprocess
from pathlib import Path

from loom.battery.scenario import Scenario, ScenarioOutcome


def _check(path: Path) -> ScenarioOutcome:
    root = Path(path)
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(
        [str(root), str(root / "bin"), str(root / "scripts"), env.get("PATH", "")]
    )
    try:
        proc = subprocess.run(
            ["greet", "Ada", "--shout"],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except FileNotFoundError as exc:
        return ScenarioOutcome(passed=False, exit_code=127, output=f"greet not found: {exc}")
    except subprocess.TimeoutExpired as exc:
        return ScenarioOutcome(passed=False, exit_code=124, output=f"greet timed out: {exc}")
    output = (proc.stdout or "") + (proc.stderr or "")
    stdout_lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    passed = proc.returncode == 0 and stdout_lines == ["HELLO, ADA!"]
    return ScenarioOutcome(passed=passed, exit_code=proc.returncode, output=output)


SCENARIO = Scenario(
    program_id="eval-greeter-cli-r4",
    scenario_id="uc-greet-shout",
    theme="greet CLI with --shout prints the upper-cased greeting and exits 0",
    check=lambda path: _check(path),
)
