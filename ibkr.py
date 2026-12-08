"""
Interactive Brokers connection module via ib_async (the maintained fork of
ib_insync — the original is unmaintained and its asyncio internals break on
Python 3.13+ with "Timeout should be used inside a task").
Replaces Alpaca for order execution, account data, and market data.

Requirements:
  pip install ib_async

TWS must be running with API enabled:
  - Paper trading port: 7497  (IB_PORT=7497)
  - Live trading port:  7496  (IB_PORT=7496)

Set in .env:
  TRADING_ENV=paper          # or "live" — see config.py; derives IB_PORT,
                              # IB_CLIENT_ID and START_VALUE defaults below
  IB_HOST=127.0.0.1
  IB_PORT=7497                # optional override; normally derived from TRADING_ENV
  IB_CLIENT_ID=1               # optional override; normally derived from TRADING_ENV
"""
import copy
import logging
import os
import queue
import threading
from pathlib import Path
from typing import Any

# NOTE: do not re-add nest_asyncio.apply() here — its loop patching is broken
# on Python 3.13+ and makes every connect fail with "Timeout should be used
# inside a task". ib_async manages its own per-thread event loops.
import ib_async as ibi
from dotenv import load_dotenv

load_dotenv(dotenv_path=Path(__file__).parent / ".env")

log = logging.getLogger(__name__)


class _DropPortfolioUpdates(logging.Filter):
    """ib_async logs every account portfolio update at INFO (3,797 lines in
    the llm worker log on 10-30), which buries real warnings. Order status,
    executions and errors from the same logger are kept."""
    def filter(self, record: logging.LogRecord) -> bool:
        return not str(record.msg).startswith("updatePortfolio:")


logging.getLogger("ib_async.wrapper").addFilter(_DropPortfolioUpdates())


class _HmdsNoDataAsWarning(logging.Filter):
    """ib_async's Wrapper.error logs IBKR error 162 "HMDS query returned no
    data" at ERROR (162 is not in its warning codes). It is the expected
    answer to an intraday-bar request in the first minutes after the open,
    which get_historical_bars returns as no bars and get_latest_price then
    falls back from. This only lowers that record to WARNING: the request,
    its result and every caller's fallback are unchanged, and every other
    code, and any other 162 message (a pacing violation, for one), stays at
    ERROR."""
    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.ERROR:
            msg = record.getMessage()
            if msg.startswith("Error 162,") and "HMDS query returned no data" in msg:
                record.levelno, record.levelname = logging.WARNING, "WARNING"
        return True


logging.getLogger("ib_async.wrapper").addFilter(_HmdsNoDataAsWarning())

# Sourced from config.py (not read directly from the environment here) so
# this can never drift from config.TRADING_ENV's derived paper/live
# defaults — see config.py's "Trading environment" section.
from config import IB_HOST, IB_PORT, IB_CLIENT_ID as _IB_CLIENT_ID_BASE

_ib: ibi.IB | None = None
_client_id: int | None = None   # resolved lazily on first connect
_last_heartbeat: float = 0.0   # time.monotonic() of last successful heartbeat
# Connectivity record for this process (wall-clock time.time()): when the
# current session connected, and the last 1100/1101/2110 error or failed
# connect. Read by connectivity_error_free_for.
_connected_at: float = 0.0
_last_connectivity_error_at: float = 0.0
_CONNECTIVITY_ERROR_CODES = (1100, 1101, 2110)

_HEARTBEAT_INTERVAL_S = 30
_HEARTBEAT_TIMEOUT_S  = 8
_REQ_TIMEOUT_S        = 30   # one account-wide read (open/completed orders, executions, positions)


def _resolve_client_id() -> int:
    """A Celery worker started with --pool=prefork -c N forks N child
    processes that all inherit the same IB_CLIENT_ID from the environment —
    TWS allows only one connection per clientId, so without this every fork
    but one gets rejected ("clientId already in use"), silently breaking
    whichever ops task (stop checks, drawdown, snapshots) lands on a loser
    fork. Offset by the prefork worker index when running inside one."""
    try:
        from billiard import current_process
        idx = getattr(current_process(), "index", None)
        if idx is not None:
            return _IB_CLIENT_ID_BASE + int(idx)
    except Exception:
        pass
    return _IB_CLIENT_ID_BASE


def _get_client_id() -> int:
    global _client_id
    if _client_id is None:
        _client_id = _resolve_client_id()
    return _client_id


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------

def _on_ib_error(*args) -> None:
    """errorEvent handler (reqId, errorCode, errorString, contract): stamps
    the TWS connectivity errors 1100 (lost), 1101 (restored, data lost) and
    2110 (TWS-server connectivity broken)."""
    global _last_connectivity_error_at
    import time
    try:
        code = int(args[1])
    except (IndexError, TypeError, ValueError):
        return
    if code in _CONNECTIVITY_ERROR_CODES:
        _last_connectivity_error_at = time.time()
    if code in _IB_LINK_CODES:
        _record_ib_link(code)


# Link codes shared across processes (audit 2026-12-07 11:23 #3): each
# process reads TWS's 1100/1102 only when it next uses its socket, so each
# process's latest code is kept in one Redis hash (field = pid), so a late
# reader's old "restored" can't overwrite another process's fresh "lost"
# (audit 13:23 #5). Record only: nothing gates on it yet.
IB_LINK_KEY = "helios:ib_link"
_IB_LINK_CODES = (1100, 1101, 1102, 2110)
_IB_LINK_TTL_S = 24 * 3600
# The write runs inside ib_insync's event callback: a short-timeout client
# of its own, so a hung Redis costs at most about half a second here.
_IB_LINK_REDIS_TIMEOUT_S = 0.25
_ib_link_client = None


def _ib_link_redis():
    global _ib_link_client
    if _ib_link_client is None:
        import os
        import redis
        _ib_link_client = redis.Redis.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"),
            socket_timeout=_IB_LINK_REDIS_TIMEOUT_S, socket_connect_timeout=_IB_LINK_REDIS_TIMEOUT_S)
    return _ib_link_client


def _record_ib_link(code: int) -> None:
    """HSET IB_LINK_KEY <pid> {"code", "read_at"}. Never raises."""
    try:
        import json
        import os
        import time
        # One round trip (audit 2026-12-07 15:23 #5): a hung Redis stalls
        # the IB event loop for one timeout, not two.
        pipe = _ib_link_redis().pipeline(transaction=False)
        pipe.hset(IB_LINK_KEY, str(os.getpid()),
                  json.dumps({"code": int(code), "read_at": round(time.time(), 1)}))
        pipe.expire(IB_LINK_KEY, _IB_LINK_TTL_S)
        pipe.execute()
    except Exception:
        pass


def ib_link_state() -> dict | None:
    """{"processes": {pid: {"code", "read_at", "age_s", "alive"}},
    "latest": the most recent read across processes, "bad_fields": count}
    or None when none is recorded or Redis is unreadable. 1100 = TWS lost
    IBKR; 1101/1102 = restored (data lost / maintained); 2110 = TWS-server
    connectivity broken. read_at is when a process read the code, which can
    trail the event. alive: whether that pid still runs on this host (a
    recycled fork's last 1100 never gets its 1102; anything that gates on
    this must ignore dead pids and bound the age). A malformed field is
    counted and skipped, not fatal (audit 2026-12-07 15:23 #5). Never
    raises."""
    try:
        import json
        import os
        import time
        raw = _ib_link_redis().hgetall(IB_LINK_KEY) or {}
        now = time.time()
        procs, bad = {}, 0
        for pid, v in raw.items():
            try:
                key = pid.decode() if isinstance(pid, bytes) else str(pid)
                d = json.loads(v)
                d["age_s"] = round(now - float(d["read_at"]), 1)
                try:
                    os.kill(int(key), 0)
                    d["alive"] = True
                except ProcessLookupError:
                    d["alive"] = False
                except (PermissionError, ValueError, OverflowError):
                    d["alive"] = None
                procs[key] = d
            except Exception:
                bad += 1
        if not procs:
            return None
        latest = min(procs.values(), key=lambda d: d["age_s"])
        return {"processes": procs, "latest": latest, "bad_fields": bad}
    except Exception:
        return None


def connectivity_error_free_for(seconds: float) -> bool:
    """True when this process's session has been connected for at least
    `seconds` with no connectivity error or failed connect in that time."""
    import time
    ib = get_ib()
    now = time.time()
    return (ib.isConnected() and _connected_at > 0 and now - _connected_at >= seconds
            and now - _last_connectivity_error_at >= seconds)


def get_account_stock_value() -> float:
    """The server's account-level stock value: GrossPositionValue from the
    account summary, else StockMarketValue from the account values. Raises
    when neither is reported."""
    ib = get_ib()
    for v in _bounded_req(ib, "accountSummary", ib.accountSummary):
        if v.tag == "GrossPositionValue" and v.currency in ("USD", "BASE", ""):
            return float(v.value)
    for v in ib.accountValues():
        if v.tag == "StockMarketValue" and v.currency in ("BASE", "USD"):
            return float(v.value)
    raise RuntimeError("no GrossPositionValue or StockMarketValue in the account view")


def _commission_record(trade, fill, report) -> dict:
    """The fields of one execution's commission report for its activity row.
    Missing fields read None."""
    def g(obj, *names):
        for n in names:
            obj = getattr(obj, n, None) if obj is not None else None
        return obj
    commission = g(report, "commission")
    try:
        commission = float(commission) if commission is not None else None
    except (TypeError, ValueError):
        commission = None
    return {"exec_id": g(report, "execId") or g(fill, "execution", "execId"),
            "order_id": g(trade, "order", "orderId"),
            "perm_id": g(trade, "order", "permId") or g(fill, "execution", "permId") or None,
            "side": g(fill, "execution", "side"),
            "shares": g(fill, "execution", "shares"),
            "price": g(fill, "execution", "price"),
            "commission": commission,
            "currency": g(report, "currency"),
            # The execution's own time; with the row's time it tells a live
            # report from one replayed at connect (SEF 148).
            "exec_time": (lambda t: t.isoformat() if hasattr(t, "isoformat") else None)(
                g(fill, "execution", "time"))}


# TWS re-sends every execution of the day, with its commission report, on
# each connect (ib_async's startup fetch calls reqExecutions) and on each
# reconcile reqExecutions, so the same report arrives many times (professor
# 64o). A row is written once per exec_id: a per-process seen set, then a
# Redis SET NX shared by all processes. One writer thread per process drains
# a queue, so a burst opens one DB session at a time.
_COMMISSION_SEEN: set = set()
_COMMISSION_QUEUE: "queue.Queue | None" = None
_COMMISSION_WRITER = None      # (pid, thread): a forked child starts its own
_COMMISSION_REDIS = None
_COMMISSION_KEY = "helios:commission:"
_COMMISSION_KEY_TTL_S = 5 * 86400
# TWS sends a placeholder (UNSET_DOUBLE, about 1.8e308) before the real
# commission is known; ib_async passes it through.
_COMMISSION_PLACEHOLDER = 1e300
# Rows waiting for the writer thread. A stalled DB must not grow memory
# without limit; when full, new rows are dropped with a warning, since a
# put here runs on the ib_async event loop and must never block (audit
# 2026-11-08 15:08 #6).
_COMMISSION_QUEUE_MAX = 500


def _commission_redis():
    """Short-timeout Redis client for the exec_id claim, cached per process."""
    global _COMMISSION_REDIS
    if _COMMISSION_REDIS is None:
        import redis
        _COMMISSION_REDIS = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                                                 socket_timeout=0.5, socket_connect_timeout=0.5)
    return _COMMISSION_REDIS


def _claim_commission(exec_id: str) -> bool:
    """True the first time any process claims this exec_id (Redis SET NX).
    Redis down: True, so the per-process set alone decides (rows can then
    repeat across processes). Called from the writer thread, never the
    ib_async event loop (professor 64p)."""
    try:
        return bool(_commission_redis().set(_COMMISSION_KEY + exec_id, "1", nx=True,
                                            ex=_COMMISSION_KEY_TTL_S))
    except Exception as e:
        log.debug(f"commission claim: Redis unavailable ({e}); per-process dedup only")
        return True


def _unclaim_commission(exec_id: str) -> None:
    """Releases a claim whose row was not written, so another process can."""
    try:
        _commission_redis().delete(_COMMISSION_KEY + exec_id)
    except Exception:
        pass


def _write_commission(symbol: str, rec: dict) -> None:
    """Claims the exec_id, then writes its row. A write that raises releases
    the claim; one that returns False was spilled, and the spill replay is its
    retry, so the claim stays (professor 64q). Never raises."""
    exec_id = str(rec["exec_id"])
    try:
        if not _claim_commission(exec_id):
            return
        import db
        db.log_activity_direct(
            "order_commission", symbol,
            f"Commission {rec['commission']} {rec['currency'] or ''} on {rec['side'] or '?'} "
            f"{rec['shares']} {symbol} (exec {exec_id})", "neutral",
            {**rec, "env": db.TRADING_ENV})
    except Exception as e:
        _unclaim_commission(exec_id)
        log.warning(f"[{symbol}] commission record failed: {e}")


def _commission_writer(q) -> None:
    while True:
        symbol, rec = q.get()
        try:
            _write_commission(symbol, rec)
        finally:
            q.task_done()


