"""tasks.publish_bounded: a record-only task publish with a bounded broker
wait (fresh write connection, connect and socket timeouts, one attempt),
released after every call, returning "ok" / "error:<class>" and never
raising. The refused and silent cases use a refused local port and a local
listener that never answers; nothing points at the production broker."""
import os
import socket
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

import kombu.messaging
from celery import Celery

import tasks

# Taken at import, before conftest's autouse guards replace them per test.
_REAL_PUBLISH = kombu.messaging.Producer.publish
_REAL_SEND_TASK = Celery.send_task

ARGS = ["NVDA", 7, "2026-11-25T14:42:58+00:00", 100.0, 104.0, 16.2, "1min"]


def test_success_publishes_once_on_the_fresh_connection_and_releases_it():
    conn = MagicMock()
    with patch.object(tasks.app, "connection_for_write", return_value=conn) as cfw, \
         patch.object(tasks.stale_sizing_yahoo_shadow, "apply_async") as aa:
        assert tasks.publish_bounded(tasks.stale_sizing_yahoo_shadow, ARGS, timeout_s=0.5) == "ok"
    assert cfw.call_args.kwargs == {"connect_timeout": 0.5, "transport_options": {
        "socket_connect_timeout": 0.5, "socket_timeout": 0.5}}
    assert aa.call_args.kwargs == {"args": ARGS, "queue": "ops", "expires": 600, "connection": conn,
                                   "retry": True, "retry_policy": {"max_retries": 0}}
    conn.release.assert_called_once()


def test_a_failing_publish_is_a_status_and_the_connection_is_still_released():
    conn = MagicMock()
    with patch.object(tasks.app, "connection_for_write", return_value=conn), \
         patch.object(tasks.stale_sizing_yahoo_shadow, "apply_async", side_effect=ConnectionError("x")):
        assert tasks.publish_bounded(tasks.stale_sizing_yahoo_shadow, ARGS) == "error:ConnectionError"
    conn.release.assert_called_once()


def test_nothing_raises_even_when_the_connection_or_its_release_does():
    with patch.object(tasks.app, "connection_for_write", side_effect=RuntimeError("cfg")):
        assert tasks.publish_bounded(tasks.stale_sizing_yahoo_shadow, ARGS) == "error:RuntimeError"
    conn = MagicMock()
    conn.release.side_effect = OSError("close")
    with patch.object(tasks.app, "connection_for_write", return_value=conn), \
         patch.object(tasks.stale_sizing_yahoo_shadow, "apply_async"):
        assert tasks.publish_bounded(tasks.stale_sizing_yahoo_shadow, ARGS) == "ok"


def test_the_timeout_comes_from_config(monkeypatch):
    import config
    monkeypatch.setattr(config, "BROKER_PUBLISH_TIMEOUT_S", 0.2)
    with patch.object(tasks.app, "connection_for_write", return_value=MagicMock()) as cfw, \
         patch.object(tasks.stale_sizing_yahoo_shadow, "apply_async"):
        tasks.publish_bounded(tasks.stale_sizing_yahoo_shadow, ARGS)
    assert cfw.call_args.kwargs["connect_timeout"] == 0.2


# --- a real kombu/redis-py connection: refused and silent brokers ----------------------------

REAL_TASK = tasks.brief_price_yahoo_shadow
BRIEF_ARGS = ["NVDA", 100.0, "2026-11-25T14:42:58+00:00", None]


@pytest.fixture
def real_send(monkeypatch):
    """The real send_task and kombu publish for these tests only (conftest
    blocks both), with the app's own broker the refused test port; each
    test passes its own local url (port 1, or a local listener). The task
    is one conftest does not stub."""
    if not os.environ.get("REDIS_URL", "").startswith("redis://127.0.0.1:1/"):
        pytest.skip("needs REDIS_URL=redis://127.0.0.1:1/0 (the test command's)")
    monkeypatch.setattr(tasks.app, "send_task", _REAL_SEND_TASK.__get__(tasks.app))
    monkeypatch.setattr(kombu.messaging.Producer, "publish", _REAL_PUBLISH)


def test_a_refused_broker_fails_fast(real_send):
    t0 = time.monotonic()
    st = tasks.publish_bounded(REAL_TASK, BRIEF_ARGS, timeout_s=0.5,
                               url="redis://127.0.0.1:1/0")
    # under 1 s: a kombu change that drops the one-attempt policy takes about 2 s
    assert st == "error:OperationalError" and time.monotonic() - t0 < 1.0, st


def test_a_silent_broker_is_bounded(real_send):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port, held, stop = srv.getsockname()[1], [], threading.Event()

    def accept():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                held.append(srv.accept()[0])   # accepted, never answered
            except OSError:
                pass
    th = threading.Thread(target=accept, daemon=True)
    th.start()
    try:
        t0 = time.monotonic()
        st = tasks.publish_bounded(REAL_TASK, BRIEF_ARGS, timeout_s=0.5,
                                   url=f"redis://127.0.0.1:{port}/0")
        took = time.monotonic() - t0
    finally:
        stop.set()
        th.join(2)
        for c in held:
            c.close()
        srv.close()
    assert st == "error:OperationalError" and took < 3.0, (st, took)
    assert held, (st, took)   # it did connect, so the bound is the socket timeout


def test_failed_publishes_leak_no_file_descriptors(real_send):
    """The redis transport's epoll poller is closed after a failed publish:
    without it, each refused call kept one fd until a cyclic GC."""
    import gc

    def fds():
        return len(os.listdir("/proc/self/fd"))
    tasks.publish_bounded(REAL_TASK, BRIEF_ARGS, timeout_s=0.5, url="redis://127.0.0.1:1/0")  # warm
    gc.collect()
    gc.disable()
    try:
        before = fds()
        for _ in range(50):
            assert tasks.publish_bounded(REAL_TASK, BRIEF_ARGS, timeout_s=0.5,
                                         url="redis://127.0.0.1:1/0") == "error:OperationalError"
        after = fds()
    finally:
        gc.enable()
    assert after - before <= 2, (before, after)
