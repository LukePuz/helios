"""Earnings calendar check record, per ticker (record only, audit
2026-11-25-2256): catalyst_write (the SQLite catalyst-calendar write, which
can fail while the result says future_date) and the cadence estimate
est_next_print_from_cadence (last print + median gap, flagged as an
estimate; prints from earnings_calendar_history dates still current when
they came, plus earnings_calendar's past dates; prints under
EARNINGS_CADENCE_COLLAPSE_DAYS apart are one). Nothing reads either; the
table writes and the count are unchanged. No network, broker or DB."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from ingestion import earnings_calendar as ec

from test_earnings_check_record import _ctx, _refresh, _row

D = date(2026, 11, 25)


def _at(d, hour_utc=13):
    return datetime(d.year, d.month, d.day, hour_utc, tzinfo=timezone.utc)


# --- catalyst_write ------------------------------------------------------------------

def _refresh_cat(monkeypatch, cat_side_effect=None, cat_return="evt-1"):
    """refresh_all_earnings on NVDA, TSLA (future dates) and DRAM (none),
    with the catalyst write given (test_earnings_check_record._refresh
    stubs that write itself)."""
    import sys
    import types
    from unittest.mock import MagicMock
    import config
    from test_earnings_check_record import _Ticker
    monkeypatch.setattr(config, "EARNINGS_CHECK_RECORD_ENABLED", True)
    fake = types.ModuleType("yfinance")
    fake.Ticker = _Ticker
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    with patch("knowledge_loader.get_all_tickers", return_value=["NVDA", "TSLA", "DRAM"]), \
         patch("db.upsert_earnings_date", MagicMock()) as ups, \
         patch("catalyst_service.storage.upsert_earnings_from_sources",
               side_effect=cat_side_effect, return_value=cat_return) as cat, \
         patch.object(ec, "_warn_catalyst_duplicates", return_value=[]), \
         patch("time.sleep"), \
         patch.object(ec, "_earnings_check_context", return_value=_ctx()), \
         patch("db.log_activity_direct") as act:
        n = ec.refresh_all_earnings()
    return (n, ups, act), cat


def test_a_failed_catalyst_write_is_named_while_the_result_stays_future_date(monkeypatch):
    def cat(ticker, **k):
        if ticker == "NVDA":
            raise OSError("database is locked")
        return "evt-1"
    (n, ups, act), _ = _refresh_cat(monkeypatch, cat_side_effect=cat)
    extra, _, _ = _row(act)
    t = extra["tickers"]
    assert t["NVDA"]["result"] == "future_date"
    assert (t["NVDA"]["catalyst_write"], t["NVDA"]["catalyst_write_error"]) == ("error", "OSError")
    assert (t["TSLA"]["catalyst_write"], t["TSLA"]["catalyst_write_error"]) == ("ok", None)
    assert t["DRAM"]["catalyst_write"] is None          # no date, no write tried
    assert extra["catalyst_write_counts"] == {"ok": 1, "no_event": 0, "error": 1}
    assert n == 2 and ups.call_count == 2              # unchanged: both table writes, both counted


def test_a_write_that_returns_no_event_is_no_event(monkeypatch):
    (_, _, act), _ = _refresh_cat(monkeypatch, cat_return=None)
    t = _row(act)[0]["tickers"]
    assert t["NVDA"]["catalyst_write"] == "no_event" and t["TSLA"]["catalyst_write"] == "no_event"


def test_a_failed_table_write_tries_no_catalyst_write(monkeypatch):
    def upsert(t, d, **k):
        if t == "NVDA":
            raise RuntimeError("pool")
    _, _, act, _ = _refresh(monkeypatch, tickers=("NVDA", "TSLA"), upsert=upsert)
    t = _row(act)[0]["tickers"]
    assert t["NVDA"]["error_at"] == "write" and t["NVDA"]["catalyst_write"] is None


# --- which history dates are prints ---------------------------------------------------

def test_a_date_still_current_when_it_came_is_a_print():
    p1, p2 = date(2026, 10, 28), date(2026, 11, 20)
    hist = [(p1, _at(date(2026, 10, 27))), (p1, _at(p1)), (date(2027, 1, 28), _at(date(2026, 10, 29))),
            (p2, _at(date(2026, 11, 3))), (p2, _at(p2))]
    assert ec._cadence_prints(hist, D) == [p1, p2]


def test_a_moved_estimate_is_not_a_print():
    est, real = date(2026, 11, 4), date(2026, 11, 12)
    hist = [(est, _at(date(2026, 10, 30))), (real, _at(date(2026, 11, 2))), (real, _at(real))]
    assert ec._cadence_prints(hist, D) == [real]


def test_a_print_day_read_before_the_roll_counts_and_future_dates_do_not():
    p = date(2026, 11, 18)
    hist = [(p, _at(date(2026, 11, 17))), (date(2027, 2, 18), _at(date(2026, 11, 19)))]
    assert ec._cadence_prints(hist, D) == [p]
    assert ec._cadence_prints([(date(2026, 12, 3), _at(date(2026, 11, 20)))], D) == []
    assert ec._cadence_prints([(p, _at(date(2026, 11, 19)))], D) == []   # first seen after it came


def test_bad_history_rows_give_no_prints():
    assert ec._cadence_prints([(None, None), ("x", "y")], D) == []


# --- the estimate ------------------------------------------------------------------------

def test_median_gap_from_the_last_print_flagged_as_an_estimate():
    prints = [date(2026, 2, 20), date(2026, 5, 21), date(2026, 8, 20), date(2026, 11, 19)]
    e = ec._cadence_estimate(prints, 30)
    assert e["cadence_gaps_days"] == [90, 91, 91] and e["cadence_median_days"] == 91
    assert e["est_next_print_from_cadence"] == (date(2026, 11, 19) + timedelta(days=91)).isoformat()
    assert e["est_next_print_is_estimate"] is True and e["cadence_source"] == "cadence_estimate"
    assert e["cadence_none_reason"] is None and e["cadence_collapsed"] == 0


def test_prints_under_n_days_apart_are_one_the_later_kept():
    raw = [date(2026, 7, 22), date(2026, 7, 30), date(2026, 10, 28), date(2026, 10, 28)]
    e = ec._cadence_estimate(raw, 30)
    assert e["cadence_raw_prints"] == ["2026-07-22", "2026-07-30", "2026-10-28"]
    assert e["cadence_prints"] == ["2026-07-30", "2026-10-28"] and e["cadence_collapsed"] == 1
    assert e["cadence_gaps_days"] == [90] and e["est_next_print_from_cadence"] == "2027-01-26"
    assert ec._cadence_estimate(raw, None)["cadence_gaps_days"] == [8, 90]


def test_fewer_than_two_prints_is_none_with_the_reason():
    assert ec._cadence_estimate([], 30)["cadence_none_reason"] == "no_prints"
    assert ec._cadence_estimate([date(2026, 10, 28)], 30)["cadence_none_reason"] == "one_print"
    e = ec._cadence_estimate([date(2026, 10, 20), date(2026, 10, 28)], 30)
    assert e["cadence_none_reason"] == "one_print_after_collapse"
    assert e["est_next_print_from_cadence"] is None and e["cadence_median_days"] is None
    assert e["cadence_raw_prints"] == ["2026-10-20", "2026-10-28"]


def test_the_record_uses_both_sources_and_the_config(monkeypatch):
    import config
    ctx = _ctx()
    ctx["history"] = {"NVDA": [(date(2026, 8, 27), _at(date(2026, 8, 26)))]}
    ctx["calendar_past"] = {"NVDA": [date(2026, 5, 28), date(2026, 6, 5), date(2026, 8, 27)]}
    _, _, act, _ = _refresh(monkeypatch, ctx=ctx)
    extra = _row(act)[0]
    n = extra["tickers"]["NVDA"]
    assert n["cadence_raw_prints"] == ["2026-05-28", "2026-06-05", "2026-08-27"]
    assert n["cadence_prints"] == ["2026-06-05", "2026-08-27"] and n["cadence_gaps_days"] == [83]
    assert n["est_next_print_from_cadence"] == "2026-11-18"
    assert extra["tickers"]["IONQ"]["cadence_none_reason"] == "no_prints"
    assert (extra["cadence_sources"], extra["cadence_collapse_days"]) == (["history", "calendar"], 30)
    assert extra["cadence_estimated"] == 1
    monkeypatch.setattr(config, "EARNINGS_CADENCE_SOURCES", ("history",))
    _, _, act, _ = _refresh(monkeypatch, ctx=ctx)
    assert _row(act)[0]["tickers"]["NVDA"]["cadence_none_reason"] == "one_print"


def test_nothing_reads_the_estimate():
    import pathlib
    import subprocess
    root = pathlib.Path(ec.__file__).resolve().parent.parent
    hits = subprocess.run(["git", "-C", str(root), "grep", "-l", "est_next_print_from_cadence",
                           "--", "*.py", ":!tests"], capture_output=True, text=True).stdout.split()
    assert sorted(hits) == ["config.py", "ingestion/earnings_calendar.py",   # the writer and its comment
                            "scripts/held_side_readout.py"]                  # offline readout (read-only)


# --- last_print follows the cadence rule -------------------------------------------------

def test_a_moved_estimate_later_than_the_real_print_is_not_the_last_print(monkeypatch, caplog):
    """IONQ reported 09-20 after a 09-29 estimate was recorded first; the
    09-29 row is past by 11-25 but was never current on its day. last_print
    is the real 09-20, so days since it (and the WARNING) are measured from
    the print, as the cadence is."""
    import logging
    real, est = date(2026, 9, 20), date(2026, 9, 29)
    caplog.set_level(logging.INFO, logger=ec.log.name)
    ctx = _ctx(held=("IONQ",), last_print={"IONQ": est})   # the plain max picks the estimate
    ctx["calendar_past"] = {}
    ctx["history"] = {"IONQ": [(est, _at(date(2026, 9, 1))), (real, _at(date(2026, 9, 10))),
                               (real, _at(real)), (date(2026, 12, 20), _at(date(2026, 9, 21)))]}
    with patch("ingestion.earnings_calendar.date") as dmock:
        dmock.today.return_value = D
        dmock.fromisoformat = date.fromisoformat
        _, _, act, _ = _refresh(monkeypatch, tickers=("IONQ",), ctx=ctx)
    r = _row(act)[0]["tickers"]["IONQ"]
    assert r["last_print"] == real.isoformat() and r["last_print_max_any"] == est.isoformat()
    assert r["days_since_last_print"] == (D - real).days == 66
    assert r["last_print_source"] == "cadence_prints" and r["cadence_prints"] == [real.isoformat()]
    w = [x for x in caplog.records if "no future earnings date" in x.getMessage()]
    assert len(w) == 1 and "IONQ (last print 2026-09-20, 66 d" in w[0].getMessage()


def test_no_print_by_the_rule_means_no_last_print_and_no_warning(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO, logger=ec.log.name)
    est = date(2026, 9, 1)
    ctx = _ctx(held=("IONQ",), last_print={"IONQ": est})
    ctx["calendar_past"] = {}
    ctx["history"] = {"IONQ": [(est, _at(date(2026, 8, 1))), (date(2026, 12, 1), _at(date(2026, 8, 20)))]}
    # On D the 12-01 date is still ahead; on the real clock after 12-01 it
    # would become a print.
    with patch("ingestion.earnings_calendar.date") as dmock:
        dmock.today.return_value = D
        dmock.fromisoformat = date.fromisoformat
        _, _, act, _ = _refresh(monkeypatch, tickers=("IONQ",), ctx=ctx)
    r = _row(act)[0]["tickers"]["IONQ"]
    assert r["last_print"] is None and r["days_since_last_print"] is None
    assert r["last_print_max_any"] == est.isoformat()
    assert not [x for x in caplog.records if "no future earnings date" in x.getMessage()]