def drain_commission_queue(timeout_s: float = 10.0) -> None:
    """Waits, at most timeout_s, for this process's writer to finish the rows
    it has, so a pool child exiting through os._exit doesn't drop a row it
    already claimed (audit 2026-11-08 15:08 #6). Never raises."""
    try:
        import time as _time
        w, q = _COMMISSION_WRITER, _COMMISSION_QUEUE
        if q is None or w is None or w[0] != os.getpid() or not w[1].is_alive():
            return
        deadline = _time.monotonic() + timeout_s
        while q.unfinished_tasks and _time.monotonic() < deadline:
            _time.sleep(0.05)
        if q.unfinished_tasks:
            # Rows still queued are not claimed yet, so TWS's replay of
            # commission reports at the next connect can still write them.
            log.warning(f"commission queue: {q.unfinished_tasks} row(s) not written at exit; "
                        f"unclaimed ones are written from the next replay")
    except Exception as e:
        log.debug(f"commission drain failed: {e}")


def _enqueue_commission(symbol: str, rec: dict) -> None:
    """Queues a row for this process's writer thread, starting one when there
    is none, when it died, or in a forked child (the parent's thread does not
    run there)."""
    global _COMMISSION_QUEUE, _COMMISSION_WRITER
    import queue
    import threading
    w = _COMMISSION_WRITER
    if _COMMISSION_QUEUE is None or w is None or w[0] != os.getpid() or not w[1].is_alive():
        _COMMISSION_QUEUE = queue.Queue(maxsize=_COMMISSION_QUEUE_MAX)
        t = threading.Thread(target=_commission_writer, args=(_COMMISSION_QUEUE,),
                             name="order-commission", daemon=True)
        t.start()
        _COMMISSION_WRITER = (os.getpid(), t)
    try:
        _COMMISSION_QUEUE.put_nowait((symbol, rec))
    except queue.Full:
        log.warning(f"[{symbol}] commission queue full ({_COMMISSION_QUEUE_MAX}); "
                    f"row for exec {rec.get('exec_id')} not recorded")


def _on_commission_report(trade, fill, report) -> None:
    """commissionReportEvent handler: one activity row (stage
    order_commission) per execution, so costs can be counted (audit
    2026-11-07 07:07 #4: no commission was recorded anywhere). TWS sends the
    report after the fill, sometimes much later (MSFT 11-03: 43 min), so it
    can't be read when place_market_order returns. Placeholder reports are
    skipped and not claimed, so the real one is still written. Never raises."""
    try:
        rec = _commission_record(trade, fill, report)
        c = rec["commission"]
        if c is None or not (abs(c) < _COMMISSION_PLACEHOLDER):
            return
        exec_id = str(rec["exec_id"] or "")
        if not exec_id or exec_id in _COMMISSION_SEEN:
            return
        _COMMISSION_SEEN.add(exec_id)
        symbol = getattr(getattr(trade, "contract", None), "symbol", None) or "?"
        _enqueue_commission(symbol, rec)
    except Exception as e:
        log.warning(f"commission report handler failed: {e}")


def get_ib(max_attempts: int = 3) -> ibi.IB:
    global _ib, _last_heartbeat, _client_id, _connected_at, _last_connectivity_error_at
    import asyncio
    import time
    for attempt in range(1, max_attempts + 1):
        try:
            if _ib is None:
                _ib = ibi.IB()
                try:
                    _ib.errorEvent += _on_ib_error
                except Exception as e:
                    log.warning(f"could not attach the IBKR error handler: {e}")
                try:
                    _ib.commissionReportEvent += _on_commission_report
                except Exception as e:
                    log.warning(f"could not attach the IBKR commission handler: {e}")
            if not _ib.isConnected():
                cid = _get_client_id()
                try:
                    _ib.connect(IB_HOST, IB_PORT, clientId=cid,
                                readonly=False, timeout=10, raiseSyncErrors=True)
                except Exception as connect_err:
                    # Error 326: another process already holds this clientId
                    # (belt-and-braces on top of _resolve_client_id — covers
                    # non-Celery processes or an unexpected id collision).
                    # Fall back to a pid-derived id and retry once.
                    if "already in use" in str(connect_err) or "326" in str(connect_err):
                        fallback = 100 + (os.getpid() % 800)
                        log.warning(f"clientId {cid} already in use — retrying with {fallback}")
                        _client_id = fallback
                        _ib.connect(IB_HOST, IB_PORT, clientId=fallback,
                                    readonly=False, timeout=10, raiseSyncErrors=True)
                        cid = fallback
                    else:
                        raise
                _last_heartbeat = 0.0
                _connected_at = time.time()
                log.info(f"Connected to IBKR TWS at {IB_HOST}:{IB_PORT} (clientId={cid})")
            # Heartbeat — round-trips to TWS to catch stale connections that
            # report isConnected()=True but are no longer communicating.
            # Two constraints discovered the hard way:
            #   - TWS silently ignores a repeated reqCurrentTime arriving
            #     within the same second, and ib_async waits for the reply
            #     with NO timeout — so back-to-back get_ib() calls deadlock.
            #     Hence the 30s throttle.
            #   - The asyncio.wait_for bound turns a genuinely dead session
            #     into an exception that triggers the reconnect below,
            #     instead of an infinite hang.
            if time.monotonic() - _last_heartbeat > _HEARTBEAT_INTERVAL_S:
                ibi.util.run(asyncio.wait_for(
                    _ib.reqCurrentTimeAsync(), timeout=_HEARTBEAT_TIMEOUT_S))
                _last_heartbeat = time.monotonic()
            return _ib
        except Exception as e:
            log.warning(f"IBKR connect attempt {attempt}/{max_attempts} failed: {e}")
            _last_connectivity_error_at = time.time()
            _connected_at = 0.0
            try:
                if _ib is not None:
                    _ib.disconnect()
            except Exception:
                pass
            _ib = None  # force fresh IB() on next attempt
            _last_heartbeat = 0.0
            if attempt < max_attempts:
                time.sleep(3 * attempt)  # 3s, 6s backoff
    raise ConnectionError(
        f"Could not connect to IBKR TWS at {IB_HOST}:{IB_PORT} after {max_attempts} attempts. "
        "Ensure TWS or IB Gateway is running with API connections enabled."
    )


def disconnect() -> None:
    global _ib
    if _ib and _ib.isConnected():
        _ib.disconnect()
        _ib = None
        log.info("Disconnected from IBKR TWS.")


def _bounded_req(ib: ibi.IB, what: str, fn, *args, drop_session: bool = True,
                 timeout: float | None = None):
    """Runs one IB read with a bound. ib_async waits for the reply with no
    timeout by default (RequestTimeout 0), so a read TWS never answers hangs
    the task. On a timeout the session is dropped before raising: open
    orders, completed orders and positions share one fixed request key, so
    a late reply to the timed-out read would end the next one early and it
    would come back short (a resting stop read as missing). Requests with
    their own reqId (contract details, executions) pass drop_session=False:
    a late reply to those can't be mistaken for another one. timeout: a
    shorter bound than _REQ_TIMEOUT_S for a caller on a stop path."""
    global _ib, _last_heartbeat
    limit = _REQ_TIMEOUT_S if timeout is None else timeout
    # The bound is set on the shared ib.RequestTimeout and restored in the
    # finally. That is safe because each process (Celery prefork child,
    # main.py) has its own single IB and runs one request at a time on it;
    # two threads sharing one IB would see each other's bound.
    prev = ib.RequestTimeout
    ib.RequestTimeout = limit
    try:
        return fn(*args)
    except TimeoutError:
        if not drop_session:
            log.warning(f"IBKR {what} got no reply in {limit}s")
            raise TimeoutError(f"IBKR {what} timed out after {limit}s") from None
        log.warning(f"IBKR {what} got no reply in {limit}s; dropping the session")
        try:
            ib.disconnect()
        except Exception:
            pass
        if _ib is ib:
            _ib = None
            _last_heartbeat = 0.0
        raise TimeoutError(f"IBKR {what} timed out after {limit}s") from None
    finally:
        ib.RequestTimeout = prev


# Qualified contracts by ticker, per process. A conId doesn't change, so
# after the first lookup _stock needs no request, and a cancel-then-place
# sequence can't stall on contract details while the position has no stop
# (audit 2026-11-08 17:17 #6).
_QUALIFIED: dict[str, ibi.Contract] = {}


def _stock(ib: ibi.IB, ticker: str) -> ibi.Stock:
    # Must be qualified (conId populated) before use — ib_async hashes
    # Contract objects internally (market data/order tracking dicts), which
    # raises "can't be hashed because no 'conId' value exists" on a bare
    # Stock(). ib_insync tolerated this; ib_async does not.
    # Bounded like the other reads: an unanswered contract-details request
    # hung the task with no timeout (audit 2026-11-08 15:08 #8). Its reply has
    # its own reqId, so a timeout keeps the session.
    cached = _QUALIFIED.get(ticker)
    if cached is not None:
        return copy.copy(cached)
    contract = ibi.Stock(ticker, "SMART", "USD")
    _bounded_req(ib, f"qualify {ticker}", ib.qualifyContracts, contract, drop_session=False)
    if getattr(contract, "conId", 0):
        _QUALIFIED[ticker] = copy.copy(contract)
    return contract


# ---------------------------------------------------------------------------
# Market data
# ---------------------------------------------------------------------------

def get_fresh_minute_price(ticker: str, max_age_s: float = 300.0,
                           timeout_s: float = 5.0) -> float | None:
    """The last 1-minute bar's close, only when that bar ended within
    max_age_s; None otherwise (no bars, a timeout, an old bar, any error).
    timeout_s bounds the historical-data request itself; get_ib()'s connect
    (when the session is down) and contract qualification keep their own
    bounds. No daily-bar fallback, unlike get_latest_price. For checks that
    must not act on an old price or wait long while a position may be
    unstopped (the stop re-place floor and guard). Never raises."""
    import datetime as _dt
    import math
    try:
        ib = get_ib()
        contract = _stock(ib, ticker)
        bars = ib.reqHistoricalData(contract, endDateTime="", durationStr="1800 S",
                                    barSizeSetting="1 min", whatToShow="TRADES", useRTH=False,
                                    formatDate=2, timeout=timeout_s)
        if not bars:
            return None
        last = bars[-1]
        end = last.date
        if not isinstance(end, _dt.datetime):
            return None          # a date-only bar is a daily bar, never fresh
        if end.tzinfo is None:
            end = end.replace(tzinfo=_dt.timezone.utc)
        age = (_dt.datetime.now(_dt.timezone.utc) - (end + _dt.timedelta(minutes=1))).total_seconds()
        close = float(last.close)
        if age > max_age_s or not math.isfinite(close) or close <= 0:
            return None
        return close
    except Exception as e:
        log.warning(f"get_fresh_minute_price({ticker}) failed: {e}")
        return None

def get_latest_price(ticker: str) -> float | None:
    """
    Returns the latest price via historical minute bars.
    Uses zero market data lines — no streaming subscription opened.
    """
    try:
        # Try last minute bar first (most recent trade during/after market hours)
        bars = get_historical_bars(ticker, duration="1 D", bar_size="1 min")
        if bars:
            return float(bars[-1]["close"])
        # Fall back to daily bar (last close)
        bars = get_historical_bars(ticker, duration="2 D", bar_size="1 day")
        if bars:
            return float(bars[-1]["close"])
    except Exception as e:
        log.warning(f"get_latest_price({ticker}) failed: {e}")
    return None


def get_historical_bars(
    ticker: str,
    duration: str = "20 D",
    bar_size: str = "1 day",
    what_to_show: str = "TRADES",
    use_rth: bool = True,
) -> list[dict]:
    """
    Returns OHLCV bars from IBKR historical data.
    duration examples: '10 D', '1 M', '3 M'
    bar_size examples: '1 day', '1 hour', '5 mins'
    """
    try:
        ib = get_ib()
        contract = _stock(ib, ticker)
        bars = ib.reqHistoricalData(
            contract,
            endDateTime="",
            durationStr=duration,
            barSizeSetting=bar_size,
            whatToShow=what_to_show,
            useRTH=use_rth,
        )
        return [
            {
                "time":   str(b.date),
                "open":   float(b.open),
                "high":   float(b.high),
                "low":    float(b.low),
                "close":  float(b.close),
                "volume": int(b.volume),
            }
            for b in bars
        ]
    except Exception as e:
        log.warning(f"get_historical_bars({ticker}) failed: {e}")
        return []


# ---------------------------------------------------------------------------
# Order execution
# ---------------------------------------------------------------------------

class SellExceedsPosition(RuntimeError):
    """A SELL for more shares than the broker shows long (including a short
    or a flat position) would open or add to a short. Not retryable."""


def _long_qty(positions, ticker: str) -> float:
    # Stock only: a short option on the same symbol must not read as a short
    # stock position and block the stop (professor m47).
    return sum(float(p.position) for p in positions
               if p.contract.symbol == ticker and getattr(p.contract, "secType", "STK") == "STK")


