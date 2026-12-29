"""THE fakes for the prepush gate's command-execution dialogue (run_agent + run_lint seams).

Shared by tests/test_prepush_gate.py and tests/test_ship_prepush_battery_commands.py.
"""

from __future__ import annotations

from loom.core.transports import AgentResult, TokenUsage


class RecordingAgent:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.prompts: list[str] = []

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.calls.append(model)
        self.prompts.append(prompt)
        return AgentResult(text="done", usage=TokenUsage(input_tokens=1, output_tokens=1))


class FakeRunLint:
    """THE run_lint seam, faked: records (cmd, cwd, kwargs).

    ``script`` is either a list of scripted results popped in order (a bare int code
    means (code, "")) or a callable (cmd, cwd, kw) -> (code, output) that may raise;
    default always (0, "").
    """

    def __init__(self, script=None) -> None:
        self.calls: list[tuple[list[str], str, dict]] = []
        if isinstance(script, list):
            codes = [c if isinstance(c, tuple) else (c, "") for c in script]
            self.script = lambda cmd, cwd, kw: codes.pop(0)
        else:
            self.script = script or (lambda cmd, cwd, kw: (0, ""))

    def __call__(self, cmd, cwd, **kw):
        self.calls.append((list(cmd), cwd, dict(kw)))
        return self.script(cmd, cwd, kw)

    def battery_calls(self):
        return [c for c in self.calls if "timeout_sec" in c[2]]
