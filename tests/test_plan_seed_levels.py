"""1135 row 9 (audit 2026-11-26-1053 #3 and #6a), record only.

(a) A SEEDED plan's stored row gets compile_plan's named levels, as a
NEW_PLAN's does: invalidation_price stays the broker stop, source stays
held_seed, every seed field and every key on the SEEDED record are what they
were, and level_hits reads the same levels.

(b) brief_price_stale_derived and brief_price_session_open on the trigger,
beside brief_price_is_stale, which is unchanged. No broker, DB or LLM.
"""
import inspect
import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import db
import test_brief_price_quote_source as _bq
import test_plans as _tp
from agents import crew, plans

PARSED, NOW, TODAY, LADDER = _tp.PARSED, _tp.NOW, _tp.TODAY, _tp._LADDER
STOP = {"entry_price": 500.0, "stop_price": 450.0, "thesis_bucket": "Compounder"}
BRIEF = "Current Price: $540.00"


@pytest.fixture(autouse=True)
def _isolated():
    """The same isolation as tests/test_plans.py: no broker snapshot, no
    closed trade and no real trade_ladder row unless a test says so."""
    with patch("tasks._broker_held", return_value=(None, "no_snapshot", {})), \
         patch("db.outcome_closed_since", return_value=None), \
         patch("db.get_trade_ladder", return_value=None):
        yield


def _seed(ladder=None, ladder_error=None, wrap=True, parsed=PARSED, stop=STOP):
    """observe() on a held name with no plan: (the SEEDED record, the row
    passed to db.insert_plan). wrap=False runs the SEEDED branch as it was
    before row 9 (_with_levels returns the seed unchanged)."""
    lad = ({"side_effect": ladder_error} if ladder_error else {"return_value": ladder})
    with patch("db.get_position_stop", return_value=stop), \
         patch("db.get_active_plan", return_value=None), \
         patch("db.get_trade_ladder", **lad), \
         patch("db.insert_plan", return_value=3) as ins, \
         patch.object(plans, "_with_levels",
                      wraps=plans._with_levels if wrap else (lambda p, *a, **k: p)):
        rec = plans.observe("MSFT", parsed, "HOLD", 6, BRIEF, now=NOW)
    return rec, ins.call_args.args[0]


def _old_seed(parsed=PARSED, stop=STOP):
    """The row the SEEDED branch inserted before row 9, built the same way."""
    s = plans.plan_from_verdict("MSFT", parsed, 6, 540.0, TODAY)
    s.update(source="held_seed", entry_price=stop["entry_price"],
             invalidation_price=stop["stop_price"],
             bucket=stop.get("thesis_bucket") or s["bucket"])
    return s


def _dump(d):
    return json.dumps(d, sort_keys=True, default=str)


# --- (a) the seed's levels ------------------------------------------------------

def test_a_seed_row_stores_the_compiled_levels():
    rec, row = _seed(ladder=LADDER)
    assert rec["relation"] == "SEEDED" and rec["plan_id"] == 3
    lv = plans.compile_plan(PARSED, 540.0, LADDER, None, TODAY)
    assert (row["structural_stop"], row["t1"], row["t2"], row["add_trigger"],
            row["levels_source"], row["level_sources"]) == (
        lv["structural_stop"], lv["t1"], lv["t2"], lv["add_trigger"], lv["source"],
        lv["level_sources"])
    assert row["levels_source"] == "ladder" and row["t1"] == 575.0
    assert set(row) == set(_old_seed()) | set(db._PLAN_LEVEL_COLS)


def test_a_seed_without_a_ladder_gets_the_analyst_only_levels():
    _, row = _seed()
    assert row["levels_source"] == "analyst_only"
    assert row["t2"] == 650.0 and row["ladder_computed_at"] is None


@pytest.mark.parametrize("ladder", [LADDER, None])
def test_invalidation_stays_the_broker_stop_and_source_held_seed(ladder):
    _, row = _seed(ladder=ladder)
    assert row["invalidation_price"] == 450.0 == STOP["stop_price"]
    assert row["source"] == "held_seed" and row["entry_price"] == 500.0
    assert row["bucket"] == "Compounder"
    # the compiled structural stop is recorded beside it, not in its place
    assert row["structural_stop"] != row["invalidation_price"]


@pytest.mark.parametrize("ladder", [LADDER, None])
def test_every_seed_field_is_unchanged(ladder):
    _, row = _seed(ladder=ladder)
    old = _old_seed()
    assert _dump({k: row[k] for k in old}) == _dump(old)


