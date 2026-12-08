"""scripts/held_open_issues_readout.py: the pure summaries and text. No DB."""
import importlib.util
import os
from datetime import date, datetime, timezone

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "held_open_issues_readout.py")
_spec = importlib.util.spec_from_file_location("held_open_issues_readout", _P)
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

T = lambda h, m: datetime(2026, 12, 7, h + 5, m, tzinfo=timezone.utc)   # ET is UTC-5


def test_verdicts_ranges_and_largest_step():
    rows = [(T(9, 14), "HOLD", 0.7, "6.3", "Nvidia misses filing deadline"),
            (T(9, 27), "HOLD", 0.7, "3.0", "x | y"),
            (T(9, 29), "HOLD", 0.6, None, None),
            (T(9, 36), "HOLD", 0.5, "0.8", "Red flag")]
    v = R.summarise_verdicts(rows)
    assert v["count"] == 4 and v["by_action"] == {"HOLD": 4}
    assert v["conviction_range"] == [5, 7] and v["udr_range"] == [0.8, 6.3]
    assert abs(v["udr_max_step"] - 3.3) < 1e-9
    assert v["items"][0]["at"] == "09:14" and v["items"][2]["udr"] is None


def test_screens_count_and_dedupe_dated_mentions():
    de = {"dates": [{"date": "2026-12-09", "text": "Dec. 9", "is_future": True},
                    {"date": "2026-12-04", "text": "Friday", "is_future": False}],
          "event_terms": ["10-q"]}
    rows = [(T(6, 10), "SCREENED_OUT", "qwen", None, de),
            (T(6, 15), "SCREENED_IN", "keyword_fallback", "cooldown", de),
            (T(6, 20), "SCREENED_OUT", None, None, None)]
    s = R.summarise_screens(rows)
    assert (s["screened_in"], s["screened_out"], s["keyword_fallback"], s["override_cooldown"]) == (1, 2, 1, 1)
    assert s["dated_ahead"] == [{"date": "2026-12-09", "text": "Dec. 9", "terms": ["10-q"], "seen_at": "06:10"}]


def test_notices_and_text_have_no_prices():
    n = R.summarise_notices([(T(9, 1), {"form": "NT 10-Q", "accepted_at": "2026-12-07T09:00"})])
    per = {"NVDA": {"verdicts": R.summarise_verdicts([(T(9, 14), "HOLD", 0.7, "6.3", "a | b")]),
                    "screens": R.summarise_screens([]), "notices": n},
           "ANET": {"verdicts": R.summarise_verdicts([]), "screens": R.summarise_screens([]),
                    "notices": []}}
    text = R.readout(date(2026, 12, 7), per)
    assert "NT 10-Q accepted 2026-12-07T09:00 (logged 12-07 09:01)" in text
    assert "| 09:14 | HOLD | 7 | 6.3 | a / b |" in text
    assert "verdicts: 0 (none)" in text and "$" not in text


def test_build_splits_by_ticker():
    per = R.build(["NVDA", "IONQ"], [("NVDA", T(9, 0), "HOLD", 0.7, "2", "t")], [], [])
    assert per["NVDA"]["verdicts"]["count"] == 1 and per["IONQ"]["verdicts"]["count"] == 0


def test_refuses_the_session_port(monkeypatch):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert R.main(["--tickers", "NVDA"]) == 2


def test_buys_after_the_first_red_flag_review_are_listed():
    flags = [(T(9, 36), "HOLD", "Red flag on a held position — NVDA: a late or delayed 10-Q/10-K filing")]
    verdicts = [(T(9, 0), "ADD", 0.7, "4", "before"), (T(11, 16), "ADD", 0.7, "5.6", "Time to Buy?"),
                (T(11, 20), "HOLD", 0.6, "2", "x")]
    rf = R.summarise_red_flags(flags, verdicts)
    assert rf["reviews"] == [{"at": "12-07 09:36", "action": "HOLD",
                              "what": "a late or delayed 10-Q/10-K filing"}]
    assert rf["buys_after_first"] == [{"at": "11:16", "action": "ADD", "udr": 5.6, "title": "Time to Buy?"}]


def test_no_flags_means_no_buys_listed_and_text_says_none():
    rf = R.summarise_red_flags([], [(T(11, 16), "ADD", 0.7, "5.6", "t")])
    assert rf == {"reviews": [], "buys_after_first": []}
    per = R.build(["NVDA"], [("NVDA", T(11, 16), "ADD", 0.7, "5.6", "t")], [], [], [])
    assert "- red-flag reviews: none" in R.readout(date(2026, 12, 7), per)


def test_text_shows_the_buy_after_a_flag():
    per = R.build(["NVDA"], [("NVDA", T(11, 16), "ADD", 0.7, "5.6", "t")], [], [],
                  [("NVDA", T(9, 36), "HOLD", "Red flag on a held position — NVDA: late 10-Q")])
    text = R.readout(date(2026, 12, 7), per)
    assert "buy verdicts after the first red-flag review: 11:16 ADD UDR 5.6" in text


