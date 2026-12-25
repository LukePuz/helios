"""daily_records.py and tasks.record_daily_snapshots: once per trading day,
in their own process, counts and error classes only."""
import subprocess
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import daily_records
import tasks

MON = date(2026, 12, 28)
MON_0950 = datetime(2026, 12, 28, 14, 50, tzinfo=timezone.utc)


def _runner(calls, rows=2, rc=0, stderr="", skip=False):
    """Stands in for subprocess.run: appends what the real script would."""
    def run(cmd, **kw):
        calls.append((cmd, kw))
        path = cmd[-1]
        if rc == 0:
            with open(path, "a") as f:
                if cmd[-2] == "--csv":
                    f.writelines(f"2026-12-28,T{i},Compounder,Neutral,7,True,ok\n" for i in range(rows))
                else:
                    f.write(f"nonfinite_bars 2026-12-28 09:50 ET {'SKIP' if skip else 'OK'}: x\n")
        return SimpleNamespace(returncode=rc, stderr=stderr, stdout="shares=3 $…")
    return run


@pytest.fixture
def paths(tmp_path, monkeypatch):
    import config
    csv, log = tmp_path / "t.csv", tmp_path / "n.log"
    monkeypatch.setattr(config, "DAILY_TRADEABLE_CSV", str(csv))
    monkeypatch.setattr(config, "DAILY_NONFINITE_LOG", str(log))
    return csv, log


def test_each_script_runs_in_its_own_process_on_the_pooler_port(tmp_path):
    calls = []
    out = daily_records.run_all(MON, str(tmp_path / "t.csv"), str(tmp_path / "n.log"), _runner(calls))
    assert [(r["record"], r["status"], r["rows"]) for r in out] == [
        ("tradeable", "recorded", 2), ("nonfinite", "recorded", 1)]
    assert [c[0][1].rsplit("/", 1)[1] for c in calls] == ["sizing_dryrun.py", "nonfinite_bars_daily.py"]
    for cmd, kw in calls:
        assert kw["env"]["SUPABASE_PORT"] == "6543"
        assert kw["cwd"] == str(daily_records.REPO)
        assert kw["timeout"] == daily_records.TIMEOUT_S


def test_scripts_exist_and_take_the_flags():
    for script, flag in (("sizing_dryrun.py", '"--csv"'), ("nonfinite_bars_daily.py", '"--out"')):
        assert flag in (daily_records.REPO / "scripts" / script).read_text()


def test_a_day_already_recorded_is_not_run_again(tmp_path):
    calls = []
    args = (MON, str(tmp_path / "t.csv"), str(tmp_path / "n.log"), _runner(calls))
    daily_records.run_all(*args)
    assert [r["status"] for r in daily_records.run_all(*args)] == ["present", "present"]
    assert len(calls) == 2


def test_another_days_rows_do_not_count(tmp_path):
    csv = tmp_path / "t.csv"
    csv.write_text("date,ticker\n2026-12-08,NVDA,Compounder\n")
    assert daily_records.tradeable_rows(csv, MON) == 0
    assert daily_records.tradeable_rows(csv, date(2026, 12, 8)) == 1


def test_a_skip_line_is_not_a_reading(tmp_path):
    out = daily_records.run_all(MON, "", str(tmp_path / "n.log"), _runner([], skip=True))
    assert [r["status"] for r in out] == ["no_folder", "failed"]


def test_missing_folder_is_skipped_and_never_created(tmp_path):
    calls = []
    gone = tmp_path / "gone"
    out = daily_records.run_all(MON, str(gone / "t.csv"), str(gone / "n.log"), _runner(calls))
    assert [r["status"] for r in out] == ["no_folder", "no_folder"]
    assert calls == [] and not gone.exists()


def test_failure_keeps_the_error_class_only(tmp_path):
    err = 'Traceback\n  File "x"\npsycopg2.OperationalError: connection to host db.example failed\n'
    r = daily_records.run_all(MON, str(tmp_path / "t.csv"), "", _runner([], rc=1, stderr=err))[0]
    assert (r["status"], r["rc"], r["error"]) == ("failed", 1, "OperationalError")
    assert "example" not in str(r)


def test_timeout_is_a_failure(tmp_path):
    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    r = daily_records.run_all(MON, str(tmp_path / "t.csv"), "", run)[0]
    assert (r["status"], r["rc"], r["error"]) == ("failed", None, "TimeoutExpired")


@pytest.mark.switches(DAILY_RECORDS_ENABLED=True)
def test_task_writes_one_row_per_script_that_ran(paths):
    calls, rows = [], []
    with patch("db.log_activity", side_effect=lambda *a, **k: rows.append(a) or True):
        assert tasks.record_daily_snapshots(MON_0950, _runner(calls)) == {
            "tradeable": "recorded", "nonfinite": "recorded"}
        assert tasks.record_daily_snapshots(MON_0950, _runner(calls)) == {
            "tradeable": "present", "nonfinite": "present"}
    assert len(calls) == 2 and [r[0] for r in rows] == ["daily_record"] * 2
    assert "shares" not in str(rows) and "$" not in str(rows)


@pytest.mark.switches(DAILY_RECORDS_ENABLED=True)
@pytest.mark.parametrize("when", [datetime(2026, 12, 25, 14, 50, tzinfo=timezone.utc),
                                  datetime(2026, 12, 27, 14, 50, tzinfo=timezone.utc)])
def test_task_skips_holidays_and_weekends(paths, when):
    calls = []
    assert tasks.record_daily_snapshots(when, _runner(calls)) == {}
    assert calls == []


@pytest.mark.switches(DAILY_RECORDS_ENABLED=False)
def test_switch_off_runs_nothing(paths):
    calls = []
    assert tasks.record_daily_snapshots(MON_0950, _runner(calls)) == {}
    assert calls == []


@pytest.mark.switches(DAILY_RECORDS_ENABLED=True)
def test_tests_never_reach_the_real_scripts(paths):
    assert tasks.record_daily_snapshots(MON_0950) == {}
    assert not paths[0].exists() and not paths[1].exists()


def test_schedule():
    beat = tasks.app.conf.beat_schedule
    for name, hour, minute in (("daily-snapshots", 9, 50), ("daily-snapshots-retry", 10, 5)):
        e = beat[name]
        assert e["task"] == "tasks.record_daily_snapshots"
        assert (e["schedule"].hour, e["schedule"].minute) == ({hour}, {minute})
        assert e["schedule"].day_of_week == {1, 2, 3, 4, 5}
        assert e["options"]["queue"] == tasks.INGESTION_QUEUE
