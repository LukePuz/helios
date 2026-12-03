"""Earnings calendar check record (roadmap 04fc, record only): each refresh
writes one earnings_calendar_check activity row saying per ticker that it
was checked and the result (future_date / no_future_date / error, read or
write), whether a future row exists afterwards, the last print and whether
the name is held. A held name with no future row 60+ days after its last
print gets one WARNING. The table writes, the count returned and every
reader are unchanged; it never raises. No network, broker or DB."""
import inspect
import logging
import sys
import types
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest

from ingestion import earnings_calendar as ec

TODAY = date.today()
FUT = TODAY + timedelta(days=20)


class _Ticker:
    def __init__(self, t):
        self.t = t

    @property
    def calendar(self):
        if self.t == "AMD":
            raise ConnectionError("yahoo down")
        if self.t == "DRAM":
            return None
        if self.t == "IONQ":
            return {"Earnings Date": [TODAY - timedelta(days=30)]}
        return {"Earnings Date": [FUT]}


def _ctx(held=("NVDA", "IONQ"), last_print=None, has_future=None, error=None):
    last_print = last_print if last_print is not None else {
        "NVDA": TODAY - timedelta(days=5), "IONQ": TODAY - timedelta(days=61),
        "DRAM": None, "AMD": TODAY - timedelta(days=90), "TSLA": TODAY - timedelta(days=10)}
    has_future = has_future if has_future is not None else {
        "NVDA": True, "IONQ": False, "DRAM": False, "AMD": False, "TSLA": True}
    # A past print is a past earnings_calendar row (the cadence's "calendar"
    # source), which is where the record's last_print comes from.
    return {"held": set(held) if held is not None else None, "snapshot_age_min": 3.0,
            "last_print": {k: v for k, v in last_print.items() if v},
            "calendar_past": {k: [v] for k, v in last_print.items() if v}, "history": {},
            "has_future": has_future, "error": error}


def _refresh(monkeypatch, tickers=("NVDA", "IONQ", "DRAM", "AMD"), ctx=None, upsert=None,
             record=True, act_error=None):
    import config
    monkeypatch.setattr(config, "EARNINGS_CHECK_RECORD_ENABLED", record)
    fake = types.ModuleType("yfinance")
    fake.Ticker = _Ticker
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    ups = MagicMock(side_effect=upsert)
    with patch("knowledge_loader.get_all_tickers", return_value=list(tickers)), \
         patch("db.upsert_earnings_date", ups), \
         patch("catalyst_service.storage.upsert_earnings_from_sources"), \
         patch.object(ec, "_warn_catalyst_duplicates", return_value=[]), \
         patch("time.sleep"), \
         patch.object(ec, "_earnings_check_context", return_value=ctx or _ctx()) as cx, \
         patch("db.log_activity_direct", side_effect=act_error) as act:
        n = ec.refresh_all_earnings()
    return n, ups, act, cx


def _row(act):
    (stage, ticker, msg, sent, extra), _ = act.call_args
    assert stage == "earnings_calendar_check" and ticker == ""
    return extra, msg, sent


def test_each_ticker_is_recorded_with_its_result(monkeypatch):
    n, ups, act, _ = _refresh(monkeypatch)
    extra, msg, _ = _row(act)
    t = extra["tickers"]
    assert t["NVDA"]["result"] == "future_date" and t["NVDA"]["next_date"] == FUT.isoformat()
    assert t["NVDA"]["is_estimate"] is False
    assert t["IONQ"]["result"] == "no_future_date" and t["IONQ"]["error"] is None
    assert t["DRAM"]["result"] == "no_future_date"
    assert (t["AMD"]["result"], t["AMD"]["error"], t["AMD"]["error_at"]) == \
        ("error", "ConnectionError", "read")
    assert extra["counts"] == {"future_date": 1, "no_future_date": 2, "error": 1}
    assert extra["checked"] == 4 and n == 1
    assert "1 with a future date, 2 without, 1 errors" in msg


def test_the_context_is_attached_per_ticker(monkeypatch):
    _, _, act, cx = _refresh(monkeypatch)
    extra, _, _ = _row(act)
    assert cx.call_args.args[0] == ["AMD", "DRAM", "IONQ", "NVDA"]
    ionq = extra["tickers"]["IONQ"]
    assert ionq["held"] is True and ionq["has_future_row"] is False
    assert ionq["days_since_last_print"] == 61
    assert extra["tickers"]["DRAM"]["last_print"] is None
    assert extra["tickers"]["DRAM"]["days_since_last_print"] is None
    assert extra["held_read"] == "ok" and extra["snapshot_age_min"] == 3.0


def test_a_failed_write_is_an_error_at_write(monkeypatch):
    def upsert(t, d, **k):
        if t == "NVDA":
            raise RuntimeError("pool")
    _, _, act, _ = _refresh(monkeypatch, tickers=("NVDA", "TSLA"), upsert=upsert)
    t = _row(act)[0]["tickers"]
    assert (t["NVDA"]["result"], t["NVDA"]["error"], t["NVDA"]["error_at"]) == \
        ("error", "RuntimeError", "write")
    assert t["TSLA"]["result"] == "future_date"


def test_table_writes_and_count_are_the_same_with_the_record_off(monkeypatch):
    on = _refresh(monkeypatch)
    off = _refresh(monkeypatch, record=False)
    assert on[0] == off[0]
    assert on[1].call_args_list == off[1].call_args_list
    assert not off[2].called and not off[3].called


