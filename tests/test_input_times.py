"""input_times.py: every dated analyst input against the time the brief was
built, and tasks.record_input_times' one row a day."""
from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest

import input_times as it
import tasks

UTC = timezone.utc
DECIDED = datetime(2026, 12, 24, 18, 55, 45, tzinfo=UTC)


def _prompt(event="Thu, 24 Dec 2026 18:00:02 GMT", memory="2026-12-03", macro="2026-12-22",
            generated="Generated: Thursday December 24, 2026 01:53 PM ET", extra=""):
    return f"""You are an analyst.
=== SECTOR THESIS ===
(as of 2030-01-01) text before the brief is not read
=== SITUATION BRIEF ===

=== SITUATION BRIEF ===
{generated}
=== EVENT CONTENT ===
A headline (published {event})
=== CURRENT PORTFOLIO ===
none
=== CURRENT MACRO ENVIRONMENT ===
VIX Volatility Index: 15.68 (as of {macro})
=== UPCOMING CATALYST CALENDAR (next 45 days) ===
  [MACRO ] 2027-01-08 — MARKET jobs_report (as of 2027-01-08)
=== NVDA TECHNICALS ===
RSI(14): 46.7
=== POSITION CONTEXT — NVDA (held) ===
Latest thesis (2026-12-24): core
Recent verdicts: 2026-12-24 HOLD c7; 2026-12-23 ADD c7
=== PRICE STRUCTURE — NVDA ===
(levels computed 2026-12-23 22:16)
=== RELEVANT HISTORICAL CONTEXT (from memory) ===
[NEWS | score=0.53 | {memory}]
Old story (published 2026-12-03 15:47 UTC) with a target for 2028-01-01
=== CURRENT MACRO ENVIRONMENT ===
Fed Funds Rate: 3.88 (as of 2026-11-01)
{extra}
=== RELATED SYMBOLS IN WATCHLIST ===
AMD
=== YOUR TASK ===
Answer (published 2031-01-01 00:00 UTC)
"""


def test_a_clean_prompt():
    r = it.check_prompt(_prompt(), DECIDED)
    assert r["late"] == [] and r["unparsed"] == 0 and r["basis"] == "brief"
    assert r["at"] == "2026-12-24T18:53+00:00" and r["latest"] == "2026-12-24T18:00+00:00"
    assert r["n"] == 9         # event, macro, thesis, 2 verdicts, levels, memory date, its story, old macro
    assert r["undated_sections"] == ["SITUATION BRIEF", "CURRENT PORTFOLIO", "NVDA TECHNICALS",
                                     "RELATED SYMBOLS IN WATCHLIST"]


@pytest.mark.parametrize("kw,kind", [
    ({"event": "Thu, 24 Dec 2026 18:54:00 GMT"}, "published"),    # the minute after the brief
    ({"event": "2026-12-24T19:30:00+00:00"}, "published"),
    ({"event": "2026-12-25"}, "published"),
    ({"memory": "2026-12-25"}, "memory"),
    ({"macro": "2026-12-26"}, "as_of")])
def test_a_later_input_is_late(kw, kind):
    late = it.check_prompt(_prompt(**kw), DECIDED)["late"]
    assert [x[1] for x in late] == [kind]


@pytest.mark.parametrize("event", ["Thu, 24 Dec 2026 18:53:59 GMT", "2026-12-24", "2026-12-24 13:52:00-05:00"])
def test_the_same_minute_and_the_same_day_are_not_late(event):
    assert it.check_prompt(_prompt(event=event), DECIDED)["late"] == []


def test_a_recalled_document_cannot_end_the_memory_block():
    r = it.check_prompt(_prompt(extra="[FILINGS | score=0.1 | 2026-12-28]"), DECIDED)
    assert [x[0] for x in r["late"]] == ["RELEVANT HISTORICAL CONTEXT (from memory)"]


def test_without_a_brief_time_the_row_time_is_used():
    r = it.check_prompt(_prompt(generated=""), DECIDED)
    assert r["basis"] == "verdict_row" and r["at"] == "2026-12-24T18:55+00:00"
    late = it.check_prompt(_prompt(generated="", event="Thu, 24 Dec 2026 18:55:45 GMT"), DECIDED)["late"]
    assert len(late) == 1


def test_an_evening_brief_may_carry_the_next_utc_day():
    p = _prompt(generated="Generated: Thursday December 24, 2026 08:10 PM ET", event="2026-12-25")
    assert it.check_prompt(p, DECIDED)["late"] == []


@pytest.mark.parametrize("text,want", [
    ("2026-12-03 15:47 UTC", datetime(2026, 12, 3, 15, 47, tzinfo=UTC)),
    ("2026-12-03T15:47:10Z", datetime(2026, 12, 3, 15, 47, 10, tzinfo=UTC)),
    ("2026-12-03 15:47", date(2026, 12, 3)), ("2026-13-41", None), ("yesterday", None)])
def test_parse_stamp(text, want):
    assert it.parse_stamp(text) == want


def test_an_unreadable_stamp_is_counted_not_passed():
    r = it.check_prompt(_prompt(event="some time last week"), DECIDED)
    assert r["unparsed"] == 1 and r["late"] == []


NOW = datetime(2026, 12, 24, 23, 45, tzinfo=UTC)


def _record(pages, keys=frozenset()):
    rows, reads = [], []
    pages = iter(pages)

    def read(after_id, since, limit=100):
        reads.append((after_id, since))
        return next(pages)
    with patch("db.get_activity_shadow_keys", return_value=keys), \
         patch("db.get_verdict_prompts", side_effect=read), \
         patch("db.log_activity", side_effect=lambda *a: rows.append(a) or True):
        return tasks.record_input_times(NOW), rows, reads


@pytest.mark.switches(INPUT_TIME_CHECK_ENABLED=True)
def test_one_row_a_day_with_the_late_inputs_named():
    n, rows, reads = _record([[(7, DECIDED, _prompt()), (9, DECIDED, _prompt(event="2026-12-26"))]])
    x = rows[0][4]
    assert n == 2 and rows[0][0] == "input_time_check" and x["shadow_key"].endswith(":2026-12-24")
    assert (x["from_id"], x["to_id"], x["n"], x["n_late"]) == (7, 9, 2, 1)
    assert x["late"] == [[9, "EVENT CONTENT", "published", "2026-12-26"]]
    assert x["signals"]["7"][0] == 9 and x["signals"]["9"][3] == 1
    assert x["undated_sections"]["TECHNICALS"] == 2
    assert reads[0][1].isoformat() == "2026-12-24T00:00:00-05:00"
    assert _record([], {x["shadow_key"]}) == (0, [], [])


@pytest.mark.switches(INPUT_TIME_CHECK_ENABLED=True)
def test_reads_on_past_a_full_page_and_a_failed_page_writes_nothing():
    full = [(i, DECIDED, _prompt()) for i in range(1, 101)]
    n, rows, reads = _record([full, [(101, DECIDED, _prompt())]])
    assert n == 101 and [r[0] for r in reads] == [0, 100]
    assert _record([full, None])[:2] == (0, [])
    assert _record([[]])[:2] == (0, [])


@pytest.mark.switches(INPUT_TIME_CHECK_ENABLED=False)
def test_switch_off_reads_nothing():
    assert _record([]) == (0, [], [])


def test_schedule_runs_before_the_evening_stop():
    e = tasks.app.conf.beat_schedule["input-time-check"]
    assert e["task"] == "tasks.record_input_times"
    assert (e["schedule"].hour, e["schedule"].minute) == ({18}, {45})
