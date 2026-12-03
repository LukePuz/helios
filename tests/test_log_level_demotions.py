"""Two third-party ERROR records lowered to WARNING, log level only:
ib_async's error 162 "HMDS query returned no data" (ibkr._HmdsNoDataAsWarning
on the ib_async.wrapper logger) and yfinance's 404 "No fundamentals data
found" for the ticker whose .calendar is being read
(ingestion.earnings_calendar._NoFundamentals404AsWarning). Other codes,
other 162 messages, other tickers and other loggers stay at ERROR, and the
request results and fallbacks are unchanged."""
import asyncio
import logging
import sys
import types

import ibkr
import ib_async as ibi
from ingestion import earnings_calendar as ec

HMDS = ("Historical Market Data Service error message:HMDS query returned no data: "
        "NVDA@SMART Trades")
PACING = "Historical Market Data Service error message:Historical data request pacing violation"


def _404(sym):
    return ('HTTP Error 404: {"quoteSummary":{"result":null,"error":{"code":"Not Found",'
            f'"description":"No fundamentals data found for symbol: {sym}"}}}}')


def _levels(caplog, name):
    return [(r.levelname, r.getMessage()[:20]) for r in caplog.records if r.name == name]


# --- (a) ib_async error 162 ---------------------------------------------------

def test_filter_is_installed_once_on_the_wrapper_logger():
    flt = [f for f in logging.getLogger("ib_async.wrapper").filters
           if isinstance(f, ibkr._HmdsNoDataAsWarning)]
    assert len(flt) == 1


def test_hmds_no_data_logged_as_warning_by_the_real_wrapper(caplog):
    caplog.set_level(logging.INFO, logger="ib_async.wrapper")
    ibi.IB().wrapper.error(85, 162, HMDS, "")
    recs = [r for r in caplog.records if r.name == "ib_async.wrapper"]
    assert [(r.levelno, r.levelname) for r in recs] == [(logging.WARNING, "WARNING")]
    assert recs[0].getMessage().startswith("Error 162, reqId 85: ")


def test_other_codes_and_other_162_messages_stay_error(caplog):
    caplog.set_level(logging.INFO, logger="ib_async.wrapper")
    w = ibi.IB().wrapper
    w.error(86, 162, PACING, "")
    w.error(87, 200, "No security definition has been found for the request", "")
    w.error(88, 354, "Requested market data is not subscribed. " + HMDS, "")
    assert [lv for lv, _ in _levels(caplog, "ib_async.wrapper")] == ["ERROR"] * 3


def test_same_text_on_another_logger_stays_error(caplog):
    caplog.set_level(logging.INFO)
    logging.getLogger("ib_async.client").error("Error 162, reqId 9: " + HMDS)
    ibkr.log.error("Error 162, reqId 9: " + HMDS)
    assert [r.levelname for r in caplog.records] == ["ERROR", "ERROR"]


def test_hmds_no_data_still_ends_the_request_with_no_bars():
    """The level change leaves ib_async's request handling as it was: the
    request's future ends with its (empty) result, as before."""
    async def run():
        w = ibi.IB().wrapper
        fut = w.startReq(85)
        w.error(85, 162, HMDS, "")
        return fut.done(), fut.result() if fut.done() else None, 85 in w._futures
    done, result, still_open = asyncio.run(run())
    assert done and result == [] and not still_open


def test_get_latest_price_fallback_unchanged(monkeypatch):
    calls = []

    def bars(ticker, duration="20 D", bar_size="1 day", **kw):
        calls.append(bar_size)
        return [] if bar_size == "1 min" else [{"close": 12.5}]
    monkeypatch.setattr(ibkr, "get_historical_bars", bars)
    assert ibkr.get_latest_price("NVDA") == 12.5
    assert calls == ["1 min", "1 day"]


# --- (b) yfinance 404 for a symbol without fundamentals -----------------------

class _FakeTicker:
    def __init__(self, ticker, logs, calendar=None):
        self.ticker, self._logs, self._calendar = ticker, logs, calendar

    @property
    def calendar(self):
        yf_log = logging.getLogger("yfinance")
        for m in self._logs:
            yf_log.error(m)
        return self._calendar


def _patch_yf(monkeypatch, logs, calendar=None):
    fake = types.ModuleType("yfinance")
    fake.Ticker = lambda t: _FakeTicker(t, logs, calendar)
    monkeypatch.setitem(sys.modules, "yfinance", fake)


def test_404_for_the_ticker_read_is_warning_and_result_unchanged(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    _patch_yf(monkeypatch, [_404("DRAM")])
    assert ec.get_next_earnings_detail("DRAM") == (None, False)
    assert [r.levelname for r in caplog.records if r.name == "yfinance"] == ["WARNING"]


def test_other_ticker_other_code_and_prefix_ticker_stay_error(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    _patch_yf(monkeypatch, [_404("QTUM"), _404("DRAMX"),
                            'HTTP Error 500: {"error":"No fundamentals data found for symbol: DRAM"}',
                            "HTTP Error 401: Unauthorized"])
    assert ec.get_next_earnings_detail("DRAM") == (None, False)
    assert [r.levelname for r in caplog.records if r.name == "yfinance"] == ["ERROR"] * 4


def test_filter_only_around_the_call(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    _patch_yf(monkeypatch, [])
    ec.get_next_earnings_detail("DRAM")
    assert not [f for f in logging.getLogger("yfinance").filters
                if isinstance(f, ec._NoFundamentals404AsWarning)]
    logging.getLogger("yfinance").error(_404("DRAM"))
    assert [r.levelname for r in caplog.records if r.name == "yfinance"] == ["ERROR"]


def test_filter_removed_when_calendar_raises(monkeypatch):
    class Boom:
        @property
        def calendar(self):
            raise RuntimeError("network")
    fake = types.ModuleType("yfinance")
    fake.Ticker = lambda t: Boom()
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    assert ec.get_next_earnings_detail("DRAM") == (None, False)
    assert not [f for f in logging.getLogger("yfinance").filters
                if isinstance(f, ec._NoFundamentals404AsWarning)]


def test_calendar_dates_still_parsed(monkeypatch):
    from datetime import date, timedelta
    d1 = date.today() + timedelta(days=10)
    _patch_yf(monkeypatch, [], calendar={"Earnings Date": [d1, d1 + timedelta(days=4)]})
    assert ec.get_next_earnings_detail("NVDA") == (d1, True)