@pytest.mark.parametrize("ladder", [LADDER, None])
def test_the_seeded_record_is_byte_identical(ladder):
    new, _ = _seed(ladder=ladder)
    old, old_row = _seed(ladder=ladder, wrap=False)
    assert not any(k in old_row for k in db._PLAN_LEVEL_COLS)     # the pre-row-9 branch
    # PLAN_EDGE_RECORD_ENABLED's ladder snapshot comes through _with_levels
    new = {k: v for k, v in new.items() if k not in plans._LADDER_SNAPSHOT_KEYS}
    assert _dump(new) == _dump(old)


def test_the_seed_goes_through_with_levels_once():
    with patch("db.get_position_stop", return_value=STOP), \
         patch("db.get_active_plan", return_value=None), \
         patch("db.insert_plan", return_value=3), \
         patch.object(plans, "_with_levels", wraps=plans._with_levels) as wl:
        plans.observe("MSFT", PARSED, "HOLD", 6, BRIEF, now=NOW)
    wl.assert_called_once()
    seed, parsed, price, ticker, today = wl.call_args.args
    assert seed["source"] == "held_seed" and parsed is PARSED
    assert (price, ticker, today) == (540.0, "MSFT", TODAY)


def test_a_failed_ladder_read_stores_the_seed_as_before(caplog):
    rec, row = _seed(ladder_error=RuntimeError("ladder down"))
    assert rec["relation"] == "SEEDED" and rec["plan_id"] == 3
    assert not any(k in row for k in db._PLAN_LEVEL_COLS)
    assert _dump(row) == _dump(_old_seed())
    assert "plan levels not compiled" in caplog.text


@pytest.mark.parametrize("price, day", [
    (440.0, TODAY), (450.0, TODAY), (460.0, TODAY), (700.0, TODAY),
    (500.0, date(2026, 11, 21)), (500.0, date(2027, 6, 1)), (None, TODAY)])
def test_level_hits_reads_the_same_levels(price, day):
    _, row = _seed(ladder=LADDER)
    assert plans.level_hits(row, price, day) == plans.level_hits(_old_seed(), price, day)


def test_level_hits_reads_none_of_the_compiled_levels():
    src = inspect.getsource(plans.level_hits)
    for k in ("structural_stop", "t1", "t2", "add_trigger", "levels_source"):
        assert f'"{k}"' not in src


def test_compiled_level_state_now_has_a_seed_to_read():
    _, row = _seed(ladder=LADDER)
    st = plans.compiled_level_state(row, 580.0, TODAY)
    assert st["t1"]["crossed"] is True and st["t1"]["reason"] is None
    old = plans.compiled_level_state(_old_seed(), 580.0, TODAY)
    assert old["t1"]["reason"] == "no_level"


def test_the_new_plan_branch_is_unchanged():
    with patch("db.get_position_stop", return_value=None), \
         patch("db.get_active_plan", return_value=None), \
         patch("db.get_trade_ladder", return_value=LADDER), \
         patch("db.insert_plan", return_value=7) as ins:
        r = plans.observe("NVDA", PARSED, "OPEN", 7, BRIEF, now=NOW)
    assert r["relation"] == "NEW_PLAN"
    assert ins.call_args.args[0]["levels_source"] == "ladder"
    assert ins.call_args.args[0]["source"] == "analyst"


# --- (b) the derived stale flag ------------------------------------------------

def _ts(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc).isoformat()


RTH = _ts(2026, 11, 25, 15, 0)          # Wed 10:00 ET
PRE = _ts(2026, 11, 25, 13, 40)         # Wed 08:40 ET (the audit's verdicts)
AFTER = _ts(2026, 11, 25, 22, 0)        # Wed 17:00 ET
HOLIDAY = _ts(2026, 11, 26, 15, 0)      # Thanksgiving, 10:00 ET
EARLY = _ts(2026, 11, 27, 18, 30)       # Fri 13:30 ET, after the 13:00 close
EARLY_OPEN = _ts(2026, 11, 27, 17, 30)  # Fri 12:30 ET
WEEKEND = _ts(2026, 11, 28, 15, 0)      # Sat
PAST_CALENDAR = _ts(2029, 3, 6, 15, 0)


def _stale(age, built_at):
    return crew._brief_price_stale_record({"brief_price_age_s": age}, built_at)