def _refuse_sell_on_short(ib, ticker: str, qty: float | None = None) -> None:
    """Every SELL here (stop, trail, market) assumes a long position at least
    as large as the order; otherwise it opens or adds to a short. Callers
    size from abs(qty) in many places, so the check sits where all of them
    meet (professor M63 residual, run 11 follow-up). The position cache can
    lag right after a fill, so a shortfall is confirmed with a fresh
    reqPositions() before refusing. When that confirm read fails, the SELL is
    still refused on the cached read (the safe side), but the message says the
    read failed and the count is the cache's, not the broker's (m120). Same
    type either way: callers match the type by name across the worker."""
    def short_of(positions):
        held = _long_qty(positions, ticker)
        return held < 0 or (qty is not None and float(qty) > held + 1e-6), held
    bad, held = short_of(ib.positions())
    confirmed = True
    if bad:
        try:
            bad, held = short_of(_latest_positions(_bounded_req(ib, "reqPositions", ib.reqPositions)))
        except Exception as e:
            confirmed = False
            log.warning(f"[{ticker}] SELL check: positions read failed ({e}); "
                        f"refusing on the cached read ({held:g} shares)")
    if bad:
        seen = f"broker shows {held:g} shares" if confirmed else \
            f"positions read failed; cached read shows {held:g} shares"
        raise SellExceedsPosition(f"{ticker}: SELL {qty if qty is not None else ''} refused; {seen}")


def get_broker_stock_qty(symbol: str, settle: bool = False) -> float:
    """This process's ib.positions() stock count for one symbol (signed: a
    short reads negative), summed over accounts. ib.positions() is synced
    at connect and updated by the position messages TWS pushes with each
    fill, but only as of this process's last event-loop run, so a caller
    that needs a fill included must let the loop run after it (or read
    reqPositions first). It is NOT the orders worker's count that
    _refuse_sell_on_short checks (a separate connection). The portfolio
    cache (get_client().get_all_positions) lags a fill by minutes. 0.0 when
    not held. settle: run the event loop once first (ib.sleep(0)), so
    position messages already received are applied. Raises on any read
    failure."""
    ib = get_ib()
    if settle:
        ib.sleep(0)
    return round(_long_qty(ib.positions(), symbol), 4)


def get_fresh_stock_positions(timeout: float | None = None,
                              reconnect: bool = True) -> dict[str, float]:
    """{symbol: qty} for every non-zero stock position from a fresh
    reqPositions() request, not the ib.portfolio() cache that
    IBKRClient.get_all_positions reads. Used to confirm a position looks
    gone before reconcile cancels its stop or deletes its record: the
    portfolio cache can read empty or short after a reconnect (audit
    2026-11-02 #6). Raises on any read failure.

    timeout / reconnect: as get_open_orders. timeout is a shorter bound than
    _REQ_TIMEOUT_S (_bounded_req; a timeout still drops the session).
    reconnect=False uses this process's session as it is (no connect, no
    heartbeat) and raises ConnectionError when there is none, so a caller
    holding a ticker lock stays within timeout. The defaults are the usual
    read."""
    if reconnect:
        ib = get_ib()
    else:
        ib = _ib
        if ib is None or not ib.isConnected():
            raise ConnectionError("IBKR not connected")
    out: dict[str, float] = {}
    for p in _latest_positions(_bounded_req(ib, "reqPositions", ib.reqPositions,
                                            timeout=timeout)):
        if getattr(p.contract, "secType", "STK") != "STK" or float(p.position) == 0:
            continue
        out[p.contract.symbol] = out.get(p.contract.symbol, 0.0) + float(p.position)
    return out


def _latest_positions(rows) -> list:
    """One row per (account, conId), the last one received. ib_async appends
    every position message that arrives during a reqPositions() request to
    its result, so a position that updates mid-request (TWS sends the old
    and the new average cost after a fill) comes back twice: NVDA 2026-11-13
    14:28, 2 shares held read as 4, and the whole-position stop for 4 was
    refused. Rows without a conId are kept as they are."""
    latest: dict = {}
    rest: list = []
    for p in rows or []:
        con_id = getattr(getattr(p, "contract", None), "conId", None)
        if not con_id:
            rest.append(p)
            continue
        key = (getattr(p, "account", None), con_id)
        latest.pop(key, None)   # re-insert so order follows the last message
        latest[key] = p
    return rest + list(latest.values())


def get_fresh_stock_position(symbol: str) -> tuple[float, float | None]:
    """(qty, avg_cost) of one stock position from a fresh reqPositions()
    request; (0.0, None) when it isn't held. The portfolio cache lags a fill,
    so a post-fill check that must tell an ADD from a fresh entry reads this
    (NVDA 2026-11-10: the cache still showed the pre-fill quantity). avg_cost
    is None when TWS sends none. Raises on any read failure."""
    ib = get_ib()
    qty, cost_total, cost_known = 0.0, 0.0, True
    for p in _latest_positions(_bounded_req(ib, "reqPositions", ib.reqPositions)):
        if (getattr(p.contract, "secType", "STK") != "STK" or p.contract.symbol != symbol
                or float(p.position) == 0):
            continue
        qty += float(p.position)
        avg = getattr(p, "avgCost", None)
        if isinstance(avg, (int, float)) and avg > 0:
            cost_total += float(avg) * float(p.position)
        else:
            cost_known = False
    avg_cost = (cost_total / qty) if (qty and cost_known) else None
    return qty, avg_cost


_MD_TYPE_LABELS = {1: "live", 2: "frozen", 3: "delayed", 4: "delayed_frozen"}


def _quote_snapshot(td) -> dict:
    """The quote a market order was sent on: its data type (TWS marketDataType:
    live, frozen, delayed, delayed_frozen) and its age when the order went
    (audit 2026-11-07 01:08 #6: every placed order ran on delayed quotes, and
    no order row said so). Fields TWS didn't send are None. Never raises."""
    import datetime as _dt
    import math
    out = {"md_type": None, "md_type_label": None, "bid": None, "ask": None,
           "last": None, "quote_time": None, "quote_age_s": None}
    try:
        md_type = getattr(td, "marketDataType", None)
        if isinstance(md_type, int):
            out["md_type"], out["md_type_label"] = md_type, _MD_TYPE_LABELS.get(md_type)
        for k in ("bid", "ask", "last"):
            v = getattr(td, k, None)
            if isinstance(v, (int, float)) and math.isfinite(v) and v > 0:
                out[k] = float(v)
        t = getattr(td, "time", None)
        if isinstance(t, _dt.datetime):
            if t.tzinfo is None:
                t = t.replace(tzinfo=_dt.timezone.utc)
            out["quote_time"] = t.isoformat()
            out["quote_age_s"] = round((_dt.datetime.now(_dt.timezone.utc) - t).total_seconds(), 1)
    except Exception as e:
        log.warning(f"quote snapshot failed: {e}")
    return out


def _record_order_quote(ticker: str, side: str, result: dict):
    """Writes the order's quote snapshot to an activity row (stage order_quote)
    keyed by broker order id; the orders table has no column for it. On a
    daemon thread, so a slow DB (log_activity_direct's own connection, up to
    ~10 s of timeouts) can't delay the return, and with it a BUY's stop
    (professor 63q). Returns the thread. Never raises."""
    import threading
    try:
        t = threading.Thread(target=_write_order_quote, args=(ticker, side, dict(result)),
                             name="order-quote", daemon=True)
        t.start()
        return t
    except Exception as e:
        log.warning(f"[{ticker}] order quote record failed: {e}")
        return None


def _write_order_quote(ticker: str, side: str, result: dict) -> None:
    try:
        import db
        q = result.get("quote") or {}
        db.log_activity_direct(
            "order_quote", ticker,
            f"{side} market order sent on a {q.get('md_type_label') or 'unknown'} quote"
            f" (age {q.get('quote_age_s')}s)", "neutral",
            {**q, "order_id": result.get("order_id"), "side": side, "env": db.TRADING_ENV})
    except Exception as e:
        log.warning(f"[{ticker}] order quote record failed: {e}")


# Shadow IB link guard (audit 2026-12-07 11:23 #3, step 2): would an order
# have been held because a process recently read "connectivity lost"? Record
# only: nothing waits or refuses on it.
_IB_LINK_GUARD_WINDOW_S = 120
_IB_LINK_DOWN_CODES = (1100, 2110)


def ib_link_guard_shadow() -> dict:
    """{"would_defer", "latest_code", "latest_age_s", "down_pids",
    "window_s", "read", "own_pid", "own_code", "own_age_s", "read_at"}
    (own_*: the placing process's own latest code, the freshest view; review
    of 4c6e78ce) from ib_link_state(), one Redis read capped at
    0.25 s. would_defer: the newest code read by any live (or unknown)
    process is 1100/2110 and at most _IB_LINK_GUARD_WINDOW_S old (a later
    1101/1102 anywhere clears it). down_pids: live processes whose own
    latest code is a down code within the window. Never raises."""
    import os
    import time as _time
    out = {"would_defer": False, "latest_code": None, "latest_age_s": None,
           "down_pids": [], "window_s": _IB_LINK_GUARD_WINDOW_S, "read": "none",
           "own_pid": os.getpid(), "own_code": None, "own_age_s": None,
           "read_at": round(_time.time(), 1)}
    try:
        st = ib_link_state()
        if not st:
            return out
        procs = {pid: d for pid, d in (st.get("processes") or {}).items()
                 if d.get("alive") is not False}
        out["read"] = "ok"
        own = (st.get("processes") or {}).get(str(out["own_pid"])) or {}
        out["own_code"], out["own_age_s"] = own.get("code"), own.get("age_s")
        if not procs:
            return out
        latest = min(procs.values(), key=lambda d: d.get("age_s", float("inf")))
        out["latest_code"], out["latest_age_s"] = latest.get("code"), latest.get("age_s")
        win = lambda d: d.get("age_s") is not None and d["age_s"] <= _IB_LINK_GUARD_WINDOW_S
        out["down_pids"] = sorted(pid for pid, d in procs.items()
                                  if d.get("code") in _IB_LINK_DOWN_CODES and win(d))
        out["would_defer"] = latest.get("code") in _IB_LINK_DOWN_CODES and win(latest)
        return out
    except Exception as e:
        out["read"] = f"error {type(e).__name__}"
        return out


def _ib_link_guard_pre() -> dict | None:
    """The guard read before a placeOrder, or None when the shadow is off.
    Never raises."""
    try:
        from config import IB_LINK_GUARD_SHADOW_ENABLED
        if not IB_LINK_GUARD_SHADOW_ENABLED:
            return None
    except Exception:
        return None
    return ib_link_guard_shadow()


def poll_ib_link(settle_s: float = 0.2) -> dict:
    """Reads what TWS has already sent this process (audit 2026-12-07 21:23
    #2): get_ib() once (its own 30 s heartbeat applies), then runs the event
    loop for settle_s so buffered 1100/1101/1102/2110 codes reach
    _on_ib_error and the shared link key. Sends no request of its own beyond
    get_ib's. {"connected", "error"}. Never raises."""
    out = {"connected": False, "error": None}
    try:
        ib = get_ib(max_attempts=1)
        ib.sleep(settle_s)
        out["connected"] = bool(ib.isConnected())
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    return out


# Guard rows go through one writer thread per process (audit 2026-12-07
# 21:23 #3): a burst of orders opens one direct DB session at a time, not one
# per order. Bounded; a full queue drops the row with a warning. Same shape
# as the commission writer: (pid, thread), and a fresh queue in a forked
# child (review of the first version: a child reusing the parent's queue can
# miss its first wakeup).
_IB_LINK_GUARD_QUEUE_MAX = 200
_ib_link_guard_queue = None
_ib_link_guard_writer = None   # (pid, thread)


def _ib_link_guard_write(ticker: str, row: dict) -> None:
    try:
        import db
        db.log_activity_direct(
            "ib_link_guard_shadow", ticker,
            f"{row.get('side')} {row.get('kind')} order: link guard would "
            f"{'hold' if row.get('would_defer') else 'pass'}",
            "neutral", {**row, "env": db.TRADING_ENV})
    except Exception as e:
        log.warning(f"[{ticker}] link guard record failed: {e}")


def _ib_link_guard_drain(q) -> None:
    while True:
        ticker, row = q.get()
        try:
            _ib_link_guard_write(ticker, row)
        finally:
            q.task_done()


def _ib_link_guard_enqueue(ticker: str, row: dict) -> bool:
    """Queues one row for this process's writer thread, starting one when
    there is none, when it died, or in a forked child. False when the row
    was not queued. Never raises."""
    global _ib_link_guard_queue, _ib_link_guard_writer
    try:
        w = _ib_link_guard_writer
        if (_ib_link_guard_queue is None or w is None or w[0] != os.getpid()
                or not w[1].is_alive()):
            if w is None or w[0] != os.getpid() or _ib_link_guard_queue is None:
                _ib_link_guard_queue = queue.Queue(maxsize=_IB_LINK_GUARD_QUEUE_MAX)
            t = threading.Thread(target=_ib_link_guard_drain, args=(_ib_link_guard_queue,),
                                 name="ib-link-guard", daemon=True)
            t.start()
            _ib_link_guard_writer = (os.getpid(), t)
        _ib_link_guard_queue.put_nowait((ticker, row))
        return True
    except queue.Full:
        log.warning(f"[{ticker}] link guard record dropped: queue full")
        return False
    except Exception as e:
        log.warning(f"[{ticker}] link guard record failed: {e}")
        return False


