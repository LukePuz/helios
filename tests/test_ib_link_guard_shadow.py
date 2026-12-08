"""Shadow IB link guard (ibkr.ib_link_guard_shadow; audit 2026-12-07 11:23
#3, step 2). Record only. No broker, no real Redis, no DB."""
from unittest.mock import MagicMock, patch

import pytest

import ibkr


def _state(procs):
    return {"processes": procs, "latest": None, "bad_fields": 0}


def test_no_record_passes():
    with patch("ibkr.ib_link_state", return_value=None):
        r = ibkr.ib_link_guard_shadow()
    assert r["would_defer"] is False and r["read"] == "none"


def test_a_recent_lost_code_would_hold():
    with patch("ibkr.ib_link_state", return_value=_state({
            "11": {"code": 1100, "age_s": 30.0, "alive": True},
            "22": {"code": 1102, "age_s": 300.0, "alive": True}})):
        r = ibkr.ib_link_guard_shadow()
    assert r["would_defer"] is True and r["latest_code"] == 1100 and r["down_pids"] == ["11"]


def test_a_later_restore_anywhere_clears_it():
    with patch("ibkr.ib_link_state", return_value=_state({
            "11": {"code": 1100, "age_s": 30.0, "alive": True},
            "22": {"code": 1102, "age_s": 5.0, "alive": True}})):
        r = ibkr.ib_link_guard_shadow()
    assert r["would_defer"] is False and r["latest_code"] == 1102 and r["down_pids"] == ["11"]


def test_old_codes_and_dead_pids_are_ignored():
    with patch("ibkr.ib_link_state", return_value=_state({
            "11": {"code": 2110, "age_s": 121.0, "alive": True},
            "33": {"code": 1100, "age_s": 3.0, "alive": False}})):
        r = ibkr.ib_link_guard_shadow()
    assert r["would_defer"] is False and r["latest_code"] == 2110 and r["down_pids"] == []


def test_a_read_error_never_raises():
    with patch("ibkr.ib_link_state", side_effect=RuntimeError("x")):
        r = ibkr.ib_link_guard_shadow()
    assert r["would_defer"] is False and r["read"] == "error RuntimeError"


@pytest.mark.switches(IB_LINK_GUARD_SHADOW_ENABLED=False)
def test_off_reads_nothing():
    with patch("ibkr.ib_link_state") as st:
        assert ibkr._ib_link_guard_pre() is None
    st.assert_not_called()


@pytest.mark.switches(IB_LINK_GUARD_SHADOW_ENABLED=True)
def test_on_reads_before_and_records_after_the_order():
    seen = []
    with patch("ibkr.ib_link_state", return_value=None):
        rec = ibkr._ib_link_guard_pre()
    assert rec["read"] == "none"
    with patch("db.log_activity_direct", side_effect=lambda *a, **k: seen.append(a)):
        ibkr._record_ib_link_guard("stop", "NVDA", "SELL", rec, 42)
        _wait_written()
    assert seen and seen[0][0] == "ib_link_guard_shadow" and seen[0][1] == "NVDA"
    assert seen[0][4]["order_id"] == 42 and seen[0][4]["kind"] == "stop"


def test_record_with_none_does_nothing():
    with patch("threading.Thread") as th:
        ibkr._record_ib_link_guard("stop", "NVDA", "SELL", None, 1)
    th.assert_not_called()


@pytest.mark.switches(IB_LINK_GUARD_SHADOW_ENABLED=True)
def test_place_stop_order_reads_before_place_and_records_after():
    order = []
    ib = MagicMock()
    ib.placeOrder.side_effect = lambda c, o: order.append("place") or MagicMock(order=MagicMock(orderId=7))
    with patch("ibkr.get_ib", return_value=ib), patch("ibkr._refuse_sell_on_short"), \
         patch("ibkr._stock", return_value="C"), patch("ibkr._await_order_accepted"), \
         patch("ibkr.round_sell_stop_up_to_tick", side_effect=lambda p, m: p), \
         patch("ibkr.ib_link_guard_shadow", side_effect=lambda: order.append("read") or {"would_defer": False}), \
         patch("ibkr._record_ib_link_guard", side_effect=lambda *a: order.append(("rec", a[0], a[4]))):
        out = ibkr.place_stop_order("NVDA", 1, 100.0)
    assert order == ["read", "place", ("rec", "stop", 7)] and out["order_id"] == 7


