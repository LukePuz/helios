"""ingestion/macro_calendar.py is a hand-kept table (FOMC, CPI and jobs
dates): past its last date, no macro event is upserted and the runtime only
logs a warning once fewer than _MIN_FUTURE_DAYS (60) days are left.

The 90-day rule: each table's test fails 90 days before that table's last
date, a month ahead of the runtime's own 60-day warning. With the table as it
is now, that is FOMC 2027-09-09, CPI 2027-09-11 and jobs 2027-09-04. Both
agencies normally publish the next year's schedule well before then; add
those dates from the published pages, with the source, not from memory.

Rows not confirmed by their source as of 2026-11-26:
  - FOMC_2027, all eight: the Fed marks every meeting date tentative until
    the meeting before it confirms it
    (https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm).
  - FOMC_2027's eighth row ("2027-12-08", Dec 7-8) is UNDER REVIEW: the
    Fed's page, read 2026-11-26 (last updated 2026-11-18), lists the last
    2027 meeting as November 16-17. The table was Luke's decision (D18), so
    the correction goes to him. It is not changed here. If corrected, the
    FOMC table's last date and this test's FOMC date move (to 2027-08-19).
  - CPI_2026's "estimated" rows (2026-06-10, 07-14, 08-12, 10-13), all past.
  - JOBS_REPORT_2027, all twelve: the BLS Employment Situation schedule
    (https://www.bls.gov/ces/publications/news-release-schedule.htm) lists
    only reference months through November 2026 today.
"""
from datetime import date, timedelta

import pytest

from ingestion import macro_calendar as mc

CANARY_DAYS = 90

TABLES = {
    "FOMC": lambda: mc.FOMC_2026 + mc.FOMC_2027,
    "CPI": lambda: mc.CPI_2026 + mc.CPI_2027,
    "jobs": lambda: mc.JOBS_REPORT_2026 + mc.JOBS_REPORT_2027,
}


def _last(name):
    return max(date.fromisoformat(row[0]) for row in TABLES[name]())


@pytest.mark.parametrize("name", list(TABLES))
def test_each_macro_table_has_more_than_90_days_left(name):
    last = _last(name)
    left = (last - date.today()).days
    assert left > CANARY_DAYS, (
        f"macro_calendar {name} dates end {last} ({left} days from today, {CANARY_DAYS} or "
        f"fewer). Add the next year's {name} dates from the published schedule "
        f"(ingestion/macro_calendar.py: its source URLs), with the source in the comment.")


def test_the_canary_runs_ahead_of_the_runtime_warning():
    assert mc._MIN_FUTURE_DAYS == 60 < CANARY_DAYS


def test_the_canary_dates_as_the_table_stands():
    """The dates in the docstring, from the table as it is (a correction to
    the table moves them; update the docstring with it)."""
    fails_from = {n: _last(n) - timedelta(days=CANARY_DAYS) for n in TABLES}
    assert fails_from == {"FOMC": date(2027, 9, 9), "CPI": date(2027, 9, 11),
                          "jobs": date(2027, 9, 4)}


def test_the_row_under_review_is_still_as_the_note_says():
    """FOMC_2027's eighth row is the one the docstring names as under review;
    if it changes, the note and test_the_canary_dates_as_the_table_stands
    change with it."""
    assert len(mc.FOMC_2027) == 8
    assert mc.FOMC_2027[-1][0] == "2027-12-08"
    assert "Nov" not in " ".join(note for _, note in mc.FOMC_2027)