def drain_ib_link_guard_queue(timeout_s: float = 5.0) -> None:
    """Waits, at most timeout_s, for this process's guard rows to be written
    (a pool child exits through os._exit). Never raises."""
    try:
        import time as _time
        w, q = _ib_link_guard_writer, _ib_link_guard_queue
        if q is None or w is None or w[0] != os.getpid() or not w[1].is_alive():
            return
        deadline = _time.monotonic() + timeout_s
        while q.unfinished_tasks and _time.monotonic() < deadline:
            _time.sleep(0.05)
        if q.unfinished_tasks:
            log.warning(f"link guard queue: {q.unfinished_tasks} row(s) not written at exit")
    except Exception as e:
        log.debug(f"link guard drain failed: {e}")


def _record_ib_link_guard(kind: str, ticker: str, side: str, rec: dict | None, order_id) -> None:
    """Writes the pre-read to an activity row (stage ib_link_guard_shadow)
    after the order is placed, through the per-process writer thread, so the
    order never waits on the DB. Never raises (it runs after placeOrder)."""
    if rec is None:
        return
    try:
        _ib_link_guard_enqueue(ticker, {**rec, "kind": kind, "side": side, "order_id": order_id})
    except Exception as e:
        log.warning(f"[{ticker}] link guard record failed: {e}")


# The poll after place_market_order's market-closed cancel: no longer than
# cancel_order's default _poll_seconds (one ib.sleep(1) per read).
MARKET_CLOSED_CANCEL_POLL_S = 5
_CANCEL_CONFIRMED_STATUSES = ("Cancelled", "ApiCancelled")
# The error codes a broker cancel arrives with in trade.log: 0 (an
# orderStatus message) and 202 ("Order Canceled"). ib_async's error handler
# also sets the status to Cancelled locally on any other order error, a
# rejected cancel (10148, 161, 10147) among them, while the order may still
# fill.
_CANCEL_CONFIRMING_ERROR_CODES = (0, 202)
# _poll_after_cancel's return for a Cancelled that only a rejection set:
# not in execution._DEAD_ORDER_STATUSES, so callers take the unconfirmed path.
CANCEL_REJECTED_STATUS = "CancelRejected"


def _cancel_confirmed_by_log(trade, status: str) -> bool:
    """True when the newest trade.log entry with this status carries a
    cancel's error code (_CANCEL_CONFIRMING_ERROR_CODES); False when it
    carries another code, or no entry has the status."""
    try:
        entries = list(getattr(trade, "log", None) or [])
    except TypeError:
        return False
    for entry in reversed(entries):
        if getattr(entry, "status", None) == status:
            return getattr(entry, "errorCode", None) in _CANCEL_CONFIRMING_ERROR_CODES
    return False


def _poll_after_cancel(ib, trade, poll_seconds: int = MARKET_CLOSED_CANCEL_POLL_S) -> str:
    """Reads trade's status once a second, up to poll_seconds times, after a
    cancelOrder. Returns at the first Filled or Inactive, or at a Cancelled /
    ApiCancelled that trade.log confirms (_cancel_confirmed_by_log). A
    Cancelled the log doesn't confirm (a rejected cancel) is polled on to the
    bound, since the fill can still arrive, and comes back as
    CANCEL_REJECTED_STATUS if nothing else replaces it. Anything else comes
    back as the status after the last read (PendingCancel, PreSubmitted,
    ...): not a confirmed cancel. cancel_order's bound."""
    status = trade.orderStatus.status
    for _ in range(poll_seconds):
        ib.sleep(1)
        status = trade.orderStatus.status
        if status in ("Filled", "Inactive"):
            return status
        if status in _CANCEL_CONFIRMED_STATUSES:
            if _cancel_confirmed_by_log(trade, status):
                return status
            status = CANCEL_REJECTED_STATUS
    return status


def place_market_order(ticker: str, side: str, qty: float, fill_timeout: float = 30.0,
                       on_submitted=None) -> dict:
    """
    Place a market order and wait for the fill. side = 'BUY' or 'SELL'.
    Returns dict with order_id, status, fill_price (None if unfilled at timeout),
    and filled_qty.

    on_submitted(order_id, perm_id), if given, runs once right after
    placeOrder and before the fill wait, so the caller can record the order
    while the wait is still running: a worker killed during the wait (the
    19:00 stop, an OOM) used to leave a live broker order with no orders row.
    perm_id is usually None there (TWS assigns it with the first status
    message). An exception from it is logged and the wait goes on.

    Incident 2026-07-26/27: a "DAY" market order submitted while the market
    is closed doesn't get rejected -- IBKR accepts it and queues it for the
    next session (API warning 399, "will not be placed at the exchange
    until [next open]"), so it sits PreSubmitted indefinitely. The 30s
    fill-wait below then reports it as unfilled, and callers (execution.
    execute_approved) marked the trade FAILED without ever cancelling the
    now-orphaned order -- it was still live at the broker, disconnected
    from any DB record, and would have silently attempted to fill at the
    next open with no stop-loss and no trade log entry. If the wait window
    ends with the order still pending AND the market is closed, cancel it
    here so no caller can ever leave one dangling, regardless of whether
    that caller itself checks market hours first.

    That cancel is confirmed the way cancel_order confirms one
    (_poll_after_cancel, at most MARKET_CLOSED_CANCEL_POLL_S): status is
    "Cancelled"/"ApiCancelled" only when the broker reports it (trade.log
    carries a cancel's code, not a rejection's), a fill during the poll
    comes back as that fill, Inactive comes back as dead, a rejected
    cancel as CANCEL_REJECTED_STATUS, and anything else as the status the
    broker last reported; callers treat those last two as unconfirmed
    (reconcile), not as a dead order.
    """
    ib = get_ib()
    if side == "SELL":
        _refuse_sell_on_short(ib, ticker, qty)
    contract = _stock(ib, ticker)

    # Subscribe to delayed data briefly to satisfy TWS precautionary check
    ib.reqMarketDataType(3)
    td = ib.reqMktData(contract, "", False, False)
    ib.sleep(1)
    quote = _quote_snapshot(td)

    order = ibi.MarketOrder(side.upper(), qty)
    order.tif = "DAY"  # market orders must not persist across sessions
    _guard = _ib_link_guard_pre()
    trade = ib.placeOrder(contract, order)
    _record_ib_link_guard("market", ticker, side.upper(), _guard, trade.order.orderId)
    if on_submitted is not None:
        try:
            on_submitted(trade.order.orderId,
                         int(getattr(trade.order, "permId", 0) or 0) or None)
        except Exception as e:
            log.error(f"on_submitted failed for {side.upper()} {qty} {ticker} "
                      f"(orderId={trade.order.orderId}): {e}")

    # Wait for the real fill instead of guessing the price afterwards.
    # Incident 2026-07-28: this used to count loop iterations ("waited += 1"
    # per call) as a proxy for elapsed seconds, on the assumption each
    # ib.waitOnUpdate(timeout=1) call blocks for ~1s. At 9:30:02 ET market
    # open, a burst of already-queued order/market-data events (many other
    # tickers' stop orders re-broadcasting status) made waitOnUpdate return
    # near-instantly on every call, so the loop burned through all 30
    # "seconds" in about 1 real second and gave up — logging "no fill" for
    # a CRWD BUY that filled for real 12 seconds later, live and untracked
    # at the broker with no stop, no trade row. Use actual wall-clock time
    # so a fast-draining event queue can't fake out the wait window.
    import time as _time
    start = _time.monotonic()
    while not trade.isDone() and (_time.monotonic() - start) < fill_timeout:
        ib.waitOnUpdate(timeout=1)

    ib.cancelMktData(contract)

    fill_price = float(trade.orderStatus.avgFillPrice or 0) or None
    filled_qty = float(trade.orderStatus.filled or 0)
    status     = trade.orderStatus.status

    if fill_price:
        log.info(f"Order FILLED: {side.upper()} {filled_qty} {ticker} @ ${fill_price:.2f} "
                 f"(orderId={trade.order.orderId})")
    else:
        log.warning(f"Order not confirmed filled after {fill_timeout:.0f}s: "
                    f"{side.upper()} {qty} {ticker} status={status} "
                    f"(orderId={trade.order.orderId}) — fill will need reconciliation")

        # Still pending and the market's closed -- this will never fill
        # within any reasonable wait window (it's queued for next session,
        # not slow). Cancel it rather than leaving it live and untracked;
        # see this function's docstring for the incident this prevents.
        if status in ("PreSubmitted", "PendingSubmit", "Submitted"):
            try:
                from market_data import is_market_hours
                if not is_market_hours():
                    ib.cancelOrder(trade.order)
                    # "Cancelled" only once the broker says so: a sell
                    # reported cancelled that then fills has its full-size
                    # stop restored on sold shares by the caller, and no
                    # booking. A fill during the poll is returned as one; a
                    # status still pending is returned as it is, so the
                    # caller takes its unconfirmed path (reconcile).
                    status = _poll_after_cancel(ib, trade)
                    fill_price = float(trade.orderStatus.avgFillPrice or 0) or None
                    filled_qty = float(trade.orderStatus.filled or 0)
                    if status in _CANCEL_CONFIRMED_STATUSES:
                        log.warning(
                            f"Cancelled {side.upper()} {qty} {ticker} (orderId={trade.order.orderId}) "
                            f"— market is closed, order would have queued for next session untracked"
                            + (f"; {filled_qty:g} filled before the cancel" if filled_qty else "")
                        )
                    elif status == "Inactive":
                        log.warning(
                            f"{side.upper()} {qty} {ticker} (orderId={trade.order.orderId}) went "
                            f"Inactive after the market-closed cancel; dead at the broker"
                            + (f", {filled_qty:g} filled" if filled_qty else ""))
                    elif fill_price:
                        log.warning(
                            f"Order FILLED during the market-closed cancel: {side.upper()} "
                            f"{filled_qty} {ticker} @ ${fill_price:.2f} status={status} "
                            f"(orderId={trade.order.orderId})")
                    else:
                        log.error(
                            f"Cancel sent for {side.upper()} {qty} {ticker} "
                            f"(orderId={trade.order.orderId}) with the market closed, but the "
                            f"status is '{status}' after {MARKET_CLOSED_CANCEL_POLL_S}s"
                            + (" (a Cancelled set by an order error, not by the cancel)"
                               if status == CANCEL_REJECTED_STATUS else "") + "; "
                            f"not confirmed cancelled — fill will need reconciliation")
            except Exception as e:
                log.error(f"Failed to cancel stale {side.upper()} {ticker} order "
                          f"(orderId={trade.order.orderId}) after market-closed check: {e}")

    # Price, quantity and status are final above; this only waits (up to
    # config.FILL_TIME_WAIT_S) for execDetails still due after Filled, so the
    # fill time below is the last execution's (m141). Only for an order that
    # is done: a working one (part filled at the timeout, a rejected cancel)
    # can fill more during the wait, past the filled_qty read above.
    fill_time_complete = None
    try:
        order_done = bool(trade.isDone())
    except Exception:
        order_done = False
    if order_done:
        fill_time_complete = _wait_for_fill_records(ib, trade, filled_qty)

    # fill_time from the executions, so an immediate close records when it
    # filled, not only problem orders that reconcile later (professor m128).
    result = _with_fill_time({
        "order_id":   trade.order.orderId,
        # Assigned by TWS after placeOrder, so 0 until its first status
        # message; read after the fill wait (professor M127). openOrder sets
        # it on the order, orderStatus only on the status.
        "perm_id":    int(getattr(trade.order, "permId", 0)
                          or getattr(trade.orderStatus, "permId", 0) or 0) or None,
        "ticker":     ticker,
        "side":       side.upper(),
        "qty":        qty,
        "filled_qty": filled_qty,
        "fill_price": fill_price,
        "status":     status,
        "quote":      quote,
        # orders.fill_time_complete / trade_outcomes.exit_fill_complete
        "fill_time_complete": fill_time_complete,
    }, getattr(trade, "fills", None) or [])
    if result.get("fill_time") is None and fill_time_complete is True:
        result["fill_time_complete"] = None   # every record's time was unreadable
    _record_order_quote(ticker, side.upper(), result)
    return result


_FILL_RECORDS_POLL_S = 0.1


def _fill_records_shares(trade) -> float:
    """Shares across trade.fills, one count per execution: a corrected
    execution (execId ending .02 for .01) replaces its original rather than
    adding to it."""
    by_exec: dict = {}
    for i, f in enumerate(list(getattr(trade, "fills", None) or [])):
        ex = f.execution
        exec_id = str(getattr(ex, "execId", "") or "")
        key = exec_id.rsplit(".", 1)[0] if exec_id.count(".") >= 2 else (exec_id or i)
        by_exec[key] = float(ex.shares or 0)
    return sum(by_exec.values())


def _wait_for_fill_records(ib, trade, filled_qty: float) -> bool | None:
    """m141: after orderStatus Filled, execDetails (and so trade.fills) can
    still be on the way, and the fill time taken from trade.fills would be
    NULL or one execution early. Polls the event loop (ib.sleep in
    _FILL_RECORDS_POLL_S steps) while the fills' shares are below
    filled_qty, for at most config.FILL_TIME_WAIT_S seconds.

    True: the fills reached filled_qty (no sleep when they already had).
    False: the cap ran out first. None: the wait is off (0), nothing filled,
    or the check itself failed (logged; the caller goes on as before).
    Reads only; never changes the order or raises."""
    import time as _time
    try:
        import config as _config
        cap = float(getattr(_config, "FILL_TIME_WAIT_S", 0) or 0)
        if cap <= 0 or not filled_qty or filled_qty <= 0:
            return None
        target = float(filled_qty) - 1e-6
        if _fill_records_shares(trade) >= target:
            return True
        start = _time.monotonic()
        while _time.monotonic() - start < cap:
            ib.sleep(min(_FILL_RECORDS_POLL_S, max(cap - (_time.monotonic() - start), 0.0)))
            if _fill_records_shares(trade) >= target:
                log.info(f"fill records complete after "
                         f"{_time.monotonic() - start:.2f}s (orderId={trade.order.orderId})")
                return True
        log.warning(f"fill records still short of the filled count after {cap:g}s: "
                    f"{_fill_records_shares(trade):g} of {filled_qty:g} "
                    f"(orderId={trade.order.orderId}); fill time from the fills seen")
        return False
    except Exception as e:
        log.warning(f"fill-record wait failed ({type(e).__name__}: {e}); fill time from the fills seen")
        return None


