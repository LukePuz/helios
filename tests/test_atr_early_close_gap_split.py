"""Record only (audit 2026-11-26-2053 #4 and #5).

(1) stop_vol carries the stop ATR's window and how many of its bars fall on
NYSE early-close days (early_close_bars_in_window, early_close_dates). The
ATR, the stop and the sizing are unchanged; excluding or scaling such a bar
is Luke's.

(2) book_gap_risk's position rows carry gap_split: the window's gaps split
into weeknight (1 calendar day between the bars) and long_close (more than
1: weekends, holidays), each with n, p5, worst and nights past the stop.
No broker, DB or LLM.
"""
import inspect
import pathlib
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest

import config
import risk_manager
import tasks
import test_gap_risk as _gr
import test_vol_target_shadow as _vs

# ── (1) the ATR window's early-close bars ────────────────────────────────────

# 19 calendar days of IBKR daily bars into Monday 11-30: 11-26 (Thanksgiving)
# has no bar, 11-27 (13:00 close) has one.
_DAYS = [date(2026, 11, d) for d in (12, 13, 16, 17, 18, 19, 20, 23, 24, 25, 27, 30)]


def _ib_bars(days=_DAYS, fmt=lambda d: str(d)):
    return [{"time": fmt(d), "open": 100.0 + i, "high": 102.0 + i, "low": 99.0 + i,
             "close": 101.0 + i, "volume": 1000} for i, d in enumerate(days)]


def test_the_window_counts_the_early_close_bar():
    r = risk_manager._atr_window_record([str(d) for d in _DAYS], "ibkr")
    assert r == {"atr_window_source": "ibkr", "atr_window_bars": len(_DAYS) - 1,
                 "atr_window_first": "2026-11-13", "atr_window_last": "2026-11-30",
                 "early_close_bars_in_window": 1, "early_close_dates": ["2026-11-27"],
                 "atr_window_undated": 0}


def test_the_first_bar_is_not_in_the_window():
    """_compute_atr's first bar only gives the previous close: an early-close
    first bar is not one of the true ranges averaged."""
    days = [date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1)]
    r = risk_manager._atr_window_record(days)
    assert r["atr_window_bars"] == 2 and r["early_close_bars_in_window"] == 0
    assert r["atr_window_first"] == "2026-11-30"


@pytest.mark.parametrize("v, want", [
    ("2026-11-27", date(2026, 11, 27)), ("20261127", date(2026, 11, 27)),
    ("2026-11-27 00:00:00", date(2026, 11, 27)), (date(2026, 11, 27), date(2026, 11, 27)),
    (datetime(2026, 11, 27, 13, 0), date(2026, 11, 27)), ("x", None), (None, None), ("", None)])
def test_bar_dates_in_each_form(v, want):
    assert risk_manager._bar_day(v) == want


def test_undated_bars_make_the_count_unknown():
    """Review S2: a bar whose date did not parse might be an early close, so
    the count is None, never 0; the dated early closes found are listed."""
    r = risk_manager._atr_window_record(["2026-11-25", "junk", "2026-11-27", None])
    assert r["atr_window_bars"] == 3 and r["atr_window_undated"] == 2
    assert r["early_close_bars_in_window"] is None and r["early_close_dates"] == ["2026-11-27"]
    allbad = risk_manager._atr_window_record(["x", "y", "z"])
    assert allbad["early_close_bars_in_window"] is None and allbad["atr_window_undated"] == 2
    clean = risk_manager._atr_window_record(["2026-11-24", "2026-11-25"])
    assert clean["early_close_bars_in_window"] == 0 and clean["atr_window_undated"] == 0


def test_stop_vol_carries_undated_and_none_beside_an_atr():
    w = risk_manager._atr_window_record(["x", "y", "z"], "ibkr")
    with patch.object(risk_manager, "_vol_shadow_bars", lambda t, n: []):
        sv = risk_manager._vol_shadow_record("NVDA", 130.0, 1, 0, 120.0, 4.0, 2.5, 1e5,
                                             atr_window=w)["stop_vol"]
    assert sv["atr_window_undated"] == 2 and sv["early_close_bars_in_window"] is None


def test_the_docstring_states_the_calendar_coverage():
    import market_calendar
    first = min(market_calendar.NYSE_EARLY_CLOSES).isoformat()
    assert first == "2026-11-27" and first in risk_manager._atr_window_record.__doc__


@pytest.mark.parametrize("dates", [None, [], ["2026-11-27"], 5])
def test_the_window_record_never_raises(dates):
    r = risk_manager._atr_window_record(dates)
    assert "early_close_bars_in_window" in r


