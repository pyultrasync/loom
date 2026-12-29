"""Zero-token target-checkout view for the planning stage (planner-target-checkout-view).

Pure filesystem read of the files a ProgramBrief NAMES (its backtick path tokens),
returned as a typed CheckoutView and rendered into a planner-prompt block. NO model/
network call; reads only checkout_root (no ambient cwd), mirroring grounding_preflight.
run_planning is the consumer (default seam), gated behind the DARK default-off
config().planning_checkout_view knob.
"""
from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from loom.plan.contracts import ProgramBrief

_BACKTICK_RE = re.compile(r"`([^`]+)`")
_PATH_EXTS = (".py", ".md", ".json", ".yaml", ".yml", ".toml", ".sh", ".html", ".txt", ".cfg")
_MAX_BYTES = 4000

class FileView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    exists: bool
    content: str | None = None

class CheckoutView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    checkout_root: str
    files: list[FileView]

def _is_path_token(token: str) -> bool:
    t = token.strip()
    if not t or " " in t:
        return False
    return "/" in t or t.endswith(_PATH_EXTS)

def _path_tokens(brief: ProgramBrief) -> list[str]:
    texts = [brief.goal, *brief.constraints]
    for uc in brief.use_cases:
        texts.append(uc.scenario); texts.append(uc.expected_outcome)
    seen: dict[str, None] = {}
    for text in texts:
        for m in _BACKTICK_RE.finditer(text):
            tok = m.group(1).strip().rstrip("/")
            if _is_path_token(tok):
                seen.setdefault(tok, None)
    return list(seen)

def read_checkout_view(brief: ProgramBrief, checkout_root: str | Path) -> CheckoutView:
    root = Path(checkout_root)
    files: list[FileView] = []
    for rel in _path_tokens(brief):
        p = root / rel
        if p.is_file():
            try:
                content = p.read_text(encoding="utf-8")[:_MAX_BYTES]
            except (OSError, UnicodeDecodeError):
                content = None
            files.append(FileView(path=rel, exists=True, content=content))
        else:
            files.append(FileView(path=rel, exists=False, content=None))
    return CheckoutView(checkout_root=str(root), files=files)

def render_checkout_view(view: CheckoutView) -> str:
    if not view.files:
        return ""
    lines = ["TARGET CHECKOUT VIEW (read at HEAD, zero-token — the repo as it actually is):"]
    for f in view.files:
        if f.exists:
            body = f.content if f.content is not None else "(binary or unreadable)"
            lines.append(f"--- {f.path} (exists) ---\n{body}")
        else:
            lines.append(f"--- {f.path} (MISSING at HEAD) ---")
    return "\n".join(lines) + "\n\n"

def default_checkout_view(brief: ProgramBrief, checkout_root: str | Path) -> str:
    return render_checkout_view(read_checkout_view(brief, checkout_root))