@pytest.mark.parametrize("built_at, age, session, derived", [
    (RTH, 60.0, True, False),
    (RTH, 1200.0, True, False),            # at the bar: not over it
    (RTH, 1200.1, True, True),
    (RTH, -5.0, True, False),
    (EARLY_OPEN, 30.0, True, False),
    (PRE, 45657.0, False, True),           # audit 2026-11-26-1053 #6a
    (PRE, 30.0, False, True),              # outside a session: stale, as market_data's flag
    (AFTER, 30.0, False, True),
    (HOLIDAY, 30.0, False, True),
    (EARLY, 30.0, False, True),
    (WEEKEND, 30.0, False, True),
    (PAST_CALENDAR, 30.0, None, None),     # no calendar: unknown under the bar
    (PAST_CALENDAR, 5000.0, None, True),   # over the bar whatever the session
    (None, 30.0, None, None),
    (None, 5000.0, None, True),
    (RTH, None, True, None),               # no age: unknown
    (PRE, None, False, None),
    (RTH, True, True, None),               # a bool is not an age
    (RTH, "60", True, None),
])
def test_the_derived_flag(built_at, age, session, derived):
    assert _stale(age, built_at) == {"brief_price_session_open": session,
                                     "brief_price_stale_derived": derived}


def test_the_bar_is_market_datas():
    import market_data
    with patch.object(market_data, "STALE_AFTER_MINUTES", 1):
        assert _stale(61.0, RTH)["brief_price_stale_derived"] is True
        assert _stale(59.0, RTH)["brief_price_stale_derived"] is False


def test_a_naive_built_at_is_read_as_utc():
    assert _stale(30.0, "2026-11-25T15:00:00")["brief_price_session_open"] is True
    assert _stale(30.0, "2026-11-25T13:40:00")["brief_price_session_open"] is False
    assert _stale(30.0, "2026-11-25T15:00:00Z")["brief_price_session_open"] is True


@pytest.mark.parametrize("rec, built_at", [
    (None, None), ({}, RTH), ({"brief_price_age_s": 30.0}, "not a time"), ("x", RTH),
    ({"brief_price_age_s": 30.0}, 12345)])
def test_never_raises(rec, built_at):
    out = crew._brief_price_stale_record(rec, built_at)
    assert set(out) == {"brief_price_session_open", "brief_price_stale_derived"}


def test_the_existing_record_is_unchanged():
    """_brief_price_record's keys and values are what they were; the new
    keys come from their own function."""
    info = {"source": "session_quote", "as_of": datetime(2026, 11, 25, 19, 59),
            "is_stale": None}
    r = crew._brief_price_record(info, PRE)
    assert set(r) == {"brief_price_source", "brief_price_as_of", "brief_price_age_s",
                      "brief_price_is_stale", "brief_price_quote_source",
                      "brief_price_quote_age_s"}
    assert r["brief_price_is_stale"] is None
    assert crew._brief_price_stale_record(r, PRE)["brief_price_stale_derived"] is True


def test_the_trigger_carries_both_flags():
    t = _bq._deep("daily_fallback")["trigger"]
    assert t["brief_price_is_stale"] is True                 # the latest quote's own flag
    assert "brief_price_stale_derived" in t and "brief_price_session_open" in t
    # the fallback's naive daily label has no zone, so its age is unknown
    assert t["brief_price_age_s"] is None and t["brief_price_stale_derived"] is None


def test_the_call_site_keeps_the_existing_line():
    src = inspect.getsource(crew.deep_analyze)
    old = "trigger.update(_brief_price_record(price_info, brief_built_at))"
    new = "trigger.update(_brief_price_stale_record(trigger, brief_built_at))"
    assert src.count(old) == 1 and src.count(new) == 1
    assert src.index(old) < src.index(new)


def test_nothing_reads_the_derived_keys():
    import pathlib
    root = pathlib.Path(crew.__file__).resolve().parent.parent
    hits = []
    for p in list(root.glob("*.py")) + list(root.glob("agents/*.py")) \
            + list(root.glob("ingestion/*.py")) + list(root.glob("scripts/*.py")):
        s = p.read_text(errors="ignore")
        if "brief_price_stale_derived" in s or "brief_price_session_open" in s:
            hits.append(p.relative_to(root).as_posix())
    assert hits == ["agents/crew.py"]


# --- seed_born_breached (audit 2026-12-05-0723 #5, R50), record only ---------------

def test_a_seed_above_its_stop_is_not_born_breached():
    rec, row = _seed()
    assert rec["relation"] == "SEEDED" and rec["seed_born_breached"] is False
    assert row["invalidation_price"] == STOP["stop_price"]


def test_a_seed_at_or_below_its_stop_is_born_breached_and_still_seeded():
    for stop_price in (540.0, 560.0):
        rec, row = _seed(stop={**STOP, "stop_price": stop_price})
        assert rec["relation"] == "SEEDED" and rec["seed_born_breached"] is True
        assert row["invalidation_price"] == stop_price       # the seed is unchanged


def test_an_unusable_stop_price_records_none():
    rec, _ = _seed(stop={**STOP, "stop_price": None})
    assert rec["relation"] == "SEEDED" and rec["seed_born_breached"] is None
