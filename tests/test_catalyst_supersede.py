"""Moved yfinance estimates in the SQLite catalyst calendar (roadmap 04fm).
upsert_event keys on event_date, so a moved estimate added a row and the old
date stayed live (superseded_by NULL). With config.CATALYST_SUPERSEDE_MOVED_
ESTIMATES on, the refresh's write supersedes the ticker's other estimated
earnings rows dated today or later within the window, and query_events leaves
superseded rows out. Past rows, other tickers, other event types and
non-estimated rows are untouched; the brief text and the template shas are
unchanged. The earnings_calendar_check row records what was superseded and the
duplicates left. Synthetic data in a temporary store; no network or DB."""
import sqlite3
import sys
import types
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest

from catalyst_service import storage

TODAY = date.today()


def _d(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "catalyst_calendar.db")
    return storage.DB_PATH


def _write(ticker, day, window=30):
    sup = {}
    eid = storage.upsert_earnings_from_sources(
        ticker=ticker, aggregator_dates=[day],
        sources=[{"name": "yfinance", "reported_date": day}],
        supersede_window_days=window, superseded=sup)
    return eid, sup


def _rows(ticker="CRDO"):
    conn = sqlite3.connect(storage.DB_PATH)
    try:
        return conn.execute("SELECT event_date, event_id, superseded_by FROM catalyst_events "
                            "WHERE ticker = ? ORDER BY event_date", (ticker,)).fetchall()
    finally:
        conn.close()


def _live(ticker="CRDO"):
    return [e["event_date"] for e in storage.query_events(ticker=ticker)]


def test_a_later_move_supersedes_the_older_row():
    old, _ = _write("CRDO", _d(4))
    new, sup = _write("CRDO", _d(5))
    assert sup == {"superseded": [_d(4)], "restored": False}
    assert _rows() == [(_d(4), old, new), (_d(5), new, None)]
    assert _live() == [_d(5)]
    assert [e["event_date"] for e in storage.query_events(ticker="CRDO", include_superseded=True)] \
        == [_d(4), _d(5)]


def test_an_earlier_move_supersedes_the_later_date():
    """MU's case: the live estimate moved earlier (12-23 to 12-17)."""
    _write("MU", _d(27))
    new, sup = _write("MU", _d(21))
    assert sup["superseded"] == [_d(27)]
    assert _live("MU") == [_d(21)]


def test_a_move_back_restores_the_first_row():
    a, _ = _write("ORCL", _d(14))
    b, _ = _write("ORCL", _d(18))
    a2, sup = _write("ORCL", _d(14))
    assert a2 == a and sup == {"superseded": [_d(18)], "restored": True}
    assert _rows("ORCL") == [(_d(14), a, None), (_d(18), b, a)]
    assert _live("ORCL") == [_d(14)]


def test_rewriting_the_same_date_changes_nothing():
    a, _ = _write("SNPS", _d(12))
    a2, sup = _write("SNPS", _d(12))
    assert a2 == a and sup == {"superseded": [], "restored": False}
    assert _rows("SNPS") == [(_d(12), a, None)]


def test_past_rows_are_never_touched():
    """A row dated before today keeps superseded_by NULL even in the window."""
    storage.upsert_event({"ticker": "CAT", "event_type": "earnings", "event_date": _d(-3),
                          "event_date_precision": "estimated", "confidence": "estimated",
                          "source_tier": 2, "sources": []})
    _, sup = _write("CAT", _d(2))
    assert sup["superseded"] == []
    assert all(r[2] is None for r in _rows("CAT"))


def test_a_row_outside_the_window_is_kept():
    _write("NVDA", _d(5))
    _, sup = _write("NVDA", _d(5 + 31))
    assert sup["superseded"] == []
    assert _live("NVDA") == [_d(5), _d(36)]
    _write("AVGO", _d(5))
    _, sup = _write("AVGO", _d(5 + 30))       # the window's edge is inside
    assert sup["superseded"] == [_d(5)]


def test_the_window_is_the_argument():
    _write("ZS", _d(1))
    _, sup = _write("ZS", _d(9), window=7)
    assert sup["superseded"] == [] and _live("ZS") == [_d(1), _d(9)]


