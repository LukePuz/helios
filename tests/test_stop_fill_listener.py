"""stop_fill_listener: record-only, no network (ib_async objects are fakes)."""
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import config
import stop_fill_listener as sfl

ORDER_METHODS = ("placeOrder", "cancelOrder", "modifyOrder", "reqGlobalCancel",
                 "placeOrderAsync", "whatIfOrder", "reqAutoOpenOrders", "cancelOrderAsync")
AST_ORDER_NAMES = {"placeOrder", "cancelOrder", "modifyOrder", "reqGlobalCancel", "whatIfOrder",
                   "reqAutoOpenOrders", "placeOrderAsync", "cancelOrderAsync", "reqGlobalCancelAsync"}
NOW = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)
T_EXEC = datetime(2026, 12, 5, 15, 5, tzinfo=timezone.utc)
T_OLD = datetime(2026, 12, 5, 14, 59, 30, tzinfo=timezone.utc)
FORBIDDEN_KEYS = {"account", "acctNumber", "price", "shares", "qty", "quantity", "balance",
                  "avgPrice", "avgCost", "position", "cumQty"}


class FakeEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, h):
        self.handlers.append(h)
        return self

    def fire(self, *a):
        for h in self.handlers:
            h(*a)


def make_ib(connected=False):
    ib = MagicMock()
    ib.positionEvent = FakeEvent()
    ib.errorEvent = FakeEvent()
    ib.execDetailsEvent = FakeEvent()
    ib.isConnected.return_value = connected
    ib.RequestTimeout = 0
    ib.reqExecutions.return_value = []
    ib.reqAllOpenOrders.return_value = []
    ib.reqCompletedOrders.return_value = []
    return ib


def pos(sym, qty, sec="STK", acct="ACCT1"):
    return SimpleNamespace(account=acct, contract=SimpleNamespace(symbol=sym, secType=sec),
                           position=qty, avgCost=1.0)


def fill(sym="AAA", exec_id="e1", side="SLD", perm=777, oid=5, cid=30, shares=10, t=T_EXEC):
    ex = SimpleNamespace(execId=exec_id, side=side, time=t, permId=perm, orderId=oid,
                         clientId=cid, shares=shares, price=9.9, acctNumber="ACCT1")
    return SimpleNamespace(contract=SimpleNamespace(symbol=sym), execution=ex)


def trade(order_type="STP", perm=777, oid=5, cid=30, sym="AAA"):
    return SimpleNamespace(order=SimpleNamespace(orderType=order_type, permId=perm, orderId=oid,
                                                 clientId=cid, action="SELL"),
                           contract=SimpleNamespace(symbol=sym))


class World:
    def __init__(self, held=100, sym="AAA", baseline_fills=()):
        self.rows = []
        self.now = NOW
        self.t = 1000.0
        self.ib = make_ib(connected=True)
        self.ib.reqExecutions.return_value = list(baseline_fills)
        self.rec = sfl.StopFillRecorder(writer=lambda *a: self.rows.append(a) or True,
                                        now=lambda: self.now, monotonic=lambda: self.t,
                                        exec_details=False)
        sfl.attach(self.ib, self.rec)
        self.sym = sym
        self.connect(held)

    def connect(self, held):
        self.rec.begin_sync()
        self.ib.positionEvent.fire(pos(self.sym, held))
        self.rec.end_sync(self.ib)

    def drop_to(self, qty):
        self.ib.positionEvent.fire(pos(self.sym, qty))

    def settle(self, secs=4):
        self.t += secs
        self.rec.process_pending(self.ib)

    def extras(self):
        return [r[4] for r in self.rows]


# ---- switch ---------------------------------------------------------------

def test_switch_off_makes_no_connection_and_writes_nothing(monkeypatch):
    monkeypatch.setattr(config, "STOP_FILL_LISTENER_ENABLED", False)
    run = MagicMock()
    monkeypatch.setattr(sfl, "run", run)
    assert sfl.main() == 0
    run.assert_not_called()


def test_switch_default_is_off():
    src = open(config.__file__).read()
    assert "STOP_FILL_LISTENER_ENABLED = False" in src
    assert "STOP_FILL_LISTENER_EXEC_DETAILS = False" in src
    assert config.STOP_FILL_LISTENER_CLIENT_ID == 50


# ---- detection --------------------------------------------------------------

def test_baseline_snapshot_writes_nothing():
    w = World(held=100)
    w.settle()
    assert w.rows == []


def test_drop_to_zero_with_matching_stop_sell_gives_one_stop_order_row():
    w = World()
    w.ib.reqExecutions.return_value = [fill()]
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.drop_to(0)
    w.settle()
    assert len(w.rows) == 1
    stage, ticker, msg, _s, x = w.rows[0]
    assert (stage, ticker) == ("stop_fill_event", "AAA")
    assert x["classification"] == "stop_order" and x["partial"] is False and x["reason"] is None
    assert x["exec_ids"] == ["e1"] and x["perm_ids"] == [777] and x["order_types"] == ["STP"]
    assert x["filled_ratio"] == 0.1          # 10 of 100, a ratio only
    assert x["exec_time_first"].startswith("2026-12-05T15:05") and x["seen_at"]
    assert x["detected_via"] == "position_event"


@pytest.mark.parametrize("otype", ["STP LMT", "TRAIL", "TRAIL LIMIT"])
def test_other_stop_types_classify_stop_order_via_completed_orders(otype):
    w = World()
    w.ib.reqExecutions.return_value = [fill()]
    w.ib.reqCompletedOrders.return_value = [trade(otype)]
    w.drop_to(0)
    w.settle()
    assert w.extras()[0]["classification"] == "stop_order"