def test_own_process_code_and_read_time_are_recorded():
    import os
    with patch("ibkr.ib_link_state", return_value=_state({
            str(os.getpid()): {"code": 1102, "age_s": 2.0, "alive": True},
            "11": {"code": 1100, "age_s": 50.0, "alive": True}})), \
         patch("time.time", return_value=5000.0):
        r = ibkr.ib_link_guard_shadow()
    assert r["own_pid"] == os.getpid() and r["own_code"] == 1102 and r["own_age_s"] == 2.0
    assert r["read_at"] == 5000.0 and r["would_defer"] is False


@pytest.mark.parametrize("procs,defer", [
    ({"11": {"code": 2110, "age_s": 10.0, "alive": True}}, True),     # 2110 in the window
    ({"11": {"code": 1100, "age_s": 120.0, "alive": True}}, True),    # boundary inclusive
    ({"11": {"code": 1100, "age_s": 10.0, "alive": None}}, True),     # unknown liveness counts
])
def test_window_edges(procs, defer):
    with patch("ibkr.ib_link_state", return_value=_state(procs)):
        assert ibkr.ib_link_guard_shadow()["would_defer"] is defer


@pytest.mark.switches(IB_LINK_GUARD_SHADOW_ENABLED=True)
def test_place_market_order_reads_before_place_and_records_after():
    order = []
    ib = MagicMock()
    trade = MagicMock()
    trade.order.orderId = 9
    ib.placeOrder.side_effect = lambda c, o: order.append("place") or trade
    with patch("ibkr.get_ib", return_value=ib), \
         patch("ibkr.ib_link_guard_shadow", side_effect=lambda: order.append("read") or {"would_defer": False}), \
         patch("ibkr._record_ib_link_guard", side_effect=lambda *a: order.append(("rec", a[0], a[4]))):
        try:
            ibkr.place_market_order("NVDA", "BUY", 1, fill_timeout=0)
        except Exception:
            pass   # the rest of the placer needs a real broker; only the order of calls matters
    assert order[:3] == ["read", "place", ("rec", "market", 9)]


@pytest.fixture(autouse=True)
def _fresh_writer(monkeypatch):
    monkeypatch.setattr(ibkr, "_ib_link_guard_queue", None)
    monkeypatch.setattr(ibkr, "_ib_link_guard_writer", None)
    yield


def _wait_written(timeout=3.0):
    import time
    q = ibkr._ib_link_guard_queue
    deadline = time.monotonic() + timeout
    while q.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.005)
    assert q.unfinished_tasks == 0, "writer did not finish"


def test_a_burst_of_rows_is_written_one_session_at_a_time():
    """Audit 2026-12-07 21:23 #3: one writer thread, not one thread (and DB
    session) per order."""
    import threading
    import time
    active, peak, seen = [0], [0], []
    lock = threading.Lock()

    def write(*a, **k):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.01)
        seen.append(a[4]["order_id"])
        with lock:
            active[0] -= 1
    with patch("db.log_activity_direct", side_effect=write):
        writers = set()
        for i in range(20):
            ibkr._record_ib_link_guard("stop", "NVDA", "SELL", {"would_defer": False}, i)
            writers.add(ibkr._ib_link_guard_writer)
        _wait_written()
    assert len(writers) == 1
    assert seen == list(range(20)) and peak[0] == 1