# --- the held-name warning ------------------------------------------------------

def _warns(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING
            and "no future earnings date" in r.getMessage()]


def test_held_name_without_a_future_row_60_days_on_warns(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=ec.log.name)
    _, _, act, _ = _refresh(monkeypatch)
    extra, _, sent = _row(act)
    w = _warns(caplog)
    assert len(w) == 1 and "IONQ (last print" in w[0].getMessage() and "61 d" in w[0].getMessage()
    assert "NVDA" not in w[0].getMessage() and "AMD" not in w[0].getMessage()   # AMD not held
    assert extra["held_no_future"] == ["IONQ"] and extra["warned"] == ["IONQ"]
    assert extra["warn_days"] == 60 and sent == "negative"


def test_59_days_or_no_last_print_does_not_warn(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=ec.log.name)
    ctx = _ctx(held=("IONQ", "DRAM"), last_print={"IONQ": TODAY - timedelta(days=59), "DRAM": None})
    _, _, act, _ = _refresh(monkeypatch, ctx=ctx)
    extra, _, sent = _row(act)
    assert not _warns(caplog)
    assert extra["held_no_future"] == ["DRAM", "IONQ"] and extra["warned"] == []
    assert sent == "neutral"


def test_the_threshold_is_the_config_value(monkeypatch, caplog):
    import config
    monkeypatch.setattr(config, "EARNINGS_HELD_NO_DATE_WARN_DAYS", 90)
    caplog.set_level(logging.INFO, logger=ec.log.name)
    _, _, act, _ = _refresh(monkeypatch)
    assert _row(act)[0]["warned"] == [] and not _warns(caplog)


def test_unknown_holdings_mean_no_warning(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=ec.log.name)
    _, _, act, _ = _refresh(monkeypatch, ctx=_ctx(held=None, error="OperationalError"))
    extra, _, _ = _row(act)
    assert extra["held_read"] == "error" and extra["context_error"] == "OperationalError"
    assert extra["tickers"]["IONQ"]["held"] is None and extra["warned"] == []
    assert not _warns(caplog)


# --- never raises ---------------------------------------------------------------

def test_a_failing_row_write_is_swallowed(monkeypatch, caplog):
    import config
    monkeypatch.setattr(config, "EARNINGS_CHECK_RECORD_ENABLED", True)
    caplog.set_level(logging.WARNING, logger=ec.log.name)
    with patch.object(ec, "_earnings_check_context", return_value=_ctx()), \
         patch("db.log_activity_direct", side_effect=RuntimeError("db down")):
        assert ec._record_earnings_checks({"NVDA": {"result": "future_date"}}) is None
    assert any("check record failed: RuntimeError" in r.getMessage() for r in caplog.records)


def test_a_failing_row_write_leaves_the_refresh_result(monkeypatch):
    ok = _refresh(monkeypatch)
    bad = _refresh(monkeypatch, act_error=RuntimeError("db down"))
    assert bad[2].called                       # the write was tried, and raised
    assert bad[0] == ok[0] == 1
    assert bad[1].call_args_list == ok[1].call_args_list


def test_the_context_read_is_read_only_and_swallows_errors():
    src = inspect.getsource(ec._earnings_check_context)
    for word in ("INSERT", "UPDATE", "DELETE", "commit("):
        assert word not in src
    assert "rollback()" in src
    with patch("db._get_conn", side_effect=RuntimeError("pool")):
        out = ec._earnings_check_context(["NVDA"], TODAY)
    assert out["error"] == "RuntimeError" and out["held"] is None


def test_the_context_read_maps_rows():
    cur = MagicMock()
    cur.fetchone.return_value = ({"NVDA": {}, "ionq": {}}, __import__("datetime").datetime.now(
        __import__("datetime").timezone.utc))
    at = __import__("datetime").datetime(2026, 8, 1, 13, tzinfo=__import__("datetime").timezone.utc)
    cur.fetchall.side_effect = [[("NVDA", TODAY - timedelta(days=5))], [("NVDA",)],
                                [("NVDA", TODAY - timedelta(days=5), at)],
                                [("NVDA", TODAY - timedelta(days=95))]]
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        out = ec._earnings_check_context(["NVDA", "IONQ"], TODAY)
    assert out["held"] == {"NVDA", "IONQ"} and out["error"] is None
    assert out["last_print"] == {"NVDA": TODAY - timedelta(days=5)}
    assert out["has_future"] == {"NVDA": True, "IONQ": False}
    assert out["history"] == {"NVDA": [(TODAY - timedelta(days=5), at)]}
    assert out["calendar_past"] == {"NVDA": [TODAY - timedelta(days=95)]}
    conn.rollback.assert_called_once()


# --- get_next_earnings_detail is unchanged -------------------------------------------

def test_detail_return_is_unchanged_and_the_error_class_is_kept(monkeypatch):
    fake = types.ModuleType("yfinance")
    fake.Ticker = _Ticker
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    ec._LAST_DETAIL_ERROR.clear()
    assert ec.get_next_earnings_detail("AMD") == (None, False)
    assert ec._LAST_DETAIL_ERROR["AMD"] == "ConnectionError"
    assert ec.get_next_earnings_detail("NVDA") == (FUT, False)
    assert "NVDA" not in ec._LAST_DETAIL_ERROR


def test_earnings_calendar_is_not_a_brief_module():
    from agents import analyst
    assert "ingestion.earnings_calendar" not in analyst._BRIEF_MODULES