def test_non_stop_sell_is_non_stop_sell():
    w = World()
    w.ib.reqExecutions.return_value = [fill()]
    w.ib.reqAllOpenOrders.return_value = [trade("MKT")]
    w.drop_to(0)
    w.settle()
    assert len(w.rows) == 1 and w.extras()[0]["classification"] == "non_stop_sell"


def test_one_row_per_drop_event_groups_executions_and_mixed_classification():
    w = World(held=100)
    w.ib.reqExecutions.return_value = [fill(exec_id="e1", perm=777, shares=70),
                                       fill(exec_id="e2", perm=888, oid=6, shares=30)]
    w.ib.reqAllOpenOrders.return_value = [trade("STP", perm=777), trade("LMT", perm=888, oid=6)]
    w.drop_to(30)
    w.drop_to(0)                      # inside the settle window: the same event
    w.settle()
    assert len(w.rows) == 1
    x = w.extras()[0]
    assert x["exec_ids"] == ["e1", "e2"] and x["perm_ids"] == [777, 888]
    assert x["classification"] == "mixed" and x["filled_ratio"] == 1.0 and x["partial"] is False


def test_settle_window_coalesces_and_delays_the_read():
    w = World(held=100)
    base = w.ib.reqExecutions.call_count
    w.drop_to(70)
    w.settle(1)
    assert w.ib.reqExecutions.call_count == base       # not due yet
    w.t -= 1
    w.drop_to(40)                     # re-arms the settle time
    w.settle(2)
    assert w.ib.reqExecutions.call_count == base
    w.settle(2)
    assert w.ib.reqExecutions.call_count == base + 1   # one read for both drops


def test_match_falls_back_to_client_and_order_id_when_perm_missing():
    w = World()
    w.ib.reqExecutions.return_value = [fill(perm=0)]
    w.ib.reqAllOpenOrders.return_value = [trade("STP", perm=0)]
    w.drop_to(0)
    w.settle()
    assert w.extras()[0]["classification"] == "stop_order"


def test_order_id_zero_is_never_used_as_a_match_key():
    w = World()
    w.ib.reqExecutions.return_value = [fill(perm=0, oid=0)]
    w.ib.reqAllOpenOrders.return_value = [trade("STP", perm=0, oid=0)]
    w.drop_to(0)
    w.settle()
    x = w.extras()[0]
    assert x["classification"] == "unknown" and x["reason"] == "no_order_match"
    assert x["exec_ids"] == ["e1"]


def test_execution_with_unlisted_order_is_unknown_with_exec_id():
    w = World()
    w.ib.reqExecutions.return_value = [fill()]
    w.drop_to(0)
    w.settle()
    x = w.extras()[0]
    assert x["classification"] == "unknown" and x["exec_ids"] == ["e1"]


def test_drop_with_no_execution_is_unknown_no_execution_after_retries():
    w = World()
    w.drop_to(0)
    for _ in range(sfl.RETRY_ATTEMPTS):
        w.settle(6)
    assert len(w.rows) == 1
    x = w.extras()[0]
    assert x["classification"] == "unknown" and x["exec_ids"] == [] and x["exec_time_last"] is None
    assert x["reason"] == "no_execution"
    w.settle(60)
    assert len(w.rows) == 1


def test_read_failures_give_unknown_read_failed():
    w = World()
    w.ib.reqExecutions.side_effect = TimeoutError()
    w.drop_to(0)
    for _ in range(sfl.RETRY_ATTEMPTS):
        w.settle(6)
    assert [x["reason"] for x in w.extras()] == ["read_failed"]


def test_late_execution_is_found_on_a_retry():
    w = World()
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.drop_to(0)
    w.settle()
    assert w.rows == []
    w.ib.reqExecutions.return_value = [fill()]
    w.settle(6)
    assert [x["classification"] for x in w.extras()] == ["stop_order"]


def test_partial_drop_is_partial_true_and_second_drop_has_no_duplicate_exec():
    w = World(held=100)
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.ib.reqExecutions.return_value = [fill(exec_id="e1", shares=40)]
    w.drop_to(60)
    w.settle()
    assert [x["partial"] for x in w.extras()] == [True]
    w.ib.reqExecutions.return_value = [fill(exec_id="e1", shares=40), fill(exec_id="e2", shares=60)]
    w.drop_to(0)
    w.settle()
    assert [(x["exec_ids"], x["partial"]) for x in w.extras()] == [(["e1"], True), (["e2"], False)]


def test_second_drop_already_explained_by_an_earlier_pass_writes_no_unknown():
    w = World(held=100)
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.ib.reqExecutions.return_value = [fill(exec_id="e1", shares=40), fill(exec_id="e2", shares=60)]
    w.drop_to(60)
    w.settle()                         # this pass records e1 and e2 together
    assert [x["exec_ids"] for x in w.extras()] == [["e1", "e2"]]
    w.drop_to(0)                       # explained already: nothing to look for
    for _ in range(sfl.RETRY_ATTEMPTS + 1):
        w.settle(6)
    assert len(w.rows) == 1


def test_ticker_stays_pending_while_the_drop_is_larger_than_the_executions():
    w = World(held=100)
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.ib.reqExecutions.return_value = [fill(exec_id="e1", shares=40)]
    w.drop_to(0)
    w.settle()
    assert len(w.rows) == 1 and "AAA" in w.rec._pending       # 60 shares unexplained
    w.ib.reqExecutions.return_value = [fill(exec_id="e1", shares=40), fill(exec_id="e2", shares=60)]
    w.settle(6)
    assert [x["exec_ids"] for x in w.extras()] == [["e1"], ["e2"]]
    assert "AAA" not in w.rec._pending


def test_baseline_executions_are_remembered_and_not_recorded_later():
    w = World(baseline_fills=[fill(exec_id="old", t=T_OLD)])
    w.ib.reqExecutions.return_value = [fill(exec_id="old", t=T_OLD)]
    w.drop_to(0)
    for _ in range(sfl.RETRY_ATTEMPTS):
        w.settle(6)
    assert [x["exec_ids"] for x in w.extras()] == [[]]       # only the unknown row


