"""The stop and fill writers retry a fast transient connect error (DNS,
refused, reset) on the connect step only, with the log_* writers' backoff;
a connect timeout is not retried there (they run under a ticker or
reconcile lock), and a statement is never retried. After the retries the
result is the one a bare _get_conn gave: the same raise, False or None."""
from unittest.mock import MagicMock, patch

import psycopg2
import pytest

import db

DNS = 'could not translate host name "db" to address: Temporary failure in name resolution'
TIMEOUT = 'connection to server at "db" (10.0.0.1), port 6543 failed: timeout expired'

# (writer, args, result when the connect raises: "raise" or a value,
#  result when a statement raises with strict off)
WRITERS = [
    ("upsert_position_stop", ("NVDA", 100.0, 90.0, "atr", "Compounder", 3), "raise", False),
    ("update_trailing_stop", ("NVDA", 95.0, 110.0), "raise", None),
    ("set_trail_params", ("NVDA", 1.0, None), "raise", None),
    ("delete_position_stop", ("NVDA",), "raise", None),
    ("set_stop_broker_order_id", ("NVDA", 123), "raise", None),
    ("mark_profit_target_taken", ("NVDA", 100.0), "raise", None),
    ("mark_order_cancelled", (7, 0.0), "raise", False),
    ("update_order_fill", (7, 100.0, 1.0, "filled"), False, False),
    ("mark_submitted_order_fill", (7, 100.0, 1.0, "filled"), None, None),
]
STRICT = ["update_trailing_stop", "set_trail_params", "set_stop_broker_order_id",
          "mark_profit_target_taken"]
IDS = [w[0] for w in WRITERS]


def _conn(execute_error=None):
    conn = MagicMock()
    cur = MagicMock()
    cur.rowcount = 1
    cur.fetchone.return_value = None
    if execute_error is not None:
        cur.execute.side_effect = execute_error
    conn.cursor.return_value.__enter__.return_value = cur
    return conn, cur


def _run(name, args, get_side_effect, **kw):
    """(result or the exception raised, the _get_conn mock)."""
    with patch("db._get_conn", side_effect=get_side_effect) as get, patch("db._put_conn"):
        try:
            return getattr(db, name)(*args, **kw), get
        except Exception as e:
            return e, get


def _statements(cur):
    return [c.args[0] for c in cur.execute.call_args_list]


@pytest.mark.parametrize("name, args, on_connect_fail, on_stmt_fail", WRITERS, ids=IDS)
def test_a_transient_then_ok_connect_runs_the_statements_once(name, args, on_connect_fail,
                                                              on_stmt_fail):
    clean_conn, clean_cur = _conn()
    clean, _ = _run(name, args, [clean_conn])
    conn, cur = _conn()
    err = psycopg2.OperationalError(DNS)
    got, get = _run(name, args, [err, conn])
    assert get.call_count == 2
    assert got == clean
    assert _statements(cur) == _statements(clean_cur) and _statements(cur)
    assert conn.commit.call_count == clean_conn.commit.call_count == 1


@pytest.mark.parametrize("name, args, on_connect_fail, on_stmt_fail", WRITERS, ids=IDS)
def test_a_transient_error_every_time_ends_as_a_bare_connect_did(name, args, on_connect_fail,
                                                                 on_stmt_fail, monkeypatch):
    errs = [psycopg2.OperationalError(DNS) for _ in range(1 + len(db._CONNECT_RETRY_DELAYS))]
    got, get = _run(name, args, errs)
    assert get.call_count == 1 + len(db._CONNECT_RETRY_DELAYS)
    # Today: a bare _get_conn raising the same error once (no retries left).
    monkeypatch.setattr(db, "_CONNECT_RETRY_DELAYS", ())
    today, today_get = _run(name, args, [errs[-1]])
    assert today_get.call_count == 1
    if on_connect_fail == "raise":
        assert got is errs[-1] and today is errs[-1]
    else:
        assert got == today == on_connect_fail


@pytest.mark.parametrize("name, args, on_connect_fail, on_stmt_fail", WRITERS, ids=IDS)
def test_a_connect_timeout_gets_one_attempt(name, args, on_connect_fail, on_stmt_fail):
    err = psycopg2.OperationalError(TIMEOUT)
    got, get = _run(name, args, [err, _conn()[0]])
    assert get.call_count == 1
    if on_connect_fail == "raise":
        assert got is err
    else:
        assert got == on_connect_fail


@pytest.mark.parametrize("name, args, on_connect_fail, on_stmt_fail", WRITERS, ids=IDS)
def test_a_non_transient_connect_error_gets_one_attempt(name, args, on_connect_fail,
                                                        on_stmt_fail):
    err = psycopg2.pool.PoolError("connection pool exhausted")
    got, get = _run(name, args, [err, _conn()[0]])
    assert get.call_count == 1
    if on_connect_fail == "raise":
        assert got is err
    else:
        assert got == on_connect_fail


