"""Plan amendment record (config PLAN_AMENDMENT_RECORD_ENABLED), record only.

Only an OPEN/ADD can REVISE a plan (classify), so a held name's HOLD whose
own levels moved (would_revise True) left nothing on record but the flag
(audit 2026-11-27-1053 #2; plan-identity-design.md option A4). On such a
non-OPEN/ADD verdict the plan observation gains `amendment`: the fields that
would change, the new catalyst date, target / invalidation as percent vs
the plan's current value, the ET date, and verdict_seq (verdicts_seen + 1,
the verdict's ordinal on the plan, not an amendment count). Nothing changes
a relation, plan_says, the stored plan, a level or a gate. No read.

No broker, DB or LLM.
"""
import json
import pathlib
from datetime import date
from unittest.mock import patch

import pytest

import config
import test_plans as _tp
from agents import plans

ROOT = pathlib.Path(__file__).resolve().parents[1]
PARSED, NOW, TODAY = _tp.PARSED, _tp.NOW, _tp.TODAY
PRICE = 540.0
STOP = {"entry_price": 500.0, "stop_price": 450.0, "thesis_bucket": "Compounder"}
AMEND_KEYS = {"status", "plan_id", "verdict_seq", "as_of_date", "action", "fields",
              "catalyst_date_new", "catalyst_date_plan", "target_vs_plan_pct",
              "invalidation_vs_plan_pct"}


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(config, "PLAN_AMENDMENT_RECORD_ENABLED", True)
    with patch("tasks._broker_held", return_value=(None, "no_snapshot", {})), \
         patch("db.outcome_closed_since", return_value=None), \
         patch("db.sell_trades_since", return_value=None):
        yield


def _plan(**kw):
    # The verdict (PARSED at PRICE) says target 650, invalidation 480, catalyst 11-20.
    base = dict(target_price=560.0, catalyst_date=date(2026, 12, 15), verdicts_seen=6)
    base.update(kw)
    return _tp._plan(**base)


def _obs(action="HOLD", plan=None, stop=STOP, parsed=PARSED, price=PRICE):
    with patch("db.get_position_stop", return_value=stop), \
         patch("db.get_active_plan", return_value=plan or _plan()), \
         patch("db.touch_plan") as touch, patch("db.insert_plan", return_value=8) as ins, \
         patch("db.get_trade_ladder", return_value=None) as read:
        r = plans.observe("NVDA", parsed, action, 6, f"Current Price: ${price:.2f}", now=NOW)
    return r, touch, ins, read


def _dump(d):
    return json.dumps(d, sort_keys=True, default=str)


# --- the record ------------------------------------------------------------------

def test_a_held_hold_that_would_revise_records_the_amendment():
    r, touch, ins, _ = _obs()
    assert r["relation"] == "FOLLOW" and r["would_revise"] is True
    assert r["would_revise_why"] == ["target", "catalyst_date"]
    a = r["amendment"]
    assert set(a) == AMEND_KEYS
    assert a["status"] == "ok" and a["plan_id"] == 1 and a["action"] == "HOLD"
    assert a["fields"] == ["target", "catalyst_date"]
    assert a["verdict_seq"] == 7                          # verdicts_seen 6, plus this one
    assert a["as_of_date"] == "2026-10-29"
    assert a["catalyst_date_new"] == "2026-11-20" and a["catalyst_date_plan"] == "2026-12-15"
    assert a["target_vs_plan_pct"] == round((650.0 / 560.0 - 1) * 100, 2) == 16.07
    assert a["invalidation_vs_plan_pct"] is None          # invalidation didn't move
    touch.assert_called_once_with(1, "FOLLOW")
    assert not ins.called


def test_a_moved_invalidation_is_a_percent_vs_the_plan():
    r, *_ = _obs(plan=_plan(target_price=650.0, catalyst_date=date(2026, 11, 20),
                            invalidation_price=400.0))
    a = r["amendment"]
    assert a["fields"] == ["invalidation"]
    assert a["invalidation_vs_plan_pct"] == 20.0          # 480 over 400, less 1
    assert a["target_vs_plan_pct"] is None
    assert a["catalyst_date_new"] is None and a["catalyst_date_plan"] is None