def test_executions_after_the_baseline_read_started_are_not_marked_seen():
    w = World(baseline_fills=[fill(exec_id="new", t=T_EXEC)])   # later than the read start
    assert "new" not in w.rec._seen


def test_executions_before_the_event_are_not_recorded():
    w = World()
    w.ib.reqExecutions.return_value = [fill(exec_id="old", t=datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc))]
    w.drop_to(0)
    for _ in range(sfl.RETRY_ATTEMPTS):
        w.settle(6)
    assert [x["exec_ids"] for x in w.extras()] == [[]]


def test_non_stk_buys_and_new_or_growing_positions_are_ignored():
    w = World(held=100)
    w.ib.positionEvent.fire(pos("OPT1", 5, sec="OPT"))
    w.ib.positionEvent.fire(pos("OPT1", 0, sec="OPT"))
    w.drop_to(150)                       # grew
    w.ib.positionEvent.fire(pos("NEW", 10))
    w.settle(60)
    assert w.rows == [] and w.ib.reqExecutions.call_count == 1   # only the baseline read


def test_buy_executions_and_other_tickers_are_ignored():
    w = World()
    w.ib.reqExecutions.return_value = [fill(side="BOT"), fill(sym="ZZZ", exec_id="z")]
    w.drop_to(0)
    w.settle()
    assert w.rows == [] or w.extras()[0]["exec_ids"] == []


# ---- reconnect ----------------------------------------------------------------

def test_drop_across_a_reconnect_writes_one_reconnect_row():
    w = World(held=100)
    w.rec.begin_sync()                   # snapshot after the outage: AAA is gone
    w.ib.reqExecutions.return_value = [fill()]
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.rec.end_sync(w.ib)
    assert "e1" not in w.rec._seen       # pending drop's execution is not swallowed
    w.settle()
    assert len(w.rows) == 1
    x = w.extras()[0]
    assert x["detected_via"] == "reconnect" and x["classification"] == "stop_order"
    assert x["partial"] is False and w.rec.reconnect_rows == 1


def test_reconnect_compares_per_ticker_not_net_totals():
    w = World(held=100)
    w.rec.begin_sync()
    w.ib.positionEvent.fire(pos("BBB", 500))          # another ticker grew a lot
    w.ib.reqExecutions.return_value = [fill()]
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.rec.end_sync(w.ib)
    w.settle()
    assert [(x["ticker"], x["detected_via"]) for x in w.extras()] == [("AAA", "reconnect")]


def test_reconnect_with_unchanged_or_larger_positions_writes_nothing():
    w = World(held=100)
    w.connect(100)
    w.connect(150)
    w.settle(60)
    assert w.rows == []


def test_reconnect_drop_without_execution_is_unknown_via_reconnect():
    w = World(held=100)
    w.connect(40)
    for _ in range(sfl.RETRY_ATTEMPTS):
        w.settle(6)
    x = w.extras()[0]
    assert x["detected_via"] == "reconnect" and x["classification"] == "unknown"
    assert x["partial"] is True


def test_live_pending_drop_survives_a_reconnect():
    w = World(held=100)
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.ib.reqExecutions.return_value = [fill()]
    w.drop_to(0)                         # seen live, not processed yet
    w.connect(0)                         # reconnect before the settle time
    assert "e1" not in w.rec._seen and "AAA" in w.rec._pending
    w.settle()
    assert [x["classification"] for x in w.extras()] == ["stop_order"]


# ---- multi-ticker pass, timeouts, disconnects ---------------------------------

def two_ticker_world():
    w = World(held=100, sym="AAA")
    w.ib.positionEvent.fire(pos("BBB", 50))      # baseline-less add: not a drop
    w.rec._state[("ACCT1", "BBB")] = 50
    w.ib.reqAllOpenOrders.return_value = [trade("STP", perm=777), trade("STP", perm=778, oid=6, sym="BBB")]
    w.fills = [fill(sym="AAA", exec_id="a1", perm=777, shares=100),
               fill(sym="BBB", exec_id="b1", perm=778, oid=6, shares=50)]
    w.drop_to(0)
    w.ib.positionEvent.fire(pos("BBB", 0))
    return w


def test_one_read_per_pass_shared_by_all_due_tickers():
    w = two_ticker_world()
    w.ib.reqExecutions.return_value = w.fills
    base = (w.ib.reqExecutions.call_count, w.ib.reqAllOpenOrders.call_count,
            w.ib.reqCompletedOrders.call_count)
    w.settle()
    assert sorted(x["ticker"] for x in w.extras()) == ["AAA", "BBB"]
    assert (w.ib.reqExecutions.call_count - base[0], w.ib.reqAllOpenOrders.call_count - base[1],
            w.ib.reqCompletedOrders.call_count - base[2]) == (1, 1, 1)


def test_timeout_then_connection_error_mid_pass_still_end_with_rows_for_every_ticker():
    w = two_ticker_world()
    seq = iter([TimeoutError(), w.fills, w.fills, w.fills])

    def execs():
        v = next(seq)
        if isinstance(v, Exception):
            raise v
        return v
    w.ib.reqExecutions.side_effect = execs
    errs = iter([ConnectionError(), None])
    orig = [trade("STP", perm=777), trade("STP", perm=778, oid=6, sym="BBB")]

    def opens():
        e = next(errs)
        if e:
            raise e
        return orig
    w.ib.reqAllOpenOrders.side_effect = opens
    w.settle()            # execution read times out: both retry later
    assert w.rows == []
    w.settle(6)           # orders read raises ConnectionError: pass stops, both stay
    assert w.rows == [] and set(w.rec._pending) == {"AAA", "BBB"}
    w.settle(6)           # clean pass
    assert sorted(x["ticker"] for x in w.extras()) == ["AAA", "BBB"]
    assert w.rec.errors == 2


