"""price_predates_event_h on the event trigger (audit 2026-11-26-1653 #2),
record only: event_time minus brief_price_as_of in hours, both stored times,
and after_last_trade. The prompt, brief and routing are unchanged. No broker,
DB or LLM."""
import inspect
import pathlib
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from agents import crew

KEYS = {"price_predates_event_as_of", "price_predates_event_time",
        "price_predates_event_h", "after_last_trade"}
# The audit's case: the price is Wed 19:59 ET, the halt item Thu 00:00 ET.
AS_OF = "2026-11-26T00:59:00+00:00"
HALT = "2026-11-26T05:00:19+00:00"


def _rec(as_of=AS_OF, ev=HALT):
    return crew._price_predates_event_record({"brief_price_as_of": as_of, "event_time": ev})


def test_the_audit_case():
    r = _rec()
    assert r == {"price_predates_event_as_of": AS_OF, "price_predates_event_time": HALT,
                 "price_predates_event_h": 4.02, "after_last_trade": True}


@pytest.mark.parametrize("ev, hours, after", [
    ("2026-11-26T00:59:00+00:00", 0.0, False),          # same time: not after
    ("2026-11-26T00:58:24+00:00", -0.01, False),         # item before the price
    ("2026-11-26T01:00:00+00:00", 0.02, True),
    ("2026-11-26T20:30:00+00:00", 19.52, True),
    ("2026-11-24T14:00:00+00:00", -34.98, False),        # an old item, fresh price
])
def test_hours_and_after(ev, hours, after):
    r = _rec(ev=ev)
    assert r["price_predates_event_h"] == hours and r["after_last_trade"] is after


def test_an_et_offset_and_a_utc_z_read_the_same():
    assert _rec(ev="2026-11-26T00:00:19-05:00")["price_predates_event_h"] == 4.02
    assert _rec(as_of="2026-11-26T00:59:00Z")["price_predates_event_h"] == 4.02


def test_an_rfc_2822_event_time_parses():
    r = _rec(ev="Thu, 26 Nov 2026 05:00:19 GMT")
    assert r["price_predates_event_h"] == 4.02 and r["after_last_trade"] is True


def test_a_naive_event_time_is_read_as_utc():
    """_parse_when's rule, as _arrival_record reads the same key."""
    assert _rec(ev="2026-11-26T05:00:19")["price_predates_event_h"] == 4.02


@pytest.mark.parametrize("as_of, ev", [
    (None, HALT), (AS_OF, None), ("", HALT), (AS_OF, ""),
    (AS_OF, "2026-11-26"), (AS_OF, " 2026-11-26 "),     # a bare date holds a day, not a time
    (AS_OF, "not a time"), ("garbage", HALT)])
def test_unknown_gives_none_and_keeps_the_raw_times(as_of, ev):
    r = _rec(as_of, ev)
    assert set(r) == KEYS
    assert r["price_predates_event_h"] is None and r["after_last_trade"] is None
    assert r["price_predates_event_as_of"] == as_of and r["price_predates_event_time"] == ev


@pytest.mark.parametrize("rec", [None, {}, {"brief_price_as_of": 5, "event_time": object()},
                                 {"brief_price_as_of": AS_OF, "event_time": 12345}])
def test_never_raises(rec):
    r = crew._price_predates_event_record(rec)
    assert set(r) == KEYS and r["after_last_trade"] in (True, False, None)


def test_after_last_trade_is_a_bool():
    for ev in (HALT, AS_OF, "2026-11-25T00:00:00+00:00"):
        assert type(_rec(ev=ev)["after_last_trade"]) is bool


def test_no_bar_is_applied():
    """Any hours value is stored as is; nothing compares it to a threshold."""
    src = inspect.getsource(crew._price_predates_event_record)
    assert "secs > 0" in src and "3600" in src
    for n in ("3 *", "> 3", ">= 3", "STALE_AFTER", "config."):
        assert n not in src


# ── the trigger, through deep_analyze ────────────────────────────────────────

_EVENT = {"ticker": "NVDA", "source": "news", "title": "US halts Nvidia shipments",
          "text": "x", "published_at": HALT}


