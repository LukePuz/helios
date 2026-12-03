"""Stale earnings fact (roadmap 04eg; audit 2026-11-24 12:56 #4): an
earnings-like screened item records the ticker's last report date, the NYSE
sessions since it and stale_earnings_fact (more than
STALE_EARNINGS_FACT_SESSIONS). Record only: the screen, routing and the
prompt are unchanged, the read is made only for earnings-like items and only
after the 7B reply. No real DB, Redis or 7B."""
from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest

import config
from agents import screener
from market_calendar import NYSE_HOLIDAYS
from scripts import stale_earnings_readout as ro

MSFT_TITLE = "Microsoft beats earnings estimates and lifts dividend: Can M..."
NOW = datetime(2026, 11, 24, 16, 11, 22, tzinfo=timezone.utc)          # 11:11 ET
MSFT_DATES = {"earnings_calendar": [date(2026, 7, 29), date(2026, 10, 28), date(2027, 1, 27)],
              "earnings_calendar_history": [date(2027, 1, 27)],
              "earnings_consensus_history": []}

pytestmark = pytest.mark.switches(STALE_EARNINGS_FACT_SHADOW_ENABLED=True)


def _rec(title, dates=None, now=NOW, ticker="MSFT", source="news", event=None, raises=None):
    ev = event or {"ticker": ticker, "source": source, "title": title, "text": "x"}
    kw = {"side_effect": raises} if raises else {"return_value": dates or {}}
    with patch("db.get_earnings_claim_dates", **kw) as g:
        rec = screener._stale_earnings_fact_record(ev, ticker, source, title, now=now)
    return rec, g


def test_the_shadow_ships_on_with_five_sessions():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_cfg", config.__file__)
    shipped = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shipped)
    assert shipped.STALE_EARNINGS_FACT_SHADOW_ENABLED is True
    assert shipped.STALE_EARNINGS_FACT_SESSIONS == 5


def test_msft_on_11_24_is_stale():
    rec, g = _rec(MSFT_TITLE, MSFT_DATES)
    g.assert_called_once_with("MSFT", NOW, screener._STALE_EARNINGS_READ_TIMEOUT_MS)
    assert rec["earnings_like"] == "title" and rec["et_date"] == "2026-11-24"
    assert rec["last_report_date"] == "2026-10-28" and rec["last_report_source"] == "earnings_calendar"
    assert rec["next_report_date"] == "2027-01-27"
    assert rec["sessions_since_report"] == 19 and rec["stale_earnings_fact"] is True
    assert rec["stale_after_sessions"] == 5 and rec["error"] is None
    assert isinstance(rec["read_ms"], float)


@pytest.mark.parametrize("report, now, sessions, stale", [
    (date(2026, 11, 24), NOW, 0, False),                                   # report day
    (date(2026, 11, 23), NOW, 1, False),
    (date(2026, 11, 16), datetime(2026, 11, 23, 15, tzinfo=timezone.utc), 5, False),
    (date(2026, 11, 16), NOW, 6, True),
    (date(2026, 11, 20), datetime(2026, 11, 30, 15, tzinfo=timezone.utc), 5, False),   # Thanksgiving
    (date(2026, 11, 20), datetime(2026, 11, 22, 15, tzinfo=timezone.utc), 0, False),   # weekend
    # 22:30 ET on 11-24 is 03:30 UTC on 11-25: the ET day counts
    (date(2026, 11, 24), datetime(2026, 11, 25, 3, 30, tzinfo=timezone.utc), 0, False),
])
def test_sessions_are_nyse_sessions_after_the_report(report, now, sessions, stale):
    rec, _ = _rec("Acme Q3 results", {"earnings_calendar": [report]}, now=now, ticker="ACME")
    assert rec["sessions_since_report"] == sessions and rec["stale_earnings_fact"] is stale


def test_dates_as_datetimes_or_strings():
    rec, _ = _rec(MSFT_TITLE, {"earnings_calendar": [datetime(2026, 10, 28, 20), "2026-07-29"]})
    assert rec["last_report_date"] == "2026-10-28" and rec["sessions_since_report"] == 19


