"""The order and trade rows written while a fill's shares wait for their stop
make one connect attempt (connect_retry=False): no retry, no backoff sleep,
the same spill / -1 / None as after the retries. A bracket BUY (its stop is
at the broker) and an EXIT (nothing left to stop) keep the retry, and so
does every default caller."""
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import psycopg2
import pytest

import db
import execution
import tasks
import test_order_row_before_fill_wait as _fw   # its fake orders table (no re-collection)

DNS = 'could not translate host name "db" to address: Temporary failure in name resolution'
RETRYING = "transient connect error, retrying"
LOG_WRITERS = ("log_order", "log_trade", "claim_and_log_trade")
_REAL = {n: getattr(db, n) for n in LOG_WRITERS}


# ── the db writers ────────────────────────────────────────────────────────

def _trade_args():
    return dict(symbol="NVDA", side="BUY", quantity=1, price=100.0, reason="r")


def _order_args():
    return dict(ticker="NVDA", side="BUY", order_type="MARKET", qty=1)


def _claim_args():
    return (7, None, "NVDA", "BUY", 1.0, 100.0, "r")


@pytest.mark.parametrize("name", LOG_WRITERS)
def test_one_attempt_then_the_same_failure_result_and_no_sleep(name, monkeypatch, caplog):
    monkeypatch.setattr(db, "_CONNECT_RETRY_DELAYS", (0.5, 1.5))
    err = psycopg2.OperationalError(DNS)
    call = {"log_order": lambda **k: db.log_order(**_order_args(), **k),
            "log_trade": lambda **k: db.log_trade(**_trade_args(), **k),
            "claim_and_log_trade": lambda **k: db.claim_and_log_trade(*_claim_args(), **k)}[name]
    with patch("db._get_conn", side_effect=[err, MagicMock()]) as get, patch("db._put_conn"), \
         patch("db._time.sleep") as sleep, patch("alerts._send"), caplog.at_level("WARNING"):
        got = call(connect_retry=False)
    assert get.call_count == 1 and not sleep.called and RETRYING not in caplog.text
    assert got == {"log_order": -1, "log_trade": False, "claim_and_log_trade": None}[name]
    if name != "claim_and_log_trade":   # the row is spilled, as after the retries
        assert db._SPILL_PATH.exists() and name in db._SPILL_PATH.read_text()
    else:                               # not spilled: the note stays for reconcile
        assert not db._SPILL_PATH.exists()


@pytest.mark.parametrize("name", LOG_WRITERS)
def test_the_default_still_retries(name):
    err = psycopg2.OperationalError(DNS)
    call = {"log_order": lambda: db.log_order(**_order_args()),
            "log_trade": lambda: db.log_trade(**_trade_args()),
            "claim_and_log_trade": lambda: db.claim_and_log_trade(*_claim_args())}[name]
    conn = MagicMock()
    with patch("db._get_conn", side_effect=[err, err, conn]) as get, patch("db._put_conn"), \
         patch("db._time.sleep") as sleep:
        call()
    assert get.call_count == 3 and not db._SPILL_PATH.exists()
    assert sleep.call_count == 2


def test_one_attempt_on_a_working_connect_writes_as_before():
    conn = MagicMock()
    with patch("db._get_conn", return_value=conn) as get, patch("db._put_conn"):
        assert db.log_trade(**_trade_args(), connect_retry=False) is True
    assert get.call_count == 1 and conn.commit.call_count == 1


# ── the execution paths ───────────────────────────────────────────────────

class _Recording(_fw.FakeOrders):
    """The fake orders table; each order / trade row write records its
    connect_retry, and the names in `real` go to the real db writer (on
    whatever connect the test patches) instead of the fake."""
    def __init__(self, *a, real=(), **k):
        super().__init__(*a, **k)
        self.flags, self.real, self._depth = [], set(real), 0

    def _call(self, name, *a, **k):
        if self._depth == 0:   # the fake's own nested calls (its claim's log_trade) aren't callers
            self.flags.append((name, k.get("connect_retry", True)))
        if name in self.real:
            return _REAL[name](*a, **k)
        k.pop("connect_retry", None)
        self._depth += 1
        try:
            return getattr(super(), name)(*a, **k)
        finally:
            self._depth -= 1

    def log_order(self, *a, **k):
        return self._call("log_order", *a, **k)

    def log_trade(self, *a, **k):
        return self._call("log_trade", *a, **k)

    def claim_and_log_trade(self, *a, **k):
        return self._call("claim_and_log_trade", *a, **k)