def test_the_calendar_is_market_calendars():
    import market_calendar
    days = sorted(market_calendar.NYSE_EARLY_CLOSES)
    r = risk_manager._atr_window_record(["2025-01-02"] + [d.isoformat() for d in days])
    assert r["early_close_bars_in_window"] == len(days)


def test_get_atr_is_unchanged_and_records_the_window():
    bars = _ib_bars()
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = False
    with patch("ibkr.get_historical_bars", return_value=bars):
        atr = rm.get_atr("NVDA")
    hlc = [{"h": b["high"], "l": b["low"], "c": b["close"]} for b in bars]
    assert atr == risk_manager._compute_atr(hlc)
    assert rm.last_atr_window["early_close_dates"] == ["2026-11-27"]
    assert rm.last_atr_window["atr_window_source"] == "ibkr"


def test_the_ibkr_compact_date_form_is_read():
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = False
    with patch("ibkr.get_historical_bars", return_value=_ib_bars(fmt=lambda d: d.strftime("%Y%m%d"))):
        rm.get_atr("NVDA")
    assert rm.last_atr_window["early_close_bars_in_window"] == 1


def test_the_cached_path_records_price_history():
    rows = [{"date": d, "high": 2.0, "low": 1.0, "close": 1.5} for d in _DAYS]
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = True
    with patch("db.get_price_history", return_value=rows):
        rm.get_atr("NVDA")
    assert rm.last_atr_window["atr_window_source"] == "price_history"
    assert rm.last_atr_window["early_close_dates"] == ["2026-11-27"]


def test_a_failed_fetch_records_no_window():
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = False
    rm.last_atr_window = {"stale": True}
    with patch("ibkr.get_historical_bars", side_effect=RuntimeError("down")):
        assert rm.get_atr("NVDA") is None
    assert rm.last_atr_window is None


def test_the_fetched_bars_are_unchanged():
    with patch("ibkr.get_historical_bars", return_value=_ib_bars()):
        got = risk_manager._fetch_bars_for_atr("NVDA")
    assert all(set(b) == {"h", "l", "c"} for b in got)


class _NoGetBar(dict):
    """A bar row that reads by key but raises on .get (the stash's read)."""
    def get(self, *a, **k):
        raise RuntimeError("no get")


class _RaisingDiag:
    """A thread-local stand-in whose dates/source can't be set."""
    def __setattr__(self, name, value):
        if name in ("dates", "source"):
            raise RuntimeError("no stash")
        object.__setattr__(self, name, value)


def _no_stash(fetch, *args):
    """The fetcher's result with the stash a no-op: what it returned before."""
    with patch.object(risk_manager, "_stash_atr_dates", lambda *a, **k: None):
        return fetch(*args)


@pytest.mark.parametrize("cached", [False, True])
def test_a_bar_that_raises_on_get_leaves_the_bars_and_atr_unchanged(cached):
    raw = [_NoGetBar(b, date=b["time"]) for b in _ib_bars()]
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = cached
    target = "db.get_price_history" if cached else "ibkr.get_historical_bars"
    fetch = risk_manager._cached_bars_for_atr if cached else risk_manager._fetch_bars_for_atr
    with patch(target, return_value=raw):
        want = _no_stash(fetch, "NVDA")
        got = fetch("NVDA")
        atr = rm.get_atr("NVDA")
    assert got == want and len(got) == len(raw)
    assert atr == risk_manager._compute_atr(want) is not None
    assert rm.last_atr_window is None                     # dates unknown, no window


def test_a_stash_that_cannot_write_leaves_the_bars_and_atr_unchanged(monkeypatch):
    bars = _ib_bars()
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = False
    with patch("ibkr.get_historical_bars", return_value=bars):
        want = _no_stash(risk_manager._fetch_bars_for_atr, "NVDA")
        want_atr = risk_manager._compute_atr(want)
        monkeypatch.setattr(risk_manager, "_ATR_DIAG", _RaisingDiag())
        assert risk_manager._fetch_bars_for_atr("NVDA") == want
        assert rm.get_atr("NVDA") == want_atr
    assert rm.last_atr_window is None


def test_the_stash_never_raises():
    risk_manager._stash_atr_dates(None, "time", "ibkr")             # not iterable
    risk_manager._stash_atr_dates([object()], "time", "ibkr")       # no .get
    assert getattr(risk_manager._ATR_DIAG, "dates", "unset") is None