def test_order_read_timeout_disconnects_and_keeps_every_ticker_pending():
    w = two_ticker_world()
    w.ib.reqExecutions.return_value = w.fills
    w.ib.reqAllOpenOrders.side_effect = TimeoutError()
    w.settle()
    w.ib.disconnect.assert_called_once()
    assert set(w.rec._pending) == {"AAA", "BBB"} and w.rows == []
    w.ib.reqAllOpenOrders.side_effect = None
    w.ib.reqAllOpenOrders.return_value = [trade("STP", perm=777), trade("STP", perm=778, oid=6, sym="BBB")]
    w.settle(6)
    assert sorted(x["ticker"] for x in w.extras()) == ["AAA", "BBB"]


def test_lost_connection_mid_pass_keeps_the_remaining_tickers():
    w = two_ticker_world()
    w.ib.reqExecutions.return_value = w.fills
    w.ib.isConnected.side_effect = [True, False]
    w.settle()
    assert len(w.rows) == 1 and len(w.rec._pending) == 1
    w.ib.isConnected.side_effect = None
    w.ib.isConnected.return_value = True
    w.settle(6)
    assert sorted(x["ticker"] for x in w.extras()) == ["AAA", "BBB"]


def test_reads_are_bounded_at_30_seconds_and_restored():
    w = World()
    seen = {}

    def spy(name, ret):
        def f(*a):
            seen[name] = w.ib.RequestTimeout
            return ret
        return f
    w.ib.reqExecutions.side_effect = spy("exec", [fill()])
    w.ib.reqAllOpenOrders.side_effect = spy("open", [trade("STP")])
    w.ib.reqCompletedOrders.side_effect = spy("done", [])
    w.drop_to(0)
    w.settle()
    assert seen == {"exec": 30.0, "open": 30.0, "done": 30.0}
    assert w.ib.RequestTimeout == 0 and sfl.READ_TIMEOUT_S == 30.0


# ---- safety / counting -------------------------------------------------------

def test_no_order_method_is_ever_called():
    w = World()
    w.ib.reqExecutions.return_value = [fill()]
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.drop_to(0)
    w.settle()
    ib = make_ib(connected=False)
    ib.connect.side_effect = lambda *a, **k: setattr(ib.isConnected, "return_value", True)
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=3,
            recorder=sfl.StopFillRecorder(writer=MagicMock(return_value=True)), lock=FakeLock())
    for mock_ib in (w.ib, ib):
        for name in ORDER_METHODS:
            getattr(mock_ib, name).assert_not_called()


def test_module_source_calls_no_order_method():
    import ast
    tree = ast.parse(open(sfl.__file__).read())
    called = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)
              for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not (called & AST_ORDER_NAMES)
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not (attrs & AST_ORDER_NAMES)


def test_rows_carry_no_account_price_quantity_or_balance():
    w = World()
    w.ib.reqExecutions.return_value = [fill(shares=123)]
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.drop_to(0)
    w.settle()
    x = w.extras()[0]
    assert not (set(x) & FORBIDDEN_KEYS)
    assert set(x) == {"env", "ticker", "exec_ids", "perm_ids", "order_ids", "order_client_ids",
                      "order_types", "exec_time_first", "exec_time_last", "seen_at",
                      "classification", "reason", "partial", "filled_ratio", "detected_via"}
    text = repr(w.rows)
    for needle in ("ACCT1", "9.9", "123"):
        assert needle not in text


def test_handler_exceptions_are_caught_and_counted():
    def boom(*a):
        raise RuntimeError("db down ACCT1")
    rec = sfl.StopFillRecorder(writer=boom, now=lambda: NOW, monotonic=lambda: 0.0, exec_details=True)
    rec.on_position(object())                       # malformed event
    rec.on_exec_details(object(), object())         # malformed event
    ib = make_ib(connected=True)
    ib.reqAllOpenOrders.return_value = [trade("STP")]
    rec.begin_sync(); rec.on_position(pos("AAA", 10)); rec.end_sync(ib)
    ib.reqExecutions.return_value = [fill()]
    rec.on_position(pos("AAA", 0))
    rec._mono = lambda: 100.0
    rec.process_pending(ib)                         # writer raises inside
    assert rec.errors == 3 and rec.recorded == 0


def test_timeout_on_execution_read_is_retried_and_counted():
    w = World()
    w.ib.reqExecutions.side_effect = TimeoutError()
    w.drop_to(0)
    w.settle()
    assert w.rec.errors == 1 and w.rows == [] and "AAA" in w.rec._pending


def test_failed_write_is_retried():
    results = iter([False, True])
    rows = []
    w = World()
    w.rec._writer = lambda *a: rows.append(a) or next(results)
    w.ib.reqExecutions.return_value = [fill()]
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.drop_to(0)
    w.settle()
    w.settle(6)
    assert len(rows) == 2 and w.rec.recorded == 1


# ---- exec-details add-on ------------------------------------------------------

def test_exec_details_addon_off_by_default_and_records_only_stops_once():
    ib = make_ib()
    sfl.attach(ib, sfl.StopFillRecorder(writer=MagicMock(), exec_details=False))
    assert ib.execDetailsEvent.handlers == []
    rows = []
    rec = sfl.StopFillRecorder(writer=lambda *a: rows.append(a) or True, exec_details=True)
    sfl.attach(ib, rec)
    assert len(ib.execDetailsEvent.handlers) == 1
    f = fill()
    rec.on_exec_details(trade("STP"), f)
    rec.on_exec_details(trade("STP"), f)
    rec.on_exec_details(trade("MKT"), fill(exec_id="e2"))
    assert len(rows) == 1 and rows[0][4]["detected_via"] == "exec_details"
    assert rows[0][4]["classification"] == "stop_order" and rows[0][4]["partial"] is None


