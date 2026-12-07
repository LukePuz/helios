"""Yahoo 1-minute quote fallback for a BUY whose IBKR quote is stale or
missing (config STALE_QUOTE_FALLBACK_ENABLED, default off):
execution._stale_quote_fallback / quote_fallback.live_fallback_check.

Off: the stale-price branch exactly as before, Yahoo never read. On: one
bounded Yahoo read; any failed rule (price, RTH bar, age, sizing price, a
raise, a timeout) takes the stale branch. An accepted Yahoo price then runs
through execute_approved's own drift abort and gap section, with the Yahoo
gap dict standing in for IBKR's unreadable gap check (pending waits on the
gap chain, failed aborts as a fade). A SELL never reads Yahoo. No network, no DB, no broker."""
import contextlib
import inspect
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import execution
import quote_fallback

ET = quote_fallback._et()
# Monday 2026-12-07 09:40 ET (14:40 UTC).
NOW = datetime(2026, 12, 7, 14, 40, tzinfo=timezone.utc)
STALE = {"price": 100.0, "is_stale": True, "age_minutes": 2251.0, "market_open": True,
         "price_source": "daily_fallback"}
FRESH_IBKR = {"price": 100.0, "is_stale": False, "age_minutes": 1.0, "market_open": True,
              "price_source": "1min"}
UNREADABLE = {"status": "unreadable"}


class _FixedDT(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


_REAL_LIVE_CHECK = quote_fallback.live_fallback_check


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(quote_fallback, "datetime", _FixedDT)
    # conftest stubs the live check in shipped-defaults mode; this file tests it.
    monkeypatch.setattr(quote_fallback, "live_fallback_check", _REAL_LIVE_CHECK)


def _minutes(start_hm, n, open_=101.0, close=101.0, first_open=None):
    """n 1-minute bars from start_hm (ET, today) with the given open/close;
    first_open overrides the first bar's open (the session open)."""
    h, m = start_hm
    start = datetime(2026, 12, 7, h, m, tzinfo=ET)
    idx = pd.DatetimeIndex([start + timedelta(minutes=i) for i in range(n)])
    opens = [open_] * n
    if first_open is not None and n:
        opens[0] = first_open
    return pd.DataFrame({"Open": opens, "Close": [close] * n}, index=idx)


def _daily(prior_close=100.0):
    idx = pd.DatetimeIndex([datetime(2026, 12, d, tzinfo=ET) for d in (2, 3, 4)])
    return pd.DataFrame({"Close": [prior_close] * 3}, index=idx)


def _approval(action="OPEN", price_at_sizing=100.0):
    return {"id": 77, "ticker": "NVDA", "action": action, "conviction": 7,
            "thesis_bucket": "Accelerator", "stop_loss_price": 90.0,
            "risk_json": {"shares_initial": 10, "price_at_sizing": price_at_sizing,
                          "stop_loss_price": 90.0}}


def _run(approval, *, enabled=True, quote=STALE, quote_exc=None, bars=None, daily=None,
         bars_exc=None, ibkr_gap=UNREADABLE, stale_stub=True, market_open=True,
         minute_fn=None):
    """execute_approved with every outside call mocked. Returns a dict of the
    mocks of interest."""
    import db
    import tasks
    db_fns = {n: MagicMock(return_value=None) for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    kw = {"side_effect": quote_exc} if quote_exc else {"return_value": quote}
    if minute_fn is not None:
        mb = {"side_effect": minute_fn}
    elif bars_exc is not None:
        mb = {"side_effect": bars_exc}
    else:
        mb = {"return_value": _minutes((9, 30), 10) if bars is None else bars}
    stale_out = MagicMock(return_value=False)
    with patch.multiple("db", **db_fns), \
         patch("config.STALE_QUOTE_FALLBACK_ENABLED", enabled), \
         patch("config.STALE_QUOTE_FALLBACK_MAX_AGE_MIN", 2), \
         patch("config.USE_BRACKET_ORDERS", False), \
         patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order", return_value={
             "filled_qty": 10, "fill_price": 101.0, "order_id": 1, "status": "Filled"}) as order, \
         patch("ibkr.get_latest_price", return_value=101.0) as latest, \
         patch("market_data.get_priced_quote", **kw), \
         patch("market_data.is_market_hours", return_value=market_open), \
         patch("market_data.check_gap_confirmation", return_value=ibkr_gap) as ibkr_gap_check, \
         patch("quote_fallback.minute_bars", **mb) as minute, \
         patch("quote_fallback.daily_bars",
               return_value=_daily() if daily is None else daily) as day, \
         patch("tasks.manage_stop_place", side_effect=tasks.OrdersCallExpired("x")), \
         patch("tasks._queue_reprotect"), \
         patch("tasks.retry_deferred_entry"), \
         patch("tasks.stale_quote_fallback_shadow"), \
         patch("time.sleep"), \
         patch("alerts._send") as send, patch("alerts.send_trade_alert"), \
         (patch("execution._stale_buy_outcome", stale_out) if stale_stub
          else contextlib.nullcontext()):
        if approval["action"] in ("TRIM", "EXIT"):
            client.return_value.get_open_position.return_value = MagicMock(qty=10.0)
        else:
            client.return_value.get_open_position.side_effect = Exception("No open position")
        client.return_value.get_all_positions.return_value = []
        result = execution.execute_approved(approval)
        queued = db_fns["log_activity_queued"]
        return {"result": result, "order": order, "latest": latest, "minute": minute,
                "daily": day, "stale": stale_out, "queued": queued, "send": send,
                "gap": ibkr_gap_check, "db": db_fns}