def _size_with_ib(monkeypatch, on, bars):
    monkeypatch.setattr(config, "VOL_TARGET_SIZING_SHADOW_ENABLED", on)
    monkeypatch.setattr(config, "SETUP_GATES_ENABLED", False, raising=False)
    monkeypatch.setattr(risk_manager, "SETUP_GATES_ENABLED", False, raising=False)
    monkeypatch.setattr(risk_manager, "_vol_shadow_bars", lambda t, w: _vs._bars(_vs._closes(25)))
    with patch("risk_manager.TRADING_ENV", "paper"), patch("db.get_state", side_effect=_vs._state), \
         patch("db.set_state"), patch("ibkr.get_historical_bars", return_value=bars):
        rm = risk_manager.RiskManager(_vs._client())
        rm.quiet_fallback_alert = True
        return rm.size_position("NVDA", conviction=8, bucket="Compounder", regime="Risk-On",
                                price=130.0)


def test_stop_vol_carries_the_window_and_sizing_is_unchanged(monkeypatch):
    bars = _ib_bars()
    on, off = _size_with_ib(monkeypatch, True, bars), _size_with_ib(monkeypatch, False, bars)
    sv = on["stop_vol"]
    assert sv["atr"] is not None and sv["early_close_bars_in_window"] == 1
    assert sv["early_close_dates"] == ["2026-11-27"] and sv["atr_window_bars"] == len(bars) - 1
    assert sv["atr_window_source"] == "ibkr"
    assert _vs._without_shadow(on) == off               # stop, shares and the rest unchanged


def test_stop_vol_without_an_atr_records_none(monkeypatch):
    s = _vs._size(monkeypatch, True, bars=_vs._bars(_vs._closes(25)))   # mocked stop: no get_atr
    sv = s["stop_vol"]
    assert sv["atr"] is None and sv["early_close_bars_in_window"] is None
    assert sv["early_close_dates"] == [] and sv["atr_window_bars"] is None


def test_the_vol_record_takes_the_window_only_beside_an_atr():
    w = risk_manager._atr_window_record([str(d) for d in _DAYS], "ibkr")
    with patch.object(risk_manager, "_vol_shadow_bars", lambda t, n: []):
        with_atr = risk_manager._vol_shadow_record("NVDA", 130.0, 1, 0, 120.0, 4.0, 2.5, 1e5,
                                                   atr_window=w)["stop_vol"]
        no_atr = risk_manager._vol_shadow_record("NVDA", 130.0, 1, 0, 120.0, None, None, 1e5,
                                                 atr_window=w)["stop_vol"]
    assert with_atr["early_close_bars_in_window"] == 1
    assert no_atr["early_close_bars_in_window"] is None and no_atr["early_close_dates"] == []


# ── (2) the gap split ────────────────────────────────────────────────────────

@pytest.mark.parametrize("a, b, want", [
    ("2026-11-20", "2026-11-23", 3), ("2026-11-24", "2026-11-25", 1),
    ("2026-11-25", "2026-11-27", 2), (date(2026, 12, 24), date(2026, 12, 28), 4),
    (datetime(2026, 11, 24, 16), "2026-11-25", 1), ("x", "2026-11-25", None), (None, None, None)])
def test_gap_span_days(a, b, want):
    assert tasks._gap_span_days(a, b) == want


def _week_bars(n_weeks=60, close0=100.0):
    """Mon-Fri bars: Monday's gap is -3%, Friday's -1%, the rest +0.5%."""
    out, c, d = [], close0, date(2025, 1, 6)       # a Monday
    while len(out) < n_weeks * 5:
        if d.weekday() < 5:
            g = {0: -0.03, 4: -0.01}.get(d.weekday(), 0.005) if out else 0.0
            o = c * (1 + g)
            out.append({"date": d.isoformat(), "open": o, "close": o})
            c = o
        d += timedelta(days=1)
    return out


def test_the_split_separates_weekend_from_weeknight_gaps():
    bars = {"ANET": _week_bars()}
    close = bars["ANET"][-1]["close"]
    out = tasks._book_gap_risk({"ANET": _gr._pos(0.10, px=close)}, _gr.PV, {"ANET": close * 0.98}, bars)
    p = out["positions"][0]
    s = p["gap_split"]
    assert s["undated"] == 0 and s["weeknight"]["n"] + s["long_close"]["n"] == p["n_gaps"] == 250
    assert s["long_close"]["n"] == 50                    # 50 Mondays in the last 250 gaps
    assert s["long_close"]["worst_pct"] == pytest.approx(-3.0)
    assert s["long_close"]["p5_pct"] == pytest.approx(-3.0)
    assert s["weeknight"]["worst_pct"] == pytest.approx(-1.0)
    # a 2% stop: every Monday is past it, no weeknight is
    assert s["long_close"]["nights_past_stop"] == 50 and s["weeknight"]["nights_past_stop"] == 0
    assert p["nights_past_stop"] == 50
    assert date.fromisoformat(s["long_close"]["worst_date"]).weekday() == 0     # a Monday