def test_a_lower_level_gives_a_negative_percent():
    r, *_ = _obs(plan=_plan(target_price=760.0, catalyst_date=date(2026, 11, 20)))
    assert r["amendment"]["fields"] == ["target"]
    assert r["amendment"]["target_vs_plan_pct"] == round((650.0 / 760.0 - 1) * 100, 2) == -14.47


def test_a_held_seed_plan_never_records_an_invalidation_amendment():
    """A held_seed plan's invalidation is the stop, which would_revise skips."""
    r, *_ = _obs(plan=_plan(source="held_seed", invalidation_price=300.0))
    assert "invalidation" not in r["amendment"]["fields"]
    assert r["amendment"]["invalidation_vs_plan_pct"] is None


@pytest.mark.parametrize("action", ["HOLD", "WATCH", "PASS", "TRIM", "EXIT"])
def test_every_non_buy_action_records_it(action):
    r, *_ = _obs(action=action)
    assert r["would_revise"] is True
    assert r["amendment"]["action"] == action and r["amendment"]["status"] == "ok"


@pytest.mark.parametrize("seen,seq", [(0, 1), (41, 42), (None, None), ("6", None), (True, None)])
def test_verdict_seq_is_verdicts_seen_plus_one_or_none(seen, seq):
    r, *_ = _obs(plan=_plan(verdicts_seen=seen))
    assert r["amendment"]["verdict_seq"] == seq


def test_verdict_seq_missing_from_the_row_is_none():
    p = _plan()
    p.pop("verdicts_seen")
    r, *_ = _obs(plan=p)
    assert r["amendment"]["verdict_seq"] is None


def test_repeats_are_each_recorded():
    """The same moved catalyst date on two HOLDs: two records, the ordinal apart."""
    r1, *_ = _obs(plan=_plan(verdicts_seen=6))
    r2, *_ = _obs(plan=_plan(verdicts_seen=7))
    a1, a2 = r1["amendment"], r2["amendment"]
    assert {k: v for k, v in a1.items() if k != "verdict_seq"} == \
        {k: v for k, v in a2.items() if k != "verdict_seq"}
    assert (a1["verdict_seq"], a2["verdict_seq"]) == (7, 8)


# --- where it is not written -------------------------------------------------------

def test_no_amendment_when_nothing_would_revise():
    r, *_ = _obs(plan=_plan(target_price=650.0, catalyst_date=date(2026, 11, 20)))
    assert r["would_revise"] is False and "amendment" not in r


def test_no_amendment_on_a_name_not_held():
    r, *_ = _obs(stop=None)
    assert "would_revise" not in r and "amendment" not in r


@pytest.mark.parametrize("action", ["OPEN", "ADD"])
def test_a_buy_revises_and_records_no_amendment(action):
    r, touch, ins, _ = _obs(action=action)
    assert r["relation"] == "REVISE" and "amendment" not in r
    touch.assert_called_once_with(1, "REVISE")


@pytest.mark.parametrize("action", ["OPEN", "ADD"])
def test_a_buy_with_would_revise_still_records_no_amendment(action):
    """The gate is on the action, not only on would_revise."""
    plan = _plan(target_price=650.0, catalyst_date=date(2026, 11, 20))
    with patch.object(plans, "_would_revise",
                      return_value={"would_revise": True, "would_revise_why": ["target"]}):
        r, *_ = _obs(action=action, plan=plan)
    assert r["relation"] == "FOLLOW" and r["would_revise"] is True and "amendment" not in r


def test_an_invalidate_records_no_amendment():
    r, touch, *_ = _obs(price=470.0)
    assert r["relation"] == "INVALIDATE" and "amendment" not in r


def test_a_failed_would_revise_records_no_amendment():
    bad = {**PARSED, "valuation": "n/a"}
    r, touch, *_ = _obs(parsed=bad)
    assert r["relation"] == "FOLLOW" and r["would_revise"] is None and "amendment" not in r
    touch.assert_called_once_with(1, "FOLLOW")


# --- record only -------------------------------------------------------------------

def test_off_adds_nothing_and_on_only_adds_the_key(monkeypatch):
    on, t_on, i_on, read_on = _obs()
    monkeypatch.setattr(config, "PLAN_AMENDMENT_RECORD_ENABLED", False)
    off, t_off, i_off, read_off = _obs()
    assert "amendment" not in off
    assert _dump({k: v for k, v in on.items() if k != "amendment"}) == _dump(off)
    assert t_on.call_args_list == t_off.call_args_list
    assert read_on.call_count == read_off.call_count
    assert not i_on.called and not i_off.called