def _compute_marketable_limit(ib: ibi.IB, contract: ibi.Stock, side: str,
                              offset_pct: float = 0.001) -> float:
    """
    Snapshots bid/ask and returns a limit price aggressive enough to fill
    like a market order but bounded — ask+offset for BUY, bid-offset for
    SELL. Falls back to last trade price if bid/ask aren't available
    (illiquid name / data permissions).
    """
    ib.reqMarketDataType(3)
    md = ib.reqMktData(contract, "", False, False)
    ib.sleep(2)
    bid  = md.bid  if md.bid  and md.bid  > 0 else None
    ask  = md.ask  if md.ask  and md.ask  > 0 else None
    last = md.last if md.last and md.last > 0 else None
    ib.cancelMktData(contract)

    if side.upper() == "BUY":
        base = ask or last
    else:
        base = bid or last
    if base is None:
        raise ValueError(f"No price data available to compute a marketable limit for {contract.symbol}")

    return base * (1 + offset_pct) if side.upper() == "BUY" else base * (1 - offset_pct)


def place_limit_order(
    ticker: str,
    side: str,
    qty: float,
    limit_price: float | None = None,
    tif: str = "DAY",
    fill_timeout: float = 30.0,
) -> dict:
    """
    Place a limit order. If limit_price is None, computes a marketable limit
    (aggressive enough to fill promptly, capped so a fast-moving market can't
    fill at an arbitrarily bad price the way a market order can).
    Unfilled-at-timeout orders are NOT cancelled here — the caller decides
    whether to cancel-and-retry or leave it working (DAY orders expire with
    the session; the reconciliation task catches anything left dangling).
    """
    ib = get_ib()
    contract = _stock(ib, ticker)

    if limit_price is None:
        limit_price = _compute_marketable_limit(ib, contract, side)
    limit_price = round(limit_price, 2)

    order = ibi.LimitOrder(side.upper(), qty, limit_price)
    order.tif = tif
    _guard = _ib_link_guard_pre()
    trade = ib.placeOrder(contract, order)
    _record_ib_link_guard("limit", ticker, side.upper(), _guard, trade.order.orderId)

    waited = 0.0
    while not trade.isDone() and waited < fill_timeout:
        ib.waitOnUpdate(timeout=1)
        waited += 1

    fill_price = float(trade.orderStatus.avgFillPrice or 0) or None
    filled_qty = float(trade.orderStatus.filled or 0)
    status     = trade.orderStatus.status

    if fill_price:
        log.info(f"Limit order FILLED: {side.upper()} {filled_qty} {ticker} @ ${fill_price:.2f} "
                 f"(limit=${limit_price:.2f}, orderId={trade.order.orderId})")
    else:
        log.warning(f"Limit order not filled after {fill_timeout:.0f}s: "
                    f"{side.upper()} {qty} {ticker} @ ${limit_price:.2f} status={status} "
                    f"(orderId={trade.order.orderId})")

    return {
        "order_id":    trade.order.orderId,
        "ticker":      ticker,
        "side":        side.upper(),
        "qty":         qty,
        "limit_price": limit_price,
        "filled_qty":  filled_qty,
        "fill_price":  fill_price,
        "status":      status,
    }


def place_bracket_order(
    ticker: str,
    side: str,
    qty: float,
    stop_loss_price: float,
    entry_type: str = "LIMIT",
    limit_price: float | None = None,
    take_profit_price: float | None = None,
    tif: str = "DAY",
) -> dict:
    """
    Native parent/child bracket: entry order + stop-loss child (+ optional
    take-profit child). TWS enforces the entry/stop pairing atomically via
    parentId linkage — if the entry never fills, the stop never activates;
    if one exit child fills, TWS cancels its sibling. This makes the whole
    class of "orphaned stop after a manual exit" bugs structurally
    impossible for NEW positions opened this way (existing positions still
    rely on the Phase 0 manual lifecycle + reconciliation as a backstop).

    Only the LAST order in the chain is submitted with transmit=True — until
    then TWS holds the whole bracket un-transmitted, so partial submission
    isn't possible.
    """
    if not stop_loss_price:
        raise ValueError("place_bracket_order requires a stop_loss_price")

    ib = get_ib()
    contract = _stock(ib, ticker)
    action = side.upper()
    reverse_action = "SELL" if action == "BUY" else "BUY"

    if entry_type == "MARKET":
        parent = ibi.MarketOrder(action, qty)
    else:
        if limit_price is None:
            limit_price = _compute_marketable_limit(ib, contract, action)
        parent = ibi.LimitOrder(action, qty, round(limit_price, 2))
    parent.orderId  = ib.client.getReqId()
    parent.tif      = tif
    parent.transmit = False

    stop = ibi.StopOrder(reverse_action, qty, round(stop_loss_price, 2))
    stop.orderId  = ib.client.getReqId()
    stop.parentId = parent.orderId
    stop.tif      = "GTC"
    stop.transmit = take_profit_price is None  # last child transmits the whole bracket

    children = [stop]
    tp = None
    if take_profit_price:
        tp = ibi.LimitOrder(reverse_action, qty, round(take_profit_price, 2))
        tp.orderId  = ib.client.getReqId()
        tp.parentId = parent.orderId
        tp.tif      = "GTC"
        tp.transmit = True
        children.append(tp)

    _guard = _ib_link_guard_pre()
    for o in [parent] + children:
        ib.placeOrder(contract, o)
    _record_ib_link_guard("bracket", ticker, action, _guard, parent.orderId)
    ib.sleep(1)

    log.info(
        f"Bracket order placed: {action} {qty} {ticker} "
        f"(parent={parent.orderId}, stop={stop.orderId}"
        + (f", take_profit={tp.orderId}" if tp else "") + ")"
    )

    return {
        "parent_order_id":      parent.orderId,
        "stop_order_id":        stop.orderId,
        "take_profit_order_id": tp.orderId if tp else None,
        "limit_price":          limit_price if entry_type != "MARKET" else None,
    }


def round_sell_stop_up_to_tick(price: float, market_price: float | None = None) -> float:
    """A SELL stop price on the US stock tick: $0.01 at $1 and up, $0.0001
    below. An off-tick price (e.g. an unrounded average fill used as a
    breakeven stop) can be rejected (Error 110), leaving the position with
    no stop (audit 2026-11-02 #9). Rounds UP, so the stop is never wider
    than the price the caller computed. Exception: when the caller knows the
    market price and rounding up would put the stop at or above it (a SELL
    stop there triggers at once), it rounds down instead and logs it.
    The price is first snapped to 1e-6 (Decimal), so float noise such as
    100*1.1 = 110.00000000000001 or 0.1+0.2 doesn't move an on-tick price up
    a tick."""
    from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN
    d = Decimal(repr(float(price))).quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)
    tick = Decimal("0.01") if d >= 1 else Decimal("0.0001")
    up = float(d.quantize(tick, rounding=ROUND_CEILING))
    if market_price is not None and up >= float(market_price) and Decimal(repr(up)) != d:
        down = float(d.quantize(tick, rounding=ROUND_FLOOR))
        log.warning(f"Stop ${float(price)} rounded up to ${up} would be at/above the market "
                    f"${float(market_price)}; rounded down to ${down} instead")
        return down
    return up


class StopNotAccepted(RuntimeError):
    """The broker rejected, cancelled or deactivated a protective stop right
    after it was placed (tick size, price cap, Error 110/201). The order is
    not protecting anything, so callers must not record its id as the stop:
    raising sends them down their retry/alert path instead."""


# Statuses that mean a just-placed order is not working at the broker.
_REJECTED_STATUSES = {"Cancelled", "ApiCancelled", "Inactive"}
# Statuses that mean the broker has accepted it (PreSubmitted is normal for a
# stop waiting on its trigger, or outside regular hours).
_ACCEPTED_STATUSES = {"PreSubmitted", "Submitted", "Filled"}


def _await_order_accepted(ib, trade, label: str, poll_seconds: int = 5) -> None:
    """Wait on the IB event loop (ib.sleep, never time.sleep) for up to
    poll_seconds for the broker's verdict on a just-placed order. Raises
    StopNotAccepted if it lands rejected/cancelled/inactive. An order still
    pending after the window is returned as placed (it may be live: raising
    would make the caller stack a second one); reconcile checks coverage."""
    status = None
    for _ in range(max(1, poll_seconds)):
        ib.sleep(1)
        status = getattr(getattr(trade, "orderStatus", None), "status", None)
        if status in _REJECTED_STATUSES or status in _ACCEPTED_STATUSES:
            break
    if status in _REJECTED_STATUSES:
        reason = ""
        try:
            msgs = [e.message for e in (trade.log or []) if getattr(e, "message", "")]
            reason = msgs[-1] if msgs else ""
        except Exception:
            pass
        log.error(f"{label} NOT accepted by the broker: status={status}"
                  + (f" ({reason})" if reason else ""))
        raise StopNotAccepted(f"{label}: broker status {status}"
                              + (f" ({reason})" if reason else ""))
    if status not in _ACCEPTED_STATUSES:
        log.warning(f"{label}: broker status still '{status}' after {poll_seconds}s; "
                    f"treating as placed (reconcile verifies coverage)")


def place_trailing_stop_order(
    ticker: str, qty: float,
    trail_percent: float | None = None, trail_amount: float | None = None,
) -> dict:
    """
    Native IBKR TRAIL order — the broker ratchets the stop price itself as
    the position gains, so no cancel/replace round-trip (and the gap that
    creates between "old stop cancelled" and "new stop live") is needed once
    a position's trailing stop has activated.

    Exactly one of trail_percent / trail_amount must be given. trail_amount
    (a dollar distance, e.g. N x ATR) is preferred when available — it
    adapts to each stock's own volatility the same way the initial ATR
    stop already does, instead of every stock in a bucket trailing the same
    flat percent regardless of how it individually trades.
    """
    if (trail_percent is None) == (trail_amount is None):
        raise ValueError("place_trailing_stop_order: give exactly one of trail_percent/trail_amount")

    ib = get_ib()
    _refuse_sell_on_short(ib, ticker, qty)
    contract = _stock(ib, ticker)
    order_kwargs = {"trailingPercent": trail_percent} if trail_percent is not None else {"auxPrice": trail_amount}
    order = ibi.Order(
        action="SELL", totalQuantity=qty, orderType="TRAIL", tif="GTC", **order_kwargs,
    )
    _guard = _ib_link_guard_pre()
    trade = ib.placeOrder(contract, order)
    _record_ib_link_guard("trailing_stop", ticker, "SELL", _guard, trade.order.orderId)
    label = f"{trail_percent}%" if trail_percent is not None else f"${trail_amount:.2f}"
    _await_order_accepted(ib, trade, f"Trailing stop SELL {qty} {ticker} trailing {label} "
                                     f"(orderId={trade.order.orderId})")
    log.info(f"Native trailing stop placed: SELL {qty} {ticker} trailing {label} "
             f"(orderId={trade.order.orderId})")
    return {"order_id": trade.order.orderId, "trail_percent": trail_percent, "trail_amount": trail_amount}


def place_stop_order(ticker: str, qty: float, stop_price: float,
                     market_price: float | None = None) -> dict:
    """Place a GTC sell stop-loss order. Returns order_id for lifecycle tracking.
    market_price, when the caller has the last price, keeps the tick
    round-up from putting the stop at or above the market."""
    stop_price = round_sell_stop_up_to_tick(stop_price, market_price)
    ib = get_ib()
    _refuse_sell_on_short(ib, ticker, qty)
    contract = _stock(ib, ticker)
    order    = ibi.StopOrder("SELL", qty, stop_price, tif="GTC")
    _guard   = _ib_link_guard_pre()
    trade    = ib.placeOrder(contract, order)
    _record_ib_link_guard("stop", ticker, "SELL", _guard, trade.order.orderId)
    _await_order_accepted(ib, trade, f"Stop SELL {qty} {ticker} @ ${stop_price:.2f} "
                                     f"(orderId={trade.order.orderId})")
    log.info(f"Stop order placed: SELL {qty} {ticker} @ ${stop_price:.2f} "
             f"(orderId={trade.order.orderId})")
    return {"order_id": trade.order.orderId, "stop_price": stop_price}


# The last status each cancel in this process ended on, by orderId, for the
# stuck warning in cancel_stop_orders_for (cancel_order's return stays a
# bool). Capped; the oldest entries go first.
_LAST_CANCEL_STATUS: dict[int, str] = {}
_LAST_CANCEL_STATUS_MAX = 256