def _deep(event, as_of_utc=datetime(2026, 11, 26, 0, 59, tzinfo=timezone.utc)):
    seen = {}

    def fake_price(ticker, client, info=None):
        if info is not None:
            info.update(source="session_quote", as_of=as_of_utc, as_of_utc=as_of_utc,
                        is_stale=None)
        return 181.5

    def fake_brief(event, positions, client, current_price=None):
        return f"BRIEF {sorted(event.items())} price={current_price!r}"

    def fake_analyze(candidate, situation_brief="", regime_packet=None, trigger=None):
        seen.update(candidate=dict(candidate), brief=situation_brief, trigger=dict(trigger))
        return {"action": "HOLD", "ticker": "NVDA", "conviction": 5, "pass_to_risk": False}
    with ExitStack() as st:
        for p in [patch("agents.crew._get_price", fake_price),
                  patch("ibkr.IBKRClient", return_value=MagicMock()),
                  patch("context_engine.assemble_brief", fake_brief),
                  patch("agents.crew._get_positions", return_value={}),
                  patch("agents.analyst.analyze", fake_analyze),
                  patch("agents.market_regime.get_cached_regime", return_value={"regime": "Neutral"}),
                  patch("knowledge_loader.get_watchlist_entry", return_value={}),
                  patch("agents.crew._c6_bar_unrouted")]:
            st.enter_context(p)
        crew.deep_analyze(dict(event), {"relevant": True})
    return seen


def test_the_trigger_carries_the_keys():
    t = _deep(_EVENT)["trigger"]
    assert t["event_time"] == HALT and t["brief_price_as_of"] == AS_OF
    assert t["price_predates_event_as_of"] == AS_OF and t["price_predates_event_time"] == HALT
    assert t["price_predates_event_h"] == 4.02 and t["after_last_trade"] is True
    # beside row 9's keys, which are unchanged
    assert "brief_price_stale_derived" in t and "brief_price_session_open" in t


def test_a_filing_date_gives_none_on_the_trigger():
    ev = {k: v for k, v in _EVENT.items() if k != "published_at"}
    ev["filing_date"] = "2026-11-25"
    t = _deep(ev)["trigger"]
    assert t["event_time"] == "2026-11-25" and t["event_time_source"] == "filing_date"
    assert t["price_predates_event_h"] is None and t["after_last_trade"] is None


def test_an_unknown_price_time_gives_none_on_the_trigger():
    t = _deep(_EVENT, as_of_utc=None)["trigger"]
    assert t["brief_price_as_of"] is None
    assert t["price_predates_event_as_of"] is None and t["price_predates_event_time"] == HALT
    assert t["price_predates_event_h"] is None and t["after_last_trade"] is None


def test_the_brief_and_candidate_do_not_change():
    """The record is computed after the brief is built and is not an
    analyst input: the brief and the candidate are the same with the
    record's function stubbed out."""
    with_rec = _deep(_EVENT)
    with patch("agents.crew._price_predates_event_record", return_value={}):
        without = _deep(_EVENT)
    assert with_rec["brief"] == without["brief"]
    drop = lambda c: {k: v for k, v in c.items() if k != "held_as_of"}   # the run's own clock
    assert drop(with_rec["candidate"]) == drop(without["candidate"])
    assert set(with_rec["trigger"]) - set(without["trigger"]) == KEYS


def test_the_call_site_follows_row_9():
    src = inspect.getsource(crew.deep_analyze)
    row9 = "trigger.update(_brief_price_stale_record(trigger, brief_built_at))"
    new = "trigger.update(_price_predates_event_record(trigger))"
    assert src.count(new) == 1 and src.index(row9) < src.index(new)
    assert src.index(new) < src.index("result = analyze(candidate")


def test_the_analyst_reads_no_new_key():
    """The trigger reaches the prompt only through _addon_instructions,
    which reads path and earnings_phase; no new key is read anywhere but
    its writer."""
    root = pathlib.Path(crew.__file__).resolve().parent.parent
    hits = []
    for p in list(root.glob("*.py")) + list(root.glob("agents/*.py")) \
            + list(root.glob("ingestion/*.py")) + list(root.glob("scripts/*.py")):
        s = p.read_text(errors="ignore")
        if any(k in s for k in ("price_predates_event", "after_last_trade")):
            hits.append(p.relative_to(root).as_posix())
    assert sorted(hits) == ["agents/crew.py", "scripts/price_age_readout.py",   # offline readout
                            "scripts/shadow_registry_check.py"]