def test_other_tickers_types_and_confidences_are_untouched():
    _write("AMD", _d(5))
    storage.upsert_event({"ticker": "CRDO", "event_type": "conference", "event_date": _d(6),
                          "event_date_precision": "exact", "confidence": "estimated",
                          "source_tier": 2, "sources": []})
    storage.upsert_event({"ticker": "CRDO", "event_type": "earnings", "event_date": _d(7),
                          "event_date_precision": "exact", "confidence": "confirmed",
                          "source_tier": 1, "sources": []})
    storage.upsert_macro_event("fomc_meeting", _d(6), "confirmed", 1, [])
    _, sup = _write("CRDO", _d(5))
    assert sup["superseded"] == []
    assert _live("AMD") == [_d(5)] and _live("CRDO") == [_d(5), _d(6), _d(7)]
    assert [e["event_date"] for e in storage.query_events(scope="macro")] == [_d(6)]


def test_a_non_estimated_write_supersedes_nothing():
    _write("PLTR", _d(5))
    eid = storage.upsert_event({"ticker": "PLTR", "event_type": "earnings", "event_date": _d(6),
                                "event_date_precision": "exact", "confidence": "confirmed",
                                "source_tier": 1, "sources": []})
    assert storage.supersede_moved_estimates(eid, 30) == {"superseded": [], "restored": False}
    assert _live("PLTR") == [_d(5), _d(6)]


def test_off_writes_as_before():
    """No window (the switch off): both dates stay live, nothing is set."""
    _write("CRDO", _d(4), window=None)
    _, sup = _write("CRDO", _d(5), window=None)
    assert sup == {}
    assert [r[2] for r in _rows()] == [None, None] and _live() == [_d(4), _d(5)]


def test_a_failed_supersede_keeps_the_write_and_records_the_error():
    with patch.object(storage, "supersede_moved_estimates", side_effect=sqlite3.OperationalError("locked")):
        eid, sup = _write("CRDO", _d(5))
    assert eid and _live() == [_d(5)]
    assert sup == {"superseded": None, "restored": None, "error": "OperationalError"}


def test_the_gate_reads_the_same():
    """Estimated yfinance rows carry tighten_sizing only, so the catalyst gate
    passes with or without a superseded duplicate."""
    from catalyst_service.gates import catalyst_gate_check
    _write("CRDO", _d(4), window=None)
    _write("CRDO", _d(5), window=None)
    before = catalyst_gate_check("CRDO")
    _write("CRDO", _d(5))
    assert before == catalyst_gate_check("CRDO") == {"approved": True, "blocking_events": [], "reason": ""}


def test_the_brief_section_is_the_same():
    """The brief drops the store's ticker earnings rows (D5), so superseding
    one doesn't change its calendar section."""
    import context_engine
    storage.upsert_macro_event("cpi_release", _d(6), "confirmed", 1, [], thesis_note="CPI")
    _write("CRDO", _d(4), window=None)
    _write("CRDO", _d(5), window=None)
    with patch.object(context_engine, "_own_earnings_line", return_value="  own line"), \
         patch("ingestion.sp500_universe.get_sp500_constituents", return_value={}):
        before = context_engine._catalyst_calendar_section("CRDO")
        _write("CRDO", _d(5))
        after = context_engine._catalyst_calendar_section("CRDO")
    assert _live() == [_d(5)]
    assert before == after and "CPI" in after and "earnings" not in after


def test_template_shas_unchanged():
    from agents import analyst
    assert "catalyst_service.storage" not in analyst._BRIEF_MODULES
    assert analyst._template_shas() == {
        "prompt_template_sha": "6b93fe2037b7", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "c553694b23b4", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}


def test_the_switch_is_on_with_a_30_day_window():
    import config
    from ingestion import earnings_calendar as ec
    assert config.CATALYST_SUPERSEDE_MOVED_ESTIMATES is True
    assert config.CATALYST_SUPERSEDE_WINDOW_DAYS == 30
    assert ec._catalyst_supersede_window() == 30


def test_the_switch_off_gives_no_window(monkeypatch):
    import config
    from ingestion import earnings_calendar as ec
    monkeypatch.setattr(config, "CATALYST_SUPERSEDE_MOVED_ESTIMATES", False)
    assert ec._catalyst_supersede_window() is None


# --- refresh_all_earnings and the earnings_calendar_check row ---

class _Ticker:
    def __init__(self, t):
        self.t = t

    @property
    def calendar(self):
        return {"Earnings Date": [TODAY + timedelta(days=5)]}