@pytest.mark.parametrize("name, args, on_connect_fail, on_stmt_fail", WRITERS, ids=IDS)
def test_a_statement_error_is_never_retried(name, args, on_connect_fail, on_stmt_fail):
    # Worded like a transient connect error, raised by the statement.
    conn, cur = _conn(execute_error=psycopg2.OperationalError("server closed the connection "
                                                              "unexpectedly"))
    got, get = _run(name, args, [conn, _conn()[0]])
    assert get.call_count == 1
    assert cur.execute.call_count == 1
    assert conn.commit.call_count == 0
    assert got == on_stmt_fail


@pytest.mark.parametrize("name", STRICT)
def test_a_strict_statement_error_still_raises_once(name):
    args = dict((w[0], w[1]) for w in WRITERS)[name]
    err = psycopg2.OperationalError("connection reset by peer")
    conn, cur = _conn(execute_error=err)
    got, get = _run(name, args, [conn, _conn()[0]], strict=True)
    assert got is err
    assert get.call_count == 1 and cur.execute.call_count == 1


def test_the_backoff_is_the_log_writers_and_bounded(monkeypatch):
    monkeypatch.setattr(db, "_CONNECT_RETRY_DELAYS", (0.5, 1.5))
    errs = [psycopg2.OperationalError("connection refused") for _ in range(3)]
    with patch("db._time.sleep") as sleep:
        got, get = _run("set_stop_broker_order_id", ("NVDA", 123), errs)
    assert got is errs[-1] and get.call_count == 3
    assert [c.args[0] for c in sleep.call_args_list] == [0.5, 1.5]


def test_a_retried_connect_logs_the_writer(caplog):
    conn, _ = _conn()
    with caplog.at_level("WARNING"):
        _run("upsert_position_stop", WRITERS[0][1], [psycopg2.OperationalError(DNS), conn])
    assert "upsert_position_stop: transient connect error, retrying" in caplog.text


@pytest.mark.parametrize("msg, fast, slow", [
    (DNS, True, True),
    ("connection refused", True, True),
    ("connection reset by peer", True, True),
    ("could not connect to server: Connection refused", True, True),
    (TIMEOUT, False, True),
    ("could not connect to server: Connection timed out", False, True),
    ("syntax error at or near", False, False),
])
def test_the_classifier_with_and_without_timeouts(msg, fast, slow):
    assert db._is_transient_connect_error(Exception(msg), retry_timeouts=False) is fast
    assert db._is_transient_connect_error(Exception(msg)) is slow


def test_the_log_writers_still_retry_a_connect_timeout():
    err = psycopg2.OperationalError(TIMEOUT)
    with patch("db._get_conn", side_effect=[err, err, MagicMock()]) as get, patch("db._put_conn"):
        db.log_trade("NVDA", "BUY", 1, 100.0, "r")
    assert get.call_count == 3 and not db._SPILL_PATH.exists()


def test_connect_with_retry_still_retries_timeouts_by_default():
    err = psycopg2.OperationalError(TIMEOUT)
    conn = MagicMock()
    with patch("db._get_conn", side_effect=[err, conn]) as get:
        assert db._connect_with_retry("claim_and_log_trade") is conn
    assert get.call_count == 2


# ── a slow attempt is never retried on these writers (review SF2) ─────────

class _Clock:
    """db._time.monotonic advancing by `step` seconds per read."""
    def __init__(self, step):
        self.t, self.step = 0.0, step

    def __call__(self):
        self.t += self.step
        return self.t


@pytest.mark.parametrize("name, args, on_connect_fail, on_stmt_fail", WRITERS, ids=IDS)
def test_a_slow_transient_attempt_gets_one_attempt(name, args, on_connect_fail, on_stmt_fail):
    # A name-resolution error that took ~2 s (a resolver timeout): slow, whatever its text.
    err = psycopg2.OperationalError(DNS)
    with patch("db._time.monotonic", _Clock(2.0)):
        got, get = _run(name, args, [err, _conn()[0]])
    assert get.call_count == 1
    if on_connect_fail == "raise":
        assert got is err
    else:
        assert got == on_connect_fail


def test_a_fast_transient_attempt_is_still_retried_under_the_clock():
    conn, _ = _conn()
    with patch("db._time.monotonic", _Clock(0.1)):
        got, get = _run("delete_position_stop", ("NVDA",), [psycopg2.OperationalError(DNS), conn])
    assert got is None and get.call_count == 2 and conn.commit.call_count == 1


def test_the_log_writers_still_retry_a_slow_attempt():
    err = psycopg2.OperationalError(DNS)
    with patch("db._time.monotonic", _Clock(5.0)), \
         patch("db._get_conn", side_effect=[err, MagicMock()]) as get, patch("db._put_conn"):
        db.log_trade("NVDA", "BUY", 1, 100.0, "r")
    assert get.call_count == 2 and not db._SPILL_PATH.exists()