def test_history_only_when_the_calendar_has_no_past_date():
    rec, _ = _rec(MSFT_TITLE, {"earnings_calendar": [date(2027, 1, 27)],
                               "earnings_calendar_history": [date(2026, 10, 28), date(2026, 11, 20)]})
    assert rec["last_report_source"] == "earnings_calendar_history"
    assert rec["last_report_date"] == "2026-11-20" and rec["stale_earnings_fact"] is False
    rec, _ = _rec(MSFT_TITLE, {"earnings_calendar": [date(2026, 10, 28)],
                               "earnings_calendar_history": [date(2026, 11, 20)]})
    assert rec["last_report_source"] == "earnings_calendar" and rec["last_report_date"] == "2026-10-28"


def test_consensus_dates_are_not_report_dates():
    rec, _ = _rec(MSFT_TITLE, {"earnings_consensus_history": [date(2026, 10, 28)]})
    assert rec["last_report_date"] is None and rec["stale_earnings_fact"] is None


def test_no_date_and_a_failed_read_are_unknown():
    rec, _ = _rec(MSFT_TITLE, {})
    assert rec["last_report_date"] is None and rec["stale_earnings_fact"] is None
    assert rec["error"] is None and rec["next_report_date"] is None
    rec, _ = _rec(MSFT_TITLE, raises=TimeoutError("statement timeout"))
    assert rec["stale_earnings_fact"] is None and rec["error"] == "read: TimeoutError"
    assert rec["read_ms"] is not None


def test_no_ticker_makes_no_read():
    rec, g = _rec(MSFT_TITLE, MSFT_DATES, ticker="?")
    assert rec["error"] == "no_ticker" and not g.called


def test_an_8k_item_2_02_is_earnings_like():
    ev = {"ticker": "MSFT", "source": "sec_filing", "form": "8-K", "title": "8-K filed",
          "text": "8-K items: 2.02, 9.01"}
    rec, _ = _rec("8-K filed", MSFT_DATES, source="sec_filing", event=ev)
    assert rec["earnings_like"] == "8k_item_2_02" and rec["stale_earnings_fact"] is True


def test_other_items_get_none_and_no_read():
    rec, g = _rec("Microsoft signs cloud deal with OpenAI", MSFT_DATES)
    assert rec is None and not g.called


@pytest.mark.switches(STALE_EARNINGS_FACT_SHADOW_ENABLED=False)
def test_switched_off_no_read():
    rec, g = _rec(MSFT_TITLE, MSFT_DATES)
    assert rec is None and not g.called


def test_never_raises():
    with patch("agents.screener._earnings_like", side_effect=ValueError("boom")):
        assert screener._stale_earnings_fact_record({}, "MSFT", "news", MSFT_TITLE) == {
            "error": "ValueError"}


# ── through screen() ────────────────────────────────────────────────────────

class _Redis:
    def set(self, *a, **k):
        return True


PASS = ('{"relevant": true, "urgency": "immediate", "reason": "Earnings beat", '
        '"new_fact": true, "affected_tickers": ["MSFT"]}')


def _screen(title, reply=PASS, dates=None, calls=None):
    calls = [] if calls is None else calls

    def fake_ollama(prompt):
        calls.append("7b")
        return reply

    def fake_dates(*a, **k):
        calls.append("read")
        return dates if dates is not None else MSFT_DATES
    with patch("agents.screener._call_ollama", side_effect=fake_ollama), patch("feed.emit"), \
         patch("agents.screener._note_keyword_fallback"), \
         patch("agents.screener._log_would_bypass_post_print"), \
         patch("db.get_position_stop", return_value=None), \
         patch("db.get_earnings_claim_dates", side_effect=fake_dates), \
         patch("stop_lock._redis", return_value=_Redis()):
        return screener.screen({"ticker": "MSFT", "source": "news", "title": title, "text": "x"})


def test_the_record_rides_on_provenance_after_the_7b():
    calls = []
    out = _screen(MSFT_TITLE, calls=calls)
    assert calls == ["7b", "read"]
    rec = out["provenance"]["stale_earnings_fact"]
    assert rec["stale_earnings_fact"] is True and rec["sessions_since_report"] >= 19
    assert "stale_earnings_fact" not in out