def _refresh(monkeypatch, on=True, dups=("CAT (a,b)",), upsert=None):
    import config
    from ingestion import earnings_calendar as ec
    monkeypatch.setattr(config, "EARNINGS_CHECK_RECORD_ENABLED", True)
    monkeypatch.setattr(config, "CATALYST_SUPERSEDE_MOVED_ESTIMATES", on)
    fake = types.ModuleType("yfinance")
    fake.Ticker = _Ticker
    monkeypatch.setitem(sys.modules, "yfinance", fake)

    def _ups(**kw):
        if kw.get("superseded") is not None:
            kw["superseded"].update({"superseded": [_d(4)] if kw["ticker"] == "CRDO" else [],
                                     "restored": False})
        return "eid"
    ups = MagicMock(side_effect=upsert or _ups)
    ctx = {"held": set(), "snapshot_age_min": 1.0, "last_print": {}, "calendar_past": {},
           "history": {}, "has_future": {"CRDO": True, "NVDA": True}, "error": None}
    with patch("knowledge_loader.get_all_tickers", return_value=["CRDO", "NVDA"]), \
         patch("knowledge_loader.get_watchlist_entry", return_value={}), \
         patch("db.upsert_earnings_date"), \
         patch("catalyst_service.storage.upsert_earnings_from_sources", ups), \
         patch.object(ec, "_warn_catalyst_duplicates", return_value=list(dups) if dups is not None else None), \
         patch("time.sleep"), \
         patch.object(ec, "_earnings_check_context", return_value=ctx), \
         patch("db.log_activity_direct") as act:
        n = ec.refresh_all_earnings()
    return n, ups, act.call_args[0][4]


def test_the_refresh_passes_the_window_and_records_what_it_superseded(monkeypatch):
    n, ups, extra = _refresh(monkeypatch)
    assert n == 2
    assert all(c.kwargs["supersede_window_days"] == 30 for c in ups.call_args_list)
    assert extra["tickers"]["CRDO"]["catalyst_superseded"] == {"superseded": [_d(4)], "restored": False}
    assert extra["tickers"]["NVDA"]["catalyst_superseded"] == {"superseded": [], "restored": False}
    assert extra["catalyst_supersede_window_days"] == 30 and extra["catalyst_superseded_n"] == 1
    assert extra["catalyst_future_duplicates"] == ["CAT (a,b)"]
    assert extra["catalyst_future_duplicates_n"] == 1


def test_off_the_refresh_passes_no_window(monkeypatch):
    n, ups, extra = _refresh(monkeypatch, on=False)
    assert n == 2
    assert all(c.kwargs["supersede_window_days"] is None and c.kwargs["superseded"] is None
               for c in ups.call_args_list)
    assert extra["tickers"]["CRDO"]["catalyst_superseded"] is None
    assert extra["catalyst_supersede_window_days"] is None and extra["catalyst_superseded_n"] == 0


def test_a_failed_duplicate_read_records_none(monkeypatch):
    _, _, extra = _refresh(monkeypatch, dups=None)
    assert extra["catalyst_future_duplicates"] is None
    assert extra["catalyst_future_duplicates_n"] is None


def test_no_duplicates_records_zero(monkeypatch):
    _, _, extra = _refresh(monkeypatch, dups=())
    assert extra["catalyst_future_duplicates"] == [] and extra["catalyst_future_duplicates_n"] == 0


def test_a_failed_catalyst_write_leaves_superseded_none(monkeypatch):
    _, _, extra = _refresh(monkeypatch, upsert=RuntimeError("disk"))
    assert extra["tickers"]["CRDO"]["catalyst_write"] == "error"
    assert extra["tickers"]["CRDO"]["catalyst_superseded"] is None
    assert extra["catalyst_superseded_n"] == 0


def test_the_duplicate_warning_returns_none_when_the_read_fails(monkeypatch):
    from ingestion import earnings_calendar as ec

    def boom():
        raise sqlite3.OperationalError("no db")
    monkeypatch.setattr("catalyst_service.storage.get_conn", boom)
    assert ec._warn_catalyst_duplicates() is None


def test_the_duplicate_warning_skips_superseded_rows():
    from ingestion import earnings_calendar as ec
    _write("CRDO", _d(4), window=None)
    _write("CRDO", _d(5), window=None)
    assert ec._warn_catalyst_duplicates() == [f"CRDO ({_d(4)},{_d(5)})"]
    _write("CRDO", _d(5))
    assert ec._warn_catalyst_duplicates() == []