def _sell_run(fake, action, shares, owned=42.0, left=None):
    """execute_approved TRIM / EXIT of `shares` with `owned` held; the stop
    record exists, so a TRIM re-places the remainder."""
    place, _ = _fw._broker({"fill_price": 101.5, "filled_qty": float(shares), "status": "Filled"})
    client = MagicMock()
    client.get_open_position.return_value = MagicMock(qty=owned)
    approval = dict(_fw._approval(action))
    approval["risk_json"] = dict(approval["risk_json"], shares_initial=shares)
    rec = {"ticker": "NVDA", "stop_price": 90.0, "entry_price": 95.0, "trailing_active": False,
           "broker_order_id": None}
    with ExitStack() as st:
        for p in fake.patches():
            st.enter_context(p)
        for p in (patch("ibkr.get_ib"), patch("ibkr.get_client", return_value=client),
                  patch("ibkr.cancel_stop_orders_for", return_value=1),
                  patch("ibkr.place_market_order", side_effect=place),
                  patch("ibkr.get_latest_price", return_value=101.5),
                  patch("market_data.get_priced_quote", return_value=None),
                  patch("market_data.is_market_hours", return_value=True),
                  patch("config.USE_BRACKET_ORDERS", False),
                  patch("db.get_position_stop", return_value=rec),
                  patch("db.delete_position_stop"), patch("db.close_trade_outcome"),
                  patch("db.log_trade_outcome"), patch("db.set_stop_broker_order_id"),
                  patch("alerts.send_trade_alert"), patch("alerts._send"),
                  patch("tasks._save_untracked_order", return_value=True),
                  patch("execution._remaining_after_sell",
                        return_value=owned - shares if left is None else left)):
            st.enter_context(p)
        stop = st.enter_context(patch("tasks.manage_stop_place", return_value={"order_id": 9}))
        execution.execute_approved(approval)
    return stop


def _manual_sell_run(fake, qty, owned=42.0):
    place, _ = _fw._broker({"fill_price": 101.5, "filled_qty": float(qty), "status": "Filled"})
    client = MagicMock()
    client.get_open_position.return_value = MagicMock(qty=owned)
    rec = {"ticker": "NVDA", "stop_price": 90.0, "entry_price": 95.0, "trailing_active": False}
    with ExitStack() as st:
        for p in fake.patches():
            st.enter_context(p)
        for p in (patch("ibkr.get_client", return_value=client),
                  patch("ibkr.place_market_order", side_effect=place),
                  patch("ibkr.get_latest_price", return_value=101.5),
                  patch("market_data.get_priced_quote", return_value={"price": 101.5}),
                  patch("market_data.is_market_hours", return_value=True),
                  patch("tasks.manage_cancel_stop_orders_for", return_value=1),
                  patch("execution._stops_still_resting", return_value=0.0),
                  patch("db.get_position_stop", return_value=rec),
                  patch("db.delete_position_stop"), patch("db.close_trade_outcome"),
                  patch("db.set_stop_broker_order_id"), patch("alerts._send"),
                  patch("execution._remaining_after_sell", return_value=owned - qty)):
            st.enter_context(p)
        stop = st.enter_context(patch("tasks.manage_stop_place", return_value={"order_id": 9}))
        stop.result = execution.execute_manual("NVDA", "SELL", qty, "test")
    return stop


def _bracket_buy_run(fake):
    quote = {"price": 100.0, "is_stale": False, "age_minutes": 1.0, "market_open": True}
    with ExitStack() as st:
        for p in fake.patches():
            st.enter_context(p)
        for p in (patch("ibkr.get_ib"), patch("ibkr.get_client"), patch("risk_manager.RiskManager"),
                  patch("ibkr.place_bracket_order",
                        return_value={"parent_order_id": 141, "stop_order_id": 77}),
                  patch("ibkr.get_latest_price", return_value=100.0),
                  patch("market_data.get_priced_quote", return_value=quote),
                  patch("market_data.is_market_hours", return_value=True),
                  patch("market_data.check_gap_confirmation", return_value={"status": "no_gap"}),
                  patch("config.USE_BRACKET_ORDERS", True), patch("time.sleep"),
                  patch("db.set_stop_broker_order_id"), patch("alerts._send"),
                  patch("alerts.send_trade_alert"),
                  patch("execution._capture_original_thesis_if_new")):
            m = st.enter_context(p)
            if p.attribute == "RiskManager":
                m.return_value.is_halted.return_value = False
        stop = st.enter_context(patch("tasks.manage_stop_place", return_value={"order_id": 9}))
        execution.execute_approved(_fw._open_approval())
    return stop


