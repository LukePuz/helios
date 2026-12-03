"""execute_approved end to end at the shipped config.FILL_TIME_WAIT_S (audit
2026-11-26-0056 #7). conftest's _no_fill_record_wait sets the cap to 0 for
every other test, so here an OPEN runs through the real
ibkr.place_market_order (a fake IB under it) and the real
db.mark_submitted_order_fill / _stamp_order_fill_complete /
db.write_deferred_fill_stamp (a fake connection
under them), with the cap read from config.py: complete fills mean no wait
sleep. The stamp's own transaction comes after the stop with
config.FILL_STAMP_AFTER_STOP on (as shipped; audit 0056 #3), and between the
fill's commit and the stop with it off (1127's order)."""
import ast
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import config
import db
import execution
import ibkr
import test_order_row_before_fill_wait as _fw   # its fake orders table (a module import: no re-collection)


def _shipped_cap() -> float:
    tree = ast.parse(open(config.__file__).read())
    values = [n.value.value for n in tree.body if isinstance(n, ast.Assign)
              and any(getattr(t, "id", None) == "FILL_TIME_WAIT_S" for t in n.targets)]
    assert len(values) == 1
    return float(values[0])


def _fill(t, shares, exec_id):
    return SimpleNamespace(contract=SimpleNamespace(symbol="ZZZ"),
                           execution=SimpleNamespace(time=t, execId=exec_id, orderId=501,
                                                     shares=shares, price=100.0, side="BOT",
                                                     permId=9001),
                           time=t + timedelta(milliseconds=50))


def _fake_ib(events, fills, late=None):
    """A done, Filled trade for 3 shares. fills: the executions already in
    trade.fills; late: (poll number, fill) that arrives on that wait poll."""
    trade = MagicMock()
    trade.isDone.return_value = True
    trade.order.orderId, trade.order.permId = 501, 9001
    trade.orderStatus.status, trade.orderStatus.filled = "Filled", 3.0
    trade.orderStatus.avgFillPrice = 100.0
    trade.fills = list(fills)
    ib = MagicMock()

    def place(contract, order):
        events.append("placeOrder")
        return trade

    def sleep(secs):
        if secs >= 1:          # place_market_order's 1 s quote settle, before the order
            return
        events.append(f"wait_poll {secs:g}")
        if late is not None and sum(e.startswith("wait_poll") for e in events) == late[0]:
            trade.fills.append(late[1])
    ib.placeOrder.side_effect = place
    ib.sleep.side_effect = sleep
    return ib


def _conn(events):
    """The fill writer's connection: records each statement and commit."""
    cur = MagicMock()
    cur.fetchone.return_value = (100.0, "BUY")      # decision_price, side
    cur.rowcount = 1

    def execute(sql, params=None):
        if sql.startswith("UPDATE orders SET fill_price="):
            events.append("fill UPDATE")
        elif sql.startswith("UPDATE orders SET fill_time_complete"):
            events.append(f"stamp UPDATE {params}")
        elif sql.startswith("SET LOCAL statement_timeout"):
            events.append(sql)
    cur.execute.side_effect = execute
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.commit.side_effect = lambda: events.append("commit")
    return conn


