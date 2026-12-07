"""config.FILL_STAMP_AFTER_STOP (audit 2026-11-26-0056 #3): in execute_approved,
the orders.fill_time_complete stamp of a market BUY is written after its stop
work and alerts, and a TRIM's at the end of the SELL branch (after its
re-stop), not in its own transaction between the fill write and the stop. On
and off, every side effect is the same, in the same order, except where that
one stamp is written; its value and row are the same. The deferred UPDATE is
guarded on the filled_qty the fill write recorded, so a reconcile write in
between leaves it NULL, as its reset does with the stamp first."""
import importlib.util
import os
import inspect
import logging
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

import config
import db
import execution
import test_entry_ref_age as _er     # its quote and arrival fixtures (a module import: no re-collection)
import test_latency_record as _lr    # _norm, the side-effect comparison's normaliser

STAMP = "STAMP"


def _execute_recorded(action, *, complete, refuse=False, early_ok=True, after_stop=True,
                      fail_mark_stamp=False, shares=1, filled=1, deferred=None,
                      extra_patches=()):
    """execute_approved with every public db.* call, place_market_order,
    manage_stop_place, time.sleep, alerts._send, send_trade_alert,
    tasks._queue_reprotect and tasks.open_manual_action recorded in order (as
    test_latency_record's harness), and tasks._send_alert_texts (the real
    one, recorded). The completeness stamp is recorded as one
    ("STAMP", order row, value) event where it is written: inside the fill
    write (switch off: the real writer stamps right after its commit) or at
    db.write_deferred_fill_stamp (switch on; deferred, if given, collects its
    (order row, value, filled_qty)). Returns (return value, calls)."""
    calls = []
    log_order_ids = iter([11] if early_ok else [-1, 12])
    import tasks
    real_send_texts = tasks._send_alert_texts

    def rec(name, ret=None, effect=None):
        def f(*a, **k):
            calls.append((name, _lr._norm(a), _lr._norm({x: y for x, y in k.items()
                                                          if x != "stamp_out"})))
            if effect is not None:
                return effect(*a, **k)
            return ret
        return MagicMock(side_effect=f)

    def fill_write(order_id, *a, **k):
        """The real writer's stamp rule: after a write that updated the row,
        the stamp is written (no stamp_out) or handed back (stamp_out)."""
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

    side = "SELL" if action == "TRIM" else "BUY"
    approval = {"id": 171, "ticker": "NVDA", "action": action, "conviction": 7,
                "thesis_bucket": "Accelerator", "stop_loss_price": 90.0,
                "risk_json": {"shares_initial": shares, "price_at_sizing": 100.0,
                              "stop_loss_price": 90.0, "arrival": _er._arrival()}}
    db_fns = {n: rec(f"db.{n}") for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    db_fns["log_order"] = rec("db.log_order", effect=lambda *a, **k: next(log_order_ids))
    db_fns["mark_submitted_order_fill"] = rec("db.mark_submitted_order_fill", effect=fill_write)
    db_fns["update_order_fill"] = rec("db.update_order_fill", effect=fill_write)
    db_fns["claim_and_log_trade"] = rec("db.claim_and_log_trade", ret=True)
    db_fns["write_deferred_fill_stamp"] = MagicMock(side_effect=stamp)
    if fail_mark_stamp:
        db_fns["write_deferred_fill_stamp"] = MagicMock(side_effect=RuntimeError("pool"))
    if action == "TRIM":
        db_fns["get_position_stop"] = rec("db.get_position_stop",
                                          ret={"stop_price": 90.0, "entry_price": 95.0})
    place = {"filled_qty": filled, "fill_price": 100.0, "order_id": 1, "perm_id": 77,
             "status": "Filled", "quote": dict(_er.QUOTE), "fill_time": _er.SUB,
             "fill_time_source": "receipt", "fill_time_complete": complete}
    with ExitStack() as st:
        for p in (patch.object(config, "FILL_STAMP_AFTER_STOP", after_stop),
                  patch.multiple("db", **db_fns), patch("ibkr.get_ib"),
                  patch("ibkr.place_market_order",
                        rec("place_market_order", effect=lambda *a, **k: (
                            k["on_submitted"](1, None) if k.get("on_submitted") else None,
                            dict(place))[1])),
                  patch("ibkr.get_latest_price", return_value=100.0),
                  patch("ibkr.cancel_stop_orders_for", return_value=0),
                  patch("market_data.get_priced_quote", return_value=_er._pq()),
                  patch("market_data.check_gap_confirmation", return_value={"status": "no_gap"}),
                  patch("market_data.is_market_hours", return_value=True),
                  patch("config.USE_BRACKET_ORDERS", False),
                  patch("execution._whole_position_stop", return_value=(95.0, None)),
                  patch("execution._remaining_after_sell", return_value=4.0),
                  patch("execution._now_utc", return_value=_er.SUB),
                  patch("risk_manager._floored_level", side_effect=lambda t, px, *a, **k: px),
                  patch("risk_manager._stop_below_market", side_effect=lambda t, px, *a, **k: px),
                  patch("tasks.manage_stop_place",
                        rec("manage_stop_place", effect=_refused if refuse else
                            (lambda *a, **k: {"order_id": 9}))),
                  patch("time.sleep", rec("time.sleep")),
                  patch("alerts._send", rec("alerts._send")),
                  patch("alerts.send_trade_alert", rec("send_trade_alert")),
                  patch("tasks._queue_reprotect", rec("tasks._queue_reprotect")),
                  patch("tasks.open_manual_action", rec("tasks.open_manual_action")),
                  patch("tasks._send_alert_texts",
                        rec("tasks._send_alert_texts", effect=real_send_texts))) + \
                tuple(extra_patches):
            st.enter_context(p)
        client = st.enter_context(patch("ibkr.get_client"))
        if side == "SELL":
            client.return_value.get_open_position.return_value = MagicMock(qty=5.0)
            client.return_value.get_all_positions.return_value = [MagicMock(symbol="NVDA", qty=5.0)]
        else:
            client.return_value.get_open_position.side_effect = Exception("No open position")
            client.return_value.get_all_positions.return_value = []
        ok = execution.execute_approved(approval)
    return ok, calls


def _names(calls):
    return [c[0] for c in calls]


_ROW_KEY = "fill_stamp_after_stop"     # the entry_ref_age row's split key: differs on and off


def _is_ref_row(c):
    return c[0] == "db.log_activity_queued" and c[1] and c[1][0] == "entry_ref_age"


def _without_row_key(calls):
    """calls with the entry_ref_age row's fill_stamp_after_stop left out (by
    name; every other key of the row is kept)."""
    out = []
    for c in calls:
        if _is_ref_row(c):
            extra = {k: v for k, v in c[1][4].items() if k != _ROW_KEY}
            c = (c[0], c[1][:4] + (extra,) + c[1][5:]) + c[2:]
        out.append(c)
    return out


def _row_key(calls):
    rows = [c for c in calls if _is_ref_row(c)]
    assert len(rows) == 1 and _ROW_KEY in rows[0][1][4]
    return rows[0][1][4][_ROW_KEY]


def _without_stamp(calls):
    return [c for c in _without_row_key(calls) if c[0] != STAMP]


def _fill_write_index(calls):
    return max(i for i, c in enumerate(calls)
               if c[0] in ("db.mark_submitted_order_fill", "db.update_order_fill"))


@pytest.mark.parametrize("action", ["OPEN", "ADD"])
@pytest.mark.parametrize("refuse", [False, True], ids=["stop_placed", "stop_refused_3x"])
@pytest.mark.parametrize("early_ok", [True, False], ids=["early_row", "late_insert"])
@pytest.mark.parametrize("complete", [True, False])
def test_every_side_effect_is_the_same_on_and_off_but_the_stamp_moves(action, refuse, early_ok,
                                                                    complete):
    ok_on, on = _execute_recorded(action, complete=complete, refuse=refuse, early_ok=early_ok)
    ok_off, off = _execute_recorded(action, complete=complete, refuse=refuse, early_ok=early_ok,
                                    after_stop=False)
    assert ok_on == ok_off is True
    assert _without_stamp(on) == _without_stamp(off)            # everything else, in order
    assert (_row_key(on), _row_key(off)) == (True, False)
    row = 11 if early_ok else 12
    assert [c for c in on if c[0] == STAMP] == [(STAMP, row, complete)]
    assert [c for c in off if c[0] == STAMP] == [(STAMP, row, complete)]
    names_on, names_off = _names(on), _names(off)
    assert names_on.count("manage_stop_place") == (3 if refuse else 1)
    # off: inside the fill write, before the stop; on: after the last place attempt
    assert names_off.index(STAMP) == _fill_write_index(off) + 1
    assert names_off.index(STAMP) < names_off.index("manage_stop_place")
    last_place = max(i for i, n in enumerate(names_on) if n == "manage_stop_place")
    assert names_on.index(STAMP) > last_place
    # after the stop block's held-back alert texts, and (refused) after the
    # reprotect queueing, its UNPROTECTED alert and manual action
    after = ["tasks._send_alert_texts"] + (
        ["tasks._queue_reprotect", "alerts._send", "tasks.open_manual_action"] if refuse else [])
    for name in after:
        assert names_on.index(STAMP) > names_on.index(name), name
    # the stop block's own flush, not the function's finally (after the trade alert)
    assert names_on.index(STAMP) < names_on.index("send_trade_alert")


@pytest.mark.parametrize("action", ["OPEN", "TRIM"])
def test_no_stamp_value_writes_no_stamp_either_way(action):
    ok_on, on = _execute_recorded(action, complete=None)
    ok_off, off = _execute_recorded(action, complete=None, after_stop=False)
    assert ok_on == ok_off is True
    assert _without_row_key(on) == _without_row_key(off) and STAMP not in _names(on)


@pytest.mark.parametrize("complete", [True, False])
def test_a_trim_re_stop_is_placed_before_its_stamp(complete):
    ok_on, on = _execute_recorded("TRIM", complete=complete)
    ok_off, off = _execute_recorded("TRIM", complete=complete, after_stop=False)
    assert ok_on == ok_off is True
    assert _without_stamp(on) == _without_stamp(off)
    assert [c for c in on if c[0] == STAMP] == [c for c in off if c[0] == STAMP] == \
        [(STAMP, 11, complete)]
    names_on, names_off = _names(on), _names(off)
    assert names_on.count("manage_stop_place") == 1
    assert names_off.index(STAMP) < names_off.index("manage_stop_place")
    assert names_on.index(STAMP) > names_on.index("manage_stop_place")
    # the SELL branch's own flush, not the function's finally (after the trade alert)
    assert names_on.index(STAMP) < names_on.index("send_trade_alert")


def test_a_trim_of_the_whole_position_stamps_at_the_end_of_the_sell_branch():
    """No shares left: no re-stop, and the stamp still comes from the SELL
    branch (before the trade alert), not the finally."""
    left = (patch("execution._remaining_after_sell", return_value=0.0),)
    ok_on, on = _execute_recorded("TRIM", complete=True, extra_patches=left)
    ok_off, off = _execute_recorded("TRIM", complete=True, after_stop=False, extra_patches=left)
    assert ok_on == ok_off is True
    assert _without_stamp(on) == _without_stamp(off)
    names = _names(on)
    assert "manage_stop_place" not in names
    assert names.index(STAMP) > names.index("db.close_trade_outcome")
    assert names.index(STAMP) < names.index("send_trade_alert")


@pytest.mark.parametrize("action", ["OPEN", "TRIM"])
def test_a_part_fill_defers_its_stamp_with_the_part_qty(action):
    deferred = []
    ok_on, on = _execute_recorded(action, complete=True, shares=3, filled=2, deferred=deferred)
    ok_off, off = _execute_recorded(action, complete=True, shares=3, filled=2, after_stop=False)
    assert ok_on == ok_off is True
    assert _without_stamp(on) == _without_stamp(off)
    assert [c for c in on if c[0] == STAMP] == [c for c in off if c[0] == STAMP] == \
        [(STAMP, 11, True)]
    assert deferred == [(11, True, 2)]                 # guarded on the 2 shares written
    partial = [c for c in on if c[0] == "db.mark_submitted_order_fill"][0]
    assert partial[1][3] == "partial"


def test_an_early_return_after_the_fill_writes_the_stamp_once_from_the_finally():
    """_write_trade_row False: the fill is left to reconcile before the stop;
    the finally writes the deferred stamp, the same value, once."""
    no_row = (patch("execution._write_trade_row", return_value=False),)
    ok_on, on = _execute_recorded("OPEN", complete=False, extra_patches=no_row)
    ok_off, off = _execute_recorded("OPEN", complete=False, after_stop=False,
                                    extra_patches=no_row)
    assert ok_on is ok_off is False
    assert execution.last_outcome_reason().startswith(execution._LEFT_TO_RECONCILE)
    assert _without_stamp(on) == _without_stamp(off)
    assert [c for c in on if c[0] == STAMP] == [c for c in off if c[0] == STAMP] == \
        [(STAMP, 11, False)]
    assert "manage_stop_place" not in _names(on)
    # from the finally: the stamp, then the entry_ref_age row (and the
    # plan_at_fill row, when PLAN_AT_FILL_RECORD_ENABLED is on)
    names = _names(on)
    assert names[names.index(STAMP) + 1:] == \
        ["db.log_activity_queued"] * (1 + bool(config.PLAN_AT_FILL_RECORD_ENABLED))


def test_a_failed_stamp_write_changes_nothing_else():
    ok, calls = _execute_recorded("OPEN", complete=True, fail_mark_stamp=True)
    ok_ref, ref = _execute_recorded("OPEN", complete=True)
    assert ok is ok_ref is True
    assert _without_row_key(calls) == _without_stamp(ref)
    assert _row_key(calls) is _row_key(ref) is True


@pytest.mark.parametrize("action", ["OPEN", "ADD"])
def test_the_row_key_says_which_order_fill_to_stop_ms_measured(action):
    """entry_ref_age.fill_stamp_after_stop: True on, False off (the split for
    fill_to_stop_ms, which leaves out the stamp's transaction only when on);
    the same with no stamp value, where neither order writes one."""
    for complete in (True, False, None):
        _ok, on = _execute_recorded(action, complete=complete)
        _ok, off = _execute_recorded(action, complete=complete, after_stop=False)
        assert (_row_key(on), _row_key(off)) == (True, False), complete


def test_the_row_key_is_none_when_no_fill_write_was_reached():
    """Present on every row (None: unknown), as the row's other keys are."""
    for after_stop in (True, False):
        _ok, calls = _execute_recorded("OPEN", complete=True, filled=0, after_stop=after_stop)
        assert _row_key(calls) is None
        assert STAMP not in _names(calls)


def test_a_raise_after_the_fill_still_writes_the_stamp_once():
    """The stop block raises before the place loop: the finally writes the
    deferred stamp (the same value, once)."""
    with patch("execution._write_stop_record", side_effect=RuntimeError("boom")):
        ok, calls = _execute_recorded("OPEN", complete=False)
    assert ok is False
    assert [c for c in calls if c[0] == STAMP] == [(STAMP, 11, False)]
    assert "manage_stop_place" not in _names(calls)


def test_flush_writes_once_and_never_raises():
    pending = {"order_id": 5, "complete": True, "reset": False, "filled_qty": 3.0}
    with patch("db.write_deferred_fill_stamp") as w:
        execution._flush_fill_stamp("NVDA", pending)
        execution._flush_fill_stamp("NVDA", pending)
        execution._flush_fill_stamp("NVDA", None)
        execution._flush_fill_stamp("NVDA", {})
    w.assert_called_once_with(5, True, 3.0, reset=False)
    assert pending == {}
    with patch("db.write_deferred_fill_stamp", side_effect=RuntimeError("x")):
        execution._flush_fill_stamp("NVDA", {"order_id": 5, "complete": False, "filled_qty": 1})


def test_stamp_kw_is_empty_unless_deferred():
    assert execution._stamp_kw(None) == {}
    d = {}
    assert execution._stamp_kw(d) == {"stamp_out": d} and execution._stamp_kw(d)["stamp_out"] is d


def test_which_fills_wait_for_the_stop():
    with patch.object(config, "FILL_STAMP_AFTER_STOP", True):
        assert execution._stamp_after_stop("BUY", "OPEN", False) is True
        assert execution._stamp_after_stop("BUY", "ADD", False) is True
        assert execution._stamp_after_stop("BUY", "OPEN", True) is False     # bracket
        assert execution._stamp_after_stop("SELL", "TRIM", False) is True
        assert execution._stamp_after_stop("SELL", "EXIT", False) is False   # no stop follows
    with patch.object(config, "FILL_STAMP_AFTER_STOP", False):
        assert execution._stamp_after_stop("BUY", "OPEN", False) is False


def test_the_switch_ships_on():
    import ast
    tree = ast.parse(open(config.__file__).read())
    values = [n.value.value for n in tree.body if isinstance(n, ast.Assign)
              and any(getattr(t, "id", None) == "FILL_STAMP_AFTER_STOP" for t in n.targets)]
    assert values == [True]


# ------------------------------------------------------------ db: the handed-back stamp

def _conn():
    calls = []
    cur = MagicMock()
    cur.fetchone.return_value = (None, "BUY")
    cur.rowcount = 1
    cur.execute.side_effect = lambda sql, params=None: calls.append((sql, params))
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.commit.side_effect = lambda: calls.append(("COMMIT", None))
    return conn, calls


_GUARD = " AND ABS(COALESCE(filled_qty, 0) - %s) < 0.0001"


@pytest.mark.parametrize("writer", ["mark", "update"])
@pytest.mark.parametrize("complete", [True, False])
def test_the_writer_hands_back_the_stamp_it_would_write(writer, complete):
    def write(conn, **kw):
        with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
            if writer == "mark":
                return db.mark_submitted_order_fill(44, 100.0, 2.0, "filled", filled_at="T",
                                                    fill_time_complete=complete, **kw)
            return db.update_order_fill(44, 100.0, 2.0, "filled", filled_at="T",
                                        fill_time_complete=complete, **kw)
    inline, inline_calls = _conn()
    write(inline)
    out = {}
    deferred, deferred_calls = _conn()
    write(deferred, stamp_out=out)
    inline_stamp = [c for c in inline_calls if "fill_time_complete" in c[0]]
    assert inline_stamp == [("UPDATE orders SET fill_time_complete = %s WHERE id = %s",
                             (complete, 44))]                     # 1127's statement, unguarded
    # the deferring write is the inline one up to its fill commit, with no stamp
    assert deferred_calls == inline_calls[:len(deferred_calls)]
    assert deferred_calls[-1] == ("COMMIT", None)
    assert not [c for c in deferred_calls if "fill_time_complete" in c[0]
                or "statement_timeout" in c[0]]
    assert out == {"order_id": 44, "complete": complete, "reset": False, "filled_qty": 2.0}
    later, later_calls = _conn()
    with patch("db._get_conn", return_value=later), patch("db._put_conn"):
        db.write_deferred_fill_stamp(**out)
    assert later_calls == [("SET LOCAL statement_timeout = 3000", None),
                           ("UPDATE orders SET fill_time_complete = %s WHERE id = %s" + _GUARD,
                            (complete, 44, 2.0)),
                           ("COMMIT", None)]


def test_nothing_to_stamp_hands_back_nothing():
    out = {}
    conn, calls = _conn()
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.mark_submitted_order_fill(44, 100.0, 2.0, "filled", fill_time_complete=None,
                                     stamp_out=out)
    assert out == {}
    conn, calls = _conn()
    conn.cursor.return_value.__enter__.return_value.rowcount = 0     # updated nothing
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.mark_submitted_order_fill(44, 100.0, 2.0, "filled", fill_time_complete=True,
                                     stamp_out=out)
    assert out == {}


def test_a_reconcile_style_write_hands_back_its_reset_guarded():
    out = {}
    conn, _ = _conn()
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        assert db.update_order_fill(44, 100.0, 2.0, "filled", expect_filled_qty=1.0,
                                    stamp_out=out) is True
    assert out == {"order_id": 44, "complete": None, "reset": True, "filled_qty": 2.0}
    later, calls = _conn()
    with patch("db._get_conn", return_value=later), patch("db._put_conn"):
        db.write_deferred_fill_stamp(**out)
    assert calls[1] == ("UPDATE orders SET fill_time_complete = NULL "
                        "WHERE id = %s AND fill_time_complete IS NOT NULL" + _GUARD, (44, 2.0))


def test_the_deferred_stamp_makes_one_connect_attempt_and_never_raises(caplog):
    put = []
    with patch("db._get_conn", side_effect=RuntimeError("pool down")) as get, \
         patch("db._connect_with_retry") as retry, patch("time.sleep") as sleep, \
         patch("db._put_conn", side_effect=put.append):
        db.write_deferred_fill_stamp(44, True, 2.0)
    assert get.call_count == 1 and not retry.called and not sleep.called and put == []
    assert any("fill_time_complete stamp for order row 44 failed" in r.getMessage()
               for r in caplog.records)
    conn, _ = _conn()
    with patch("db._get_conn", return_value=conn), patch("db._put_conn", side_effect=put.append):
        db.write_deferred_fill_stamp(44, True, 2.0)
    assert put == [conn]


@pytest.mark.parametrize("rowcount", [1, 0])
@pytest.mark.parametrize("guarded", [False, True])
def test_the_stamp_returns_its_rowcount_with_the_statement_unchanged(rowcount, guarded):
    conn, calls = _conn()
    conn.cursor.return_value.__enter__.return_value.rowcount = rowcount
    kw = {"if_filled_qty": 2.0} if guarded else {}
    assert db._stamp_order_fill_complete(conn, 44, True, "T", reset=False, **kw) == rowcount
    assert calls == [("SET LOCAL statement_timeout = 3000", None),
                     ("UPDATE orders SET fill_time_complete = %s WHERE id = %s"
                      + (_GUARD if guarded else ""), (True, 44) + ((2.0,) if guarded else ())),
                     ("COMMIT", None)]


def test_the_stamp_returns_none_when_it_writes_nothing_or_fails():
    conn, calls = _conn()
    assert db._stamp_order_fill_complete(conn, 44, None, "T", reset=False) is None
    assert calls == []
    conn, calls = _conn()
    conn.commit.side_effect = RuntimeError("lost")
    assert db._stamp_order_fill_complete(conn, 44, True, "T", reset=False) is None


@pytest.mark.parametrize("complete", [True, False])
def test_a_guarded_skip_is_logged_at_info(complete, caplog):
    caplog.set_level(logging.INFO)
    msg = "deferred fill stamp skipped: filled_qty moved (order row 44)"
    for rowcount, logged in ((1, False), (0, True)):
        caplog.clear()
        conn, _ = _conn()
        conn.cursor.return_value.__enter__.return_value.rowcount = rowcount
        with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
            db.write_deferred_fill_stamp(44, complete, 2.0)
        hits = [r for r in caplog.records if r.getMessage() == msg]
        assert [r.levelno for r in hits] == ([logging.INFO] if logged else [])


def test_a_reset_that_finds_no_stamp_is_not_logged_as_a_skip(caplog):
    caplog.set_level(logging.INFO)
    conn, _ = _conn()
    conn.cursor.return_value.__enter__.return_value.rowcount = 0
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.write_deferred_fill_stamp(44, None, 2.0, reset=True)
    assert not [r for r in caplog.records if "skipped" in r.getMessage()]


@pytest.mark.parametrize("rowcount", [1, 0])
def test_the_inline_stamp_ignores_its_rowcount(rowcount):
    """The off-mode writer: the stamp's rowcount changes neither its return
    nor what it executes."""
    conn, calls = _conn()
    cur = conn.cursor.return_value.__enter__.return_value
    real_execute = cur.execute.side_effect

    def execute(sql, params=None):
        real_execute(sql, params)
        cur.rowcount = rowcount if sql.startswith("UPDATE orders SET fill_time_complete") else 1
    cur.execute.side_effect = execute
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        n = db.mark_submitted_order_fill(44, 100.0, 2.0, "filled", filled_at="T",
                                         fill_time_complete=True)
    ref, ref_calls = _conn()
    with patch("db._get_conn", return_value=ref), patch("db._put_conn"):
        n_ref = db.mark_submitted_order_fill(44, 100.0, 2.0, "filled", filled_at="T",
                                             fill_time_complete=True)
    assert n == n_ref and calls == ref_calls


# ------------------------------------------------------------ B1: a reconcile write in between

_H = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_order_row_before_fill_wait.py")
_spec = importlib.util.spec_from_file_location("_order_row_harness_b1", _H)
_fw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fw)


