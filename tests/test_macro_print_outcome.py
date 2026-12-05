"""Macro print outcome, record only (audits 2026-12-04 01:23 #1 and 03:23
#1, roadmap 04gw)."""
from datetime import date

import pytest

from ingestion import macro_outcome as mo


def _fetch(values, failed=()):
    def f(series_id):
        if series_id in failed:
            return [], True
        return [{"date": d, "value": v} for d, v in values.get(series_id, [])], False
    return f


JOBS_DAY = date(2026, 12, 4)
NOV = "2026-11-01"


@pytest.fixture(autouse=True)
def _reset():
    mo._LAST.update(day=None, complete=None)


def test_prints_today_carry_the_period_covered():
    assert mo.prints_today(JOBS_DAY) == [("jobs_report", NOV)]
    assert mo.prints_today(date(2026, 12, 10)) == [("cpi_release", NOV)]
    assert mo.print_types_today(date(2026, 12, 3)) == []


def test_released_when_the_latest_is_the_period_covered():
    f = _fetch({"UNRATE": [("2026-10-01", "4.4"), ("2026-11-01", "4.5"), ("2026-09-01", ".")]})
    out = mo.series_outcome("UNRATE", NOV, f)
    assert out["released"] is True and out["date"] == NOV and out["value"] == 4.5
    assert out["prior_date"] == "2026-10-01" and out["change"] == 0.1
    assert out["pct_change"] == pytest.approx(2.2727, abs=1e-4)


def test_last_month_is_not_released():
    f = _fetch({"PAYEMS": [("2026-10-01", "159400"), ("2026-09-01", "159300")]})
    out = mo.series_outcome("PAYEMS", NOV, f)
    assert out["released"] is False and out["date"] == "2026-10-01"


def test_fetch_failed_and_no_data_are_apart():
    assert mo.series_outcome("PAYEMS", NOV, _fetch({}, failed={"PAYEMS"}))["error"] == "fetch_failed"
    assert mo.series_outcome("PAYEMS", NOV, _fetch({}))["error"] == "no_data"

    def boom(*a, **k):
        raise RuntimeError("fred")
    assert mo.series_outcome("PAYEMS", NOV, boom)["error"] == "RuntimeError"


def test_record_writes_one_row_on_a_print_day():
    rows = []
    f = _fetch({s: [(NOV, "2"), ("2026-10-01", "1")] for s in mo.PRINT_SERIES["jobs_report"]})
    rec = mo.record(JOBS_DAY, f, write=lambda *a, **k: rows.append((a, k)))
    assert rec["print_types"] == ["jobs_report"] and rec["expected_periods"] == [NOV]
    assert rec["all_released"] is True and "env" in rec
    assert [r["series"] for r in rec["series"]] == ["PAYEMS", "UNRATE", "CES0500000003"]
    assert len(rows) == 1 and rows[0][0][0] == "macro_print_outcome" and rows[0][0][1] == "MACRO"
    assert rows[0][1]["extra"] is rec


def test_the_late_run_writes_only_when_something_was_unreleased():
    rows = []
    w = lambda *a, **k: rows.append(a)
    done = _fetch({s: [(NOV, "2"), ("2026-10-01", "1")] for s in mo.PRINT_SERIES["jobs_report"]})
    stale = _fetch({s: [("2026-10-01", "1"), ("2026-09-01", "1")] for s in mo.PRINT_SERIES["jobs_report"]})
    mo.record(JOBS_DAY, done, write=w)
    assert mo.record(JOBS_DAY, done, write=w, only_if_incomplete=True) is None
    mo.record(JOBS_DAY, stale, write=w)
    assert mo.record(JOBS_DAY, done, write=w, only_if_incomplete=True)["rerun"] is True
    assert len(rows) == 3


def test_record_is_a_no_op_on_other_days():
    rows = []
    assert mo.record(date(2026, 12, 3), _fetch({}), write=lambda *a, **k: rows.append(a)) is None
    assert rows == []


def test_record_never_raises_on_a_write_failure():
    def bad(*a, **k):
        raise RuntimeError("db")
    assert mo.record(JOBS_DAY, _fetch({}), write=bad) == {"error": "RuntimeError"}


def test_beat_entries_and_not_a_brief_module():
    import tasks
    from agents import analyst
    sched = tasks.app.conf.beat_schedule
    assert sched["macro-print-outcome"]["task"] == "tasks.record_macro_print_outcome"
    assert sched["macro-print-outcome-late"]["kwargs"] == {"only_if_incomplete": True}
    assert "ingestion.macro_outcome" not in analyst._BRIEF_MODULES


class _FakeRedis:
    def __init__(self):
        self.d = {}

    def set(self, k, v, ex=None):
        self.d[k] = v.encode()

    def get(self, k):
        return self.d.get(k)


def test_the_gate_holds_across_worker_processes(monkeypatch):
    import stop_lock
    r = _FakeRedis()
    monkeypatch.setattr(stop_lock, "_redis", lambda: r)
    rows = []
    w = lambda *a, **k: rows.append(a)
    done = _fetch({s: [(NOV, "2"), ("2026-10-01", "1")] for s in mo.PRINT_SERIES["jobs_report"]})
    mo.record(JOBS_DAY, done, write=w)
    mo._LAST.update(day=None, complete=None)          # the 09:20 run lands in another child
    assert mo.record(JOBS_DAY, done, write=w, only_if_incomplete=True) is None
    assert r.d["helios:macro_outcome:2026-12-04:complete"] == b"1"
    assert len(rows) == 1


def test_a_spilled_write_leaves_the_day_incomplete(monkeypatch):
    import stop_lock
    r = _FakeRedis()
    monkeypatch.setattr(stop_lock, "_redis", lambda: r)
    rows = []
    done = _fetch({s: [(NOV, "2"), ("2026-10-01", "1")] for s in mo.PRINT_SERIES["jobs_report"]})
    mo.record(JOBS_DAY, done, write=lambda *a, **k: False)          # spilled
    assert mo._was_complete("2026-12-04") is False
    assert mo.record(JOBS_DAY, done, write=lambda *a, **k: rows.append(a) or True,
                     only_if_incomplete=True)["rerun"] is True
    assert len(rows) == 1