def _rows(queued, stage):
    return [c for c in queued.call_args_list if c.args and c.args[0] == stage]


def _fallback_row(m):
    rows = _rows(m["queued"], "quote_fallback_used")
    assert len(rows) == 1, rows
    return rows[0].args[4]


# ── switch off: unchanged ────────────────────────────────────────────────────

def test_shipped_default_is_on_with_n_2():
    """Read from config.py's source: conftest switches the live value off in
    the default test mode."""
    import config
    src = inspect.getsource(config)
    assert "\nSTALE_QUOTE_FALLBACK_ENABLED = True\n" in src
    assert "\nSTALE_QUOTE_FALLBACK_MAX_AGE_MIN = 2\n" in src


@pytest.mark.parametrize("case", ["stale", "none", "raised"])
def test_off_takes_the_stale_branch_and_never_reads_yahoo(case):
    kw = {"stale": {"quote": STALE}, "none": {"quote": None},
          "raised": {"quote_exc": RuntimeError("hmds")}}[case]
    m = _run(_approval(), enabled=False, **kw)
    assert m["result"] is False
    m["stale"].assert_called_once()
    m["minute"].assert_not_called()
    m["daily"].assert_not_called()
    m["order"].assert_not_called()
    m["latest"].assert_not_called()
    assert not _rows(m["queued"], "quote_fallback_used")


def test_off_helper_reads_nothing():
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", False), \
         patch("market_data.is_market_hours") as hours, \
         patch("quote_fallback.live_fallback_check") as check:
        assert execution._stale_quote_fallback("NVDA", {"id": 1}, "BUY", STALE, 100.0) is None
    hours.assert_not_called()
    check.assert_not_called()


# ── switch on, a rule fails: stale branch ────────────────────────────────────

REJECTS = {
    "no_price": dict(bars=_minutes((9, 30), 0)),
    "bar_not_rth": dict(bars=_minutes((9, 20), 10)),            # last bar 09:29 premarket
    "too_old": dict(bars=_minutes((9, 30), 6)),                 # last bar 09:35, 5 min old
}
REASON = {}


@pytest.mark.parametrize("case", sorted(REJECTS))
def test_on_a_failed_rule_takes_the_stale_branch(case, monkeypatch):
    # No first-minute re-read, whatever the wall clock (its own tests:
    # test_stale_quote_fallback_rth_reread.py).
    monkeypatch.setattr(execution, "_rth_reread_wait_s", lambda now=None: 0.0)
    m = _run(_approval(), **REJECTS[case])
    m["stale"].assert_called_once()
    m["order"].assert_not_called()
    row = _fallback_row(m)
    assert row["accepted"] is False
    assert row["reason"] == REASON.get(case, case)
    assert row["approval_id"] == 77


# ── switch on, Yahoo price accepted: execution's own drift and gap rules ────