def _open_partial(after_stop, reconcile_during_stop):
    """An OPEN for 3 shares, 2 filled within the wait, through the FakeOrders
    table (its SQL guards, the deferred stamp's filled_qty guard included).
    reconcile_during_stop: while the stop is being placed, reconcile books
    the remainder (update_order_fill with expect_filled_qty=2, no stamp:
    the reset). Returns the order row."""
    fake = _fw.FakeOrders()
    place, _ = _fw._broker({"fill_price": 100.0, "filled_qty": 2.0, "status": "Filled",
                            "fill_time_complete": True})
    quote = {"price": 100.0, "is_stale": False, "age_minutes": 1.0, "market_open": True}

    def stop_place(*a, **k):
        if reconcile_during_stop:
            assert fake.update_order_fill(1, 100.0, 3.0, "filled", expect_filled_qty=2.0) is True
        return {"order_id": 9, "stop_price": 90.0}
    with ExitStack() as st:
        for p in fake.patches():
            st.enter_context(p)
        for p in (patch.object(config, "FILL_STAMP_AFTER_STOP", after_stop),
                  patch("ibkr.get_ib"), patch("ibkr.get_client"), patch("risk_manager.RiskManager"),
                  patch("ibkr.place_market_order", side_effect=place),
                  patch("ibkr.get_latest_price", return_value=100.0),
                  patch("market_data.get_priced_quote", return_value=quote),
                  patch("market_data.is_market_hours", return_value=True),
                  patch("market_data.check_gap_confirmation", return_value={"status": "no_gap"}),
                  patch("config.USE_BRACKET_ORDERS", False), patch("time.sleep"),
                  patch("db.set_stop_broker_order_id"), patch("alerts._send"),
                  patch("alerts.send_trade_alert"),
                  patch("execution._capture_original_thesis_if_new"),
                  patch("tasks.manage_stop_place", side_effect=stop_place)):
            m = st.enter_context(p)
            if getattr(p, "attribute", None) == "RiskManager":
                m.return_value.is_halted.return_value = False
        execution.execute_approved(_fw._open_approval())
    return fake, fake.rows[1]


