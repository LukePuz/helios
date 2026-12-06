"""Record-only stop-fill listener (phase 1 of the stop-fill-events design,
path A: positionEvent plus an execution read).

A separate process with its own connection, driven by ib.sleep in a sync loop and its own IB
connection (config.STOP_FILL_LISTENER_CLIENT_ID). It writes one activity_feed
row, stage "stop_fill_event", per drop EVENT in a held position (drops that
land inside the settle window are one event), so the time we saw a stop fill
can be compared with the time reconcile_stop_orders booked it.

How detection works (needs NO TWS Master API client ID):
  1. ib_async calls reqPositions at connect, a standing subscription for every
     account. Each change arrives as positionEvent(Position), whichever client
     placed the order. The snapshot that follows a connect is the BASELINE
     (begin_sync / end_sync), never a live change. A ticker whose quantity is
     lower in the new snapshot than before the disconnect is a drop absorbed
     across the reconnect: it is queued like a live drop and its row has
     detected_via="reconnect" (the lag is then the outage, not the event).
  2. When a long STK position falls, the ticker is queued. The handler only
     queues; the blocking reads run from the main loop (process_pending)
     after SETTLE_S, so partial fills coalesce into one event.
  3. One process_pending pass makes ONE reqExecutions (all clients, current
     trading day, no filter, as ibkr.get_recent_sell_fill) and, when needed,
     ONE reqAllOpenOrders plus ONE reqCompletedOrders, shared by every due
     ticker. Per ticker it keeps SLD executions that are not already seen and
     are not older than the event (or, for a reconnect drop, the last time
     this process was alive) minus 60 s.
  4. Each execution is matched to its order on permId, else (clientId,
     orderId) when orderId is not 0. The classification is by ORDER TYPE only:
       stop_order     every matched order is STP, STP LMT, TRAIL or TRAIL LIMIT
       non_stop_sell  every matched order is another known order type
       mixed          both
       unknown        no execution matched an order (reason says why)
     It cannot tell the bot's own orders from manual ones; that needs a DB
     read, which this process does not make.
  5. No execution yet: the ticker stays pending for RETRY_ATTEMPTS passes,
     RETRY_EVERY_S apart. It also stays pending while the quantity dropped is
     larger than the quantity of the executions recorded for it. With no row
     written when the attempts run out: one "unknown" row (exec_ids empty,
     reason no_execution, or read_failed after read errors). Executions that
     show up on a later pass for an event already answered get their own row.
  Outages: TWS errors 1100 and 2110 record when connectivity was lost and
  freeze the "alive" time; 1101 and 1102 force a reconnect, and the reconnect
  drops are searched from the loss time, so fills during the outage are found.
  The alive time otherwise moves only on a successful heartbeat.
  Duplicates: if the lock was lost for longer than its TTL, state is reset and
  the next connect is a fresh baseline; another instance may then have written
  an "unknown" row for the same drop, so readouts dedupe unknown rows on
  (ticker, day).
  Optional add-on (off, STOP_FILL_LISTENER_EXEC_DETAILS): execDetailsEvent
  gives an execution directly, but TWS sends it only for orders this clientId
  placed unless this connection is the TWS Master API client ID, a TWS/IBC
  setting owned by the account owner. Without it the add-on stays silent.

Record only. It never calls placeOrder, cancelOrder, modifyOrder,
reqGlobalCancel, whatIfOrder, reqAutoOpenOrders or any other order method, and
never writes position_stops, trades or trade_outcomes. readonly=True is NOT
the guard: in ib_async it is client-side bookkeeping (it skips the open-order
and completed-order fetch at connect) and does not stop an order call. The
guard is that no order method is ever called; tests/test_stop_fill_listener.py
asserts that against a mock and by scanning this file's AST.
main() returns at once while config.STOP_FILL_LISTENER_ENABLED is False.

Connect: fetchFields=StartupFetchNONE (positions are always requested; the
account-update subscription and the execution replay are skipped) and
raiseSyncErrors=True. A heartbeat (reqCurrentTimeAsync bounded by
asyncio.wait_for, as ibkr.get_ib) runs every 30 s while connected; a failure,
or TWS error 1101 or 1102 (connectivity restored), forces a reconnect and a
new baseline.
Single instance: Redis lock "helios:stop_fill_listener" (TTL 300 s, renewed
every loop and between tickers); a second copy waits and retries. Losing the
lock never discards pending drops. Lifecycle: process_manager starts it with
the stack (only while the switch is on) and stop_all ends it with the evening
stop; SIGTERM exits cleanly and releases the lock.

Logging: log_redaction.install(), the ibkr portfolio-update drop filter, a
filter that reduces ib_async.Decoder errors to the exception type, and the
"ib_async" logger at WARNING (its INFO lines carry account ids and position
sizes). Only exception type names are logged here, plus a counters summary
every 15 min. No account id, price, share quantity or balance is logged or
stored.

Row fields (activity_feed stage "stop_fill_event", extra_json):
  env             config.TRADING_ENV
  ticker          symbol
  exec_ids        list of Execution.execId (readouts dedupe on them); [] if none
  perm_ids        list of order permIds
  order_ids       list of order ids
  order_client_ids list of clientIds that placed the orders
  order_types     sorted distinct order types
  exec_time_first earliest Execution.time, UTC ISO, or None
  exec_time_last  latest Execution.time, UTC ISO, or None
  seen_at         when this process wrote the row, UTC ISO
  classification  stop_order | non_stop_sell | mixed | unknown
  reason          for unknown rows: no_execution | read_failed | no_order_match; else None
  partial         True while the ticker is still held after the drop, None
                  from the exec-details add-on (position not known there)
  filled_ratio    shares of these executions / shares held before the drop
                  (a ratio only; None when unknown)
  detected_via    position_event | reconnect | exec_details
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone

if __name__ == "__main__":
    # One DB connection on the transaction pooler. Set before `import config`,
    # whose load_dotenv never overrides a variable already set, so a manual run
    # uses 6543 even when .env names another port (audit 2026-12-05-1723 #7).
    # process_manager and the unit set both explicitly as well.
    os.environ.setdefault("SUPABASE_PORT", "6543")
    os.environ.setdefault("DB_MAXCONN", "1")

import config

log = logging.getLogger("stop_fill_listener")

STOP_ORDER_TYPES = ("STP", "STP LMT", "TRAIL", "TRAIL LIMIT")
# Connectivity: farm-OK codes that, after a 1100/2110 loss, also count as
# recovery; and the longest a loss may stand with no recovery code before a
# heartbeat-confirmed reconnect clears it.
_FARM_OK_CODES = (2104, 2106, 2158)
LOST_MAX_S = 900
_SELL_SIDES = ("SLD", "SELL")
_SEEN_MAX = 5000
SETTLE_S = 3.0
RETRY_EVERY_S = 5.0
RETRY_ATTEMPTS = 5
READ_TIMEOUT_S = 30.0          # as ibkr._REQ_TIMEOUT_S
LOCK_KEY = "helios:stop_fill_listener"
LOCK_TTL_S = 300
HEARTBEAT_EVERY_S = 30.0
HEARTBEAT_TIMEOUT_S = 8.0
SUMMARY_EVERY_S = 900.0
_CLOCK_SKEW = timedelta(seconds=60)
_MAX_IDS_PER_ROW = 50
_EPS = 1e-9


class _ReduceDecoderErrors:
    """ib_async.Decoder logs 'Error handling fields: [...]' with the raw
    message fields (account ids, positions) and a traceback. Keep only the
    exception type."""

    def filter(self, record: logging.LogRecord) -> bool:
        et = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else "error"
        record.msg = f"ib_async decoder error ({et})"
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        return True


def setup_logging() -> None:
    """Redaction, the portfolio-update filter, the decoder filter and the
    quiet ib_async logger. Idempotent apart from basicConfig."""
    import log_redaction
    log_redaction.install()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from ibkr import _DropPortfolioUpdates
    wrapper_log = logging.getLogger("ib_async.wrapper")
    if not any(isinstance(f, _DropPortfolioUpdates) for f in wrapper_log.filters):
        wrapper_log.addFilter(_DropPortfolioUpdates())
    dec_log = logging.getLogger("ib_async.Decoder")
    if not any(isinstance(f, _ReduceDecoderErrors) for f in dec_log.filters):
        dec_log.addFilter(_ReduceDecoderErrors())
    logging.getLogger("ib_async").setLevel(logging.WARNING)


def _is_stop(order) -> bool:
    return getattr(order, "orderType", None) in STOP_ORDER_TYPES


def _by_symbol(state: dict) -> dict:
    out: dict = {}
    for (_acct, sym), q in state.items():
        if q > 0:
            out[sym] = out.get(sym, 0.0) + q
    return out


def _iso(t):
    return t.isoformat() if hasattr(t, "isoformat") else None


class StopFillRecorder:
    """Turns position drops plus executions into stop_fill_event rows.
    Handlers never raise; failures are counted in .errors."""

    def __init__(self, writer=None, now=None, monotonic=None, exec_details=None):
        self._writer = writer
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._mono = monotonic or time.monotonic
        self._exec_details = (config.STOP_FILL_LISTENER_EXEC_DETAILS
                              if exec_details is None else exec_details)
        self._seen: dict[str, None] = {}
        self._state: dict[tuple, float] = {}     # (account, symbol) -> quantity, memory only
        self._sync_state: dict[tuple, float] | None = None
        self._pending: dict[str, dict] = {}
        self._baseline_at: datetime | None = None
        self._alive_at: datetime | None = None
        self._lost_at: datetime | None = None    # TWS 1100/2110 seen, not yet recovered
        self._credit: dict[str, float] = {}      # executions recorded beyond a drop
        self._dropped: dict[str, float] = {}     # memory only, never written
        self._explained: dict[str, float] = {}
        self.keepalive = None                    # callable -> bool, set by run()
        self.force_reconnect = False
        self.recorded = 0
        self.reconnect_rows = 0
        self.errors = 0
        self.heartbeats_failed = 0
        self.reconnect_baselines = 0

    # ---- plumbing -------------------------------------------------------
    def _write(self, *args):
        if self._writer is not None:
            return self._writer(*args)
        import db
        return db.log_activity_direct(*args)

    def _count_error(self, what: str, e: Exception) -> None:
        self.errors += 1
        try:
            log.warning(f"stop fill {what} failed: {type(e).__name__}")
        except Exception:
            pass

    def _remember(self, exec_id: str) -> None:
        self._seen[exec_id] = None
        if len(self._seen) > _SEEN_MAX:
            self._seen.pop(next(iter(self._seen)))

    def summary(self) -> str:
        return (f"stop fill listener counters: recorded={self.recorded} errors={self.errors} "
                f"reconnect_rows={self.reconnect_rows} heartbeats_failed={self.heartbeats_failed} "
                f"pending={len(self._pending)}")

    def touch(self) -> None:
        """Called on a successful heartbeat. Frozen while TWS reports lost
        connectivity, so the reconnect search starts from before the outage.
        A loss with no recovery code for LOST_MAX_S (TWS may follow a 2110
        with only farm-OK codes) forces a reconnect, which re-baselines and
        clears it (audit 2026-12-05-1723 #6)."""
        if self._lost_at is None:
            self._alive_at = self._now()
        elif (self._now() - self._lost_at).total_seconds() > LOST_MAX_S:
            self.force_reconnect = True

    def reset(self) -> None:
        """Forget all state: the next connect is a fresh baseline."""
        self._state.clear(); self._pending.clear(); self._dropped.clear()
        self._explained.clear(); self._credit.clear()
        self._sync_state = None
        self._alive_at = None
        self._lost_at = None

    def _still_held(self, ticker: str) -> bool:
        return any(v > 0 for (_, s), v in self._state.items() if s == ticker)

    def _gap(self, ticker: str) -> float:
        return max(0.0, self._dropped.get(ticker, 0.0) - self._explained.get(ticker, 0.0))

    def _add_drop(self, ticker: str, qty: float) -> None:
        """Count a drop; executions recorded beyond an earlier drop pay for it first."""
        use = min(self._credit.get(ticker, 0.0), qty)
        if use > 0:
            self._credit[ticker] -= use
            self._explained[ticker] = self._explained.get(ticker, 0.0) + use
        self._dropped[ticker] = self._dropped.get(ticker, 0.0) + qty

    def _leave(self, ticker: str) -> None:
        """The ticker is no longer pending: keep only the surplus of recorded
        executions over the drops as credit, clear the rest."""
        self._pending.pop(ticker, None)
        surplus = self._explained.pop(ticker, 0.0) - self._dropped.pop(ticker, 0.0)
        if surplus > _EPS:
            self._credit[ticker] = self._credit.get(ticker, 0.0) + surplus

    def _row(self, ticker, classification, partial, via, execs=(), orders=(),
             reason=None, ratio=None) -> bool:
        times = sorted(t for t in (getattr(e, "time", None) for e in execs)
                       if hasattr(t, "isoformat"))
        orders = [o for o in orders if o is not None]
        perms = sorted({int(getattr(e, "permId", 0) or 0) for e in execs} - {0})
        rec = {
            "env": config.TRADING_ENV,
            "ticker": ticker,
            "exec_ids": [e.execId for e in execs],
            "perm_ids": perms,
            "order_ids": sorted({getattr(o, "orderId", None) for o in orders} - {None}),
            "order_client_ids": sorted({getattr(o, "clientId", None) for o in orders} - {None}),
            "order_types": sorted({str(getattr(o, "orderType", None)) for o in orders}),
            "exec_time_first": _iso(times[0]) if times else None,
            "exec_time_last": _iso(times[-1]) if times else None,
            "seen_at": self._now().isoformat(),
            "classification": classification,
            "reason": reason,
            "partial": partial,
            "filled_ratio": ratio,
            "detected_via": via,
        }
        ok = self._write(
            "stop_fill_event", ticker,
            f"Position drop for {ticker} classified {classification}; "
            f"record only, reconcile books it", "neutral", rec)
        if ok:
            self.recorded += 1
            if via == "reconnect":
                self.reconnect_rows += 1
        return bool(ok)

    # ---- baseline -------------------------------------------------------
    def begin_sync(self) -> None:
        """A connect is starting: position events up to end_sync are the baseline."""
        self._sync_state = {}

    def abort_sync(self) -> None:
        self._sync_state = None

    def end_sync(self, ib=None) -> None:
        """Adopt the snapshot as the new baseline. A ticker lower than before
        the disconnect is queued as a reconnect drop (per ticker). Pending live
        drops are kept. Executions of tickers with a pending drop, and any
        execution after this read started, are not marked seen."""
        now = self._now()
        if self._sync_state is not None:
            old_by, new_by = _by_symbol(self._state), _by_symbol(self._sync_state)
            self._state = {k: v for k, v in self._sync_state.items() if v > 0}
            since_ts = self._lost_at or self._alive_at
            if since_ts is not None:
                for sym, o in old_by.items():
                    n = new_by.get(sym, 0.0)
                    if o > 0 and n < o:
                        self.reconnect_baselines += 1
                        ent = self._pending.get(sym)
                        if ent is None:
                            ent = self._pending[sym] = {
                                "attempts": 0, "held_before": o, "since": since_ts,
                                "rows": 0, "reconnect": True, "reason": "no_execution"}
                        ent["due"] = self._mono() + SETTLE_S
                        self._add_drop(sym, o - n)
        self._sync_state = None
        for sym in [s for s in self._dropped if s not in self._pending]:
            self._leave(sym)
        self._baseline_at = now
        self._alive_at = now
        self._lost_at = None
        self.force_reconnect = False
        if ib is not None:
            try:
                for f in self._read_executions(ib) or []:
                    ex = getattr(f, "execution", None)
                    eid = getattr(ex, "execId", None)
                    if not eid:
                        continue
                    t = getattr(ex, "time", None)
                    if isinstance(t, datetime) and t.tzinfo and t > now:
                        continue           # arrived after the read started
                    sym = getattr(getattr(f, "contract", None), "symbol", None)
                    ent = self._pending.get(sym)
                    if ent is not None and not (isinstance(t, datetime) and t.tzinfo
                                                and t < ent["since"] - _CLOCK_SKEW):
                        continue           # may belong to a pending drop
                    self._remember(eid)
            except Exception as e:
                self._count_error("baseline execution read", e)

    # ---- events (queue only, no blocking calls) -------------------------
    def on_position(self, position) -> None:
        try:
            c = position.contract
            if getattr(c, "secType", None) != "STK":
                return
            sym = getattr(c, "symbol", "") or ""
            if not sym:
                return
            key = (getattr(position, "account", ""), sym)
            new = float(position.position)
            if self._sync_state is not None:
                self._sync_state[key] = new
                return
            old = self._state.get(key, 0.0)
            if new > 0:
                self._state[key] = new
            else:
                self._state.pop(key, None)
            if old > 0 and new < old:
                self._add_drop(sym, old - max(new, 0.0))
                ent = self._pending.get(sym)
                if ent is None:
                    ent = self._pending[sym] = {
                        "attempts": 0, "held_before": old, "since": self._lost_at or self._now(),
                        "rows": 0, "reconnect": False, "reason": "no_execution"}
                ent["due"] = self._mono() + SETTLE_S
        except Exception as e:
            self._count_error("position handler", e)

    def on_exec_details(self, trade, fill) -> None:
        """Optional add-on; sees only orders this clientId placed unless it is
        the TWS Master API client ID."""
        try:
            ex = fill.execution
            order = trade.order
            if getattr(ex, "side", None) not in _SELL_SIDES or not _is_stop(order):
                return
            exec_id = getattr(ex, "execId", None)
            if not exec_id or exec_id in self._seen:
                return
            ticker = getattr(trade.contract, "symbol", "") or ""
            if self._row(ticker, "stop_order", None, "exec_details", [ex], [order]):
                self._remember(exec_id)
                self._explained[ticker] = self._explained.get(ticker, 0.0) + float(
                    getattr(ex, "shares", 0) or 0)
        except Exception as e:
            self._count_error("exec details handler", e)

    def on_error(self, *args) -> None:
        """errorEvent(reqId, errorCode, errorString, contract): 1100 and 2110
        mean connectivity was lost; 1101 (data lost) and 1102 (data kept)
        mean it was restored, and both force a reconnect so the outage is
        searched from the loss time."""
        try:
            code = int(args[1])
            if self._sync_state is not None and (code in (1101, 1102) or code in _FARM_OK_CODES):
                # The Gateway sends farm-OK codes on every new connection; a
                # recovery code during our own connect is not a new outage end
                # (final review 2026-12-05 F1: it forced a second reconnect).
                return
            if code in (1100, 2110) and self._lost_at is None:
                self._lost_at = self._now()
            elif code in (1101, 1102):
                self.force_reconnect = True
            elif code in _FARM_OK_CODES and self._lost_at is not None:
                # After a 2110, TWS may report recovery only through the
                # market-data / HMDS farm-OK codes.
                self.force_reconnect = True
        except Exception:
            pass

    # ---- blocking reads, called from the main loop ----------------------
    def _bounded(self, ib, fn, *args):
        prev = ib.RequestTimeout
        ib.RequestTimeout = READ_TIMEOUT_S
        try:
            return fn(*args)
        finally:
            ib.RequestTimeout = prev

    def _read_executions(self, ib):
        return self._bounded(ib, ib.reqExecutions)

    def _order_maps(self, ib):
        by_perm, by_oid = {}, {}
        for fn, args in ((ib.reqAllOpenOrders, ()), (ib.reqCompletedOrders, (False,))):
            for t in self._bounded(ib, fn, *args) or []:
                o = getattr(t, "order", None)
                if o is None:
                    continue
                perm = int(getattr(o, "permId", 0) or 0)
                if perm:
                    by_perm.setdefault(perm, o)
                if getattr(o, "orderId", 0):
                    by_oid.setdefault((getattr(o, "clientId", None), o.orderId), o)
        return by_perm, by_oid

    def _new_sells(self, fills, ticker, since):
        out = []
        cutoff = since - _CLOCK_SKEW if since else None
        for f in fills or []:
            ex = getattr(f, "execution", None)
            if ex is None or getattr(ex, "side", None) not in _SELL_SIDES:
                continue
            if getattr(getattr(f, "contract", None), "symbol", None) != ticker:
                continue
            eid = getattr(ex, "execId", None)
            if not eid or eid in self._seen:
                continue
            t = getattr(ex, "time", None)
            if cutoff is not None and isinstance(t, datetime) and t.tzinfo and t < cutoff:
                continue
            out.append(ex)
        return out[:_MAX_IDS_PER_ROW]

    def _retry_or_give_up(self, ticker: str, reason: str) -> None:
        ent = self._pending.get(ticker)
        if ent is None:
            return
        ent["attempts"] += 1
        ent["reason"] = reason
        if ent["attempts"] >= RETRY_ATTEMPTS:
            gap = self._gap(ticker)
            self._leave(ticker)
            if ent["rows"] == 0 and gap > _EPS and reason != "write_failed":
                self._unknown(ticker, ent)
        else:
            ent["due"] = self._mono() + RETRY_EVERY_S

    def _unknown(self, ticker, ent, execs=()) -> bool:
        via = "reconnect" if ent["reconnect"] else "position_event"
        return self._row(ticker, "unknown", self._still_held(ticker), via, execs,
                         reason=ent["reason"])

    def process_pending(self, ib) -> None:
        """One pass: one execution read and at most one order read, shared by
        every due ticker. A lost connection stops the pass and the remaining
        tickers stay pending."""
        now = self._mono()
        due = [t for t, e in self._pending.items() if e["due"] <= now]
        if not due:
            return
        try:
            fills = self._read_executions(ib)
        except TimeoutError as e:
            self._count_error("execution read", e)
            for t in due:
                self._retry_or_give_up(t, "read_failed")
            return
        except ConnectionError as e:
            self._count_error("execution read", e)
            return
        except Exception as e:
            self._count_error("execution read", e)
            for t in due:
                self._retry_or_give_up(t, "read_failed")
            return
        retried: set = set()
        maps = None
        for ticker in due:
            ent = self._pending.get(ticker)
            if ent is None:
                continue
            if not ib.isConnected():
                return
            if self.keepalive is not None and not self.keepalive():
                return
            try:
                sells = self._new_sells(fills, ticker, ent["since"])
                if not sells:
                    if self._gap(ticker) <= _EPS:
                        self._leave(ticker)
                    else:
                        retried.add(ticker)
                        self._retry_or_give_up(ticker, "no_execution")
                    continue
                if maps is None:
                    try:
                        maps = self._order_maps(ib)
                    except TimeoutError as e:
                        # these reads share one fixed request key; drop the
                        # session so a late reply can't end the next read
                        # early. Pending tickers stay; the loop reconnects.
                        self._count_error("order read", e)
                        try:
                            ib.disconnect()
                        except Exception:
                            pass
                        for t in due:
                            if t not in retried:
                                self._retry_or_give_up(t, "read_failed")
                        return
                    except ConnectionError as e:
                        self._count_error("order read", e)
                        return
                self._record(ticker, ent, sells, maps)
            except Exception as e:
                self._count_error("pending handler", e)
                self._leave(ticker)

    def _record(self, ticker, ent, sells, maps) -> None:
        by_perm, by_oid = maps
        orders = []
        for ex in sells:
            perm = int(getattr(ex, "permId", 0) or 0)
            o = by_perm.get(perm) if perm else None
            if o is None and getattr(ex, "orderId", 0):
                o = by_oid.get((getattr(ex, "clientId", None), ex.orderId))
            orders.append(o)
        known = [o for o in orders if o is not None]
        if not known:
            cls, reason = "unknown", "no_order_match"
        else:
            kinds = {_is_stop(o) for o in known}
            cls = ("mixed" if len(kinds) == 2 else
                   "stop_order" if True in kinds else "non_stop_sell")
            reason = None
        shares = sum(float(getattr(ex, "shares", 0) or 0) for ex in sells)
        held = ent["held_before"]
        ratio = round(min(shares / held, 1.0), 4) if held and held > 0 else None
        via = "reconnect" if ent["reconnect"] else "position_event"
        if self._row(ticker, cls, self._still_held(ticker), via, sells, known,
                     reason=reason, ratio=ratio):
            for ex in sells:
                self._remember(ex.execId)
            self._explained[ticker] = self._explained.get(ticker, 0.0) + shares
            ent["rows"] += 1
            if self._gap(ticker) <= _EPS:
                self._leave(ticker)
            else:
                self._retry_or_give_up(ticker, "no_execution")
        else:
            # The DB write failed (log_activity_direct spilled it): retry, but
            # sells were found, so no unknown row on give-up (final review F4).
            self._retry_or_give_up(ticker, "write_failed")


def attach(ib, recorder: StopFillRecorder) -> None:
    ib.positionEvent += recorder.on_position
    ib.errorEvent += recorder.on_error
    if recorder._exec_details:
        ib.execDetailsEvent += recorder.on_exec_details


def _default_lock():
    import os
    import redis
    r = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                             socket_timeout=5, socket_connect_timeout=5)
    return r.lock(LOCK_KEY, timeout=LOCK_TTL_S, thread_local=False)