def test_yahoo_gap_pending_takes_the_gap_chain():
    """6% gap, 5 regular-hours bars: the gap section waits (gap re-check),
    not the 3-minute stale chain."""
    import tasks
    with patch("tasks.retry_deferred_entry") as retry:
        m = _run(_approval(), bars=_minutes((9, 34), 5, open_=106.0, close=106.0, first_open=106.0))
    row = _fallback_row(m)
    assert row["accepted"] is True and row["yf_gap_status"] == "pending"
    m["stale"].assert_not_called()
    m["order"].assert_not_called()
    assert execution.last_outcome_reason() == (
        "deferred: waiting for gap confirmation, re-check scheduled")


def test_yahoo_gap_failed_aborts_as_a_fade():
    m = _run(_approval(), bars=_minutes((9, 30), 10, open_=102.0, close=102.0, first_open=106.0))
    row = _fallback_row(m)
    assert row["accepted"] is True and row["yf_gap_status"] == "failed"
    m["stale"].assert_not_called()
    m["order"].assert_not_called()
    assert execution.last_outcome_reason() == "skipped: opening gap fading"
    assert any("given back" in c.args[0] for c in m["send"].call_args_list)


def test_yahoo_gap_unreadable_leaves_the_ibkr_unreadable_path():
    m = _run(_approval(), daily=_daily().iloc[0:0])
    row = _fallback_row(m)
    assert row["accepted"] is True and row["yf_gap_status"] == "unreadable"
    m["stale"].assert_not_called()
    m["order"].assert_not_called()
    assert execution.last_outcome_reason().startswith(("deferred:", "skipped:", "failed:"))


def test_on_without_a_sizing_price_takes_the_stale_branch():
    m = _run(_approval(price_at_sizing=None))
    m["stale"].assert_called_once()
    m["order"].assert_not_called()
    row = _fallback_row(m)
    assert row["accepted"] is False and row["reason"] == "no_sizing_price"


def test_on_yahoo_raising_takes_the_stale_branch():
    m = _run(_approval(), bars_exc=RuntimeError("yf down"))
    m["stale"].assert_called_once()
    m["order"].assert_not_called()
    row = _fallback_row(m)
    assert row["reason"] == "fetch_error" and row["error"] == "RuntimeError"


def test_on_yahoo_hanging_times_out_to_the_stale_branch(monkeypatch):
    release = threading.Event()

    def hang(ticker):
        release.wait(5)
        return _minutes((9, 30), 10)

    monkeypatch.setattr(execution, "_STALE_QUOTE_FALLBACK_TIMEOUT_S", 0.2)
    try:
        m = _run(_approval(), minute_fn=hang)
    finally:
        release.set()
    m["stale"].assert_called_once()
    m["order"].assert_not_called()
    assert _fallback_row(m)["reason"] == "timeout"


def test_on_market_closed_reads_no_yahoo():
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("market_data.is_market_hours", return_value=False), \
         patch("quote_fallback.minute_bars") as minute, \
         patch("db.log_activity_queued") as queued:
        assert execution._stale_quote_fallback("NVDA", {"id": 1}, "BUY", STALE, 100.0) is None
    minute.assert_not_called()
    assert queued.call_args.args[4]["reason"] == "market_closed"


def test_the_real_stale_branch_still_runs_on_a_reject():
    """Not stubbed: the existing deferral (re-check scheduled, no order)."""
    m = _run(_approval(), bars=_minutes((9, 30), 6), stale_stub=False)
    assert m["result"] is False
    m["order"].assert_not_called()
    assert execution.last_outcome_reason() == "deferred: stale price, re-check scheduled"


# ── switch on, every rule passes: the order goes on the Yahoo price ──────────