def test_the_other_fields_do_not_depend_on_the_split():
    bars = {"ANET": _week_bars(), "NVDA": _gr._bars([0.01, -0.02] * 130)}
    pos = {t: _gr._pos(0.1, px=b[-1]["close"]) for t, b in bars.items()}
    stops = {t: b[-1]["close"] * 0.95 for t, b in bars.items()}
    with_split = tasks._book_gap_risk(pos, _gr.PV, stops, bars)
    with patch.object(tasks, "_gap_split", lambda *a, **k: None):
        without = tasks._book_gap_risk(pos, _gr.PV, stops, bars)
    for p in with_split["positions"]:
        assert p.pop("gap_split") is not None
    for p in without["positions"]:
        assert p.pop("gap_split") is None
    assert with_split == without


def test_consecutive_calendar_days_are_all_weeknight():
    """test_gap_risk's fixture bars are one calendar day apart."""
    bars = {"ANET": _gr._bars([0.01] * 20)}
    out = tasks._book_gap_risk({"ANET": _gr._pos(0.1, px=bars["ANET"][-1]["close"])}, _gr.PV, {}, bars)
    s = out["positions"][0]["gap_split"]
    assert s["weeknight"]["n"] == 20 and s["long_close"]["n"] == 0
    assert s["long_close"]["p5_pct"] is None and s["weeknight"]["nights_past_stop"] is None


def test_undated_bars_are_in_neither_kind():
    bars = _gr._bars([0.01] * 5)
    bars[3]["date"] = "junk"
    out = tasks._book_gap_risk({"ANET": _gr._pos(0.1, px=bars[-1]["close"])}, _gr.PV, {}, {"ANET": bars})
    s = out["positions"][0]["gap_split"]
    assert s["undated"] == 2 and s["weeknight"]["n"] == 3


def test_out_of_order_dates_are_undated_so_the_counts_add_up():
    bars = _gr._bars([0.01] * 6)
    bars[3]["date"], bars[4]["date"] = bars[4]["date"], bars[3]["date"]
    bars[5]["date"] = bars[4]["date"]          # spans 1, 1, 2, -1, 0, 3
    out = tasks._book_gap_risk({"ANET": _gr._pos(0.1, px=bars[-1]["close"])}, _gr.PV, {}, {"ANET": bars})
    p = out["positions"][0]
    s = p["gap_split"]
    assert s["weeknight"]["n"] + s["long_close"]["n"] + s["undated"] == p["n_gaps"] == 6
    assert s["undated"] == 2 and s["weeknight"]["n"] == 2 and s["long_close"]["n"] == 2


def test_a_split_that_raises_stays_on_its_row():
    bars = {"ANET": _week_bars(), "NVDA": _gr._bars([0.01, -0.02] * 130)}
    pos = {t: _gr._pos(0.1, px=b[-1]["close"]) for t, b in bars.items()}
    with patch.object(tasks, "_gap_split", side_effect=RuntimeError("x")):
        out = tasks._book_gap_risk(pos, _gr.PV, {}, bars)
    assert out["read"] == "ok" and out["n_common_nights"] > 0
    assert all(p["gap_split"] == {"error": "RuntimeError"} for p in out["positions"])


def test_the_definition_is_stated():
    assert "long_close" in tasks._GAP_RISK_DEFINITIONS["gap_split"]


# ── registry and readers ─────────────────────────────────────────────────────

def test_both_records_ride_existing_stages():
    import scripts.shadow_registry_check as reg
    by = {s["stage"]: s for s in reg.STAGES}
    assert by["stop_vol"]["sources"] == (reg._risk("stop_vol"),)
    assert by["book_gap_risk"]["sources"] == (reg._stage("book_gap_risk"),)
    # No stage of their own (not a count site: the count lives in
    # test_shadow_registry_check.EXPECTED_STAGES).
    assert not any(k in s["stage"] for s in reg.STAGES for k in ("early_close", "gap_split", "atr_window"))


def test_nothing_reads_the_new_keys():
    root = pathlib.Path(tasks.__file__).resolve().parent
    hits = []
    for p in list(root.glob("*.py")) + list(root.glob("agents/*.py")) + list(root.glob("scripts/*.py")):
        s = p.read_text(errors="ignore")
        if any(k in s for k in ("early_close_bars_in_window", "gap_split", "atr_window_")):
            hits.append(p.relative_to(root).as_posix())
    assert sorted(hits) == ["risk_manager.py", "tasks.py"]