def test_a_full_queue_drops_the_row_and_never_raises(monkeypatch):
    import queue
    monkeypatch.setattr(ibkr, "_IB_LINK_GUARD_QUEUE_MAX", 1)
    gate = __import__("threading").Event()
    with patch("db.log_activity_direct", side_effect=lambda *a, **k: gate.wait(2)):
        assert ibkr._ib_link_guard_enqueue("NVDA", {"order_id": 1}) is True
        deadline = __import__("time").time() + 2
        while ibkr._ib_link_guard_queue.qsize() and __import__("time").time() < deadline:
            __import__("time").sleep(0.005)   # writer has taken row 1 and is blocked on the gate
        assert ibkr._ib_link_guard_enqueue("NVDA", {"order_id": 2}) is True
        assert ibkr._ib_link_guard_enqueue("NVDA", {"order_id": 3}) is False
        gate.set()
        _wait_written()
    assert isinstance(ibkr._ib_link_guard_queue, queue.Queue)


def test_a_failed_write_is_logged_and_the_writer_keeps_going():
    seen = []

    def write(*a, **k):
        if a[4]["order_id"] == 1:
            raise RuntimeError("db")
        seen.append(a[4]["order_id"])
    with patch("db.log_activity_direct", side_effect=write):
        for i in (1, 2):
            ibkr._record_ib_link_guard("stop", "NVDA", "SELL", {"would_defer": True}, i)
        _wait_written()
    assert seen == [2] and ibkr._ib_link_guard_writer[1].is_alive()


def test_a_dead_writer_is_restarted():
    import os
    import queue
    dead = (os.getpid(), MagicMock(is_alive=MagicMock(return_value=False)))
    ibkr._ib_link_guard_queue = queue.Queue()
    ibkr._ib_link_guard_writer = dead
    seen = []
    with patch("db.log_activity_direct", side_effect=lambda *a, **k: seen.append(a[4]["order_id"])):
        ibkr._record_ib_link_guard("stop", "NVDA", "SELL", {"would_defer": False}, 9)
        _wait_written()
    assert seen == [9] and ibkr._ib_link_guard_writer is not dead


def test_a_forked_child_gets_a_fresh_queue_and_writer(monkeypatch):
    """Review of the first writer version: a child reusing the parent's queue
    could miss its first wakeup."""
    import os
    with patch("db.log_activity_direct"):
        ibkr._record_ib_link_guard("stop", "NVDA", "SELL", {"would_defer": False}, 1)
        _wait_written()
    parent_q, parent_w = ibkr._ib_link_guard_queue, ibkr._ib_link_guard_writer
    seen = []
    monkeypatch.setattr(os, "getpid", lambda: parent_w[0] + 1)
    with patch("db.log_activity_direct", side_effect=lambda *a, **k: seen.append(a[4]["order_id"])):
        ibkr._record_ib_link_guard("stop", "NVDA", "SELL", {"would_defer": False}, 2)
        _wait_written()
    assert seen == [2]
    assert ibkr._ib_link_guard_queue is not parent_q and ibkr._ib_link_guard_writer[0] == parent_w[0] + 1


def test_a_non_mapping_rec_never_raises_after_the_order():
    ibkr._record_ib_link_guard("stop", "NVDA", "SELL", ["not", "a", "dict"], 1)


def test_drain_waits_for_queued_rows_and_never_raises():
    import threading
    gate, seen = threading.Event(), []

    def write(*a, **k):
        gate.wait(2)
        seen.append(a[4]["order_id"])
    ibkr.drain_ib_link_guard_queue()   # nothing started: returns at once
    with patch("db.log_activity_direct", side_effect=write):
        ibkr._record_ib_link_guard("stop", "NVDA", "SELL", {"would_defer": False}, 5)
        threading.Timer(0.05, gate.set).start()
        ibkr.drain_ib_link_guard_queue(timeout_s=2)
    assert seen == [5]


def test_the_child_exit_hook_drains_the_guard_queue():
    import tasks
    with patch("ibkr.drain_ib_link_guard_queue") as d, patch("ibkr.drain_commission_queue"), \
         patch("db.drain_activity_queue_now"):
        tasks._drain_on_child_exit()
    d.assert_called_once()
