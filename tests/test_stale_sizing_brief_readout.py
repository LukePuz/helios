"""scripts/stale_sizing_readout.py's brief_price_yahoo section (audit
2026-11-26-0056 #4): verdict markers joined to brief_price_yahoo rows on
ticker + brief_built_at, the verdict picked over a routing row, the
unmatched sides, the markdown (no prices) and the read-only fetch. No DB."""
from unittest.mock import MagicMock

from scripts import stale_sizing_readout as ro

B1, B2, B3 = ("2026-11-27T14:31:02.123456+00:00", "2026-11-27T14:40:00+00:00",
              "2026-11-27T15:00:00+00:00")


def _v(sym, built, signal="HOLD", status="queued", error=None):
    return {"symbol": sym, "timestamp": None, "signal": signal, "brief_built_at": built,
            "marker": {"status": status, "queued_at": built, "error": error},
            "quote_source": "daily_fallback", "is_stale": "true", "brief_price_age_s": "62000.0"}


def _y(sym, built, status="ok", gap=-1.234, error=None):
    return {"ts": None, "ticker": sym,
            "extra_json": {"brief_built_at": built, "status": status, "bar_age_s": 42.0,
                           "bar_in_rth": True, "yahoo_vs_brief_pct": gap, "queue_delay_s": 1.5,
                           "elapsed_s": 0.8, "error": error}}


def test_a_queued_verdict_joins_its_yahoo_row_on_ticker_and_built_at():
    rows = ro.build_brief_rows([_y("NVDA", B1), _y("AMD", B1, gap=0.5)],
                               [_v("NVDA", B1), _v("AMD", B1)])
    by = {r["ticker"]: r for r in rows}
    assert set(by) == {"NVDA", "AMD"}
    n = by["NVDA"]
    assert (n["marker"], n["yahoo_status"], n["yahoo_rows"], n["signal_rows"]) == ("queued", "ok", 1, 1)
    assert (n["yahoo_vs_brief_pct"], n["bar_age_s"], n["brief_price_age_s"]) == (-1.234, 42.0, 62000.0)
    assert by["AMD"]["yahoo_vs_brief_pct"] == 0.5


def test_the_verdict_is_picked_over_a_routing_row_with_the_same_trigger():
    vs = [_v("NVDA", B1, signal="ROUTE_NO_PRICE"), _v("NVDA", B1, signal="OPEN")]
    r, = ro.build_brief_rows([_y("NVDA", B1)], vs, non_analyst=("ROUTE_NO_PRICE",))
    assert (r["signal"], r["signal_rows"]) == ("OPEN", 2)


def test_unmatched_sides_are_listed():
    rows = ro.build_brief_rows([_y("NVDA", B2, status="error", gap=None, error="SoftTimeLimitExceeded")],
                               [_v("NVDA", B1), _v("TSLA", B3, status="not_queued", error="OperationalError")])
    by = {(r["ticker"], r["brief_built_at"]): r for r in rows}
    assert by[("NVDA", B1)]["yahoo_status"] == "no row" and by[("NVDA", B1)]["yahoo_rows"] == 0
    assert by[("NVDA", B2)]["marker"] == "no marker" and by[("NVDA", B2)]["signal_rows"] == 0
    assert by[("NVDA", B2)]["yahoo_error"] == "SoftTimeLimitExceeded"
    t = by[("TSLA", B3)]
    assert (t["marker"], t["marker_error"], t["yahoo_status"]) == ("not_queued", "OperationalError", "no row")
    assert [r["brief_built_at"] for r in rows] == [B1, B2, B3]


def test_the_brief_markdown_has_gaps_and_counts_and_no_prices():
    rows = ro.build_brief_rows([_y("NVDA", B1), _y("NVDA", B2, status="no_bar", gap=None)],
                               [_v("NVDA", B1), _v("TSLA", B3, status="not_queued")])
    md = ro.render_brief(rows, "live")
    assert "-1.23%" in md and "3 ticker + brief_built_at keys" in md
    assert "('queued', 'ok'): 1" in md and "('no marker', 'no_bar'): 1" in md
    assert "('not_queued', 'no row'): 1" in md
    assert "$" not in md
    assert ro.render_brief([], "live").count("| 0 | n/a |") == len(ro._BRIEF_DIST)


def test_the_brief_fetch_is_read_only():
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.description = [("x",)]
    cur.fetchall.return_value = []
    assert ro.fetch_brief(conn, "live") == ([], [])
    sqls = [c.args[0] for c in cur.execute.call_args_list]
    assert sqls[0] == "SET TRANSACTION READ ONLY" and sqls[1].startswith("SET LOCAL statement_timeout")
    assert ro.BRIEF_SQL in sqls and ro.BRIEF_VERDICT_SQL in sqls
    conn.rollback.assert_called_once()


def test_main_renders_both_sections(monkeypatch, capsys):
    import db
    monkeypatch.setenv("SUPABASE_PORT", "6543")
    monkeypatch.setattr(db, "_get_conn", lambda: object())
    monkeypatch.setattr(db, "_put_conn", lambda c: None)
    monkeypatch.setattr(ro, "fetch", lambda c, env: ([], [], []))
    monkeypatch.setattr(ro, "fetch_brief", lambda c, env: ([_y("NVDA", B1)], [_v("NVDA", B1)]))
    assert ro.main(["--env", "live"]) == 0
    out = capsys.readouterr().out
    assert "# Stale-sized buys past the drift guard (live)" in out
    assert "# Stale daily-bar brief prices beside Yahoo's 1-minute bar (live)" in out
