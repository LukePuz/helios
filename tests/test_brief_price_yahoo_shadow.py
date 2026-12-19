"""Brief price vs Yahoo (record only, audit 2026-11-25-2256 / 04fe): when an
event brief's price is the latest quote's stale daily-bar fallback in
regular hours, deep_analyze queues tasks.brief_price_yahoo_shadow on ops and
marks provenance.trigger.brief_price_yahoo "queued". It reads no Yahoo bar
itself (yfinance's cookie and crumb requests ignore the request timeout).
The task writes one activity_feed row (stage brief_price_yahoo) with the
last 1-minute bar at or before the brief build time: its age and the % gap
to the brief price. The brief, its price, the sizing price and the template
shas are unchanged. Also: the sizing record names the quote's own bars.
No broker, DB, network or LLM."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from agents import crew

REAL = crew._brief_yahoo_queue   # conftest stubs it per test
NOW = datetime(2026, 11, 25, 14, 42, 58, tzinfo=timezone.utc)   # 09:42:58 ET
BUILT = NOW.isoformat()
STALE = {"source": "latest_quote", "quote_price_source": "daily_fallback", "is_stale": True}
_EVENT = {"ticker": "NVDA", "source": "news", "title": "futures sink", "text": "x"}


def _bars(last_close=106.0, last_start=NOW - timedelta(seconds=30), n=3):
    idx = pd.DatetimeIndex([last_start - timedelta(minutes=n - 1 - i) for i in range(n)])
    return pd.DataFrame({"Close": [100.0] * (n - 1) + [last_close]}, index=idx)


@pytest.fixture
def rth():
    with patch("market_data.is_market_hours", return_value=True):
        yield


@pytest.fixture
def aa():
    """The task's apply_async; no Yahoo read may happen on the verdict path."""
    with patch("tasks.brief_price_yahoo_shadow.apply_async") as a, \
         patch("quote_fallback.minute_bars", side_effect=AssertionError("read on the verdict path")):
        yield a


# --- the queue call (verdict path) ------------------------------------------------

def test_stale_daily_fallback_in_rth_queues_the_task_and_marks_it(rth, aa):
    import tasks
    with patch("tasks.publish_bounded", return_value="ok") as pb:
        m = REAL("NVDA", 100.0, dict(STALE), BUILT, now=NOW)
    assert m == {"status": "queued", "queued_at": NOW.isoformat(), "error": None}
    (task, args), kw = pb.call_args
    assert task is tasks.brief_price_yahoo_shadow
    assert args == ["NVDA", 100.0, BUILT, NOW.isoformat()] and kw == {"queue": "ops", "expires": 600}
    # through the bounded publish: a fresh short-timeout connection, one attempt
    m = REAL("NVDA", 100.0, dict(STALE), BUILT, now=NOW)
    assert aa.call_args.kwargs["retry_policy"] == {"max_retries": 0}
    assert aa.call_args.kwargs["connection"] is not None


def test_a_publish_status_error_is_not_queued_with_its_class(rth):
    with patch("tasks.publish_bounded", return_value="error:OperationalError"):
        m = REAL("NVDA", 100.0, dict(STALE), BUILT, now=NOW)
    assert m["status"] == "not_queued" and m["error"] == "OperationalError"


def test_a_failed_publish_is_named_and_swallowed(rth):
    with patch("tasks.brief_price_yahoo_shadow.apply_async",
               side_effect=ConnectionError("broker")):
        m = REAL("NVDA", 100.0, dict(STALE), BUILT, now=NOW)
    assert m["status"] == "not_queued" and m["error"] == "ConnectionError"


@pytest.mark.parametrize("info", [
    {"source": "latest_quote", "quote_price_source": "1min", "is_stale": False},
    {"source": "latest_quote", "quote_price_source": "1min", "is_stale": True},
    {"source": "latest_quote", "quote_price_source": "daily_fallback", "is_stale": False},
    {"source": "session_quote", "quote_price_source": None, "is_stale": None},
    {"source": "yfinance_info", "quote_price_source": None, "is_stale": None},
    {}, None])
def test_no_queue_unless_stale_daily_fallback(rth, aa, info):
    assert REAL("NVDA", 100.0, info, BUILT, now=NOW) is None
    assert not aa.called


def test_no_queue_outside_regular_hours(aa):
    with patch("market_data.is_market_hours", return_value=False):
        assert REAL("NVDA", 100.0, dict(STALE), BUILT, now=NOW) is None
    assert not aa.called