def _record_cancel_status(order_id, status) -> None:
    try:
        _LAST_CANCEL_STATUS.pop(order_id, None)
        _LAST_CANCEL_STATUS[order_id] = status
        while len(_LAST_CANCEL_STATUS) > _LAST_CANCEL_STATUS_MAX:
            _LAST_CANCEL_STATUS.pop(next(iter(_LAST_CANCEL_STATUS)))
    except Exception:
        pass


def _status_after_raise(trade) -> str:
    """The status to keep for a stop whose cancel went out but whose poll
    raised: "Filled" when the trade already reads Filled, else "SentUnknown"
    (the cancel may or may not have landed). Never raises."""
    try:
        if trade.orderStatus.status == "Filled":
            return "Filled"
    except Exception:
        pass
    return "SentUnknown"


def _cancel_part_filled(trade) -> bool:
    """True when a stop whose cancel the broker confirmed had sold shares
    first (trade.orderStatus.filled > 0): the rest is cancelled, but a
    stop sized from the count read before the cancel would be too big.
    Only a real number counts (a test double without one reads False).
    Never raises."""
    try:
        got = trade.orderStatus.filled
        return isinstance(got, (int, float)) and not isinstance(got, bool) and got > 0
    except Exception:
        return False


def cancel_order(order_id: int, _poll_seconds: int = 5, symbol: str | None = None,
                 perm_id: int | None = None) -> bool:
    """Cancel an open order by orderId. Returns True only if the broker
    actually confirms the cancel (order status reaches a genuinely
    terminal Cancelled/ApiCancelled state) — a client that doesn't own the
    order (wrong clientId) can send cancelOrder() without IBKR raising
    anything, and the order just stays open. Trusting a clean call here
    caused reconcile_stop_orders to report the same orphaned stop
    "cancelled" every 15-minute cycle forever without it ever actually
    going away.

    Incident 2026-08-04 (MRVL): accepting "PendingCancel" itself as
    confirmed (as this used to) is not enough -- it's a genuinely
    transient in-flight state, not a terminal one. A cross-clientId
    cancel request live-tested that day showed status flip to
    PendingCancel within a second (exactly what the old check trusted),
    then silently revert to PreSubmitted three minutes later once IBKR
    finished rejecting it -- by then the caller had already placed a
    replacement stop on top, believing the old one gone. Polling
    synchronously for the full multi-minute window a rejection can take
    isn't practical here (this runs inline in time-sensitive execution
    paths), so this now polls for up to _poll_seconds for the status to
    reach an actually-terminal state instead of trusting the first read.
    A cancel still unresolved after the poll window returns False (not
    confirmed), even if it later lands; callers treat that stop as still
    resting (A0253-1). A real same-clientId cancel usually resolves within a
    second or two. Treat "True" as "very likely", not "certain", for a stop
    this client didn't place.

    symbol / perm_id (optional): the order the caller means. orderIds repeat
    across clientIds, so a trade with this orderId on another ticker (or
    with another permId, when both are known) is refused with an error
    instead of cancelled.

    The poll is _poll_after_cancel's: a Cancelled / ApiCancelled counts only
    when trade.log carries a cancel's code (0 or 202), since ib_async also
    sets Cancelled locally on a rejected cancel (10148, 161, 10147); that
    one is polled to the bound and returns False. Filled and Inactive end
    the poll at once and return False (not cancelled). The status it ended
    on is kept in _LAST_CANCEL_STATUS for the caller's warning ("NotFound"
    when no open trade matched). _poll_seconds below 1 reads once, so the
    log check always runs.
    """
    _poll_seconds = max(1, int(_poll_seconds))
    ib = get_ib()
    for trade in ib.openTrades():
        if trade.order.orderId == order_id:
            got_perm = int(getattr(trade.order, "permId", 0) or 0)
            if ((symbol is not None and trade.contract.symbol != symbol)
                    or (perm_id and got_perm and got_perm != int(perm_id))):
                log.error(f"cancel_order: orderId={order_id} is {trade.contract.symbol} "
                          f"permId={got_perm or '?'}, not the {symbol or '?'} "
                          f"permId={perm_id or '?'} asked for; not cancelled")
                continue
            ib.cancelOrder(trade.order)
            try:
                status = _poll_after_cancel(ib, trade, _poll_seconds)
            except Exception:
                # The cancel went out: not "NotSent". Kept for the caller's
                # stuck list, then the same exception goes on.
                _record_cancel_status(order_id, _status_after_raise(trade))
                raise
            if status in _CANCEL_CONFIRMED_STATUSES and _cancel_part_filled(trade):
                # Confirmed, but part of it filled first: kept as "Filled" so
                # a caller sizing a stop over it takes its fill route
                # (cancel_stop_orders_for lists it in stuck_out). Still True:
                # nothing of it rests.
                _record_cancel_status(order_id, "Filled")
                log.error(_cancel_part_filled_line(order_id, trade, status))
                return True
            _record_cancel_status(order_id, status)
            if status in _CANCEL_CONFIRMED_STATUSES:
                log.info(f"Cancel confirmed for orderId={order_id} "
                         f"({trade.order.action} {trade.order.totalQuantity} "
                         f"{trade.contract.symbol}) status={status}")
                return True
            log.warning(_cancel_not_confirmed_line(order_id, trade, status, _poll_seconds))
            return False
    _record_cancel_status(order_id, "NotFound")
    log.warning(f"cancel_order: orderId={order_id} not found among open orders")
    return False


def _cancel_part_filled_line(order_id, trade, status) -> str:
    """The error for a confirmed cancel of an order that had part-filled
    (a stop, or a stale market order cancel_order also cancels)."""
    try:
        got = f"{float(trade.orderStatus.filled):g}"
    except Exception:
        got = "some"
    action = str(getattr(trade.order, "action", "") or "")
    done = {"SELL": "sold", "BUY": "bought"}.get(action.upper(), "traded")
    return (f"Cancel confirmed for orderId={order_id} ({action} "
            f"{trade.order.totalQuantity} {trade.contract.symbol}) status={status}, but {got} "
            f"shares FILLED before it — shares were {done}; check the position in TWS")


def _cancel_not_confirmed_line(order_id, trade, status, poll_seconds) -> str:
    """The warning for a cancel the broker did not confirm, by status."""
    what = (f"orderId={order_id} ({trade.order.action} {trade.order.totalQuantity} "
            f"{trade.contract.symbol})")
    if status not in ("Filled", "Inactive", CANCEL_REJECTED_STATUS):
        return (f"Cancel sent for orderId={order_id} but status is still '{status}' after "
                f"{poll_seconds}s — broker likely ignored it (owned by a different "
                f"clientId) or hasn't resolved yet; needs manual cancel/verification in TWS")
    if status == "Filled":
        return (f"Cancel sent for {what} but the order FILLED during the cancel "
                f"(status Filled) — shares were sold; check the position in TWS")
    if status == "Inactive":
        return (f"Cancel sent for {what}; the order went Inactive (dead at the broker, "
                f"not a confirmed cancel) — verify in TWS")
    return (f"Cancel sent for {what} but it was rejected (status {CANCEL_REJECTED_STATUS}: "
            f"a Cancelled set by an order error, not by the broker's cancel) after "
            f"{poll_seconds}s — the order may still be working; needs manual "
            f"cancel/verification in TWS")


def _price_or_none(v) -> float | None:
    """ib_async decodes an empty price field to UNSET_DOUBLE (~1.8e308), not
    0; treat that, 0 and None as "no price" (audit 08:53, A0853-4)."""
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        return None
    return f if 0 < f < 1e300 else None


def get_open_orders(timeout: float | None = None, reconnect: bool = True) -> list[dict]:
    """
    Returns all open orders as dicts:
    {order_id, ticker, action, order_type, qty, stop_price, status}

    timeout: a shorter bound on the read than _REQ_TIMEOUT_S (_bounded_req;
    a timeout still drops the session). reconnect=False: use this process's
    session as it is (no connect, no heartbeat) and raise ConnectionError
    when there is none, so a stop path's re-read stays within timeout.
    The defaults are the usual read.
    """
    if reconnect:
        ib = get_ib()
    else:
        ib = _ib
        if ib is None or not ib.isConnected():
            raise ConnectionError("IBKR not connected")
    # Build from the snapshot reqAllOpenOrders() returns, not openTrades():
    # this process's cache is never pruned for orders another client
    # (the orders worker) cancels, so a cancelled stop would still read as
    # resting here (audit 00:53 A0053-1).
    trades = _bounded_req(ib, "reqAllOpenOrders", ib.reqAllOpenOrders, timeout=timeout)
    ib.sleep(1)
    results = []
    seen = set()
    for trade in trades:
        o = trade.order
        key = (getattr(o, "permId", 0) or None, getattr(o, "clientId", None), o.orderId)
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "order_id":   o.orderId,
            "perm_id":    int(getattr(o, "permId", 0) or 0) or None,
            "ticker":     trade.contract.symbol,
            "action":     o.action,
            "order_type": o.orderType,
            "qty":        float(o.totalQuantity),
            # For a TRAIL, auxPrice is the trailing distance, not a price; its
            # current trigger is trailStopPrice (audit 06:53, A0653-4).
            "stop_price": _price_or_none(getattr(o, "trailStopPrice", None)
                                         if o.orderType == "TRAIL"
                                         else getattr(o, "auxPrice", None)),
            "status":     trade.orderStatus.status,
            # Unfilled part; totalQuantity alone overstates a part-filled
            # stop's coverage (professor M64).
            "remaining":  float(getattr(trade.orderStatus, "remaining", 0) or 0) or None,
        })
    return results


def _cancel_parallel_enabled() -> bool:
    try:
        import config
        return bool(getattr(config, "CANCEL_PARALLEL_ENABLED", False))
    except Exception:
        return False


def _find_cancel_target(ib, order_id: int, symbol: str | None, perm_id: int | None,
                        skip: set | None = None):
    """The open trade cancel_order would cancel for this orderId: the first
    in ib.openTrades() with the id whose ticker (and permId, when both are
    known) match, a mismatch logged and skipped exactly as cancel_order does.
    skip: id()s of trades already sent a cancel in this pass. ib_async leaves
    such a trade PendingCancel and still in openTrades(), and orderIds repeat
    across clientIds, so without it a second stop with the same orderId (and a
    permId of 0) would find the first again. None when there is none."""
    for trade in ib.openTrades():
        if skip and id(trade) in skip:
            continue
        if trade.order.orderId == order_id:
            got_perm = int(getattr(trade.order, "permId", 0) or 0)
            if ((symbol is not None and trade.contract.symbol != symbol)
                    or (perm_id and got_perm and got_perm != int(perm_id))):
                log.error(f"cancel_order: orderId={order_id} is {trade.contract.symbol} "
                          f"permId={got_perm or '?'}, not the {symbol or '?'} "
                          f"permId={perm_id or '?'} asked for; not cancelled")
                continue
            return trade
    return None


