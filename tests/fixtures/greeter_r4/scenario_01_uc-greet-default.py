import os
import shutil
import subprocess
import sys
from pathlib import Path

from loom.battery.scenario import Scenario, ScenarioOutcome


def _check(path):
    root = Path(path)
    search = [
        str(root),
        str(root / 'bin'),
        str(root / 'scripts'),
        str(root / '.venv' / 'bin'),
        str(Path(sys.executable).parent),
    ]
    env = dict(os.environ)
    env['PATH'] = os.pathsep.join(search + [env.get('PATH', '')])
    exe = shutil.which('greet', path=env['PATH'])
    if exe is None:
        return ScenarioOutcome(
            passed=False,
            exit_code=127,
            output='command not found: greet (searched checkout, bin, scripts, .venv/bin and PATH)',
        )
    try:
        proc = subprocess.run(
            [exe, 'Ada'],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return ScenarioOutcome(passed=False, exit_code=-1, output=f'greet Ada failed to run: {exc!r}')
    output = (proc.stdout or '') + (proc.stderr or '')
    passed = proc.returncode == 0 and (proc.stdout or '').strip() == 'Hello, Ada!'
    return ScenarioOutcome(passed=passed, exit_code=proc.returncode, output=output)


SCENARIO = Scenario(
    program_id='eval-greeter-cli-r4',
    scenario_id='uc-greet-default',
    theme='greet CLI prints a default greeting for a given name',
    check=_check,
)