@pytest.mark.parametrize("case", ["stale", "none", "raised"])
def test_on_all_pass_places_the_order_on_the_yahoo_price(case):
    kw = {"stale": {"quote": STALE}, "none": {"quote": None},
          "raised": {"quote_exc": RuntimeError("hmds")}}[case]
    m = _run(_approval(), **kw)
    m["stale"].assert_not_called()
    m["order"].assert_called_once()
    assert m["order"].call_args.args[:3] == ("NVDA", "BUY", 10)
    row = _fallback_row(m)
    assert row["accepted"] is True and row["reason"] == "ok"
    assert row["yf_price"] == 101.0 and row["yf_age_min"] == 1.0 and row["bar_in_rth"] is True
    assert row["drift_pct"] == 1.0 and row["yf_gap_status"] == "no_gap"
    assert row["ibkr_price_source"] == {"stale": "daily_fallback", "none": "none",
                                        "raised": "error: RuntimeError"}[case]
    # IBKR's gap check ran, read nothing, and Yahoo's status stood in.
    m["gap"].assert_called_once_with("NVDA")
    # The order row carries the Yahoo price as the submit price, and the
    # entry reference row names the source.
    sub = [c.kwargs.get("submit_price") for c in m["db"]["log_order"].call_args_list]
    assert sub and all(p == 101.0 for p in sub)
    ref = _rows(m["queued"], "entry_ref_age")
    assert ref and ref[0].args[4]["submit_price_source"] == "yahoo_1m"
    assert ref[0].args[4]["submit_quote_is_stale"] is False
    # No "STALE PRICE ... will proceed" alert for the Yahoo-priced BUY.
    assert not any("STALE PRICE" in c.args[0] for c in m["send"].call_args_list)


def test_on_confirmed_yahoo_gap_is_accepted():
    m = _run(_approval(),
             bars=_minutes((9, 30), 10, open_=106.0, close=106.0, first_open=106.0))
    row = _fallback_row(m)
    assert row["accepted"] is True and row["yf_gap_status"] == "confirmed"
    m["order"].assert_called_once()


def test_a_readable_ibkr_gap_verdict_still_governs():
    """Yahoo stands in only for an unreadable IBKR gap check: IBKR's
    'failed' still aborts."""
    failed = {"status": "failed", "gap_pct": 0.06, "retracement_pct": 0.7,
              "prior_close": 100.0, "open_price": 106.0, "current_price": 101.8}
    m = _run(_approval(), ibkr_gap=failed)
    assert _fallback_row(m)["accepted"] is True
    m["order"].assert_not_called()
    assert execution.last_outcome_reason() == "skipped: opening gap fading"


def test_ibkr_gap_check_raising_uses_the_yahoo_gap():
    yf = {"status": "pending", "gap_pct": 0.06, "retracement_pct": 0.0, "prior_close": 100.0,
          "open_price": 106.0, "current_price": 106.0}
    with patch("market_data.check_gap_confirmation", side_effect=RuntimeError("hmds")):
        g = execution._gap_with_yahoo_fallback("NVDA", {"fallback": {"gap": yf}})
    assert g == {**yf, "source": "yahoo_1m"}
    for bad in ({"status": "unreadable"}, {"status": "error:KeyError"}, None):
        with patch("market_data.check_gap_confirmation", return_value=UNREADABLE):
            g = execution._gap_with_yahoo_fallback("NVDA", {"fallback": {"gap": bad}})
        assert g == {"status": "unreadable"}


def test_ibkr_prior_session_no_gap_is_not_a_verdict():
    """IBKR's 1-min read returned only yesterday: check_gap_confirmation says
    no_gap with no gap_pct. The Yahoo fading gap must still abort."""
    prior_only = {"status": "no_gap", "gap_pct": None, "retracement_pct": None,
                  "prior_close": None, "open_price": None, "current_price": None}
    m = _run(_approval(), ibkr_gap=prior_only,
             bars=_minutes((9, 30), 10, open_=102.0, close=102.0, first_open=106.0))
    assert _fallback_row(m)["yf_gap_status"] == "failed"
    m["order"].assert_not_called()
    assert execution.last_outcome_reason() == "skipped: opening gap fading"
    real_no_gap = {**prior_only, "gap_pct": 0.01, "open_price": 101.0}
    with patch("market_data.check_gap_confirmation", return_value=real_no_gap):
        g = execution._gap_with_yahoo_fallback(
            "NVDA", {"fallback": {"gap": {"status": "failed"}}})
    assert g is real_no_gap   # a measured IBKR no_gap still governs


def test_drift_beyond_the_abort_uses_executions_drift_abort():
    """The Yahoo price is accepted and execute_approved's own > 8% drift
    abort stops the order (drift_record's boundary matches)."""
    bars = _minutes((9, 30), 10, open_=108.5, close=108.5, first_open=108.5)
    m = _run(_approval(), bars=bars, daily=_daily(108.0))
    row = _fallback_row(m)
    assert row["accepted"] is True and row["would_pass_drift"] is False
    m["order"].assert_not_called()
    assert execution.last_outcome_reason() == "skipped: price drifted since sizing"


