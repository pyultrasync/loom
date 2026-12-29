"""Contract codec + wave-composition rules. Matrix: E2 (parallel eligibility),
E7 (malformed contract fails loud)."""

import pytest

from loom.core.contracts import (
    ContractError,
    PlanContract,
    RoadmapContract,
    TaskContract,
    embed_contract,
    extract_contract,
    parallel_eligible,
)

pytestmark = pytest.mark.unit


def _plan(slug="alpha", allowed=None, forbidden=None, depends=None):
    return PlanContract(
        slug=slug, title=slug, objective=f"do {slug}",
        allowed_files=allowed or [f"src/{slug}.py"],
        forbidden_files=forbidden or [],
        depends_on=depends or [],
    )


# ── codec round-trip ─────────────────────────────────────────────────


def test_embed_extract_roundtrip():
    plan = _plan(allowed=["a.py", "b.py"])
    text = f"Human prose above.\n\n{embed_contract(plan)}\n\nProse below."
    assert extract_contract(text, PlanContract) == plan


def test_roadmap_roundtrip_with_tasks():
    rm = RoadmapContract(need="build it", plans=[
        _plan("one"),
        PlanContract(slug="two", title="t", objective="o", allowed_files=["x.py"],
                     tasks=[TaskContract(plan_slug="two", instructions="edit", allowed_files=["x.py"])]),
    ])
    assert extract_contract(embed_contract(rm), RoadmapContract) == rm


# ── E7: strict failure modes ─────────────────────────────────────────


def test_no_token_fails_loud():
    with pytest.raises(ContractError, match="no loom-contract"):
        extract_contract("just prose", PlanContract)


def test_two_tokens_fail_loud():
    doubled = embed_contract(_plan()) + "\n" + embed_contract(_plan("beta"))
    with pytest.raises(ContractError, match="exactly one"):
        extract_contract(doubled, PlanContract)


def test_undecodable_payload_fails_loud():
    with pytest.raises(ContractError, match="not valid JSON|not decodable"):
        extract_contract("[loom-contract]:bm90LWpzb24=:[/loom-contract]", PlanContract)


def test_schema_violation_fails_loud():
    import base64
    bad = base64.urlsafe_b64encode(b'{"slug": "x"}').decode()
    with pytest.raises(ContractError, match="validation"):
        extract_contract(f"[loom-contract]:{bad}:[/loom-contract]", PlanContract)


def test_adjacent_prose_cannot_fuse_onto_the_payload():
    """Regression: markup stripping used to glue trailing words onto the
    base64 run (no self-terminating boundary) — hence the closing marker."""
    plan = _plan()
    assert extract_contract(f"<p>before</p>{embed_contract(plan)}<p>after</p>", PlanContract) == plan
    assert extract_contract(f"before {embed_contract(plan)} after", PlanContract) == plan


# ── transport hostility (red-review Phase C #5) ──────────────────────


def _mangle_like_real_plane(body: str) -> str:
    """What a rich-text serializer does to a body: escape entities, rewrite
    newlines to <br>, and wrap runs in <p>."""
    import html as _html

    return "<p>" + _html.escape(body).replace("\n", "<br>") + "</p>"


def test_token_survives_entity_escaping_and_newline_rewriting():
    plan = _plan(allowed=["a&b.py", "<c>.py"])  # payload with escapable chars
    damaged = _mangle_like_real_plane(f"prose & <stuff>\n{embed_contract(plan)}\nmore")
    assert extract_contract(damaged, PlanContract) == plan


def test_token_survives_double_escaping():
    import html as _html

    plan = _plan()
    once = _mangle_like_real_plane(embed_contract(plan))
    assert extract_contract(_html.escape(once), PlanContract) == plan


def test_embedded_token_is_single_line_and_escape_invariant():
    import html as _html

    token = embed_contract(_plan(allowed=['weird"&<>.py']))
    assert "\n" not in token
    assert _html.escape(token) == token  # nothing in it is escapable


# ── determinism doctrine ─────────────────────────────────────────────


def test_allowed_forbidden_overlap_rejected():
    with pytest.raises(ValueError, match="must be empty"):
        _plan(allowed=["a.py"], forbidden=["a.py"])


def test_duplicate_plan_slugs_rejected():
    with pytest.raises(ValueError, match="unique"):
        RoadmapContract(need="n", plans=[_plan("same"), _plan("same")])


# ── E2: wave composition is pure set arithmetic ──────────────────────


def test_disjoint_plans_parallel():
    assert parallel_eligible(_plan("a", allowed=["a.py"]), _plan("b", allowed=["b.py"]))


def test_overlapping_files_forced_serial():
    assert not parallel_eligible(_plan("a", allowed=["shared.py"]), _plan("b", allowed=["shared.py"]))


def test_dependency_edge_forced_serial():
    assert not parallel_eligible(_plan("a"), _plan("b", depends=["a"]))


# ── wiring-consumer fields (compression-safe wiring declaration) ─────


def test_plan_with_named_import_site_consumer_roundtrips():
    """E7 — a plan declaring a NEW symbol wired to an existing import site
    round-trips through the codec unchanged; inventory_tag stays None."""
    from loom.core.contracts import WiringConsumer

    plan = PlanContract(
        slug="a", title="a", objective="o", allowed_files=["a.py"],
        wiring_consumers=[WiringConsumer(symbol="loom.foo.bar", import_site="loom/app.py")],
    )
    assert extract_contract(embed_contract(plan), PlanContract) == plan
    assert plan.wiring_consumers[0].inventory_tag is None


def test_plan_with_inventory_tag_consumer_roundtrips():
    """E7 — a plan declaring a NEW symbol whose consumer is a future plan slug
    (inventory tag) round-trips unchanged."""
    from loom.core.contracts import WiringConsumer

    plan = PlanContract(
        slug="a", title="a", objective="o", allowed_files=["a.py"],
        wiring_consumers=[WiringConsumer(symbol="loom.foo.bar", inventory_tag="future-consumer-slice")],
    )
    assert extract_contract(embed_contract(plan), PlanContract) == plan


def test_plan_with_no_wiring_consumers_is_valid_and_defaults_empty():
    """E7 — a plan introducing no new symbols stays VALID at the schema layer
    (enforcement is the gate's job); the field defaults to []."""
    assert _plan().wiring_consumers == []


def test_pre_wiring_payload_without_key_still_validates():
    """E7 — additive/backward-compat: a stored contract predating the field
    (no wiring_consumers key) parses and defaults to []."""
    import base64
    import json

    raw = json.dumps({"slug": "x", "title": "x", "objective": "o", "allowed_files": ["x.py"]})
    enc = base64.urlsafe_b64encode(raw.encode()).decode()
    plan = extract_contract(f"[loom-contract]:{enc}:[/loom-contract]", PlanContract)
    assert plan.wiring_consumers == []


def test_wiring_consumer_with_neither_field_rejected():
    """E7 — a malformed entry (a symbol with no consumer) fails loud."""
    from loom.core.contracts import WiringConsumer

    with pytest.raises(ValueError, match="at least one of import_site or inventory_tag"):
        WiringConsumer(symbol="loom.foo.bar")


def test_wiring_consumer_extra_field_forbidden():
    """E7 — extra='forbid' rejects an unknown key on a wiring entry."""
    from pydantic import ValidationError

    from loom.core.contracts import WiringConsumer

    with pytest.raises(ValidationError):
        WiringConsumer(symbol="s", import_site="x", junk=1)