def _cancel_stops_parallel(ib, ticker: str, matches: list, _poll_seconds: int = 5):
    """cancel_stop_orders_for's loop for 2+ stops: every cancelOrder is sent
    first, then all of them are polled in one loop of up to _poll_seconds
    one-second sleeps, so the total wait is the one-stop wait, not N of them.

    Per stop, the rule is cancel_order's: confirmed only on Cancelled or
    ApiCancelled within the window that trade.log confirms
    (_cancel_confirmed_by_log; a rejected cancel's Cancelled is polled on to
    the window and not confirmed); Filled and Inactive stop that stop's poll,
    not confirmed; a PendingCancel or anything else is not confirmed; an orderId not found, or found only on another ticker
    or permId, is not confirmed. A cancelOrder that raises stops the sending,
    as the raise did in the one-at-a-time loop, so when cancelOrder raises the
    same cancels are sent as on that path: that stop and the ones after it are
    not sent and are not confirmed. A raise while finding the next stop
    (openTrades) does the same. Either way the ones already sent are still
    polled and warned on, and the exception is returned for the caller to
    re-raise after the poll. A raise inside the poll ends it: each stop not
    yet settled is kept as Filled if it reads Filled, else SentUnknown (its
    cancel was sent), and that exception (or an earlier send's) is returned
    the same way. A trade already sent a cancel is never matched or polled
    twice. A confirmed cancel of a stop that had part-filled
    (_cancel_part_filled) is counted and also listed, with status "Filled".
    Returns (confirmed count, the orderIds not confirmed (or part-filled) in
    match order, the exception or None)."""
    confirmed = 0
    not_ok: set[int] = set()            # indexes into matches
    first_exc = None
    pending = []                        # (index, order_id, trade)
    sent: set[int] = set()              # id(trade) of every trade sent a cancel
    for i, order in enumerate(matches):
        oid = order.orderId
        try:
            trade = _find_cancel_target(ib, oid, ticker,
                                        int(getattr(order, "permId", 0) or 0) or None, skip=sent)
            if trade is None:
                _record_cancel_status(oid, "NotFound")
                log.warning(f"cancel_order: orderId={oid} not found among open orders")
                not_ok.add(i)
                continue
            ib.cancelOrder(trade.order)
        except Exception as e:
            log.error(f"[{ticker}] cancelling orderId={oid} raised {type(e).__name__}: {e}; "
                      f"no further cancels sent, the ones sent are polled")
            first_exc = e
            not_ok.update(range(i, len(matches)))
            for j in range(i, len(matches)):
                _record_cancel_status(matches[j].orderId, "NotSent")
            break
        sent.add(id(trade))
        pending.append((i, oid, trade))
    status: dict[int, str] = {}
    done: set[int] = set()              # indexes the poll already settled
    try:
        for _ in range(_poll_seconds):
            if not pending:
                break
            ib.sleep(1)
            still = []
            for i, oid, trade in pending:
                status[i] = trade.orderStatus.status
                if status[i] in ("Filled", "Inactive"):
                    # Ended without a cancel: not confirmed, stop polling it.
                    _record_cancel_status(oid, status[i])
                    log.warning(_cancel_not_confirmed_line(oid, trade, status[i], _poll_seconds))
                    not_ok.add(i)
                    done.add(i)
                elif (status[i] in _CANCEL_CONFIRMED_STATUSES
                      and _cancel_confirmed_by_log(trade, status[i])
                      and _cancel_part_filled(trade)):
                    # As cancel_order: confirmed, but part of it filled
                    # first. Counted, and listed with "Filled".
                    _record_cancel_status(oid, "Filled")
                    log.error(_cancel_part_filled_line(oid, trade, status[i]))
                    confirmed += 1
                    not_ok.add(i)
                    done.add(i)
                elif (status[i] in _CANCEL_CONFIRMED_STATUSES
                      and _cancel_confirmed_by_log(trade, status[i])):
                    _record_cancel_status(oid, status[i])
                    log.info(f"Cancel confirmed for orderId={oid} "
                             f"({trade.order.action} {trade.order.totalQuantity} "
                             f"{trade.contract.symbol}) status={status[i]}")
                    confirmed += 1
                    done.add(i)
                else:
                    if status[i] in _CANCEL_CONFIRMED_STATUSES:
                        status[i] = CANCEL_REJECTED_STATUS   # set by an order error
                    still.append((i, oid, trade))
            pending = still
    except Exception as e:
        # A raise inside the poll (ib.sleep, a disconnect): every stop still
        # being polled had its cancel sent, so it is kept as Filled when it
        # reads Filled, else SentUnknown, and the exception is returned for
        # the caller to re-raise after its stuck list is filled.
        log.error(f"[{ticker}] the cancel poll raised {type(e).__name__}: {e}")
        for i, oid, trade in pending:
            if i in done:
                continue
            _record_cancel_status(oid, _status_after_raise(trade))
            not_ok.add(i)
        if first_exc is None:
            first_exc = e
        return confirmed, [matches[i].orderId for i in sorted(not_ok)], first_exc
    for i, oid, trade in pending:
        st = status.get(i, trade.orderStatus.status)
        _record_cancel_status(oid, st)
        log.warning(_cancel_not_confirmed_line(oid, trade, st, _poll_seconds))
        not_ok.add(i)
    return confirmed, [matches[i].orderId for i in sorted(not_ok)], first_exc


def cancel_stop_orders_for(ticker: str, stuck_out: list | None = None) -> int:
    """Cancel all open SELL stop orders for a ticker. Returns the count
    the broker actually CONFIRMED cancelled, not just requested.

    Incident 2026-08-03: this used to fire-and-forget ib.cancelOrder() and
    count every matching order as cancelled regardless of whether IBKR
    actually accepted it -- the same silent-failure shape cancel_order()
    was hardened against on 2026-07-27 (SNDK), where a client that doesn't
    own an order (a different clientId placed it) can call cancelOrder()
    without IBKR raising anything, and the order just stays open. Every
    caller here (the SELL-side stop cleanup, the trailing-stop conversion)
    treats a nonzero return as "the old stop is gone, safe to place a new
    one" -- so a silent failure meant a fresh stop landed ON TOP of a
    still-live old one instead of replacing it. Found via the 2026-08-03
    EOD review: ORCL, SNDK, and VRT each ended that day carrying a stale
    duplicate stop this way when the ops worker's clientId didn't match
    whichever session had originally placed the old order. Over-coverage,
    not a naked position that time -- but that was luck, not a guarantee.
    Now reuses cancel_order()'s verification per order and logs a clear
    warning for anything that didn't actually go away, so a caller placing
    a replacement stop right after at least has the fact on record even
    though it can't force a cross-clientId cancel to succeed.

    With config.CANCEL_PARALLEL_ENABLED and 2+ stops, every cancel is sent
    first and all are polled in one window (_cancel_stops_parallel): the same
    confirmation rule, return value and stuck warning. A cancelOrder that
    raises stops the sending as before (then the same cancels are sent); a
    raise while finding the next stop does too. The ones already sent are
    polled, then the exception is re-raised; a raise inside that poll ends
    it, and the stops not yet settled count as not cancelled (Filled if
    they read Filled, else SentUnknown). The paths can differ on a
    disconnect mid-loop (one ib here, get_ib per stop there). One stop
    always runs the loop below; a cancel_order that raises there also stops
    the loop (this stop and the rest count as not cancelled: cancel_order
    keeps Filled or SentUnknown when its own poll raised after the send, the
    rest are NotSent), and the exception
    is re-raised after stuck_out is filled.

    stuck_out (optional list): filled with (orderId, status) for each stop
    that did not cancel, and each one whose confirmed cancel came after a
    part fill (status "Filled"; also in the count), before any raise, so a
    caller placing over them
    knows. status is the one cancel_order or the parallel poll ended on
    (_LAST_CANCEL_STATUS: "Filled", "Inactive", "PendingCancel", "NotFound",
    "NotSent", "SentUnknown", ...), or None when none was kept.
    """
    ib = get_ib()
    matches = [
        trade.order for trade in ib.openTrades()
        if trade.contract.symbol == ticker
        and trade.order.action == "SELL"
        and trade.order.orderType in ("STP", "STP LMT", "TRAIL")
    ]
    # Only this call's statuses name the stuck stops: an older call's
    # "Filled" for a reused orderId must not label a resting stop sold.
    for order in matches:
        _LAST_CANCEL_STATUS.pop(order.orderId, None)
    confirmed = 0
    stuck = []
    first_exc = None
    if len(matches) > 1 and _cancel_parallel_enabled():
        # All cancels sent, then one poll (config.CANCEL_PARALLEL_ENABLED).
        confirmed, stuck, first_exc = _cancel_stops_parallel(ib, ticker, matches)
    else:
        for i, order in enumerate(matches):
            # orderIds repeat across clientIds: name the order fully, or
            # cancel_order could match another ticker's order with this id.
            try:
                ok = cancel_order(order.orderId, symbol=ticker,
                                  perm_id=int(getattr(order, "permId", 0) or 0) or None)
            except Exception as e:
                # As the parallel path: no further cancels; this stop and the
                # rest count as not cancelled ("NotSent" unless this one's
                # status was kept), so stuck_out still names an earlier
                # stop's Filled before the raise below.
                log.error(f"[{ticker}] cancelling orderId={order.orderId} raised "
                          f"{type(e).__name__}: {e}; no further cancels sent")
                first_exc = e
                for rest in matches[i:]:
                    if rest.orderId not in _LAST_CANCEL_STATUS:
                        _record_cancel_status(rest.orderId, "NotSent")
                    stuck.append(rest.orderId)
                break
            if ok:
                confirmed += 1
                if _LAST_CANCEL_STATUS.get(order.orderId) == "Filled":
                    stuck.append(order.orderId)   # cancelled after a part fill
            else:
                stuck.append(order.orderId)
    if stuck:
        st = {oid: _LAST_CANCEL_STATUS.get(oid) for oid in stuck}
        filled = [oid for oid in stuck if st[oid] == "Filled"]
        rest = [oid for oid in stuck if st[oid] != "Filled"]
        if filled:
            log.error(
                f"[{ticker}] {len(filled)} stop order(s) FILLED while being cancelled "
                f"(orderIds={filled}; status Filled) — shares were sold. Check the "
                f"position in TWS before any new stop is sized on it."
            )
        if rest:
            named = ", ".join(f"{oid}={st[oid] or 'unknown'}" for oid in rest)
            log.warning(
                f"[{ticker}] {len(rest)} stop order(s) did NOT actually cancel "
                f"(orderIds={rest}; status {named}) — likely owned by a different clientId or a "
                f"rejected cancel. Any new stop placed now will overlap with these, "
                f"not replace them. Cancel manually in TWS."
            )
    if stuck_out is not None:
        stuck_out[:] = [(oid, _LAST_CANCEL_STATUS.get(oid)) for oid in stuck]
    if first_exc is not None:
        raise first_exc
    return confirmed


def get_completed_orders(timeout: float | None = None) -> list[dict]:
    """Today's completed orders (this TWS session only; the nightly restart
    clears them): [{perm_id, ticker, action, status, filled_qty}]. TWS sends
    no orderId for these, so they match on permId (professor M127). Raises
    on a broker error. timeout: a shorter bound than _REQ_TIMEOUT_S
    (_bounded_req; a timeout still drops the session)."""
    ib = get_ib()
    out = []
    for trade in _bounded_req(ib, "reqCompletedOrders", ib.reqCompletedOrders, False,
                              timeout=timeout):
        o = trade.order
        filled = getattr(o, "filledQuantity", None)
        try:
            filled = float(filled)
        except (TypeError, ValueError):
            filled = None
        if filled is not None and (filled != filled or filled >= 1e300):   # NaN or UNSET_DOUBLE
            filled = None
        out.append({"perm_id": int(getattr(o, "permId", 0) or 0) or None,
                    "ticker": trade.contract.symbol, "action": (o.action or "").upper(),
                    "status": trade.orderStatus.status, "filled_qty": filled})
    return out


def get_fill_for_order(broker_order_id: int, ticker: str | None = None,
                       side: str | None = None, placed_at=None,
                       perm_id: int | None = None) -> dict | None:
    """Looks up actual executions for a specific order by id, aggregating
    partials into one (filled_qty, avg_price). Returns None if nothing has
    executed for that order (yet, or ever).

    Added 2026-07-29 alongside tasks.reconcile_unconfirmed_orders: a market
    order can legitimately fill *after* place_market_order's fill-wait gives
    up (the CRWD incident -- filled 12s past the window, order recorded
    "unconfirmed", position ended up live and untracked with no stop). This
    lets a periodic reconciliation pass find such late fills using IBKR's
    own execution record, rather than trusting whatever place_market_order
    observed in its own limited wait window.

    2026-08-04: confirmed (live, against the real broker, clientId 999) that
    reqExecutions() only ever returns the CURRENT TRADING DAY's executions,
    across all clientIds -- and that passing ExecutionFilter(time=<30 days
    ago>) makes zero difference: identical result sets with and without it.
    This is a hard TWS/IB API limitation, not something this call can work
    around -- do not "fix" this by adding an ExecutionFilter time bound,
    that was tried and verified not to work. CRM, CRWD, and ORCL order 40
    (2026-07-26) are confirmed real broker fills with no DB trade record
    that this function cannot recover once the fill has aged past the
    current session -- closing that gap needs either IBKR's separate Flex
    Query historical-reports API or manual reconciliation against a broker
    statement, not reqExecutions.

    orderIds are per clientId and reqExecutions returns every client's
    executions, so an id alone can match an unrelated order (professor M-4,
    2026-10-28). Callers pass the order's ticker, side (BUY/SELL) and
    placement time; an execution must agree on each one given. perm_id
    (the order row's, when known) is matched instead of the orderId on
    executions that carry a permId, since permIds don't collide across
    clients; an execution without one falls back to the orderId.
    """
    ib = get_ib()
    execs = _bounded_req(ib, "reqExecutions", ib.reqExecutions)
    want_side = {"BUY": "BOT", "SELL": "SLD"}.get(side) if side else None

    def same_order(ex):
        got = int(getattr(ex, "permId", 0) or 0)
        if perm_id and got:
            return got == int(perm_id)
        return ex.orderId == broker_order_id
    matches = [
        e for e in execs
        if same_order(e.execution)
        and (ticker is None or e.contract.symbol == ticker)
        and (want_side is None or e.execution.side == want_side)
        and (placed_at is None or (lambda t: t is None or t >= placed_at)(_exec_time(e)))
    ]
    if not matches:
        return None
    total_qty = sum(float(e.execution.shares) for e in matches)
    if total_qty <= 0:
        return None
    return _with_fill_time({"filled_qty": total_qty, "fill_price": _weighted_exec_price(matches, total_qty)},
                           matches)


def cached_stock_qty(symbol: str) -> float:
    """This process's ib.positions() signed stock count for one symbol (a
    short reads negative; options excluded), after
    one event-loop run (ib.sleep(0)) applies position messages already
    received. Sends no request and never reconnects (reads _ib, not
    get_ib()), so it can't stall or drop the session a stop placement needs.
    Raises when not connected or on a read error."""
    ib = _ib
    if ib is None or not ib.isConnected():
        raise ConnectionError("IBKR not connected")
    ib.sleep(0)
    return round(_long_qty(ib.positions(), symbol), 4)