def test_no_queue_when_switched_off_or_no_price(rth, aa, monkeypatch):
    import config
    assert REAL("NVDA", None, dict(STALE), BUILT, now=NOW) is None
    monkeypatch.setattr(config, "BRIEF_PRICE_YAHOO_SHADOW_ENABLED", False)
    assert REAL("NVDA", 100.0, dict(STALE), BUILT, now=NOW) is None
    assert not aa.called


def test_a_raising_market_hours_check_means_no_queue(aa):
    with patch("market_data.is_market_hours", side_effect=RuntimeError("calendar")):
        assert REAL("NVDA", 100.0, dict(STALE), BUILT, now=NOW) is None
    assert not aa.called


# --- the ops task -----------------------------------------------------------------------

def _task(bars=None, side_effect=None, built=BUILT, queued=None, log_error=None):
    import tasks
    mb = MagicMock(return_value=_bars() if bars is None else bars, side_effect=side_effect)
    with patch("quote_fallback.minute_bars", mb), \
         patch("db.log_activity", side_effect=log_error) as act:
        assert tasks.brief_price_yahoo_shadow("NVDA", 100.0, built, queued) is None
    return act, mb


def _rec(act):
    (stage, ticker, msg, sent, extra), _ = act.call_args
    assert stage == "brief_price_yahoo" and ticker == "NVDA" and sent == "neutral"
    return extra, msg


_ROW_KEYS = {"brief_built_at", "queued_at", "started_at", "queue_delay_s", "status", "source",
             "bar_at", "bar_age_s", "bar_in_rth", "yahoo_vs_brief_pct", "elapsed_s", "error"}


def test_the_task_records_bar_age_at_the_build_time_and_the_gap():
    act, mb = _task(queued=NOW.isoformat())
    r, msg = _rec(act)
    assert set(r) == _ROW_KEYS
    assert r["status"] == "ok" and r["source"] == "yahoo_1m" and r["error"] is None
    assert r["brief_built_at"] == BUILT            # the join key, with the ticker
    assert r["bar_age_s"] == 30.0 and r["bar_in_rth"] is True
    assert r["yahoo_vs_brief_pct"] == 6.0 and "+6.000%" in msg
    assert r["queue_delay_s"] is not None and r["elapsed_s"] is not None
    assert mb.call_args.args == ("NVDA",) and mb.call_args.kwargs == {}
    assert "price" not in r and "yahoo_price" not in r


def test_a_bar_after_the_build_time_is_not_used():
    late = _bars(last_close=120.0, last_start=NOW + timedelta(minutes=2), n=1)
    r, _ = _rec(_task(bars=late)[0])
    assert r["status"] == "no_bar" and r["yahoo_vs_brief_pct"] is None and r["bar_at"] is None


def test_a_raising_read_is_a_named_error_row():
    from celery.exceptions import SoftTimeLimitExceeded
    for exc, name in ((ConnectionError("yahoo down"), "ConnectionError"),
                      (SoftTimeLimitExceeded(), "SoftTimeLimitExceeded")):
        r, msg = _rec(_task(side_effect=exc)[0])
        assert r["status"] == "error" and r["error"] == name and r["yahoo_vs_brief_pct"] is None
        assert set(r) == _ROW_KEYS and "gap n/a" in msg


def test_a_failing_row_write_is_swallowed():
    act, _ = _task(log_error=RuntimeError("db down"))
    assert act.called


def test_the_task_runs_on_its_own_name_with_time_limits():
    import tasks
    t = tasks.brief_price_yahoo_shadow
    assert t.name == "tasks.brief_price_yahoo_shadow" and t.ignore_result is True
    assert (t.soft_time_limit, t.time_limit) == (20, 30)


# --- deep_analyze: brief, price and trigger -------------------------------------------