def test_stop_exposure_takes_the_days_last_row_with_a_distance():
    from datetime import datetime, timezone
    t1 = datetime(2026, 12, 7, 14, 45, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 7, 17, 0)   # naive, later, no distance: skipped
    rows = [(t1, {"stop_distance_pct": 18.5, "implied_move_over_stop": 0.2}),
            (t2, {"stop_distance_pct": 18.1, "implied_move_over_stop": 0.21,
                  "event_move_over_stop": 0.55}),
            (t3, {"implied_move_pct": 3.0})]
    st = R.summarise_stop(rows)
    assert st == {"at": "11:00", "stop_distance_pct": 18.1, "implied_move_over_stop": 0.21,
                  "event_move_over_stop": 0.55}
    assert R.summarise_stop([]) is None and R.summarise_stop([(t1, "x")]) is None


def test_readout_prints_stop_exposure_or_not_recorded():
    from datetime import date, datetime, timezone
    t = datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc)
    per = R.build(["NVDA", "ANET"], [], [], [], (),
                  [("NVDA", t, {"stop_distance_pct": 18.1, "implied_move_over_stop": 0.21})])
    text = R.readout(date(2026, 12, 7), per)
    assert ("- stop exposure: distance 18.10% of price; nearest straddle / distance 0.21; "
            "event straddle / distance - (options_shadow 11:00)") in text
    assert text.count("- stop exposure: not recorded") == 1
    assert "$" not in text


def test_fetch_drops_options_rows_naming_another_env(monkeypatch, tmp_path):
    """Audit 2026-12-07 15:23 #6: the options_shadow query had no env filter."""
    import sys
    import types
    from datetime import date, datetime, timezone
    t = datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc)
    rows = {"options_shadow": [("NVDA", t, {"stop_distance_pct": 10.0}),
                               ("NVDA", t, {"stop_distance_pct": 20.0, "env": "paper"}),
                               ("NVDA", t, {"stop_distance_pct": 30.0, "env": "live"})]}

    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            self.last = sql

        def fetchall(self):
            return rows["options_shadow"] if "options_shadow" in self.last else []

    class Conn:
        def cursor(self):
            return Cur()

        def rollback(self):
            pass

    fake = types.SimpleNamespace(_NON_ANALYST_SIGNALS=(), _get_conn=lambda: Conn(),
                                 _put_conn=lambda c: None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "db", fake)
    stops = R._fetch(date(2026, 12, 7), ["NVDA"], "live", 7)[4]
    assert [r[2]["stop_distance_pct"] for r in stops] == [10.0, 30.0]


def test_legal_headlines_from_verdict_titles_and_screened_out_rows():
    """Audit 2026-12-07 17:23 #1 (b); titles verbatim from the 12-07 screen log."""
    from datetime import date, datetime, timezone
    t1 = datetime(2026, 12, 7, 21, 27, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 7, 21, 43, tzinfo=timezone.utc)
    t3 = datetime(2026, 12, 7, 21, 50, tzinfo=timezone.utc)
    verdicts = [("NVDA", t1, "HOLD", 0.7, "2.5", "Nvidia's 'secret agreement,' shareholder lawsuit send stock"),
                ("NVDA", t2, "HOLD", 0.6, "3.2", "Nvidia Stock (NVDA) Falls over 6% on a New Investor Lawsuit"),
                ("NVDA", t3, "HOLD", 0.6, "2.1", "Citi cuts Nvidia price target")]
    legal_rows = [("NVDA", datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc), ["lawsuit", "sued"])]
    per = R.build(["NVDA"], verdicts, [], [], (), (), legal_rows)
    lg = per["NVDA"]["legal"]
    assert [x["source"] for x in lg] == ["verdict HOLD", "screened out", "verdict HOLD"]
    assert all("lawsuit" in x["terms"] for x in lg)
    text = R.readout(date(2026, 12, 7), per)
    assert "- legal headlines: 16:27 verdict HOLD (lawsuit); 16:30 screened out (lawsuit, sued)" in text


def test_udr_drift_counts_drops_and_the_longest_run():
    from datetime import date, datetime, timezone
    ts = [datetime(2026, 12, 7, 15 + i, 0, tzinfo=timezone.utc) for i in range(7)]
    udrs = ["6.7", "3.0", "4.2", "4.8", "2.5", None, "2.1"]
    verdicts = [("NVDA", t, "HOLD", 0.7, u, "x") for t, u in zip(ts, udrs)]
    dr = R.build(["NVDA"], verdicts, [], [])["NVDA"]["drift"]
    assert dr == {"n": 6, "first": 6.7, "last": 2.1, "steps_down": 3, "longest_down_run": 2}
    text = R.readout(date(2026, 12, 7), R.build(["NVDA"], verdicts, [], []))
    assert "- UDR drift: 6.7 -> 2.1 over 6 verdicts; 3 steps down; longest run of drops 2" in text
    assert R.summarise_drift([(ts[0], "HOLD", 0.7, "1", "x")]) is None
