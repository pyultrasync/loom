"""repair-output-fit (DARK, REPAIR_OUTPUT_FIT): fit a gate's output into a repair prompt; the caller's own copy is never changed."""

FIT_MARKER_PREFIX = "[loom: gate output truncated to fit the repair prompt; original "
_PYTEST_SUMMARY_HEADER = " short test summary info "
_PYTEST_FAILURE_PREFIXES = ("FAILED ", "ERROR ")


def _pytest_failure_indices(lines: list[str]) -> list[int]:
    header = next((i for i, line in enumerate(lines)
                   if line.lstrip().startswith("=") and _PYTEST_SUMMARY_HEADER in line), None)
    if header is None:
        return []
    return [i for i in range(header + 1, len(lines))
            if lines[i].startswith(_PYTEST_FAILURE_PREFIXES)]


def fit_gate_output(output: str, limit: int) -> str:
    if len(output) <= limit:
        return output
    marker = f"{FIT_MARKER_PREFIX}{len(output)} characters]\n"
    budget = limit - len(marker)
    if budget <= 0:
        return output[-limit:] if limit > 0 else ""
    lines = output.splitlines(keepends=True)
    failures = _pytest_failure_indices(lines)
    reserve = budget // 4 if failures else budget
    start = len(lines)
    used = 0
    while start > 0 and used + len(lines[start - 1]) <= reserve:
        start -= 1
        used += len(lines[start])
    if start == len(lines):
        return marker + output[-budget:]
    picked: list[int] = []
    for i in failures:
        if i >= start:
            break
        if used + len(lines[i]) > budget:
            break
        picked.append(i)
        used += len(lines[i])
    floor = picked[-1] + 1 if picked else 0
    while start - 1 >= floor and used + len(lines[start - 1]) <= budget:
        start -= 1
        used += len(lines[start])
    return marker + "".join(lines[i] for i in picked) + "".join(lines[start:])