def _run(fills, late=None, after_stop=True):
    events, fake = [], _fw.FakeOrders()
    conn = _conn(events)
    real_mark, real_stamp = db.mark_submitted_order_fill, db.write_deferred_fill_stamp

    def mark(order_id, *a, **k):
        """The real writer on the fake connection, then the fake table kept in step."""
        with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
            n = real_mark(order_id, *a, **k)
        fake.mark_submitted_order_fill(order_id, *a, **k)
        return n

    def stamp(order_id, complete, filled_qty, reset=False):
        """The real deferred stamp on the same fake connection, and the fake table."""
        with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
            real_stamp(order_id, complete, filled_qty, reset=reset)
        fake.write_deferred_fill_stamp(order_id, complete, filled_qty, reset=reset)

    def stop_place(*a, **k):
        events.append("stop")
        return {"order_id": 9, "stop_price": 90.0}
    quote = {"price": 100.0, "is_stale": False, "age_minutes": 1.0, "market_open": True}
    ib = _fake_ib(events, fills, late)
    with ExitStack() as st:
        for p in fake.patches():
            st.enter_context(p)
        for p in (patch.object(config, "FILL_TIME_WAIT_S", _shipped_cap()),
                  patch.object(config, "FILL_STAMP_AFTER_STOP", after_stop),
                  patch("db.mark_submitted_order_fill", side_effect=mark),
                  patch("db.write_deferred_fill_stamp", side_effect=stamp),
                  patch("ibkr.get_ib", return_value=ib), patch("ibkr._stock", return_value=MagicMock()),
                  patch("ibkr.ibi.MarketOrder", return_value=MagicMock(orderId=501)),
                  patch("ibkr._record_order_quote"),
                  patch("ibkr.get_client"), patch("risk_manager.RiskManager"),
                  patch("ibkr.get_latest_price", return_value=100.0),
                  patch("market_data.get_priced_quote", return_value=quote),
                  patch("market_data.is_market_hours", return_value=True),
                  patch("market_data.check_gap_confirmation", return_value={"status": "no_gap"}),
                  patch("config.USE_BRACKET_ORDERS", False),
                  patch("db.set_stop_broker_order_id"), patch("alerts._send"),
                  patch("alerts.send_trade_alert"),
                  patch("execution._capture_original_thesis_if_new"),
                  patch("tasks.manage_stop_place", side_effect=stop_place)):
            m = st.enter_context(p)
            if getattr(p, "attribute", None) == "RiskManager":
                m.return_value.is_halted.return_value = False
        sleeps = st.enter_context(patch("time.sleep"))
        ok = execution.execute_approved(_fw._open_approval())
    return ok, events, fake, sleeps


T1 = datetime(2026, 11, 27, 14, 30, 0, tzinfo=timezone.utc)
COMPLETE = [_fill(T1, 2.0, "0001.aaaa.01.01"), _fill(T1 + timedelta(seconds=1), 1.0, "0001.bbbb.01.01")]


def test_the_shipped_cap_is_on():
    assert _shipped_cap() == 2.0
    assert config.FILL_TIME_WAIT_S == 0          # conftest's _no_fill_record_wait, for contrast


def _stamp(params):
    return ["SET LOCAL statement_timeout = 3000", f"stamp UPDATE {params}", "commit"]


# shipped: after the stop, guarded on the 3 shares the fill write recorded;
# off: 1127's order and statement
_ORDER = {True: ["placeOrder", "fill UPDATE", "commit", "stop"] + _stamp((True, 1, 3.0)),
          False: ["placeOrder", "fill UPDATE", "commit"] + _stamp((True, 1)) + ["stop"]}


@pytest.mark.parametrize("after_stop", [True, False], ids=["stamp_after_stop", "switch_off"])
def test_complete_fills_at_the_shipped_cap_sleep_nothing_and_stamp_once(after_stop):
    ok, events, fake, sleeps = _run(COMPLETE, after_stop=after_stop)
    assert ok is True
    assert not [e for e in events if e.startswith("wait_poll")]       # no fill-record wait sleep
    sleeps.assert_not_called()
    assert events == _ORDER[after_stop]
    row = fake.rows[1]
    assert row["status"] == "filled" and row["fill_time_complete"] is True
    assert fake.stamps == ([(1, True)] if after_stop else [])


@pytest.mark.parametrize("after_stop", [True, False], ids=["stamp_after_stop", "switch_off"])
def test_a_lagging_execution_is_waited_for_before_the_fill_write(after_stop):
    """The m141 case at the shipped cap: the last execution arrives on the
    second poll, so two short ib.sleep polls come before the fill write, and
    the order of the writes and the stop is the same as with complete fills."""
    late = (2, _fill(T1 + timedelta(seconds=1), 1.0, "0001.bbbb.01.01"))
    ok, events, fake, sleeps = _run(COMPLETE[:1], late=late, after_stop=after_stop)
    assert ok is True
    polls = [e for e in events if e.startswith("wait_poll")]
    assert len(polls) == 2
    assert all(float(e.split()[1]) <= ibkr._FILL_RECORDS_POLL_S for e in polls)
    assert [e for e in events if not e.startswith("wait_poll")] == _ORDER[after_stop]
    assert events.index(polls[-1]) < events.index("fill UPDATE")
    assert fake.rows[1]["fill_time_complete"] is True
