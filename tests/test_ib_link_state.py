"""Shared IBKR link codes (ibkr._record_ib_link / ib_link_state; audits
2026-12-07 11:23 #3 and 13:23 #5). Record only. No broker, no real Redis."""
import json
from unittest.mock import patch

import ibkr


class _FakeRedis:
    def __init__(self):
        self.h, self.ttl = {}, {}

    def hset(self, k, f, v):
        self.h.setdefault(k, {})[f.encode()] = v.encode()

    def expire(self, k, s):
        self.ttl[k] = s

    def hgetall(self, k):
        return dict(self.h.get(k, {}))

    def pipeline(self, transaction=True):
        return _FakePipe(self)


class _FakePipe:
    """Queues hset/expire and applies them on execute (one round trip)."""
    def __init__(self, r):
        self.r, self.ops = r, []
        r.executes = getattr(r, "executes", 0)

    def hset(self, *a):
        self.ops.append(("hset", a))

    def expire(self, *a):
        self.ops.append(("expire", a))

    def execute(self):
        self.r.executes += 1
        for name, a in self.ops:
            getattr(self.r, name)(*a)


def _rec(r, code, pid, t):
    with patch("ibkr._ib_link_redis", return_value=r), patch("os.getpid", return_value=pid), \
         patch("time.time", return_value=t):
        ibkr._on_ib_error(-1, code, "msg", None)


def test_each_process_keeps_its_own_latest_code():
    r = _FakeRedis()
    _rec(r, 1100, 11, 1000.0)
    _rec(r, 1102, 22, 990.0)      # a late reader's older "restored" doesn't overwrite pid 11
    with patch("ibkr._ib_link_redis", return_value=r), patch("time.time", return_value=1030.0):
        s = ibkr.ib_link_state()
    assert {k: s["processes"]["11"][k] for k in ("code", "read_at", "age_s")} == {
        "code": 1100, "read_at": 1000.0, "age_s": 30.0}
    assert s["bad_fields"] == 0
    assert s["processes"]["22"]["code"] == 1102
    assert s["latest"]["code"] == 1100
    assert r.ttl[ibkr.IB_LINK_KEY] == ibkr._IB_LINK_TTL_S


def test_restored_in_the_same_process_replaces_lost():
    r = _FakeRedis()
    _rec(r, 1100, 11, 1000.0)
    _rec(r, 1102, 11, 1001.0)
    with patch("ibkr._ib_link_redis", return_value=r):
        assert ibkr.ib_link_state()["processes"]["11"]["code"] == 1102


def test_other_codes_are_not_recorded_but_1101_still_stamps_as_before():
    r = _FakeRedis()
    with patch("ibkr._ib_link_redis", return_value=r):
        ibkr._on_ib_error(5, 162, "no historical data", None)
        ibkr._on_ib_error(-1, 2104, "farm ok", None)
    assert ibkr.IB_LINK_KEY not in r.h
    _rec(r, 1101, 11, 5000.0)
    assert ibkr._last_connectivity_error_at == 5000.0


def test_redis_down_never_raises_and_reads_none():
    with patch("ibkr._ib_link_redis", side_effect=RuntimeError("redis")):
        ibkr._on_ib_error(-1, 1100, "lost", None)
        assert ibkr.ib_link_state() is None
    with patch("ibkr._ib_link_redis", return_value=_FakeRedis()):
        assert ibkr.ib_link_state() is None
        ibkr._on_ib_error()
        ibkr._on_ib_error(-1, "x")


def test_the_callback_client_has_short_timeouts():
    ibkr._ib_link_client = None
    try:
        c = ibkr._ib_link_redis()
        kw = c.connection_pool.connection_kwargs
        assert kw["socket_timeout"] == kw["socket_connect_timeout"] == ibkr._IB_LINK_REDIS_TIMEOUT_S <= 0.5
    finally:
        ibkr._ib_link_client = None


def test_one_round_trip_per_code():
    """Audit 2026-12-07 15:23 #5: hset and expire in one pipeline."""
    r = _FakeRedis()
    _rec(r, 1100, 11, 1000.0)
    assert r.executes == 1 and r.ttl[ibkr.IB_LINK_KEY] == ibkr._IB_LINK_TTL_S


def test_a_malformed_field_is_skipped_not_fatal():
    r = _FakeRedis()
    _rec(r, 1100, 11, 1000.0)
    r.h[ibkr.IB_LINK_KEY][b"22"] = b"{not json"
    r.h[ibkr.IB_LINK_KEY][b"33"] = json.dumps({"code": 1102}).encode()   # no read_at
    with patch("ibkr._ib_link_redis", return_value=r), patch("time.time", return_value=1010.0):
        s = ibkr.ib_link_state()
    assert list(s["processes"]) == ["11"] and s["bad_fields"] == 2
    assert s["latest"]["code"] == 1100


def test_alive_marks_dead_pids():
    import os
    r = _FakeRedis()
    _rec(r, 1100, os.getpid(), 1000.0)
    _rec(r, 1102, 2 ** 22 + 12345, 1001.0)    # above Linux pid_max: not running
    with patch("ibkr._ib_link_redis", return_value=r), patch("time.time", return_value=1005.0):
        s = ibkr.ib_link_state()
    assert s["processes"][str(os.getpid())]["alive"] is True
    assert s["processes"][str(2 ** 22 + 12345)]["alive"] is False
