"""config.FILL_STAMP_AFTER_STOP beyond execute_approved (batch-1135 row 2):
execute_manual hands back the fill write's orders.fill_time_complete stamp
when a stop may follow it (a BUY, or a SELL of less than the position) and
writes it once its body returns or raises, after the stop work and alerts.
On and off, every side effect is the same, in the same order, except where
that stamp is written; the deferred write keeps row 1's filled_qty guard.
risk_manager._partial_sell_and_resize_stop (profit target) writes its sale
rows, the stamp inline, after the remainder's stop when it is placed; on a
refused re-place, after the re-protect queueing but before the manual action
and alert. tasks._execute_backstop_sell places no stop; its inline stamp
precedes the asynchronous _queue_reprotect and held alerts. The switch
changes neither."""
import importlib.util
import inspect
import os
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

import config
import db
import execution
import test_latency_record as _lr    # _norm, the side-effect comparison's normaliser

STAMP = "STAMP"

_H = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_order_row_before_fill_wait.py")
_spec = importlib.util.spec_from_file_location("_order_row_harness_manual", _H)
_fw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fw)


def _manual_recorded(kind, *, complete, refuse=False, early_ok=True, after_stop=True,
                     filled=None, deferred=None, extra_patches=(), reprotect_ok=True,
                     fill_kwargs=None, guard_text=None):
    """execute_manual with every public db.* call, place_market_order,
    manage_stop_place, tasks._reprotect_after_late_sell, time.sleep,
    alerts._send, tasks._queue_reprotect and tasks.open_manual_action
    recorded in order. kind: "open" (a BUY, nothing
    held), "add" (a BUY onto a held position with a stop record), "sell_part"
    (a SELL of 2 of 5, 3 left to re-stop) or "sell_all" (a SELL of all 5).
    guard_text: the above-market guard adds it to alerts_out (sent by
    risk_manager._send_guard_alerts, recorded). The stamp is one ("STAMP", order row, value) event where it is written
    (as in test_fill_stamp_after_stop). Returns (result, calls)."""
    calls = []
    log_order_ids = iter([11] if early_ok else [-1, 12])
    side = "SELL" if kind.startswith("sell") else "BUY"
    qty = {"open": 3, "add": 3, "sell_part": 2, "sell_all": 5}[kind]
    filled = qty if filled is None else filled

    def rec(name, ret=None, effect=None):
        def f(*a, **k):
            calls.append((name, _lr._norm(a), _lr._norm({x: y for x, y in k.items()
                                                          if x != "stamp_out"})))
            if effect is not None:
                return effect(*a, **k)
            return ret
        return MagicMock(side_effect=f)

    def fill_write(order_id, *a, **k):
        if fill_kwargs is not None:
            fill_kwargs.append(sorted(k))
        c = k.get("fill_time_complete")
        if c is not None:
            if "stamp_out" in k:
                k["stamp_out"].update(order_id=order_id, complete=c, reset=False,
                                      filled_qty=a[1])
            else:
                calls.append((STAMP, order_id, c))
        return 1

    def stamp(order_id, complete, filled_qty, reset=False):
        calls.append((STAMP, order_id, complete))
        if deferred is not None:
            deferred.append((order_id, complete, filled_qty))

    def _refused(*a, **k):
        raise RuntimeError("refused")

    def below_market(t, px, *a, **k):
        if guard_text is not None and k.get("alerts_out") is not None:
            k["alerts_out"].append(guard_text)
        return px

    def place(*a, **k):
        if k.get("on_submitted"):
            k["on_submitted"](1, None)
        return {"filled_qty": filled, "fill_price": 100.0, "order_id": 1, "perm_id": 77,
                "status": "Filled", "fill_time": "2026-11-27T14:30:00+00:00",
                "fill_time_source": "receipt", "fill_time_complete": complete}

    db_fns = {n: rec(f"db.{n}") for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    db_fns["log_order"] = rec("db.log_order", effect=lambda *a, **k: next(log_order_ids))
    db_fns["mark_submitted_order_fill"] = rec("db.mark_submitted_order_fill", effect=fill_write)
    db_fns["update_order_fill"] = rec("db.update_order_fill", effect=fill_write)
    db_fns["claim_and_log_trade"] = rec("db.claim_and_log_trade", ret=True)
    db_fns["write_deferred_fill_stamp"] = MagicMock(side_effect=stamp)
    if kind != "open":
        db_fns["get_position_stop"] = rec("db.get_position_stop",
                                          ret={"stop_price": 90.0, "entry_price": 95.0})
    with ExitStack() as st:
        for p in (patch.object(config, "FILL_STAMP_AFTER_STOP", after_stop),
                  patch.multiple("db", **db_fns), patch("ibkr.get_ib"),
                  patch("ibkr.place_market_order", rec("place_market_order", effect=place)),
                  patch("ibkr.get_latest_price", return_value=100.0),
                  patch("market_data.get_priced_quote", return_value={"price": 100.0}),
                  patch("market_data.is_market_hours", return_value=True),
                  patch("tasks.manage_cancel_stop_orders_for", return_value=0),
                  patch("execution._stops_still_resting", return_value=0.0),
                  patch("execution._remaining_after_sell",
                        return_value=0.0 if kind == "sell_all" else 3.0),
                  patch("risk_manager._floored_level", side_effect=lambda t, px, *a, **k: px),
                  patch("risk_manager._stop_below_market", side_effect=below_market),
                  patch("risk_manager._send_guard_alerts", rec("risk_manager._send_guard_alerts")),
                  patch("tasks.manage_stop_place",
                        rec("manage_stop_place", effect=_refused if refuse else
                            (lambda *a, **k: {"order_id": 9}))),
                  patch("tasks._reprotect_after_late_sell",
                        rec("tasks._reprotect_after_late_sell", ret=reprotect_ok)),
                  patch("time.sleep", rec("time.sleep")),
                  patch("alerts._send", rec("alerts._send")),
                  patch("tasks._queue_reprotect", rec("tasks._queue_reprotect")),
                  patch("tasks.open_manual_action", rec("tasks.open_manual_action"))) + \
                tuple(extra_patches):
            st.enter_context(p)
        rm = st.enter_context(patch("risk_manager.RiskManager"))
        rm.return_value.is_halted.return_value = False
        rm.return_value.calculate_stop.return_value = (92.0, "ATR")
        client = st.enter_context(patch("ibkr.get_client"))
        if kind == "open":
            client.return_value.get_open_position.side_effect = RuntimeError("No open position")
        else:
            client.return_value.get_open_position.return_value = MagicMock(qty=5.0)
        out = execution.execute_manual("NVDA", side, qty, "test")
    return out, calls


def _names(calls):
    return [c[0] for c in calls]


def _without_stamp(calls):
    return [c for c in calls if c[0] != STAMP]


def _fill_write_index(calls):
    return max(i for i, c in enumerate(calls)
               if c[0] in ("db.mark_submitted_order_fill", "db.update_order_fill"))


def _stop_work(names):
    """The last stop placement or re-protect call."""
    return max(i for i, n in enumerate(names)
               if n in ("manage_stop_place", "tasks._reprotect_after_late_sell"))


def _compare(kind, **kw):
    out_on, on = _manual_recorded(kind, **kw)
    out_off, off = _manual_recorded(kind, after_stop=False, **kw)
    assert out_on == out_off
    assert _without_stamp(on) == _without_stamp(off)            # everything else, in order
    return out_on, on, off


@pytest.mark.parametrize("kind", ["open", "add", "sell_part"])
@pytest.mark.parametrize("early_ok", [True, False], ids=["early_row", "late_insert"])
@pytest.mark.parametrize("complete", [True, False])
def test_every_side_effect_is_the_same_on_and_off_but_the_stamp_moves(kind, early_ok, complete):
    out, on, off = _compare(kind, complete=complete, early_ok=early_ok)
    assert out["success"] is True
    row = 11 if early_ok else 12
    assert [c for c in on if c[0] == STAMP] == [c for c in off if c[0] == STAMP] == \
        [(STAMP, row, complete)]
    names_on, names_off = _names(on), _names(off)
    # off: inside the fill write, before the stop work; on: after it, and last
    assert names_off.index(STAMP) == _fill_write_index(off) + 1
    assert names_off.index(STAMP) < _stop_work(names_off)
    assert names_on.index(STAMP) > _stop_work(names_on)
    assert names_on[-1] == STAMP


@pytest.mark.parametrize("kind", ["open", "add", "sell_part"])
def test_a_failed_stop_puts_the_stamp_after_the_reprotect_and_alerts(kind):
    kw = {"reprotect_ok": False} if kind == "add" else {"refuse": True}
    out, on, off = _compare(kind, complete=True, **kw)
    names = _names(on)
    if kind == "open":
        assert names.count("manage_stop_place") == 3
    if kind == "sell_part":
        # the RESTORE queue, the UNPROTECTED alert and the manual action
        restore = [c for c in on if c[0] == "tasks._queue_reprotect"]
        assert [c[1][1]["intent"] for c in restore] == ["RESTORE"]
        assert any("UNPROTECTED POSITION" in c[1][0] for c in on if c[0] == "alerts._send")
    for after in ("tasks._queue_reprotect", "alerts._send", "tasks.open_manual_action"):
        assert names.index(STAMP) > max(i for i, n in enumerate(names) if n == after), after
    assert names[-1] == STAMP


@pytest.mark.parametrize("refuse", [False, True], ids=["stop_placed", "stop_refused"])
def test_a_manual_part_sell_stamps_after_its_guard_alerts(refuse):
    out, on, off = _compare("sell_part", complete=True, refuse=refuse, guard_text="above market")
    names = _names(on)
    sent = [c for c in on if c[0] == "risk_manager._send_guard_alerts"]
    assert len(sent) == 1 and sent[0][1][1] == ["above market"]
    assert names.index(STAMP) > names.index("risk_manager._send_guard_alerts")
    assert names[-1] == STAMP


def test_a_sale_of_the_whole_position_is_not_deferred():
    """No stop follows: the stamp stays with the fill write, on and off."""
    out_on, on = _manual_recorded("sell_all", complete=True)
    out_off, off = _manual_recorded("sell_all", complete=True, after_stop=False)
    assert out_on == out_off and out_on["success"] is True
    assert on == off
    assert _names(on).index(STAMP) == _fill_write_index(on) + 1


def test_no_stamp_value_writes_no_stamp_either_way():
    for kind in ("open", "sell_part"):
        for early_ok in (True, False):
            kw_on, kw_off = [], []
            out_on, on = _manual_recorded(kind, complete=None, early_ok=early_ok, fill_kwargs=kw_on)
            out_off, off = _manual_recorded(kind, complete=None, early_ok=early_ok,
                                            after_stop=False, fill_kwargs=kw_off)
            assert out_on == out_off and on == off and STAMP not in _names(on)
            assert kw_on == kw_off and kw_on and not any("stamp_out" in k for k in kw_on)


def test_a_part_fill_defers_its_stamp_with_the_part_qty():
    deferred = []
    out, on, off = _compare("open", complete=True, filled=2, deferred=deferred)
    assert deferred == [(11, True, 2)]
    partial = [c for c in on if c[0] == "db.mark_submitted_order_fill"][0]
    assert partial[1][3] == "partial"


def test_an_early_return_after_the_fill_writes_the_stamp_once():
    no_row = (patch("execution._write_trade_row", return_value=False),)
    out, on, off = _compare("open", complete=False, extra_patches=no_row)
    assert out["success"] is False
    assert "manage_stop_place" not in _names(on)
    assert [c for c in on if c[0] == STAMP] == [c for c in off if c[0] == STAMP] == \
        [(STAMP, 11, False)]
    assert _names(on)[-1] == STAMP


def test_a_raise_in_the_body_after_the_fill_still_writes_the_stamp_once():
    boom = (patch("execution._write_stop_record", side_effect=RuntimeError("boom")),)
    with pytest.raises(RuntimeError):
        _manual_recorded("open", complete=True, extra_patches=boom)
    calls = []
    real = execution._flush_fill_stamp
    with patch("execution._flush_fill_stamp",
               side_effect=lambda t, p: calls.append(dict(p or {})) or real(t, p)):
        with pytest.raises(RuntimeError):
            _manual_recorded("open", complete=True, extra_patches=boom)
    assert calls == [{"order_id": 11, "complete": True, "reset": False, "filled_qty": 3}]


def test_switch_off_passes_no_stamp_out_and_flushes_nothing():
    with patch.object(config, "FILL_STAMP_AFTER_STOP", False), \
         patch("execution._execute_manual_body", return_value={"success": True}) as body, \
         patch("db.write_deferred_fill_stamp") as w:
        assert execution.execute_manual("NVDA", "BUY", 3, "test") == {"success": True}
    assert body.call_args.kwargs == {"fill_stamp": None}
    w.assert_not_called()


def test_the_body_has_no_defaults_of_its_own():
    """bucket and conviction are required on the body, so the wrapper's
    defaults are the only ones; tasks reads the wrapper's conviction default
    through inspect.signature (it follows the lock decorator's __wrapped__)."""
    body = inspect.signature(execution._execute_manual_body).parameters
    assert body["bucket"].default is inspect.Parameter.empty
    assert body["conviction"].default is inspect.Parameter.empty
    outer = inspect.signature(execution.execute_manual).parameters
    assert (outer["bucket"].default, outer["conviction"].default) == ("Accelerator", 7)
    import tasks
    src = inspect.getsource(tasks)
    assert 'inspect.signature(execution.execute_manual).parameters["conviction"].default' in src


def test_the_lock_wraps_the_body_and_the_stamp():
    """execute_manual keeps its ticker lock (the busy reply) and the flush runs
    inside it: the body and the deferred write are under one lock."""
    src = inspect.getsource(execution.execute_manual)
    assert "_execute_manual_body(" in src and "_flush_fill_stamp(ticker, fill_stamp)" in src
    assert src.index("try:") < src.index("_execute_manual_body(") < src.index("finally:")
    mod = inspect.getsource(execution)
    i = mod.index("def execute_manual(")
    assert "@locked_by_ticker" in mod[mod.rindex("\n\n\n", 0, i):i]


# ------------------------------------------------------------ B1 on the manual path

def _manual_partial_buy(after_stop, reconcile_during_stop):
    """A manual BUY for 3, 2 filled, through FakeOrders (its deferred stamp
    mirrors the SQL guard); reconcile may book the remainder while the stop
    is placed. Returns the order row."""
    fake = _fw.FakeOrders()
    place, _ = _fw._broker({"fill_price": 100.0, "filled_qty": 2.0, "status": "Filled",
                            "fill_time_complete": True})

    def stop_place(*a, **k):
        if reconcile_during_stop:
            assert fake.update_order_fill(1, 100.0, 3.0, "filled", expect_filled_qty=2.0) is True
        return {"order_id": 9}
    with ExitStack() as st:
        for p in fake.patches():
            st.enter_context(p)
        client = st.enter_context(patch("ibkr.get_client"))
        client.return_value.get_open_position.side_effect = RuntimeError("No open position")
        for p in (patch.object(config, "FILL_STAMP_AFTER_STOP", after_stop),
                  patch("risk_manager.RiskManager"),
                  patch("market_data.get_priced_quote", return_value={"price": 100.0}),
                  patch("ibkr.place_market_order", side_effect=place),
                  patch("db.set_stop_broker_order_id"), patch("alerts._send"),
                  patch("tasks.manage_stop_place", side_effect=stop_place)):
            m = st.enter_context(p)
            if getattr(p, "attribute", None) == "RiskManager":
                m.return_value.is_halted.return_value = False
                m.return_value.calculate_stop.return_value = (92.0, "ATR")
        execution.execute_manual("ZZZ", "BUY", 3, "test")
    return fake, fake.rows[1]


@pytest.mark.parametrize("after_stop", [True, False], ids=["stamp_after_stop", "switch_off"])
def test_a_reconcile_write_before_the_stamp_leaves_null(after_stop):
    fake, row = _manual_partial_buy(after_stop, reconcile_during_stop=True)
    assert row["filled_qty"] == 3.0 and row["fill_time_complete"] is None
    assert fake.stamps == []


@pytest.mark.parametrize("after_stop", [True, False], ids=["stamp_after_stop", "switch_off"])
def test_without_a_reconcile_write_the_manual_part_fill_keeps_its_stamp(after_stop):
    fake, row = _manual_partial_buy(after_stop, reconcile_during_stop=False)
    assert row["filled_qty"] == 2.0 and row["fill_time_complete"] is True
    assert fake.stamps == ([(1, True)] if after_stop else [])


# ------------------------------------------------------------ the two paths left as they are

def _pt_recorded(after_stop, complete=True, refuse=False):
    import risk_manager
    calls = []

    def rec(name, ret=None, effect=None):
        def f(*a, **k):
            calls.append((name, _lr._norm(a), _lr._norm(k)))
            return effect(*a, **k) if effect is not None else ret
        return MagicMock(side_effect=f)

    def fill(order_id, *a, **k):
        calls.append(("db.update_order_fill", order_id, "stamp_out" in k))
        return True

    def _refused(*a, **k):
        raise RuntimeError("refused")
    client = MagicMock()
    client.get_open_position.return_value = MagicMock(qty=70)
    with patch.object(config, "FILL_STAMP_AFTER_STOP", after_stop), \
         patch("market_data.is_market_hours", return_value=True), \
         patch("execution._stops_still_resting", return_value=0.0), \
         patch("db.get_position_stop", return_value={"stop_price": 90.0}), \
         patch("db.set_stop_broker_order_id", rec("db.set_stop_broker_order_id")), \
         patch("tasks.manage_cancel_stop_orders_for", rec("tasks.manage_cancel_stop_orders_for")), \
         patch("ibkr.place_market_order", rec("place_market_order", ret={
             "order_id": 501, "perm_id": 9001, "fill_price": 126.0, "filled_qty": 30.0,
             "status": "Filled", "fill_time_complete": complete})), \
         patch("ibkr.get_client", return_value=client), \
         patch("tasks.manage_stop_place", rec("manage_stop_place", effect=_refused if refuse
                                               else (lambda *a, **k: {"order_id": 8}))), \
         patch("tasks._queue_reprotect", rec("tasks._queue_reprotect")), \
         patch("tasks.open_manual_action", rec("tasks.open_manual_action")), \
         patch("alerts._send", rec("alerts._send")), \
         patch("db.log_trade", rec("db.log_trade")), \
         patch("db.log_order", rec("db.log_order", ret=11)), \
         patch("db.update_order_fill", side_effect=fill), \
         patch("db.write_deferred_fill_stamp") as w:
        object.__new__(risk_manager.RiskManager)._partial_sell_and_resize_stop(
            "NVDA", 100, 30, 100.0, decision_price=126.0)
    assert not w.called
    return calls


@pytest.mark.parametrize("refuse", [False, True], ids=["stop_placed", "stop_refused"])
def test_the_profit_target_sale_already_stamps_after_the_stop(refuse):
    on, off = _pt_recorded(True, refuse=refuse), _pt_recorded(False, refuse=refuse)
    assert on == off
    names = [c[0] for c in on]
    fill = names.index("db.update_order_fill")
    assert fill > names.index("manage_stop_place")      # the rows come after the re-place
    assert on[fill] == ("db.update_order_fill", 11, False)   # stamped in the write, not deferred
    if refuse:
        # As it is (risk_manager writes the rows early so reconcile sees the
        # order as the bot's): after the re-protect queueing, before the
        # manual action and the UNPROTECTED alert.
        unprotected = [i for i, c in enumerate(on)
                       if c[0] == "alerts._send" and "UNPROTECTED POSITION" in c[1][0]]
        assert len(unprotected) == 1
        assert names.index("tasks._queue_reprotect") < fill < names.index("tasks.open_manual_action") \
            < unprotected[0]


def test_the_backstop_sale_places_no_stop_and_is_unchanged():
    import tasks
    src = inspect.getsource(tasks._execute_backstop_sell)
    assert "manage_stop_place" not in src and "stamp_out" not in src
    fill = src.index("db.update_order_fill(")
    assert "fill_time_complete=result.get(\"fill_time_complete\")" in src[fill:fill + 500]