@pytest.mark.parametrize("msg", [
    'connection to server at "db" (10.0.0.1), port 6543 failed: Connection refused; '
    'connection to server at "db" (10.0.0.2), port 6543 failed: timeout expired',
    "Could not connect to PostgreSQL after 3 attempts.",   # _create_pool, pool None
])
def test_a_mixed_timeout_or_pool_creation_error_gets_one_attempt(msg):
    err = (psycopg2.OperationalError if "refused" in msg else RuntimeError)(msg)
    got, get = _run("upsert_position_stop", WRITERS[0][1], [err, _conn()[0]])
    assert got is err and get.call_count == 1


def test_the_fill_retry_logs_under_the_outer_writers_name(caplog):
    conn, _ = _conn()
    with caplog.at_level("WARNING"):
        _run("mark_submitted_order_fill", (7, 100.0, 1.0, "filled"),
             [psycopg2.OperationalError(DNS), conn])
    assert "mark_submitted_order_fill: transient connect error, retrying" in caplog.text


# ── connect_retry=False: one attempt, for the writes before a stop placement ──

OPT_OUT = [w for w in WRITERS if w[0] in ("upsert_position_stop", "mark_profit_target_taken",
                                          "update_order_fill", "mark_submitted_order_fill")]


@pytest.mark.parametrize("name, args, on_connect_fail, on_stmt_fail", OPT_OUT,
                         ids=[w[0] for w in OPT_OUT])
def test_connect_retry_false_gets_one_attempt_and_no_sleep(name, args, on_connect_fail,
                                                           on_stmt_fail, monkeypatch):
    monkeypatch.setattr(db, "_CONNECT_RETRY_DELAYS", (0.5, 1.5))
    err = psycopg2.OperationalError(DNS)
    with patch("db._time.sleep") as sleep:
        got, get = _run(name, args, [err, _conn()[0]], connect_retry=False)
    assert get.call_count == 1 and not sleep.called
    if on_connect_fail == "raise":
        assert got is err
    else:
        assert got == on_connect_fail
    conn, cur = _conn()
    ok, get = _run(name, args, [conn], connect_retry=False)
    assert get.call_count == 1 and conn.commit.call_count == 1 and _statements(cur)


# ── the writes before a stop placement pass connect_retry=False ────────────

import test_order_row_before_fill_wait as _fw   # its fake orders table (no re-collection)

_REAL = {n: getattr(db, n) for n in ("upsert_position_stop", "mark_submitted_order_fill",
                                     "update_order_fill")}


class _RealPrePlacementWriters(_fw.FakeOrders):
    """The fake orders table, except the stop record and fill writes before
    the placement go to the real db writers (each call's connect_retry kept)."""
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.flags = []

    def _real(self, name, *a, **k):
        self.flags.append((name, k.get("connect_retry", True)))
        return _REAL[name](*a, **k)

    def upsert_position_stop(self, *a, **k):
        return self._real("upsert_position_stop", *a, **k)

    def mark_submitted_order_fill(self, *a, **k):
        return self._real("mark_submitted_order_fill", *a, **k)

    def update_order_fill(self, *a, **k):
        return self._real("update_order_fill", *a, **k)


@pytest.mark.parametrize("path", ["approval", "manual"])
@pytest.mark.parametrize("early_fails", [False, True])
def test_a_dns_blip_on_a_fill_never_delays_the_stop_placement(path, early_fails, monkeypatch):
    monkeypatch.setattr(db, "_CONNECT_RETRY_DELAYS", (0.5, 1.5))
    fake = _RealPrePlacementWriters(fail_early_write=early_fails)
    err = psycopg2.OperationalError(DNS)
    with patch("db._get_conn", side_effect=err) as get, patch("db._put_conn"), \
         patch("db._connect_with_retry", wraps=db._connect_with_retry) as retry, \
         patch("db._time.sleep") as sleep:
        stop = (_fw._run_approval_open(fake) if path == "approval"
                else _fw._run_manual_open(fake))
    assert stop.call_count == 1                           # the stop was placed
    names = [n for n, _ in fake.flags]
    assert "upsert_position_stop" in names
    assert ("update_order_fill" if early_fails else "mark_submitted_order_fill") in names
    assert all(flag is False for _, flag in fake.flags), fake.flags
    assert not retry.called and not sleep.called
    assert get.call_count >= len(fake.flags)


def test_adopting_a_position_writes_its_record_with_one_attempt():
    import main
    client = MagicMock()
    client.get_open_position.return_value = MagicMock(avg_entry_price=100.0)
    rm = MagicMock()
    rm.calculate_stop.return_value = (90.0, "ATR")
    place = MagicMock(return_value={"order_id": 7})
    with patch("db.get_position_stop", return_value=None), \
         patch("ibkr.get_latest_price", return_value=200.0), \
         patch("db.upsert_position_stop") as upsert, patch("db.set_stop_broker_order_id"):
        main._adopt_position(client, rm, "AMD", 10.0, place, lambda t: [])
    place.assert_called_once()
    assert upsert.call_args.kwargs["connect_retry"] is False


# The queued profit-target mark before its stop (tasks._reprotect_after_late_sell) is
# pinned with connect_retry=False in test_pt_window, test_trim_remainder_protection and
# test_tasks_dedup.