class _Instance:
    """Holds the single-instance lock; renews it. A failed renewal first
    checks whether the lock is still ours, then tries to take it again; only
    if both fail is it "not ours"."""

    def __init__(self, lock):
        self._lock, self.held = lock, False

    def ensure(self) -> bool:
        try:
            if self.held:
                try:
                    self._lock.extend(LOCK_TTL_S, replace_ttl=True)
                    return True
                except Exception:
                    try:
                        if self._lock.owned():
                            return True
                    except Exception:
                        pass
                    self.held = bool(self._lock.acquire(blocking=False))
                    return self.held
            self.held = bool(self._lock.acquire(blocking=False))
        except Exception as e:
            self.held = False
            log.warning(f"stop fill lock unavailable: {type(e).__name__}")
        return self.held

    def release(self) -> None:
        if self.held:
            try:
                self._lock.release()
            except Exception:
                pass
            self.held = False


def _heartbeat(ib) -> None:
    import asyncio
    import ib_async
    ib_async.util.run(asyncio.wait_for(ib.reqCurrentTimeAsync(), timeout=HEARTBEAT_TIMEOUT_S))


def run(ib_factory=None, sleep=time.sleep, max_loops=None, recorder=None, lock=None,
        monotonic=time.monotonic) -> StopFillRecorder:
    """Take the lock, connect, keep the loop running, reconnect with backoff.
    max_loops is for tests. Returns the recorder."""
    import ib_async
    if ib_factory is None:
        ib_factory = ib_async.IB
    recorder = recorder or StopFillRecorder()
    inst = _Instance(lock if lock is not None else _default_lock())
    recorder.keepalive = inst.ensure
    ib = ib_factory()
    attach(ib, recorder)
    backoff, loops = 5, 0
    last_hb = last_summary = monotonic()
    lock_lost_at = None
    try:
        while max_loops is None or loops < max_loops:
            loops += 1
            if not inst.ensure():
                if lock_lost_at is None:
                    lock_lost_at = monotonic()
                    log.warning("stop fill listener: single-instance lock not held; "
                                "disconnected, retrying every 30 s")
                if ib.isConnected():
                    ib.disconnect()
                sleep(30)
                continue
            if lock_lost_at is not None:
                if monotonic() - lock_lost_at > LOCK_TTL_S:
                    # another instance may have taken over meanwhile: start
                    # from a fresh baseline instead of re-recording its work
                    recorder.reset()
                    if ib.isConnected():
                        ib.disconnect()
                lock_lost_at = None
            try:
                if ib.isConnected() and recorder.force_reconnect:
                    log.warning("stop fill listener: forced reconnect (connectivity recovery "
                                "or a loss with no recovery code)")
                    ib.disconnect()
                recorder.force_reconnect = False
                if not ib.isConnected():
                    recorder.begin_sync()
                    try:
                        # readonly=True is client-side only (see the module
                        # docstring); StartupFetchNONE skips the account
                        # updates and the execution replay.
                        ib.connect(config.IB_HOST, config.IB_PORT,
                                   clientId=config.STOP_FILL_LISTENER_CLIENT_ID,
                                   readonly=True, timeout=10, raiseSyncErrors=True,
                                   fetchFields=ib_async.StartupFetchNONE)
                    except BaseException:
                        recorder.abort_sync()
                        raise
                    recorder.end_sync(ib)
                    last_hb = monotonic()
                    log.info("stop fill listener connected")
                    backoff = 5
                ib.sleep(1)  # runs the event loop so events are processed
                if ib.isConnected() and monotonic() - last_hb >= HEARTBEAT_EVERY_S:
                    last_hb = monotonic()
                    try:
                        _heartbeat(ib)
                        recorder.touch()
                    except Exception as e:
                        recorder.heartbeats_failed += 1
                        log.warning(f"stop fill heartbeat failed: {type(e).__name__}; reconnecting")
                        ib.disconnect()
                        continue
                recorder.process_pending(ib)
                if monotonic() - last_summary >= SUMMARY_EVERY_S:
                    last_summary = monotonic()
                    log.info(recorder.summary())
            except Exception as e:
                log.warning(f"stop fill listener connection problem: {type(e).__name__}; "
                            f"retry in {backoff}s")
                sleep(backoff)
                backoff = min(backoff * 2, 300)
    finally:
        try:
            if ib.isConnected():
                ib.disconnect()
        except Exception:
            pass
        inst.release()
    return recorder


def _on_sigterm(*_):
    raise SystemExit(0)


def main() -> int:
    if not config.STOP_FILL_LISTENER_ENABLED:
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(name)s %(levelname)s %(message)s")
        log.info("stop fill listener disabled; exiting")
        return 0
    import signal
    # SUPABASE_PORT / DB_MAXCONN defaults are set at module top, before config
    # loads .env (see there).
    signal.signal(signal.SIGTERM, _on_sigterm)
    setup_logging()
    run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