def _deep(monkeypatch, shadow_on):
    import config
    monkeypatch.setattr(crew, "_brief_yahoo_queue", REAL)
    monkeypatch.setattr(config, "BRIEF_PRICE_YAHOO_SHADOW_ENABLED", shadow_on)
    seen = {}
    quote = {"mid": 100.0, "is_stale": True, "bar_time": "2026-11-24", "bar_time_utc": None,
             "price_source": "daily_fallback"}
    yf = MagicMock()

    def fake_brief(event, positions, client, current_price=None):
        return f"BRIEF {sorted(event.items())} {positions} price={current_price!r}"

    def fake_analyze(candidate, situation_brief="", regime_packet=None, trigger=None):
        seen.update(brief=situation_brief, trigger=trigger)
        return {"action": "HOLD", "ticker": "NVDA", "conviction": 5, "pass_to_risk": False}
    with ExitStack() as st:
        for p in [patch("market_data.get_session_quote", return_value=None),
                  patch("ingestion.polygon_stream.get_snapshot", return_value={}),
                  patch("market_data.get_latest_quotes", return_value={"NVDA": quote}),
                  patch.dict("sys.modules", {"yfinance": yf}),
                  patch("market_data.is_market_hours", return_value=True),
                  patch("quote_fallback.minute_bars",
                        side_effect=AssertionError("read on the verdict path")),
                  patch("ibkr.IBKRClient", return_value=MagicMock()),
                  patch("context_engine.assemble_brief", fake_brief),
                  patch("agents.crew._get_positions", return_value={}),
                  patch("agents.analyst.analyze", fake_analyze),
                  patch("agents.market_regime.get_cached_regime", return_value={"regime": "Neutral"}),
                  patch("knowledge_loader.get_watchlist_entry", return_value={}),
                  patch("agents.crew._c6_bar_unrouted")]:
            st.enter_context(p)
        seen["aa"] = st.enter_context(patch("tasks.brief_price_yahoo_shadow.apply_async"))
        crew.deep_analyze(dict(_EVENT), {"relevant": True})
    return seen


def test_deep_analyze_queues_and_leaves_brief_and_price_unchanged(monkeypatch):
    on, off = _deep(monkeypatch, True), _deep(monkeypatch, False)
    assert on["brief"] == off["brief"] and "price=100.0" in on["brief"]
    assert off["trigger"]["brief_price_yahoo"] is None and not off["aa"].called
    y = on["trigger"]["brief_price_yahoo"]
    assert y["status"] == "queued" and y["error"] is None
    args = on["aa"].call_args.kwargs["args"]
    assert args[:3] == ["NVDA", 100.0, on["trigger"]["brief_built_at"]]   # the join key
    drop = {"brief_price_yahoo", "brief_built_at", "brief_price_age_s",
            "brief_price_quote_age_s"}   # clock-relative, like brief_price_age_s
    assert ({k: v for k, v in on["trigger"].items() if k not in drop}
            == {k: v for k, v in off["trigger"].items() if k not in drop})
    assert on["trigger"]["brief_price"] == 100.0
    assert on["trigger"]["brief_price_quote_source"] == "daily_fallback"


def test_get_price_is_unchanged_by_the_switch(monkeypatch):
    import config
    quote = {"mid": 100.0, "is_stale": True, "bar_time": "2026-11-24", "bar_time_utc": None,
             "price_source": "daily_fallback"}
    out = []
    for flag in (True, False):
        monkeypatch.setattr(config, "BRIEF_PRICE_YAHOO_SHADOW_ENABLED", flag)
        info = {}
        with patch("market_data.get_session_quote", return_value=None), \
             patch("ingestion.polygon_stream.get_snapshot", return_value={}), \
             patch("market_data.get_latest_quotes", return_value={"NVDA": quote}), \
             patch("quote_fallback.minute_bars") as mb:
            out.append((crew._get_price("NVDA", None, info=info), dict(info)))
        assert not mb.called   # _get_price itself never reads Yahoo for this
    assert out[0] == out[1] and out[0][0] == 100.0


# --- template shas --------------------------------------------------------------------

def test_no_brief_or_prompt_module_is_touched():
    """crew, tasks and quote_fallback are not hashed into the brief or
    prompt template shas, so those shas cannot move with this record."""
    from agents import analyst
    for m in ("agents.crew", "tasks", "quote_fallback"):
        assert m not in analyst._BRIEF_MODULES
    import inspect
    assert "brief_price_yahoo" not in inspect.getsource(analyst)
    assert "brief_price_yahoo" not in inspect.getsource(__import__("knowledge_loader"))


def test_template_shas_do_not_depend_on_the_switch(monkeypatch):
    import config
    from agents import analyst
    a = analyst._template_shas()
    monkeypatch.setattr(config, "BRIEF_PRICE_YAHOO_SHADOW_ENABLED", False)
    assert analyst._template_shas() == a


# --- sizing record ----------------------------------------------------------------------

def test_sizing_record_names_the_quote_bars():
    rec = crew._arrival_record({}, 100.0, {"source": "latest_quote", "is_stale": True,
                                           "quote_price_source": "daily_fallback"})
    assert rec["sizing_price_source"] == "latest_quote"
    assert rec["sizing_price_quote_source"] == "daily_fallback"
    assert crew._arrival_record({}, 100.0, None)["sizing_price_quote_source"] is None
