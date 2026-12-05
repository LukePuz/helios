"""Record only (audit 2026-12-05-0923 #2): plan_required on every relation
and follow_basis on FOLLOW, so adherence counts can tell 'followed a required
action' from 'did nothing inside the band'. The relation itself is unchanged."""
from datetime import date

import pytest

from agents import plans

TODAY = date(2026, 12, 7)
PLAN = {"id": 9, "entry_price": 100.0, "invalidation_price": 90.0, "target_price": 150.0,
        "horizon_end": date(2027, 3, 1), "catalyst_date": None}


def _c(action, price, held=True, plan=PLAN):
    return plans.classify(plan, action, None, price, TODAY, held)


@pytest.mark.parametrize("action,price,held,relation,required,basis", [
    ("HOLD", 120.0, True, "FOLLOW", "none", "default_hold"),
    ("WATCH", 120.0, True, "FOLLOW", "none", "default_hold"),
    ("ADD", 120.0, True, "FOLLOW", "none", "add_within"),
    ("HOLD", 102.0, False, "FOLLOW", "none", "wait_allowed"),
    ("OPEN", 102.0, False, "FOLLOW", "none", "exact"),
    ("EXIT", 160.0, True, "FOLLOW", "trim_review", "exact"),
    ("HOLD", 160.0, True, "DIVERGE", "trim_review", None),
    ("TRIM", 120.0, True, "DIVERGE", "none", None),
    ("HOLD", 85.0, True, "INVALIDATE", "exit_review", None),
])
def test_required_and_basis(action, price, held, relation, required, basis):
    out = _c(action, price, held)
    assert out["relation"] == relation
    assert out["plan_required"] == required
    assert out.get("follow_basis") == basis


def test_expired_plan_is_not_a_required_action():
    # observe() closes an expired plan before classify, so no live relation
    # carries this reason; called directly it records no requirement.
    out = _c("HOLD", 120.0, plan={**PLAN, "horizon_end": date(2026, 12, 1)})
    assert out["plan_required"] == "none" and out["follow_basis"] == "default_hold"


def test_target_reached_requires_a_trim_only_when_held():
    assert _c("WATCH", 160.0, held=False)["plan_required"] == "none"
    assert _c("HOLD", 160.0, held=True)["plan_required"] == "trim_review"


def test_relation_keys_otherwise_unchanged():
    out = _c("HOLD", 120.0)
    assert {"plan_id", "plan_says", "plan_why", "verdict_dir", "relation"} <= set(out)
    assert out["plan_says"] == "hold" and out["plan_why"] == "within plan"
