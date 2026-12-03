"""assess_sector_regime records which Markov chain its markov score used
(signals.markov_source): the XLK/SPY ratio chain, or the ETF's own price
chain after a fetch exception, a short aligned history or an unavailable
ratio chain. The fallback logs a WARNING. Log-only: the score is the one
_score_markov gives the packet used, as before. No network, DB or broker."""
import logging
from datetime import date, timedelta
from unittest.mock import patch

import pandas as pd
import pytest

from agents import market_regime as mr

OWN = {"available": False, "notes": "own chain thin"}
RATIO = {"available": True, "state": "Bull", "stickiness": 0.9, "signal": 0.4,
         "notes": "ratio chain"}


def _bars(n=171):
    last = date.today()
    return [{"date": (last - timedelta(days=n - 1 - i)).isoformat(), "open": 100 + i * 0.1,
             "high": 101 + i * 0.1, "low": 99 + i * 0.1, "close": 100 + i * 0.1,
             "volume": 1_000_000} for i in range(n)]


class _FakeTicker:
    def __init__(self, sym, days, fail):
        self.sym, self.days, self.fail = sym, days, fail

    def history(self, period="10y"):
        if self.sym in self.fail:
            raise self.fail[self.sym]
        idx = pd.date_range("2016-01-04", periods=self.days[self.sym], freq="B")
        return pd.DataFrame({"Close": [100.0 + i * 0.01 for i in range(len(idx))]}, index=idx)


def _run(days=None, fail=None, from_closes=RATIO, own=OWN):
    days = days or {"XLK": 600, "SPY": 600}
    fail = fail or {}
    with patch("agents.market_regime._fetch_bars", return_value=_bars()), \
         patch("agents.market_regime.completed_bars", side_effect=lambda b: b), \
         patch("ingestion.macro.get_macro_snapshot", return_value={}), \
         patch("db.get_price_history_bulk", return_value={}), \
         patch("yfinance.Ticker", side_effect=lambda s: _FakeTicker(s, days, fail)), \
         patch("agents.markov_regime.get_markov_packet_from_closes",
               return_value=from_closes) as fc, \
         patch("agents.markov_regime.get_markov_packet", return_value=own) as own_chain, \
         patch("db.log_regime") as log_regime:
        packet = mr.assess_sector_regime("XLK", breadth_tickers=["A"], regime_type="sector",
                                         record_shadow=False)
    return packet, log_regime.call_args.args[3], fc, own_chain


def test_ratio_chain_is_recorded_and_nothing_is_warned(caplog):
    caplog.set_level(logging.DEBUG, logger="agents.market_regime")
    packet, logged, fc, own_chain = _run()
    src = packet["signals"]["markov_source"]
    assert src == {"source": "ratio", "reason": None, "error": None, "ratio_points": 600,
                   "own_chain_available": None}
    assert logged["markov_source"] == src
    assert not own_chain.called and fc.call_args.kwargs["label"] == "XLK/SPY ratio"
    assert packet["signals"]["markov"]["score"] == mr._score_markov(RATIO, label="XLK")[0]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING
                and "Markov" in r.getMessage()]


def test_spy_fetch_exception_falls_back_with_its_class_and_a_warning(caplog):
    """Tonight's case: the SPY 10y fetch failed, XLK used its own chain."""
    caplog.set_level(logging.DEBUG, logger="agents.market_regime")
    packet, logged, fc, own_chain = _run(fail={"SPY": ConnectionError("SPY 10y failed")})
    src = packet["signals"]["markov_source"]
    assert src == {"source": "own_chain_fallback", "reason": "exception",
                   "error": "ConnectionError", "ratio_points": None,
                   "own_chain_available": False}
    assert logged["markov_source"] == src
    own_chain.assert_called_once_with("XLK")
    assert not fc.called
    warn = [r for r in caplog.records if r.levelno == logging.WARNING and "Markov" in r.getMessage()]
    assert len(warn) == 1
    msg = warn[0].getMessage()
    assert "exception: ConnectionError: SPY 10y failed" in msg and "XLK's own price chain" in msg
    assert packet["signals"]["markov"]["score"] == mr._score_markov(OWN, label="XLK")[0]


def test_short_aligned_history_falls_back():
    packet, *_ = _run(days={"XLK": 400, "SPY": 600})
    src = packet["signals"]["markov_source"]
    assert (src["source"], src["reason"], src["error"], src["ratio_points"]) == \
        ("own_chain_fallback", "short_ratio_history", None, 400)


def test_unavailable_ratio_chain_falls_back_and_own_chain_availability_is_recorded():
    own = {"available": True, "state": "Bear", "stickiness": 0.8, "signal": -0.3, "notes": "own"}
    packet, _, fc, own_chain = _run(from_closes={"available": False, "notes": "thin"}, own=own)
    src = packet["signals"]["markov_source"]
    assert (src["source"], src["reason"], src["own_chain_available"]) == \
        ("own_chain_fallback", "ratio_chain_unavailable", True)
    assert fc.called and own_chain.called
    assert packet["signals"]["markov"]["score"] == mr._score_markov(own, label="XLK")[0]


def test_sector_fetch_exception_is_named():
    packet, *_ = _run(fail={"XLK": KeyError("Close")})
    src = packet["signals"]["markov_source"]
    assert (src["reason"], src["error"]) == ("exception", "KeyError")


def test_exception_inside_the_ratio_chain_is_named():
    """An error in the chain build itself, after the aligned days were counted."""
    days, fail = {"XLK": 600, "SPY": 600}, {}
    with patch("agents.market_regime._fetch_bars", return_value=_bars()), \
         patch("agents.market_regime.completed_bars", side_effect=lambda b: b), \
         patch("ingestion.macro.get_macro_snapshot", return_value={}), \
         patch("db.get_price_history_bulk", return_value={}), \
         patch("yfinance.Ticker", side_effect=lambda s: _FakeTicker(s, days, fail)), \
         patch("agents.markov_regime.get_markov_packet_from_closes",
               side_effect=ValueError("bad series")), \
         patch("agents.markov_regime.get_markov_packet", return_value=OWN), \
         patch("db.log_regime"):
        packet = mr.assess_sector_regime("XLK", breadth_tickers=["A"], regime_type="sector",
                                         record_shadow=False)
    src = packet["signals"]["markov_source"]
    assert (src["source"], src["reason"], src["error"], src["ratio_points"]) == \
        ("own_chain_fallback", "exception", "ValueError", 600)


@pytest.mark.parametrize("kw", [{}, {"fail": {"SPY": RuntimeError("x")}},
                                {"days": {"XLK": 100, "SPY": 100}}])
def test_score_regime_and_reasoning_do_not_mention_the_record(kw):
    packet, *_ = _run(**kw)
    assert "markov_source" not in packet["reasoning"]
    assert "own_chain_fallback" not in packet["reasoning"]
    assert set(packet) >= {"regime", "score", "confidence", "signals", "reasoning"}


def test_market_regime_is_not_a_brief_module():
    from agents import analyst
    assert "agents.market_regime" not in analyst._BRIEF_MODULES