# --- review fixes: the gate never misses a blocker; switch-off semantics ---

def _conn():
    return sqlite3.connect(storage.DB_PATH)


def test_blocking_events_reads_superseded_rows():
    """Even a superseded row that somehow blocks reaches the gate."""
    old, _ = _write("CRDO", _d(4))
    new, _ = _write("CRDO", _d(5))
    with _conn() as c:      # bypass the writer: a blocking row left superseded
        c.execute("UPDATE catalyst_events SET confidence = 'conflicting' WHERE event_id = ?", (old,))
    assert _live() == [_d(5)]
    assert [e["event_date"] for e in storage.blocking_events("CRDO", end=_d(40))] == [_d(4)]


@pytest.mark.parametrize("confidence, flags", [("conflicting", {}), ("confirmed", {}),
                                               ("estimated", {"halt_auto_execution": True})])
def test_a_rewrite_as_a_possible_blocker_clears_superseded_by(confidence, flags):
    from catalyst_service.gates import catalyst_gate_check
    old, _ = _write("CRDO", _d(4))
    _write("CRDO", _d(5))
    storage.upsert_event({"ticker": "CRDO", "event_type": "earnings", "event_date": _d(4),
                          "event_date_precision": "estimated", "confidence": confidence,
                          "source_tier": 2, "sources": [], "action_flags": flags})
    assert dict((r[0], r[2]) for r in _rows())[_d(4)] is None
    assert _d(4) in _live()
    blocks = confidence == "conflicting" or flags.get("halt_auto_execution")
    assert catalyst_gate_check("CRDO")["approved"] is (not blocks)


def test_an_estimated_rewrite_keeps_superseded_by():
    """The yfinance path's own rewrite of a superseded date leaves it to
    supersede_moved_estimates (no window: stays superseded)."""
    old, _ = _write("CRDO", _d(4))
    new, _ = _write("CRDO", _d(5))
    _write("CRDO", _d(4), window=None)
    assert dict((r[0], r[2]) for r in _rows())[_d(4)] == new


def test_an_insert_of_a_possible_blocker_is_never_superseded():
    eid = storage.upsert_event({"ticker": "AMD", "event_type": "earnings", "event_date": _d(6),
                                "event_date_precision": "exact", "confidence": "conflicting",
                                "source_tier": 2, "sources": [], "superseded_by": "x"})
    est = storage.upsert_event({"ticker": "AMD", "event_type": "other", "event_date": _d(7),
                                "event_date_precision": "estimated", "confidence": "estimated",
                                "source_tier": 2, "sources": [], "superseded_by": "x"})
    rows = dict((r[1], r[2]) for r in _rows("AMD"))
    assert rows[eid] is None and rows[est] == "x"


def test_a_halt_flagged_estimate_is_never_superseded():
    storage.upsert_event({"ticker": "MU", "event_type": "earnings", "event_date": _d(20),
                          "event_date_precision": "estimated", "confidence": "estimated",
                          "source_tier": 2, "sources": [], "action_flags": {"halt_auto_execution": True}})
    _, sup = _write("MU", _d(21))
    assert sup["superseded"] == [] and _live("MU") == [_d(20), _d(21)]


def test_switching_off_leaves_superseded_rows_hidden_and_does_not_restore():
    """Off, nothing new is superseded, rows superseded while on stay hidden
    from query_events, and a moved-back estimate is not restored."""
    a, _ = _write("ORCL", _d(14))
    b, _ = _write("ORCL", _d(18))
    _write("ORCL", _d(14), window=None)          # moved back while off
    _write("ORCL", _d(22), window=None)          # moved again while off
    assert _rows("ORCL") == [(_d(14), a, b), (_d(18), b, None), (_d(22), _rows("ORCL")[2][1], None)]
    assert _live("ORCL") == [_d(18), _d(22)]
    assert [e["event_date"] for e in storage.query_events(ticker="ORCL", include_superseded=True)] \
        == [_d(14), _d(18), _d(22)]


def test_the_http_route_passes_include_superseded():
    from catalyst_service import main
    _write("CRDO", _d(4))
    _write("CRDO", _d(5))
    assert [e["event_date"] for e in main.query_events(ticker="CRDO")] == [_d(5)]
    assert [e["event_date"] for e in main.query_events(ticker="CRDO", include_superseded=True)] \
        == [_d(4), _d(5)]