@pytest.mark.parametrize("after_stop", [True, False], ids=["stamp_after_stop", "switch_off"])
def test_a_reconcile_write_between_the_fill_and_the_flush_leaves_null(after_stop):
    """Off: the stamp (True) commits with the fill and reconcile's reset
    clears it. On: reconcile's reset finds no stamp, and the deferred stamp,
    guarded on the 2 shares, no longer matches the row's 3: NULL either way."""
    fake, row = _open_partial(after_stop, reconcile_during_stop=True)
    assert row["filled_qty"] == 3.0 and row["status"] == "filled"
    assert row["fill_time_complete"] is None
    assert fake.stamps == []


@pytest.mark.parametrize("after_stop", [True, False], ids=["stamp_after_stop", "switch_off"])
def test_without_a_reconcile_write_the_part_fill_keeps_its_stamp(after_stop):
    fake, row = _open_partial(after_stop, reconcile_during_stop=False)
    assert row["filled_qty"] == 2.0 and row["status"] == "partial"
    assert row["fill_time_complete"] is True
    assert fake.stamps == ([(1, True)] if after_stop else [])


def test_reconcile_and_the_risk_manager_are_unchanged():
    """execute_approved and execute_manual (row 2, tests/test_fill_stamp_manual.py)
    defer; reconcile, the backstop sale and the profit-target sale pass no stamp_out."""
    import risk_manager
    import tasks
    assert "stamp_out" not in inspect.getsource(tasks)
    assert "stamp_out" not in inspect.getsource(risk_manager)