def test_the_record_reads_nothing():
    with patch("db.get_trade_ladder") as lad, patch("db.last_closed_plan") as last:
        r = plans._amendment_record(_plan(), PARSED, 6, PRICE, TODAY, "NVDA", "HOLD",
                                    ["target", "catalyst_date"])
    assert r["amendment"]["status"] == "ok" and not lad.called and not last.called


def test_no_raw_price_in_the_record():
    plan = _plan(invalidation_price=400.0)
    r, *_ = _obs(plan=plan)
    cand = plans.plan_from_verdict("NVDA", PARSED, 6, PRICE, TODAY)
    prices = {PRICE, plan["target_price"], plan["invalidation_price"], plan["entry_price"],
              cand["target_price"], cand["invalidation_price"], STOP["stop_price"],
              STOP["entry_price"]}
    nums = [v for v in r["amendment"].values() if isinstance(v, (int, float))
            and not isinstance(v, bool)]
    assert nums and not (set(nums) & prices)


@pytest.mark.parametrize("plan", [None, "x", {"target_price": "abc", "verdicts_seen": 1}])
def test_the_helper_never_raises(plan):
    r = plans._amendment_record(plan, PARSED, 6, PRICE, TODAY, "NVDA", "HOLD", ["target"])
    assert r["amendment"]["status"].startswith("error:") or r["amendment"]["status"] == "ok"


def test_a_failure_is_an_error_status_and_costs_the_observation_nothing():
    real, calls, plan = plans.plan_from_verdict, [], _plan()   # built before the patch

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 2:            # _would_revise's call is first; the record's is second
            raise ValueError("boom")
        return real(*a, **k)
    with patch.object(plans, "plan_from_verdict", side_effect=flaky):
        r, touch, *_ = _obs(plan=plan)
    assert len(calls) == 2
    assert r["relation"] == "FOLLOW" and r["would_revise"] is True
    assert r["amendment"] == {"status": "error:ValueError"}
    touch.assert_called_once_with(1, "FOLLOW")


def test_off_the_helper_returns_nothing(monkeypatch):
    monkeypatch.setattr(config, "PLAN_AMENDMENT_RECORD_ENABLED", False)
    assert plans._amendment_record(_plan(), PARSED, 6, PRICE, TODAY, "NVDA", "HOLD",
                                   ["target"]) == {}


# --- config, registry, readers --------------------------------------------------

def test_the_switch_is_on_and_not_from_env():
    src = (ROOT / "config.py").read_text()
    assert "\nPLAN_AMENDMENT_RECORD_ENABLED = True\n" in src
    assert 'getenv("PLAN_AMENDMENT_RECORD_ENABLED"' not in src
    from agents import analyst
    assert "PLAN_AMENDMENT_RECORD_ENABLED" not in analyst._config_env_record().get("env_set", ())


def test_the_registry_stage():
    import importlib.util
    spec = importlib.util.spec_from_file_location("src", ROOT / "scripts" / "shadow_registry_check.py")
    src = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(src)
    st = {s["stage"]: s for s in src.STAGES}["plan_amendment"]
    assert st["switch"] == "PLAN_AMENDMENT_RECORD_ENABLED" and st["expect_rows"] == "conditional"
    assert st["trigger"] == (src._SIG, "provenance->'plan'->>'would_revise' = 'true' "
                                       "AND provenance->'plan'->>'verdict_dir' <> 'buy'")
    assert st["sources"] == ((src._SIG, "provenance->'plan' ? 'amendment'"),)
    assert plans._DIRECTION["OPEN"] == plans._DIRECTION["ADD"] == "buy"


def test_nothing_reads_the_new_keys():
    """Tripwire: whoever adds a reader (a readout, a gate) updates this."""
    allowed = {"agents/plans.py", "config.py"}
    keys = ("verdict_seq", "target_vs_plan_pct", "invalidation_vs_plan_pct",
            "catalyst_date_new", "catalyst_date_plan", "_amendment_record")
    files = list(ROOT.glob("*.py")) + list((ROOT / "agents").rglob("*.py")) + \
        list((ROOT / "scripts").rglob("*.py"))
    found = {str(p.relative_to(ROOT)) for p in files
             if any(k in p.read_text(errors="ignore") for k in keys)}
    assert found <= allowed and "agents/plans.py" in found
