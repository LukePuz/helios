"""scripts/minute_bars_daily.py (one file of one-minute prices per finished
trading day) and tasks.record_minute_bars."""
import csv
import gzip
import hashlib
import importlib.util
import os
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import daily_records
import tasks
from market_calendar import NYSE_HOLIDAYS

spec = importlib.util.spec_from_file_location(
    "_minute_bars_daily", str(daily_records.REPO / "scripts" / "minute_bars_daily.py"))
mb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mb)

NOW = datetime(2026, 12, 28, 10, 40, tzinfo=timezone.utc)      # Mon 05:40 ET
NAMES = ["NVDA", "SPY"] + [f"T{i}" for i in range(8)]
BAR = ("2026-12-23T19:50Z", 139.0800018, 139.3, 139.08, 139.21, 5)


def _fetch(calls, missing=()):
    def fetch(tickers, start, end):
        calls.append((start, end))
        days = [start + timedelta(days=n) for n in range((end - start).days)]
        return {d: {t: [BAR] for t in tickers if t not in missing} for d in days}
    return fetch


def test_only_finished_trading_days_without_a_file(tmp_path):
    (tmp_path / "2026-12-22.csv.gz").write_bytes(b"x")
    due = mb.due_days(str(tmp_path), date(2026, 12, 28), 7, NYSE_HOLIDAYS)
    assert due == [date(2026, 12, 21), date(2026, 12, 23), date(2026, 12, 24)]    # not Fri 12-25, not today
    assert min(mb.due_days(str(tmp_path), date(2026, 12, 28), 400, ())) >= date(2026, 11, 29)


def test_writes_a_day_and_its_manifest_line(tmp_path):
    calls = []
    res = mb.run(str(tmp_path), NAMES, 3, NOW, NYSE_HOLIDAYS, _fetch(calls, missing=["T7"]))
    assert res["written"] == [] and res["waiting"] == []          # Sat, Sun and the holiday only
    res = mb.run(str(tmp_path), NAMES, 4, NOW, NYSE_HOLIDAYS, _fetch(calls, missing=["T7"]))
    assert res == {"written": ["2026-12-24"], "waiting": []}
    blob = (tmp_path / "2026-12-24.csv.gz").read_bytes()
    lines = gzip.decompress(blob).decode().splitlines()
    assert lines[0] == ",".join(mb.HEADER) and lines[1] == "NVDA,2026-12-23T19:50Z,139.08,139.3,139.08,139.21,5"
    man = list(csv.DictReader(open(tmp_path / "manifest.csv")))
    assert [(m["date"], m["tickers"], m["rows"], m["missing"]) for m in man] == [("2026-12-24", "9", "9", "T7")]
    assert man[0]["sha256"] == hashlib.sha256(blob).hexdigest()
    n = len(calls)
    assert mb.run(str(tmp_path), NAMES, 4, NOW, NYSE_HOLIDAYS, _fetch(calls))["written"] == []
    assert len(calls) == n and not list(tmp_path.glob("*.tmp"))    # never rewritten


def test_an_incomplete_day_waits_and_is_written_at_the_last_chance(tmp_path):
    gone = NAMES[2:5]
    res = mb.run(str(tmp_path), NAMES, 7, NOW, NYSE_HOLIDAYS, _fetch([], missing=gone))
    assert res["waiting"] == ["2026-12-24"]                        # 4 days old
    assert res["written"] == ["2026-12-21", "2026-12-22", "2026-12-23"]
    assert mb.run(str(tmp_path), NAMES, 7, NOW + timedelta(days=9), NYSE_HOLIDAYS,
                  _fetch([], missing=["SPY"]))["written"] == []    # never without SPY


def test_long_spans_are_fetched_in_weeks(tmp_path):
    calls = []
    mb.run(str(tmp_path), NAMES, 29, NOW, NYSE_HOLIDAYS, _fetch(calls))
    assert len(calls) > 3 and all((b - a).days <= mb.CHUNK_DAYS for a, b in calls)


def test_the_script_needs_an_existing_folder(tmp_path):
    with pytest.raises(SystemExit):
        mb.main(["--out", str(tmp_path / "gone")])
    assert not (tmp_path / "gone").exists()


def _runner(calls, rc=0, add=()):
    def run(cmd, **kw):
        calls.append(cmd)
        for d in add:
            with open(os.path.join(cmd[-1], f"{d}.csv.gz"), "wb") as f:
                f.write(b"x")
        return SimpleNamespace(returncode=rc, stderr="ValueError: x" if rc else "", stdout="")
    return run


@pytest.mark.switches(MINUTE_BARS_ENABLED=True)
def test_task_logs_new_days_and_failures_only(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "MINUTE_BARS_DIR", str(tmp_path))
    calls, rows = [], []
    with patch("db.log_activity", side_effect=lambda *a: rows.append(a) or True):
        assert tasks.record_minute_bars(_runner(calls, add=["2026-12-24"])) == "recorded"
        assert tasks.record_minute_bars(_runner(calls)) == "current"
        assert tasks.record_minute_bars(_runner(calls, rc=1)) == "failed"
        monkeypatch.setattr(config, "MINUTE_BARS_DIR", str(tmp_path / "gone"))
        assert tasks.record_minute_bars(_runner(calls)) == "no_folder"
    assert [(r[0], r[4]["status"], r[4]["days"], r[4]["error"]) for r in rows] == [
        ("daily_record", "recorded", ["2026-12-24"], ""), ("daily_record", "failed", [], "ValueError")]
    assert len(calls) == 3 and calls[0][-2] == "--out"


@pytest.mark.switches(MINUTE_BARS_ENABLED=False)
def test_switch_off():
    calls = []
    assert tasks.record_minute_bars(_runner(calls)) == "off" and calls == []


def test_schedule():
    e = tasks.app.conf.beat_schedule["minute-bars"]
    assert e["task"] == "tasks.record_minute_bars"
    assert (e["schedule"].hour, e["schedule"].minute) == ({5}, {40})
