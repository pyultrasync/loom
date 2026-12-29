"""B60 hermetic fixture-repo scaffold — a minimal fake target-repo layout.

Builds enough of the ai_sema surface (package + track stub + README vocabulary) to
exercise the checkout-path seam in CI with no network and no real clone. Sibling
scenario plans extend this surface as their themes require.
"""

from __future__ import annotations

from pathlib import Path

_LEDGER_SRC = '''"""Paper track-record ledger reader — B60 fixture double of ai_sema.ledger."""
from __future__ import annotations

import json
import os

LEDGER_PATH_ENV = "AI_SEMA_LEDGER_PATH"
DEFAULT_LEDGER_PATH = os.path.join(
    os.path.expanduser("~"), ".ai_sema", "paper_ledger.jsonl"
)


def resolve_ledger_path(path=None):
    if path is not None:
        return path
    return os.environ.get(LEDGER_PATH_ENV, DEFAULT_LEDGER_PATH)


def read_records(path=None):
    target = resolve_ledger_path(path)
    if not os.path.exists(target):
        return []
    out = []
    with open(target, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out
'''

_TRACKER_SRC = '''"""Basket ledger reader behind the track command — B60 fixture double of ai_sema.tracker."""
from __future__ import annotations

import json
import os

LEDGER_ENV = "SEMA_TRACK_LEDGER"
DEFAULT_LEDGER = os.path.join("state", "baskets.jsonl")


def _ledger_path(path=None):
    return path or os.environ.get(LEDGER_ENV, DEFAULT_LEDGER)


def list_baskets(path=None):
    p = _ledger_path(path)
    if not os.path.exists(p):
        return []
    out = []
    with open(p) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out
'''

_PAPER_REPORT_SRC = '''"""Read+compute paper performance report — B60 fixture double of ai_sema.paper_report."""
from ai_sema.ledger import read_records


def build_performance_report(path=None, rolling_window=3):
    records = read_records(path)
    equity_curve = [
        (r["date"], float(r["equity"])) for r in records if r.get("kind") == "equity"
    ]
    n_days = len(equity_curve)
    equity_values = [eq for _date, eq in equity_curve]
    max_drawdown = 0.0
    if n_days >= 2:
        peak = float("-inf")
        for e in equity_values:
            peak = max(peak, e)
            if peak > 0:
                dd = (peak - e) / peak
                if dd > max_drawdown:
                    max_drawdown = dd
    rolling_returns = []
    for i in range(rolling_window, n_days):
        ret = equity_values[i] / equity_values[i - rolling_window] - 1.0
        rolling_returns.append((equity_curve[i][0], ret))
    orders_notional_by_date = {}
    total_notional_traded = 0.0
    for r in records:
        if r.get("kind") == "orders":
            day_notional = sum(abs(float(o["notional"])) for o in r["orders"])
            total_notional_traded += day_notional
            orders_notional_by_date[r["date"]] = (
                orders_notional_by_date.get(r["date"], 0.0) + day_notional
            )
    per_day = []
    frac_sum = 0.0
    for date, eq in equity_curve:
        day_notional = orders_notional_by_date.get(date, 0.0)
        frac = day_notional / eq if eq > 0 else 0.0
        per_day.append((date, frac))
        frac_sum += frac
    mean_daily_turnover = frac_sum / n_days if n_days > 0 else 0.0
    notes = []
    if n_days == 0:
        notes.append("ledger is empty — no realized history to report")
    elif n_days <= rolling_window:
        notes.append(
            f"insufficient data for a {rolling_window}-day rolling window "
            f"(need > {rolling_window} equity days, have {n_days})"
        )
    return {
        "n_days": n_days,
        "equity_curve": equity_curve,
        "max_drawdown": max_drawdown,
        "rolling_window": rolling_window,
        "rolling_returns": rolling_returns,
        "turnover": {
            "total_notional_traded": total_notional_traded,
            "mean_daily_turnover": mean_daily_turnover,
            "per_day": per_day,
        },
        "notes": notes,
    }
'''


def build_fixture_repo(root: Path) -> Path:
    """Write a minimal fake target-repo layout under `root` and return `root`.
    Idempotent (mkdir exist_ok, overwriting writes). No git, no network."""
    root = Path(root)
    pkg = root / "ai_sema"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        '"""fake ai_sema package (B60 battery fixture)."""\n', encoding="utf-8"
    )
    (pkg / "track.py").write_text(
        '"""fake track command stub — battery fixture surface."""\n\n'
        'LEDGER_NAME = "track_ledger.jsonl"\n',
        encoding="utf-8",
    )
    for _name, _src in (
        ("ledger.py", _LEDGER_SRC),
        ("tracker.py", _TRACKER_SRC),
        ("paper_report.py", _PAPER_REPORT_SRC),
    ):
        (pkg / _name).write_text(_src, encoding="utf-8")
    (root / "README.md").write_text(
        "# fake plumtrack fixture\n\n"
        "validation_status: validated | experimental | unvalidated\n",
        encoding="utf-8",
    )
    (pkg / "report.py").write_text(
        '"""fake paper/daily-summary surface — battery fixture."""\n\n'
        "def build_daily_summary(rows: list[dict]) -> dict:\n"
        '    """Fake daily summary: count rows, echo the last note."""\n'
        '    return {"count": len(rows), "last": rows[-1] if rows else None}\n',
        encoding="utf-8",
    )
    (pkg / "__main__.py").write_text(
        '"""fake ai_sema module entrypoint — python -m ai_sema (battery fixture)."""\n\n'
        'if __name__ == "__main__":\n'
        '    print("ai_sema track")\n',
        encoding="utf-8",
    )
    (root / "track_ledger.jsonl").write_text("", encoding="utf-8")
    return root