def test_a_non_earnings_item_records_none_without_a_read():
    calls = []
    out = _screen("Microsoft signs cloud deal with OpenAI", calls=calls)
    assert calls == ["7b"] and out["provenance"]["stale_earnings_fact"] is None


@pytest.mark.parametrize("reply", [PASS, None, '{"relevant": false, "urgency": "eod", '
                                                '"reason": "x", "new_fact": false}'])
def test_the_screen_is_the_same_with_the_record_on_or_off(reply):
    on = _screen(MSFT_TITLE, reply=reply)
    with patch.object(config, "STALE_EARNINGS_FACT_SHADOW_ENABLED", False):
        off = _screen(MSFT_TITLE, reply=reply)
    assert off["provenance"].pop("stale_earnings_fact") is None
    assert on["provenance"].pop("stale_earnings_fact") is not None
    assert on == off


def test_the_screener_prompt_has_no_report_date():
    assert "last_report" not in screener._SCREENER_PROMPT
    assert "stale" not in screener._SCREENER_PROMPT.lower()


# ── readout ─────────────────────────────────────────────────────────────────

def _row(d, signal, ticker, rec="absent", title=MSFT_TITLE):
    return (d, signal, ticker, rec != "absent", None if rec == "absent" else rec, title)


def test_readout_counts_recorded_and_derived():
    stale = {"stale_earnings_fact": True, "sessions_since_report": 19}
    fresh = {"stale_earnings_fact": False, "sessions_since_report": 1}
    unknown = {"stale_earnings_fact": None, "error": "read: TimeoutError"}
    rows = [_row("2026-11-25", "SCREENED_IN", "MSFT", stale),
            _row("2026-11-25", "SCREENED_IN", "NVDA", fresh),
            _row("2026-11-25", "SCREENED_IN", "AMD", unknown),
            _row("2026-11-25", "SCREENED_OUT", "MSFT", stale),
            _row("2026-11-25", "SCREENED_IN", "MSFT", None),                 # not earnings-like
            _row("2026-11-24", "SCREENED_IN", "MSFT"),                       # derived, stale
            _row("2026-11-24", "SCREENED_OUT", "MSFT", title="Microsoft signs a deal"),
            _row("2026-11-24", "SCREENED_IN", "ZZZZ")]                       # derived, no dates
    dates = {"MSFT": {"earnings_calendar": [date(2026, 10, 28), date(2027, 1, 27)]}}
    out = ro.tally(rows, dates, 5, NYSE_HOLIDAYS, screener._EARNINGS_TITLE)
    a = out["2026-11-25"]
    assert (a["screens"], a["passed"], a["passed_stale"], a["passed_fresh"], a["passed_unknown"],
            a["out_stale"], a["recorded"], a["derived"]) == (4, 3, 1, 1, 1, 1, 4, 0)
    assert a["stale_tickers"] == ["MSFT (19)"]
    b = out["2026-11-24"]
    assert (b["screens"], b["passed"], b["passed_stale"], b["passed_unknown"], b["derived"]) == \
           (2, 2, 1, 1, 2)
    text = ro.readout(out, 5)
    assert "| 2026-11-24 | 2 | 2 | 1 | 0 | 1 | 0 | MSFT (19) | 0 | 2 |" in text


@pytest.mark.parametrize("report, now", [
    (date(2026, 10, 28), NOW), (date(2026, 11, 20), datetime(2026, 11, 30, 15, tzinfo=timezone.utc)),
    (date(2026, 11, 24), NOW), (date(2026, 11, 16), NOW)])
def test_readout_derivation_agrees_with_the_record(report, now):
    rec, _ = _rec(MSFT_TITLE, {"earnings_calendar": [report]}, now=now)
    der = ro.derive(date.fromisoformat(rec["et_date"]), {"earnings_calendar": [report]}, 5,
                    NYSE_HOLIDAYS)
    assert der == {k: rec[k] for k in der}


def test_readout_refuses_other_ports(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert ro.main([]) == 2
    assert "6543" in capsys.readouterr().err