def order_exec_check(broker_order_id: int, ticker: str, placed_at=None,
                     timeout: float = 5.0) -> dict:
    """One fresh reqExecutions pass for a ticker since placed_at:
    {"own_bot": this order's bought shares, "other_bot": BOT executions of
    the ticker under another orderId, "sld": SLD executions of the ticker}.
    Executions without a readable time are kept (counted). Bounded at timeout
    seconds without dropping the session (executions have their own reqId)
    and never reconnects (reads _ib), so a stop path can call it. Raises on a
    timeout, no connection or a read error."""
    ib = _ib
    if ib is None or not ib.isConnected():
        raise ConnectionError("IBKR not connected")
    execs = _bounded_req(ib, "reqExecutions", ib.reqExecutions, drop_session=False,
                         timeout=timeout)
    out = {"own_bot": 0.0, "other_bot": 0, "sld": 0}
    for e in execs:
        if e.contract.symbol != ticker:
            continue
        if placed_at is not None:
            t = _exec_time(e)
            if t is not None and t < placed_at:
                continue
        side = e.execution.side
        if side == "SLD":
            out["sld"] += 1
        elif side == "BOT" and e.execution.orderId == broker_order_id:
            out["own_bot"] += float(e.execution.shares)
        elif side == "BOT":
            out["other_bot"] += 1
    out["own_bot"] = round(out["own_bot"], 4)
    return out


def _weighted_exec_price(fills, total_qty: float) -> float:
    """Share-weighted average of each execution's own price. avgPrice is the
    order's running average up to that execution, so weighting it by shares
    overweights early fills (review of c13548c)."""
    return sum(float(e.execution.shares) * float(e.execution.price) for e in fills) / total_qty


def _with_fill_time(result: dict, records) -> dict:
    """Adds fill_time, the last execution's time, when the executions carry
    one (professor M110: a late close otherwise has only its recording time),
    and fill_time_source, that time's source from _fill_time_and_source
    ("receipt" or "execution"; orders.filled_at_source)."""
    timed = [(t, src) for t, src in (_fill_time_and_source(r) for r in records) if t is not None]
    if timed:
        result["fill_time"], result["fill_time_source"] = max(timed, key=lambda ts: ts[0])
        n_receipt = sum(1 for _, src in timed if src == "receipt")
        log.info(f"fill_time from {len(timed)} record(s): {n_receipt} receipt time, "
                 f"{len(timed) - n_receipt} execution-time fallback")
    return result


_FUTURE_FILL_SLACK_S = 60
_relabel_warned: set = set()   # (execId, time): one warning per execution, not per lookup


def _tws_zone():
    """The zone ib_async labels a suffix-less execution time with:
    ib.TimezoneTWS if set, else None (astimezone(None) is this host's local
    zone, with the offset in force at that instant)."""
    from zoneinfo import ZoneInfo
    name = getattr(_ib, "TimezoneTWS", "") if _ib is not None else ""
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return None


def _exec_time(record):
    """Fill time as an aware UTC-comparable datetime, or None if it can't be
    read. TWS can send execution.time as a UTC wall clock with no zone, which
    ib_async labels with the TWS/local zone: 20:07Z read as 20:07 ET =
    01:07Z, 5 h late (MSFT 2026-11-03).

    A live Fill records its own time: ib_async's lastTime, when the message
    arrived here, not the exchange execution time. The two are usually under
    a second apart. This is the time in orders.filled_at,
    trade_outcomes.exit_fill_at and stop_slippage.fill_time for live fills.

    A reqExecutions Fill's time is execution.time, so one more than 60 s in
    the future is relabelled as UTC. Limit: a shifted time read more than
    the zone offset (~4-5 h) after the fill is no longer in the future and
    is returned unchanged, still late."""
    return _fill_time_and_source(record)[0]


def _fill_time_and_source(record):
    """(time, source) behind _exec_time; source is "receipt" for a live
    fill's own time, "execution" for the execution.time fallback, None when
    there's no time."""
    from datetime import datetime, timezone, timedelta
    ex = getattr(record, "execution", record)
    t = getattr(ex, "time", None)
    if t is None or not isinstance(t, datetime):
        return None, None
    t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    rt = getattr(record, "time", None)
    if isinstance(rt, datetime) and rt.year >= 2000:   # datetime.min: no message yet
        rt = rt if rt.tzinfo else rt.replace(tzinfo=timezone.utc)
        if rt != t:
            return rt, "receipt"
    now = datetime.now(timezone.utc)
    slack = timedelta(seconds=_FUTURE_FILL_SLACK_S)
    if t <= now + slack:
        return t, "execution"
    fixed = t.astimezone(_tws_zone()).replace(tzinfo=timezone.utc)
    bad = fixed > now + slack
    key = (getattr(ex, "execId", None) or id(ex), t)
    if key not in _relabel_warned:
        if len(_relabel_warned) > 1000:
            _relabel_warned.clear()
        _relabel_warned.add(key)
        if bad:
            log.warning(f"Execution time {t.isoformat()} is in the future even read as UTC "
                        f"({fixed.isoformat()}); no fill time recorded")
        else:
            log.warning(f"Execution time {t.isoformat()} is in the future; "
                        f"read as UTC: {fixed.isoformat()}")
    return (None, None) if bad else (fixed, "execution")


def get_today_sell_executions() -> list[dict]:
    """Today's SELL (SLD) executions across all clientIds, one dict per order:
    {"ticker", "perm_id", "order_id", "first_exec_at", "last_exec_at",
    "time_source", "n_execs"}; times are aware UTC (via _fill_time_and_source),
    None when unreadable. Grouped on permId (orderIds collide across
    clientIds, professor m102), else orderId. No price or quantity. A read
    only (reqExecutions, current trading day, as get_recent_sell_fill);
    raises on a failed read."""
    ib = get_ib()
    # Executions have their own reqId: a timeout needn't drop the session.
    execs = _bounded_req(ib, "reqExecutions", ib.reqExecutions, drop_session=False)
    groups: dict = {}
    for e in execs or []:
        ex = getattr(e, "execution", None)
        if ex is None or getattr(ex, "side", None) != "SLD":
            continue
        sym = getattr(getattr(e, "contract", None), "symbol", None)
        if not sym:
            continue
        perm = int(getattr(ex, "permId", 0) or 0) or None
        oid = int(getattr(ex, "orderId", 0) or 0)
        key = (sym, ("perm", perm) if perm else ("oid", oid))
        t, src = _fill_time_and_source(e)
        g = groups.setdefault(key, {"ticker": sym, "perm_id": perm, "order_id": oid,
                                    "first_exec_at": None, "last_exec_at": None,
                                    "time_source": None, "n_execs": 0})
        g["n_execs"] += 1
        if t is not None:
            if g["first_exec_at"] is None or t < g["first_exec_at"]:
                g["first_exec_at"] = t
            if g["last_exec_at"] is None or t > g["last_exec_at"]:
                g["last_exec_at"], g["time_source"] = t, src
    return list(groups.values())


def get_recent_sell_fill(ticker: str, exclude_order_ids=frozenset(),
                         exclude_perm_ids=frozenset()) -> dict | None:
    """Looks up today's SELL execution(s) for a ticker by symbol rather than
    a specific orderId, aggregating same-day partials into one (filled_qty,
    fill_price). Returns None if there's no SELL execution for this ticker
    today.

    Added 2026-08-09 alongside reconcile_stop_orders' stale-DB-stop cleanup:
    that cleanup used to just delete a position_stops row once its ticker
    was no longer held, with no attempt to find out *why* it disappeared.
    DDOG (2026-08-06) went from 84 shares to 0 with no bot-initiated sell on
    record and no confirmed fill on its OWN tracked resting stop order
    (which sat orphaned, uncancellable -- a different clientId owned it --
    for the rest of that day) -- the position just vanished from every DB
    table with no trade or trade_outcome record, and the cleanup logged it
    as routine "deleted stale DB stop record" noise.

    Searching by symbol (matching get_fill_for_order's already-verified-
    working reqExecutions() call, just filtered client-side on
    contract.symbol + execution.side instead of orderId -- see that
    function's docstring for why an ExecutionFilter isn't used here either)
    catches an exit through ANY sell order for this ticker -- the tracked
    stop, a backstop sell that somehow wasn't logged, or a manual sale
    placed directly in TWS -- not just the one order this system happened
    to be watching. Same same-trading-day cap as get_fill_for_order
    (confirmed live 2026-08-04): this only finds an exit that happened
    earlier today. Anything older needs a Flex Query or a manual
    broker-statement pull, same as that function.
    """
    # exclude_order_ids: orders this system already recorded (a same-day
    # TRIM, say). Their executions aren't part of the unrecorded exit; they
    # were logged twice and blended into the exit price (professor M122).
    # exclude_perm_ids is the same for orders logged with a perm_id: orderIds
    # collide across clientIds, permIds don't (professor m102).
    ib = get_ib()
    execs = _bounded_req(ib, "reqExecutions", ib.reqExecutions)
    sells = [e for e in execs if e.contract.symbol == ticker and e.execution.side == "SLD"
             and (getattr(e.execution, "permId", 0) or None) not in exclude_perm_ids
             and e.execution.orderId not in exclude_order_ids]
    if not sells:
        return None
    total_qty = sum(float(e.execution.shares) for e in sells)
    if total_qty <= 0:
        return None
    result = _with_fill_time({"filled_qty": total_qty, "fill_price": _weighted_exec_price(sells, total_qty)},
                             sells)
    try:   # informational only (the log-only stop_slippage row reads it)
        result["order_ids"] = sorted({int(e.execution.orderId) for e in sells})
    except Exception:
        pass
    try:   # informational only: each order's own share-weighted fill
        groups: dict = {}
        for e in sells:
            perm = int(getattr(e.execution, "permId", 0) or 0) or None
            groups.setdefault((int(e.execution.orderId), perm), []).append(e)
        by_order = []
        for (oid, perm), execs_ in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0)):
            qty = sum(float(e.execution.shares) for e in execs_)
            if qty <= 0:
                continue
            row = {"order_id": oid, "perm_id": perm, "qty": qty,
                   "price": _weighted_exec_price(execs_, qty)}
            by_order.append(_with_fill_time(row, execs_))
        result["by_order"] = by_order
    except Exception:
        pass
    return result


# ---------------------------------------------------------------------------
# Alpaca-compatible adapter (used by RiskManager and tasks)
# ---------------------------------------------------------------------------

class _IBKRAccount:
    """Mirrors Alpaca's TradeAccount interface."""
    def __init__(self, portfolio_value: float, buying_power: float, cash: float):
        self.portfolio_value = portfolio_value
        self.buying_power    = buying_power
        self.cash            = cash


class _IBKRPosition:
    """Mirrors Alpaca's Position interface."""
    def __init__(
        self,
        symbol: str,
        qty: float,
        market_value: float,
        avg_entry_price: float,
        current_price: float,
        unrealized_pl: float,
    ):
        self.symbol          = symbol
        self.qty             = qty
        self.market_value    = market_value
        self.avg_entry_price = avg_entry_price
        self.current_price   = current_price
        self.unrealized_pl   = unrealized_pl


class IBKRClient:
    """
    Drop-in adapter for Alpaca's TradingClient.
    Exposes get_account(), get_all_positions(), get_open_position()
    so RiskManager and tasks work without further changes.
    """

    def get_account(self) -> _IBKRAccount:
        ib   = get_ib()
        vals = {}
        for v in ib.accountValues():
            if v.currency == "USD":
                vals[v.tag] = v.value
        # CashBalance silently stopped being sent by IBKR for this account at
        # some point (found 2026-07-23: it came back missing entirely, not
        # just zero) — vals.get(..., 0) doesn't distinguish "tag absent" from
        # "genuinely zero cash", so this defaulted to $0 with no error while
        # the account actually held $847K, silently blocking every new BUY's
        # risk sizing (20% of a $0 reserve is $0) for an unknown stretch of
        # time. TotalCashValue is IBKR's more universally-sent equivalent —
        # preferred now, with CashBalance kept as a fallback in case some
        # account mode sends that one instead.
        cash_str = vals.get("TotalCashValue", vals.get("CashBalance", 0))
        return _IBKRAccount(
            portfolio_value = float(vals.get("NetLiquidation", 0)),
            buying_power    = float(vals.get("BuyingPower",    0)),
            cash            = float(cash_str),
        )

    def get_all_positions(self) -> list[_IBKRPosition]:
        ib = get_ib()
        return [
            _IBKRPosition(
                symbol          = item.contract.symbol,
                qty             = float(item.position),
                market_value    = float(item.marketValue),
                avg_entry_price = float(item.averageCost),
                current_price   = float(item.marketPrice),
                unrealized_pl   = float(item.unrealizedPNL),
            )
            for item in ib.portfolio()
            if item.contract.secType == "STK" and float(item.position) != 0
        ]

    def get_open_position(self, symbol: str) -> _IBKRPosition:
        """Raises Exception if no position exists — matches Alpaca behaviour."""
        for pos in self.get_all_positions():
            if pos.symbol == symbol:
                return pos
        raise Exception(f"No open position in {symbol}")


# Module-level singleton — reuse across tasks
_client: IBKRClient | None = None


def get_client() -> IBKRClient:
    global _client
    if _client is None:
        _client = IBKRClient()
    return _client


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    client = get_client()
    acct   = client.get_account()
    print(f"Portfolio value: ${acct.portfolio_value:,.2f}")
    print(f"Cash:            ${acct.cash:,.2f}")
    print(f"Buying power:    ${acct.buying_power:,.2f}")
    print()
    positions = client.get_all_positions()
    if positions:
        print(f"{'Symbol':<8} {'Qty':>6} {'Mkt Value':>12} {'Unreal P&L':>12}")
        for p in positions:
            print(f"{p.symbol:<8} {p.qty:>6.0f} ${p.market_value:>11,.2f} ${p.unrealized_pl:>11,.2f}")
    else:
        print("No open positions.")