# ---- loop, connection, lock ----------------------------------------------------

class FakeLock:
    def __init__(self, acquire=True, owned=True):
        self.ok, self.is_owned = acquire, owned
        self.extended, self.released, self.acquired = 0, 0, 0
        self.extend_fails = 0           # number of extend calls that raise

    def acquire(self, blocking=True):
        assert blocking is False
        self.acquired += 1
        return self.ok

    def extend(self, n, replace_ttl=False):
        self.extended += 1
        if self.extend_fails:
            self.extend_fails -= 1
            raise ConnectionError("redis")

    def owned(self):
        return self.is_owned

    def release(self):
        self.released += 1


def connecting_ib():
    ib = make_ib(connected=False)
    ib.connect.side_effect = lambda *a, **k: setattr(ib.isConnected, "return_value", True)
    ib.disconnect.side_effect = lambda *a, **k: setattr(ib.isConnected, "return_value", False)
    return ib


def test_connect_is_readonly_with_no_account_updates_or_replay():
    import ib_async
    ib = connecting_ib()
    lock = FakeLock()
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=3,
            recorder=sfl.StopFillRecorder(writer=MagicMock()), lock=lock)
    ib.connect.assert_called_once()
    _, kw = ib.connect.call_args
    assert kw["readonly"] is True and kw["clientId"] == config.STOP_FILL_LISTENER_CLIENT_ID
    assert kw["raiseSyncErrors"] is True
    assert kw["fetchFields"] == ib_async.StartupFetchNONE
    assert not (kw["fetchFields"] & ib_async.StartupFetch.ACCOUNT_UPDATES)
    assert not (kw["fetchFields"] & ib_async.StartupFetch.EXECUTIONS)
    assert lock.extended >= 1 and lock.released == 1


def test_lock_ttl_is_300():
    assert sfl.LOCK_TTL_S == 300


def test_second_instance_does_not_connect():
    ib = make_ib(connected=False)
    sleeps = []
    sfl.run(ib_factory=lambda: ib, sleep=sleeps.append, max_loops=2,
            recorder=sfl.StopFillRecorder(writer=MagicMock()), lock=FakeLock(acquire=False))
    ib.connect.assert_not_called()
    assert sleeps == [30, 30]


def test_redis_down_means_no_connection():
    class Down(FakeLock):
        def acquire(self, blocking=True):
            raise ConnectionError("redis down")
    ib = make_ib(connected=False)
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=1,
            recorder=sfl.StopFillRecorder(writer=MagicMock()), lock=Down())
    ib.connect.assert_not_called()


def test_extend_failure_with_lock_still_owned_keeps_running():
    lock = FakeLock()
    inst = sfl._Instance(lock)
    assert inst.ensure() is True
    lock.extend_fails = 1
    assert inst.ensure() is True and lock.acquired == 1       # no re-acquire needed


def test_extend_failure_not_owned_reacquires_else_gives_up():
    lock = FakeLock(owned=False)
    inst = sfl._Instance(lock)
    inst.ensure()
    lock.extend_fails = 1
    assert inst.ensure() is True and lock.acquired == 2
    lock.extend_fails = 1
    lock.ok = False
    assert inst.ensure() is False and inst.held is False


def test_extend_failing_mid_run_keeps_pending_drops():
    ib = connecting_ib()
    rec = sfl.StopFillRecorder(writer=MagicMock(return_value=True), exec_details=False)
    lock = FakeLock(owned=False)
    ib.connect.side_effect = lambda *a, **k: (setattr(ib.isConnected, "return_value", True),
                                              ib.positionEvent.fire(pos("AAA", 10)))
    state = {"n": 0}

    def sleeper(sec):
        state["n"] += 1
        if state["n"] == 1:
            ib.positionEvent.fire(pos("AAA", 0))      # drop queued
            lock.extend_fails, lock.ok = 1, False     # next renewal fails and cannot re-take
    ib.sleep.side_effect = sleeper
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=3, recorder=rec, lock=lock)
    assert "AAA" in rec._pending                      # lock loss never clears pending drops
    ib.disconnect.assert_called()


def test_renewed_between_tickers_inside_a_pass():
    w = two_ticker_world()
    w.ib.reqExecutions.return_value = w.fills
    calls = []
    w.rec.keepalive = lambda: calls.append(1) or True
    w.settle()
    assert len(calls) == 2
    w.rec.keepalive = lambda: False                   # lock lost mid-pass
    w2 = two_ticker_world()
    w2.ib.reqExecutions.return_value = w2.fills
    w2.rec.keepalive = lambda: False
    w2.settle()
    assert w2.rows == [] and set(w2.rec._pending) == {"AAA", "BBB"}


def test_sigterm_exits_cleanly_and_releases_the_lock():
    ib = connecting_ib()
    ib.sleep.side_effect = sfl._on_sigterm
    lock = FakeLock()
    with pytest.raises(SystemExit):
        sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=5,
                recorder=sfl.StopFillRecorder(writer=MagicMock()), lock=lock)
    assert lock.released == 1
    ib.disconnect.assert_called()


def test_main_installs_sigterm_handler_and_pooler_env(monkeypatch):
    import os
    import signal
    monkeypatch.setattr(config, "STOP_FILL_LISTENER_ENABLED", True)
    monkeypatch.setattr(os, "environ", {})
    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda sig, h: handlers.setdefault(sig, h))
    monkeypatch.setattr(sfl, "setup_logging", lambda: None)
    monkeypatch.setattr(sfl, "run", lambda: None)
    assert sfl.main() == 0
    with pytest.raises(SystemExit):
        handlers[signal.SIGTERM](signal.SIGTERM, None)
    # The pooler env defaults now run at module top, before config loads .env
    # (test_pooler_port_default_is_set_before_config_loads).