_RUNS = {
    "approval BUY": lambda f: _fw._run_approval_open(f),
    "manual BUY": lambda f: _fw._run_manual_open(f),
    "approval TRIM": lambda f: _sell_run(f, "TRIM", 20),
    "manual SELL": lambda f: _manual_sell_run(f, 20),
}


@pytest.mark.parametrize("path", list(_RUNS))
def test_a_dns_blip_on_a_fill_never_delays_its_stop(path, monkeypatch, caplog):
    monkeypatch.setattr(db, "_CONNECT_RETRY_DELAYS", (0.5, 1.5))
    fake = _Recording(real=LOG_WRITERS)
    with patch("db._get_conn", side_effect=psycopg2.OperationalError(DNS)), \
         patch("db._put_conn"), patch("alerts._send"), caplog.at_level("WARNING"):
        stop = _RUNS[path](fake)
    assert stop.call_count == 1                              # the stop was placed
    names = {n for n, _ in fake.flags}
    assert {"log_order", "log_trade"} <= names, fake.flags   # early row, post-wait row, trade row
    assert all(flag is False for _, flag in fake.flags), fake.flags
    assert RETRYING not in caplog.text


@pytest.mark.parametrize("path", list(_RUNS))
def test_with_a_working_db_the_pre_stop_writes_still_go_in_with_one_attempt(path):
    fake = _Recording()
    stop = _RUNS[path](fake)
    assert stop.call_count == 1
    assert fake.flags and all(flag is False for _, flag in fake.flags), fake.flags
    assert fake.trades, "the trade row is written"


def test_a_claim_that_fails_on_its_one_attempt_returns_none_and_the_stop_still_goes_on():
    # The early row and its fill mark land (fake); the claim is the real one, on a dead connect.
    fake = _Recording(real={"claim_and_log_trade"})
    with patch("db._get_conn", side_effect=psycopg2.OperationalError(DNS)) as get, \
         patch("db._put_conn"), patch("alerts._send"):
        stop = _fw._run_approval_open(fake)
    assert ("claim_and_log_trade", False) in fake.flags
    assert get.call_count == 1                                  # one attempt, the claim's
    assert stop.call_count == 1                                 # the stop work went on
    assert fake.trades == []                                    # left trade_pending
    assert fake.rows[1]["reconcile_note"] in (db.TRADE_PENDING_NOTE,
                                              db.TRADE_PENDING_STOP_DONE_NOTE)


def test_an_exit_keeps_the_retry():
    fake = _Recording()
    _sell_run(fake, "EXIT", 42, owned=42.0, left=0.0)
    assert fake.flags and all(flag is True for _, flag in fake.flags), fake.flags


def test_a_trim_of_the_whole_position_keeps_the_retry():
    fake = _Recording()
    _sell_run(fake, "TRIM", 42, owned=42.0, left=0.0)
    assert fake.flags and all(flag is True for _, flag in fake.flags), fake.flags


def test_the_trade_pending_recovery_claim_keeps_the_retry():
    """tasks._recover_trade_pending_order: a failed claim skips that run's
    stop work, so it must keep the default retry (no connect_retry=False)."""
    import inspect
    src = inspect.getsource(tasks._recover_trade_pending_order)
    assert "db.claim_and_log_trade(" in src and "connect_retry" not in src


def test_a_full_manual_sell_keeps_the_retry():
    fake = _Recording()
    _manual_sell_run(fake, 42, owned=42.0)
    assert fake.flags and all(flag is True for _, flag in fake.flags), fake.flags


def test_a_bracket_buy_keeps_the_retry():
    fake = _Recording()
    _bracket_buy_run(fake)
    assert fake.flags and all(flag is True for _, flag in fake.flags), fake.flags


def test_a_late_fill_books_its_trade_row_with_one_attempt():
    order = {"id": 5, "ticker": "NVDA", "side": "SELL", "intent": "TRIM", "approval_id": None,
             "qty": 20.0}
    with patch("db.log_trade") as log_trade, \
         patch("tasks._reprotect_after_late_sell", return_value=True), \
         patch("db.get_position_stop", return_value=None), patch("alerts._send"):
        tasks._book_late_fill(order, 20.0, 101.5, 101.5, 0.0)
    assert log_trade.call_count == 1
    assert log_trade.call_args.kwargs["connect_retry"] is False