def test_live_check_skips_the_duplicate_shadow():
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("tasks.publish_bounded") as pub, \
         patch("tasks.retry_deferred_entry"), patch("alerts._send"):
        execution._stale_buy_outcome("NVDA", {"id": 1}, "OPEN", STALE, 100.0, 100.0, 1, 1)
    pub.assert_not_called()
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", False), \
         patch("tasks.publish_bounded", return_value="ok") as pub, \
         patch("tasks.retry_deferred_entry"), patch("alerts._send"):
        execution._stale_buy_outcome("NVDA", {"id": 1}, "OPEN", STALE, 100.0, 100.0, 1, 1)
    pub.assert_called_once()


# ── SELL never reads Yahoo ───────────────────────────────────────────────────

def test_sell_never_uses_the_fallback():
    m = _run(_approval(action="EXIT"), quote=STALE, stale_stub=False)
    m["minute"].assert_not_called()
    m["daily"].assert_not_called()
    assert not _rows(m["queued"], "quote_fallback_used")
    m["order"].assert_called_once()
    assert m["order"].call_args.args[1] == "SELL"


def test_helper_refuses_a_sell():
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("quote_fallback.live_fallback_check") as check:
        assert execution._stale_quote_fallback("NVDA", {"id": 1}, "SELL", STALE, 100.0) is None
    check.assert_not_called()


# ── quote_fallback.live_fallback_check on its own ────────────────────────────

def test_live_check_never_refetches_on_none():
    with patch("quote_fallback.minute_bars", return_value=None) as mb, \
         patch("quote_fallback.daily_bars", return_value=_daily()):
        rec = quote_fallback.live_fallback_check("NVDA", 100.0, 2, timeout_s=2)
    assert rec["accepted"] is False and rec["reason"] == "fetch_error" and rec["error"] == "no_data"
    assert mb.call_count == 1


def test_live_check_accepts_at_the_age_bound():
    with patch("quote_fallback.minute_bars", return_value=_minutes((9, 30), 9)), \
         patch("quote_fallback.daily_bars", return_value=_daily()):
        rec = quote_fallback.live_fallback_check("NVDA", 100.0, 2, timeout_s=2)
    assert rec["age_min"] == 2.0 and rec["accepted"] is True


# ── the quote_fallback_used row: Yahoo gap fields and sizing provenance ─────

def _sized_stale_approval():
    a = _approval()
    a["risk_json"].update(
        arrival={"sizing_price_source": "latest_quote", "sizing_price_is_stale": True,
                 "sizing_price_quote_source": "daily_fallback", "sizing_price_age_s": 230400.0},
        price_source_buy={"fresh_quote_source": "daily_fallback"})
    return a


def test_row_carries_the_yahoo_gap_numbers_and_sizing_provenance():
    with patch("tasks.retry_deferred_entry"):
        m = _run(_sized_stale_approval(),
                 bars=_minutes((9, 34), 5, open_=106.0, close=106.0, first_open=106.0))
    row = _fallback_row(m)
    assert row["yf_gap_status"] == "pending"
    assert row["yf_gap_pct"] == pytest.approx(0.06) and row["yf_retracement_pct"] == 0.0
    assert row["yf_rth_bars"] == 5
    assert row["sizing_price_source"] == "latest_quote"
    assert row["sizing_price_is_stale"] is True
    assert row["sizing_price_quote_source"] == "daily_fallback"
    assert row["sizing_price_age_s"] == 230400.0


def test_row_gap_and_sizing_fields_are_none_when_unknown():
    """No sizing provenance in risk_json, and a no_gap read (no retracement)."""
    row = _fallback_row(_run(_approval()))
    assert row["yf_gap_status"] == "no_gap" and row["yf_rth_bars"] == 10
    assert row["yf_gap_pct"] == pytest.approx(0.01) and row["yf_retracement_pct"] is None
    for k in ("sizing_price_source", "sizing_price_is_stale", "sizing_price_quote_source",
              "sizing_price_age_s"):
        assert row[k] is None
    # A rejected read with no bars: every gap field None, the row still written.
    row = _fallback_row(_run(_approval(), bars_exc=RuntimeError("yf down")))
    assert (row["yf_gap_pct"], row["yf_retracement_pct"], row["yf_rth_bars"]) == (None, None, None)