def test_disabled_line_is_logged(monkeypatch, caplog):
    monkeypatch.setattr(config, "STOP_FILL_LISTENER_ENABLED", False)
    with caplog.at_level(logging.INFO, logger="stop_fill_listener"):
        assert sfl.main() == 0
    assert "disabled" in caplog.text


def test_loop_baselines_after_connect_and_survives_handler_error():
    ib = make_ib(connected=False)
    rec = sfl.StopFillRecorder(writer=MagicMock(side_effect=RuntimeError("x")), exec_details=False)
    ib.connect.side_effect = lambda *a, **k: (setattr(ib.isConnected, "return_value", True),
                                              ib.positionEvent.fire(pos("AAA", 10)))
    ib.sleep.side_effect = lambda s: ib.positionEvent.fire(object())
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=3, recorder=rec, lock=FakeLock())
    assert rec.errors >= 1 and rec._state == {("ACCT1", "AAA"): 10}


def test_reconnect_backs_off_on_connect_failure():
    ib = make_ib(connected=False)
    ib.connect.side_effect = ConnectionRefusedError()
    sleeps = []
    sfl.run(ib_factory=lambda: ib, sleep=sleeps.append, max_loops=3,
            recorder=sfl.StopFillRecorder(writer=MagicMock()), lock=FakeLock())
    assert sleeps == [5, 10, 20]


def stepping_clock(step):
    t = {"v": 0.0}

    def f():
        t["v"] += step
        return t["v"]
    return f


def test_failed_heartbeat_reconnects_and_is_counted(monkeypatch):
    ib = connecting_ib()
    monkeypatch.setattr(sfl, "_heartbeat", MagicMock(side_effect=TimeoutError()))
    rec = sfl.StopFillRecorder(writer=MagicMock())
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=4, recorder=rec,
            lock=FakeLock(), monotonic=stepping_clock(31))
    assert rec.heartbeats_failed >= 1 and ib.connect.call_count >= 2


def test_heartbeat_is_a_bounded_reqCurrentTime(monkeypatch):
    import asyncio
    import ib_async
    got = {}

    def fake_run(coro):
        got["coro"] = coro
        coro.close()
    monkeypatch.setattr(ib_async.util, "run", fake_run)
    monkeypatch.setattr(asyncio, "wait_for", lambda aw, timeout: got.update(timeout=timeout) or aw)
    ib = make_ib()
    ib.reqCurrentTimeAsync = MagicMock(return_value=MagicMock(close=lambda: None))
    sfl._heartbeat(ib)
    ib.reqCurrentTimeAsync.assert_called_once()
    assert got["timeout"] == sfl.HEARTBEAT_TIMEOUT_S == 8.0


def test_error_1101_forces_a_reconnect():
    ib = connecting_ib()
    rec = sfl.StopFillRecorder(writer=MagicMock())
    n = {"i": 0}

    def sleeper(s):
        n["i"] += 1
        if n["i"] == 1:
            ib.errorEvent.fire(-1, 1101, "Connectivity restored - data lost", None)
    ib.sleep.side_effect = sleeper
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=3, recorder=rec, lock=FakeLock())
    assert ib.connect.call_count == 2
    ib.errorEvent.fire(-1, 2104, "market data farm ok", None)
    assert rec.force_reconnect is False


def test_counters_summary_is_logged(monkeypatch, caplog):
    ib = connecting_ib()
    monkeypatch.setattr(sfl, "_heartbeat", lambda ib: None)
    with caplog.at_level(logging.INFO, logger="stop_fill_listener"):
        sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=3,
                recorder=sfl.StopFillRecorder(writer=MagicMock()), lock=FakeLock(),
                monotonic=stepping_clock(1000))
    text = caplog.text
    assert "recorded=0" in text and "heartbeats_failed=0" in text and "reconnect_rows=0" in text


# ---- logging, lifecycle ---------------------------------------------------------

@pytest.fixture
def restore_logging():
    names = ("ib_async", "ib_async.wrapper", "ib_async.Decoder")
    saved = {n: (logging.getLogger(n).level, list(logging.getLogger(n).filters)) for n in names}
    root = logging.getLogger()
    root_handlers, root_level = list(root.handlers), root.level
    factory = logging.getLogRecordFactory()
    fe, fs = logging.Formatter.formatException, logging.Formatter.formatStack
    import log_redaction
    installed = log_redaction._installed
    yield
    for n, (lvl, filters) in saved.items():
        lg = logging.getLogger(n)
        lg.setLevel(lvl)
        lg.filters[:] = filters
    root.handlers[:] = root_handlers
    root.setLevel(root_level)
    logging.setLogRecordFactory(factory)
    logging.Formatter.formatException, logging.Formatter.formatStack = fe, fs
    log_redaction._installed = installed


def test_setup_logging_quiets_ib_async_and_redacts(restore_logging):
    import ibkr
    import log_redaction
    sfl.setup_logging()
    assert logging.getLogger("ib_async").level == logging.WARNING
    assert any(isinstance(f, ibkr._DropPortfolioUpdates)
               for f in logging.getLogger("ib_async.wrapper").filters)
    assert log_redaction._installed
    assert "[ACCOUNT]" in log_redaction.redact("account DU1234567 filled")
    sfl.setup_logging()
    assert sum(isinstance(f, ibkr._DropPortfolioUpdates)
               for f in logging.getLogger("ib_async.wrapper").filters) == 1
    assert sum(isinstance(f, sfl._ReduceDecoderErrors)
               for f in logging.getLogger("ib_async.Decoder").filters) == 1


def test_decoder_errors_are_reduced_to_the_exception_type():
    rec = logging.LogRecord("ib_async.Decoder", logging.ERROR, __file__, 1,
                            "Error handling fields: %s", (["U1234567", "100", "9.9"],),
                            (ValueError, ValueError("U1234567"), None))
    assert sfl._ReduceDecoderErrors().filter(rec) is True
    assert rec.getMessage() == "ib_async decoder error (ValueError)"
    assert rec.exc_info is None


