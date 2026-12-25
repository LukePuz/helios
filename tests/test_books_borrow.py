"""books.borrow, tasks._log_borrow_snapshot and borrow fees in the readout
(record only). The sample rows are verbatim from IBKR's usa.txt, 2026-12-24."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

import config
from books import borrow
from books import measure as M

_REAL_FETCH = borrow.fetch          # conftest blocks the module's fetch per test

ROWS = """AMD|USD|ADVANCED MICRO DEVICES|4391|XXXXXXX31078|3.8518|0.2782|>10000000|BBG000BBQCY0|
BRK B|USD|BERKSHIRE HATHAWAY INC-CL B|72063691|XXXXXXX07026|3.8800|0.2500|9500000|BBG000DWG505|
BRKH|USD|BURTECH ACQUISITION CO- CL A|901035220|KYG1810A1085|-10.7558|14.8858|45000|BBG022JG3Q88|
NOFEE|USD|NO FEE LISTED|1|XXXXXXX00000|NA|NA|0||"""
TEXT = ("#BOF|2026.12.24|16:12:18\n#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|\n"
        + ROWS + "\n#EOF|4\n")
NOW = datetime(2026, 12, 21, 22, 10, tzinfo=timezone.utc)      # Monday 17:10 ET


def test_parse_reads_fee_shares_and_missing_fee():
    asof, rows = borrow.parse(TEXT)
    assert asof == "2026.12.24 16:12:18" and len(rows) == 4
    assert rows["AMD"] == {"fee": 0.2782, "available": 10_000_000, "capped": True}
    assert rows["BRKH"]["fee"] == 14.8858 and rows["BRKH"]["capped"] is False
    assert rows["NOFEE"] == {"fee": None, "available": 0, "capped": False}


@pytest.mark.parametrize("bad", [
    TEXT.replace("#EOF|4\n", ""),               # cut off before the end line
    TEXT.replace("#EOF|4", "#EOF|5"),           # rows lost
    "", "<html>not the file</html>"])
def test_incomplete_file_is_refused(bad):
    with pytest.raises(ValueError):
        borrow.parse(bad)


def test_snapshot_maps_share_classes_and_lists_absent_names():
    s = borrow.snapshot(["BRK.B", "AMD", "ZZZZ", "NOFEE", "AMD"], TEXT)
    assert s["rates"] == {"AMD": [0.2782, 10_000_000, True], "BRK.B": [0.25, 9_500_000, False],
                          "NOFEE": [None, 0, False]}
    assert s["not_listed"] == ["ZZZZ"] and s["file_rows"] == 4


def test_fetch_falls_back_to_the_second_host(monkeypatch):
    seen = []

    class FTP:
        def __init__(self, host, timeout):
            seen.append(host)
            if host == "a":
                raise OSError("down")
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, user, pw): assert (user, pw) == ("shortstock", "")
        def retrbinary(self, cmd, cb): cb(TEXT.encode())
    monkeypatch.setattr(borrow.ftplib, "FTP", FTP)
    assert _REAL_FETCH(hosts=("a", "b")) == TEXT and seen == ["a", "b"]
    with pytest.raises(OSError):
        _REAL_FETCH(hosts=("a",))


def test_fetch_drops_a_transfer_that_trickles_past_the_deadline(monkeypatch):
    clock = [0.0]
    seen = []

    class FTP:
        def __init__(self, host, timeout): seen.append(host)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, user, pw): pass
        def retrbinary(self, cmd, cb):
            for ch in TEXT:
                clock[0] += 19.0            # under the socket timeout every time
                cb(ch.encode())
    monkeypatch.setattr(borrow.ftplib, "FTP", FTP)
    monkeypatch.setattr(borrow.time, "monotonic", lambda: clock[0])
    with pytest.raises(TimeoutError):
        _REAL_FETCH(hosts=("a", "b"))
    assert seen == ["a"] and clock[0] < 100     # the second host is not tried after the deadline


def _run(now=NOW, done=frozenset(), fetch=lambda: TEXT):
    import tasks
    rows = []
    with patch("db.get_activity_shadow_keys", return_value=None if done is None else set(done)), \
         patch("knowledge_loader.get_all_tickers", return_value=["AMD", "BRK.B", "ZZZZ"]), \
         patch("db.log_activity", side_effect=lambda *a, **k: rows.append(a) or True):
        n = tasks._log_borrow_snapshot(now=now, fetch=fetch)
    return n, rows


@pytest.mark.switches(BORROW_SNAPSHOT_RECORD_ENABLED=True)
def test_one_row_per_trading_day():
    n, rows = _run()
    assert n == 1 and len(rows) == 1
    stage, ticker, _, _, extra = rows[0]
    assert stage == "borrow_snapshot" and ticker == ""
    assert extra["snapshot_date"] == "2026-12-21" and extra["rates"]["AMD"][0] == 0.2782
    assert extra["not_listed"] == ["ZZZZ"] and extra["file_asof"] == "2026.12.24 16:12:18"
    assert _run(done={extra["shadow_key"]}) == (0, [])


@pytest.mark.switches(BORROW_SNAPSHOT_RECORD_ENABLED=True)
def test_no_row_on_weekend_holiday_failed_read_or_failed_fetch():
    assert _run(now=datetime(2026, 12, 19, 22, 10, tzinfo=timezone.utc)) == (0, [])
    assert _run(now=datetime(2026, 12, 25, 22, 10, tzinfo=timezone.utc)) == (0, [])
    assert _run(done=None) == (0, [])

    def boom():
        raise OSError("no route")
    assert _run(fetch=boom) == (0, [])
    assert _run(fetch=lambda: TEXT.replace("#EOF|4", "#EOF|9")) == (0, [])


@pytest.mark.switches(BORROW_SNAPSHOT_RECORD_ENABLED=False)
def test_switch_off_never_fetches():
    def boom():
        raise AssertionError("fetched while off")
    assert _run(fetch=boom) == (0, [])


def test_shipped_default_is_on():
    import os
    src = open(os.path.join(os.path.dirname(config.__file__), "config.py")).read()
    assert "\nBORROW_SNAPSHOT_RECORD_ENABLED = True\n" in src


def test_recorded_fee_charged_on_shorts_only_with_fallback():
    plans = {"d1": [{"ticker": "L", "weight_pct": 50.0}, {"ticker": "S", "weight_pct": -50.0},
                    {"ticker": "U", "weight_pct": -20.0}]}
    use = {}
    s = M.book_series(plans, {"L": {"d2": 0.0}, "S": {"d2": 0.0}, "U": {"d2": 0.0}}, ["d1", "d2"],
                      2.52, {"d1": {"S": 25.2, "L": 99.0}}, use)
    assert s["d2"] == pytest.approx(-0.5 * 0.252 / 252 - 0.2 * 0.0252 / 252)
    assert use == {"recorded": 1, "fallback": 1}


def test_readout_reads_rates_for_its_env_and_skips_missing_fees():
    from scripts import book_readout as B
    rows = [{"env": "live", "snapshot_date": "2026-12-21", "rates": {"AMD": [0.3, 5, False], "X": [None, 0, False]}},
            {"env": "paper", "snapshot_date": "2026-12-22", "rates": {"AMD": [9.0, 5, False]}}, None]
    assert B.borrow_rates(rows, "live") == {"2026-12-21": {"AMD": 0.3}}