def test_row_field_helpers_never_raise():
    assert execution._fallback_row_gap_fields({"gap_pct": "x", "rth_bars": True}) == {
        "yf_gap_pct": None, "yf_retracement_pct": None, "yf_rth_bars": None}
    assert execution._fallback_row_gap_fields(None)["yf_rth_bars"] is None
    assert execution._fallback_row_sizing_fields(None)["sizing_price_source"] is None
    assert execution._fallback_row_sizing_fields(
        {"risk_json": {"arrival": "bad", "price_source_buy": 3}})["sizing_price_age_s"] is None


def test_fallback_gap_counts_rth_bars_only_when_read():
    g = quote_fallback.fallback_gap("NVDA", NOW, bars=_minutes((9, 20), 15), daily=_daily())
    assert g["rth_bars"] == 5   # 09:30-09:34; the premarket bars are not counted
    assert quote_fallback.fallback_gap("NVDA", NOW, bars=_minutes((9, 20), 5),
                                       daily=_daily())["rth_bars"] is None


# ── fetch-timeout cooldown ───────────────────────────────────────────────────

def test_a_timeout_starts_a_cooldown_that_skips_yahoo_then_expires(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(quote_fallback, "_monotonic", lambda: clock["t"])
    release = threading.Event()

    def hang(ticker):
        release.wait(5)
        return _minutes((9, 30), 10)

    try:
        with patch("quote_fallback.minute_bars", side_effect=hang), \
             patch("quote_fallback.daily_bars", return_value=_daily()):
            rec = quote_fallback.live_fallback_check("NVDA", 100.0, 2, timeout_s=0.2)
    finally:
        release.set()
    assert rec["reason"] == "timeout"
    assert quote_fallback._fetch_timeout_at == 1000.0
    clock["t"] = 1059.0
    with patch("quote_fallback.minute_bars") as mb, patch("quote_fallback.daily_bars") as day:
        rec = quote_fallback.live_fallback_check("NVDA", 100.0, 2, timeout_s=2)
    assert rec["accepted"] is False and rec["reason"] == "cooldown" and rec["error"] is None
    mb.assert_not_called()
    day.assert_not_called()
    clock["t"] = 1060.0
    with patch("quote_fallback.minute_bars", return_value=_minutes((9, 30), 10)), \
         patch("quote_fallback.daily_bars", return_value=_daily()):
        rec = quote_fallback.live_fallback_check("NVDA", 100.0, 2, timeout_s=2)
    assert rec["accepted"] is True and rec["reason"] == "ok"


def test_cooldown_still_writes_the_row_and_takes_the_stale_branch(monkeypatch):
    monkeypatch.setattr(quote_fallback, "_fetch_timeout_at", quote_fallback._monotonic())
    m = _run(_approval())
    m["minute"].assert_not_called()
    m["stale"].assert_called_once()
    m["order"].assert_not_called()
    row = _fallback_row(m)
    assert row["accepted"] is False and row["reason"] == "cooldown"


def test_other_fetch_errors_start_no_cooldown():
    with patch("quote_fallback.minute_bars", side_effect=RuntimeError("yf down")), \
         patch("quote_fallback.daily_bars", return_value=_daily()):
        rec = quote_fallback.live_fallback_check("NVDA", 100.0, 2, timeout_s=2)
    assert rec["reason"] == "fetch_error"
    assert quote_fallback._fetch_timeout_at is None
    assert quote_fallback._in_fetch_cooldown() is False


def test_non_finite_values_are_stored_as_none():
    rec = {"accepted": False, "reason": "too_old", "source": "yahoo_1m", "price": float("nan"),
           "drift_pct": float("inf"), "gap": {"status": "unreadable", "gap_pct": float("nan")}}
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("market_data.is_market_hours", return_value=True), \
         patch("quote_fallback.live_fallback_check", return_value=rec), \
         patch("db.log_activity_queued") as q:
        assert execution._stale_quote_fallback("NVDA", {"id": 1}, "BUY", STALE, 100.0) is None
    x = q.call_args.args[4]
    assert x["yf_price"] is None and x["drift_pct"] is None and x["yf_gap_pct"] is None
    assert x["reason"] == "too_old"