def test_process_manager_lists_the_listener_only_with_the_switch(monkeypatch):
    import process_manager as pm
    assert "stop_fill_listener" not in pm.SERVICES          # switch is off
    entry = pm._stop_fill_listener_entry()
    assert entry["cmd"][-1].endswith("stop_fill_listener.py")
    assert entry["log"].name == "stop_fill_listener.log"


def test_unit_and_logrotate_files():
    from pathlib import Path
    root = Path(config.__file__).parent
    unit = (root / "deploy/systemd/helios-stop-fill-listener.service").read_text()
    assert "Environment=SUPABASE_PORT=6543" in unit
    assert "stop_fill_listener.log" in (root / "deploy/logrotate-helios.conf").read_text()


def test_conftest_blocks_real_ib_socket():
    import ib_async
    with pytest.raises(RuntimeError):
        ib_async.IB().connect("127.0.0.1", 1, clientId=1)


# ---- round 4 ---------------------------------------------------------------------

from datetime import timedelta  # noqa: E402


def outage_world():
    w = World(held=100)
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.rec.on_error(-1, 1100, "Connectivity lost", None)
    w.now = NOW + timedelta(minutes=10)
    w.rec.touch()                                   # no-op while lost
    w.ib.reqExecutions.return_value = [fill(t=NOW + timedelta(minutes=2))]   # 8 min before recovery
    return w


def test_touch_is_frozen_while_connectivity_is_lost():
    w = outage_world()
    assert w.rec._alive_at == NOW and w.rec._lost_at == NOW
    w.rec.on_error(-1, 2110, "again", None)
    assert w.rec._lost_at == NOW


@pytest.mark.parametrize("code", [1101, 1102])
def test_fill_during_an_outage_is_found_as_a_reconnect_row(code):
    w = outage_world()
    w.rec.on_error(-1, code, "restored", None)
    assert w.rec.force_reconnect is True
    w.connect(0)                                    # the snapshot after recovery
    w.settle()
    assert len(w.rows) == 1
    x = w.extras()[0]
    assert x["detected_via"] == "reconnect" and x["classification"] == "stop_order"
    assert w.rec._lost_at is None


def test_live_drop_during_an_outage_searches_from_the_loss_time():
    w = outage_world()
    w.drop_to(0)
    assert w.rec._pending["AAA"]["since"] == NOW
    w.settle()
    assert [x["classification"] for x in w.extras()] == ["stop_order"]


def test_silent_hang_still_finds_the_fill_because_alive_moves_only_on_heartbeat():
    w = World(held=100)
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.now = NOW + timedelta(minutes=5)              # time passes with no heartbeat success
    w.ib.reqExecutions.return_value = [fill(t=NOW + timedelta(seconds=20))]
    w.connect(0)
    w.settle()
    assert [x["detected_via"] for x in w.extras()] == ["reconnect"]


def test_run_touches_only_on_a_successful_heartbeat(monkeypatch):
    ib = connecting_ib()
    rec = sfl.StopFillRecorder(writer=MagicMock())
    rec.touch = MagicMock()
    monkeypatch.setattr(sfl, "_heartbeat", lambda ib: None)
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=4, recorder=rec,
            lock=FakeLock(), monotonic=stepping_clock(0.001))
    rec.touch.assert_not_called()
    sfl.run(ib_factory=lambda: connecting_ib(), sleep=lambda s: None, max_loops=4, recorder=rec,
            lock=FakeLock(), monotonic=stepping_clock(31))
    assert rec.touch.call_count >= 1


def test_unexpected_read_exception_counts_an_attempt_and_stops_rereading():
    w = World()
    w.ib.reqExecutions.side_effect = ValueError("odd")
    base = w.ib.reqExecutions.call_count
    w.drop_to(0)
    for _ in range(sfl.RETRY_ATTEMPTS + 3):
        w.settle(6)
    assert w.ib.reqExecutions.call_count - base == sfl.RETRY_ATTEMPTS
    assert [x["reason"] for x in w.extras()] == ["read_failed"] and not w.rec._pending


def test_later_drop_after_an_over_explained_event_still_gets_a_row():
    w = World(held=100)
    w.ib.reqAllOpenOrders.return_value = [trade("STP")]
    w.ib.reqExecutions.return_value = [fill(exec_id="e1", shares=60)]
    w.drop_to(80)                                   # 20 dropped, 60 recorded: surplus 40
    w.settle()
    assert len(w.rows) == 1 and "AAA" not in w.rec._pending
    assert "AAA" not in w.rec._dropped and "AAA" not in w.rec._explained
    w.connect(100)                                  # bought back (new baseline)
    w.drop_to(0)                                    # 100 dropped, only 40 credit, no execution
    for _ in range(sfl.RETRY_ATTEMPTS):
        w.settle(6)
    assert [x["classification"] for x in w.extras()] == ["stop_order", "unknown"]


def test_order_read_timeout_does_not_charge_a_ticker_twice_in_one_pass():
    w = two_ticker_world()
    w.ib.reqExecutions.return_value = [w.fills[1]]          # AAA has no execution yet
    w.ib.reqAllOpenOrders.side_effect = TimeoutError()
    w.settle()
    assert w.rec._pending["AAA"]["attempts"] == 1           # charged once (no execution)
    assert w.rec._pending["BBB"]["attempts"] == 1           # charged once (read failed)


def test_lock_lost_longer_than_the_ttl_resets_to_a_fresh_baseline(monkeypatch):
    monkeypatch.setattr(sfl, "_heartbeat", lambda ib: None)
    ib = connecting_ib()
    rec = sfl.StopFillRecorder(writer=MagicMock(return_value=True))
    lock = FakeLock(owned=False)
    ib.connect.side_effect = lambda *a, **k: (setattr(ib.isConnected, "return_value", True),
                                              ib.positionEvent.fire(pos("AAA", 10)))
    n = {"i": 0}

    def sleeper(sec):
        n["i"] += 1
        if n["i"] == 1:
            ib.positionEvent.fire(pos("AAA", 0))
            lock.extend_fails, lock.ok = 1, False
    ib.sleep.side_effect = sleeper
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: setattr(lock, "ok", True), max_loops=5,
            recorder=rec, lock=lock, monotonic=stepping_clock(400))
    assert ib.connect.call_count == 2 and "AAA" not in rec._pending
    assert rec._state == {("ACCT1", "AAA"): 10}


def test_short_lock_loss_keeps_pending_and_state(monkeypatch):
    monkeypatch.setattr(sfl, "_heartbeat", lambda ib: None)
    ib = connecting_ib()
    rec = sfl.StopFillRecorder(writer=MagicMock(return_value=True))
    lock = FakeLock(owned=False)
    ib.connect.side_effect = lambda *a, **k: (setattr(ib.isConnected, "return_value", True),
                                              ib.positionEvent.fire(pos("AAA", 10)))
    n = {"i": 0}

    def sleeper(sec):
        n["i"] += 1
        if n["i"] == 1:
            ib.positionEvent.fire(pos("AAA", 0))
            lock.extend_fails, lock.ok = 1, False
    ib.sleep.side_effect = sleeper
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: setattr(lock, "ok", True), max_loops=3,
            recorder=rec, lock=lock, monotonic=stepping_clock(1))
    assert "AAA" in rec._pending


def test_heartbeat_is_skipped_when_not_connected(monkeypatch):
    hb = MagicMock()
    monkeypatch.setattr(sfl, "_heartbeat", hb)
    ib = make_ib(connected=False)            # connect "succeeds" but never reports connected
    sfl.run(ib_factory=lambda: ib, sleep=lambda s: None, max_loops=4,
            recorder=sfl.StopFillRecorder(writer=MagicMock()), lock=FakeLock(),
            monotonic=stepping_clock(100))
    hb.assert_not_called()


def test_dashboard_and_config_use_the_new_class_names():
    from pathlib import Path
    root = Path(config.__file__).parent
    for f in ("dashboard.py", "config.py"):
        text = (root / f).read_text()
        assert "stop_order, non_stop_sell, mixed or unknown" in text
        assert "bot_sell" not in text


def test_farm_ok_after_2110_counts_as_recovery():
    """Audit 2026-12-05-1723 #6: TWS may follow a 2110 with only farm-OK codes."""
    rec = sfl.StopFillRecorder(writer=MagicMock(return_value=True), now=lambda: NOW)
    rec.on_error(-1, 2104, "farm ok", None)           # no loss yet: ignored
    assert not rec.force_reconnect
    rec.on_error(-1, 2110, "connectivity broken", None)
    assert rec._lost_at == NOW and not rec.force_reconnect
    rec.on_error(-1, 2106, "HMDS farm ok", None)
    assert rec.force_reconnect


def test_a_loss_with_no_recovery_code_forces_a_reconnect_after_lost_max():
    t = {"now": NOW}
    rec = sfl.StopFillRecorder(writer=MagicMock(return_value=True), now=lambda: t["now"])
    rec.on_error(-1, 2110, "connectivity broken", None)
    t["now"] = NOW + timedelta(seconds=sfl.LOST_MAX_S - 1)
    rec.touch()
    assert not rec.force_reconnect and rec._alive_at != t["now"]
    t["now"] = NOW + timedelta(seconds=sfl.LOST_MAX_S + 1)
    rec.touch()
    assert rec.force_reconnect


def test_pooler_port_default_is_set_before_config_loads():
    src = open(sfl.__file__).read()
    assert src.index('os.environ.setdefault("SUPABASE_PORT", "6543")') < src.index("\nimport config")


def test_farm_ok_during_our_own_connect_does_not_force_another_reconnect():
    """Final review F1: the Gateway sends farm-OK codes on every new connection."""
    rows = []
    rec = sfl.StopFillRecorder(writer=lambda *a: rows.append(a) or True, now=lambda: NOW)
    rec.on_error(-1, 1100, "lost", None)
    rec.on_error(-1, 1102, "restored", None)
    assert rec.force_reconnect
    rec.force_reconnect = False                      # run() clears it before connecting
    rec.begin_sync()
    rec.on_error(-1, 2104, "farm ok", None)          # sent during the connect
    rec.on_error(-1, 2158, "farm ok", None)
    assert not rec.force_reconnect
    rec.end_sync(None)
    assert rec._lost_at is None and not rec.force_reconnect


def test_write_failed_gives_up_without_an_unknown_row():
    """Final review F4: a failed DB write is not a failed read; sells were found."""
    rows = []
    rec = sfl.StopFillRecorder(writer=lambda *a: rows.append(a) or True, now=lambda: NOW)
    rec._pending["AAA"] = {"attempts": sfl.RETRY_ATTEMPTS - 1, "held_before": 10, "since": NOW,
                           "rows": 0, "reconnect": False, "reason": "no_execution", "due": 0}
    rec._dropped["AAA"] = 10.0
    rec._retry_or_give_up("AAA", "write_failed")
    assert "AAA" not in rec._pending and rows == []
    rec._pending["BBB"] = {"attempts": sfl.RETRY_ATTEMPTS - 1, "held_before": 10, "since": NOW,
                           "rows": 0, "reconnect": False, "reason": "no_execution", "due": 0}
    rec._dropped["BBB"] = 10.0
    rec._retry_or_give_up("BBB", "read_failed")
    assert len(rows) == 1                              # a real read failure still writes unknown
