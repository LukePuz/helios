"""
Celery async task definitions.
Each ingestion source runs as a periodic Celery beat task,
firing events into the agent pipeline without blocking the main thread.

Requires Redis running locally (via Docker):
  docker run -d -p 6379:6379 redis:alpine

Start worker:   celery -A tasks worker --loglevel=info --pool=solo
Start scheduler: celery -A tasks beat --loglevel=info
"""

import json
import logging
import os
from pathlib import Path
from typing import NamedTuple

from celery import Celery
from celery.exceptions import SoftTimeLimitExceeded
from celery.schedules import crontab

import log_redaction
import stop_lock
from stop_lock import locked_by_ticker, ticker_lock

log_redaction.install()  # bot token / account id out of every worker log
from dotenv import load_dotenv

load_dotenv(dotenv_path=Path(__file__).parent / ".env")

log = logging.getLogger(__name__)

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

app = Celery("helios", broker=REDIS_URL, backend=REDIS_URL)

app.conf.update(
    task_serializer        = "json",
    accept_content         = ["json"],
    result_serializer      = "json",
    timezone               = "America/New_York",
    enable_utc             = True,
    task_track_started     = True,
    worker_prefetch_multiplier = 1,  # one task at a time — model inference is heavy
    # Two-lane queue architecture. Everything defaults to "ops" (fast I/O:
    # pollers, snapshots, stop checks); LLM analysis is dispatched explicitly
    # to the llm_p* queues and consumed by a dedicated single-concurrency
    # worker so a 3-minute 72B call can never starve stop monitoring again.
    task_default_queue     = "ops",
    # "sorted" makes a worker consuming multiple queues drain them in name
    # order — llm_p0 (events touching currently-held tickers) strictly before
    # llm_p1 (everything else). The names are chosen to sort that way.
    #
    # visibility_timeout: incident 2026-07-30 -- tasks.retry_deferred_entry is
    # scheduled with an eta up to several days out (a Friday-evening deferral
    # retries at Monday's open). Celery's Redis transport tracks a delivered-
    # but-not-yet-executed eta task as "unacked" the whole time it's waiting
    # in the worker's internal timer, regardless of task_acks_late -- if
    # visibility_timeout (default 3600s/1h) elapses before the eta arrives,
    # Redis assumes the message was lost and redelivers it. With the 1h
    # default, an evening deferral got redelivered roughly once an hour
    # overnight, so by market open several duplicate copies of the same
    # approval fired back-to-back (5+ redundant "ORDER ABORTED" alerts for
    # one ticker, and a real risk of two copies executing concurrently).
    # Set well past the longest eta this app schedules (next_market_open()
    # across a weekend), with margin for a long weekend/holiday.
    broker_transport_options = {
        "queue_order_strategy": "sorted",
        "visibility_timeout": 6 * 24 * 3600,
    },
)

# LLM analysis queues — see task_default_queue comment above.
LLM_QUEUE_HELD     = "llm_p0"   # events about tickers we already hold — front of the line
LLM_QUEUE_BULK     = "llm_p1"   # scanner candidates and non-held-ticker events
# Chat-requested "analyze TICKER for me" research (see agents.crew.research_
# ticker) — always last: a curiosity question must never delay analysis of
# anything actually held or an organic news-driven idea. Name sorts after
# llm_p1 under queue_order_strategy=sorted above, same worker/concurrency.
LLM_QUEUE_RESEARCH = "llm_p2"
# Shadow re-draws (agents/verdict_vote.py, config.VERDICT_VOTE_SHADOW_ENABLED):
# sorts after llm_p2, so the llm worker takes one only when p0..p2 are empty.
# Nothing is sent here while the switch is off. Not named LLM_QUEUE_*: those
# are the live lanes, which the shadow gates and the draws themselves wait on.
SHADOW_LLM_QUEUE = "llm_p3"

# External-data pollers (EDGAR, options flow, macro, arXiv, congressional,
# insider, analyst ratings, news, fundamentals, price history) get their own
# queue/worker, separate from "ops" — added 2026-08-18 after poll_edgar was
# found taking 28-31 minutes per run (SEC's servers degraded, "Read timed
# out" on nearly every request) while sharing ops's 3 workers with
# check_portfolio_drawdown, take_portfolio_snapshot, reconcile_stop_orders,
# and auto_expire_approvals. With prefetch=1, one worker stuck 30 minutes on
# a slow EDGAR poll is a third of ops's capacity gone; several of these
# tasks piling up at once backed the whole queue up past every other
# scheduled task's `expires`, which Celery just silently drops rather than
# running late -- 752 "Discarding revoked task" events in a single day,
# spanning task types with no ingestion involvement at all (check_ollama_
# gpu_health, check_portfolio_drawdown, auto_expire_approvals among them).
# The visible symptom was hourly repeat Telegram alerts from
# check_ingestion_health ("options_flow: last success 48min ago, expected
# <15min") that never resolved, because poll_options_flow itself kept
# getting starved the same way. Same fix shape as the llm_p*/screen split
# below: an unreliable external data source must never be able to starve
# safety-critical or fast local tasks just by sharing a worker pool.
INGESTION_QUEUE = "ingestion"

# Screening (7B, CPU-forced) gets its own queue/worker, separate from the
# llm_p* queues (72B, GPU-bound) — added 2026-07-16 after a busy news day
# backed llm_p1 up past 700 items. Before this, screen+analyze ran as one
# task on the single-concurrency llm worker, so a quick reject still had
# to wait behind however many ~170s analyses were already ahead of it in
# queue — the screening *verdict* was as backed up as the analysis itself.
# Now only genuine survivors (tasks.screen_event -> tasks.deep_analyze_event)
# ever reach llm_p0/llm_p1; screening runs at its own concurrency and never
# waits on the 72B stage.
SCREEN_QUEUE = "screen"
# Events on held tickers when config.SCREEN_HELD_PRIORITY_ENABLED is on
# (_dispatch_event). The screen worker consumes "held_screen,screen"; under
# queue_order_strategy "sorted" the held queue drains first.
SCREEN_QUEUE_HELD = "held_screen"
SCREEN_EVENT_EXPIRES_SECONDS = 2 * 3600

# An event analyzed hours late is analyzing a stale market — discard instead.
LLM_EVENT_EXPIRES_SECONDS = 4 * 3600

# ── Order lifecycle (the ONE clientId that ever touches a stop order) ──────────
# 2026-08-11: MRVL/SNDK/VRT/ORCL/DDOG were all the same root cause. A stop got
# PLACED under whichever process handled the entry (celery_llm_worker,
# clientId=20, or main.py's Telegram path, clientId=1), but every LATER touch
# — trailing-stop conversion, orphan cleanup, a manual sell's pre-cancel — ran
# from celery_worker's ops pool (clientId 10/11/12, whichever of its 3 forks
# happened to pick up the task). IBKR silently ignores a cancel/modify from a
# clientId that didn't place the order, so that mismatch is guaranteed, not
# intermittent, for every stop this system has ever placed. Confirmed live
# that clientId=0's documented "master client" status does not actually grant
# cancel rights over another client's order in this account/TWS config either
# — the cancel *looked* to succeed locally but a neutral third connection
# showed the order still resting at the broker afterward, the same
# looks-cancelled-isn't shape ibkr.cancel_order was hardened against for the
# MRVL incident.
#
# Fix: exactly one process (celery_orders_worker, IB_CLIENT_ID=30, -c 1 so
# that base is never fork-offset) is allowed to place or cancel a stop.
# Everything else calls the three functions below instead of ibkr.py's
# placement/cancel functions directly. Each checks whether it's ALREADY
# running inside that one process (cheap: just the env var process_manager.py
# sets for it) — if so, call the broker directly; if not, dispatch a task to
# the "orders" queue and wait for the result. The direct-call branch also
# means celery_orders_worker's own tasks never call back into themselves.
from celery.signals import (beat_init, task_failure, task_postrun, task_prerun, task_revoked,
                            worker_init, worker_process_init, worker_process_shutdown, worker_ready)


def _boot_service_name(sender) -> str:
    """'celery:<node name before @>' for a worker (ops, llm, orders...), so
    the host name isn't recorded."""
    hostname = getattr(sender, "hostname", None) or ""
    return f"celery:{hostname.split('@')[0] or 'worker'}"


@worker_init.connect
def _pin_code_stamp(sender=None, **_):
    """Import the analyst (which reads the commit stamp) in the worker's
    parent at boot, before the pool forks, so the stamp and the analyst code
    come from the files present at start, not whatever is on disk at the
    first analysis (professor M75 a). Then write the boot row (M181)."""
    try:
        import agents.analyst  # noqa: F401
    except Exception as e:
        log.warning(f"could not pre-import agents.analyst at worker start: {e}")
        return
    try:
        agents.analyst.record_boot(_boot_service_name(sender))
    except Exception as e:
        log.warning(f"boot row not written: {e}")


@worker_init.connect
def _instrument_source_health(sender=None, **_):
    """Source health (record only): wrap the Polygon and FRED fetchers in the
    worker's parent before the pool forks, so each child notes their calls
    (ingestion/source_health.instrument; the wrapped modules' source, which
    brief_template_full_sha hashes, stays as it is). Never raises."""
    try:
        from ingestion import source_health
        source_health.instrument()
    except Exception as e:
        log.warning(f"source health instrument failed: {type(e).__name__}: {e}")
    # FRED: one retry after a 5xx, also from outside ingestion/macro.py
    # (ingestion/fred_retry.py). Independent of the source-health switch.
    try:
        from ingestion import fred_retry
        fred_retry.install()
    except Exception as e:
        log.warning(f"FRED retry install failed: {type(e).__name__}: {e}")


@worker_process_shutdown.connect
def _drain_on_child_exit(**_):
    """A pool child exits through os._exit, which skips atexit, so its
    queued activity rows (stop_lock_skipped and the other queued writes)
    were dropped at a stop (audit 2026-11-08 15:08 #6). Drain them here, in
    the child, before it exits. Never raises."""
    # The news-timeline thread first: its jobs queue their rows on the
    # activity writer, so draining that first would drop rows queued after.
    # Only in a child that used it (no import otherwise).
    try:
        import sys
        nt = sys.modules.get("agents.news_timeline")
        if nt is not None:
            nt.drain_now()
    except Exception as e:
        log.debug(f"news timeline drain at child exit failed: {e}")
    try:
        import db
        db.drain_activity_queue_now()
    except Exception as e:
        log.debug(f"activity drain at child exit failed: {e}")
    try:
        import sys
        cl = sys.modules.get("agents.commit_log")
        if cl is not None:
            cl.drain_now()
    except Exception as e:
        log.debug(f"commit log drain at child exit failed: {e}")
    try:
        import ibkr
        ibkr.drain_commission_queue()
    except Exception as e:
        log.debug(f"commission drain at child exit failed: {e}")
    try:
        import sys
        ib = sys.modules.get("ibkr")
        if ib is not None:
            ib.drain_ib_link_guard_queue()
    except Exception as e:
        log.debug(f"link guard drain at child exit failed: {e}")


@worker_process_init.connect
def _cap_torch_threads(**_):
    """In each pool child: cap torch's intra-op threads at
    config.TORCH_WORKER_THREADS (torch_threads.cap: now if torch is already
    imported, else when the child first imports it). Never raises, so a
    child always starts."""
    try:
        import config
        import torch_threads
        res = torch_threads.cap(getattr(config, "TORCH_WORKER_THREADS", 0))
        log.debug(f"torch thread cap: {res}")
    except Exception as e:
        log.warning(f"torch thread cap not set: {type(e).__name__}: {e}")


@beat_init.connect
def _record_beat_boot(**_):
    """The beat scheduler's boot row (M181)."""
    try:
        import agents.analyst
        agents.analyst.record_boot("celery:beat")
    except Exception as e:
        log.warning(f"beat boot row not written: {e}")


ORDERS_QUEUE = "orders"
_ORDERS_WORKER_CLIENT_ID = "30"


def _is_orders_worker() -> bool:
    return os.getenv("IB_CLIENT_ID") == _ORDERS_WORKER_CLIENT_ID


# Every broker task takes the caller's deadline (epoch seconds) and refuses
# to act once it has passed, so a request the caller has given up on can't
# act afterwards. The caller then waits on the task's real result instead
# of guessing from open orders (professor C21/C22, 2026-10-29: a slow cancel
# judged "failed" from a 5 s open-orders check still ran later and left the
# position naked; matching on qty/price could adopt a stuck old stop).
class OrdersCallExpired(Exception):
    """The orders worker refused the request: it arrived after its deadline,
    so nothing was sent to the broker."""


class OrdersCallUnknown(Exception):
    """No result from the orders worker even after the extra wait: the broker
    call may or may not have happened."""


class OrdersCallFailed(Exception):
    """The broker call raised on the orders worker, which sent back what it
    knew before the raise (manage_cancel_stop_orders_for with stuck_out).
    error_type: the worker's exception class name."""

    def __init__(self, error: str):
        super().__init__(error)
        self.error_type = str(error).split(":", 1)[0] or "Exception"


_EXPIRED = {"_expired": True}


def _past(deadline) -> bool:
    import time
    return deadline is not None and time.time() > deadline


_STARTED_KEY = "helios:orders:started:{}"


def _mark_started(task) -> bool:
    """Record that the orders worker picked this request up. Written before
    the deadline check, so a missing marker after the deadline means the
    worker never touched it and will refuse it when it does (A0253-9).
    Returns False if it can't be written; the task then refuses, since a
    lost reply would otherwise read as "never started" (professor M68)."""
    try:
        import stop_lock
        stop_lock._redis().set(_STARTED_KEY.format(task.request.id), "1", ex=900)
        return True
    except Exception as e:
        log.error(f"{task.name}: could not write started marker, refusing: {e}")
        return False


def _was_started(task_id: str) -> bool | None:
    """True/False from the started marker; None if Redis can't be read."""
    try:
        import stop_lock
        return bool(stop_lock._redis().exists(_STARTED_KEY.format(task_id)))
    except Exception:
        return None


@app.task(name="tasks._broker_place_stop_order", bind=True, max_retries=1)
def _broker_place_stop_order(self, ticker: str, qty: float, stop_price: float,
                             deadline: float | None = None,
                             market_price: float | None = None) -> dict:
    if not _mark_started(self) or _past(deadline):
        return _EXPIRED
    import ibkr
    if market_price is None:
        return ibkr.place_stop_order(ticker, qty, stop_price)
    return ibkr.place_stop_order(ticker, qty, stop_price, market_price=market_price)


@app.task(name="tasks._broker_cancel_stop_orders_for", bind=True, max_retries=1)
def _broker_cancel_stop_orders_for(self, ticker: str, deadline: float | None = None,
                                   detail: bool = False):
    """detail: {"confirmed": count, "stuck": [orderId, status] for each stop
    that did not cancel} instead of the count (manage_cancel_stop_orders_for's
    stuck_out; JSON turns ibkr's tuples into lists). When the cancel raises,
    {"confirmed": None, "stuck": what it filled before the raise, "error":
    "<type>: <message>"}, so a stop that FILLED before the raise is not lost
    in transit; the caller raises from it."""
    if not _mark_started(self) or _past(deadline):
        return _EXPIRED
    import ibkr
    if not detail:
        return ibkr.cancel_stop_orders_for(ticker)
    stuck: list = []
    try:
        confirmed = ibkr.cancel_stop_orders_for(ticker, stuck_out=stuck)
    except Exception as e:
        return {"confirmed": None, "stuck": stuck, "error": f"{type(e).__name__}: {e}"}
    return {"confirmed": confirmed, "stuck": stuck}


@app.task(name="tasks._broker_cancel_order", bind=True, max_retries=1)
def _broker_cancel_order(self, order_id: int, deadline: float | None = None,
                         symbol: str | None = None, perm_id: int | None = None):
    if not _mark_started(self) or _past(deadline):
        return _EXPIRED
    import ibkr
    match = {k: v for k, v in (("symbol", symbol), ("perm_id", perm_id)) if v}
    return ibkr.cancel_order(order_id, **match)


@app.task(name="tasks._broker_place_trailing_stop_order", bind=True, max_retries=1)
def _broker_place_trailing_stop_order(self, ticker: str, qty: float,
                                       trail_amount: float | None = None,
                                       trail_percent: float | None = None,
                                       deadline: float | None = None) -> dict:
    if not _mark_started(self) or _past(deadline):
        return _EXPIRED
    import ibkr
    return ibkr.place_trailing_stop_order(ticker, qty, trail_amount=trail_amount,
                                           trail_percent=trail_percent)


# How long past its own timeout a caller keeps waiting for a broker task it
# has already handed off. The task can't start after the deadline, so this
# only covers one that started in time and is still running (a slow cancel:
# 5 s polls per order plus reconnect backoff).
_ORDERS_EXTRA_WAIT_S = 120


def _orders_call(task, args, kwargs=None, timeout: int = 30):
    """Run a broker task on the orders worker and return its real result.
    Raises OrdersCallExpired if it was refused for arriving late (nothing
    sent), OrdersCallUnknown if no result came even after the extra wait."""
    import time
    from celery.exceptions import TaskRevokedError
    from celery.exceptions import TimeoutError as CeleryTimeout
    from celery.result import allow_join_result
    deadline = time.time() + timeout
    with allow_join_result():
        res = task.apply_async(args=args, kwargs={**(kwargs or {}), "deadline": deadline},
                               queue=ORDERS_QUEUE, expires=timeout)
        try:
            try:
                out = res.get(timeout=timeout)
            except CeleryTimeout:
                log.warning(f"{task.name}: no reply in {timeout}s; waiting for the result")
                out = res.get(timeout=_ORDERS_EXTRA_WAIT_S)
        except TaskRevokedError as e:
            raise OrdersCallExpired(f"{task.name} expired before it ran") from e
        except CeleryTimeout as e:
            # Never picked up (the worker was busy) is not "maybe sent": it
            # will be refused when the worker reaches it (A0253-9).
            if _was_started(res.id) is False and getattr(res, "state", None) == "PENDING":
                raise OrdersCallExpired(f"{task.name} never started (orders worker busy); "
                                        f"nothing sent") from e
            raise OrdersCallUnknown(f"{task.name}: no result after "
                                    f"{timeout + _ORDERS_EXTRA_WAIT_S}s") from e
    if out == _EXPIRED:
        raise OrdersCallExpired(f"{task.name} reached the worker after its deadline")
    return out


# Order states that are no longer protecting anything (ib_async OrderStatus).
# PendingCancel is NOT one of them: IBKR can reject the cancel and the stop
# reverts to working minutes later (MRVL 08-04, ibkr.cancel_order), so it
# still counts as resting for every "safe to sell / place?" check (audit
# 02:53, A0253-1).
_NOT_WORKING = {"Cancelled", "ApiCancelled", "Inactive", "Filled"}


def _resting_sell_stops(ticker: str, types=("STP", "STP LMT", "TRAIL"),
                        **read_kw) -> list[dict]:
    """Working SELL stops for ticker, with qty = the unfilled remainder
    (professor M64: totalQuantity counted part-filled, cancelling and
    inactive stops as coverage). read_kw (timeout, reconnect) go to
    ibkr.get_open_orders; none: the usual read."""
    import ibkr
    orders = ibkr.get_open_orders(**read_kw) if read_kw else ibkr.get_open_orders()
    return [o for o in _working_sell_stops(orders, types) if o["ticker"] == ticker]


def _working_mkt_sell_qty(open_orders: list[dict], ticker: str) -> float:
    """Unfilled shares of working market SELLs for ticker. Those shares are
    already being sold, so a stop sized for them as well would short once
    both fill (professor M129; same rule as the backstop, 44b889a)."""
    return sum(float(o["qty"]) for o in _working_sell_stops(open_orders, ("MKT",)) if o["ticker"] == ticker)


def _working_sell_stops(open_orders: list[dict], types=("STP", "STP LMT", "TRAIL")) -> list[dict]:
    """The one coverage definition: SELL stops not in a dead state, with
    qty = the unfilled remainder. Shared by _resting_sell_stops and
    reconcile_stop_orders sections 2b and 3 (audit 02:53, A0253-6)."""
    out = []
    for o in open_orders:
        if (o["action"] != "SELL" or o["order_type"] not in types
                or o.get("status") in _NOT_WORKING):
            continue
        rem = o.get("remaining")
        out.append({**o, "qty": float(rem) if rem not in (None, 0) else float(o["qty"])})
    return out


def manage_stop_place(ticker: str, qty: float, stop_price: float, timeout: int = 30,
                      market_price: float | None = None) -> dict:
    """Place a protective stop — see the module-level comment above for why
    this exists instead of calling ibkr.place_stop_order directly. Every
    caller anywhere in the codebase should go through this, including code
    that happens to already be running in the orders worker (that branch is
    just a direct call, essentially free) — the point is there being exactly
    one way to do this, so a future direct ibkr.place_stop_order call can't
    quietly reintroduce the bug.

    A fixed STP replaces any native TRAIL the position had (callers cancel
    stops first), so trailing_active is cleared: check_trailing_stops then
    re-arms the trail on its next run if the gain still qualifies. Before
    2026-10-28 a partial sale, TRIM or failed-sell restore left the flag TRUE
    and the trail never came back (limitations audit 12:53, finding 3).
    Callers that convert to a trail set it again via update_trailing_stop.
    market_price: the last price where the caller has it, so the tick
    round-up in ibkr.place_stop_order can't reach the market."""
    stop_lock.assert_held(ticker)  # professor M69
    mp = {"market_price": market_price} if market_price else {}
    if _is_orders_worker():
        import ibkr
        result = ibkr.place_stop_order(ticker, qty, stop_price, **mp)
    else:
        result = _orders_call(_broker_place_stop_order, [ticker, qty, stop_price], mp or None,
                              timeout=timeout)
    try:
        import db
        db.clear_trailing_active(ticker)
    except Exception as e:
        log.warning(f"[{ticker}] could not clear trailing_active after a fixed stop: {e}")
    return result


def manage_cancel_stop_orders_for(ticker: str, timeout: int = 30,
                                  stuck_out: list | None = None) -> int:
    """Cancel all resting stop orders for a ticker — see manage_stop_place.
    stuck_out (optional list): filled with (orderId, status) for each stop
    that did not cancel, or cancelled after a part fill ("Filled")
    (ibkr.cancel_stop_orders_for); through the orders
    worker each pair arrives as a list, and a worker from before the
    statuses sends bare orderIds (execution._stuck_pairs reads all three).
    A cancel that raised on the worker raises OrdersCallFailed here, after
    stuck_out is filled (in the worker itself ibkr's own exception, also
    after)."""
    stop_lock.assert_held(ticker)  # professor M69
    if _is_orders_worker():
        import ibkr
        if stuck_out is None:
            return ibkr.cancel_stop_orders_for(ticker)
        return ibkr.cancel_stop_orders_for(ticker, stuck_out=stuck_out)
    if stuck_out is None:
        return _orders_call(_broker_cancel_stop_orders_for, [ticker], timeout=timeout)
    out = _orders_call(_broker_cancel_stop_orders_for, [ticker], {"detail": True}, timeout=timeout)
    stuck_out[:] = out.get("stuck") or []
    if out.get("error"):
        raise OrdersCallFailed(out["error"])   # after stuck_out, as ibkr does in process
    return out["confirmed"]


def manage_place_trailing_stop(ticker: str, qty: float, trail_amount: float | None = None,
                               trail_percent: float | None = None, timeout: int = 30) -> dict:
    """Place a native TRAIL stop (the trailing-stop conversion path) — see
    manage_stop_place. Exactly one of trail_amount/trail_percent, matching
    ibkr.place_trailing_stop_order's own contract."""
    stop_lock.assert_held(ticker)  # professor M69
    if _is_orders_worker():
        import ibkr
        return ibkr.place_trailing_stop_order(ticker, qty, trail_amount=trail_amount,
                                               trail_percent=trail_percent)
    return _orders_call(_broker_place_trailing_stop_order, [ticker, qty],
                        {"trail_amount": trail_amount, "trail_percent": trail_percent},
                        timeout=timeout)


def manage_cancel_order(order_id: int, timeout: int = 30, symbol: str | None = None,
                        perm_id: int | None = None) -> bool:
    """Cancel a specific order by id — see manage_stop_place. Also used for
    the stale-market-BUY-order cleanup at startup (main.py), not just stops:
    the same ownership rule applies to any order type, not only STP.
    symbol / perm_id: when given, ibkr.cancel_order refuses an order with
    this id on another ticker or with another permId (orderIds repeat
    across clientIds). Sent as keywords only when set, so a message without
    them still matches the worker task."""
    match = {k: v for k, v in (("symbol", symbol), ("perm_id", perm_id)) if v}
    if _is_orders_worker():
        import ibkr
        return ibkr.cancel_order(order_id, **match)
    return _orders_call(_broker_cancel_order, [order_id], match or None, timeout=timeout)


# ── Periodic schedule ─────────────────────────────────────────────────────────
# Every entry carries "expires": a task not picked up within that window is
# discarded by the worker instead of executed late. Interval tasks expire
# after one interval (running a 4-hour-old portfolio snapshot after fresher
# ones is pure waste — this is what let the queue back up 296 deep on
# 2026-07-15). Daily/weekly tasks get generous expiries sized to the
# machine's sleep window (stack down 19:00→05:00 weekdays, all weekend), so
# beat's catch-up send on wake still executes rather than being discarded.
app.conf.beat_schedule = {
    # Market regime — daily at 9:30 AM ET (market open). It gates the day's
    # sizing multiplier. Price/volume only, no LLM call, so it runs on ops
    # rather than waiting for (and holding) the single llm slot (audit
    # 2026-11-05-0325 #11).
    "assess-regime": {
        "task":     "tasks.assess_regime_daily",
        "schedule": crontab(hour=9, minute=30, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 6 * 3600},
    },
    # Daily scanner — 9:35 AM ET (5 min after regime). The scan itself is
    # fast (ops); it enqueues analyze_candidates onto the llm lane.
    # Drop watch (Luke 11-08): shadow rows only unless DIP_REVIEW_ENABLED.
    "dip-watch": {
        "task":     "tasks.dip_watch",
        "schedule": crontab(hour="10,12,13,15", minute="30", day_of_week="mon-fri"),
        # Ingestion, not ops: one blocking yfinance batch for ~80 names.
        "options":  {"queue": INGESTION_QUEUE, "expires": 1800},
    },
    # Log-only: held names that moved 5%+ close to close today (audit
    # 2026-11-05-0525 #4). After the close so today's daily bar is final.
    "held-move-shadow": {
        "task":     "tasks.held_move_shadow",
        "schedule": crontab(hour=16, minute=20, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 2 * 3600},
    },
    # Log-only: each held position's exit frame (peak since entry, giveback,
    # distance to the trail arm and the stop) after the close (audit
    # 2026-11-07 11:07 #1). Reads the cached daily bars, so it runs after
    # refresh-price-history (16:45; finishes about 17:08-17:15) (professor 66h).
    "position-exit-frame": {
        "task":     "tasks.position_exit_frame",
        "schedule": crontab(hour=17, minute=30, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 2 * 3600},
    },
    # Log-only: one row per ET day of screener pass counts by source, tier,
    # held and prompt version, for the days not yet written (audit
    # 2026-11-07 15:07 #1). After the close, off the 05:00 boot window
    # (professor 66u); days through yesterday, so Monday covers the weekend.
    # Log-only: the trade ledger's net shares per ticker against the broker,
    # the stop records and the open outcomes (audit 2026-11-07 17:17 #3).
    # After the exit frame, before the evening stop.
    # Log-only: a post-boot check that the code that booted is the code on
    # disk and that screens and verdicts have happened since 05:00 (audit
    # 2026-11-07 19:07 #6). Never touches the boot itself.
    "pre-open-readiness": {
        "task":     "tasks.pre_open_readiness",
        "schedule": crontab(hour=8, minute=45, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 1800},
    },
    "post-boot-canary": {
        "task":     "tasks.post_boot_canary",
        "schedule": crontab(hour=10, minute=30, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 3600},
    },
    "ledger-reconcile": {
        "task":     "tasks.ledger_reconcile",
        "schedule": crontab(hour=17, minute=45, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 3600},
    },
    # Log-only: new items per ingestion source per ET day against the prior
    # weekdays, flagging a source whose yield collapsed (audit 2026-11-07
    # 17:17 #6). ingestion_health only keeps the last poll.
    "source-yield": {
        "task":     "tasks.source_yield",
        "schedule": crontab(hour=18, minute=20, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 3 * 3600},
    },
    # Yield watch: a source at 0, or far under its own non-zero baseline,
    # for consecutive sessions alerts once per source per day (config
    # FEED_HEALTH_*). Reads seen_items only; nothing ingested changes.
    "feed-health": {
        "task":     "tasks.feed_health",
        "schedule": crontab(hour=18, minute=40, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 3600},
    },
    "screen-funnel": {
        "task":     "tasks.screen_funnel",
        "schedule": crontab(hour=18, minute=10, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 3 * 3600},
    },
    "daily-scan": {
        "task":     "tasks.run_daily_scan",
        "schedule": crontab(hour=9, minute=35, day_of_week="mon-fri"),
        # Ingestion worker, not ops: the scan is minutes of HTTP/price work
        # and never touches IBKR, so it no longer holds an ops fork the stop
        # and reconcile tasks need (audit 2026-12-07 13:23 #7).
        "options":  {"queue": INGESTION_QUEUE, "expires": 4 * 3600},
    },
    # Full GICS sector map — 9:45 AM ET, after the overall regime/scan.
    # Pure price/volume signals across all 11 sector ETFs, no LLM involved
    # -- cheap enough for ops queue. Gives the "how's the whole market
    # rotating" view the AI/tech-only regime above can't (see
    # assess_market_sector_map's docstring).
    "assess-gics-sector-map": {
        "task":     "tasks.assess_gics_sector_map",
        "schedule": crontab(hour=9, minute=45, day_of_week="mon-fri"),
        "options":  {"expires": 4 * 3600},
    },
    # Watchlist-candidate discovery — weekly, Monday 9:00 AM ET. Scheduled
    # after refresh-sp500-history's Monday 05:00 catch-up (see that entry's
    # comment) so this reads freshly-populated bars, not week-old ones from
    # before the catch-up ran -- now a 4h buffer instead of 15min since the
    # wake moved from 08:45 to 05:00.
    "candidate-scan": {
        "task":     "tasks.run_candidate_scan",
        "schedule": crontab(hour=9, minute=0, day_of_week="mon"),
        # Ingestion worker, as daily-scan above (no IBKR use).
        "options":  {"queue": INGESTION_QUEUE, "expires": 6 * 3600},
    },
    # Position review — reassess already-held positions for TRIM/EXIT/HOLD,
    # independent of whether a new event happens to fire on one. Added
    # 2026-07-25: this was the actual gap behind the system never selling —
    # _route_to_approval's TRIM/EXIT handling already worked correctly,
    # nothing ever triggered it on a schedule (see agents/crew.py's
    # review_all_held_positions docstring). 10:15 AM, after the daily scan,
    # so new-candidate analysis isn't waiting behind it.
    "position-review": {
        "task":     "tasks.review_positions",
        "schedule": crontab(hour=10, minute=15, day_of_week="mon-fri"),
        "options":  {"queue": LLM_QUEUE_HELD, "expires": 6 * 3600},
    },
    # Check trailing stops — every 30 min during market hours
    "check-stops": {
        "task":     "tasks.check_trailing_stops",
        "schedule": 1800,
        "options":  {"expires": 1800},
    },
    # Regime-adaptive profit-taking — every 30 min, same cadence as
    # check-stops above (2026-08-29, user request; see config.py's
    # PROFIT_TARGET_PCT_BY_STYLE and risk_manager.check_profit_targets).
    # This is the step that makes that feature actually place live SELL
    # orders on a schedule, not just be present-but-dormant code.
    "check-profit-targets": {
        "task":     "tasks.check_profit_targets",
        "schedule": 1800,
        "options":  {"expires": 1800},
    },
    # SEC filings — every 10 minutes during market hours
    "poll-edgar": {
        "task":     "tasks.poll_edgar",
        "schedule": 600,  # 10 minutes
        "options":  {"queue": INGESTION_QUEUE, "expires": 600},
    },
    # Options flow — every 5 minutes during market hours
    "poll-options": {
        "task":     "tasks.poll_options_flow",
        "schedule": 300,
        "options":  {"queue": INGESTION_QUEUE, "expires": 300},
    },
    # Macro data snapshot — every hour
    # Live ^VIX for verdict provenance (agents.analyst._vix_live_record),
    # fetched here so no Yahoo call or thread sits on the verdict path.
    "cache-live-vix": {
        "task":     "tasks.cache_live_vix",
        "schedule": crontab(minute="*/2", hour="5-18", day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 100},
    },
    "poll-macro": {
        "task":     "tasks.poll_macro",
        "schedule": 3600,
        "options":  {"queue": INGESTION_QUEUE, "expires": 3600},
    },
    # Record only (audit 2026-12-04 01:23 #1, roadmap 04gw): on jobs-report
    # and CPI days, the print's headline FRED series shortly after 08:30 ET
    # into activity_feed (stage macro_print_outcome). No-op on other days.
    "macro-print-outcome": {
        "task":     "tasks.record_macro_print_outcome",
        "schedule": crontab(hour=8, minute="35,50", day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 600},
    },
    # Again at 09:20, writing only if a series was still unreleased (FRED
    # often posts after 08:30; audit 2026-12-04 03:23 #1).
    "macro-print-outcome-late": {
        "task":     "tasks.record_macro_print_outcome",
        "schedule": crontab(hour=9, minute=20, day_of_week="mon-fri"),
        "kwargs":   {"only_if_incomplete": True},
        "options":  {"queue": INGESTION_QUEUE, "expires": 600},
    },
    # Record only (audit 2026-12-04 03:23 #2, roadmap 04gx): the market's
    # +5/+15 min move after a jobs/CPI (08:30) or FOMC (14:00) print.
    "macro-print-reaction-am": {
        "task":     "tasks.record_macro_print_reaction",
        "schedule": crontab(hour=8, minute=50, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 600},
    },
    # FOMC: after the +90 window (14:00 statement, 14:30 press conference).
    "macro-print-reaction-pm": {
        "task":     "tasks.record_macro_print_reaction",
        "schedule": crontab(hour=15, minute=35, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 600},
    },
    # Record only: one-minute prices of the finished trading days.
    "minute-bars": {
        "task":     "tasks.record_minute_bars",
        "schedule": crontab(hour=5, minute=40, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 6 * 3600},
    },
    # Record only: were the day's analyst inputs all dated before the verdict?
    "input-time-check": {
        "task":     "tasks.record_input_times",
        "schedule": crontab(hour=18, minute=45, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 600},
    },
    # Record only: the day's watchlist and its file hash, once per version.
    "watchlist-snapshot": {
        "task":     "tasks.record_watchlist_snapshot",
        "schedule": crontab(hour="5-18", minute=17, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 1800},
    },
    # Scheduled pass over the watchlist (config.UNIVERSE_SWEEP_ENABLED): the
    # first run with a readable broker enqueues the day's names; later runs
    # that day do nothing. 09:20 records what got a verdict.
    "universe-sweep": {
        "task":     "tasks.universe_sweep",
        "schedule": crontab(hour="6-8", minute="0,30", day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 1500},
    },
    "universe-sweep-summary": {
        "task":     "tasks.universe_sweep_summary",
        "schedule": crontab(hour=9, minute=20, day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 3600},
    },
    # Record only (daily_records.py): the day's tradeable-names snapshot and
    # non-finite price-bar line. 10:05 runs only what 09:50 missed.
    "daily-snapshots": {
        "task":     "tasks.record_daily_snapshots",
        "schedule": crontab(hour=9, minute=50, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 600},
    },
    "daily-snapshots-retry": {
        "task":     "tasks.record_daily_snapshots",
        "schedule": crontab(hour=10, minute=5, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 600},
    },
    # arXiv papers — once per day at 9 AM ET
    "poll-arxiv": {
        "task":     "tasks.poll_arxiv",
        "schedule": crontab(hour=9, minute=0),
        "options":  {"queue": INGESTION_QUEUE, "expires": 24 * 3600},
    },
    # Congressional trades — every 6 hours
    "poll-congressional": {
        "task":     "tasks.poll_congressional",
        "schedule": 21600,
        "options":  {"queue": INGESTION_QUEUE, "expires": 21600},
    },
    # Insider trades — every 30 minutes
    "poll-insider": {
        "task":     "tasks.poll_insider",
        "schedule": 1800,
        "options":  {"queue": INGESTION_QUEUE, "expires": 1800},
    },
    # Analyst rating changes (yfinance, free) — every 30 minutes, same
    # cadence as insider (both are "check for something new," not
    # continuous streams).
    "poll-analyst-ratings": {
        "task":     "tasks.poll_analyst_ratings",
        "schedule": 1800,
        "options":  {"queue": INGESTION_QUEUE, "expires": 1800},
    },
    # Portfolio snapshot — every 5 minutes during market hours
    "portfolio-snapshot": {
        "task":     "tasks.take_portfolio_snapshot",
        "schedule": 300,
        "options":  {"expires": 300},
    },
    # Shadow plan level watcher, log-only (audit A2114-4) — every 15 minutes
    "watch-plan-levels": {
        "task":     "tasks.watch_plan_levels",
        "schedule": 900,
        "options":  {"queue": INGESTION_QUEUE, "expires": 900},
    },
    # Flag open outcome rows with no position (professor M111) — weekdays
    # 15:45, while the 5-minute portfolio snapshot is fresh
    "flag-orphan-outcomes": {
        "task":     "tasks.flag_orphan_outcomes",
        "schedule": crontab(hour=15, minute=45, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 3600},
    },
    # Auto-expire stale approval requests — every 30 minutes
    "expire-approvals": {
        "task":     "tasks.auto_expire_approvals",
        "schedule": 1800,
        "options":  {"expires": 1800},
    },
    # Earnings calendar refresh — Monday 8:00 AM ET. Used to fire before
    # the old 08:45 wake and need beat's catch-up; now runs live, 3h after
    # the 05:00 wake.
    "refresh-earnings": {
        "task":     "tasks.refresh_earnings_calendar",
        # Daily: weekly left moved dates stale for days in earnings season (A1453-2).
        "schedule": crontab(hour=8, minute=0, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 24 * 3600},
    },
    # Macro calendar (FOMC/CPI/jobs/election) — weekly is plenty since the
    # underlying schedule is fixed months out; idempotent upsert either way.
    "refresh-macro-calendar": {
        "task":     "tasks.refresh_macro_calendar",
        "schedule": crontab(hour=8, minute=5, day_of_week="mon"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 24 * 3600},
    },
    # Sector earnings-cluster detection — after refresh-earnings (8:00) so
    # this week's per-ticker dates are already fresh.
    "refresh-sector-calendar": {
        "task":     "tasks.refresh_sector_calendar",
        "schedule": crontab(hour=8, minute=15, day_of_week="mon"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 24 * 3600},
    },
    # Catalyst conflicts — weekdays 8:10 AM ET (pre-wake; catch-up on wake)
    "alert-catalyst-conflicts": {
        "task":     "tasks.alert_catalyst_conflicts",
        "schedule": crontab(hour=8, minute=10, day_of_week="mon-fri"),
        "options":  {"expires": 6 * 3600},
    },
    # Portfolio drawdown circuit breaker — every 30 minutes
    "check-drawdown": {
        "task":     "tasks.check_portfolio_drawdown",
        "schedule": 1800,
        "options":  {"expires": 1800},
    },
    # Stop-order reconciliation — every 15 minutes (orphan detection/cleanup)
    "reconcile-stops": {
        "task":     "tasks.reconcile_stop_orders",
        "schedule": 900,
        "options":  {"expires": 900},
    },
    # Record-only fill watch -- every 2 minutes, market hours only (the body
    # returns at once outside them). Writes a broker_sell_seen activity row
    # when a SELL the bot did not place first appears in today's executions,
    # about 15-30 min before reconcile-stops books it. Reads only; expires
    # with its own interval, since a late run adds nothing.
    "watch-broker-sells": {
        "task":     "tasks.watch_broker_sells",
        "schedule": 120,
        "options":  {"expires": 120},
    },
    # Late-fill reconciliation — every 5 minutes. Catches orders that filled
    # after place_market_order's wait window gave up (see
    # tasks.reconcile_unconfirmed_orders docstring for the 2026-07-28 CRWD
    # incident this closes); short interval since an unprotected live
    # position is the failure mode.
    #
    # 2026-08-11: expires used to be 280 -- tighter than this task's own
    # 300s schedule, unlike every other periodic safety task here (they all
    # use expires == their own schedule interval, e.g. reconcile-stops
    # below is 900/900, check-stops is 1800/1800). The idea was "a delayed
    # run shouldn't stack behind another," but Celery's expires just DROPS
    # an expired task outright rather than collapsing duplicates -- found
    # this was actually discarding a large fraction of runs (~24% on a
    # sampled trading day, ~60% over a longer window) whenever the shared
    # ops queue fell even slightly behind, not just in rare pileups. A NET
    # order sat unreconciled for over a day because of this -- every single
    # scheduled check for it that day was either dropped by this expiry or
    # hit a real IBKR connectivity gap, and the two together meant zero
    # actual reconciliation attempts landed. Widened well past the 5-minute
    # schedule: a late run of this specific task is cheap and idempotent
    # (it only acts on orders still genuinely unconfirmed), so "eventually
    # correct" beats "silently skipped" here.
    "reconcile-unconfirmed-orders": {
        "task":     "tasks.reconcile_unconfirmed_orders",
        "schedule": 300,
        "options":  {"expires": 3600},
    },
    # Low-frequency overnight-dead-with-no-traffic safety net — every 30
    # minutes, not 10. The 72B server only handles one request at a time
    # (-np 1), and this probe occupies that slot for up to 300s each run;
    # at 10-minute intervals it was itself a meaningful source of the
    # contention it was meant to catch (found 2026-07-21). The primary
    # detection path is now agents.analyst._stub_recommendation, which
    # reacts to real production timeouts instead of adding synthetic load.
    # Off the half-hour (limitations audit 2026-12-07 03:23 #3): it waits
    # behind any in-flight 72B call (up to 300 s) on an ops fork, and the
    # interval entries all fire together at :00:5x / :30:5x, so at 09:30 it
    # held one of ops' 3 forks beside the stop and target checks (30-64 s on
    # 11-20..12-04). Still every 30 min, every day.
    "check-ollama-gpu": {
        "task":     "tasks.check_ollama_gpu_health",
        "schedule": crontab(minute="12,42"),
        "options":  {"expires": 1800},
    },
    # Keep the analyst model warm (config OLLAMA_KEEP_WARM_ENABLED): every
    # 4 minutes on weekdays 05:00-18:56 ET, a load-only request that only
    # refreshes an already-loaded 72B's idle timer (see the task).
    "ollama-keep-warm": {
        "task":     "tasks.ollama_keep_warm",
        "schedule": crontab(minute="*/4", hour="5-18", day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 180},
    },
    # Yahoo fallback warm-up (config STALE_QUOTE_FALLBACK_ENABLED; the task
    # is a no-op when off): one bounded yfinance read before the open so an
    # ops fork has its cookie and crumb before 09:30 (audit 2026-12-06 15:23
    # #4). Two runs, since each warms only the fork that takes it.
    # IBKR link poll (audit 2026-12-07 21:23 #2): stamps buffered link codes
    # every 30 s in regular hours; the task returns at once outside them.
    "ib-link-poll": {
        "task":     "tasks.ib_link_poll",
        "schedule": 30,
        "options":  {"queue": "ops", "expires": 25},
    },
    "warm-yahoo-fallback": {
        "task":     "tasks.warm_yahoo_fallback",
        "schedule": crontab(hour=9, minute="20,27", day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 60},
    },
    # ChromaDB collection integrity — hourly. The 2026-07-17 write-lock fix
    # (vector_store._write_lock) stopped concurrent-write races from
    # corrupting a collection, but a process that crashes/gets killed
    # mid-write can still leave one corrupted regardless of locking — and
    # a corrupted collection segfaults the whole process on a bare
    # col.count(), which is exactly what happened again on 2026-07-21 to
    # the same "news" collection, three days after the lock fix. This
    # checks each collection in an isolated subprocess (so a crash there
    # can't take down a real worker) and auto-rebuilds anything corrupted.
    "check-vector-store": {
        "task":     "tasks.check_vector_store_health",
        "schedule": 3600,
        "options":  {"expires": 3600},
    },
    # 30/60/90-day outcome price reviews — weekdays 4:30 PM ET
    "review-outcomes": {
        "task":     "tasks.review_trade_outcomes",
        "schedule": crontab(hour=16, minute=30, day_of_week="mon-fri"),
        "options":  {"expires": 24 * 3600},
    },
    # Vector store pruning — Sunday 3:00 AM. Stack is down all weekend;
    # actually runs via catch-up Monday 05:00 (~26h later). Kept there:
    # moving it changes which memories the analyst's brief can retrieve on
    # Mondays (analyst input; professor m164), so that's not ours to move.
    "prune-vector-store": {
        "task":     "tasks.prune_vector_store",
        "schedule": crontab(hour=3, minute=0, day_of_week="sun"),
        "options":  {"expires": 36 * 3600},
    },
    # seen_items dedup table (not analyst input) — Friday evening.
    "prune-seen-items": {
        "task":     "tasks.prune_seen_items",
        "schedule": crontab(hour=17, minute=50, day_of_week="fri"),
        "options":  {"expires": 72 * 3600},
    },
    # News (yfinance + Google News RSS) — every 15 minutes
    # A startup reconcile skipped because the broker port was closed runs
    # once the gateway is back, if that is before 09:25 ET the same day
    # (audit 2026-12-06 03:23 #4 follow-up; tasks.rerun_startup_reconcile).
    "rerun-startup-reconcile": {
        "task":     "tasks.rerun_startup_reconcile",
        "schedule": crontab(minute="*/5", hour="5-9", day_of_week="mon-fri"),
        "options":  {"queue": "ops", "expires": 240},
    },
    # IPO watch (Luke, 2026-10-28): is a pending company listed yet?
    "ipo-watch": {
        "task":     "tasks.check_ipo_watch",
        "schedule": crontab(hour=8, minute=20, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 6 * 3600},
    },
    "poll-news": {
        "task":     "tasks.poll_news",
        "schedule": 900,
        "options":  {"queue": INGESTION_QUEUE, "expires": 900},
    },
    # Fundamentals refresh — 5:00 PM ET. Must run inside the awake window
    # (currently 05:00-19:00): the old 2:00 AM slot predated even the
    # original 08:45 wake, so it never fired at all — the fundamentals
    # table stayed empty forever, which silently capped every analyst
    # conviction at 6 via the ungrounded-valuation guardrail.
    "refresh-fundamentals": {
        "task":     "tasks.refresh_fundamentals",
        "schedule": crontab(hour=17, minute=0, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 2 * 3600},  # must finish before the 19:00 stack-down
    },
    # Price history cache refresh — 4:45 PM ET (before fundamentals, after
    # close; same awake-window constraint as above).
    "refresh-price-history": {
        "task":     "tasks.refresh_price_history",
        "schedule": crontab(hour=16, minute=45, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 2 * 3600},
    },
    # Trade ladder refresh — 5:15 PM ET, after BOTH refresh-price-history
    # (16:45) and refresh-fundamentals (17:00) so it reads same-day-fresh
    # bars and multiples. Ops queue, no LLM involved -- must finish before
    # the 19:00 stack-down like its two inputs above.
    "refresh-trade-ladder": {
        "task":     "tasks.refresh_trade_ladder",
        "schedule": crontab(hour=17, minute=15, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 2 * 3600},
    },
    # Earnings consensus snapshot (log-only, research) — 5:30 PM ET, after
    # the close and inside the awake window; expires before the 19:00
    # stack-down.
    "refresh-earnings-consensus": {
        "task":     "tasks.refresh_earnings_consensus",
        "schedule": crontab(hour=17, minute=30, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 90 * 60},
    },
    # S&P 500 universe price history — weekly, Saturday 9:00 AM. The stack
    # is down all weekend, so it actually runs via the Monday 05:00 catch-up
    # (~44h later), which is fine —
    # feeds GICS-sector breadth + candidate_scanner, neither of which needs
    # day-fresh data (see refresh_sp500_history's docstring).
    "refresh-sp500-history": {
        "task":     "tasks.refresh_sp500_history",
        "schedule": crontab(hour=9, minute=0, day_of_week="sat"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 48 * 3600},
    },
    # Weekday catch-up for the above: only tickers more than 7 days stale,
    # so it's a no-op after a completed weekly run (audit A1031-0053-12).
    "refresh-sp500-history-catchup": {
        "task":     "tasks.refresh_sp500_history_catchup",
        "schedule": crontab(hour=5, minute=15, day_of_week="mon-fri"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 3600},
    },
    # Broadened Comps peer universe — Saturday 9:30 AM, after
    # refresh-sp500-history so this reads the same-week price data.
    # Same down-all-weekend caveat as its sibling above (Monday 05:00
    # catch-up).
    "refresh-sp500-fundamentals": {
        "task":     "tasks.refresh_sp500_fundamentals",
        "schedule": crontab(hour=9, minute=30, day_of_week="sat"),
        "options":  {"queue": INGESTION_QUEUE, "expires": 48 * 3600},
    },
    # Ingestion health check — hourly
    "check-ingestion-health": {
        "task":     "tasks.check_ingestion_health",
        "schedule": 3600,
        "options":  {"expires": 3600},
    },
    # Low-severity alert repeats held back by alert_policy, sent as one
    # message — hourly at :50 while the machine is awake. Critical alerts
    # never wait for this.
    "flush-alert-digest": {
        "task":     "tasks.flush_alert_digest",
        "schedule": crontab(minute=50, hour="6-18"),
        "options":  {"expires": 1800},
    },
    # Daily digest — weekdays 4:15 PM ET (after market close). A digest
    # delivered the next morning is noise — short expiry.
    "daily-digest": {
        "task":     "tasks.send_daily_digest",
        "schedule": crontab(hour=16, minute=15, day_of_week="mon-fri"),
        "options":  {"expires": 3 * 3600},
    },
    # Weekly self-review — Friday 18:00, after the week's last close and
    # before the 19:00 stop (~1 min run). It was Sunday 18:00, which ran at
    # Monday 05:00 against pre-market analyses (A1031-1253-7). LLM-heavy →
    # llm bulk lane; 72h expiry so a missed Friday runs at Monday's start.
    # Weekly forward readouts (log-only, engineering diagnostics): the gate,
    # conviction, shadow-kind, vol-shadow and fill-lag readouts over 8 weeks
    # into one file under logs/readouts. Friday 17:37: the stack is down all
    # weekend (helios-start Mon-Fri 05:00, stop 19:00), and the price cache
    # refresh (16:45) finishes about 17:08-17:15, so this reads the week's
    # last closes. One hour expiry: a missed Friday is skipped, not run in
    # Monday's 05:00 boot window (the next file covers the same 8 weeks).
    "weekly-readouts": {
        "task":     "tasks.weekly_readouts",
        "schedule": crontab(hour=17, minute=37, day_of_week="fri"),
        "options":  {"queue": "ops", "expires": 3600},
    },
    "weekly-self-review": {
        "task":     "tasks.weekly_self_review",
        "schedule": crontab(hour=18, minute=0, day_of_week="fri"),
        "options":  {"queue": LLM_QUEUE_BULK, "expires": 72 * 3600},
    },
}

from config import QUIVER_ENABLED as _QUIVER_ENABLED
if not _QUIVER_ENABLED:   # Luke D2, 10-29
    app.conf.beat_schedule.pop("poll-congressional", None)


def _get_client():
    """Lazy-loads IBKR client adapter."""
    from ibkr import get_client
    return get_client()


# ── LLM analysis dispatch ─────────────────────────────────────────────────────
# The 72B analyst pipeline used to run inline inside the pollers, so a burst
# of filings/news pinned both workers on multi-minute inference while stop
# checks and snapshots queued behind them (296-deep backlog on 2026-07-15).
# Pollers now enqueue analysis onto dedicated llm_p* queues and return in
# seconds; a separate single-concurrency worker drains the LLM lanes.

def _held_tickers() -> set[str]:
    """Tickers currently held, from the latest portfolio snapshot (refreshed
    every 5 min by take_portfolio_snapshot — fresh enough for routing)."""
    try:
        import db
        from config import TRADING_ENV
        conn = db._get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT positions_json FROM portfolio_snapshots "
                    "WHERE trading_env=%s ORDER BY timestamp DESC LIMIT 1",
                    (TRADING_ENV,),
                )
                row = cur.fetchone()
        finally:
            db._put_conn(conn)
        return {t.upper() for t in (row[0] or {})} if row else set()
    except Exception as e:
        log.warning(f"_held_tickers failed ({e}): treated as none held (LLM routing uses the bulk queue; the news poll keeps its rotating order)")
        return set()


def _fresh_snapshot_positions(max_age_min: float = 15) -> dict:
    """positions_json of the latest portfolio snapshot if it is fresh, else
    {}. No IBKR call: the ingestion worker must not open broker connections."""
    return _snapshot_positions_or_none(max_age_min) or {}


def _snapshot_positions_or_none(max_age_min: float = 15) -> dict | None:
    """Like _fresh_snapshot_positions, but None when there is no fresh
    snapshot, so an empty portfolio ({}) can be told apart from unknown."""
    import db
    from datetime import datetime, timezone
    from config import TRADING_ENV
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT positions_json, timestamp FROM portfolio_snapshots "
                "WHERE trading_env=%s ORDER BY timestamp DESC LIMIT 1",
                (TRADING_ENV,),
            )
            row = cur.fetchone()
    finally:
        db._put_conn(conn)
    if not row or row[0] is None or not row[1]:
        return None
    ts = row[1] if row[1].tzinfo else row[1].replace(tzinfo=timezone.utc)
    if (datetime.now(timezone.utc) - ts).total_seconds() > max_age_min * 60:
        return None
    return row[0]


def _broker_held(ticker: str, max_age_min: float = 15) -> tuple[bool | None, str, dict]:
    """Whether the broker holds ticker, from the fresh portfolio snapshot:
    (held, reason, position). held is None when unknown; reason is
    "snapshot", "empty" (no positions at all), "no_snapshot" or "error"
    (audit A1031-0453-2: "held" used to mean "has a stop row")."""
    try:
        positions = _snapshot_positions_or_none(max_age_min)
    except Exception:
        return None, "error", {}
    if positions is None:
        return None, "no_snapshot", {}
    if not positions:
        return False, "empty", {}
    p = positions.get(ticker.upper()) or positions.get(ticker) or {}
    try:
        return (isinstance(p, dict) and float(p.get("qty") or 0) > 0), "snapshot", \
            (p if isinstance(p, dict) else {})
    except (TypeError, ValueError):
        return None, "error", {}


def _held_qty_tickers(max_age_min: float = 15) -> set[str]:
    """Tickers with a nonzero quantity in the fresh snapshot, whatever their
    market value (IBKR reports 0 right after a fill; review of 9a2f13c)."""
    out = set()
    for t, p in _fresh_snapshot_positions(max_age_min).items():
        try:
            if float(p.get("qty") or 0) != 0:
                out.add(t.upper())
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def _held_prices(max_age_min: float = 15) -> dict[str, float]:
    """Held tickers' prices (market value / qty) from the latest portfolio
    snapshot, if it is fresh. No IBKR call: the ingestion worker that runs
    the plan watcher must not open broker connections."""
    import math
    out = {}
    for t, p in _fresh_snapshot_positions(max_age_min).items():
        try:
            qty, mv = float(p.get("qty") or 0), float(p.get("market_value") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if qty > 0 and mv > 0 and math.isfinite(mv / qty):
            out[t.upper()] = mv / qty
    return out


_SCREEN_HELD_CACHE_TTL_S = 60.0
_screen_held_cache: dict = {"at": None, "held": frozenset()}


def _screen_held_set() -> frozenset:
    """_held_tickers() cached per process for _SCREEN_HELD_CACHE_TTL_S (the
    snapshot it reads refreshes every 5 min), so a news burst makes one DB
    read, not one per item. Only _screen_queue_for uses it; the llm_p0
    routing reads _held_tickers directly."""
    import time
    now = time.monotonic()
    at = _screen_held_cache["at"]
    if at is None or now - at > _SCREEN_HELD_CACHE_TTL_S:
        _screen_held_cache["held"] = frozenset(_held_tickers())
        _screen_held_cache["at"] = now
    return _screen_held_cache["held"]


def _screen_queue_for(event: dict) -> str:
    """SCREEN_QUEUE_HELD for an event whose ticker is held when
    config.SCREEN_HELD_PRIORITY_ENABLED is on, else SCREEN_QUEUE. Switch
    off: no read. Any failure: SCREEN_QUEUE. Never raises."""
    try:
        import config
        if not getattr(config, "SCREEN_HELD_PRIORITY_ENABLED", False):
            return SCREEN_QUEUE
        ticker = str(event.get("ticker") or "").upper()
        return SCREEN_QUEUE_HELD if ticker and ticker in _screen_held_set() else SCREEN_QUEUE
    except Exception:
        return SCREEN_QUEUE


def _record_screen_lane(event: dict, seen_keys: list) -> None:
    """Record only: one activity row, stage screen_lane, per event sent to
    SCREEN_QUEUE_HELD (only while config.SCREEN_HELD_PRIORITY_ENABLED is
    on), so readouts can tell held-lane events from the rest (every other
    event took the plain screen queue). Identity: source, ticker, the seen
    keys and the title (first 200 characters). Never raises."""
    try:
        import db
        title = str(event.get("title") or "")[:200]
        db.log_activity_queued(
            "screen_lane", event.get("ticker") or "",
            f"{event.get('ticker')}: screened in the held lane",
            "neutral",
            {"lane": SCREEN_QUEUE_HELD, "source": event.get("source"),
             "seen_keys": [[str(s), str(k)] for s, k in seen_keys][:5],
             "title": title})
    except Exception as e:
        log.warning(f"screen lane record failed: {type(e).__name__}")


def _dispatch_event(event: dict, seen_source: str | None = None) -> None:
    """Queue an ingestion event for screening (see SCREEN_QUEUE comment
    above) — the fast, cheap first stage. Only events that pass go on to
    the expensive 72B analysis (tasks.screen_event dispatches those
    itself, routed to llm_p0/llm_p1 by held-ticker status).

    If the event carries "_seen_key" (single key, marked under seen_source
    or event["source"]) and/or "_seen_keys" (list of (source, key) pairs —
    for pollers with more than one dedup dimension, e.g. news's per-source
    id plus a cross-source title hash), they're marked seen here — AFTER
    the enqueue succeeds — so a Celery retry on a later failure doesn't
    return an already-seen, silently dropped item.
    """
    event = dict(event)  # don't mutate the caller's dict
    seen_key  = event.pop("_seen_key", None)
    seen_keys = event.pop("_seen_keys", None) or []
    if seen_key:
        seen_keys = [(seen_source or event.get("source", "unknown"), seen_key)] + list(seen_keys)
    queue = _screen_queue_for(event)
    screen_event.apply_async(
        args=[event], queue=queue, expires=SCREEN_EVENT_EXPIRES_SECONDS,
    )
    if queue == SCREEN_QUEUE_HELD:
        _record_screen_lane(event, seen_keys)
    if seen_keys:
        try:
            import db
            for src, key in seen_keys:
                if src == "edgar":   # ticker/form feed the scanner's 8-K points (D4)
                    db.mark_seen(src, key, ticker=event.get("ticker"), form=event.get("form"))
                else:
                    db.mark_seen(src, key)
        except Exception as e:
            log.warning(f"mark_seen failed for {seen_keys}: {e}")


# Screen and analysis tasks whose loss gets an EVENT_LOST row: one that
# expired in the queue, was revoked, or failed its last retry left no record.
_EVENT_TASKS = ("tasks.screen_event", "tasks.deep_analyze_event")


def _log_event_lost(task_name: str, reason: str, args, error_class: str | None = None,
                    started_at: float | None = None) -> bool:
    """Log-only EVENT_LOST row: the task, why, and the event's identifiers
    from the task args. Never raises. False if the row could not be handed
    to db.log_signal (a spill or degraded row there still counts)."""
    try:
        import db
        from agents.crew import event_item_fields
        args = list(args or [])
        event = args[0] if args and isinstance(args[0], dict) else {}
        ticker = str(event.get("ticker") or "UNKNOWN").upper()
        decision = {"task": task_name, "reason": reason, **event_item_fields(event)}
        if error_class:
            decision["error_class"] = error_class
        if event.get("_llm_enqueued_at"):
            # So an event that expired in the LLM queue still shows how long
            # it waited (professor 64l: the trigger wait is right-censored).
            decision["llm_enqueued_at"] = event["_llm_enqueued_at"]
        if started_at is not None:
            from datetime import datetime, timezone
            decision["started_at"] = datetime.fromtimestamp(started_at, timezone.utc).isoformat()
        log.error(f"[{ticker}] {task_name} lost the event ({reason}): {decision.get('title')}")
        # The writing process's code: for worker_shutdown, the next boot's.
        from agents.analyst import shadow_versions
        db.log_signal(ticker, "EVENT_LOST", 0.0, f"{task_name}: {reason}", decision=decision,
                      provenance=shadow_versions())
        return True
    except Exception as e:
        log.warning(f"EVENT_LOST log failed for {task_name}: {e}")
        return False


def _event_task_failed(self, exc, task_id, args, kwargs, einfo):
    """on_failure of the screen and analysis tasks: the final failure, after
    any retries."""
    retries = getattr(self.request, "retries", 0) or 0
    reason = "max_retries" if self.max_retries and retries >= self.max_retries else type(exc).__name__
    _log_event_lost(self.name, reason, args, type(exc).__name__)


@task_failure.connect
def _on_event_task_killed(sender=None, task_id=None, exception=None, args=None, **_):
    """A screen or analysis task killed by the hard time limit or lost with
    its worker process. Neither reaches the task's on_failure: the worker's
    parent sends only this signal. Any other exception is left to
    on_failure, which sees it in the child, so no task id gets two rows."""
    from billiard.exceptions import TimeLimitExceeded, WorkerLostError
    if getattr(sender, "name", None) not in _EVENT_TASKS:
        return
    if isinstance(exception, TimeLimitExceeded):
        reason = "time_limit"
    elif isinstance(exception, WorkerLostError):
        reason = "worker_lost"
    else:
        return
    _clear_event_running(task_id)
    _log_event_lost(sender.name, reason, args, type(exception).__name__)


def _log_task_lost(name: str, reason: str, request) -> None:
    """Log-only activity row (stage task_lost) for any other task that
    expired in the queue or was revoked: a stop check, reconcile or review
    that never ran left only an INFO line, indistinguishable from one that
    ran and found nothing (audit 2026-11-07 13:07 #8: 67 ops tasks on
    10-19). Queued to the process's one activity writer, so the consumer
    never waits on the DB and a mass expiry opens one session at a time.
    Never raises."""
    try:
        def _iso(v):
            return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v else None)
        extra = {"task": name, "reason": reason, "task_id": getattr(request, "id", None),
                 "eta": _iso(getattr(request, "eta", None)),
                 "expires": _iso(getattr(request, "expires", None))}

        import db
        db.log_activity_queued("task_lost", "", f"{name} {reason} without running",
                               "neutral", {**extra, "env": db.TRADING_ENV})
    except Exception as e:
        log.debug(f"task_lost record failed for {name}: {e}")


def _red_flag_revoked(request) -> None:
    """A red-flag review that expired in the held queue or was revoked never
    reached crew.review_red_flag, so its dedupe key would block that class
    for the rest of the session: shorten it to the review backoff instead,
    so a later red-flag item can retry (limitations audit 2026-12-05 21:23
    #2). Never raises."""
    try:
        args = list(getattr(request, "args", None) or [])
        if len(args) >= 2:
            from agents import red_flag
            red_flag.backoff(args[0], args[1], day=args[3] if len(args) > 3 else None)
            log.warning(f"[{args[0]}] red-flag review ({args[1]}) lost before it ran; "
                        f"retry allowed in {red_flag._BACKOFF_S // 60} min")
    except Exception:
        pass


@task_revoked.connect
def _on_event_task_revoked(sender=None, request=None, terminated=None, signum=None,
                           expired=None, **_):
    """A screen or analysis task that expired in the queue or was revoked
    gets an EVENT_LOST row; any other task a task_lost row."""
    name = getattr(sender, "name", None) or getattr(request, "task_name", None)
    if name not in _EVENT_TASKS:
        if name == "tasks.review_red_flag_hit":
            _red_flag_revoked(request)
        if name:
            _log_task_lost(name, "expired" if expired else "revoked", request)
        return
    _clear_event_running(getattr(request, "id", None))
    _log_event_lost(name, "expired" if expired else "revoked", getattr(request, "args", None))


# A screen or analysis task running when its worker is SIGKILLed (the stop's
# grace ran out: process_manager._finish_stop, or systemd's TimeoutStopSec)
# leaves nothing: the message was acked when the pool accepted it (no
# acks_late), so it is not redelivered, and no signal runs. So each running
# task keeps a Redis marker, cleared when it ends, by any of the writers
# above. The worker's next boot turns a marker left by an earlier process of
# the same worker name into EVENT_LOST "worker_shutdown". Messages that were
# only reserved go back to the queue on a warm stop, or after the broker's
# visibility_timeout on a kill, and then expire through the revoked handler.
_EVENT_RUNNING_KEY = "helios:event_running:{}"
_EVENT_RUNNING_TTL_S = 7 * 24 * 3600
_PROCESS_STARTED = __import__("time").time()   # set before the pool forks


def _clear_event_running(task_id) -> None:
    if not task_id:
        return
    try:
        stop_lock._redis().delete(_EVENT_RUNNING_KEY.format(task_id))
    except Exception as e:
        log.warning(f"event running marker not cleared for {task_id}: {e}")


@task_prerun.connect
def _on_event_task_start(sender=None, task_id=None, args=None, **_):
    if getattr(sender, "name", None) not in _EVENT_TASKS or not task_id:
        return
    request = getattr(sender, "request", None)
    hostname = getattr(request, "hostname", None)
    if not hostname or getattr(request, "is_eager", False):
        return
    args = list(args or [])
    event = args[0] if args and isinstance(args[0], dict) else {}
    keep = ("ticker", "source", "title", "url", "id", "form", "type")
    import time
    marker = {"task": sender.name, "hostname": hostname, "started_at": time.time(),
              "event": {k: event[k] for k in keep if k in event}}
    try:
        stop_lock._redis().set(_EVENT_RUNNING_KEY.format(task_id), json.dumps(marker, default=str),
                               ex=_EVENT_RUNNING_TTL_S)
    except Exception as e:
        log.warning(f"event running marker not written for {task_id}: {e}")


@task_postrun.connect
def _on_event_task_end(sender=None, task_id=None, **_):
    if getattr(sender, "name", None) in _EVENT_TASKS:
        _clear_event_running(task_id)


@worker_ready.connect
def _log_events_lost_at_shutdown(sender=None, **_):
    """At worker boot: an EVENT_LOST row for each task an earlier process
    of this worker name left running. Never raises."""
    hostname = getattr(sender, "hostname", None)
    if not hostname:
        return
    try:
        r = stop_lock._redis()
        for key in r.scan_iter(_EVENT_RUNNING_KEY.format("*"), count=100):
            try:
                raw = r.get(key)
                marker = json.loads(raw) if raw else None
                if not isinstance(marker, dict) or marker.get("hostname") != hostname:
                    continue
                started = float(marker.get("started_at") or 0)
                if started >= _PROCESS_STARTED:
                    continue                        # this process's own task
                if _log_event_lost(str(marker.get("task")), "worker_shutdown",
                                   [marker.get("event") or {}], started_at=started or None):
                    r.delete(key)                   # else the next boot tries again (TTL bounds it)
            except Exception as e:
                log.warning(f"event running marker {key!r} not handled: {e}")
    except Exception as e:
        log.warning(f"event running markers not read: {e}")


class _ScreenRetry(Exception):
    """screen_event's own signal to retry after a 7B read timeout
    (SCREEN_7B_TIMEOUT_RETRY), raised outside the screen so the generic
    handler below doesn't log it as a failure."""

    def __init__(self, args_: list, countdown: int):
        super().__init__("7B read timeout")
        self.args_, self.countdown = args_, countdown


def _screen_timeout_retry_ok(task, event: dict) -> bool:
    """Whether this screen_event attempt may retry on a 7B read timeout:
    config.SCREEN_7B_TIMEOUT_RETRY on, not already a timeout retry, and the
    task's retry budget not spent. False (the shipped default) leaves the
    task as it was."""
    import config
    if not getattr(config, "SCREEN_7B_TIMEOUT_RETRY", False):
        return False
    from agents.screener import TIMEOUT_RETRIED_KEY
    if (event or {}).get(TIMEOUT_RETRIED_KEY) is True:
        return False
    retries = int(getattr(task.request, "retries", 0) or 0)
    return retries < int(task.max_retries or 0)


@app.task(name="tasks.screen_event", bind=True, max_retries=1, on_failure=_event_task_failed)
def screen_event(self, event: dict):
    """Fast 7B relevance screen (own queue/worker, CPU-only, higher
    concurrency than the 72B stage) — only events that pass are
    dispatched onward to deep_analyze_event. This is what keeps a busy
    news day's rejects from queueing behind slow analyses."""
    try:
        from agents.crew import screen_event_only
        retry_ok = _screen_timeout_retry_ok(self, event)
        if retry_ok:
            from agents import screener
            token = screener._TIMEOUT_RETRY_OK.set(True)
            try:
                result = screen_event_only(event)
            except screener.ScreenTimeoutRetry:
                # One retry before the keyword fallback (SCREEN_7B_TIMEOUT_RETRY);
                # the retried attempt carries the key, so it falls back if
                # the 7B times out again.
                retry_args = [{**event, screener.TIMEOUT_RETRIED_KEY: True}]
                result = None
            finally:
                screener._TIMEOUT_RETRY_OK.reset(token)
            if result is None:
                import config
                raise _ScreenRetry(retry_args,
                                   int(getattr(config, "SCREEN_7B_TIMEOUT_RETRY_COUNTDOWN_S", 60)))
        else:
            result = screen_event_only(event)
        if not result.get("relevant"):
            return
        ticker = str(event.get("ticker") or "").upper()
        queue = LLM_QUEUE_HELD if ticker and ticker in _held_tickers() else LLM_QUEUE_BULK
        # When it joined the LLM queue, for the verdict's trigger record
        # (audit 2026-11-07 05:07 #5: the screen-pass to analysis wait was
        # only reconstructable from logs). Log-only.
        from datetime import datetime, timezone
        event = {**event, "_llm_enqueued_at": datetime.now(timezone.utc).isoformat()}
        deep_analyze_event.apply_async(
            args=[event, result], queue=queue, expires=LLM_EVENT_EXPIRES_SECONDS,
        )
    except _ScreenRetry as r:
        log.warning(f"screen_event: 7B read timeout for {event.get('ticker')}; "
                    f"retrying the screen in {r.countdown} s")
        raise self.retry(args=r.args_, countdown=r.countdown)
    except Exception as e:
        log.error(f"screen_event failed for {event.get('ticker')}: {e}")
        raise self.retry(exc=e, countdown=60)


@app.task(name="tasks.deep_analyze_event", bind=True, max_retries=1, on_failure=_event_task_failed)
def deep_analyze_event(self, event: dict, screening: dict | None = None):
    """Full 72B analyst pipeline (LLM lane) for an event that already
    passed screening — see tasks.screen_event."""
    try:
        from agents.crew import deep_analyze
        # Each attempt sets its own start: a retry re-sends the original args,
        # so its wait includes the failed attempt.
        if not event.get("_llm_started_at"):
            from datetime import datetime, timezone
            event = {**event, "_llm_started_at": datetime.now(timezone.utc).isoformat(),
                     "_llm_attempt": int(getattr(self.request, "retries", 0) or 0)}
        deep_analyze(event, screening)
    except Exception as e:
        log.error(f"deep_analyze_event failed for {event.get('ticker')}: {e}")
        raise self.retry(exc=e, countdown=120)


def _format_research_alert(ticker: str, result: dict, requested_by: str) -> str:
    gap  = result.get("expectation_gap") or {}
    cat  = result.get("catalyst") or {}
    val  = result.get("valuation") or {}
    risks = result.get("key_risks") or []

    lines = [
        f"🔬 <b>Research: {ticker}</b> (requested by {requested_by or 'chat'})",
        f"<b>{result.get('action', '?')}</b> · Conviction {result.get('conviction', '?')}/10 "
        f"· {result.get('thesis_bucket', '?')}",
        f"Thesis {result.get('thesis_strength', '?')}/5 · Catalyst {result.get('catalyst_quality', '?')}/5 · "
        f"Valuation {result.get('valuation_risk_reward', '?')}/5 · Data {result.get('data_completeness', '?')}/5",
        "",
        result.get("thesis_summary", "") or result.get("reasoning", ""),
    ]
    if gap:
        lines += [
            "",
            f"<b>Bull case:</b> {gap.get('bull_case', 'n/a')}",
            f"<b>Priced in:</b> {gap.get('current_price_implies', 'n/a')}",
            f"<b>Primary risk:</b> {gap.get('primary_risk', 'n/a')}",
        ]
    if cat:
        lines.append(
            f"<b>Catalyst:</b> {cat.get('event', 'n/a')} ({cat.get('date', 'n/a')}) — "
            f"{cat.get('expected_upside_if_positive', '?')} / "
            f"{cat.get('expected_downside_if_negative', '?')}"
        )
    if val:
        lines.append(
            f"<b>Valuation:</b> {val.get('current_multiple', 'n/a')} vs peers "
            f"{val.get('peer_range', 'n/a')} · target {val.get('bull_case_target', 'n/a')} / "
            f"downside {val.get('downside_scenario', 'n/a')}"
        )
    if result.get("upside_downside_ratio") is not None:
        lines.append(f"<b>Upside/downside ratio:</b> {result['upside_downside_ratio']}")
    if risks:
        lines.append("<b>Key risks:</b> " + "; ".join(risks))
    lines.append("")
    lines.append(result.get("reasoning", ""))
    lines.append("")
    note = ("would have qualified for auto-execution as a live signal — "
            "this was research only, nothing was traded"
            if result.get("pass_to_risk") else
            "research only — not executed")
    lines.append(f"⚠️ {note}.")
    return "\n".join(l for l in lines if l is not None)


@app.task(name="tasks.research_ticker_on_demand", bind=True, max_retries=1)
def research_ticker_on_demand(self, ticker: str, requested_by: str = ""):
    """Chat-triggered (see chat_assistant._tool_request_deep_analysis), read-
    only run of the full analyst pipeline for one ticker — real brief, real
    72B analysis, real conviction score, delivered back to Telegram. Runs on
    llm_p2, the lowest-priority analysis queue (see LLM_QUEUE_RESEARCH), so
    it never delays anything touching a held position or an organic
    news-driven idea. Never routes to risk sizing or execution."""
    try:
        from agents.crew import research_ticker
        import alerts
        result = research_ticker(ticker)
        alerts._send(_format_research_alert(ticker, result, requested_by))
    except Exception as e:
        log.error(f"research_ticker_on_demand failed for {ticker}: {e}")
        try:
            import alerts
            alerts._send(f"⚠️ Deep analysis of {ticker} failed: {e}")
        except Exception:
            pass


@app.task(name="tasks.analyze_candidates", bind=True, max_retries=1)
def analyze_candidates(self, candidates: list, max_per_run: int = 5):
    """Run scanner candidates through the analyst pipeline (LLM lane)."""
    try:
        from agents.crew import process_candidates
        process_candidates(candidates, max_per_run=max_per_run)
    except Exception as e:
        log.error(f"analyze_candidates failed: {e}")
        raise self.retry(exc=e, countdown=300)


def _yf_last_minute(ticker: str, at=None) -> tuple[float | None, str | None]:
    """The last 1-minute close Yahoo has for today that started at or before
    `at` (all bars when None), with its bar START time (ISO), including
    pre/post-market bars; (None, None) when there is none. The read lives in
    quote_fallback (minute_bars, last_minute_close)."""
    import quote_fallback
    return quote_fallback.last_minute_close(quote_fallback.minute_bars(ticker), at)


def publish_bounded(task, args, queue: str = "ops", expires: int | None = 600,
                    timeout_s: float | None = None, url: str | None = None) -> str:
    """Publish a record-only task with a bounded broker wait: a fresh write
    connection whose connect and socket timeouts are timeout_s
    (config.BROKER_PUBLISH_TIMEOUT_S, 0.5 s) and one attempt
    (retry_policy max_retries=0). The bound is about the connect timeout
    plus one command timeout per step (connect, PING, SADD, LPUSH), so at
    most about 2 s for a slow but answering broker. apply_async(retry=False)
    took about 6 s to fail on a refused broker and did not return within
    60 s from one that accepts and never answers (measured 2026-11-25;
    celery 5.6.3, kombu 5.6.2, redis-py 8.0.1); this took 0.05 s and
    0.55 s. The connection is released after every call, and the redis
    transport's epoll poller is closed (release() leaves it open, so each
    failed publish kept one fd until a cyclic GC). A reply lost after a
    successful LPUSH reads as an error although the task runs. url: the
    broker (the app's when None). Returns "ok" or "error:<class>". Never
    raises."""
    conn = None
    try:
        if timeout_s is None:
            import config
            timeout_s = float(getattr(config, "BROKER_PUBLISH_TIMEOUT_S", 0.5))
        conn = app.connection_for_write(
            url, connect_timeout=timeout_s,
            transport_options={"socket_connect_timeout": timeout_s, "socket_timeout": timeout_s})
        # One attempt relies on kombu copying retry_policy into the
        # connection's transport_options (kombu messaging.py:188, 5.6.2).
        task.apply_async(args=list(args), queue=queue, expires=expires, connection=conn,
                         retry=True, retry_policy={"max_retries": 0})
        return "ok"
    except Exception as e:
        return f"error:{type(e).__name__}"
    finally:
        if conn is not None:
            tr = conn.__dict__.get("_transport")
            try:
                conn.release()
            except Exception:
                pass
            try:   # release() does not close the redis transport's epoll fd
                tr.cycle.poller.close()
            except Exception:
                pass


@app.task(name="tasks.stale_quote_fallback_shadow", ignore_result=True,
          soft_time_limit=20, time_limit=30)
def stale_quote_fallback_shadow(ticker: str, approval_id, attempt: int, stale_age_min,
                                seen_at: str | None = None, price_at_sizing=None,
                                ibkr_price_source: str | None = None) -> None:
    """Log-only (audit 2026-11-05-0725 #10/#13): when a BUY at the open finds
    only a stale IBKR quote (HMDS "no data" for the first minutes; ANET's
    11-04 08:33 OPEN was lost this way), record whether Yahoo had a recent
    1-minute bar, so a fallback quote source can be judged before it is used.

    yf_age_min is measured from the bar's START to seen_at (when execution
    saw the stale quote; the task may run later), so a current bar reads
    about 1 min old. bar_in_rth says whether that bar started between 09:30
    and 16:00 ET: a pre-market print just before the open looks fresh but is
    thin trade (professor m545). Runs on ops, off the order path, with time
    limits. One activity_feed row per check; never raises.

    The counterfactual a Yahoo fallback would have run, read through
    quote_fallback (record only, no IBKR call): yf_price, drift_pct (signed,
    percent) against price_at_sizing and would_pass_drift under execution's
    8% abort, ibkr_price_source (which IBKR bars the stale quote came from,
    passed by execution; "none" when IBKR gave no quote at all, "error:
    <class>" when the quote check raised) and yf_gap_status, the opening-gap check run on
    Yahoo's regular-hours bars. No key applies an age bound to the Yahoo
    bar: that bound is the owner's choice."""
    from datetime import datetime, timezone
    import db
    import quote_fallback
    now = datetime.now(timezone.utc)
    ref = datetime.fromisoformat(seen_at) if seen_at else now
    bars, gap = None, None
    try:
        bars = quote_fallback.minute_bars(ticker)
    except Exception as e:
        q = {"price": None, "bar_at": None, "age_min": None, "in_rth": None,
             "error": type(e).__name__}
        gap = f"error:{type(e).__name__}"
    else:
        q = quote_fallback.get_fallback_quote(ticker, ref, bars=bars)
        gap = quote_fallback.fallback_gap_status(ticker, ref, bars=bars)
    price, age = q.get("price"), q.get("age_min")
    drift = quote_fallback.drift_record(price, price_at_sizing)
    src = str(ibkr_price_source or "")
    what = ("no IBKR quote" if src == "none" else "IBKR quote check raised"
            if src.startswith("error") else "stale IBKR quote")
    try:
        db.log_activity("quote_fallback_shadow", ticker,
                        f"{what} (check {attempt}); Yahoo 1-min bar age "
                        f"{age if age is not None else 'n/a'} min", "neutral",
                        {"approval_id": approval_id, "attempt": attempt,
                         "ibkr_age_min": stale_age_min, "seen_at": seen_at,
                         "yf_bar_at": q.get("bar_at"), "yf_age_min": age,
                         "bar_in_rth": q.get("in_rth"),
                         "yf_price_found": price is not None, "error": q.get("error"),
                         "yf_price": price, **drift,
                         "ibkr_price_source": ibkr_price_source, "yf_gap_status": gap,
                         "checked_at": now.isoformat()})
    except Exception as e:
        log.warning(f"[{ticker}] quote fallback shadow row failed: {e}")


def _yahoo_bar_gaps(ticker: str, ref, prices: dict) -> dict:
    """Yahoo's last 1-minute bar that started at or before ref (one
    quote_fallback.minute_bars read): status (ok / no_bar / error), source,
    bar_at (bar start, ISO), bar_age_s (bar start to ref), bar_in_rth, error
    (exception class), and for each name in prices the % gap of the bar's
    close to that price as yahoo_vs_<name>_pct (3 dp; None when either is
    unknown). No price is returned. A read cut by the calling task's soft
    time limit is error "SoftTimeLimitExceeded". Never raises."""
    import math
    import quote_fallback
    out = {"status": "error", "source": quote_fallback.SOURCE, "bar_at": None,
           "bar_age_s": None, "bar_in_rth": None, "error": None}
    out.update({f"yahoo_vs_{k}_pct": None for k in prices})
    try:
        q = quote_fallback.get_fallback_quote(ticker, ref, bars=quote_fallback.minute_bars(ticker))
        if q.get("error"):
            out["error"] = q["error"]
            return out
        yp, age = q.get("price"), q.get("age_min")
        out.update(status="ok" if yp else "no_bar", bar_at=q.get("bar_at"),
                   bar_age_s=round(float(age) * 60, 1) if age is not None else None,
                   bar_in_rth=q.get("in_rth"))
        for k, v in prices.items():
            try:
                bp = float(v or 0)
                if yp is not None and bp > 0 and math.isfinite(float(yp)) and math.isfinite(bp):
                    out[f"yahoo_vs_{k}_pct"] = round((float(yp) - bp) / bp * 100, 3)
            except (TypeError, ValueError):
                pass
    except Exception as e:
        out.update(status="error", error=type(e).__name__)
    return out


@app.task(name="tasks.brief_price_yahoo_shadow", ignore_result=True,
          soft_time_limit=20, time_limit=30)
def brief_price_yahoo_shadow(ticker: str, brief_price, brief_built_at: str | None,
                             queued_at: str | None = None) -> None:
    """Record only (audit 2026-11-25-2256 / roadmap 04fe; queued by
    agents/crew.py:_brief_yahoo_queue): an event brief whose price was the
    latest quote's stale daily-bar fallback in regular hours gets one
    activity_feed row (stage brief_price_yahoo) with Yahoo's last 1-minute
    bar that started at or before brief_built_at: its start (bar_at), its
    age from bar start to brief_built_at in seconds, whether it started in
    regular hours, and the % gap of its close to the brief price (3 dp; no
    price is stored). Join key: ticker + brief_built_at, the verdict's
    provenance.trigger.brief_built_at. A bar Yahoo had not yet published at
    brief_built_at can still be used when this runs later (queue_delay_s
    says how much later). Runs on ops, off the verdict path; a read cut by
    the soft time limit is status "error" (SoftTimeLimitExceeded). Never
    raises."""
    from datetime import datetime, timezone
    import db
    started = datetime.now(timezone.utc)
    rec = {"brief_built_at": brief_built_at, "queued_at": queued_at,
           "started_at": started.isoformat(), "queue_delay_s": None, "status": "error",
           "source": "yahoo_1m", "bar_at": None, "bar_age_s": None,
           "bar_in_rth": None, "yahoo_vs_brief_pct": None, "elapsed_s": None, "error": None}
    try:
        if queued_at:
            rec["queue_delay_s"] = round(
                (started - datetime.fromisoformat(queued_at)).total_seconds(), 1)
        ref = datetime.fromisoformat(str(brief_built_at).replace("Z", "+00:00"))
        rec.update(_yahoo_bar_gaps(ticker, ref, {"brief": brief_price}))
    except Exception as e:
        rec.update(status="error", error=type(e).__name__)
    rec["elapsed_s"] = round((datetime.now(timezone.utc) - started).total_seconds(), 3)
    gap = rec["yahoo_vs_brief_pct"]
    try:
        db.log_activity("brief_price_yahoo", ticker,
                        f"stale daily-bar brief price; Yahoo 1-min bar {rec['status']}, "
                        f"gap {f'{gap:+.3f}%' if gap is not None else 'n/a'}", "neutral", rec)
    except Exception as e:
        log.warning(f"[{ticker}] brief Yahoo shadow row failed: {e}")


@app.task(name="tasks.stale_sizing_yahoo_shadow", ignore_result=True,
          soft_time_limit=20, time_limit=30)
def stale_sizing_yahoo_shadow(ticker: str, approval_id, seen_at: str | None,
                              price_at_sizing, fresh_price, fresh_age_min=None,
                              fresh_source: str | None = None, gap_retry_attempt=None,
                              price_retry_attempt=None) -> None:
    """Record only (audit 2026-11-25-2256 / roadmap 04fe; queued by
    execution._stale_sizing_drift_shadow beside each stale_sizing_drift row):
    the "fresh" IBKR price that BUY's drift guard used is a delayed 1-minute
    bar (md_type 3, about 15-20 min old), so one activity_feed row (stage
    stale_sizing_yahoo) records Yahoo's last 1-minute bar that started at or
    before seen_at (when execution read that quote): bar_at, bar_age_s,
    bar_in_rth, and the % gap of its close to the sizing price
    (yahoo_vs_sizing_pct) and to that fresh price (yahoo_vs_fresh_pct), with
    the fresh quote's own age and source as execution saw them. No price is
    stored. Join key: approval_id with gap_retry_attempt and
    price_retry_attempt (the stale_sizing_drift row of the same execution;
    one approval can write one per gap re-check), and approval_id alone for
    the fill's trade_outcomes row. Runs on ops, off the order path; a read cut
    by the soft time limit is status "error" (SoftTimeLimitExceeded). Never
    raises."""
    from datetime import datetime, timezone
    import db
    started = datetime.now(timezone.utc)
    rec = {"approval_id": approval_id, "gap_retry_attempt": gap_retry_attempt,
           "price_retry_attempt": price_retry_attempt, "seen_at": seen_at,
           "started_at": started.isoformat(),
           "queue_delay_s": None, "status": "error", "source": "yahoo_1m", "bar_at": None,
           "bar_age_s": None, "bar_in_rth": None, "yahoo_vs_sizing_pct": None,
           "yahoo_vs_fresh_pct": None, "fresh_age_min": fresh_age_min,
           "fresh_source": fresh_source, "elapsed_s": None, "error": None,
           "env": getattr(db, "TRADING_ENV", None)}
    try:
        ref = datetime.fromisoformat(str(seen_at).replace("Z", "+00:00")) if seen_at else started
        rec["queue_delay_s"] = round((started - ref).total_seconds(), 1)
        rec.update(_yahoo_bar_gaps(ticker, ref, {"sizing": price_at_sizing,
                                                 "fresh": fresh_price}))
    except Exception as e:
        rec.update(status="error", error=type(e).__name__)
    rec["elapsed_s"] = round((datetime.now(timezone.utc) - started).total_seconds(), 3)
    g = rec["yahoo_vs_sizing_pct"]
    try:
        db.log_activity("stale_sizing_yahoo", ticker,
                        f"stale-sized BUY (approval {approval_id}); Yahoo 1-min bar "
                        f"{rec['status']}, vs sizing {f'{g:+.3f}%' if g is not None else 'n/a'}",
                        "neutral", rec)
    except Exception as e:
        log.warning(f"[{ticker}] stale sizing Yahoo row failed: {e}")


def _quiet_stuck_alert(approval_id) -> None:
    """A gate-blocked deferred buy that could not be expired stays FAILED
    "deferred:" with its retry already stamped as run; mark it alerted so the
    stuck-entry check does not report a retry that never ran. Never raises."""
    try:
        _mark_deferred_stuck_alerted(approval_id)
    except Exception:
        pass


def _deferred_entry_gate(approval: dict) -> bool:
    """The live stop-out entry gate, and for an ADD the add-to-loser gate,
    re-run on a deferred OPEN/ADD before its retry claims or executes it. The
    verdict-time gates (agents/crew.py:_route_to_approval) ran hours earlier;
    a broker exit on the name since then (a resting stop fill) would otherwise
    be bought straight back into, and an ADD that was above its average cost
    at the verdict may open below it. Calls crew._stopout_reentry_shadow,
    crew._add_loser_check (with ibkr.get_client(); an ADD only) and
    crew._entry_gate on a result built from the approval (its analyst_json,
    with the approval's ticker, action and conviction; the triggering item's
    new_fact comes from its stored provenance), with path "deferred_retry" on
    the rows and approval_id / approval_at beside it on entry_gate. The trend
    gate is not re-run: the cached daily bars it reads have not changed since
    the verdict, so it would only repeat that read. With ADD_LOSER_GATE_MODE
    "shadow" the add-to-loser record never blocks: it goes on one
    add_loser_gate_shadow activity row (add_loser_gate, path deferred_retry,
    approval_id, approval_at) and only the stop-out half can block; "enforce"
    makes it a gate half; "off" reads nothing.

    Returns True when a gate blocked: the approval is then expired with
    db.expire_failed_entry (as the age path does), so it is not retried, and
    the caller returns without executing. Also True when that status write
    fails or another delivery already moved the row: the gate decided, so the
    buy is not made. Skipped (False) for anything but OPEN/ADD, and when both
    halves are off: the stop-out half with STOPOUT_REENTRY_GATE_DAYS 0 or
    STOPOUT_REENTRY_SHADOW_ENABLED off, the add-to-loser half for an OPEN or
    with ADD_LOSER_GATE_MODE "off". Any other error fails open (False, with a
    warning): the retry goes on exactly as before."""
    ticker = str(approval.get("ticker") or "?").upper()
    approval_id = approval.get("id")
    add_loser = stop_rec = None
    days = 0
    try:
        action = str(approval.get("action") or "").upper()
        if action not in ("OPEN", "ADD"):
            return False
        import config
        days = getattr(config, "STOPOUT_REENTRY_GATE_DAYS", 0)
        stop_on = bool(getattr(config, "STOPOUT_REENTRY_SHADOW_ENABLED", False) and days and days > 0)
        from agents.crew import (_add_loser_check, _add_loser_mode, _add_loser_reason, _entry_gate,
                                 _stopout_reentry_shadow)
        loser_mode = _add_loser_mode() if action == "ADD" else "off"
        if not stop_on and loser_mode == "off":
            return False
        aj = approval.get("analyst_json")
        aj = aj if isinstance(aj, dict) else {}
        conviction = approval.get("conviction")
        result = {**aj, "ticker": ticker, "action": action,
                  "conviction": conviction if conviction is not None else aj.get("conviction")}
        result.pop("trim_exit", None)
        if stop_on:
            stop_rec = _stopout_reentry_shadow(ticker, result, path="deferred_retry")
        if loser_mode != "off":
            try:
                import ibkr
                client = ibkr.get_client()
            except Exception as e:
                log.warning(f"retry_deferred_entry: [{ticker}] approval #{approval_id} broker client "
                            f"unavailable for the add-to-loser check ({type(e).__name__}); not applied")
                client = None
            add_loser = _add_loser_check(ticker, result, client)
        ts = approval.get("timestamp")
        extra = {"approval_id": approval_id,
                 "approval_at": ts.isoformat() if hasattr(ts, "isoformat") else (str(ts) if ts else None)}
        if add_loser is not None and add_loser.get("mode") == "shadow":
            # Record only: the retry's own read, never a block.
            try:
                import db
                would = add_loser.get("would_block") is True
                db.log_activity_queued(
                    "add_loser_gate_shadow", ticker,
                    f"ADD at retry (shadow): " + (f"would block: {_add_loser_reason(add_loser)}" if would
                                                 else f"would not block ({add_loser.get('avg_cost_read')}, "
                                                      f"{add_loser.get('trigger_new_fact_source')})"),
                    extra={"add_loser_gate": add_loser, "path": "deferred_retry", **extra})
            except Exception as e:
                log.warning(f"retry_deferred_entry: [{ticker}] add_loser_gate_shadow row not written: "
                            f"{type(e).__name__}: {e}")
            add_loser = None
        if not stop_on and add_loser is None:
            return False
        if not _entry_gate(ticker, result, stop_rec, None, path="deferred_retry", extra=extra,
                           add_loser=add_loser):
            return False
    except Exception as e:
        log.warning(f"retry_deferred_entry: [{ticker}] approval #{approval_id} entry gate "
                    f"re-check failed ({type(e).__name__}: {e}); retry goes on")
        return False
    try:
        import db
        why = []
        hrs = (stop_rec or {}).get("hours_since")
        if (stop_rec or {}).get("read") == "ok" and isinstance(hrs, (int, float)) \
                and not isinstance(hrs, bool) and 0 <= hrs < (days or 0) * 24:
            why.append(f"exit the bot did not place {hrs:.1f} h ago (gate {days} d)")
        if (add_loser or {}).get("blocked") is True:
            why.append(_add_loser_reason(add_loser))
        what = "; ".join(why) or "blocked"
        if db.expire_failed_entry(approval_id, f"entry gate at retry: {what}; not executed"):
            log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} blocked by the "
                     f"entry gate at retry ({what}); expired")
        else:
            log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} blocked by the "
                     f"entry gate at retry ({what}); not expired here (already expired or "
                     f"claimed, or the status write failed); not executed")
            _quiet_stuck_alert(approval_id)
    except Exception as e:
        _quiet_stuck_alert(approval_id)
        log.warning(f"retry_deferred_entry: [{ticker}] approval #{approval_id} blocked by the "
                    f"entry gate at retry, but not expired ({type(e).__name__}: {e}); "
                    f"not executed")
    return True


def _pending_entry_news(approval: dict) -> dict | None:
    """Record only (audit 2026-12-04 09:23 #1, roadmap 04ha): what the
    screener saw for a deferred entry's ticker between its approval and
    this retry: items screened, passed (SCREENED_IN), and judged new_fact.
    A pending name counts as unheld, so nothing overnight can reach the 72B;
    this makes that visible. Written at the first retry after each market-
    closed deferral (a retry that finds the market still closed re-defers
    and writes again; readouts dedupe on approval_id), only for a FAILED
    approval that is about to be retried, as an activity_feed row (stage
    pending_entry_news). The read has a 5 s statement timeout. Never raises."""
    try:
        from datetime import datetime, timezone
        import db
        ticker, ts = approval.get("ticker"), approval.get("timestamp")
        if not ticker or not isinstance(ts, datetime):
            return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        conn = db._get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = 5000")
                cur.execute(
                    "SELECT count(*), count(*) FILTER (WHERE signal = 'SCREENED_IN'), "
                    "count(*) FILTER (WHERE decision->>'new_fact' = 'true') "
                    "FROM signals WHERE symbol = %s AND trading_env = %s "
                    "AND signal IN ('SCREENED_IN', 'SCREENED_OUT') AND timestamp > %s",
                    (ticker, db.TRADING_ENV, ts))
                n, passed, new_fact = cur.fetchone()
        finally:
            db._put_conn(conn)
        rec = {"approval_id": approval.get("id"), "action": approval.get("action"),
               "hours_since_approval": round((datetime.now(timezone.utc) - ts).total_seconds() / 3600, 1),
               "status": approval.get("status"), "screened": int(n or 0), "passed": int(passed or 0), "new_fact": int(new_fact or 0),
               "env": db.TRADING_ENV}
        db.log_activity("pending_entry_news", ticker,
                        f"#{rec['approval_id']} {rec['hours_since_approval']}h since approval: "
                        f"{rec['screened']} screened, {rec['passed']} passed, {rec['new_fact']} new_fact",
                        "neutral", extra=rec)
        return rec
    except Exception as e:
        log.debug(f"pending entry news record failed: {type(e).__name__}")
        return None


# One deferred buy at a time (config.DEFERRED_BUY_SPACING_S): the key's holder
# re-sizes and executes; the key outlives a crashed holder by its TTL only.
_DEFERRED_BUY_TURN_KEY = "helios:deferred_buy_turn"
_DEFERRED_BUY_TURN_TTL_S = 300
_DEFERRED_BUY_WAIT_S = 20


def _take_deferred_buy_turn(approval_id) -> bool | None:
    """True: this approval has the turn. False: another one has it. None: no
    turns (spacing 0, or Redis unreadable), so the buy runs as before."""
    try:
        import config
        if not float(getattr(config, "DEFERRED_BUY_SPACING_S", 0) or 0) > 0:
            return None
        return bool(stop_lock._redis().set(_DEFERRED_BUY_TURN_KEY, str(approval_id), nx=True,
                                           ex=_DEFERRED_BUY_TURN_TTL_S))
    except Exception as e:
        log.warning(f"deferred buy turn unreadable ({type(e).__name__}); approval #{approval_id} "
                    f"runs without one")
        return None


def _end_deferred_buy_turn(approval_id, bought: bool) -> None:
    """Give the turn up: at once when nothing was bought, else after
    DEFERRED_BUY_SPACING_S, so the next buy sizes on the account with this
    fill in it. Only the holder's own key is touched. Never raises."""
    try:
        import config
        r = stop_lock._redis()
        held = r.get(_DEFERRED_BUY_TURN_KEY)
        held = held.decode() if isinstance(held, bytes) else held
        if held != str(approval_id):
            return
        if bought:
            r.expire(_DEFERRED_BUY_TURN_KEY, max(1, int(config.DEFERRED_BUY_SPACING_S)))
        else:
            r.delete(_DEFERRED_BUY_TURN_KEY)
    except Exception as e:
        log.warning(f"deferred buy turn not released ({type(e).__name__}); it expires in "
                    f"{_DEFERRED_BUY_TURN_TTL_S} s")


@app.task(name="tasks.retry_deferred_entry", bind=True, max_retries=0)
def retry_deferred_entry(self, approval_id: int, gap_retry_attempt: int = 1, price_retry_attempt: int = 1,
                         recheck_attempt: int = 1):
    """Run one deferred OPEN/ADD (_retry_deferred_entry), one at a time across
    the workers. While another has the turn this one is scheduled again in
    _DEFERRED_BUY_WAIT_S with the same counters, before anything about it is
    read or recorded; if that can't be scheduled it runs now, as it did
    before turns existed."""
    args = [approval_id, gap_retry_attempt, price_retry_attempt, recheck_attempt]
    turn = _take_deferred_buy_turn(approval_id)
    if turn is False:
        try:
            retry_deferred_entry.apply_async(args=args, countdown=_DEFERRED_BUY_WAIT_S, queue="ops")
            log.info(f"retry_deferred_entry: approval #{approval_id} waits for another deferred buy")
            return
        except Exception as e:
            log.warning(f"retry_deferred_entry: approval #{approval_id} could not be put back "
                        f"({type(e).__name__}); running it now")
    bought = False
    try:
        bought = _retry_deferred_entry(*args)
    finally:
        if turn:
            _end_deferred_buy_turn(approval_id, bool(bought))


def _retry_deferred_entry(approval_id: int, gap_retry_attempt: int = 1, price_retry_attempt: int = 1,
                          recheck_attempt: int = 1) -> bool | None:
    """
    True when the order executed, else None or False.

    Retry for a new-entry (OPEN/ADD) approval that execution.execute_approved
    deferred, for any of three reasons: the market was closed at analysis
    time (scheduled via market_data.next_market_open() -- see
    execute_approved's market-hours gate, added 2026-07-28 alongside the
    5:00 AM ET wake), an opening gap hasn't yet been confirmed as holding vs.
    fading (scheduled via config.GAP_CONFIRMATION_RETRY_MINUTES -- see
    execute_approved's gap-confirmation block, added 2026-07-29), or only a
    stale price was available (scheduled via config.STALE_PRICE_RETRY_MINUTES
    -- see execute_approved's price-freshness block, added 2026-07-31).
    gap_retry_attempt and price_retry_attempt thread through the latter two
    cases independently, each counting against its own config.*_MAX_RETRIES
    so every retry chain is bounded to a fixed window after the open rather
    than deferring indefinitely. recheck_attempt counts the re-size retries
    (an unreadable re-size check) against DEFERRED_RECHECK_MAX_ATTEMPTS.

    Approvals older than DEFERRED_ENTRY_MAX_AGE_HOURS at the first retry
    after a deferral (every attempt counter at 1) are expired and sent
    back through a fresh 72B analysis instead (2026-10-27), or only expired
    when config.STALE_ENTRY_EXPIRE_ONLY is on; a later run of a gap,
    stale-price or re-size chain is not aged out. Younger ones do
    NOT re-run the analysis — they reuse execute_approved's own price-drift, gap-confirmation, and price-
    freshness guards as the safety check against firing a now-stale
    decision. If the market is somehow still closed when this fires
    (holiday, clock skew), or the gap/price still hasn't resolved,
    execute_approved's gates defer it again with a fresh retry —
    self-correcting, not a tight loop, since each retry target is strictly
    later than the last and real time keeps moving forward (and both the
    gap-confirmation and stale-price paths have their own hard retry cap).

    Before re-sizing or claiming, an OPEN/ADD also goes through the stop-out
    half of the live entry gate again (_deferred_entry_gate): a broker exit
    on the name since the verdict expires it, with an ENTRY_GATE_BLOCKED row
    (entry_gate.path "deferred_retry"). The trend half is not re-run. An ADD
    is also re-read by the add-to-loser check: with ADD_LOSER_GATE_MODE
    "enforce" an ADD now below its average cost without a judged new fact is
    expired the same way; with "shadow" it only writes an
    add_loser_gate_shadow activity row and the retry goes on.
    """
    import db
    from execution import execute_approved, last_outcome_reason

    approval = db.get_approval_by_id(approval_id)
    if not approval:
        log.warning(f"retry_deferred_entry: approval #{approval_id} not found")
        return
    if approval.get("status") != "FAILED":
        # Already handled some other way (a fresher event re-triggered
        # analysis, a human acted on it, etc.) -- don't double-execute.
        log.info(f"retry_deferred_entry: approval #{approval_id} status is "
                 f"'{approval.get('status')}', not FAILED — skipping retry")
        return
    if db.SWEPT_REASON_MARK in (approval.get("status_reason") or ""):
        # Swept out of PROCESSING: its order may already be at the broker.
        log.warning(f"retry_deferred_entry: approval #{approval_id} was swept out of PROCESSING "
                    f"— not retried; check the broker")
        return

    ticker = approval.get("ticker", "?")
    _note_deferred_retry_ran(approval_id)
    # The first retry after a deferral: every counter at 1. The gap, stale-
    # price and re-size chains each schedule their next run with their own
    # counter + 1 (a gap re-check passes only gap_retry_attempt, so the
    # others restart at 1), so a later run of a chain never matches; a
    # market-closed re-deferral schedules all three at 1 again, a new first
    # run.
    first_run = gap_retry_attempt == 1 and price_retry_attempt == 1 and recheck_attempt == 1
    if first_run:
        _pending_entry_news(approval)   # record only; first retry after each deferral

    # Stale decisions get re-analysed instead of executed (2026-10-27,
    # limitations audit finding 13). A Friday-evening approval used to fill at
    # Monday's open on 60-hour-old reasoning, guarded only by price drift.
    # Age is judged once, on the first run (limitations audit 2026-12-06
    # 15:23 #5), as _deferral_path predicts at the deferral: a gap or stale
    # chain already running is bounded by its own retry cap and is not cut
    # mid-way by the hours it spends.
    age_h = _approval_age_hours(approval)
    if first_run and age_h is not None and age_h > DEFERRED_ENTRY_MAX_AGE_HOURS:
        # Conditional: of several duplicate deliveries only the one that
        # moves the row FAILED -> EXPIRED queues the re-analysis.
        from config import STALE_ENTRY_EXPIRE_ONLY
        if not db.expire_failed_entry(approval_id,
                                      f"deferred entry {age_h:.0f}h old "
                                      f"(> {DEFERRED_ENTRY_MAX_AGE_HOURS}h), "
                                      f"{'not re-analysed' if STALE_ENTRY_EXPIRE_ONLY else 're-analysed'}"):
            log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} already expired "
                     f"or claimed — no re-analysis")
            return
        try:
            ac = _deferred_age_class(approval.get("timestamp"))
            db.log_activity("stale_entry_age", ticker,
                            f"deferred {approval.get('action', 'BUY')} #{approval_id} expired at "
                            f"{age_h:.0f}h: {ac.get('age_class', 'unknown')}", "neutral",
                            {"approval_id": approval_id, "age_h": round(age_h, 2),
                             "max_age_h": DEFERRED_ENTRY_MAX_AGE_HOURS,
                             "expire_only": bool(STALE_ENTRY_EXPIRE_ONLY), **ac})
        except Exception:
            pass
        if STALE_ENTRY_EXPIRE_ONLY:
            log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} is {age_h:.0f}h old "
                     f"(> {DEFERRED_ENTRY_MAX_AGE_HOURS}h) — expired, no re-analysis")
            return
        log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} is {age_h:.0f}h old "
                 f"(> {DEFERRED_ENTRY_MAX_AGE_HOURS}h) — expired, queued a fresh analysis")
        deep_analyze_event.apply_async(args=[{
            "ticker": ticker, "source": "stale_entry_recheck", "type": "re-analysis",
            "title": f"Re-check of a {approval.get('action', 'BUY')} approved {age_h:.0f}h ago "
                     f"that never executed",
            "text": "",
        }, None], queue=LLM_QUEUE_BULK, expires=LLM_EVENT_EXPIRES_SECONDS)
        return

    # A deferred buy executes the decision as it stood at approval time, so
    # drop it when newer information contradicts it (audit 10-28 10:53 #2).
    reason = _deferred_buy_superseded(approval)
    if reason:
        db.update_approval_status(approval_id, "EXPIRED", reason=f"superseded: {reason}")
        log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} dropped: {reason}")
        return

    # The entry gates again (_deferred_entry_gate): a broker exit since the
    # verdict (a stop fill) must not be bought straight back into, and an ADD
    # now below its average cost goes through the add-to-loser gate
    # (ADD_LOSER_GATE_MODE; in "shadow" a record only). Fails open.
    if _deferred_entry_gate(approval):
        return

    # Re-size against the account as it is now: positions, cash and caps may
    # have changed since approval (audit 10-28 10:53 #2 residual).
    shares_now = _deferred_buy_shares_now(approval)
    resized = None
    if shares_now == _RESIZE_UNREADABLE:
        # The concentration check failed closed (0 room) because positions
        # couldn't be read: not a real 0, so the approval stays FAILED and is
        # retried, not expired. Not executed either. recheck_attempt bounds
        # the retries (the age cap above runs on the first run only): an
        # approval whose age can't be read, or that ran out of attempts, is
        # expired instead.
        why = ("its age can't be read" if age_h is None
               else f"{recheck_attempt} re-size attempts" if recheck_attempt >= DEFERRED_RECHECK_MAX_ATTEMPTS
               else None)
        if why:
            if db.expire_failed_entry(approval_id, f"re-size check unreadable and {why}; expired, "
                                                   f"not executed"):
                log.warning(f"retry_deferred_entry: [{ticker}] approval #{approval_id} re-size check "
                            f"unreadable and {why}; expired")
            else:
                log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} already expired "
                         f"or claimed")
            return
        log.warning(f"retry_deferred_entry: [{ticker}] approval #{approval_id} re-size check "
                    f"unreadable; not executed, retrying in {DEFERRED_RECHECK_RETRY_MINUTES} min "
                    f"(attempt {recheck_attempt}/{DEFERRED_RECHECK_MAX_ATTEMPTS})")
        try:
            retry_deferred_entry.apply_async(args=[approval_id, gap_retry_attempt, price_retry_attempt,
                                                   recheck_attempt + 1],
                                             countdown=DEFERRED_RECHECK_RETRY_MINUTES * 60, queue="ops")
        except Exception as e:
            log.error(f"retry_deferred_entry: [{ticker}] could not schedule the re-check retry: {e}")
            try:
                import alerts
                alerts._send(
                    f"⚠️ DEFERRED ENTRY RETRY NOT SCHEDULED — {ticker} approval #{approval_id} "
                    f"({approval.get('action', '?')}): the re-size check couldn't read the account "
                    f"and the next re-check couldn't be scheduled ({str(e)[:120]}). Nothing was "
                    f"executed; check and re-approve or expire.")
                # The stuck-retry check would report the same row later.
                _mark_deferred_stuck_alerted(approval_id)
            except Exception as e2:
                log.warning(f"retry_deferred_entry: [{ticker}] scheduling-failure alert not sent: {e2}")
        return
    if shares_now is not None:
        approved = int((approval.get("risk_json") or {}).get("shares_initial") or 0)
        if shares_now <= 0:
            db.update_approval_status(approval_id, "EXPIRED",
                                      reason="re-check at execution: sizes to 0 shares now")
            log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} dropped: "
                     f"sizes to 0 shares at execution")
            return
        if shares_now < approved:
            log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} reduced "
                     f"{approved} -> {shares_now} shares at execution")
            approval = {**approval, "risk_json": {**approval["risk_json"], "shares_initial": shares_now}}
            # risk_json keeps the approved size; record why fewer were bought.
            resized = f"reduced {approved} -> {shares_now} shares at execution"

    # Claim it first: the retry used to execute while the row sat FAILED, so a
    # duplicate delivery of this task could execute it twice. A crash after
    # this leaves it PROCESSING for the sweep, which never retries it.
    if not db.claim_deferred_entry_for_retry(approval_id):
        log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} not claimed "
                 f"(already taken, swept or unreadable) — skipping")
        return
    success = execute_approved(
        approval, trigger="auto_retry",
        gap_retry_attempt=gap_retry_attempt, price_retry_attempt=price_retry_attempt,
    )
    if success:
        db.update_approval_status(approval_id, "APPROVED", reason=resized)
    else:
        # A fill left to reconcile filled: APPROVED with that reason, not FAILED.
        from execution import approval_outcome
        status, reason = approval_outcome(False)
        db.update_approval_status(approval_id, status, reason=reason)
        # A retry that ends in a real failure alerts like a first attempt
        # does; deferred again (a new retry scheduled) stays quiet.
        try:
            import alerts
            from agents.crew import _report_auto_execution_not_done
            _report_auto_execution_not_done(None, alerts._send, ticker, approval.get("action", "?"),
                                            approval_id, status, reason)
        except Exception as e:
            log.warning(f"retry_deferred_entry: [{ticker}] failure alert not sent: {e}")
    log.info(f"retry_deferred_entry: [{ticker}] approval #{approval_id} "
             f"{'executed' if success else 'still failed'} on retry "
             f"(gap_attempt={gap_retry_attempt}, price_attempt={price_retry_attempt})")
    return bool(success)


HELD_SELL_RETRY_DELAY_S = 300


@app.task(name="tasks.retry_held_sell", bind=True, max_retries=0)
def retry_held_sell(self, approval_id: int):
    """One re-execution of a model TRIM/EXIT that was held because the
    broker's resting stops couldn't be read (m127). Not a new decision: it
    runs only during market hours, while the position is still held, and
    when no newer approval or verdict exists for the ticker. The attempt and
    its outcome are appended to status_reason."""
    import db
    import ibkr
    from datetime import datetime, timezone
    from execution import execute_approved, last_outcome_reason
    from market_data import is_market_hours

    approval = db.get_approval_by_id(approval_id)
    if not approval or approval.get("status") != "FAILED":
        log.info(f"retry_held_sell: approval #{approval_id} is not FAILED; nothing to retry")
        return
    ticker = approval["ticker"]
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def note(held_reason: str, outcome: str, status: str = "FAILED") -> None:
        # Appended, so the original hold (before or after the cancel) stays readable.
        db.update_approval_status(approval_id, status, reason=f"{held_reason} | retried at {stamp}: {outcome}")

    def skip(why: str) -> None:
        # The retry runs once, so a skip is final: say so on the row (m129).
        held_reason = db.claim_failed_sell_for_retry(approval_id)
        if held_reason:
            note(held_reason, f"not retried: {why}")
        log.info(f"retry_held_sell: [{ticker}] #{approval_id} not retried, {why}")

    if not is_market_hours():
        skip("market closed")
        return
    try:
        # All positions, not get_open_position: that raises when the stop
        # filled meanwhile, which is the "nothing held" case.
        pos = next((p for p in ibkr.get_client().get_all_positions() if p.symbol == ticker), None)
        held = abs(float(pos.qty)) if pos else 0.0
    except Exception as e:
        log.warning(f"retry_held_sell: [{ticker}] #{approval_id} position read failed ({e})")
        skip("position read failed")
        return
    if held <= 0:
        # The portfolio cache can stay empty after a reconnect (the reason a
        # sale is held as "position unreadable"): confirm with the pushed
        # position read before calling it not held (review of 2232d91f).
        from execution import _pushed_shares_held
        pushed = _pushed_shares_held(ticker)
        try:
            has_record = db.get_position_stop(ticker, strict=True) is not None
        except Exception:
            has_record = True        # record unknown: check the broker afresh
        if pushed is not None and pushed <= 0 and has_record:
            # Both reads 0 while a stop record exists: one fresh reqPositions,
            # as execute_approved does before failing (review of 557595f7).
            try:
                pushed = float(ibkr.get_fresh_stock_positions(timeout=5).get(ticker, 0) or 0)
            except Exception as e:
                log.warning(f"retry_held_sell: [{ticker}] #{approval_id} fresh position read failed ({e})")
                pushed = None
        if pushed is None:
            skip("position read failed")
            return
        held = max(0.0, pushed)
    if held <= 0:
        held_reason = db.claim_failed_sell_for_retry(approval_id)
        if held_reason:
            note(held_reason, "not sent, no position held")
        return
    newer = db.has_newer_ticker_activity(ticker, approval_id, approval.get("timestamp"))
    if newer is None:
        skip("newer-activity check failed")
        return
    if newer:
        held_reason = db.claim_failed_sell_for_retry(approval_id)
        if held_reason:
            note(held_reason, "not sent, superseded by a newer approval or verdict")
        log.info(f"retry_held_sell: [{ticker}] #{approval_id} not retried (superseded)")
        return
    held_reason = db.claim_failed_sell_for_retry(approval_id)
    if not held_reason:
        log.info(f"retry_held_sell: [{ticker}] #{approval_id} already retried or changed; skipping")
        return
    success, outcome = False, "error before an outcome"
    try:
        success = execute_approved(approval, trigger="held_sell_retry")
        outcome = "executed" if success else last_outcome_reason()
    finally:
        # Always leave the claimed row with a final status (professor M135);
        # a fill left to reconcile filled, so it is APPROVED.
        from execution import approval_outcome
        note(held_reason, outcome, approval_outcome(success)[0])
    log.info(f"retry_held_sell: [{ticker}] #{approval_id} {'executed' if success else 'still failed'} on retry")


DEFERRED_ENTRY_MAX_AGE_HOURS = 16
# _deferred_buy_shares_now's answer when the re-size couldn't be done (positions
# or the halt check unreadable, or the re-size raised): the buy is neither sized
# nor expired, and is not executed at the approved size; it waits for a retry.
_RESIZE_UNREADABLE = "concentration_unreadable"
# position_risk_cap read values that are real states, not read failures.
_PRC_REAL_STATES = ("ok", "held with no stop record", "no stop below the price",
                    "stop record but no broker position")
DEFERRED_RECHECK_RETRY_MINUTES = 5
DEFERRED_RECHECK_MAX_ATTEMPTS = 200   # about 16 h at 5 min


def _deferred_buy_shares_now(approval: dict) -> int | None:
    """Shares a deferred OPEN/ADD would get if sized now (sizing + concentration
    caps on the live account, at the price it was approved at). None when it
    isn't a buy or has no sizing price (then the approved size stands);
    _RESIZE_UNREADABLE when the re-check itself fails, so the buy waits for a
    retry instead of going at the approved size (roadmap 00 b)."""
    if approval.get("action") not in ("OPEN", "ADD"):
        return None
    risk_json = approval.get("risk_json") or {}
    price = risk_json.get("price_at_sizing")
    if not price:
        return None
    try:
        import ibkr
        from agents.market_regime import get_cached_regime
        from risk_manager import RiskManager
        regime = (get_cached_regime() or {}).get("regime", "Neutral")
        bucket = approval.get("thesis_bucket") or "Accelerator"
        rm = RiskManager(ibkr.get_client())
        sizing = rm.size_position(approval["ticker"], int(approval.get("conviction") or 5),
                                  bucket, regime, float(price))
        if sizing.get("halt_unknown") is True:
            # One unreadable check mustn't expire the buy for good, nor let
            # it go at the approved size: keep it for a retry.
            log.warning(f"retry_deferred_entry: [{approval.get('ticker')}] halt check "
                        f"unreadable; not executed, kept for a retry")
            return _RESIZE_UNREADABLE
        prc = sizing.get("position_risk_cap")
        if isinstance(prc, dict) and prc.get("enforced") and prc.get("read") not in _PRC_REAL_STATES:
            # A failed read inside the whole-position cap is not a real 0.
            log.warning(f"retry_deferred_entry: [{approval.get('ticker')}] position risk "
                        f"check unreadable ({prc.get('read')}); not executed, kept for a retry")
            return _RESIZE_UNREADABLE
        shares = rm.shares_after_concentration(approval["ticker"], sizing, bucket,
                                               name_cap=True, price=float(price))
        if getattr(rm, "last_concentration_errored", False) is True:
            return _RESIZE_UNREADABLE
        name_cap = getattr(rm, "last_name_cap", None)
        if isinstance(name_cap, dict) and name_cap.get("outcome") == "errored":
            return _RESIZE_UNREADABLE
        return shares
    except Exception as e:
        log.warning(f"retry_deferred_entry: [{approval.get('ticker')}] re-size failed; "
                    f"not executed, kept for a retry: {e}")
        return _RESIZE_UNREADABLE


def _deferred_buy_superseded(approval: dict) -> str | None:
    """Why a deferred OPEN/ADD should not execute, or None if it still stands:
    a later approval for the same ticker exists, or a later analyst verdict
    on the ticker is not a buy (WATCH, HOLD, TRIM, EXIT, ...)."""
    from datetime import timezone
    import db
    if approval.get("action") not in ("OPEN", "ADD"):
        return None
    ticker = approval.get("ticker")
    if db.has_newer_buy_approval(ticker, approval["id"]):
        return "a newer buy approval for the same ticker exists"
    ts = approval.get("timestamp")
    latest = db.get_latest_signal_for(ticker)
    if ts and latest and latest.get("timestamp") and latest.get("signal") not in ("OPEN", "ADD"):
        lts = latest["timestamp"]
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if lts.tzinfo is None:
            lts = lts.replace(tzinfo=timezone.utc)
        if lts > ts:
            return (f"newer {latest['signal']} verdict (confidence "
                    f"{latest.get('confidence', 0):g}) at {lts:%Y-%m-%d %H:%M} UTC")
    return None


def _approval_age_hours(approval: dict) -> float | None:
    from datetime import datetime, timezone
    ts = approval.get("timestamp")
    if not isinstance(ts, datetime):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds() / 3600



def _deferred_age_class(approved_at, now=None) -> dict:
    """Record-only (roadmap 04hg #2): where a deferred entry's age came from,
    for the stale_entry_age row written when the age rule expires it.
    approved_session is market_data.market_session at approval; opens_passed
    counts regular-session opens strictly after approval and at or before
    now; non_trading_days counts weekend and holiday dates strictly between
    the two New York dates. age_class, first match: multi_session (2+ opens
    passed), weekend_holiday (a non-trading date in between), overnight
    (approved after the close or before the open, one open passed),
    prior_session (approved in a session, one open passed), same_session (no
    open passed). Nothing reads it. Never raises; {} on bad input."""
    from datetime import datetime, timedelta, timezone
    try:
        import market_data
        from zoneinfo import ZoneInfo
        if not isinstance(approved_at, datetime):
            return {}
        if approved_at.tzinfo is None:
            approved_at = approved_at.replace(tzinfo=timezone.utc)
        now = now or datetime.now(timezone.utc)
        et = ZoneInfo("America/New_York")
        opens, t = 0, approved_at
        for _ in range(30):
            nxt = market_data.next_market_open(t + timedelta(seconds=1))
            if nxt > now:
                break
            opens, t = opens + 1, nxt
        d0, d1 = approved_at.astimezone(et).date(), now.astimezone(et).date()
        closed, d = 0, d0 + timedelta(days=1)
        while d < d1 and closed < 30:
            if market_data._session(d) is None:
                closed += 1
            d += timedelta(days=1)
        sess = market_data.market_session(approved_at)
        if opens >= 2:
            cls = "multi_session"
        elif closed:
            cls = "weekend_holiday"
        elif opens == 1:
            cls = "prior_session" if sess == "rth" else "overnight"
        else:
            cls = "same_session"
        return {"age_class": cls, "approved_session": sess,
                "approved_weekday": approved_at.astimezone(et).strftime("%a"),
                "opens_passed": opens, "non_trading_days": closed,
                "now_session": market_data.market_session(now)}
    except Exception:
        return {}

_DONE_UNFILLED = {"Cancelled", "ApiCancelled", "Inactive"}


def _backfill_perm_ids(pending: list[dict]) -> None:
    """A row logged before TWS assigned its permId has none (professor M127).
    Fill it from the open orders while the order still works, only when
    exactly one open market order has that orderId, symbol, side and
    quantity, and only for today's rows: our market orders are DAY orders,
    and orderId alone is per client, so an old row could match another
    client's stop (m102, review of 0a80ce7). Never raises."""
    from zoneinfo import ZoneInfo
    from datetime import datetime
    et = ZoneInfo("America/New_York")
    today = datetime.now(et).date()
    missing = [o for o in pending if not o.get("perm_id") and o.get("created_at") is not None
               and o["created_at"].astimezone(et).date() == today]
    if not missing:
        return
    import db
    import ibkr
    try:
        open_orders = ibkr.get_open_orders()
    except Exception as e:
        log.warning(f"reconcile: open-order read for the permId backfill failed: {e}")
        return
    for order in missing:
        hits = [o for o in open_orders if o.get("order_id") == order["broker_order_id"]
                and o.get("ticker") == order["ticker"] and (o.get("action") or "").upper() == order["side"]
                and o.get("order_type") == "MKT" and order.get("qty") is not None
                and abs(float(o.get("qty") or 0) - float(order["qty"])) < 1e-6 and o.get("perm_id")]
        if len(hits) == 1:
            try:
                if db.set_order_perm_id(order["id"], hits[0]["perm_id"]):
                    order["perm_id"] = hits[0]["perm_id"]
            except Exception as e:
                log.warning(f"[{order['ticker']}] reconcile: permId backfill failed: {e}")


def _resolve_if_cancelled(order: dict, completed: dict) -> None:
    """An unconfirmed/partial order with no new fill used to stay open forever
    when the broker had cancelled or rejected it, so the stale-stop branch
    waited on it until midnight and the stop fill was then missed as no_fill
    (professor M127). Marks the row cancelled only when today's completed
    orders show it Cancelled/ApiCancelled/Inactive (matched on permId, symbol
    and side) with exactly the recorded fill. Not found, no permId, or any
    error: unknown, so it keeps waiting. A larger broker fill than recorded is
    a late fill the execution lookup missed: alerted, not marked."""
    import db
    import ibkr
    ticker, perm = order["ticker"], order.get("perm_id")
    if not perm:
        return
    if "rows" not in completed:
        try:
            completed["rows"] = ibkr.get_completed_orders()
        except Exception as e:
            log.warning(f"reconcile: completed-order read failed: {e}")
            completed["rows"] = None
    rows = completed["rows"]
    if not rows:
        return
    hit = next((c for c in rows if c["perm_id"] == perm and c["ticker"] == ticker
                and c["action"] == order["side"]), None)
    if not hit or hit["status"] not in _DONE_UNFILLED or hit["filled_qty"] is None:
        return
    recorded = order.get("filled_qty") or 0.0
    if hit["filled_qty"] > recorded + 1e-4:
        log.error(f"[{ticker}] reconcile: order {order['broker_order_id']} is {hit['status']} with "
                  f"{hit['filled_qty']:g} filled at the broker but {recorded:g} recorded, and no execution "
                  f"was found; left open")
        try:
            if _reconcile_alert_due(f"fill_mismatch_{order['id']}"):
                import alerts
                alerts._send(f"⚠️ FILL NOT RECORDED — <b>{ticker}</b>\nThe broker shows "
                             f"{hit['filled_qty']:g} shares filled on a {order['side']} it reports "
                             f"{hit['status']}, but the bot recorded {recorded:g} and found no execution. "
                             f"Check the trade in TWS.")
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: fill-mismatch alert failed: {e}")
        return
    if hit["filled_qty"] < recorded - 1e-4:
        log.warning(f"[{ticker}] reconcile: order {order['broker_order_id']} shows less filled at the broker "
                    f"({hit['filled_qty']:g}) than recorded ({recorded:g}); left open")
        return
    if not db.mark_order_cancelled(order["id"], recorded):
        return
    log.warning(f"[{ticker}] reconcile: order {order['broker_order_id']} ({order['side']} "
                f"{order.get('intent')}) is {hit['status']} at the broker with {recorded:g} filled; "
                f"marked cancelled, the rest never sold")
    if order.get("side") == "SELL":
        # The stops were cancelled before this sell, and its unsold shares
        # (all of them if nothing filled) had no stop coming back: the queued
        # re-protect places the recorded stop on what is still held and drops
        # out if the position is flat (audit 2026-11-02 #2).
        try:
            _queue_reprotect(ticker, {"intent": "RESTORE"}, None)
        except Exception as e:
            log.error(f"[{ticker}] reconcile: could not queue the stop after a cancelled sell: {e}")
            try:
                import alerts
                alerts._send(f"🚨 CHECK STOPS — <b>{ticker}</b>\nA SELL was cancelled at the broker "
                             f"and the stop retry could not be queued. Check TWS and protect the "
                             f"unsold shares.")
            except Exception:
                pass
    # A cancelled part-filled exit leaves its outcome to the stale-stop and
    # sweep paths: a flat position means another sale finished it, and the
    # exit price of that mixed close is Luke's open question (review of
    # 0a80ce7).


@app.task(name="tasks.reconcile_unconfirmed_orders", bind=True, max_retries=2)
def reconcile_unconfirmed_orders(self):
    """
    Catches late fills that land after ibkr.place_market_order's fill-wait
    window already gave up. Incident 2026-07-28: a CRWD BUY (144 shares,
    order 764) filled 12s after the 30s wait closed -- see
    place_market_order's wall-clock-timing fix docstring for the bug that
    caused the false "no fill" in the first place. The order was correctly
    logged status='unconfirmed' (never fabricate a fill we didn't see), but
    nothing ever went back to check whether it filled anyway, so a real
    ~$26K position sat live at the broker all day with no stop and no trade
    record -- invisible to every other safety system, since they all read
    the DB, not the broker directly.

    Runs against every 'unconfirmed' order from the last 30 days, checking
    IBKR's own execution record (ibkr.get_fill_for_order) rather than
    trusting the original wait-window snapshot. A match here is a
    confirmed broker execution, not a guess -- recording it doesn't fall
    under the "never fabricate a fill" rule that governs the unconfirmed
    path itself.

    Incident 2026-07-30: this originally looked back only 24h, on the
    assumption a stale snapshot would get caught quickly. In practice 8
    orders across 7 tickers (SNOW, AMD x2, TSLA, CRM, AMKR, ORCL, CRWD)
    aged past that window unreconciled over the course of a week -- for
    AMD and ORCL specifically, the un-reconciled fill left real shares at
    the broker with no DB record and no stop, invisible to every other
    safety check the same way the original CRWD incident was. 30 days is
    deliberately generous rather than tuned to "how long this should
    normally take" -- an order stuck unconfirmed this long is itself a
    symptom of a bug elsewhere, and the check is cheap (one indexed query)
    however far back it looks.
    """
    import db
    import ibkr
    import alerts
    from datetime import timedelta

    # One run at a time: lock waits and broker calls can now make a run
    # outlast the 300 s schedule, and two runs would book the same fill
    # (audit 22:53, A2253-5). The key expires on its own if a run dies.
    # Renewed while the run lasts; without Redis the run is skipped rather
    # than run unguarded (audit 00:53, A0053-6).
    _run_singleton("reconcile_unconfirmed_orders",
                   lambda: _late_fill_shadow_buffered(_reconcile_unconfirmed_orders_locked, self))


_UNTRACKED_STATE_KEY = "untracked_orders"
_UNTRACKED_REDIS_PREFIX = "helios:untracked_order:"


def _untracked_key(row: dict) -> str:
    return f"{row.get('ticker')}:{row.get('side')}:{row.get('perm_id') or ''}:{row.get('broker_order_id')}"


def _save_untracked_order(row: dict) -> bool:
    """Keep an 'unconfirmed' orders row that could not be written, so the
    next reconcile run can write it and then find a late fill (audit
    2026-11-02 #7). Stored in Redis and in system_state: a DB outage that
    lost the row can lose the state write too. True if either store took it."""
    import db
    rec = {k: row.get(k) for k in ("ticker", "side", "order_type", "qty", "broker_order_id",
                                   "perm_id", "decision_price", "approval_id", "status",
                                   "intent", "stop_price", "submitted_at", "submit_price")}
    rec = json.loads(json.dumps(rec, default=str))   # submitted_at is a datetime: ISO text
    key = _untracked_key(rec)
    saved = False
    try:
        stop_lock._redis().set(_UNTRACKED_REDIS_PREFIX + key, json.dumps(rec, default=str),
                               ex=30 * 86400)
        saved = True
    except Exception as e:
        log.error(f"[{rec['ticker']}] untracked order not saved to Redis: {e}")
    try:
        def add(pending):
            pending[key] = rec
            return pending
        _reprotect_queue_edit(add, key=_UNTRACKED_STATE_KEY)
        saved = saved or key in json.loads(db.get_state(_UNTRACKED_STATE_KEY) or "{}")
    except Exception as e:
        log.error(f"[{rec['ticker']}] untracked order not saved to system_state: {e}")
    return saved


def _retry_untracked_orders() -> None:
    """Write each saved untracked order's row (once: an existing row for that
    broker order counts as written), then drop it from both stores. Runs at
    the start of every reconcile_unconfirmed_orders, so the row is in the
    order list the same run reads."""
    import db
    found: dict[str, dict] = {}
    r = None
    try:
        r = stop_lock._redis()
        for k in r.scan_iter(_UNTRACKED_REDIS_PREFIX + "*"):
            k = k.decode() if isinstance(k, bytes) else k
            v = r.get(k)
            if v:
                found[k[len(_UNTRACKED_REDIS_PREFIX):]] = json.loads(v)
    except Exception as e:
        log.warning(f"reconcile: untracked-order read from Redis failed: {e}")
    try:
        found.update(json.loads(db.get_state(_UNTRACKED_STATE_KEY) or "{}"))
    except Exception as e:
        log.warning(f"reconcile: untracked-order read from system_state failed: {e}")
    done = []
    for key, rec in found.items():
        if not rec.get("perm_id") and rec.get("broker_order_id") is None:
            # Nothing to match a broker order or a late fill on, and no way to
            # tell a written row apart: writing it would add one every cycle.
            # Alert once and drop it.
            log.error(f"[{rec.get('ticker')}] reconcile: untracked order has no perm id or order id; "
                      f"dropped, needs a manual check")
            try:
                import alerts
                alerts._send(f"🚨 ORDER UNTRACKED — <b>{rec.get('ticker')}</b>\nA {rec.get('side')} "
                             f"{rec.get('qty')} order with no order id or perm id could not be logged, "
                             f"so reconcile cannot follow it. Check TWS for a fill and protect any "
                             f"shares by hand.")
            except Exception as e:
                log.error(f"reconcile: untracked-order alert failed: {e}")
            done.append(key)
            continue
        try:
            exists = db.order_row_exists(rec["ticker"], rec["side"], rec.get("broker_order_id"),
                                         rec.get("perm_id"))
            if not exists and (db.log_order(**rec) or -1) <= 0:
                log.error(f"[{rec['ticker']}] reconcile: untracked order row still not written")
                continue
        except Exception as e:
            log.error(f"[{rec.get('ticker')}] reconcile: untracked order row retry failed: {e}")
            continue
        log.warning(f"[{rec['ticker']}] reconcile: untracked order {rec.get('broker_order_id')} "
                    f"now has its orders row")
        done.append(key)
    if not done:
        return
    for key in done:
        try:
            if r is not None:
                r.delete(_UNTRACKED_REDIS_PREFIX + key)
        except Exception as e:
            log.warning(f"reconcile: could not drop untracked order {key} from Redis: {e}")
    try:
        def drop(pending):
            for key in done:
                pending.pop(key, None)
            return pending
        _reprotect_queue_edit(drop, key=_UNTRACKED_STATE_KEY)
    except Exception as e:
        log.warning(f"reconcile: could not drop untracked orders from system_state: {e}")


def _adopt_orphaned_submitted_orders() -> None:
    """Hand rows written before a fill wait whose worker never came back
    (killed during the wait) to this run as 'unconfirmed', so a late fill is
    booked once by the loop below. Never raises."""
    import db
    try:
        adopted = db.adopt_orphaned_submitted_orders()
    except Exception as e:
        log.warning(f"reconcile: orphaned-order adoption failed: {e}")
        return
    for o in adopted or []:
        log.warning(f"[{o['ticker']}] reconcile: order {o['broker_order_id']} ({o['side']}) was still "
                    f"in its fill wait with no outcome recorded (worker stopped?); now unconfirmed")


def _orphan_fill_already_booked(order: dict, fill: dict, total_qty: float, total_avg: float,
                                complete: bool) -> tuple[bool, float]:
    """For an order adopted from its fill wait, how much of its fill the
    execution path already booked (its order-row update was lost, or the
    worker died after the trade row): db.trade_logged_near, the summed
    quantity of the execution path's own trades rows for this order (same
    symbol, side and env, its reason, from 5 s before the order row up to the
    next same-side order row for the ticker, capped at 20 min). Returns
    (skip, booked):
    - nothing booked: (False, 0.0), book the fill as usual;
    - booked == the broker's fill: the order is marked filled with no trade
      row, outcome or stop work, one alert; (True, 0.0);
    - booked < the broker's fill: the order is marked 'partial' at the booked
      quantity and (False, booked) returned, so the caller books only the
      difference through the usual late-fill code; one alert;
    - booked > the broker's fill: nothing is marked, an alert (throttled);
      (True, 0.0).
    Also (True, 0.0) when the check or the mark fails (wait a cycle rather
    than book twice). Never raises."""
    import db
    ticker, side, oid = order["ticker"], order["side"], order["broker_order_id"]
    try:
        booked = float(db.trade_logged_near(ticker, side, order["created_at"],
                                            intent=order.get("intent"),
                                            order_id=order["id"]) or 0.0)
    except Exception as e:
        log.warning(f"[{ticker}] reconcile: booked-trade check failed for orphaned order "
                    f"{oid}; retrying next cycle: {e}")
        return True, 0.0
    if booked <= 1e-6:
        return False, 0.0

    def _alert(text: str) -> None:
        try:
            import alerts
            alerts._send(f"⚠️ ORDER ROW REPAIRED — <b>{ticker}</b>\n{text}")
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: order-row repair alert failed: {e}")

    if booked > total_qty + 1e-4:
        log.error(f"[{ticker}] reconcile: orphaned order {oid} filled {total_qty:g} at the broker "
                  f"but {booked:g} is already booked near it; nothing marked")
        try:
            due = _reconcile_alert_due(f"orphan_overbooked_{order['id']}")
        except Exception:
            due = True
        if due:
            _alert(f"The {side} order {oid} filled {total_qty:g} at the broker, but {booked:g} "
                   f"shares of {side} trades are recorded around it. Nothing was marked or "
                   f"booked; check the trade rows against TWS.")
        return True, 0.0

    if abs(booked - total_qty) <= 1e-4:
        if db.update_order_fill(order["id"], fill_price=total_avg, filled_qty=total_qty,
                                status="filled" if complete else "partial", expect_filled_qty=0.0,
                                filled_at=fill.get("fill_time"),
                                filled_at_source=fill.get("fill_time_source")) is False:
            log.error(f"[{ticker}] reconcile: could not mark orphaned order {order['id']} filled")
            return True, 0.0
        log.warning(f"[{ticker}] reconcile: orphaned order {oid} already has trade rows for "
                    f"{booked:g}; marked {total_qty:g} filled without booking it again")
        _alert(f"The {side} order {oid} filled {total_qty:g} @ ${total_avg:.2f} at the broker; "
               f"{booked:g} was already recorded in trades but the order row was not. The row "
               f"is now marked {total_qty:g} filled and nothing else was booked. Check the stop "
               f"against TWS.")
        return True, 0.0

    if db.update_order_fill(order["id"], fill_price=total_avg, filled_qty=booked, status="partial",
                            expect_filled_qty=0.0, filled_at=fill.get("fill_time"),
                            filled_at_source=fill.get("fill_time_source")) is False:
        log.error(f"[{ticker}] reconcile: could not mark orphaned order {order['id']} "
                  f"partial at {booked:g}")
        return True, 0.0
    rest = round(total_qty - booked, 4)
    log.warning(f"[{ticker}] reconcile: orphaned order {oid} has {booked:g} of {total_qty:g} "
                f"already booked; booking the other {rest:g}")
    _alert(f"The {side} order {oid} filled {total_qty:g} @ ${total_avg:.2f} at the broker; "
           f"{booked:g} was already recorded in trades but the order row was not. The row is "
           f"marked {booked:g} and only the other {rest:g} is booked as a late fill.")
    return False, booked


def _reconcile_unconfirmed_orders_locked(task):
    import db
    import ibkr
    import alerts
    from datetime import timedelta

    # Queued retries first: they don't need the order list, and a failed
    # load must not hold back a stop (review of 1492b13). A task.retry rerun
    # (below, 120 s later) still tries each queued stop but doesn't count it:
    # the try and wait budgets are in 5-min reconcile cycles, so a rerun
    # counting would send "STOP NOT PLACED (~10 min)" after ~2 min (m121).
    retries = getattr(getattr(task, "request", None), "retries", 0)
    count_budget = not (isinstance(retries, int) and retries > 0)
    _retry_untracked_orders()
    _retry_pending_reprotects(count_budget=count_budget)
    _retry_pending_buy_outcomes(count_budget=count_budget)
    _adopt_orphaned_submitted_orders()
    _recover_trade_pending_orders()

    try:
        pending = db.get_unconfirmed_orders(max_age_hours=24 * 30)
    except Exception as e:
        log.error(f"reconcile_unconfirmed_orders: could not load unconfirmed orders: {e}")
        raise task.retry(exc=e, countdown=120)

    _backfill_perm_ids(pending)
    completed: dict = {}   # today's completed orders, read once per run (M127)

    for order in pending:
        ticker = order["ticker"]
        if order.get("reconcile_note") in db.TRADE_PENDING_NOTES:
            # A part fill whose trade row isn't confirmed yet: its recorded
            # part is booked (or found) by _recover_trade_pending_orders
            # first, and only then the rest here.
            continue
        try:
            # A row written after the fill wait (the fallback when the
            # early write failed) can postdate a partial: allow a margin.
            placed_at = order.get("created_at")
            if placed_at is not None:
                placed_at -= timedelta(minutes=5)
            fill = ibkr.get_fill_for_order(order["broker_order_id"], ticker=ticker,
                                           side=order["side"], placed_at=placed_at,
                                           perm_id=order.get("perm_id"))
        except Exception as e:
            log.warning(f"[{ticker}] reconcile_unconfirmed_orders: fill lookup failed for "
                        f"order {order['broker_order_id']}: {e}")
            continue
        if not fill:
            _resolve_if_cancelled(order, completed)   # done only if the broker says so
            continue

        # A 'partial' order already has some shares recorded: log only the
        # new ones, at their own average price (professor M-4).
        total_qty, total_avg = fill["filled_qty"], fill["fill_price"]
        prev_qty = order.get("filled_qty") or 0.0
        fill_qty = round(total_qty - prev_qty, 4)
        if fill_qty <= 0:
            _resolve_if_cancelled(order, completed)
            continue
        fill_price = ((total_qty * total_avg - prev_qty * (order.get("fill_price") or total_avg))
                      / fill_qty) if prev_qty else total_avg
        complete = order.get("qty") is None or total_qty >= float(order["qty"]) - 1e-6
        log.warning(f"[{ticker}] Late fill found for order {order['broker_order_id']}: "
                    f"{order['side']} {fill_qty} @ ${fill_price:.2f} — was recorded "
                    f"unconfirmed, reconciling now"
                    + ("" if complete else f" ({total_qty:g} of {order['qty']:g} filled)"))

        if order.get("reconcile_note") == db.ORPHANED_FILL_WAIT_NOTE and not prev_qty:
            skip, booked = _orphan_fill_already_booked(order, fill, total_qty, total_avg, complete)
            if skip:
                continue
            if booked:
                # The row now records the booked part: book only the rest,
                # as for any partial (expect_filled_qty below = booked).
                prev_qty = booked
                order = {**order, "filled_qty": booked, "fill_price": total_avg}
                fill_qty = round(total_qty - prev_qty, 4)
                fill_price = total_avg

        intent = order.get("intent")
        # Mark the order first: if that write fails, stop here, or the next
        # cycle would log the same trade again and re-place a BUY stop
        # (professor M51). A failed log_trade after this is spilled.
        # This write, the orphan marks in _orphan_fill_already_booked and
        # _book_late_fill's stop records keep the fast connect
        # retry (connect_retry left True) although a stop is placed after them:
        # here a failed write skips or defers the stop by a whole reconcile
        # cycle, and the re-protect reads its level back from the record, so a
        # one-attempt failure would protect later, not sooner.
        if db.update_order_fill(order["id"], fill_price=total_avg, filled_qty=total_qty,
                                status="filled" if complete else "partial",
                                expect_filled_qty=prev_qty, filled_at=fill.get("fill_time"),
                                filled_at_source=fill.get("fill_time_source")) is False:
            log.error(f"[{ticker}] reconcile: could not mark order {order['id']} filled; "
                      f"trade not logged this cycle")
            continue
        _book_late_fill(order, fill_qty, fill_price, total_avg, prev_qty,
                        fill_time=fill.get("fill_time"),
                        fill_time_source=fill.get("fill_time_source"))


def _stop_record_is_this_orders(ticker: str, since, fill_price: float,
                                approval: dict | None = None) -> bool:
    """For a trade_pending BUY being recovered: True if the ticker's stop
    record was written by this order's own execution path (its stop work ran
    though its trade row failed), so it must be kept: rewriting it would
    reset a stop that may since have trailed or taken its profit target, and
    for a manual BUY swap the ATR stop for the flat fallback.

    It is this order's only if every field the execution path writes once
    and nothing later changes matches what it would have written:
    - updated_at not before the order row (a leftover of an earlier, closed
      position was written before it);
    - entry_price equal to the fill, to the cent;
    - for an approval order, stop_method, thesis_bucket and conviction as
      the approval gives them (execute_approved's upsert);
    - for a manual BUY, a stop_method set and execute_manual's conviction
      (its default; the dashboard and !urgent, the only manual BUY callers,
      both use it). Its bucket comes from the caller and its method from
      calculate_stop, which the approval path shares, so a manual record is
      told apart by fewer fields than an approval one.
    A trail, a profit target or a re-placement change stop_price,
    trailing_active, profit_target_taken and updated_at, never these, so a
    record that has trailed since is still recognised (and kept). A closed
    position's leftover whose updated_at a later write bumped (a re-stop sets
    its broker order id) would need the same entry to the cent and the same
    method, bucket and conviction to be taken for this one.

    Anything else returns False and the caller writes the record as before.
    That keeps the established rule that a re-entry never inherits an old
    position's level (audit 00:53, A0053-5): a "tighter of old and new" upsert
    would keep a leftover level, which can sit at or above the market. On a
    read error: keep only if a record exists (db.get_position_stop), so a
    fresh OPEN still gets its record. False when since is None (not a
    recovery). Never raises."""
    if since is None:
        return False
    import db
    from datetime import timedelta
    try:
        rec = db.position_stop_written(ticker)
    except Exception as e:
        try:
            exists = db.get_position_stop(ticker) is not None
        except Exception:
            exists = False   # the caller's own read decides, as before this check
        log.error(f"[{ticker}] reconcile: stop record read failed ({e}); "
                  + ("keeping the existing record" if exists else "no record, writing it"))
        return exists
    if not rec:
        return False
    updated_at, entry = rec.get("updated_at"), rec.get("entry_price")
    if updated_at is None or updated_at < since - timedelta(seconds=5):
        return False
    if not entry or not fill_price or abs(entry - float(fill_price)) >= 0.005:
        return False
    if approval is not None:
        risk_json = approval.get("risk_json") or {}
        if (rec.get("stop_method") != risk_json.get("stop_method", "")
                or rec.get("thesis_bucket") != approval.get("thesis_bucket", "Accelerator")
                or rec.get("conviction") != approval.get("conviction", 5)):
            return False
    else:
        import inspect
        import execution
        manual_conviction = inspect.signature(execution.execute_manual).parameters["conviction"].default
        if not rec.get("stop_method") or rec.get("conviction") != manual_conviction:
            return False
    log.warning(f"[{ticker}] reconcile: the stop record was written for this order "
                f"(entry ${entry:.2f}); kept, not rewritten")
    try:
        import alerts
        alerts._send(f"ℹ️ STOP RECORD KEPT — <b>{ticker}</b>\nThe recovered BUY's stop record was "
                     f"already written by its execution, so it was left as is (only missing "
                     f"cover is placed).")
    except Exception as e:
        log.warning(f"[{ticker}] reconcile: stop-record-kept alert failed: {e}")
    return True


def _late_fill_reason(intent: str | None, why: str) -> str:
    return f"{intent + ' ' if intent else ''}Late-fill reconciled ({why})"


# Per-order pass counter for the late_fill_held_before row (a late OPEN can
# be booked over several reconcile passes); the readout de-duplicates by
# order_id. A failed Redis call leaves pass_no None.
_LATE_FILL_HELD_PASS_KEY = "helios:late_fill_held_pass:{order_id}"
_LATE_FILL_HELD_PASS_TTL_S = 14 * 86400
_LATE_FILL_HELD_EXEC_TIMEOUT_S = 5   # the order's fill re-read; it never drops the session
# created_at is the DB's NOW() after submission and execution times are whole
# seconds: the same margin as reconcile's fill lookup, or the first execution
# is left out (orderId, ticker and side still guard the match).
_LATE_FILL_HELD_EXEC_MARGIN_S = 300


def _late_fill_held_applies(order: dict, approval: dict, mode) -> bool:
    return (mode in ("shadow", "enforce") and approval.get("action") == "OPEN"
            and bool(order.get("id")))


def _late_fill_held_mode():
    import config
    return getattr(config, "LATE_FILL_HELD_BEFORE_MODE", None)


def _late_fill_held_decide(order: dict, approval: dict, fill_qty: float, prev_qty: float,
                           mode: str) -> dict | None:
    """Roadmap 04ah: what a late fill of an OPEN with a stored held count
    (orders.held_before_qty) would be booked as. None when no count is
    stored. Else the row's fields, "action_would" among them: "ADD" only when
    ALL the old shares are provably still held:
      - held_now (this process's position cache, ibkr.cached_stock_qty: no
        request, no reconnect, can't drop the session the stop needs), then
      - one executions pass after it (ibkr.order_exec_check, bounded, no
        session drop) since created_at minus _LATE_FILL_HELD_EXEC_MARGIN_S:
        this order's cumulative fill, the larger of that and the fill booked
        so far (if the pass fails, the order's whole qty: a still-filling
        order can't pass for old shares); and no SLD execution of the ticker
        (a sale since may not be in the cache yet) and no BOT execution of it
        under another order id,
      - no other BUY order row for the ticker created or filled since, or
        still working (db.count_other_buy_orders_since; its shares would read
        as old), and
      - held_now - that cumulative fill >= the stored count.
    Anything unknown gives "OPEN" (today's behaviour). Raises on errors."""
    action = approval.get("action")
    ticker = order.get("ticker")
    import db
    stored = db.get_order_held_before(order["id"])
    if stored is None:
        return None
    booked = round(float(prev_qty or 0) + float(fill_qty), 4)
    try:
        order_qty = float(order.get("qty") or 0)
    except (TypeError, ValueError):
        order_qty = 0.0
    rec = {"order_id": order["id"], "approval_id": approval.get("id"), "ticker": ticker,
           "stored_held_before": stored, "held_now": None, "held_read": "not_needed",
           "order_filled_qty": booked, "order_qty": order_qty, "fill_reread": None,
           "fill_reread_read": "not_needed", "cum_fill_used": None,
           "sld_execs_since": None, "other_bot_execs_since": None,
           "other_buys_since": None, "prev_qty": float(prev_qty or 0),
           "fill_qty": float(fill_qty), "action_today": action, "mode": mode}
    would = "OPEN"
    if stored > 0:
        import ibkr
        try:
            rec["held_now"], rec["held_read"] = float(ibkr.cached_stock_qty(ticker)), "ok"
        except Exception as e:
            rec["held_read"] = f"error: {type(e).__name__}"
        if rec["held_read"] == "ok" and not order.get("broker_order_id"):
            rec["fill_reread_read"] = "no_broker_order_id"
        elif rec["held_read"] == "ok":
            from datetime import timedelta
            since = order.get("created_at")
            if since is not None:
                since = since - timedelta(seconds=_LATE_FILL_HELD_EXEC_MARGIN_S)
            try:
                chk = ibkr.order_exec_check(order.get("broker_order_id"), ticker, placed_at=since,
                                            timeout=_LATE_FILL_HELD_EXEC_TIMEOUT_S)
                rec["fill_reread"] = float(chk["own_bot"])
                rec["sld_execs_since"] = int(chk["sld"])
                rec["other_bot_execs_since"] = int(chk["other_bot"])
                rec["fill_reread_read"] = "ok"
            except Exception as e:
                rec["fill_reread_read"] = f"error: {type(e).__name__}"
        if rec["held_read"] == "ok":
            rec["cum_fill_used"] = (max(booked, rec["fill_reread"]) if rec["fill_reread_read"] == "ok"
                                    else max(booked, order_qty))
            if order.get("created_at") is not None:
                rec["other_buys_since"] = db.count_other_buy_orders_since(
                    ticker, order["created_at"], order["id"])
            if (rec["other_buys_since"] == 0
                    and not rec["sld_execs_since"] and not rec["other_bot_execs_since"]
                    and rec["held_now"] - rec["cum_fill_used"] >= stored - 1e-6):
                would = "ADD"
    rec["action_would"] = would
    rec["applied"] = mode == "enforce" and would != action
    return rec


def _late_fill_shared_fresh() -> tuple[dict | None, str]:
    """One fresh reqPositions read for the shadow rows of a reconcile flush
    (shared through _LATE_FILL_SHADOW.fresh while _late_fill_shadow_buffered
    writes them), or a read of its own outside a run. Record only: the
    decision uses the position cache. Never raises."""
    cache = getattr(_LATE_FILL_SHADOW, "fresh", None)
    if cache is not None and "v" in cache:
        return cache["v"]
    try:
        import ibkr
        out = (ibkr.get_fresh_stock_positions(), "ok")
    except Exception as e:
        out = (None, f"error: {type(e).__name__}")
    if cache is not None:
        cache["v"] = out
    return out


def _late_fill_held_record(rec: dict) -> None:
    """The late_fill_held_before row for a decision (_late_fill_held_decide),
    with its pass number (one Redis round trip: INCR and EXPIRE pipelined on
    stop_lock's client) and, in shadow, the run's shared fresh position read
    for comparison. Runs after the stop step. Never raises."""
    try:
        rec = dict(rec)
        ticker = rec.get("ticker")
        rec["pass_no"] = None
        try:
            import stop_lock
            pipe = stop_lock._redis().pipeline()
            key = _LATE_FILL_HELD_PASS_KEY.format(order_id=rec["order_id"])
            pipe.incr(key)
            pipe.expire(key, _LATE_FILL_HELD_PASS_TTL_S)
            rec["pass_no"] = int(pipe.execute()[0])
        except Exception:
            rec["pass_no"] = None
        if rec.get("mode") == "shadow":
            fresh, read = _late_fill_shared_fresh()
            rec["held_fresh"] = None if fresh is None else float(fresh.get(ticker) or 0.0)
            rec["held_fresh_read"] = read
        import db
        enforce = rec.get("mode") == "enforce"
        held_now = rec.get("held_now")
        db.log_activity_queued(
            "late_fill_held_before", ticker,
            f"late fill of OPEN order {rec['order_id']}: held {rec['stored_held_before']:g} before "
            f"the order, {'now ' + format(held_now, 'g') if held_now is not None else 'no read'}; "
            f"booked as {rec['action_would'] if enforce else rec['action_today']}"
            + ("" if enforce else f" (would be {rec['action_would']}; shadow)"),
            "neutral", rec)
    except Exception as e:
        log.warning(f"[{rec.get('ticker')}] late_fill_held_before row failed "
                    f"({type(e).__name__}: {e})")


def _late_fill_held_decision(order: dict, approval: dict, fill_qty: float,
                             prev_qty: float) -> tuple[str | None, dict | None]:
    """(the action _book_late_fill's stop step decides a late BUY on, the
    decision record for after the stop), config LATE_FILL_HELD_BEFORE_MODE.

    Today the action is the approval's, so the late shares of an OPEN on a
    ticker that was already held are booked as a fresh entry: the record is
    rewritten at this order's level and the whole position re-stopped there,
    which can lower the old shares' stop. "enforce": _late_fill_held_decide
    decides here, before the stop (its reads can't drop the session), and
    its row is written after the stop (_late_fill_held_after_stop). "shadow"
    and other values: the approval's action and no read here. Never raises."""
    action = approval.get("action")
    try:
        mode = _late_fill_held_mode()
        if mode != "enforce" or not _late_fill_held_applies(order, approval, mode):
            return action, None
        rec = _late_fill_held_decide(order, approval, fill_qty, prev_qty, mode)
        return (rec["action_would"], rec) if rec else (action, None)
    except Exception as e:
        log.warning(f"[{order.get('ticker')}] late-fill held-before check failed "
                    f"({type(e).__name__}: {e}); booking as {action}")
        return action, None


def _late_fill_held_shadow(order: dict, approval: dict, fill_qty: float, prev_qty: float) -> None:
    """Shadow mode's decision and row, from the reconcile run's end-of-run
    flush. Its held_now is read later than enforce's (after every order's
    stop in the run, not before this one's), so a sale or fill in between
    shows in it. Changes nothing. Never raises."""
    try:
        mode = _late_fill_held_mode()
        if mode != "shadow" or not _late_fill_held_applies(order, approval, mode):
            return
        rec = _late_fill_held_decide(order, approval, fill_qty, prev_qty, mode)
        if rec:
            _late_fill_held_record(rec)
    except Exception as e:
        log.warning(f"[{order.get('ticker')}] late-fill held-before shadow check failed "
                    f"({type(e).__name__}: {e})")


def _late_fill_held_after_stop(order: dict, approval: dict, fill_qty: float, prev_qty: float,
                               rec: dict | None) -> None:
    """Hand the 04ah row work to the reconcile run's end-of-run flush
    (_late_fill_shadow_add; written at once outside a run): enforce's row
    for its decision, or shadow's whole check. Never raises."""
    import functools
    try:
        mode = _late_fill_held_mode()
        if mode == "enforce" and rec:
            _late_fill_shadow_add(functools.partial(_late_fill_held_record, rec))
        elif mode == "shadow":
            _late_fill_shadow_add(functools.partial(_late_fill_held_shadow, order, approval,
                                                    fill_qty, prev_qty))
    except Exception as e:
        log.warning(f"[{order.get('ticker')}] late-fill held-before row not queued: {e}")


_APPROVAL_NOT_READ = object()   # _book_late_fill: read the approval itself


def _book_late_fill(order: dict, fill_qty: float, fill_price: float, total_avg: float,
                    prev_qty: float, fill_time=None,
                    why: str = "order placed unconfirmed, filled after the wait window",
                    headline: str = "🔁 LATE FILL RECONCILED",
                    what: str = ("this order was marked unconfirmed but had actually filled "
                                 "at the broker."),
                    trade_logged: bool = False, keep_record_since=None,
                    approval=_APPROVAL_NOT_READ, progress: dict | None = None,
                    fill_time_source: str | None = None) -> None:
    """Book a fill the execution path did not record, once the order row is
    already marked: the trade row, then what the execution path would have
    done after it (a BUY's outcome row and whole-position stop, a SELL's
    re-protect of the rest or close when flat, via _reprotect_after_late_sell,
    which sizes to what resting stops leave, so no second stop), then one
    alert. Used by reconcile_unconfirmed_orders for late fills and for
    filled rows left trade_pending. trade_logged: the caller already wrote
    the trade row (in the same transaction as its claim). keep_record_since:
    the order row's created_at; a BUY stop record written for this order
    since then is kept, not rewritten (_stop_record_is_this_orders).
    approval: the order's approval, when the caller already read it.
    progress: if given, progress["stop_work_done"] is set once the stop step
    has finished (placed, queued or reported), so a caller catching a later
    error knows not to redo it."""
    import db
    import alerts
    ticker = order["ticker"]
    intent = order.get("intent")
    fill = {"fill_time": fill_time, "fill_time_source": fill_time_source}
    if not trade_logged:
        db.log_trade(
            symbol=ticker, side=order["side"], quantity=fill_qty, price=fill_price,
            reason=_late_fill_reason(intent, why),
            price_source="fill", order_row_id=order.get("id"),
            # One connect attempt: the stop work below waits on it, and a
            # failed row is spilled (it gates nothing).
            connect_retry=False,
        )

    stop_placed: bool | None = False
    # The re-protect's outcome_out (a late SELL): "by" says why nothing was
    # placed on a True return (_ReprotectStep.by).
    reprotect_out: dict = {}
    deferred_until = None   # a BUY stop deferred until the cache shows this count
    expect = None
    shadow = None           # (path, cache count before the place): the shadow row, written last
    stop_raised = False     # the BUY stop step raised (the shadow row's stop_placed "raised")
    progress = progress if progress is not None else {}
    if approval is _APPROVAL_NOT_READ:
        approval = db.get_approval_by_id(order["approval_id"]) if order["approval_id"] else None
    if order["side"] == "BUY" and approval:
        # No part of this order was recorded at the fill, so neither was
        # its outcome row (professor M123); a part fill's row was logged
        # at the part price and is re-averaged over the whole order (M121).
        # The order is already marked filled, so a failed write is queued,
        # not lost (professor M125).
        # An error here must not skip the stop record and placement below.
        try:
            _apply_buy_outcome(approval["id"], {
                "kind": "reaverage" if prev_qty else "insert", "ticker": ticker,
                "action": approval.get("action") or intent or "OPEN", "entry_price": total_avg,
            }, approval)
        except Exception as e:
            log.critical(f"[{ticker}] reconcile: outcome row for approval {approval['id']} "
                         f"not written: {e}")
    if order["side"] == "BUY" and approval:
        risk_json = approval.get("risk_json") or {}
        stop_price = approval.get("stop_loss_price") or risk_json.get("stop_loss_price")
        if stop_price:
            # One stop for the whole position at the recorded level (the
            # existing one for an ADD, never loosened), the record written
            # before placing, and a retry if placement fails or the ticker
            # is busy. A stop for only the late shares used to sit beside
            # the first tranche's, and upsert could loosen the recorded
            # stop (audit 22:53, A2253-3).
            held_shadow_due = False   # roadmap 04ah: its row work runs after the stop step
            held_rec = None           # enforce's decision, for that row
            try:
                if _stop_record_is_this_orders(ticker, keep_record_since, total_avg, approval):
                    pass   # the execution path's own record: leave it, cover-only below
                else:
                    held_shadow_due = True
                    held_action, held_rec = _late_fill_held_decision(order, approval, fill_qty,
                                                                     prev_qty)
                    if _late_buy_is_fresh(ticker, fill_qty, held_action, "reconcile"):
                        # No record, or the record is a closed position's
                        # leftover (kept up to 2 reconcile cycles): a re-entry
                        # must not inherit that old level (audit 00:53 A0053-5).
                        from execution import _stop_anchored_to_fill   # 28323dd review #1
                        stop_price = _stop_anchored_to_fill(
                            ticker, float(stop_price), risk_json.get("price_at_sizing"), total_avg)
                        db.upsert_position_stop(
                            ticker=ticker, entry_price=total_avg, stop_price=float(stop_price),
                            stop_method=risk_json.get("stop_method", ""),
                            bucket=approval.get("thesis_bucket", "Accelerator"),
                            conviction=approval.get("conviction", 5),
                            trail_distance_pct=risk_json.get("trailing_stop_distance_pct"),
                            entry_price_source="fill",
                        )
                mode = _late_fill_mode()
                if mode == "shadow":
                    shadow = ("reconcile_late_buy", _late_fill_cache_qty(ticker))
                expect = (_late_fill_expect(ticker, fill_qty, "reconcile_late_buy")
                          if mode == "enforce" else None)
                _REPROTECT_DEFERRED.discard(ticker)
                stop_placed = _reprotect_after_late_sell(
                    ticker, {}, None, from_queue=True,
                    **({"expect_at_least": expect} if expect else {}))
                if stop_placed is False and ticker in _REPROTECT_DEFERRED:
                    deferred_until = expect
            except Exception as e:
                log.error(f"[{ticker}] reconcile_unconfirmed_orders: stop placement failed: {e}")
                stop_placed, stop_raised = False, True
            if stop_placed is not True:
                # None here is a flat read right after a BUY fill (cache
                # lag), not "nothing held": keep retrying (professor M60).
                _queue_reprotect(ticker, {"intent": "BUY", **({"expect_at_least": expect}
                                                              if expect else {})}, None)
        progress["stop_work_done"] = True
        if stop_price and held_shadow_due:
            # After the stop step, from the run's end-of-run flush: its reads
            # can't delay this order's stop or the next order's.
            _late_fill_held_after_stop(order, approval, fill_qty, prev_qty, held_rec)
        if approval.get("status") == "FAILED":
            db.update_approval_status(order["approval_id"], "APPROVED")
    elif order["side"] == "BUY" and order["approval_id"]:
        # Its approval could not be read (get_approval_by_id returns None on
        # a DB error too): no stop level, so no record or outcome is written
        # here. The fill is booked; retry the stop from the queue and say so.
        log.critical(f"[{ticker}] reconcile: BUY fill booked but approval "
                     f"{order['approval_id']} could not be read; stop and outcome not written")
        stop_placed = False
        _report_stop_work_failed(
            ticker, "BUY", {"intent": "BUY"}, None,
            f"The BUY fill was booked, but its approval {order['approval_id']} could not be "
            f"read, so no stop record or outcome row was written here.")
        progress["stop_work_done"] = True
    elif order["side"] == "BUY" and (intent or "").startswith("MANUAL"):
        # A manual BUY has no approval carrying a stop level: keep the
        # position's stop if this added to it, else a flat fallback stop
        # below the fill, never above the last quote (professor M108).
        # Whether it added was read before sending; shares already
        # booked on a partial mean the position is this order's.
        import math
        action = ("ADD" if intent == "MANUAL_ADD" or prev_qty > 0 else
                  "OPEN" if intent == "MANUAL_OPEN" else None)
        try:
            if _stop_record_is_this_orders(ticker, keep_record_since, total_avg):
                pass   # the execution path's own record: leave it, cover-only below
            elif _late_buy_is_fresh(ticker, fill_qty, action, "reconcile_manual"):
                from execution import _MANUAL_FALLBACK_STOP_PCT as pct
                if not (math.isfinite(total_avg) and total_avg > 0):
                    raise ValueError(f"unusable fill price {total_avg}")
                stop_price = round(total_avg * (1 - pct), 2)
                try:
                    import market_data
                    q = market_data.get_priced_quote(ticker)
                    quote = float(q["price"]) if q and q.get("price") else None
                except Exception:
                    quote = None
                if quote and stop_price >= quote:
                    stop_price = round(quote * (1 - pct), 2)
                db.upsert_position_stop(
                    ticker=ticker, entry_price=total_avg,
                    stop_price=stop_price,
                    stop_method=f"manual late fill, flat {pct:.0%}",
                    bucket="Accelerator", conviction=5, trail_distance_pct=None,
                    entry_price_source="fill",
                )
            mode = _late_fill_mode()
            if mode == "shadow":
                shadow = ("reconcile_late_manual_buy", _late_fill_cache_qty(ticker))
            expect = (_late_fill_expect(ticker, fill_qty, "reconcile_late_manual_buy")
                      if mode == "enforce" else None)
            _REPROTECT_DEFERRED.discard(ticker)
            stop_placed = _reprotect_after_late_sell(
                ticker, {}, None, from_queue=True,
                **({"expect_at_least": expect} if expect else {}))
            if stop_placed is False and ticker in _REPROTECT_DEFERRED:
                deferred_until = expect
        except Exception as e:
            log.error(f"[{ticker}] reconcile_unconfirmed_orders: manual BUY stop failed: {e}")
            stop_placed, stop_raised = False, True
        if stop_placed is not True:
            _queue_reprotect(ticker, {"intent": "BUY", **({"expect_at_least": expect}
                                                          if expect else {})}, None)
        progress["stop_work_done"] = True
    elif order["side"] == "SELL":
        # A late SELL fill (partial sale or TRIM whose stop was cancelled
        # before the sale) leaves the rest without a stop. Re-protect it at
        # the recorded stop (professor C12, 2026-10-28).
        stop_placed = _reprotect_after_late_sell(ticker, order, fill_price, exit_avg=total_avg,
                                                 exit_fill_at=fill.get("fill_time"),
                                                 exit_fill_at_source=fill.get("fill_time_source"),
                                                 outcome_out=reprotect_out)
        if stop_placed is False:
            # Busy ticker or a failed placement: the order is already
            # marked filled, so remember to retry (professor M50).
            _queue_reprotect(ticker, order, fill_price)
        progress["stop_work_done"] = True

    alert_lines = [
        f"{headline} — <b>{ticker}</b>",
        f"{order['side']} {fill_qty:g} shares @ ${fill_price:.2f} — {what}",
    ]
    if deferred_until is not None and stop_placed is False:
        # Deliberately not placed yet (the cache lags the fill), not a failure.
        alert_lines.append(f"⏳ late BUY fill: stop deferred until the position cache shows "
                           f"{float(deferred_until):g}; retry queued.")
    elif stop_placed and reprotect_out.get("by") == "stops":
        alert_lines.append("No new stop placed: resting stops already cover the remaining "
                           "shares.")
    elif stop_placed and reprotect_out.get("by") == "sell":
        alert_lines.append("No new stop placed: a working SELL covers the remaining shares.")
    elif stop_placed and reprotect_out.get("by") == "lag":
        alert_lines.append(f"No new stop placed: stops cover the broker's count, "
                           f"{float(reprotect_out.get('broker_qty') or 0):g}; the cached count is "
                           f"higher: re-checking.")
    elif order["side"] == "BUY" or stop_placed is not None:
        alert_lines.append(
            "Protective stop placed." if stop_placed else
            "⚠️ Could not place a protective stop automatically — check TWS."
        )
    try:
        alerts._send("\n".join(alert_lines))
    except Exception:
        pass
    if shadow is not None:
        # Record-only broker reads, after the stop and the alert (and, in a
        # reconcile run, after every order's stop): on a reconnect they can
        # take over a minute. A later fill can raise the count and a stop
        # fill or sale lower it before they run; would_defer compares it with
        # the cache snapshot taken before the place, and stop_placed says
        # what the place did.
        _late_fill_shadow_add((ticker, fill_qty, shadow[0], shadow[1],
                               "raised" if stop_raised else stop_placed))


def _report_stop_work_failed(ticker: str, side: str, queue_order: dict,
                             fill_price: float | None, what: str) -> None:
    """The stop work after a booked fill did not finish: queue the reprotect
    and send one critical alert, worded from what actually happened. A
    queued BUY reprotect places nothing without a stop record (it re-stops
    from the record), so a BUY with no record (or an unreadable one) is
    said so and opened as a manual action instead. Never raises."""
    import db
    try:
        _queue_reprotect(ticker, queue_order, fill_price)
        queued = True
    except Exception as e:
        log.error(f"[{ticker}] reconcile: could not queue the reprotect: {e}")
        queued = False
    has_record = True
    if side == "BUY":
        try:
            has_record = db.get_position_stop(ticker) is not None
        except Exception as e:
            log.error(f"[{ticker}] reconcile: stop record read failed: {e}")
            has_record = False
    if not has_record:
        tail = ("No stop record exists, so the automatic retry cannot place a stop — "
                "place it in TWS now.")
        try:
            open_manual_action(ticker, "place a stop after a booked BUY (no stop record)",
                               clear_on_flat=False)
        except Exception as e:
            log.error(f"[{ticker}] reconcile: could not open the manual action: {e}")
    elif queued:
        tail = "A stop retry is queued; check the stop against TWS now."
    else:
        tail = "The stop retry could NOT be queued; place or check the stop in TWS now."
    log.critical(f"[{ticker}] reconcile: stop work failed: {what} {tail}")
    try:
        import alerts
        alerts._send(f"🚨 STOP WORK FAILED — <b>{ticker}</b>\n{what} {tail}")
    except Exception as e:
        log.warning(f"[{ticker}] reconcile: stop-work-failed alert failed: {e}")


_TRADE_PENDING_STUCK_MINUTES = 30
_TRADE_PENDING_WHY = "filled within the wait, the worker stopped before the trade row"


def _trade_pending_stuck(order: dict, why: str) -> None:
    """A trade_pending row this run could not resolve: once it is older than
    _TRADE_PENDING_STUCK_MINUTES, one critical alert per throttle window, so
    it is never stuck silently. Never raises."""
    from datetime import datetime, timedelta, timezone
    ticker = order["ticker"]
    log.warning(f"[{ticker}] reconcile: trade_pending order {order['broker_order_id']} "
                f"not resolved this run: {why}")
    try:
        created = order.get("created_at")
        if created is None or datetime.now(timezone.utc) - created < \
                timedelta(minutes=_TRADE_PENDING_STUCK_MINUTES):
            return
        try:
            due = _reconcile_alert_due(f"trade_pending_stuck_{order['id']}")
        except Exception:
            due = True   # unknown: alert rather than stay silent
        if not due:
            return
        import alerts
        alerts._send(f"🚨 TRADE ROW PENDING — <b>{ticker}</b>\nThe {order['side']} order "
                     f"{order['broker_order_id']} was marked filled "
                     f"({float(order.get('filled_qty') or 0):g}) over "
                     f"{_TRADE_PENDING_STUCK_MINUTES} min ago but its trade row is still not "
                     f"confirmed: {why}. Check the trade rows and the stop against TWS.")
    except Exception as e:
        log.warning(f"[{ticker}] reconcile: trade-pending-stuck alert failed: {e}")


def _recover_trade_pending_orders(min_age_minutes: int = 10) -> None:
    """Filled/partial rows whose trade row was never written: the execution
    worker marked the fill (TRADE_PENDING_NOTE in the same write) and then
    stopped before its trade-row transaction cleared it. After
    min_age_minutes, compare the execution path's own trade rows
    (db.trade_logged_near) with the recorded fill:
    - none: claim the row and write the trade row in one transaction
      (db.claim_and_log_trade, note TRADE_BOOKED_BY_RECONCILE_NOTE), then do
      the stop and outcome work with _book_late_fill;
    - the same quantity: clear the note (the trade is there);
    - anything else: critical alert, row left as is.
    The claim is conditional on the note, so each row is handled once, and it
    waits on the execution path's own transaction for the same row. A row it
    can't resolve alerts once it is 30 min old (_trade_pending_stuck).
    Never raises."""
    import db
    import ibkr
    try:
        rows = db.get_stale_trade_pending_orders(min_age_minutes)
    except Exception as e:
        log.warning(f"reconcile: could not load trade_pending orders: {e}")
        return
    for order in rows:
        try:
            _recover_trade_pending_order(order, db, ibkr)
        except Exception as e:
            log.error(f"[{order.get('ticker')}] reconcile: trade_pending recovery crashed: {e}")
            _trade_pending_stuck(order, f"recovery error ({e})")


def _recover_trade_pending_order(order: dict, db, ibkr) -> None:
    ticker, oid = order["ticker"], order["broker_order_id"]
    qty = float(order.get("filled_qty") or 0)
    if qty <= 0:
        _trade_pending_stuck(order, "no filled quantity recorded")
        return
    try:
        booked = float(db.trade_logged_near(ticker, order["side"], order["created_at"],
                                            intent=order.get("intent"),
                                            order_id=order["id"]) or 0.0)
    except Exception as e:
        _trade_pending_stuck(order, f"the booked-trade check failed ({e})")
        return
    note = order.get("reconcile_note") or db.TRADE_PENDING_NOTE
    if abs(booked - qty) <= 1e-4:
        if db.claim_trade_pending(order["id"], None, expect_note=note) != 1:
            return
        log.critical(f"[{ticker}] reconcile: order {oid} was left trade_pending but its trade "
                     f"row ({booked:g}) exists; note cleared")
        try:
            import alerts
            alerts._send(f"🚨 TRADE ROW CHECK — <b>{ticker}</b>\nThe {order['side']} order "
                         f"{oid} filled {qty:g}; the worker stopped before it confirmed the "
                         f"trade row, but {booked:g} is recorded, so nothing was booked. "
                         f"Check the stop against TWS.")
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: trade-row-check alert failed: {e}")
        return
    if booked > 1e-6:
        log.critical(f"[{ticker}] reconcile: trade_pending order {oid} filled {qty:g} but "
                     f"{booked:g} is booked near it; left as is")
        try:
            due = _reconcile_alert_due(f"trade_pending_mismatch_{order['id']}")
        except Exception:
            due = True
        if due:
            try:
                import alerts
                alerts._send(f"🚨 TRADE ROW MISMATCH — <b>{ticker}</b>\nThe {order['side']} order "
                             f"{oid} is recorded as filled {qty:g}, but {booked:g} shares of its "
                             f"trades are recorded. Nothing was booked or cleared; check the "
                             f"trade rows against TWS.")
            except Exception as e:
                log.warning(f"[{ticker}] reconcile: trade-row-mismatch alert failed: {e}")
        return
    price, source = order.get("fill_price"), "fill"
    if not price:
        try:
            fill = ibkr.get_fill_for_order(oid, ticker=ticker, side=order["side"],
                                           placed_at=order.get("created_at"),
                                           perm_id=order.get("perm_id"))
            price = (fill or {}).get("fill_price")
            if not price:
                price, source = ibkr.get_latest_price(ticker), "quote"
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: no price for trade_pending order {oid}: {e}")
            price = None
    if not price:
        _trade_pending_stuck(order, "no fill price yet")
        return
    stop_done = note == db.TRADE_PENDING_STOP_DONE_NOTE
    approval = _APPROVAL_NOT_READ
    if order.get("approval_id") and order["side"] == "BUY" and not stop_done:
        # The BUY's stop and outcome work needs its approval: read it before
        # claiming, so a failed read leaves the row for the next run (and the
        # 30-min alert) instead of booking it with no stop work.
        approval = db.get_approval_by_id(order["approval_id"])
        if approval is None:
            _trade_pending_stuck(order, f"approval {order['approval_id']} could not be read")
            return
    reason = _late_fill_reason(order.get("intent"),
                               "filled within the wait, the trade row failed" if stop_done
                               else _TRADE_PENDING_WHY)
    r = db.claim_and_log_trade(order["id"], db.TRADE_BOOKED_BY_RECONCILE_NOTE, ticker,
                               order["side"], qty, float(price), reason, source,
                               expect_note=note, order_row_id=order["id"])
    if r is False:
        return   # the worker (or another run) got there first
    if r is None:
        # The commit may have landed although it reported an error.
        try:
            landed = db.order_reconcile_note(order["id"]) == db.TRADE_BOOKED_BY_RECONCILE_NOTE
        except Exception as e:
            log.error(f"[{ticker}] reconcile: could not re-read order row {order['id']}: {e}")
            landed = False
        if not landed:
            _trade_pending_stuck(order, "the trade row could not be written (rolled back)")
            return
        log.warning(f"[{ticker}] reconcile: trade row for order {oid} reported an error but landed")
    if stop_done:
        # The execution path did the stop and outcome work itself; only its
        # trade row was missing.
        log.critical(f"[{ticker}] reconcile: order {oid} filled {qty:g}; its trade row failed "
                     f"at execution and is booked now (stop work was already done)")
        try:
            import alerts
            alerts._send(f"🚨 TRADE ROW RECOVERED — <b>{ticker}</b>\n{order['side']} {qty:g} "
                         f"shares @ ${float(price):.2f}: the trade row failed at execution and "
                         f"is booked now. The stop and outcome were already handled then.")
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: trade-row-recovered alert failed: {e}")
        return
    # Committed: the trade row and the claim. A crash before the stop work
    # below leaves it to reconcile_stop_orders (a held position with no
    # working stop is re-stopped from its record on the second cycle, or
    # alerted NO STOP / UNPROTECTED POSITION when there is no record).
    log.critical(f"[{ticker}] reconcile: order {oid} filled {qty:g} but the worker stopped "
                 f"before its trade row; booked it now")
    progress: dict = {}
    try:
        _book_late_fill(order, qty, float(price), float(price), 0.0,
                        fill_time=order.get("filled_at"), why=_TRADE_PENDING_WHY,
                        fill_time_source=order.get("filled_at_source"),
                        headline="🚨 TRADE ROW RECOVERED",
                        what=("the order row was marked filled but the worker stopped before "
                              "recording the trade; booked now, with the stop work it skipped."),
                        trade_logged=True, keep_record_since=order.get("created_at"),
                        approval=approval, progress=progress)
    except Exception as e:
        # The trade row is booked and the row claimed, so it is never
        # re-selected. Never re-claim or re-book.
        if progress.get("stop_work_done"):
            # The stop step finished (placed or queued); a later step failed.
            log.error(f"[{ticker}] reconcile: order {oid} booked and its stop handled, "
                      f"then a later step failed: {e}")
            return
        # Retry the stop from the queue and alert now (the stuck alert
        # waits 30 min).
        if order["side"] == "BUY":
            queue_order, queue_price = {"intent": "BUY"}, None
        else:
            queue_order, queue_price = order, float(price)
        _report_stop_work_failed(
            ticker, order["side"], queue_order, queue_price,
            f"The {order['side']} order {oid} ({qty:g} @ ${float(price):.2f}) is booked, but "
            f"the stop work after it failed ({e}).")


_REPROTECT_STATE_KEY = "reprotect_pending"


def _reprotect_queue_edit(fn, key: str = _REPROTECT_STATE_KEY) -> None:
    """Apply fn(pending) -> pending to the queue under a short Redis lock.
    Writers now include the LLM worker and the Telegram bot as well as the
    reconcile run, so an unlocked read-modify-write could drop an entry
    added in between (audit 06:53, A0653-2). A busy lock is waited out past
    its 30 s TTL, so a crashed holder can't force an unlocked edit (m37).
    Without Redis the edit still runs: losing the queue entry is worse than
    a rare race."""
    import db
    lock = None
    try:
        lock = stop_lock._redis().lock(f"helios:{key}", timeout=30, blocking_timeout=35)
        if not lock.acquire():
            lock = None
            log.error(f"{key} queue lock still busy after 35 s; editing without it")
    except Exception as e:
        lock = None
        log.warning(f"{key} queue lock unavailable ({e}); editing without it")
    try:
        try:
            pending = json.loads(db.get_state(key) or "{}")
        except Exception:
            pending = {}
        db.set_state(key, json.dumps(fn(pending)))
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:
                pass


def _queue_reprotect(ticker: str, order: dict, fill_price: float | None) -> None:
    import uuid
    # The nonce makes a re-queue with the same fields a different entry, so a
    # retry pass running meanwhile can't pop it as the one it saw (m36).
    entry = {"intent": order.get("intent"), "stop_price": order.get("stop_price"),
             "fill_price": fill_price, "order_id": order.get("id"), "nonce": uuid.uuid4().hex}
    if order.get("floor"):
        # The highest stop read before the sell's cancel (M228): the retry
        # never puts back a stop below it (professor 62i).
        entry["floor"] = float(order["floor"])
    if order.get("seed_stop"):
        # No stop record: the stop that rested before the sell, placed only
        # under a fresh price (m606).
        entry["seed_stop"] = float(order["seed_stop"])
    if order.get("own_stop"):
        # A BUY's own fill-anchored stop for its new shares: the above-market
        # guard's fallback when the record's level sits at/above the price.
        entry["own_stop"] = float(order["own_stop"])
    if order.get("expect_at_least"):
        # A late BUY's count the cache must reach before the stop is sized,
        # for the first _BUY_EXPECT_MAX_TRIES queued tries.
        entry["expect_at_least"] = float(order["expect_at_least"])
    if order.get("exit_source"):
        # An EXIT/BACKSTOP that filled its whole count but was kept for a
        # position check: its flat close keeps the sale's own label.
        entry["exit_source"] = order["exit_source"]

    def add(pending):
        old = pending.get(ticker) or {}
        if old.get("intent") == "PROFIT_TARGET" and entry["intent"] != "PROFIT_TARGET":
            # Keep the target sale's breakeven-or-higher stop and its
            # target-taken step; a later RESTORE/BUY must not replace them
            # with the lower stop on record (professor M80). The merged entry
            # starts its own try and wait budgets (professor m122).
            pending[ticker] = {**{k: v for k, v in old.items() if k not in ("tries", "waits")},
                               "nonce": entry["nonce"]}
            if entry.get("floor"):
                # The later sell's floor still applies to the target's stop.
                pending[ticker]["floor"] = max(float(old.get("floor") or 0), entry["floor"])
            if entry.get("seed_stop"):
                pending[ticker]["seed_stop"] = entry["seed_stop"]   # used only with no record (63h)
            if (entry["intent"] or "").upper() in ("EXIT", "BACKSTOP"):
                # The flat close needs the exit's own order (professor m111).
                pending[ticker]["exit_intent"] = entry["intent"]
                pending[ticker]["exit_order_id"] = entry["order_id"]
                pending[ticker].pop("exit_source", None)
                if entry.get("exit_source"):
                    pending[ticker]["exit_source"] = entry["exit_source"]
                pending[ticker].pop("had_buy", None)   # the exit explains a flat read
            elif entry["intent"] == "BUY":
                # New shares: an old exit's fill must never close what reads
                # flat next (review of 245c9af). The entry keeps the target's
                # stop (M80) but gets the BUY's flat-read retry and alert.
                pending[ticker].pop("exit_intent", None)
                pending[ticker].pop("exit_order_id", None)
                pending[ticker].pop("exit_source", None)
                pending[ticker]["had_buy"] = True
                if entry.get("own_stop"):
                    pending[ticker]["own_stop"] = entry["own_stop"]
                if entry.get("expect_at_least"):
                    pending[ticker]["expect_at_least"] = entry["expect_at_least"]
        else:
            pending[ticker] = entry
            if entry["intent"] in ("RESTORE", "PROFIT_TARGET") and \
                    (old.get("had_buy") or old.get("intent") == "BUY"):
                # A target sale or a RESTORE never empties the position, so it
                # doesn't explain a flat read after the BUY (reviews of b6b6a77,
                # 153335d). A TRIM or manual sell can, so it doesn't carry it.
                pending[ticker]["had_buy"] = True
            if not entry.get("own_stop") and old.get("own_stop"):
                # A queued BUY's own stop stays the guard's fallback when a
                # RESTORE, TRIM or bare BUY entry replaces it.
                pending[ticker]["own_stop"] = old["own_stop"]
            if (entry["intent"] or "").upper() not in ("EXIT", "BACKSTOP", "BUY"):
                # A RESTORE replacing a queued exit keeps that exit's order for
                # the flat close (review of 03efab7, as m111). Never a BUY: its
                # new shares make an old exit's fill the wrong close.
                if (old.get("intent") or "").upper() in ("EXIT", "BACKSTOP"):
                    pending[ticker].update(exit_intent=old["intent"], exit_order_id=old.get("order_id"))
                elif old.get("exit_intent"):
                    pending[ticker].update(exit_intent=old["exit_intent"],
                                           exit_order_id=old.get("exit_order_id"))
                if old.get("exit_source") and pending[ticker].get("exit_intent"):
                    pending[ticker]["exit_source"] = old["exit_source"]
        return pending
    _reprotect_queue_edit(add)


_MANUAL_ACTIONS_KEY = "manual_actions"
_MANUAL_REALERT_S = 3600
_MANUAL_FLAT_ONLY_READS = 24  # cycles (~6 h) before a clear_on_flat=False item clears on flat
# A flat ticker's SELL stop left working while reconcile's orphan cleanup is
# on hold: the item clears once the ticker has no working SELL stop.
_HOLD_FLAT_STOP_KIND = "hold_flat_stop"


def _manual_actions_edit(fn) -> None:
    import db
    lock = None
    try:
        lock = stop_lock._redis().lock("helios:manual_actions", timeout=30, blocking_timeout=35)
        if not lock.acquire():
            lock = None
    except Exception:
        lock = None
    try:
        try:
            items = json.loads(db.get_state(_MANUAL_ACTIONS_KEY) or "{}")
        except Exception:
            items = {}
        db.set_state(_MANUAL_ACTIONS_KEY, json.dumps(fn(items)))
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:
                pass


def open_manual_action(ticker: str, what: str, clear_on_flat: bool = True,
                       kind: str | None = None) -> None:
    """Record that an alert asked Luke to fix a stop by hand. The stop check
    clears it once the position is covered or flat, and re-alerts hourly
    until then; one Telegram send used to be the only trace (audit 14:53,
    A1453-4)."""
    import time

    def add(items):
        now = time.time()
        rec = items.get(ticker) or {"first_seen": now}
        # clear_on_flat=False when the problem itself is a position that
        # reads flat: then flat is no evidence it's closed (professor C28a).
        items[ticker] = {**rec, "what": what, "last_alert": now, "clear_on_flat": clear_on_flat}
        # A kind changes how the item clears; an item re-opened without one
        # clears the usual way again.
        if kind:
            items[ticker]["kind"] = kind
        else:
            items[ticker].pop("kind", None)
        return items
    try:
        _manual_actions_edit(add)
    except Exception as e:
        log.warning(f"[{ticker}] could not record the manual action: {e}")


def _review_manual_actions() -> None:
    """Each stop-check cycle: clear manual-action items whose position is now
    covered by resting stops (or gone), re-alert the rest hourly."""
    import time
    import db
    import execution
    import ibkr
    try:
        items = json.loads(db.get_state(_MANUAL_ACTIONS_KEY) or "{}")
    except Exception:
        return
    if not items:
        return
    try:
        positions = ibkr.get_client().get_all_positions()
    except Exception as e:
        log.warning(f"manual-action review: position read failed ({e})")
        return
    # An empty read right after a reconnect looks flat for everything, so it
    # counts only after 4 in a row (~1 h); a real last position closing reads
    # empty too and must clear eventually (professor C28, C28b).
    empty = not positions
    held = {p.symbol: abs(float(p.qty)) for p in positions}
    stopped = None   # tickers with a working SELL stop; read only for hold_flat_stop items
    if any(rec.get("kind") == _HOLD_FLAT_STOP_KIND for rec in items.values()):
        try:
            open_ords = ibkr.get_open_orders()
            # An empty read can be a reconnect gap, not "no stops": then these
            # items wait for a later read (or the usual ~6 h flat rule).
            if open_ords:
                stopped = {o["ticker"] for o in _working_sell_stops(open_ords)}
        except Exception as e:
            log.warning(f"manual-action review: open-orders read failed ({e})")
    now = time.time()
    cleared, realert, flat_once = [], [], []
    for ticker, rec in items.items():
        qty = held.get(ticker, 0.0)
        if (rec.get("kind") == _HOLD_FLAT_STOP_KIND and stopped is not None
                and ticker not in stopped):
            cleared.append(ticker)   # the stop it was about is gone
            continue
        covered = execution._stops_still_resting(ticker) if qty > 0 else None
        need = 3 if empty else 1  # earlier flat reads needed, besides this one
        if qty > 0 and covered is not None and covered >= qty:
            cleared.append(ticker)
        elif qty <= 0 and int(rec.get("flat_reads", 0)) >= (
                need if rec.get("clear_on_flat", True) else _MANUAL_FLAT_ONLY_READS):
            # A "reads flat" item still clears after ~6 h flat, so shares sold
            # by hand don't re-alert forever.
            cleared.append(ticker)  # flat on 2 cycles in a row, or 4 if the reads are empty (C28)
        else:
            if qty <= 0:
                flat_once.append(ticker)
            if now - float(rec.get("last_alert", 0)) >= _MANUAL_REALERT_S:
                realert.append(ticker)
    for ticker in realert:
        rec = items[ticker]
        mins = int((now - float(rec.get("first_seen", now))) / 60)
        try:
            import alerts
            alerts._send(f"🔁 STILL OPEN — <b>{ticker}</b>\nAsked {mins} min ago and still not "
                         f"covered: {rec.get('what', 'place a stop')}. Check TWS.")
        except Exception:
            pass

    def apply(current):
        for t in cleared:
            if t in current:
                log.info(f"[{t}] manual action cleared: position covered or closed")
                current.pop(t)
        for t in realert:
            if t in current:
                current[t]["last_alert"] = now
        for t in current:
            if t in flat_once:
                current[t]["flat_reads"] = int(current[t].get("flat_reads", 0)) + 1
            elif t not in cleared:
                current[t]["flat_reads"] = 0
        return current
    _manual_actions_edit(apply)


# Queued re-protects are retried by reconcile_unconfirmed_orders, every 5 min
# (the comments here used to assume 15, professor m112). Kept at 4 and 2: a
# position left without a stop should reach Luke in ~20 min, not ~1 h.
_REPROTECT_MAX_TRIES = 4  # ~20 min of failed placements
_BUY_FLAT_MAX_TRIES = 2   # ~10 min for a new BUY's position to show up
_BUY_EXPECT_MAX_TRIES = 2  # queued tries a late BUY's expect_at_least is kept for
_EXIT_WAIT_MAX = 48       # 5-min reconcile runs a queued flat EXIT waits on its remainder (~4 h)


def _hold_or_send(held_alerts: list | None, text: str) -> None:
    """Add an alert text to the caller's held list, sent after its pass and
    outside the ticker lock (_retry_pending_reprotects); with no list, send
    it now. Never raises."""
    if held_alerts is not None:
        held_alerts.append(text)
        return
    try:
        import alerts
        alerts._send(text)
    except Exception as e:
        log.warning(f"alert send failed: {e}")


def _queued_exit_not_flat(ticker: str, rec: dict, left: float, held_alerts: list | None) -> None:
    """The portfolio cache reads flat after a filled EXIT/BACKSTOP, but this
    process's pushed position read (ib.positions()) shows shares or a short:
    a throttled alert, handed to the caller's held_alerts, and a manual
    action (clear_on_flat=False: a flat read is what is in doubt), so the
    wait is not silent. Nothing is placed: which read is right is for Luke
    to check in TWS. Never raises."""
    intent = rec.get("intent") or "sell"
    short = left < 0
    what = (f"the pushed position read shows a SHORT of {-left:g} shares" if short
            else f"the pushed position read shows {left:g} shares")
    log.warning(f"[{ticker}] reconcile: queued flat {intent} order filled and the portfolio cache "
                f"reads flat, but {what}; record and outcome kept, waiting")
    try:
        if not _reconcile_alert_due(f"queued_exit_not_flat_{ticker}"):
            return
        _hold_or_send(held_alerts,
                      f"{'🚨' if short else '⚠️'} POSITION READS DISAGREE — <b>{ticker}</b>\nThe "
                      f"{intent} sale filled. The portfolio cache reads flat, but {what}. The stop "
                      f"record and the outcome are kept and nothing is placed automatically. "
                      + ("Check TWS now: no SELL stop goes on a short." if short else
                         "Check TWS: if it shows the shares, place a stop for them; if it shows "
                         "flat, nothing is needed."))
        open_manual_action(ticker, f"check the position after the {intent}: the portfolio cache "
                                   f"reads flat but {what}", clear_on_flat=False)
    except Exception as e:
        log.warning(f"[{ticker}] queued flat exit alert failed: {e}")


def _close_queued_flat_exit(ticker: str, rec: dict, held_alerts: list | None = None) -> bool:
    """A queued re-protect of a part-filled EXIT/BACKSTOP found the position
    flat. The stale-stop branch can't close it: the sale may have deleted the
    stop record, and when it hasn't (a part-filled backstop keeps it), that
    branch leaves this order's own fills out and would read no_fill (professor
    M124; review of f464bd7). Returns True to keep waiting. Its alerts go to
    held_alerts (the retry pass's), sent after the pass, outside the lock.
    - Order row filled: close at its cumulative average fill, then drop any
      stop record.
    - Remainder still working at the broker, or a lookup failed: wait.
    - Remainder no longer working (something else sold the rest): the exit
      price for that mix is an open question for Luke, so leave it as before.
    close_trade_outcome only closes open rows not flagged orphaned."""
    import db
    import ibkr
    oid = rec.get("order_id")
    if not oid:
        return False   # queued before this field existed
    try:
        row = db.get_order_fill_state(oid)
    except Exception as e:
        log.warning(f"[{ticker}] reconcile: queued flat EXIT lookup failed ({e}); waiting")
        return True
    if not row:
        return False
    if row["status"] == "filled" and row.get("fill_price"):
        # The cache read flat, and it lags a fill by minutes: confirm with the
        # pushed position read before the record goes, or shares an ADD bought
        # inside the lag lose it (audit 2026-11-22 08:56 #3). Shares or a
        # failed read: wait (alerted once the reads disagree); nothing placed.
        from execution import _pushed_shares_held
        left = _pushed_shares_held(ticker)
        if left is None:
            log.warning(f"[{ticker}] reconcile: queued flat {rec.get('intent')} order filled, but "
                        f"the position read failed; waiting")
            return True
        if abs(left) > 1e-6:
            _queued_exit_not_flat(ticker, rec, left, held_alerts)
            return True
        # Only this exit's own position: a record or an open outcome newer than
        # the order belongs to a position opened since, and closing it here
        # would book the old exit's price (review of 6f48241).
        try:
            placed = row.get("created_at")
            # strict: a failed read must wait, not pass as "nothing newer" (m114).
            rec_stop = db.get_position_stop(ticker, strict=True) or {}
            newer = placed is None or any(
                t is not None and t > placed
                for t in [rec_stop.get("opened_at")] + [o.get("entry_date") for o in db.get_open_outcomes(strict=True)
                                                         if o.get("ticker") == ticker])
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: queued flat exit position check failed ({e}); waiting")
            return True
        if newer:
            log.warning(f"[{ticker}] reconcile: a position newer than the queued {rec.get('intent')} order "
                        f"exists; its flat close is left to the stale-stop branch")
            return False
        try:
            # A sale that filled its whole count but was kept for a position
            # check carries its own label (model_exit, backstop_sell).
            db.close_trade_outcome(ticker, exit_price=row["fill_price"],
                                   exit_source=(rec.get("exit_source")
                                                or f"late_{(rec.get('intent') or 'sell').lower()}"),
                                   exit_price_source="fill", exit_fill_at=row.get("filled_at"),
                                   exit_fill_at_source=row.get("filled_at_source"),
                                   # the order row's stamp goes with its time (m141)
                                   exit_fill_complete=db.get_order_fill_complete(oid))
            db.delete_position_stop(ticker)
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: close after a queued flat exit failed: {e}; waiting")
            return True
        return False
    if row["status"] in ("partial", "unconfirmed"):
        # get_open_orders is all-clients, and orderIds collide across clientIds:
        # match on permId when both sides have one, else orderId; the ticker
        # always (m117). A row with no perm_id (these rows aren't run through
        # _backfill_perm_ids) still matches another client's same-id order on
        # the same ticker: that errs on the safe side (wait plus an alert).
        perm = row.get("perm_id")

        def ours(o):
            if o.get("ticker") != ticker:
                return False
            if perm and o.get("perm_id"):
                return int(o["perm_id"]) == int(perm)
            return o.get("order_id") == row.get("broker_order_id")
        try:
            working = any(ours(o) and o.get("status") not in _NOT_WORKING
                          for o in ibkr.get_open_orders())
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: open-order read failed ({e}); queued flat EXIT waiting")
            return True
        if working:
            # Flat while our sell still works: if it fills, it opens a short
            # (review of 11e2f26). Luke decides; one throttled alert.
            try:
                if _reconcile_alert_due(f"flat_exit_working_{ticker}"):
                    _hold_or_send(held_alerts,
                                  f"🚨 SELL STILL WORKING ON A FLAT POSITION — <b>{ticker}</b>\nThe "
                                  f"broker shows no shares, but the rest of our {rec.get('intent')} order "
                                  f"is still working. If it fills it opens a SHORT. Check TWS and cancel "
                                  f"it if the shares are gone.")
            except Exception as e:
                log.warning(f"[{ticker}] reconcile: flat-with-working-sell alert failed: {e}")
            return True
        # Either something else sold the rest (exit price for that mix is
        # undecided), or the remainder filled since this run started and the
        # order loop below closes it.
        log.info(f"[{ticker}] reconcile: flat after a part-filled {rec.get('intent')} whose remainder "
                 f"is not working; leaving the close to the order loop or as an open mixed close")
        return False
    if row["status"] == "filled":
        log.warning(f"[{ticker}] reconcile: queued flat {rec.get('intent')} order {oid} is filled "
                    f"with no fill price; outcome not closed")
    return False


_OUTCOME_STATE_KEY = "buy_outcome_pending"
_OUTCOME_MAX_TRIES = 24   # reconcile_unconfirmed_orders runs, 5 min apart (~2 h)


def _write_buy_outcome(approval_id: int, rec: dict, approval: dict | None = None) -> bool:
    import db
    try:
        if rec["kind"] == "reaverage":
            updated = db.update_outcome_entry_price(approval_id, rec["entry_price"])
            if updated is None:
                return False          # write failed: retry
            if updated:
                return True
            # No open row: the part fill's own row was never written, so insert
            # it at the whole order's average (deduped per approval; review of
            # fed009b). If the row exists but is closed, it keeps its entry.
            log.warning(f"[{rec['ticker']}] outcome re-average for approval {approval_id}: no open "
                        f"row; inserting if missing (a closed row keeps its part-fill entry price)")
        from execution import log_buy_outcome
        approval = approval or db.get_approval_by_id(approval_id)
        return bool(approval) and bool(log_buy_outcome(
            approval, rec["ticker"], rec["action"], rec["entry_price"],
            entry_date=rec.get("entry_date"), entry_benchmark_price=rec.get("entry_benchmark_price")))
    except Exception as e:
        log.error(f"[{rec.get('ticker')}] outcome {rec.get('kind')} for approval "
                  f"{approval_id} failed: {e}")
        return False


def _apply_buy_outcome(approval_id: int, rec: dict, approval: dict | None = None) -> None:
    """Write a BUY's outcome row (or re-average it); queue it for the next
    reconcile runs if that fails (professor M125). Called at the fill and by
    reconcile, so queue edits take the queue lock."""
    if _write_buy_outcome(approval_id, rec, approval):
        return
    log.error(f"[{rec['ticker']}] BUY outcome {rec['kind']} failed; queued for retry")
    # A row written by a retry keeps this attempt's time and SPY price, not
    # the retry's (SEF, 10-30): alpha would otherwise mix times.
    from datetime import datetime, timezone
    stamp = {"entry_date": datetime.now(timezone.utc).isoformat()}
    try:
        import yfinance as yf
        spy = yf.Ticker("SPY").fast_info.last_price
        if spy:
            stamp["entry_benchmark_price"] = float(spy)
    except Exception:
        pass

    def add(pending):
        # A later re-average carries the newer price; the first attempt's
        # stamp is kept, so either kind ends in a row timed at the fill.
        old = pending.get(str(approval_id)) or {}
        first = {k: old[k] for k in ("entry_date", "entry_benchmark_price") if k in old}
        pending[str(approval_id)] = {**rec, **stamp, **first, "tries": 0}
        return pending
    try:
        _reprotect_queue_edit(add, key=_OUTCOME_STATE_KEY)
    except Exception as e:
        log.error(f"[{rec['ticker']}] could not queue the outcome retry: {e}")


def _retry_pending_buy_outcomes(count_budget: bool = True) -> None:
    """Retry queued trade_outcomes writes for filled BUYs. count_budget=False
    (a Celery task.retry rerun of the reconcile pass): each entry is still
    written if it can be, but its tries don't advance, so the ~2 h budget
    stays in reconcile cycles (professor m121)."""
    import db
    try:
        pending = json.loads(db.get_state(_OUTCOME_STATE_KEY) or "{}")
    except Exception:
        return
    if not pending:
        return
    outcome = {}  # approval id -> (entry seen, entry to keep or None)
    for aid, rec in pending.items():
        if _write_buy_outcome(int(aid), rec):
            log.info(f"[{rec['ticker']}] reconcile: queued outcome {rec['kind']} for approval {aid} done")
            outcome[aid] = (rec, None)
            continue
        tries = int(rec.get("tries", 0)) + (1 if count_budget else 0)
        if tries < _OUTCOME_MAX_TRIES:
            outcome[aid] = (rec, {**rec, "tries": tries})
            continue
        log.error(f"[{rec['ticker']}] reconcile: outcome {rec['kind']} for approval {aid} gave up "
                  f"after {tries} tries")
        try:
            import alerts
            alerts._send(f"⚠️ OUTCOME NOT RECORDED — <b>{rec['ticker']}</b>\nA filled BUY "
                         f"(approval {aid}) could not be written to trade_outcomes for ~2 h. "
                         f"Trading is unaffected; the research record needs a manual fix.")
        except Exception:
            pass
        outcome[aid] = (rec, None)

    def apply(current):
        for aid, (seen, keep) in outcome.items():
            if current.get(aid) != seen:
                continue  # re-queued while we worked: the newer entry stays
            if keep is None:
                current.pop(aid, None)
            else:
                current[aid] = keep
        return current
    try:
        _reprotect_queue_edit(apply, key=_OUTCOME_STATE_KEY)
    except Exception as e:
        log.error(f"reconcile: could not save the outcome retry queue: {e}")


def _retry_pending_reprotects(count_budget: bool = True) -> None:
    """Re-protect after late SELL fills whose first attempt failed or found
    the ticker busy (professor M50). Runs every reconcile cycle until each
    one places a stop or finds nothing held. Works from a snapshot, then
    updates only the tickers it processed, and only if their entry wasn't
    replaced meanwhile (A0653-2).

    count_budget=False (a Celery task.retry rerun of the reconcile pass):
    each entry is still tried, but its tries and waits don't advance, so the
    budgets and their alerts stay in reconcile cycles (professor m121)."""
    import db
    try:
        pending = json.loads(db.get_state(_REPROTECT_STATE_KEY) or "{}")
    except Exception:
        pending = {}
    if not pending:
        return
    outcome = {}  # ticker -> (entry seen, entry to keep or None)
    # Alerts are sent after the pass (finally, so a later ticker's error
    # doesn't drop them): a Telegram send can take tens of seconds, and the
    # next ticker in the pass may have no stop until its re-protect runs.
    held_alerts: list = []
    try:
        for ticker, rec in pending.items():
            # Take the ticker lock here so a busy ticker can be told apart from a
            # failed placement: busy is not a try (pre-pull review #5, 10-29).
            try:
                with stop_lock.ticker_lock(ticker):
                    fn = getattr(_reprotect_after_late_sell, "__wrapped__", _reprotect_after_late_sell)
                    expect = (rec.get("expect_at_least")
                              if int(rec.get("tries", 0)) < _BUY_EXPECT_MAX_TRIES
                              and _late_fill_mode() == "enforce" else None)
                    result = fn(ticker, rec, rec.get("fill_price"), from_queue=True,
                                pass_alerts=held_alerts,
                                **({"expect_at_least": expect} if expect else {}))
            except stop_lock.TickerBusy:
                log.info(f"[{ticker}] reconcile: queued re-protect skipped, ticker busy; not counted")
                continue
            if result == "wait":
                # The EXIT's remainder is still working: keep the entry, untried,
                # for up to ~4 h (professor M124).
                waits = int(rec.get("waits", 0)) + (1 if count_budget else 0)
                if waits < _EXIT_WAIT_MAX:
                    outcome[ticker] = (rec, {**rec, "waits": waits})
                else:
                    log.warning(f"[{ticker}] reconcile: queued flat EXIT still waiting after {waits} cycles; dropped")
                    # Not silently (professor m118): nothing retries this exit's
                    # close now, and reads that kept failing count as waits too.
                    intent = rec.get("exit_intent") or rec.get("intent") or "sell"
                    held_alerts.append((
                        f"queued_exit_dropped_{ticker}",
                        f"⚠️ QUEUED {intent} DROPPED — <b>{ticker}</b>\nThe {intent} sale's close "
                        f"waited {waits} reconcile cycles (~4 h): its remainder was still working, "
                        f"or the order or position reads kept failing. It is no longer retried, so "
                        f"its outcome and stop record are not closed by it. Check TWS: if shares "
                        f"remain, make sure a stop covers them; if flat, make sure no SELL of ours "
                        f"is still working."))
                    open_manual_action(ticker, f"a queued {intent} close was dropped after ~4 h; "
                                               f"check the remainder and the stop in TWS")
                    outcome[ticker] = (rec, None)
                continue
            tries = int(rec.get("tries", 0)) + (1 if count_budget else 0)
            # A BUY that still reads flat is retried for 2 runs (~10 min; they
            # are 5 min apart, professor m55/m112), then handed to Luke like a
            # failed retry (professor M60).
            flat_buy = result is None and (rec.get("intent") == "BUY" or rec.get("had_buy"))
            if flat_buy and tries >= _BUY_FLAT_MAX_TRIES:
                log.error(f"[{ticker}] reconcile: queued BUY stop still reads flat after {tries} tries")
                held_alerts.append(f"🚨 STOP NOT PLACED — <b>{ticker}</b>\nAfter a BUY the broker "
                                   f"still shows no position (~10 min), so no stop was placed. Check "
                                   f"TWS: if the shares are there, place the stop by hand.")
                open_manual_action(ticker, "the stop after a BUY was never placed", clear_on_flat=False)
                outcome[ticker] = (rec, None)
            elif result is False and tries >= _REPROTECT_MAX_TRIES:
                # ~20 min of failures: stop retrying (each try cancels and
                # re-places) and hand it to Luke (professor M79, m112).
                log.error(f"[{ticker}] reconcile: queued re-protect failed {tries} times; giving up")
                sign_flip = ticker in _REPROTECT_SIGN_FLIP
                if sign_flip:
                    # A SELL stop on a short adds to it: don't say "place one".
                    held_alerts.append(f"🚨 STOP NOT RESTORED — <b>{ticker}</b>\nThe automatic stop "
                                       f"retry stopped after {tries} tries (~20 min): a fresh read "
                                       f"shows the position short while the portfolio cache shows it "
                                       f"long. Check in TWS whether it is long or short before placing "
                                       f"anything; a SELL stop on a short adds to it.")
                else:
                    held_alerts.append(f"🚨 STOP NOT RESTORED — <b>{ticker}</b>\nThe automatic stop "
                                       f"retry failed {tries} times (~20 min) and has stopped. Check "
                                       f"the position and place a stop in TWS; the stop check keeps "
                                       f"flagging it until covered.")
                open_manual_action(ticker, "check whether the position is long or short (the reads "
                                           "disagree) before placing a stop" if sign_flip
                                   else "the automatic stop retry gave up")
                outcome[ticker] = (rec, None)
            elif result is False or flat_buy:
                outcome[ticker] = (rec, {**rec, "tries": tries})
            else:
                log.info(f"[{ticker}] reconcile: queued re-protect done ({result})")
                outcome[ticker] = (rec, None)

        def apply(current):
            for ticker, (seen, keep) in outcome.items():
                if current.get(ticker) != seen:
                    continue  # re-queued while we worked: the newer entry stays
                if keep is None:
                    current.pop(ticker, None)
                else:
                    current[ticker] = keep
            return current
        _reprotect_queue_edit(apply)
    finally:
        _send_alert_texts(held_alerts)


def _late_buy_is_fresh(ticker: str, fill_qty: float, action: str | None, path: str) -> bool:
    """True when a late BUY opens a position: no stop record, or a record
    _held_before_fill calls a closed position's leftover. That leftover case
    also writes the log-only stale_record_at_entry row (professor m586: the
    execution-path row alone undercounted). Same result as before."""
    import db
    try:
        rec = db.get_position_stop(ticker, strict=True)
    except Exception as e:
        # A failed read is "unknown", not "no record". On an ADD, keep the
        # record (cover-only below) rather than rewrite a possibly ratcheted
        # stop (professor m589). On an OPEN, or with no action, write it as
        # fresh, as before: the reprotect retry reads only the record, so
        # skipping the write could leave a new position unstopped, and
        # unprotected is worse than over-stopped (professor 58c).
        keep = action == "ADD"
        log.warning(f"[{ticker}] late BUY: stop record unreadable ({type(e).__name__}: {e}); "
                    + ("keeping any existing record" if keep else "writing it as a fresh position"))
        return not keep
    if not rec:
        return True
    seen: dict = {}
    if _held_before_fill(ticker, fill_qty, action, seen=seen):
        return False
    from execution import _record_stale_entry
    # broker_qty is the position read _held_before_fill used, None when the
    # approval's action decided (professor 57o), so a lagged read can be checked.
    _record_stale_entry(ticker, rec, fill_qty, seen.get("broker_qty"), path=path,
                        decision_basis="approval_action" if action in ("ADD", "OPEN") else "position_read")
    return True


def _held_before_fill(ticker: str, fill_qty: float, action: str | None = None,
                      seen: dict | None = None) -> bool:
    """True if this late BUY added to a position (keep its stop record),
    False if it opened one (an existing record is a closed position's
    leftover). The approval's action decides; the broker cache can read
    flat or count the new shares right after a fill (audit 02:53, A0253-4).
    Without an action, falls back to the position read; a failed read keeps
    the record."""
    if action in ("ADD", "OPEN"):
        return action == "ADD"
    import ibkr
    try:
        positions = ibkr.get_client().get_all_positions()
    except Exception as e:
        log.warning(f"[{ticker}] could not read position to check the stop record: {e}")
        return True
    pos = next((p for p in positions if p.symbol == ticker), None)
    held = float(pos.qty) if pos else 0.0
    if seen is not None:
        seen["broker_qty"] = held     # what the decision used (stale_record_at_entry)
    return round(held - float(fill_qty), 4) > 0


# Tickers whose last _reprotect_after_late_sell try was refused because a
# fresh read showed a short, for the queue's give-up alert (same process).
_REPROTECT_SIGN_FLIP: set[str] = set()
# Tickers whose last _reprotect_after_late_sell try was deferred because the
# cache was below expect_at_least (a lagging read, not a failed placement).
_REPROTECT_DEFERRED: set[str] = set()


def _sign_flip_alert(ticker: str, cache_qty: float, fresh_qty: float) -> None:
    """The cache reads long and a fresh read short: no SELL stop goes on (it
    would add to a short). One 🚨, throttled on the same key as reconcile's
    own sign-flip alert (sign_flip_<T>), so the two don't double up."""
    log.error(f"[{ticker}] position reads disagree on sign (cache {cache_qty:g}, fresh "
              f"{fresh_qty:g}); no SELL stop added")
    try:
        due = _reconcile_alert_due(f"sign_flip_{ticker}")
    except Exception as e:
        log.warning(f"[{ticker}] sign-flip alert throttle unreadable ({e}); sending")
        due = True
    if due:
        try:
            import alerts
            alerts._send(f"🚨 STOP CHECK — <b>{ticker}</b>\nThe position reads disagree "
                         f"on sign: the portfolio cache shows {cache_qty:g} shares, a "
                         f"fresh read shows {fresh_qty:g}. No SELL stop added and "
                         f"nothing cancelled. Check the position in TWS now.")
        except Exception as e:
            log.error(f"[{ticker}] could not send the sign-flip alert: {e}")


def _fresh_read_short(ticker: str, cache_qty: float) -> bool:
    """True (and the sign-flip alert) when the cache reads ticker long and a
    fresh reqPositions() read shows it short. A failed read or one without
    the ticker is False: the caller goes on as before."""
    import ibkr
    if cache_qty <= 0:
        return False
    try:
        fresh = float(ibkr.get_fresh_stock_positions().get(ticker) or 0.0)
    except Exception as e:
        log.warning(f"[{ticker}] fresh position read for the sign check failed ({e})")
        return False
    if fresh < 0:
        _sign_flip_alert(ticker, cache_qty, fresh)
        return True
    return False


def _record_seeded_stop(ticker: str, stop_rec: dict, order: dict, px, qty, result: dict) -> None:
    """A seeded stop (no stop record, m606) has nowhere to keep its broker
    order id: set_stop_broker_order_id updates no row. Write it to an
    activity row instead (professor 63h). Never raises."""
    if stop_rec or not order.get("seed_stop"):
        return
    try:
        import db
        db.log_activity_direct(
            "seeded_stop", ticker,
            f"Seeded stop @ ${float(px):.2f} for {qty:g} shares (no stop record)", "neutral",
            {"order_id": (result or {}).get("order_id"), "stop_price": float(px), "qty": qty,
             "env": db.TRADING_ENV})
    except Exception as e:
        log.warning(f"[{ticker}] reconcile: seeded stop record failed: {e}")


def _record_floored_stop(ticker: str, placed_px, unfloored_px, stop_rec: dict) -> None:
    """A queued stop the floor raised: record the placed price, so
    position_stops.stop_price isn't left below the broker's stop (professor
    62k). The stop is placed, so a failed write only logs."""
    if not unfloored_px or float(placed_px) <= float(unfloored_px) + 1e-9:
        return
    if not stop_rec or not stop_rec.get("stop_price"):
        return   # no record to raise (the seeded path writes its own)
    import db
    try:
        db.update_trailing_stop(ticker, float(placed_px), stop_rec.get("trailing_high"),
                                native_trail=False, strict=True)
    except Exception as e:
        log.error(f"[{ticker}] reconcile: stop placed @ ${float(placed_px):.2f} but the record "
                  f"write failed ({e}); the record stays lower")


# The stop re-place guard's price (_reprotect_after_late_sell): this order's
# own fill when it is at most this old, else a fresh 1-minute bar at most
# this old, read with this bound; anything else counts as no price.
_GUARD_PRICE_MAX_AGE_S = 300.0
_GUARD_PRICE_TIMEOUT_S = 5.0


def _guard_price(ticker: str, fill_px, fill_at) -> tuple[float | None, str]:
    """(price, source) for the stop re-place guard: ("fill") this order's own
    fill price when fill_at is within _GUARD_PRICE_MAX_AGE_S, else
    ("minute_bar") ibkr.get_fresh_minute_price in regular hours, bounded by
    _GUARD_PRICE_TIMEOUT_S and no older than _GUARD_PRICE_MAX_AGE_S, else
    (None, "outside_rth" or "unread"). No daily-bar fallback. Never raises."""
    from datetime import datetime, timezone
    import risk_manager
    try:
        px = risk_manager._plausible_price(fill_px)
        when = fill_at
        if isinstance(when, str):
            when = datetime.fromisoformat(when.replace("Z", "+00:00"))
        if px is not None and isinstance(when, datetime):
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - when).total_seconds() <= _GUARD_PRICE_MAX_AGE_S:
                return px, "fill"
    except Exception as e:
        log.warning(f"[{ticker}] guard fill-time parse failed: {e}")
    try:
        import market_data
        if not market_data.is_market_hours():
            return None, "outside_rth"
        import ibkr
        px = risk_manager._plausible_price(ibkr.get_fresh_minute_price(
            ticker, max_age_s=_GUARD_PRICE_MAX_AGE_S, timeout_s=_GUARD_PRICE_TIMEOUT_S))
        if px is not None:
            return px, "minute_bar"
    except Exception as e:
        log.warning(f"[{ticker}] guard price read failed: {e}")
    return None, "unread"


def _record_guarded_stop(ticker: str, placed_px, stop_rec: dict, guard: dict) -> None:
    """A re-place the above-market guard lowered: the record follows only
    when the guard's price was this order's own fill; otherwise it keeps its
    higher level (the alert said which). The stop is placed, so a failed
    write only logs."""
    if not guard.get("lowered") or guard.get("source") != "fill":
        return
    if not stop_rec or not stop_rec.get("stop_price"):
        return
    import db
    try:
        db.update_trailing_stop(ticker, float(placed_px), stop_rec.get("trailing_high"),
                                native_trail=False, strict=True)
    except Exception as e:
        log.error(f"[{ticker}] reconcile: guarded stop placed @ ${float(placed_px):.2f} but the "
                  f"record write failed ({e}); the record stays higher")


def _late_fill_mode() -> str:
    """config LATE_FILL_EXPECT_MODE: "shadow" or "enforce", else "off"."""
    import config
    mode = str(getattr(config, "LATE_FILL_EXPECT_MODE", "off") or "off").lower()
    return mode if mode in ("shadow", "enforce") else "off"


def _late_fill_cache_qty(ticker: str) -> tuple[float | None, str]:
    """The portfolio-cache count _reprotect_after_late_sell compares (the
    first STK portfolio item of the ticker with a nonzero position, abs;
    0.0 when there is none), and "ok", "not connected" or "error: <type>".
    Reads this process's IB object directly, never through get_ib(): with
    TWS down that would run a reconnect cycle before the stop. Never
    raises."""
    import ibkr
    try:
        ib = ibkr._ib
        if ib is None or not ib.isConnected():
            return None, "not connected"
        for item in ib.portfolio():
            if item.contract.secType == "STK" and float(item.position) != 0 \
                    and item.contract.symbol == ticker:
                return round(abs(float(item.position)), 4), "ok"
        return 0.0, "ok"
    except Exception as e:
        return None, f"error: {type(e).__name__}"


# Shadow late_fill_expect rows waiting for their broker reads: a list while
# _late_fill_shadow_buffered runs (a reconcile run), else None (written at once).
import threading as _threading            # noqa: E402
_LATE_FILL_SHADOW = _threading.local()


def _late_fill_shadow_write(item) -> None:
    """One shadow row: its broker reads and the row write. An item is a
    late_fill_expect tuple, or a zero-argument callable (the roadmap 04ah
    rows, _late_fill_held_after_stop) that never raises. Never raises."""
    if callable(item):
        try:
            item()
        except Exception as e:
            log.warning(f"reconcile: shadow row failed: {e}")
        return
    ticker, fill_qty, path, cache, stop_placed = item
    try:
        _late_fill_expect(ticker, fill_qty, path, cache=cache, stop_placed=stop_placed)
    except Exception as e:
        log.warning(f"[{ticker}] reconcile: late_fill_expect shadow row failed: {e}")


def _late_fill_shadow_add(item: tuple) -> None:
    """Hold a shadow row for the end of the reconcile run, or write it now
    when none is running."""
    buf = getattr(_LATE_FILL_SHADOW, "buf", None)
    if buf is None:
        _late_fill_shadow_write(item)
    else:
        buf.append(item)


def _late_fill_shadow_buffered(fn, *args):
    """Run fn with shadow rows held, then write them, once fn returns or
    raises, so one order's record-only broker reads never delay the next
    order's stop. Nested: the outer run writes them."""
    if getattr(_LATE_FILL_SHADOW, "buf", None) is not None:
        return fn(*args)
    _LATE_FILL_SHADOW.buf = []
    try:
        return fn(*args)
    finally:
        buf, _LATE_FILL_SHADOW.buf = _LATE_FILL_SHADOW.buf, None
        _LATE_FILL_SHADOW.fresh = {}   # one shared fresh read for the 04ah rows (_late_fill_shared_fresh)
        try:
            for item in buf:
                _late_fill_shadow_write(item)
        finally:
            _LATE_FILL_SHADOW.fresh = None


def _late_fill_expect(ticker: str, fill_qty: float, path: str,
                      cache: tuple[float | None, str] | None = None,
                      stop_placed=None) -> float | None:
    """expect_at_least for the whole-position stop after a BUY fill reconcile
    books late (config LATE_FILL_EXPECT_MODE). This process's
    ib.positions() is only as fresh as its last event-loop run, so a fresh
    reqPositions read (deduplicated) comes first; ib.positions() is read
    right after it, now current (ibkr.get_broker_stock_qty), and is the
    count used, the fresh read's when it isn't usable. A failed or
    non-positive fresh read gives None, the old behaviour.
    _reprotect_after_late_sell then waits (False, the caller queues the
    retry) while the portfolio cache reads below it, rather than size the
    stop to a cache that hasn't caught up with the fill. The queued retry
    keeps the expectation for its first _BUY_EXPECT_MAX_TRIES tries, then
    drops it (the old behaviour, as for the manual ADD), so the usual give-up
    alert still comes. One activity row (stage
    late_fill_expect) per call. Never raises.

    Mode "enforce" returns the count; _book_late_fill reads it before the
    reprotect, which needs it. "shadow" records would_defer (0 < cache <
    count, the condition the reprotect waits on) and returns None, so the
    stop is placed as before: _book_late_fill snapshots the cache before the
    reprotect (cache, cache_at "before_place") and calls this after the stop
    and its alert (in a reconcile run, after the whole run: _late_fill_shadow_
    buffered), so the broker reads never delay protection, with stop_placed
    (True, False, None or "raised") for the row; called with
    no snapshot it reads the cache after its own reads (cache_at
    "after_reads"). Any other mode reads nothing."""
    mode = _late_fill_mode()
    if mode == "off":
        return None
    import math
    import db
    import ibkr
    rec = {"mode": mode, "path": path, "fill_qty": fill_qty, "fresh_qty": None,
           "fresh_read": None, "broker_qty": None, "broker_read": None, "source": "none",
           "expect_at_least": None}

    def usable(x):
        return x is not None and math.isfinite(x) and x > 1e-6
    try:
        rec["fresh_qty"], rec["fresh_read"] = float(ibkr.get_fresh_stock_position(ticker)[0]), "ok"
    except Exception as e:
        rec["fresh_read"] = f"error: {type(e).__name__}"
    if usable(rec["fresh_qty"]):
        try:
            rec["broker_qty"], rec["broker_read"] = float(ibkr.get_broker_stock_qty(ticker)), "ok"
        except Exception as e:
            rec["broker_read"] = f"error: {type(e).__name__}"
        if usable(rec["broker_qty"]):
            rec["source"], rec["expect_at_least"] = "broker_after_fresh", round(rec["broker_qty"], 4)
        else:
            rec["source"], rec["expect_at_least"] = "fresh_read", round(rec["fresh_qty"], 4)
    if mode == "shadow":
        rec["cache_at"] = "before_place" if cache is not None else "after_reads"
        rec["stop_placed"] = stop_placed
        rec["cache_qty"], rec["cache_read"] = cache if cache is not None else _late_fill_cache_qty(ticker)
        rec["would_defer"] = None
        if rec["cache_read"] == "ok":
            rec["would_defer"] = bool(rec["expect_at_least"]) and \
                0 < rec["cache_qty"] < float(rec["expect_at_least"]) - 1e-6
    try:
        if mode == "shadow":
            what = (f"Late BUY fill (shadow): enforce would wait for {rec['expect_at_least']} "
                    f"(cache {rec['cache_qty']}); stop sized as before" if rec["would_defer"] else
                    f"Late BUY fill (shadow): no wait (count {rec['expect_at_least']}, cache "
                    f"{rec['cache_qty']}); stop sized as before")
        elif rec["expect_at_least"]:
            what = (f"Late BUY fill: stop waits for the position read to show "
                    f"{rec['expect_at_least']} (from the {rec['source'].replace('_', ' ')})")
        else:
            what = "Late BUY fill: no fresh count to wait for; stop sized as before"
        db.log_activity_queued("late_fill_expect", ticker, what,
                               "neutral" if rec["expect_at_least"] else "negative", rec)
    except Exception as e:
        log.warning(f"[{ticker}] late_fill_expect row not written: {e}")
    return rec["expect_at_least"] if mode == "enforce" else None


# A cancel status that may mean the stop filled: it left openTrades before
# its cancel (NotFound), the send's outcome is unknown (SentUnknown), or no
# status was kept (None, an old worker or a bare orderId). The re-protect
# sizes from a fresh read after the cancel for these, as after a fill.
_CANCEL_MAYBE_FILLED = frozenset({"NotFound", "SentUnknown", None})


def _reprotect_cancel(ticker: str, ambiguous_out: list | None = None
                      ) -> tuple[list, list, Exception | None]:
    """The re-protect paths' "cancel ours", with each stop's cancel status
    (manage_cancel_stop_orders_for's stuck_out, read as
    execution._stuck_pairs reads it). Returns (orderIds that FILLED during
    the cancel, orderIds that did not cancel and may still rest: any status
    but execution._STUCK_NOT_RESTING, the cancel's exception or None).
    ambiguous_out (optional list): filled with the ones of those whose status
    may mean filled (_CANCEL_MAYBE_FILLED). Never raises."""
    import execution
    stuck: list = []
    exc = None
    try:
        manage_cancel_stop_orders_for(ticker, stuck_out=stuck)
    except Exception as e:
        exc = e
    pairs = execution._stuck_pairs(stuck)
    filled = [oid for oid, st in pairs if st == "Filled"]
    resting = [oid for oid, st in pairs
               if st != "Filled" and st not in execution._STUCK_NOT_RESTING]
    if ambiguous_out is not None:
        ambiguous_out[:] = [oid for oid, st in pairs if st in _CANCEL_MAYBE_FILLED]
    return filled, resting, exc


def _reprotect_left_after_cancel(ticker: str, bounded: bool = False) -> list | None:
    """The sell stops still resting after a re-protect's cancel (any
    client's: ours that didn't cancel, another client's, one placed in TWS),
    as _resting_sell_stops rows. Read at most twice: a timed-out read drops
    the session and the second reconnects, and a PendingCancel on the first
    look (execution._CANCELLING_STATUSES) gets one second look 5 s later (as
    _fix_overstop). None when no
    read succeeded. bounded (the late-sell path, shares bare until its
    place): one read of _REPROTECT_FRESH_TIMEOUT_S on this process's session,
    no second look."""
    import execution
    if bounded:
        try:
            return _resting_sell_stops(ticker, timeout=_REPROTECT_FRESH_TIMEOUT_S, reconnect=False)
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: re-read after the cancel failed: {e}")
            return None
    left = None
    for attempt in (1, 2):
        try:
            left = _resting_sell_stops(ticker)
            if attempt == 1 and any(o.get("status") in execution._CANCELLING_STATUSES
                                    for o in left):
                import time
                time.sleep(5)   # a slow cancel; same second look as _fix_overstop
                continue
            break
        except Exception as e:
            # Not the first look's rows: a stop of ours still cancelling
            # there would count as others and undersize the new stop
            # (professor m119).
            left = None
            log.warning(f"[{ticker}] reconcile: re-read after the cancel failed (try {attempt}/2): {e}")
    return left


# The re-protect's fresh position read runs under the ticker lock: bounded,
# on this process's session (ibkr.get_fresh_stock_positions).
_REPROTECT_FRESH_TIMEOUT_S = 5


def _reprotect_fresh_held(ticker: str) -> float | None:
    """The re-protect's fresh count for ticker, read after the cover read and
    before any cancel (again after the cancel when a stop of ours filled or
    may have filled during it): a
    reqPositions() read (ibkr.get_fresh_stock_positions), which the caller
    takes the smaller of with the portfolio cache's count, as
    _recheck_position_reads sizes the re-check. The cache can lag a stop that
    filled minutes ago (a retry after a fill) or during the cancel, and a
    stop sized from it can sell more than is held. None when the read fails
    or is empty (a reconnect gap): no cross-check, so the caller places
    nothing and waits. 0.0 when the read shows other positions but not this
    one (flat?). Signed: a short reads negative. Bounded
    (_REPROTECT_FRESH_TIMEOUT_S, this process's session, no reconnect): it
    runs under the ticker lock. Never raises."""
    import ibkr
    try:
        fresh_all = ibkr.get_fresh_stock_positions(timeout=_REPROTECT_FRESH_TIMEOUT_S,
                                                   reconnect=False)
    except Exception as e:
        log.warning(f"[{ticker}] reconcile: fresh position read failed ({e}); no stop sized")
        return None
    if not fresh_all:
        log.warning(f"[{ticker}] reconcile: the fresh position read is empty (a reconnect "
                    f"gap?); no stop sized")
        return None
    return round(float(fresh_all.get(ticker) or 0.0), 4)


def _record_placed_reprotect(ticker: str, result: dict, stop_price, unfloored, stop_rec: dict,
                             guard: dict, order: dict, qty: float) -> None:
    """After a re-protect's stop went on: its broker order id on the stop
    record, then the floor, guard and seed records. The stop is placed, so a
    failed write is logged, not raised: the caller still reports it placed
    (reconcile links the order id later)."""
    import db
    try:
        db.set_stop_broker_order_id(ticker, result["order_id"])
    except Exception as e:
        log.error(f"[{ticker}] reconcile: stop placed for {qty:g} shares, but its broker order id "
                  f"was not recorded: {e}")
    try:
        _record_floored_stop(ticker, stop_price, unfloored, stop_rec)
        _record_guarded_stop(ticker, stop_price, stop_rec, guard)
        _record_seeded_stop(ticker, stop_rec, order, stop_price, qty, result)
    except Exception as e:
        log.error(f"[{ticker}] reconcile: stop placed for {qty:g} shares; recording it failed: {e}")
    log.info(f"[{ticker}] reconcile: stop @ ${float(stop_price):.2f} placed for {qty} shares")


class _ReprotectStep(NamedTuple):
    """One _reprotect_plan answer. action: "done" (return True, nothing to
    place), "wait" (return False, nothing placed: the retry), "cancel"
    (cancel ours, then ask the plan again with what the cancel found) or
    "place" (a stop for qty). recheck: queue recheck_stop_coverage. alert:
    "sign_flip" (the fresh read shows a short) or "filled" (a stop of ours
    filled during the cancel). by (a "done" only): why nothing is placed,
    "stops" (resting stops cover the cache's count, or after the cancel the
    count held), "sell" (a working SELL covers the count held) or "lag"
    (stops cover the fresh count, qty, and the cache's count is higher)."""
    action: str
    qty: float = 0.0
    recheck: bool = False
    alert: str | None = None
    reason: str = ""
    by: str | None = None


def _reprotect_plan(remaining: float, covered: float | None, fresh: float | None,
                    selling: float = 0.0, *, path: str, pt: bool = False,
                    cancelling: float = 0.0, cancelled: bool = False, filled=(), still=(),
                    ambiguous=(), cancel_exc=None, fresh_after: float | None = None,
                    left: list | None = None) -> _ReprotectStep:
    """The re-protect's decision (_reprotect_after_late_sell, both paths), no
    I/O. remaining: the cache's count less a working SELL (> 0). covered: the
    resting stops' shares before the cancel, None when unread (a late
    profit-target re-place doesn't read it); cancelling: how many of those
    are stops still being cancelled (execution._CANCELLING_STATUSES), which
    are not cover. fresh: the fresh count read after the cover read
    (_reprotect_fresh_held: None unread or empty, 0.0 not shown, negative
    short). path: "queued" or "late"; pt: a profit-target re-place (it
    raises the stop, so it cancels even when covered). basis: min(remaining,
    fresh - selling) for a usable fresh read; a basis below remaining is a
    "lag" (one read is behind the other, e.g. after an ADD).

    Before the cancel (cancelled False), in order:
    1. fresh < 0: wait, the sign-flip alert (a SELL stop would add to a short).
    2. covered - cancelling >= remaining (not pt): done ("stops"), nothing
       cancelled; re-check if the resting stops are more than the basis (the
       cache's count when the fresh read is unread), if cancelling stops
       rest, or on a lag.
    3. queued and covered unread: wait, re-check.
    4. fresh unread: nothing resting (covered 0): place remaining (the cache,
       as before) and re-check (the cache may lag); else wait, nothing
       cancelled (those stops stay), re-check.
    5. fresh 0 (flat by the fresh read): wait, re-check.
    6. basis <= 0 (a working SELL covers it): done ("sell"), re-check.
    7. covered - cancelling >= basis (not pt): done ("lag": only reached
       below the cache's count, qty = basis), re-check.
    8. nothing resting: place basis. Else: cancel, sized from basis.
    After the cancel (cancelled True; only planned with fresh > 0):
    9. the cancel raised: wait, re-check (ours may be gone or still resting).
    10. a stop of ours filled, or ended with a status that may mean filled
        (ambiguous: NotFound, SentUnknown, none kept): fresh_after (read
        after the cancel) unread or <= 0: wait, re-check; else held =
        min(basis, fresh_after - selling).
    11. others = the stops left (left), not counting ones still being
        cancelled; left unread: none, so all of held goes on. need = held -
        others. need <= 0: done; else place need. Re-check when a stop of
        ours may still rest (still), one filled or is ambiguous, left was
        unread, a cancelling stop rested (before or after), the others are
        more than held, or (done) on a lag. A done is "sell" when held <= 0
        (a working SELL covers what the read after a fill shows), "lag" when
        held is below the cache's count (qty = held), else "stops".
    alert "filled" on every step after a real fill (not an ambiguous one)."""
    import execution
    eps = 1e-6
    net = None if covered is None else round(covered - cancelling, 4)
    basis = None if fresh is None else (round(min(remaining, fresh - selling), 4)
                                        if fresh > 0 else 0.0)
    lag = basis is not None and basis < remaining - eps
    if not cancelled:
        if fresh is not None and fresh < 0:
            return _ReprotectStep("wait", alert="sign_flip",
                                  reason=f"the fresh position read shows a short ({fresh:g}); "
                                         f"no stop placed, nothing cancelled")
        if not pt and net is not None and net >= remaining - eps:
            over = covered > (remaining if basis is None else max(basis, 0.0)) + eps
            return _ReprotectStep("done", recheck=over or cancelling > eps or lag, by="stops",
                                  reason=f"{remaining:g} shares already covered by resting stops "
                                         f"({net:g}); nothing cancelled")
        if path == "queued" and covered is None:
            return _ReprotectStep("wait", recheck=True,
                                  reason="resting stops could not be read; queued stop waits")
        if fresh is None:
            if covered is not None and covered <= eps:
                return _ReprotectStep("place", qty=remaining, recheck=True,
                                      reason="fresh position read unread and nothing resting: "
                                             "sized from the cache")
            return _ReprotectStep("wait", recheck=True,
                                  reason="fresh position read unread; nothing cancelled, the "
                                         "resting stops (if any) stay")
        if fresh <= eps:
            return _ReprotectStep("wait", recheck=True,
                                  reason="the fresh position read doesn't show the position "
                                         "(flat?); no stop placed")
        if basis <= eps:
            return _ReprotectStep("done", recheck=True, by="sell",
                                  reason=f"a working SELL covers the fresh count ({fresh:g}); "
                                         f"no stop placed")
        if not pt and net is not None and net >= basis - eps:
            # Reached only below the cache's count (rule 2 took the rest).
            return _ReprotectStep("done", qty=basis, recheck=True, by="lag",
                                  reason=f"the fresh count ({basis:g}) is already covered by "
                                         f"resting stops ({net:g}); nothing cancelled")
        if covered is not None and covered <= eps:
            return _ReprotectStep("place", qty=basis, reason="nothing resting")
        return _ReprotectStep("cancel", qty=basis, reason="cancel ours, then size the stop")
    held = basis
    alert = "filled" if filled else None
    if cancel_exc is not None:
        return _ReprotectStep("wait", recheck=True, alert=alert,
                              reason=f"the cancel failed ({cancel_exc}); no stop placed")
    if filled or ambiguous:
        if fresh_after is None or fresh_after <= eps:
            return _ReprotectStep("wait", recheck=True, alert=alert,
                                  reason=("a stop filled" if filled else
                                          f"stop(s) {list(ambiguous)} may have filled")
                                         + " during the cancel and the fresh read after it is "
                                         + ("unread" if fresh_after is None else f"{fresh_after:g}")
                                         + "; no stop placed")
        held = round(min(held, fresh_after - selling), 4)
    left_cancelling = bool(left) and any(o.get("status") in execution._CANCELLING_STATUSES
                                         for o in left)
    kept = left if not left_cancelling else [o for o in left if o.get("status")
                                             not in execution._CANCELLING_STATUSES]
    others = 0.0 if kept is None else round(sum(float(o["qty"]) for o in kept), 4)
    need = round(held - others, 4)
    recheck = (bool(still) or bool(filled) or bool(ambiguous) or left is None
               or left_cancelling or cancelling > eps)
    if need <= eps:
        by = "sell" if held <= eps else ("lag" if held < remaining - eps else "stops")
        return _ReprotectStep("done", qty=held if by == "lag" else 0.0,
                              recheck=recheck or others > max(held, 0.0) + eps or by != "stops",
                              alert=alert, by=by,
                              reason=f"stops the cancel did not remove ({others:g}) cover the "
                                     f"{max(held, 0.0):g} shares; nothing placed")
    return _ReprotectStep("place", qty=need, recheck=recheck, alert=alert,
                          reason=f"after the cancel, {others:g} shares stay covered; ours goes "
                                 f"on {need:g}")


def _reprotect_filled_text(ticker: str, filled: list, remaining: float,
                           placed: float | None = None) -> str:
    """The CHECK POSITION alert when a stop of ours FILLED (or part-filled)
    while a re-protect was cancelling it: the shares it was sized for may be
    sold. remaining: the count read before the cancel. placed: the shares the
    stop went on (sized from the fresh read), 0 when other stops cover the
    fresh count, None when no stop was placed."""
    head = (f"🚨 CHECK POSITION — <b>{ticker}</b>\nRe-protect: {len(filled)} old stop(s) "
            f"FILLED during the cancel (orderIds {filled}), so some of the {remaining:g} "
            f"shares it would have stopped may be sold. ")
    if placed is None:
        tail = ("No stop was placed now: the stop coverage re-check (about 1 min) adds one "
                "from fresh position reads, and the re-protect retries.")
    elif placed > 0:
        tail = (f"A stop went on {placed:g} shares, sized from a fresh position read; the "
                f"stop coverage re-check (about 1 min) looks again.")
    else:
        tail = ("No new stop was needed: by a fresh position read, other stops cover what is "
                "held. The stop coverage re-check (about 1 min) looks again.")
    return head + tail + " Check the position in TWS."


def _reprotect_cancelling_qty(rows: list) -> float:
    """Shares in _resting_sell_stops rows that are stops still being
    cancelled (execution._CANCELLING_STATUSES): not cover."""
    import execution
    return round(sum(float(o["qty"]) for o in rows or ()
                     if o.get("status") in execution._CANCELLING_STATUSES), 4)


@locked_by_ticker(lambda ticker, *a, **k: ticker, on_busy=False)
def _reprotect_after_late_sell(ticker: str, order: dict | None = None,
                               fill_price: float | None = None,
                               from_queue: bool = False,
                               expect_at_least: float | None = None,
                               exit_avg: float | None = None,
                               exit_fill_at=None,
                               exit_fill_at_source: str | None = None,
                               pass_alerts: list | None = None,
                               outcome_out: dict | None = None) -> bool | None | str:
    """After a late SELL fill, finish what the selling path would have done
    (professor M-3, 2026-10-28):
    - nothing left: delete the stop record and close the outcome at the fill
      price, so stale-stop cleanup doesn't log the exit a second time;
    - a profit-target sale: mark the target taken (no second sale) and protect
      the rest at the stop that sale computed (breakeven or higher);
    - otherwise: cancel resting stops and protect the rest at the stop on record.
    Returns True if a stop was placed, False if it should have been but failed,
    None if nothing is held, and (queued retries only) "wait" while a flat
    EXIT's remainder is still working.
    outcome_out (optional dict), set when the re-protect reached its plan
    (or a working SELL covers everything): "placed" the shares a stop went
    on, 0.0 on a "done" with "by" saying why (_ReprotectStep.by) and, for
    "lag", "broker_qty" the fresh count the stops cover; "cover" on a wait
    that cancelled nothing after reading the stops: the shares the resting
    stops not being cancelled cover (an old stop sized before a manual ADD
    still rests)."""
    import db
    import ibkr
    order = order or {}
    _REPROTECT_SIGN_FLIP.discard(ticker)
    _REPROTECT_DEFERRED.discard(ticker)
    try:
        pos = next((p for p in ibkr.get_client().get_all_positions() if p.symbol == ticker), None)
        remaining = round(abs(float(pos.qty)), 4) if pos else 0.0
    except Exception as e:
        log.error(f"[{ticker}] reconcile: could not read the position after a late sell: {e}")
        return False
    if remaining <= 0 and not from_queue:
        # One cached read can show a false flat (07-29 KLAC): confirm once.
        import time
        time.sleep(3)
        try:
            pos = next((p for p in ibkr.get_client().get_all_positions() if p.symbol == ticker), None)
            remaining = round(abs(float(pos.qty)), 4) if pos else 0.0
        except Exception:
            return False
    if pos is not None and float(pos.qty) < 0:
        # A SELL stop on a short adds to it (professor M63 residual): alert
        # and drop the retry rather than place one.
        log.error(f"[{ticker}] reconcile: broker shows a SHORT ({float(pos.qty):g}); no stop placed")
        try:
            import alerts
            alerts._send(f"🚨 SHORT POSITION — <b>{ticker}</b>\n{float(pos.qty):g} shares at the "
                         f"broker. No stop was placed. Check TWS now.")
        except Exception:
            pass
        return None
    if from_queue and pos is not None and float(pos.qty) > 0:
        # _reprotect_plan's rule 1 (a short by the fresh read waits), applied
        # here first so a queued restore after a sign-flip refusal (execution
        # _restore_sized_stop) waits before any other read; the plan applies
        # it again to the read it sizes from, taken after the cover read.
        # So the queued path makes two fresh reads under the ticker lock,
        # each bounded (_REPROTECT_FRESH_TIMEOUT_S): this one is not reused,
        # since a stop can fill before the cover read. Worst case before the
        # place: these two, the cover read, a 5 s second look when a stop is
        # still being cancelled, and after a fill a third fresh read.
        early = _reprotect_fresh_held(ticker)
        if early is not None and early < 0:
            _sign_flip_alert(ticker, float(pos.qty), early)
            _REPROTECT_SIGN_FLIP.add(ticker)   # keep retrying until the reads agree
            return False
    if expect_at_least and 0 < remaining < float(expect_at_least) - 1e-6:
        # The read lags a fill it should include (a manual ADD): resting stops
        # sized for the old position would look like full cover (review of
        # 2f95331). Not confirmed, so the caller queues a retry.
        log.warning(f"[{ticker}] reconcile: broker shows {remaining:g} shares, expected at least "
                    f"{float(expect_at_least):g}; stop not confirmed yet")
        _REPROTECT_DEFERRED.add(ticker)
        return False
    if remaining <= 0 and from_queue:
        # A queued retry carries an old fill price, and the rest may have
        # exited since by its stop: leave the close to reconcile_stop_orders'
        # stale-stop branch, which logs the real exit (A2253-2). A part-filled
        # EXIT/BACKSTOP deleted that record, so close from its order (M124).
        exit_rec = (order if (order.get("intent") or "").upper() in ("EXIT", "BACKSTOP") else
                    {"intent": order["exit_intent"], "order_id": order.get("exit_order_id"),
                     "exit_source": order.get("exit_source")}
                    if order.get("exit_intent") else None)
        # pass_alerts: the retry pass's held alerts, sent after it, outside the lock.
        if exit_rec and _close_queued_flat_exit(ticker, exit_rec, held_alerts=pass_alerts):
            return "wait"
        return None
    if remaining <= 0:
        had_record = bool(db.get_position_stop(ticker))
        if had_record:
            db.delete_position_stop(ticker)
        # Flat: close from the order's cumulative average fill. An EXIT also
        # closes without a stop record: a part-filled EXIT deleted it and
        # left the outcome for this close (professor M121). Rows already
        # closed or flagged orphaned are skipped by close_trade_outcome.
        exit_price = exit_avg or fill_price
        if exit_price and (had_record or (order.get("intent") or "").upper() in ("EXIT", "BACKSTOP")):
            try:
                db.close_trade_outcome(ticker, exit_price=exit_price,
                                       exit_source=f"late_{(order.get('intent') or 'sell').lower()}",
                                       exit_price_source="fill",   # broker average fill
                                       exit_fill_at=exit_fill_at,
                                       exit_fill_at_source=exit_fill_at_source)
            except Exception as e:
                log.warning(f"[{ticker}] reconcile: close_trade_outcome failed: {e}")
        return None
    stop_rec = db.get_position_stop(ticker) or {}
    stop_price = stop_rec.get("stop_price")
    if order.get("intent") == "PROFIT_TARGET" and order.get("stop_price"):
        stop_price = order["stop_price"]
        try:
            # One connect attempt: the stop is placed after this.
            db.mark_profit_target_taken(ticker, float(stop_price), connect_retry=False)
        except Exception as e:
            # The stop matters more than the flag: place it, and the
            # caller's own mark (or the next target check) sets the flag.
            log.error(f"[{ticker}] reconcile: marking the profit target taken failed ({e}); "
                      f"placing the stop anyway")
    mkt = None
    if not stop_price and order.get("seed_stop"):
        # No record (the sell found none): the pre-cancel stop, only when a
        # fresh price is above it, so it can't fill at once (m606, the 62j
        # guard). No price, or the market at/below it: wait; the manual
        # action from the sell stays open.
        import risk_manager
        try:
            mkt = risk_manager._plausible_price(ibkr.get_latest_price(ticker))
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: price read for the seeded stop failed: {e}")
        seed = float(order["seed_stop"])
        if mkt is None or seed >= mkt:
            log.warning(f"[{ticker}] reconcile: no stop record; seeded stop ${seed:.2f} waits "
                        f"(price {'unread' if mkt is None else f'${mkt:.2f}'})")
            return False
        stop_price = seed
    unfloored = stop_price
    if stop_price and order.get("floor"):
        # A fresh price, not the queued one: the floor may sit above the
        # market after a drop, and a stop there fills at once (professor 62j).
        # No price, no floor.
        import risk_manager
        try:
            mkt = risk_manager._plausible_price(ibkr.get_latest_price(ticker))
        except Exception as e:
            log.warning(f"[{ticker}] reconcile: price read for the stop floor failed: {e}")
        if mkt is None:
            log.warning(f"[{ticker}] reconcile: no fresh price; queued stop goes at "
                        f"${float(stop_price):.2f}, without the ${float(order['floor']):.2f} floor")
        else:
            stop_price = risk_manager._floored_level(ticker, float(stop_price), order["floor"],
                                                     mkt, "Queued stop restore")
    if not stop_price:
        log.error(f"[{ticker}] reconcile: {remaining} shares left after a late sell, no stop on record")
        return False

    guard: dict = {}
    # Alert texts the floor read and the guard produce before the place; sent
    # after it (the finally blocks below), since the shares are often bare
    # by then.
    held_alerts: list = []

    def floor_and_guard(level, path, resting=None):
        # Each re-place below cancels all of our stops and places one stop at
        # the record's level. The floor (live): never below the highest
        # resting stop it cancels, read before the cancel; other clients'
        # stops count too, so it only tightens; a resting stop at or above
        # the price is not a floor (_floor_at_resting_stop). The price is
        # this order's own fill when recent, else a bounded fresh minute bar
        # in regular hours, else none (the floor then applies without the
        # market check). The above-market guard runs in config.STOP_GUARD_MODE
        # (shadow by default: a row and an info alert, the level unchanged).
        # The TRIM and manual-sell re-places and the reconcile resize
        # (_fix_overstop) run it too.
        # resting: the caller's coverage read (_stops_still_resting rows,
        # before the cancel), reused by the floor and the guard; [] when it
        # found none (no floor to read). None: the floor reads them once and
        # the guard reuses that; a failed read is not repeated. Their alert
        # texts go to held_alerts, sent after the place.
        # after_sell_cancel: a late SELL fill or a queued RESTORE / EXIT /
        # PROFIT_TARGET follows a sale that cancelled the stop, so the shares
        # may be bare until this place: the guard does not re-read an unread
        # resting set here (risk_manager._stop_below_market cancel_window).
        # A late or queued BUY (and the manual ADD, order {}) follows no cancel.
        import risk_manager
        after_sell_cancel = bool(order) and order.get("intent") != "BUY"
        px, source = _guard_price(ticker, exit_avg or fill_price, exit_fill_at)
        what = f"Re-place after a late fill ({order.get('intent') or 'queued'})"
        level = float(level)
        if resting is not None and not resting:
            floored, rows = level, []
        else:
            read: dict = {}
            floored, _ = risk_manager._floor_at_resting_stop(ticker, level, what, market_price=px,
                                                             resting=resting, resting_out=read,
                                                             alerts_out=held_alerts)
            rows = read.get("rows")
        # A queued BUY carries its new shares' own stop as the fallback; an
        # entry without one (queued before it was carried) has none.
        placed = risk_manager._stop_below_market(ticker, floored, order.get("own_stop"), px, what,
                                                 path=path, resting=rows,
                                                 resting_unread=rows is None,
                                                 cancel_window=after_sell_cancel,
                                                 record_follows=source == "fill",
                                                 price_is_fill=source == "fill",
                                                 alerts_out=held_alerts)
        guard.update(px=px, source=source, changed=abs(placed - level) > 1e-9,
                     lowered=placed < floored - 1e-9)
        return placed

    def place_kw():
        # market_price lets placement keep tick round-up below the price: as
        # before when a price was read for the seed or floor; the floor or
        # guard's price only when one of them changed the level.
        if mkt:
            return {"market_price": mkt}
        if guard.get("changed") and guard.get("px"):
            return {"market_price": guard["px"]}
        return {}
    open_orders = None
    try:
        import ibkr
        open_orders = ibkr.get_open_orders()
        selling = _working_mkt_sell_qty(open_orders, ticker)
    except Exception as e:
        if from_queue:
            # A queued retry waits rather than stop blind: it counts a try,
            # and the last one alerts and opens a manual action (m116).
            log.warning(f"[{ticker}] reconcile: open-order read failed ({e}); queued stop waits")
            return False
        # Unprotected is worse than over-stopped: section 2b fixes the latter.
        log.warning(f"[{ticker}] reconcile: open-order read failed ({e}); stopping all {remaining} shares")
        selling = 0.0
    if selling > 0:
        # The rest of the sale is still working: protect only what it won't
        # sell (professor M129).
        remaining = round(remaining - selling, 4)
        if remaining <= 0:
            log.info(f"[{ticker}] reconcile: a working SELL covers the remaining shares; no stop placed")
            if outcome_out is not None:
                outcome_out.update(placed=0.0, by="sell")
            return True
    # One decision for both paths (_reprotect_plan, no I/O): the reads, then
    # the plan says what to do; after a cancel it is asked again with what
    # the cancel found. Sized from the all-clients view (m116): a stop the
    # cancel can't remove (another client's, or one placed in TWS) stays as
    # cover, and ours goes on only the shares it leaves.
    # position_stops.stop_price stays ours.
    import execution
    pt = order.get("intent") == "PROFIT_TARGET"
    path = "queued" if from_queue else "late"
    rows: list = []
    covered = None
    cancelling = 0.0
    if from_queue or not pt:
        # Already covered (e.g. a stop Luke placed after a "place manually"
        # alert, or an earlier try that did land): cancelling it to re-place
        # ours would leave a gap each cycle (professor M79). A late
        # profit-target re-place reads no cover: it raises the stop.
        covered = execution._stops_still_resting(ticker, rows_out=rows)
        cancelling = _reprotect_cancelling_qty(rows) if covered is not None else 0.0
        if cancelling > 0:
            # A stop still being cancelled is not cover: one second look
            # after ~5 s, as execution._restore_cover (a slow cancel usually
            # lands by then). A failed second look keeps the first.
            import time
            time.sleep(5)
            again: list = []
            covered2 = execution._stops_still_resting(ticker, rows_out=again)
            if covered2 is not None:
                covered, rows = covered2, again
                cancelling = _reprotect_cancelling_qty(rows)
    # After the cover read, so a fill before it is counted; the sign check
    # reads it too.
    fresh = _reprotect_fresh_held(ticker)
    step = _reprotect_plan(remaining, covered, fresh, selling, path=path, pt=pt,
                           cancelling=cancelling)
    if step.alert == "sign_flip":
        _sign_flip_alert(ticker, abs(float(pos.qty)), fresh)
        if from_queue:
            # A queued restore after a sign-flip refusal (execution
            # _restore_sized_stop): keep retrying until the reads agree.
            _REPROTECT_SIGN_FLIP.add(ticker)
    if step.action in ("done", "wait"):
        (log.info if step.action == "done" else log.warning)(
            f"[{ticker}] reconcile: {path} re-protect: {step.reason}")
        if outcome_out is not None:
            if step.action == "done":
                outcome_out.update(placed=0.0, by=step.by, broker_qty=step.qty)
            elif covered is not None and step.alert is None:
                # A wait that cancelled nothing: the resting stops (not
                # being cancelled) still cover this many shares.
                outcome_out["cover"] = round(covered - cancelling, 4)
        if step.recheck:
            _queue_stop_coverage_recheck(ticker)
        return step.action == "done"
    # filled: stops of ours that FILLED (or part-filled) during the cancel;
    # their CHECK POSITION text goes out from the finally, saying what was
    # placed (placed_qty, None: nothing).
    filled: list = []
    placed_qty = None
    pre_qty = step.qty
    try:
        # The cover read is reused by the floor and the guard: nothing
        # resting, no floor to read; unread (or no rows back), the floor's
        # own single read.
        stop_price = floor_and_guard(
            stop_price, "queued_reprotect" if from_queue else "late_sell_reprotect",
            resting=None if covered is None else ((rows or None) if covered > 0 else []))
        if step.action == "cancel":
            ambiguous: list = []
            filled, still, exc = _reprotect_cancel(ticker, ambiguous_out=ambiguous)
            if filled:
                log.error(f"[{ticker}] reconcile: {path} re-protect: stop(s) {filled} FILLED "
                          f"during the cancel")
            if ambiguous:
                log.warning(f"[{ticker}] reconcile: {path} re-protect: stop(s) {ambiguous} may "
                            f"have filled during the cancel (status unknown); sizing from a "
                            f"fresh read")
            # A fresh read again only after a fill or a status that may mean
            # one. The stops left: not after a raised cancel.
            fresh_after = (_reprotect_fresh_held(ticker) if (filled or ambiguous) and exc is None
                           else None)
            left = (None if exc is not None
                    else _reprotect_left_after_cancel(ticker, bounded=not from_queue))
            step = _reprotect_plan(remaining, covered, fresh, selling, path=path, pt=pt,
                                   cancelling=cancelling, cancelled=True, filled=filled,
                                   still=still, ambiguous=ambiguous, cancel_exc=exc,
                                   fresh_after=fresh_after, left=left)
            if exc is None and left is None and step.action == "place":
                log.warning(f"[{ticker}] reconcile: stops unreadable after the cancel; stopping all "
                            f"{step.qty:g}")
            elif left:
                goes_on = step.qty if step.action == "place" else 0
                for still_cancelling in (False, True):
                    group = [o for o in left if (o.get("status") in execution._CANCELLING_STATUSES)
                             == still_cancelling]
                    if not group:
                        continue
                    prices = ", ".join(f"${float(o['stop_price']):.2f}" if o.get("stop_price")
                                       else "?" for o in group)
                    what = ("are still being cancelled, so not counted as cover" if still_cancelling
                            else "stay covered by stop(s) the cancel did not remove")
                    log.warning(f"[{ticker}] reconcile: {sum(float(o['qty']) for o in group):g} "
                                f"shares {what} ({prices}); ours @ ${float(stop_price):.2f} goes "
                                f"on {goes_on:g}")
            if step.action != "place":
                (log.info if step.action == "done" else log.warning)(
                    f"[{ticker}] reconcile: {path} re-protect: {step.reason}")
                if step.action == "done":
                    placed_qty = 0.0
                    if outcome_out is not None:
                        outcome_out.update(placed=0.0, by=step.by, broker_qty=step.qty)
                if step.recheck:
                    _queue_stop_coverage_recheck(ticker)
                return step.action == "done"
        try:
            result = manage_stop_place(ticker, step.qty, float(stop_price), **place_kw())
            placed_qty = step.qty
            if outcome_out is not None:
                outcome_out["placed"] = step.qty
        except Exception as e:
            log.error(f"[{ticker}] reconcile: stop placement after a late sell failed: {e}")
            # Ours may be cancelled (shares bare), or the failed place may
            # have rested: the re-check looks in ~60 s.
            _queue_stop_coverage_recheck(ticker)
            return False
        _record_placed_reprotect(ticker, result, stop_price, unfloored, stop_rec, guard,
                                 order, step.qty)
        if step.recheck and _queue_stop_coverage_recheck(ticker):
            # A stop of ours may still rest (an unconfirmed cancel), one
            # filled or may have during it, the stops left were unread or
            # still cancelling, or the place was sized from the cache: ~60 s.
            log.warning(f"[{ticker}] reconcile: {path} re-protect: stop placed while a cancel was "
                        f"pending, unconfirmed or unread, after a fill, or from the cache; stop "
                        f"coverage re-check queued in 60 s")
        return True
    finally:
        if filled:
            held_alerts.append(_reprotect_filled_text(ticker, filled, pre_qty, placed_qty))
        _send_alert_texts(held_alerts)   # after the place; once each


# ── New tasks: regime + scanner + stop monitor ────────────────────────────────

@app.task(name="tasks.assess_regime_daily", bind=True, max_retries=2)
def assess_regime_daily(self):
    """Daily market regime assessment at 9:30 AM ET."""
    try:
        from agents.market_regime import assess_regime
        regime = assess_regime()
        log.info(f"Regime assessed: {regime['regime']} (score={regime['score']})")
    except Exception as e:
        log.error(f"assess_regime_daily failed: {e}")
        raise self.retry(exc=e, countdown=120)


HELD_MOVE_SHADOW_PCT = 5.0   # risk_rules.md: "Review: Weekly or after 5%+ single-session move"


def _session_move_pct(bars: list[dict], today: str) -> float | None:
    """Close-to-close move of the session dated `today` (ET), in percent, or
    None when today's bar or a prior close is missing (holiday, no data)."""
    done = [b for b in bars or [] if b.get("close")]
    if len(done) < 2 or str(done[-1].get("time"))[:10] != today:
        return None
    prev, last = float(done[-2]["close"]), float(done[-1]["close"])
    return round((last - prev) / prev * 100, 2) if prev > 0 else None


def _cum_move_pct(bars: list[dict], today: str, sessions: int) -> float | None:
    """Close-to-close move over the last `sessions` sessions ending on the
    session dated `today` (ET), in percent, or None when today's bar or
    enough prior closes are missing (record only, audit 2026-12-04 05:23 #5)."""
    done = [b for b in bars or [] if b.get("close")]
    if len(done) < sessions + 1 or str(done[-1].get("time"))[:10] != today:
        return None
    base, last = float(done[-1 - sessions]["close"]), float(done[-1]["close"])
    return round((last - base) / base * 100, 2) if base > 0 else None


def _exit_frame(stop: dict, bars: list[dict]) -> dict:
    """One held position's exit frame from its position_stops row and its
    cached daily bars (oldest first): the last close, the highest close since
    opened_at, and in percent the gain, the peak gain, the giveback from that
    peak, the gain still needed to arm the trail, and the distance to the
    stop. None where an input is missing. Never raises."""
    from config import TRAILING_STOP_ACTIVATE

    def num(v):
        try:
            f = float(v)
            return f if f == f and abs(f) != float("inf") else None
        except (TypeError, ValueError):
            return None

    def pct(a, b):
        return round((a / b - 1) * 100, 2) if a is not None and b else None

    out = {"bucket": stop.get("thesis_bucket"), "trailing_active": stop.get("trailing_active"),
           "profit_target_taken": stop.get("profit_target_taken")}
    try:
        entry, stop_px = num(stop.get("entry_price")), num(stop.get("stop_price"))
        opened = str(stop.get("opened_at") or "")[:10]
        closes = [(str(b.get("time") or b.get("date") or "")[:10], num(b.get("close")))
                  for b in bars or []]
        closes = sorted((d, c) for d, c in closes if c is not None)
        since = [c for d, c in closes if not opened or d >= opened]
        last = closes[-1] if closes else (None, None)
        peak = max(since) if since else None
        arm = TRAILING_STOP_ACTIVATE.get(stop.get("thesis_bucket") or "")
        gain = pct(last[1], entry)
        out.update({
            "close_date": last[0], "bars_since_entry": len(since),
            "gain_pct": gain, "peak_gain_pct": pct(peak, entry),
            "giveback_from_peak_pct": pct(last[1], peak),
            "trail_arm_pct": round(arm * 100, 2) if arm is not None else None,
            "to_trail_arm_pp": (round(arm * 100 - gain, 2)
                                if arm is not None and gain is not None and not stop.get("trailing_active")
                                else None),
            "above_stop_pct": pct(last[1], stop_px),
            "stop_vs_entry_pct": pct(stop_px, entry),
        })
    except Exception as e:
        out["error"] = type(e).__name__
    return out


GAP_RISK_WINDOW = 250                  # overnight gaps per name (251 daily bars)
GAP_RISK_SNAPSHOT_MAX_AGE_MIN = 15     # book_heat's freshness for the snapshot
# Corporate-action guard: an overnight |gap| above this is flagged as a
# possible split or a stored-step artifact (price_history keeps old-scale rows
# from before a split's refresh; audit-method-notes "Price cache basis"). It
# is flagged, never dropped: the book replay is reported with and without
# those nights. A flag for reading the rows, not a threshold on anything.
GAP_SUSPECT_ABS_PCT = 40.0
_GAP_RISK_DEFINITIONS = {
    "units": "percent (10.0 = 10%)",
    "weight_pct": "snapshot market_value / snapshot total_value x 100 (long positions)",
    "gap": "open on day t / close on day t-1 - 1, consecutive price_history daily bars",
    "window": f"the last {GAP_RISK_WINDOW} gaps per name (its last {GAP_RISK_WINDOW + 1} bars)",
    "percentile": "linear interpolation between order statistics (numpy 'linear')",
    "stop_below_close_pct": "(close - stop) / close x 100, the name's newest bar's close, "
                            "position_stops stop",
    "nights_past_stop": "gaps <= -(stop_below_close_pct) in the name's window",
    "loss_at_stops_pct_nav": "sum of weight x max(1 - stop / (market_value / qty), 0): "
                             "book_heat's sum_open_risk measure, in percent",
    "loss_at_stops_close_basis_pct_nav": "the same with the newest close instead of the "
                                         "snapshot price",
    "book_gap": "sum over names of weight x that night's gap, on the nights every "
                "replayed name has a gap (common nights); no cap at the stops",
    "suspect_gaps": f"a name's window gaps with |gap| > {GAP_SUSPECT_ABS_PCT:g}%: a possible "
                    "split or stored-step artifact, flagged and kept in every field above",
    "_ex_suspect": "the book replay on the common nights left after removing every night on "
                   "which any replayed name has a suspect gap",
    "gap_split": "a name's window gaps by the calendar days between the two bars: weeknight = "
                 "1 day, long_close = more than 1 (weekends, holidays); n, p5, worst and "
                 "nights_past_stop for each, as above; undated = a gap whose two dates did "
                 "not both parse or are not in order (in neither kind), so weeknight + "
                 "long_close + undated = n_gaps",
}


def _pctile(sorted_vals: list[float], q: float) -> float | None:
    """q in [0, 1] of an ascending list, linear between order statistics."""
    n = len(sorted_vals)
    if not n:
        return None
    pos = q * (n - 1)
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _gap_span_days(prev_day, day):
    """Calendar days from one daily bar's date to the next (date, datetime or
    an ISO string), or None when either does not parse."""
    from datetime import date as _date, datetime as _dt

    def as_day(v):
        if isinstance(v, _dt):
            return v.date()
        if isinstance(v, _date):
            return v
        try:
            return _date.fromisoformat(str(v).strip()[:10])
        except (TypeError, ValueError):
            return None
    a, b = as_day(prev_day), as_day(day)
    return (b - a).days if a is not None and b is not None else None


def _gap_split(gaps, spans, stop_dist, r) -> dict:
    """Record only: a name's window gaps split into weeknight (1 calendar day
    between the bars) and long_close (more than 1: weekends, holidays), each
    {n, p5_pct, worst_pct, worst_date, nights_past_stop}; undated counts the
    gaps whose span is unknown or not positive (dates out of order), so the
    three counts add up to the window's gaps. stop_dist is 1 - stop / close (None without
    a stop or close). Percentiles as _book_gap_risk's. No threshold beyond
    the calendar."""
    out = {"undated": sum(1 for s in spans if s is None or s <= 0)}
    for kind, keep in (("weeknight", lambda s: s == 1), ("long_close", lambda s: s is not None and s > 1)):
        part = [(d, g) for (d, g), s in zip(gaps, spans) if keep(s)]
        rec = {"n": len(part), "p5_pct": None, "worst_pct": None, "worst_date": None,
               "nights_past_stop": None}
        if part:
            vals = sorted(g for _, g in part)
            worst = min(part, key=lambda x: x[1])
            rec.update(p5_pct=r(_pctile(vals, 0.05) * 100), worst_pct=r(worst[1] * 100),
                       worst_date=worst[0])
            if stop_dist is not None:
                rec["nights_past_stop"] = sum(1 for _, g in part if g <= -stop_dist)
        out[kind] = rec
    return out


def _book_gap_risk(positions: dict, pv, stops: dict, bars: dict, window: int = GAP_RISK_WINDOW) -> dict:
    """Pure: the book_gap_risk fields from a snapshot's positions_json and
    total_value (pv), position_stops as {ticker: stop}, and daily bars as
    {ticker: [{date, open, close}, ...] oldest first, or an Exception when the
    read failed}. Percent only: no value, cash or share count goes in.
    Definitions in _GAP_RISK_DEFINITIONS. A name without what a field needs
    gets None there with a reason. Never raises."""
    import math

    def num(x):
        try:
            x = float(x)
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None

    def r(x, nd=3):
        return round(x, nd) if x is not None else None
    out = {"read": "ok", "reason": None, "positions": [], "n_positions": 0, "n_no_stop": 0,
           "n_short": 0, "n_unpriced": 0, "invested_pct": None, "unprotected_weight_pct": None,
           "loss_at_stops_pct_nav": None, "loss_at_stops_close_basis_pct_nav": None,
           "replay_names": [], "replay_excluded": [], "n_common_nights": 0,
           "common_first_date": None, "common_last_date": None, "book_gap_p5_pct_nav": None,
           "book_gap_p1_pct_nav": None, "book_gap_worst_pct_nav": None,
           "book_gap_worst_date": None, "n_common_nights_any_past_stop": None,
           "n_suspect_gaps": 0, "suspect_names": [], "suspect_nights": [],
           "n_common_nights_ex_suspect": None, "book_gap_p5_pct_nav_ex_suspect": None,
           "book_gap_p1_pct_nav_ex_suspect": None, "book_gap_worst_pct_nav_ex_suspect": None,
           "book_gap_worst_date_ex_suspect": None,
           "n_common_nights_any_past_stop_ex_suspect": None}
    try:
        pv = num(pv)
        if not pv or pv <= 0:
            out.update(read="no_portfolio_value", reason="snapshot has no portfolio value")
            return out
        invested = unprot = heat = heat_close = 0.0
        heat_close_ok = True
        series: dict = {}
        weights: dict = {}
        dist: dict = {}
        for t, p in sorted((positions or {}).items()):
            if not isinstance(p, dict):
                continue
            qty, mv = num(p.get("qty")), num(p.get("market_value"))
            if qty is not None and qty < 0:
                out["n_short"] += 1
                continue
            if not qty:
                continue
            if mv is None or mv <= 0:
                out["n_unpriced"] += 1
                continue
            w = mv / pv
            invested += w
            row = {"ticker": t, "weight_pct": r(w * 100), "stop_below_close_pct": None,
                   "stop_below_snapshot_pct": None, "close_date": None, "n_gaps": 0,
                   "first_gap_date": None, "last_gap_date": None, "gap_p5_pct": None,
                   "gap_p1_pct": None, "gap_worst_pct": None, "gap_worst_date": None,
                   "nights_past_stop": None, "suspect_gaps": [], "reason": None,
                   "gap_split": None}
            out["n_positions"] += 1
            b = bars.get(t)
            if isinstance(b, Exception):
                row["reason"] = f"bars unreadable: {type(b).__name__}"
                b = []
            b = [x for x in (b or []) if num(x.get("open")) and num(x.get("close"))
                 and num(x.get("open")) > 0 and num(x.get("close")) > 0]
            gaps = [(b[i]["date"], b[i]["open"] / b[i - 1]["close"] - 1) for i in range(1, len(b))]
            # Record only (audit 2026-11-26-2053 #4): calendar days spanned by
            # each gap, for the weeknight / long-close split below.
            spans = [_gap_span_days(b[i - 1]["date"], b[i]["date"]) for i in range(1, len(b))]
            gaps, spans = gaps[-window:], spans[-window:]
            close = num(b[-1]["close"]) if b else None
            row["close_date"] = b[-1]["date"] if b else None
            stop = stops.get(str(t).upper())
            px = mv / qty
            if stop is None:
                out["n_no_stop"] += 1
                unprot += w
                row["reason"] = row["reason"] or "no position_stops record"
            else:
                row["stop_below_snapshot_pct"] = r((1 - stop / px) * 100)
                heat += w * max(1 - stop / px, 0.0)
                if close:
                    row["stop_below_close_pct"] = r((1 - stop / close) * 100)
                    heat_close += w * max(1 - stop / close, 0.0)
                else:
                    heat_close_ok = False
            if gaps:
                row["suspect_gaps"] = [{"date": d, "gap_pct": r(g * 100)} for d, g in gaps
                                       if abs(g) * 100 > GAP_SUSPECT_ABS_PCT]
                out["n_suspect_gaps"] += len(row["suspect_gaps"])
                vals = sorted(g for _, g in gaps)
                worst = min(gaps, key=lambda x: x[1])
                row.update(n_gaps=len(gaps), first_gap_date=gaps[0][0], last_gap_date=gaps[-1][0],
                           gap_p5_pct=r(_pctile(vals, 0.05) * 100), gap_p1_pct=r(_pctile(vals, 0.01) * 100),
                           gap_worst_pct=r(worst[1] * 100), gap_worst_date=worst[0])
                if stop is not None and close:
                    d = 1 - stop / close
                    row["nights_past_stop"] = sum(1 for _, g in gaps if g <= -d)
                    dist[t] = d
                try:     # record only: a failure here stays on this row
                    row["gap_split"] = _gap_split(gaps, spans, dist.get(t) if stop is not None
                                                  and close else None, r)
                except Exception as e:
                    row["gap_split"] = {"error": type(e).__name__}
                series[t] = dict(gaps)
                weights[t] = w
            else:
                row["reason"] = row["reason"] or "no gaps (fewer than 2 usable bars)"
            if len(gaps) < window and gaps:
                row["reason"] = row["reason"] or f"short window: {len(gaps)} of {window} gaps"
            out["positions"].append(row)
        out["invested_pct"] = r(invested * 100)
        out["unprotected_weight_pct"] = r(unprot * 100)
        out["loss_at_stops_pct_nav"] = r(heat * 100, 4)
        out["loss_at_stops_close_basis_pct_nav"] = r(heat_close * 100, 4) if heat_close_ok else None
        out["replay_names"] = sorted(series)
        out["replay_excluded"] = sorted(p["ticker"] for p in out["positions"] if p["ticker"] not in series)
        out["suspect_names"] = sorted(p["ticker"] for p in out["positions"] if p["suspect_gaps"])

        def replay(nights):
            """(p5, p1, worst, worst_date, nights any name past its stop), or Nones."""
            if not nights:
                return None, None, None, None, None
            book = [(d, sum(weights[t] * series[t][d] for t in series)) for d in nights]
            vals = sorted(v for _, v in book)
            worst = min(book, key=lambda x: x[1])
            past = sum(1 for d in nights
                       if any(t in dist and series[t][d] <= -dist[t] for t in series))
            return (r(_pctile(vals, 0.05) * 100, 4), r(_pctile(vals, 0.01) * 100, 4),
                    r(worst[1] * 100, 4), worst[0], past)
        if series:
            common = sorted(set.intersection(*(set(s) for s in series.values())))
            out["n_common_nights"] = len(common)
            if common:
                p5, p1, w, wd, past = replay(common)
                out.update(common_first_date=common[0], common_last_date=common[-1],
                           book_gap_p5_pct_nav=p5, book_gap_p1_pct_nav=p1,
                           book_gap_worst_pct_nav=w, book_gap_worst_date=wd,
                           n_common_nights_any_past_stop=past)
            bad = {d for t in series for d, g in series[t].items()
                   if abs(g) * 100 > GAP_SUSPECT_ABS_PCT}
            out["suspect_nights"] = sorted(bad.intersection(common))
            kept = [d for d in common if d not in bad]
            p5, p1, w, wd, past = replay(kept)
            out.update(n_common_nights_ex_suspect=len(kept), book_gap_p5_pct_nav_ex_suspect=p5,
                       book_gap_p1_pct_nav_ex_suspect=p1, book_gap_worst_pct_nav_ex_suspect=w,
                       book_gap_worst_date_ex_suspect=wd,
                       n_common_nights_any_past_stop_ex_suspect=past)
    except Exception as e:
        out.update(read=f"error: {type(e).__name__}", reason=str(e)[:200])
    return out


def _gap_risk_inputs():
    """The newest portfolio snapshot of this env (positions_json, total_value,
    timestamp), position_stops (ticker, stop_price) and the last
    GAP_RISK_WINDOW + 1 daily bars (date, open, close) of each long in the
    snapshot: three SELECTs in one read transaction, each under a 3 s
    statement timeout, so the record's time is bounded inside its 2 h-expiry
    host task. None when there is no snapshot; raises on a failed read. No
    broker call."""
    import db
    from config import TRADING_ENV
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 3000")
            cur.execute("SELECT positions_json, total_value, timestamp FROM portfolio_snapshots "
                        "WHERE trading_env=%s ORDER BY timestamp DESC LIMIT 1", (TRADING_ENV,))
            row = cur.fetchone()
            stops, bars = [], {}
            if row:
                cur.execute("SELECT ticker, stop_price FROM position_stops WHERE trading_env=%s",
                            (TRADING_ENV,))
                stops = cur.fetchall()
                held = []
                for t, p in (row[0] or {}).items():
                    try:
                        if float((p or {}).get("qty") or 0) > 0:
                            held.append(t)
                    except (TypeError, ValueError, AttributeError):
                        continue
                if held:
                    cur.execute(
                        "SELECT ticker, date, open, close FROM ("
                        " SELECT ticker, date, open, close, ROW_NUMBER() OVER "
                        " (PARTITION BY ticker ORDER BY date DESC) AS rn"
                        " FROM price_history WHERE ticker = ANY(%s)) ranked "
                        "WHERE rn <= %s ORDER BY ticker, date", (held, GAP_RISK_WINDOW + 1))
                    for t, d, o, c in cur.fetchall():
                        bars.setdefault(t, []).append(
                            {"date": str(d), "open": float(o) if o is not None else None,
                             "close": float(c) if c is not None else None})
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db._put_conn(conn)
    if not row or row[2] is None:
        return None
    return {"positions": row[0] or {}, "pv": row[1], "ts": row[2], "stops": stops, "bars": bars}


def book_gap_risk_record(today: str | None = None) -> bool:
    """Record only (config GAP_RISK_RECORD_ENABLED): one activity row (stage
    book_gap_risk) per ET session day, from position_exit_frame after the
    close: each held name's last GAP_RISK_WINDOW overnight gaps against
    today's stop distance, and the book's replayed overnight gap loss
    (_book_gap_risk). DB reads only (the newest snapshot, position_stops,
    price_history); no broker or vendor call. Percent only. The row carries
    the definitions, the window and the bar dates used, so it can be
    recomputed. Its reads are _gap_risk_inputs' three statements (3 s each).
    Deduplicated on shadow_key {env}:{ET date}. No threshold,
    alert, review or trade change. Never raises; returns whether a row was
    written."""
    try:
        import math
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        import db
        from config import TRADING_ENV, GAP_RISK_RECORD_ENABLED
        if not GAP_RISK_RECORD_ENABLED:
            return False
        today = today or datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        key = f"{TRADING_ENV}:{today}"
        done = db.get_activity_shadow_keys("book_gap_risk")
        if done is not None and key in done:
            return False
        rec: dict = {"read": None, "reason": None, "snapshot_at": None, "snapshot_age_min": None}
        try:
            inp = _gap_risk_inputs()
        except Exception as e:
            inp, rec["read"] = None, f"error: {type(e).__name__}"
            rec["reason"] = "snapshot or stop records unreadable"
        if inp is None and rec["read"] is None:
            rec["read"], rec["reason"] = "no_snapshot", "no portfolio snapshot for this env"
        if inp is not None:
            ts = inp["ts"] if inp["ts"].tzinfo else inp["ts"].replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - ts).total_seconds() / 60
            rec["snapshot_at"] = ts.astimezone(timezone.utc).isoformat()
            rec["snapshot_age_min"] = round(age, 1)
            stops = {}
            for t, sp in inp["stops"]:
                try:
                    sp = float(sp)
                except (TypeError, ValueError):
                    continue
                if t and math.isfinite(sp) and sp > 0:
                    stops[str(t).upper()] = sp
            rec.update(_book_gap_risk(inp["positions"], inp["pv"], stops, inp.get("bars") or {}))
            if rec["read"] == "ok" and age > GAP_RISK_SNAPSHOT_MAX_AGE_MIN:
                rec["read"] = "stale_snapshot"
                rec["reason"] = (f"newest snapshot {round(age)} min old (over "
                                 f"{GAP_RISK_SNAPSHOT_MAX_AGE_MIN}); fields computed from it")
        rec["close_dates"] = sorted({p.get("close_date") for p in rec.get("positions") or []
                                     if p.get("close_date")})
        rec["close_is_today"] = rec["close_dates"] == [today] if rec["close_dates"] else None
        rec.update({"session_date": today, "window_gaps": GAP_RISK_WINDOW,
                    "definitions": _GAP_RISK_DEFINITIONS, "env": TRADING_ENV, "shadow_key": key})
        msg = (f"book gap risk: {rec.get('n_positions')} names, invested "
               f"{rec.get('invested_pct')}%, gap p1 {rec.get('book_gap_p1_pct_nav')}% NAV, "
               f"worst {rec.get('book_gap_worst_pct_nav')}% NAV")
        return bool(db.log_activity_direct("book_gap_risk", "", msg, "neutral", rec))
    except Exception as e:
        log.warning(f"book gap risk record failed: {e}")
        return False


BOOK_DEPLOYMENT_STATEMENT_TIMEOUT_MS = 3000
_OFF_WATCHLIST = "(off watchlist)"
_BOOK_DEPLOYMENT_DEFINITIONS = {
    "units": "percent of net liquidation (10.0 = 10%)",
    "source": "portfolio_snapshots: the broker account snapshot (account.portfolio_value, "
              "account.cash and each position's market_value), newest at or before the record",
    "invested_pct": "sum of long positions' market_value / total_value x 100",
    "cash_pct": "cash / total_value x 100",
    "other_pct": "100 - invested_pct - cash_pct: shorts, unpriced positions and any broker "
                 "value not in either (none expected for a long-only cash book)",
    "cash_target_pct": "the cash_target_pct of the newest overall regime row at or before the "
                       "record (market_regime_log.portfolio_impact_json, set per regime in "
                       "agents/market_regime.py); the daily digest's cash line shows the same "
                       "value; no gate or sizing reads it",
    "gap_pct": "cash_pct - cash_target_pct (positive: more cash than the target)",
    "sector_weights_pct": "long weight per watchlist sector heading, the grouping "
                          "risk_manager.check_concentration's theme cap uses; names off the "
                          f"watchlist under '{_OFF_WATCHLIST}'",
    "theme_prefix_weights_pct": "the same grouped on the heading prefix before ' — ' "
                                "(risk_manager._theme_prefix, the theme-group shadow's grouping)",
    "ai_infra_pct": "long weight of risk_manager.AI_INFRA_TICKERS (the AI-infrastructure cap's set)",
    "largest_name_weight_pct": "the largest long position's weight",
}
# One statement, one round trip: the newest snapshot of this env at or before
# %(at)s and the newest regime row at or before %(at)s (overall rows only
# when REGIME_OVERALL_ONLY, as db.get_latest_regime reads).
_BOOK_DEPLOYMENT_SQL = (
    "SET TRANSACTION READ ONLY; SET LOCAL statement_timeout = %(ms)s; "
    "SELECT s.positions_json, s.total_value, s.cash, s.timestamp, r.regime, "
    "r.portfolio_impact_json->'cash_target_pct', r.timestamp FROM "
    "(SELECT positions_json, total_value, cash, timestamp FROM portfolio_snapshots "
    "WHERE trading_env = %(env)s AND timestamp <= %(at)s ORDER BY timestamp DESC LIMIT 1) s "
    "LEFT JOIN LATERAL (SELECT regime, portfolio_impact_json, timestamp FROM market_regime_log "
    "WHERE timestamp <= %(at)s {regime_where}ORDER BY timestamp DESC LIMIT 1) r ON true")


def _book_deployment(positions: dict, pv, cash, watchlist: dict | None, ai_infra=()) -> dict:
    """Pure: the book_deployment weights from a snapshot's positions_json,
    total_value (pv) and cash. Percent only: no value, cash or share count
    goes out. watchlist: {ticker: {"sector": heading}}, or None when it
    could not be read (the sector fields are then None). Never raises."""
    import math

    def num(x):
        try:
            x = float(x)
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None

    def r(x):
        return round(x * 100, 3) if x is not None else None
    out = {"read": "ok", "reason": None, "invested_pct": None, "cash_pct": None,
           "other_pct": None, "n_positions": 0, "n_short": 0, "n_unpriced": 0,
           "largest_name": None, "largest_name_weight_pct": None, "sector_weights_pct": None,
           "theme_prefix_weights_pct": None, "ai_infra_pct": None}
    try:
        pv = num(pv)
        if not pv or pv <= 0:
            out.update(read="no_portfolio_value", reason="snapshot has no portfolio value")
            return out
        weights: dict = {}
        for t, p in sorted((positions or {}).items()):
            if not isinstance(p, dict):
                continue
            qty, mv = num(p.get("qty")), num(p.get("market_value"))
            if qty is not None and qty < 0:
                out["n_short"] += 1
                continue
            if not qty:
                continue
            if mv is None or mv <= 0:
                out["n_unpriced"] += 1
                continue
            weights[str(t).upper()] = mv / pv
        invested = sum(weights.values())
        c = num(cash)
        out.update(n_positions=len(weights), invested_pct=r(invested),
                   cash_pct=r(c / pv) if c is not None else None,
                   ai_infra_pct=r(sum(w for t, w in weights.items() if t in set(ai_infra))))
        if c is not None:
            out["other_pct"] = round(100 - out["invested_pct"] - out["cash_pct"], 3)
        else:
            out["reason"] = "snapshot has no cash"
        if weights:
            top = max(sorted(weights), key=lambda t: weights[t])
            out.update(largest_name=top, largest_name_weight_pct=r(weights[top]))
        if watchlist is not None:
            from risk_manager import _theme_prefix
            sectors: dict = {}
            prefixes: dict = {}
            for t, w in weights.items():
                heading = (watchlist.get(t) or {}).get("sector", "") or ""
                sectors[heading or _OFF_WATCHLIST] = sectors.get(heading or _OFF_WATCHLIST, 0.0) + w
                pre = _theme_prefix(heading) or _OFF_WATCHLIST
                prefixes[pre] = prefixes.get(pre, 0.0) + w
            out["sector_weights_pct"] = {k: r(v) for k, v in sorted(sectors.items(),
                                                                    key=lambda kv: (-kv[1], kv[0]))}
            out["theme_prefix_weights_pct"] = {k: r(v) for k, v in sorted(
                prefixes.items(), key=lambda kv: (-kv[1], kv[0]))}
    except Exception as e:   # the class only: a message could carry a value
        out.update(read=f"error: {type(e).__name__}", reason="weights not computed")
    return out


def _book_deployment_inputs(at, conn=None):
    """The newest snapshot (positions_json, total_value, cash, timestamp) of
    this env at or before `at`, and the newest regime row's (regime,
    cash_target_pct, timestamp) at or before `at`: one execute (read only,
    statement_timeout BOOK_DEPLOYMENT_STATEMENT_TIMEOUT_MS, one SELECT),
    rolled back. None when there is no snapshot; raises on a failed read."""
    import db
    from config import TRADING_ENV, REGIME_OVERALL_ONLY
    where = "AND (regime_type = 'overall' OR regime_type IS NULL) " if REGIME_OVERALL_ONLY else ""
    own = conn is None
    conn = conn or db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(_BOOK_DEPLOYMENT_SQL.format(regime_where=where),
                        {"ms": int(BOOK_DEPLOYMENT_STATEMENT_TIMEOUT_MS), "env": TRADING_ENV,
                         "at": at})
            row = cur.fetchone()
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        if own:
            db._put_conn(conn)
    if not row or row[3] is None:
        return None
    return {"positions": row[0] or {}, "pv": row[1], "cash": row[2], "ts": row[3],
            "regime": row[4], "cash_target_pct": row[5], "regime_at": row[6]}


def book_deployment_fields(inp: dict | None, at, watchlist, ai_infra=()) -> dict:
    """The book_deployment row's fields from _book_deployment_inputs' result
    (None: no snapshot). Percent only. Never raises."""
    import math
    from datetime import timezone

    def iso(t):
        if t is None:
            return None
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    rec = {"source": "portfolio_snapshots", "source_as_of": None, "source_age_min": None,
           "regime": None, "regime_as_of": None, "cash_target_pct": None, "gap_pct": None}
    try:
        if inp is None:
            rec.update(_book_deployment({}, None, None, None),
                       read="no_snapshot", reason="no portfolio snapshot for this env")
            return rec
        ts = inp["ts"] if inp["ts"].tzinfo else inp["ts"].replace(tzinfo=timezone.utc)
        rec["source_as_of"] = iso(ts)
        rec["source_age_min"] = round((at - ts).total_seconds() / 60, 1)
        rec.update(_book_deployment(inp["positions"], inp["pv"], inp["cash"], watchlist, ai_infra))
        rec["regime"], rec["regime_as_of"] = inp.get("regime"), iso(inp.get("regime_at"))
        try:
            tgt = float(inp.get("cash_target_pct"))
            tgt = tgt if math.isfinite(tgt) else None
        except (TypeError, ValueError):
            tgt = None
        rec["cash_target_pct"] = tgt
        if tgt is None:
            rec["reason"] = rec["reason"] or "no cash_target_pct on the regime row"
        if tgt is not None and rec.get("cash_pct") is not None:
            rec["gap_pct"] = round(rec["cash_pct"] - tgt, 3)
    except Exception as e:   # the class only: a message could carry a value
        rec.update(read=f"error: {type(e).__name__}", reason="fields not computed")
    return rec


def book_deployment_record(today: str | None = None) -> bool:
    """Record only (config BOOK_DEPLOYMENT_RECORD_ENABLED): one activity row
    (stage book_deployment) per ET session day, from position_exit_frame
    after the close: invested and cash as percent of net liquidation, the
    regime's cash_target_pct and the gap to it, the position count, sector
    and largest-name weights (_BOOK_DEPLOYMENT_DEFINITIONS). One bounded DB
    read (_book_deployment_inputs) and the watchlist file; no broker call.
    Percent only: no dollar value goes in the row or the log. A failed read
    writes the row with read "error: <class>". Deduplicated on shadow_key
    {env}:{ET date}. No threshold, alert, sizing or order change. Never
    raises; returns whether a row was written."""
    try:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        import db
        from config import TRADING_ENV, BOOK_DEPLOYMENT_RECORD_ENABLED
        if not BOOK_DEPLOYMENT_RECORD_ENABLED:
            return False
        at = datetime.now(timezone.utc)
        today = today or at.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        key = f"{TRADING_ENV}:{today}"
        done = db.get_activity_shadow_keys("book_deployment")
        if done is not None and key in done:
            return False
        try:
            from knowledge_loader import load_watchlist
            watchlist, wl_read = load_watchlist(), "ok"
        except Exception as e:
            watchlist, wl_read = None, f"error: {type(e).__name__}"
        try:
            from risk_manager import AI_INFRA_TICKERS
        except Exception:
            AI_INFRA_TICKERS = ()
        try:
            rec = book_deployment_fields(_book_deployment_inputs(at), at, watchlist, AI_INFRA_TICKERS)
        except Exception as e:
            rec = book_deployment_fields(None, at, None)
            rec.update(read=f"error: {type(e).__name__}",
                       reason="snapshot or regime row unreadable")
        rec.update({"watchlist_read": wl_read, "session_date": today,
                    "definitions": _BOOK_DEPLOYMENT_DEFINITIONS, "env": TRADING_ENV,
                    "shadow_key": key})
        msg = (f"book deployment: invested {rec.get('invested_pct')}%, cash {rec.get('cash_pct')}% "
               f"vs target {rec.get('cash_target_pct')}% (gap {rec.get('gap_pct')} pp), "
               f"{rec.get('n_positions')} names, largest {rec.get('largest_name_weight_pct')}%")
        return bool(db.log_activity_direct("book_deployment", "", msg, "neutral", rec))
    except Exception as e:
        log.warning(f"book deployment record failed: {type(e).__name__}")
        return False


@app.task(name="tasks.position_exit_frame")
def position_exit_frame():
    """Log-only (audit 2026-11-07 11:07 #1): one activity row (stage
    position_exit_frame) per position_stops row after the close, so a
    position that climbed and gave it back toward its stop is visible, and
    the held brief's missing exit frame can be measured. Reads the cached
    daily bars (price_history). close_is_today flags a frame built on an
    older close (a holiday, or the refresh not done); broker_held flags a
    stop row for a name the broker no longer shows (None when positions are
    unreadable). No alert, no review."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import db
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    try:
        stops = db.get_all_position_stops(strict=True)
    except Exception as e:
        log.warning(f"position exit frame: position stops unreadable ({e})")
        try:   # its own reads say what it could not read
            book_gap_risk_record(today)
        except Exception as e2:
            log.warning(f"book gap risk record failed: {e2}")
        try:   # record only; its own read, fail-open
            book_deployment_record(today)
        except Exception as e2:
            log.warning(f"book deployment record failed: {type(e2).__name__}")
        return
    try:
        broker = {p.symbol for p in _get_client().get_all_positions() if float(p.qty or 0)}
    except Exception as e:
        broker = None
        log.warning(f"position exit frame: broker positions unreadable ({e})")
    frames = []
    for stop in stops:
        # Frames are all built before any is written, so one stop row that
        # fails to build (a non-dict row; _exit_frame's first lines sit
        # outside its own try) is skipped here instead of losing every write.
        try:
            ticker = stop.get("ticker") or ""
            try:
                bars = db.get_price_history(ticker, days=400)
            except Exception as e:
                log.debug(f"[{ticker}] position exit frame: bars unreadable ({type(e).__name__})")
                bars = []
            frame = _exit_frame(stop, bars)
            frame["bars_read"] = len(bars or [])        # 0: no frame could be computed
            frame["close_is_today"] = frame.get("close_date") == today
            frame["broker_held"] = (ticker in broker) if broker is not None else None
            frame.update(_exit_frame_plan_keys(ticker, bars, today))   # record only; never raises
            frame.update(_near_stop_record(_frame_last_close(bars), stop.get("stop_price"),
                                           bars, "frame_close"))       # record only; never raises
        except Exception as e:
            log.warning(f"position exit frame: a stop row was skipped ({type(e).__name__})")
            continue
        frames.append((ticker, stop, bars, frame))
    _add_open_risk_to_stop(frames)                   # record only; never raises
    for ticker, _stop, _bars, frame in frames:
        try:
            db.log_activity_direct(
                "position_exit_frame", ticker,
                f"exit frame: gain {frame.get('gain_pct')}%, peak {frame.get('peak_gain_pct')}%, "
                f"{frame.get('above_stop_pct')}% above the stop", "neutral",
                {**frame, "env": db.TRADING_ENV})
        except Exception as e:
            log.warning(f"[{ticker}] position exit frame: write failed ({e})")
    log.info(f"position exit frame: {len(stops)} positions")
    try:   # record only, after every exit frame row; its failure changes none of them
        book_gap_risk_record(today)
    except Exception as e:
        log.warning(f"book gap risk record failed: {e}")
    try:   # record only, after the gap-risk row; its own read, fail-open
        book_deployment_record(today)
    except Exception as e:
        log.warning(f"book deployment record failed: {type(e).__name__}")


_OPEN_RISK_SNAPSHOT_MAX_AGE_MIN = 15   # book_heat's and book_gap_risk's freshness


def _frame_last_close(bars: list[dict]) -> float | None:
    """The close _exit_frame calls the last one: the newest dated bar with a
    finite close. None when there is none. Never raises."""
    import math
    try:
        closes = []
        for b in bars or []:
            try:
                c = float(b.get("close"))
            except (TypeError, ValueError):
                continue
            if math.isfinite(c):
                closes.append((str(b.get("time") or b.get("date") or "")[:10], c))
        return sorted(closes)[-1][1] if closes else None
    except Exception:
        return None


# The rows RiskManager.get_atr's price_history path reads (_cached_bars_for_atr:
# get_atr's default days, 14, + 5). The near_stop ATR uses the same formula
# and window as get_atr's price_history path; it is not the ATR the stop was
# set from (the live stop's ATR came from IBKR bars at entry). Record only.
NEAR_STOP_ATR_ROWS = 19


def _near_stop_atr(bars) -> tuple:
    """(atr, atr_window_bars, atr_window_last, atr_read) over the newest
    NEAR_STOP_ATR_ROWS daily bars of `bars` (oldest first, price_history
    rows), by risk_manager._compute_atr. atr_window_bars is the number of true
    ranges averaged (rows - 1); atr_window_last the newest row's date.
    atr_read: "ok", "no_bars", "too_few_bars" (fewer than 2 rows),
    "nonfinite" (a NaN or infinite high, low or close anywhere in the window,
    checked before _compute_atr, or a non-finite mean), "zero", or
    "error:<class>". Never raises."""
    import math
    try:
        from risk_manager import _compute_atr
        rows = list(bars or [])[-NEAR_STOP_ATR_ROWS:]
        if not rows:
            return None, 0, None, "no_bars"
        hlc = [{"h": float(b["high"]), "l": float(b["low"]), "c": float(b["close"])} for b in rows]
        last = str(rows[-1].get("date") or rows[-1].get("time") or "")[:10] or None
        n = len(hlc) - 1
        if n < 1:
            return None, n, last, "too_few_bars"
        # _compute_atr's max() can pass over a NaN previous close, so every
        # value in the window is checked here first.
        if not all(math.isfinite(v) for b in hlc for v in b.values()):
            return None, n, last, "nonfinite"
        atr = _compute_atr(hlc)
        if atr is None or not math.isfinite(atr):
            return None, n, last, "nonfinite"
        if atr <= 0:
            return None, n, last, "zero"
        return atr, n, last, "ok"
    except Exception as e:
        return None, None, None, f"error:{type(e).__name__}"


def _near_stop_record(price, stop_px, bars, price_basis: str) -> dict:
    """Record only (audit 2026-11-26-2253 #3; config NEAR_STOP_RECORD_ENABLED;
    off: {}): how far a held name's price sits above its stop, in percent and
    in ATRs, on the position_exit_frame rows only. {"near_stop": {...},
    "near_stop_error": None}; when the record itself fails, {"near_stop":
    None, "near_stop_error": "<class>"}.
    near_stop: price and price_basis ("frame_close": the exit frame's last
    close), stop_price, stop_drop_pct ((price - stop) / price x 100, the drop
    from the price to the stop in percent of the price: positive above the
    stop, negative below; 2 dp; not above_stop_pct or pct_vs_stop, which are
    price / stop - 1, in percent of the stop), stop_dist_atr ((price - stop)
    / atr, 2 dp), atr (4 dp) with atr_source "price_history",
    atr_window_bars, atr_window_last and atr_read (_near_stop_atr; same
    formula and window as get_atr's price_history path, not the ATR the stop
    was set from). None where an input is missing or the stop is not
    positive. No threshold and no flag; nothing reads it, and no route,
    review, alert or prompt changes. Never raises."""
    try:
        import math
        import config
        if not getattr(config, "NEAR_STOP_RECORD_ENABLED", False):
            return {}

        def num(v):
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f if math.isfinite(f) else None
        p, s = num(price), num(stop_px)
        atr, n, last, read = _near_stop_atr(bars)
        diff = p - s if p is not None and p > 0 and s is not None and s > 0 else None
        rec = {"price": p, "price_basis": price_basis, "stop_price": s,
               "stop_drop_pct": round(diff / p * 100, 2) if diff is not None else None,
               "stop_dist_atr": round(diff / atr, 2) if diff is not None and atr else None,
               "atr": round(atr, 4) if atr else None, "atr_source": "price_history",
               "atr_window_bars": n, "atr_window_last": last, "atr_read": read}
        return {"near_stop": rec, "near_stop_error": None}
    except Exception as e:
        return {"near_stop": None, "near_stop_error": type(e).__name__}


def _exit_frame_plan_keys(ticker: str, bars: list[dict], today: str) -> dict:
    """Record only (config PLAN_KEYS_RECORD_ENABLED; off, {}): the ticker's
    active trade plan on its exit frame row (audit 2256 #3). plan_read "ok",
    "no_plan" or "error:<class>" (db.get_active_plan, strict); plan_id,
    plan_revision, plan_source; invalidation_vs_close_pct, target_vs_close_pct
    and t1_vs_close_pct, the level over the frame's close (_frame_last_close)
    less 1, in percent (negative: below the close); horizon_days_left,
    horizon_end less today (ET); catalyst_date_past, the catalyst date before
    today. next_print_days, the next earnings_calendar date less today, with
    next_print_read "ok", "no_row" or "error:<class>". None where an input is
    missing. Never raises."""
    try:
        from datetime import date as _date
        import config
        import db
        if not getattr(config, "PLAN_KEYS_RECORD_ENABLED", False):
            return {}
        day = _date.fromisoformat(today)
        keys = ("plan_id", "plan_revision", "plan_source", "invalidation_vs_close_pct",
                "target_vs_close_pct", "t1_vs_close_pct", "horizon_days_left",
                "catalyst_date_past", "next_print_days")
        out = dict.fromkeys(keys)
        try:
            plan = db.get_active_plan(ticker, strict=True)
            out["plan_read"] = "ok" if plan else "no_plan"
        except Exception as e:
            plan, out["plan_read"] = None, f"error:{type(e).__name__}"
        if plan:
            close = _frame_last_close(bars)

            def vs(level):
                try:
                    lv = float(level)
                except (TypeError, ValueError):
                    return None
                return round((lv / close - 1) * 100, 2) if close and lv > 0 else None

            end, cdate = plan.get("horizon_end"), plan.get("catalyst_date")
            out.update(plan_id=plan.get("id"), plan_revision=plan.get("revision"),
                       plan_source=plan.get("source"),
                       invalidation_vs_close_pct=vs(plan.get("invalidation_price")),
                       target_vs_close_pct=vs(plan.get("target_price")),
                       t1_vs_close_pct=vs(plan.get("t1")),
                       horizon_days_left=(end - day).days if end else None,
                       catalyst_date_past=(cdate < day) if cdate else None)
        try:
            nxt = db.get_next_earnings(ticker, strict=True)
            out["next_print_read"] = "ok" if nxt else "no_row"
            out["next_print_days"] = (nxt - day).days if nxt else None
        except Exception as e:
            out["next_print_read"] = f"error:{type(e).__name__}"
        return out
    except Exception as e:
        return {"plan_read": f"error:{type(e).__name__}"}


def _open_risk_snapshot() -> dict:
    """{"read", "positions", "pv", "age_min"} from the newest portfolio
    snapshot of this env (crew._book_heat_inputs: a DB read under a 3 s
    statement timeout, no broker call). read is "ok", "stale_snapshot"
    (older than _OPEN_RISK_SNAPSHOT_MAX_AGE_MIN; still used), "no_snapshot"
    or "error: <class>". Never raises."""
    try:
        from agents.crew import _book_heat_inputs
        inp = _book_heat_inputs()
    except Exception as e:
        return {"read": f"error: {type(e).__name__}", "positions": None, "pv": None, "age_min": None}
    if inp is None:
        return {"read": "no_snapshot", "positions": None, "pv": None, "age_min": None}
    age = inp.get("age_min")
    stale = not isinstance(age, (int, float)) or age > _OPEN_RISK_SNAPSHOT_MAX_AGE_MIN
    return {"read": "stale_snapshot" if stale else "ok",
            "positions": inp.get("positions") if isinstance(inp.get("positions"), dict) else {},
            "pv": inp.get("pv"), "age_min": round(age, 1) if isinstance(age, (int, float)) else None}


def _open_risk_to_stop(stop_px, close, position, pv) -> tuple[float | None, str, bool | None]:
    """Pure: (frac, read, stop_at_or_above_price) for one position:
    max(close - stop, 0) x qty / pv, rounded to 6 places, as book_heat
    counts it (0 for a stop at or above the price). read: "ok", "no_stop"
    (no usable stop price), "no_price" (no close), "not_in_snapshot" (the
    snapshot holds no long qty), "no_portfolio_value" (pv missing or not
    positive) or "error: <class>". Never raises."""
    import math

    def num(x):
        try:
            x = float(x)
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None
    try:
        pv, stop_px, close = num(pv), num(stop_px), num(close)
        if not pv or pv <= 0:
            return None, "no_portfolio_value", None
        if stop_px is None or stop_px <= 0:
            return None, "no_stop", None
        if close is None or close <= 0:
            return None, "no_price", None
        qty = num((position or {}).get("qty")) if isinstance(position, dict) else None
        if not qty or qty <= 0:
            return None, "not_in_snapshot", None
        above = stop_px >= close
        return round(max(close - stop_px, 0.0) * qty / pv, 6), "ok", above
    except Exception as e:
        return None, f"error: {type(e).__name__}", None


def _name_gap_tail(ticker: str, bars: list[dict]) -> dict:
    """One name's overnight-gap tail as book_gap_risk defines it: the
    position row _book_gap_risk builds from these bars (its gap, window,
    percentile and suspect-gap definitions, unchanged). {"read", "gap_p5_pct",
    "gap_p1_pct", "n_gaps", "n_suspect_gaps", "last_gap_date"}; read is "ok",
    "no_gaps" or "error: <class>". The weight inputs are placeholders: only
    the per-name gap fields are taken. Never raises."""
    out = {"read": None, "gap_p5_pct": None, "gap_p1_pct": None, "n_gaps": 0,
           "n_suspect_gaps": 0, "last_gap_date": None}
    try:
        t = str(ticker).upper()
        b = [{"date": x.get("date"), "open": x.get("open"), "close": x.get("close")}
             for x in (bars or []) if isinstance(x, dict)]
        rows = _book_gap_risk({t: {"qty": 1.0, "market_value": 1.0}}, 1.0, {}, {t: b})["positions"]
        row = rows[0] if rows else {}
        out.update(gap_p5_pct=row.get("gap_p5_pct"), gap_p1_pct=row.get("gap_p1_pct"),
                   n_gaps=row.get("n_gaps") or 0, n_suspect_gaps=len(row.get("suspect_gaps") or []),
                   last_gap_date=row.get("last_gap_date"))
        out["read"] = "ok" if out["gap_p5_pct"] is not None else "no_gaps"
    except Exception as e:
        out["read"] = f"error: {type(e).__name__}"
    return out


def _gap_adjusted_open_risk(stop_px, close, position, pv, gap_pct) -> float | None:
    """Pure: max(close - stop, -gap x close, 0) x qty / pv, rounded to 6
    places: the loss if the stop-market order fills at an opening gap of
    gap_pct (percent, signed; a gap above the stop distance fills below the
    stop), else at the stop. None when an input is missing (the same inputs
    _open_risk_to_stop needs, plus the gap). Never raises."""
    import math
    try:
        vals = [float(x) for x in (stop_px, close, pv, gap_pct)]
        qty = float((position or {}).get("qty")) if isinstance(position, dict) else None
        if qty is None or not all(math.isfinite(v) for v in vals + [qty]):
            return None
        stop_px, close, pv, gap = vals[0], vals[1], vals[2], vals[3] / 100.0
        if pv <= 0 or stop_px <= 0 or close <= 0 or qty <= 0:
            return None
        return round(max(close - stop_px, -gap * close, 0.0) * qty / pv, 6)
    except (TypeError, ValueError):
        return None
    except Exception:
        return None


def _held_long(position) -> bool:
    """Pure: a snapshot position dict with a finite qty above 0. Never raises."""
    import math
    try:
        q = float((position or {}).get("qty") or 0) if isinstance(position, dict) else 0.0
        return math.isfinite(q) and q > 0
    except (TypeError, ValueError):
        return False


def _uncapped_weight(position, pv) -> float | None:
    """Pure: snapshot market_value / pv for a held long (book_heat's
    unprotected_value and book_gap_risk's unprotected_weight measure, as a
    fraction, 6 places). None when not a long with a positive market value, or
    pv is not positive. Never raises."""
    import math
    try:
        if not isinstance(position, dict):
            return None
        qty, mv, pv = float(position.get("qty") or 0), float(position.get("market_value")), float(pv)
        if not all(math.isfinite(v) for v in (qty, mv, pv)) or qty <= 0 or mv <= 0 or pv <= 0:
            return None
        return round(mv / pv, 6)
    except (TypeError, ValueError):
        return None
    except Exception:
        return None


def _add_open_risk_to_stop(frames: list) -> None:
    """Record only (config OPEN_RISK_TO_STOP_RECORD_ENABLED): adds to each
    position_exit_frame row (frames: [(ticker, stop row, bars, frame)])
    open_risk_to_stop_frac and open_risk_to_stop {read, stop_source,
    price_source, stop_at_or_above_price}, and to every row the same
    open_risk_book: the sum of the per-row fracs (None when no row has one),
    the counts by read, the
    snapshot names with a long qty and no stop row (n_held_without_stop_row),
    and the snapshot's read and age. One snapshot read; the close is the
    frame's own. Audit 2256 #5 adds, as separate terms: per row
    open_risk_gap_adjusted (the same risk at the name's book_gap_risk p5 and
    p1 opening gaps, from the frame's bars), uncapped_weight_frac on a held
    row without a usable stop price, and on the book the uncapped weight
    (held longs with no stop row or no stop price, snapshot weight) and the
    gap-adjusted sums. Stop coverage is not recorded: this task reads no
    open orders, and no broker call is added. Fractions and counts only.
    Off: nothing added. Never
    raises: a failure leaves the rows as _exit_frame made them, with
    open_risk_book {"read": "error: <class>"} where it can."""
    try:
        import config
        if not getattr(config, "OPEN_RISK_TO_STOP_RECORD_ENABLED", False):
            return
        snap = _open_risk_snapshot()
        positions = {str(t).upper(): p for t, p in (snap.get("positions") or {}).items()}
        ok = snap["read"] in ("ok", "stale_snapshot")
        total, reads, n_above, tickers = 0.0, {}, 0, set()
        gap_tot = {"p5": 0.0, "p1": 0.0}
        gap_n = {"p5": 0, "p1": 0}
        unc = {"no_stop_row": 0.0, "no_stop_price": 0.0}
        unc_tickers = {"no_stop_row": [], "no_stop_price": []}
        n_unc_unpriced = 0
        for ticker, stop, bars, frame in frames:
            tickers.add(str(ticker).upper())
            position = positions.get(str(ticker).upper())
            stop_px, close = (stop or {}).get("stop_price"), _frame_last_close(bars)
            if ok:
                frac, read, above = _open_risk_to_stop(stop_px, close, position, snap.get("pv"))
            else:
                frac, read, above = None, snap["read"], None
            frame["open_risk_to_stop_frac"] = frac
            frame["open_risk_to_stop"] = {"read": read, "stop_source": "position_stops",
                                          "price_source": "price_history_close",
                                          "stop_at_or_above_price": above}
            reads[read] = reads.get(read, 0) + 1
            n_above += bool(above)
            if frac is not None:
                total += frac
            # Gap-adjusted variant (audit 2256 #5): the same row at the name's
            # book_gap_risk p5 and p1 opening gaps; only where the base is ok.
            tail = _name_gap_tail(ticker, bars)
            g = {"read": read if read != "ok" else tail["read"], "gap_p5_pct": tail["gap_p5_pct"],
                 "gap_p1_pct": tail["gap_p1_pct"], "n_gaps": tail["n_gaps"],
                 "n_suspect_gaps": tail["n_suspect_gaps"], "last_gap_date": tail["last_gap_date"],
                 "gap_p5_frac": None, "gap_p1_frac": None}
            if read == "ok":
                for q in ("p5", "p1"):
                    v = _gap_adjusted_open_risk(stop_px, close, position, snap.get("pv"),
                                                tail[f"gap_{q}_pct"])
                    g[f"gap_{q}_frac"] = v
                    if v is not None:
                        gap_tot[q] += v
                        gap_n[q] += 1
            frame["open_risk_gap_adjusted"] = g
            # A stop row without a usable stop price: a held long's weight is
            # uncapped ("no_stop" is read before the qty, so check the hold).
            if read == "no_stop" and ok and _held_long(position):
                w = _uncapped_weight(position, snap.get("pv"))
                frame["uncapped_weight_frac"] = w
                if w is not None:
                    unc["no_stop_price"] += w
                    unc_tickers["no_stop_price"].append(str(ticker).upper())
                else:
                    n_unc_unpriced += 1
        held_no_stop = 0
        for t, p in sorted(positions.items()):
            if t in tickers or not _held_long(p):
                continue
            held_no_stop += 1
            w = _uncapped_weight(p, snap.get("pv"))
            if w is None:
                n_unc_unpriced += 1
            else:
                unc["no_stop_row"] += w
                unc_tickers["no_stop_row"].append(t)
        # The uncapped terms need a positive NAV (a unit position's weight is None otherwise).
        pv_ok = ok and _uncapped_weight({"qty": 1, "market_value": 1}, snap.get("pv")) is not None
        # None unless at least one row has a frac: an all-missing book is unknown, not 0.
        book = {"book_open_risk_to_stop_frac": round(total, 6) if reads.get("ok") else None,
                "n_rows": len(frames), "n_by_read": reads, "n_stop_at_or_above_price": n_above,
                "n_held_without_stop_row": held_no_stop if ok else None,
                "snapshot_read": snap["read"], "snapshot_age_min": snap.get("age_min"),
                "stop_source": "position_stops", "price_source": "price_history_close",
                "definition": "max(close - stop, 0) x snapshot qty / snapshot total_value",
                # Separate terms, never folded into the capped total above.
                "book_uncapped_weight_frac": round(sum(unc.values()), 6) if pv_ok else None,
                "uncapped_weight_frac_by_cause": {k: round(v, 6) for k, v in unc.items()} if pv_ok else None,
                "uncapped_tickers_by_cause": unc_tickers if pv_ok else None,
                "n_uncapped_unpriced": n_unc_unpriced if pv_ok else None,
                "uncapped_definition": "snapshot market_value / snapshot total_value for each held "
                                       "long with no position_stops row (no_stop_row) or a row "
                                       "without a usable stop price (no_stop_price)",
                "book_open_risk_gap_p5_frac": round(gap_tot["p5"], 6) if gap_n["p5"] else None,
                "book_open_risk_gap_p1_frac": round(gap_tot["p1"], 6) if gap_n["p1"] else None,
                "n_gap_adjusted": dict(gap_n),
                "gap_adjusted_definition": "per row max(close - stop, -gap x close, 0) x snapshot "
                                           "qty / snapshot total_value, gap = the name's "
                                           "book_gap_risk gap_p5_pct or gap_p1_pct from the "
                                           "frame's bars (signed; suspect gaps kept, counted); "
                                           "the book figure sums per-name tails, not a joint "
                                           "percentile (book_gap_risk's replay is the joint one)",
                "stop_coverage": "not_read: position_exit_frame reads no open orders, and "
                                 "stop coverage needs a broker open-order read"}
        for _t, _s, _b, frame in frames:
            frame["open_risk_book"] = book
    except Exception as e:
        log.warning(f"open risk to stop record failed: {type(e).__name__}")
        for _t, _s, _b, frame in frames:
            try:
                frame.setdefault("open_risk_book", {"read": f"error: {type(e).__name__}"})
            except Exception:
                pass


def _stop_coverage(positions: dict | None, open_orders: list[dict] | None) -> dict:
    """Per held long position, working SELL stop quantity over held quantity
    (_working_sell_stops' definition), as a ratio: no share counts.
    uncovered lists tickers under 1.0. Unreadable inputs give
    {"readable": False}."""
    if positions is None or open_orders is None:
        return {"readable": False}
    stops: dict[str, float] = {}
    for o in _working_sell_stops(open_orders):
        stops[o["ticker"].upper()] = stops.get(o["ticker"].upper(), 0.0) + float(o["qty"] or 0)
    ratio = {}
    for t, p in positions.items():
        try:
            qty = float(p.get("qty") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if qty > 0:
            ratio[t.upper()] = round(stops.get(t.upper(), 0.0) / qty, 3)
    return {"readable": True, "ratio": ratio,
            "uncovered": sorted(t for t, r in ratio.items() if r < 1.0)}


def _canary_verdict(running: dict, on_disk: dict, counts: dict | None) -> dict:
    """The post-boot canary's checks from the ops worker's own code shas (other
    services are covered only through today's boot rows: one that has not
    rebooted since 05:00 writes none and is not checked), a fresh
    read of the repo, and get_canary_counts. failed lists hard failures
    (no screens since 05:00, code changed on disk since this process
    started, more than one code_sha among today's boot rows, a dirty tree,
    an unreadable count); warnings lists soft ones (no verdicts yet, any
    ANALYST_FAILED)."""
    failed, warnings = [], []
    # code_sha, not head_sha: a research-log-only pull moves HEAD but not
    # the code.
    run_code = str(running.get("code_sha") or "").removesuffix("-dirty")
    disk_code = str(on_disk.get("code_sha") or "").removesuffix("-dirty")
    if run_code and disk_code and run_code != disk_code:
        failed.append("code_on_disk_differs_from_running")
    if str(running.get("code_sha") or "").endswith("-dirty") or str(on_disk.get("code_sha") or "").endswith("-dirty"):
        failed.append("dirty_tree")
    if counts is None:
        failed.append("counts_unreadable")
    else:
        if counts["screens"] == 0:
            failed.append("no_screens_since_0500")
        if counts["verdicts"] == 0:
            warnings.append("no_verdicts_since_0500")
        if counts["analyst_failed"]:
            warnings.append("analyst_failed")
        shas = sorted({b["code_sha"] for b in counts["boots"] if b.get("code_sha")})
        if len(shas) > 1:
            failed.append("mixed_boot_code_sha")
        if not counts["boots"]:
            warnings.append("no_boot_rows_since_0500")
    return {"ok": not failed, "failed": failed, "warnings": warnings}


@app.task(name="tasks.post_boot_canary")
def post_boot_canary():
    """Log-only (audit 2026-11-07 19:07 #6): new code first runs at the
    unattended 05:00 boot, and the watchdog only checks that processes are
    alive. At 10:30 ET on NYSE days, one activity row (stage
    post_boot_canary) records whether the code this worker booted is still
    the code on disk, whether today's boot rows agree on one code_sha, and
    how many screens and verdicts there have been since 05:00. A hard
    failure is a log ERROR, read only by the 15-min operator monitor
    session until alert_triage is installed (audit 1907 #2); nothing is
    sent to Telegram and nothing is stopped or rolled back. Never raises."""
    from datetime import datetime, time as dtime
    from zoneinfo import ZoneInfo
    try:
        import db
        from market_calendar import NYSE_HOLIDAYS
        from agents.analyst import _CODE_SHA, _git_code_sha
        et = ZoneInfo("America/New_York")
        today = datetime.now(et).date()
        if today.weekday() >= 5 or today in NYSE_HOLIDAYS:
            return
        since = datetime.combine(today, dtime(5, 0), et)
        on_disk = _git_code_sha()
        counts = db.get_canary_counts(since)
        verdict = _canary_verdict(_CODE_SHA, on_disk, counts)
        # Stop coverage on every held name (audit 2026-11-08 13:18 #4: the
        # run47 load rewrites stop placement on part-filled and manual sells).
        try:
            import ibkr
            open_orders = ibkr.get_open_orders()
        except Exception as e:
            log.warning(f"post-boot canary: open-order read failed: {e}")
            open_orders = None
        try:
            positions = _snapshot_positions_or_none(30)
        except Exception as e:
            log.warning(f"post-boot canary: snapshot read failed: {e}")
            positions = None
        coverage = _stop_coverage(positions, open_orders)
        if not coverage["readable"]:
            verdict["warnings"].append("stop_coverage_unreadable")
        elif coverage["uncovered"]:
            verdict["failed"].append("holdings_without_full_stop")
            verdict["ok"] = False
        extra = {"day": today.isoformat(), **verdict, "counts": counts, "stop_coverage": coverage,
                 "running": dict(_CODE_SHA), "on_disk": on_disk, "env": db.TRADING_ENV}
        db.log_activity_direct("post_boot_canary", "",
                               "post-boot canary: " + ("ok" if verdict["ok"] else ", ".join(verdict["failed"])),
                               "neutral" if verdict["ok"] else "alert", extra)
        if not verdict["ok"]:
            log.error(f"post-boot canary failed: {verdict['failed']} (warnings {verdict['warnings']})")
        elif verdict["warnings"]:
            log.warning(f"post-boot canary warnings: {verdict['warnings']}")
    except Exception as e:
        log.warning(f"post-boot canary did not run: {e}")


_READINESS_CODE_FAILURES = ("code_on_disk_differs_from_running", "dirty_tree", "mixed_boot_code_sha",
                            "counts_unreadable")


def _readiness_problems(verdict: dict, coverage: dict) -> list[str]:
    """What the pre-open check reports: the canary's code failures (screen
    and verdict counts are left out, since screens may not have run by
    08:45) and stop coverage. Empty means ready."""
    out = [f for f in verdict.get("failed", []) if f in _READINESS_CODE_FAILURES]
    if not coverage.get("readable"):
        out.append("positions or open orders unreadable from IBKR, stop coverage unknown")
    elif coverage.get("uncovered"):
        out.append("without a full working stop: " + ", ".join(coverage["uncovered"]))
    return out


def _readiness_deferred_due(now=None) -> list[dict] | None:
    """For the 08:45 readiness row (audit 2026-12-07 03:23 #5, record only):
    each deferred entry (db.get_deferred_entries) with when its retry is due
    (_deferred_retry_due_at), so the row shows what the open will retry.
    None when the read fails. Never raises."""
    try:
        import db
        from datetime import datetime
        out = []
        rows = db.get_deferred_entries()
        try:
            ran = _deferred_state_load(_DEFERRED_RETRY_RAN_KEY) if rows else {}
        except Exception:
            ran = {}
        for row in rows:
            try:
                # A retry that already ran and left the row FAILED is due for
                # its re-check, as in the stuck check (audit 05:23 nit).
                r = ran.get(str(row.get("id")))
                due = _deferred_retry_due_at(row, datetime.fromisoformat(r) if r else None).isoformat()
            except Exception:
                due = None
            out.append({"id": row.get("id"), "ticker": row.get("ticker"),
                        "action": row.get("action"), "due_at": due})
        return out
    except Exception as e:
        log.debug(f"pre-open readiness: deferred read failed: {type(e).__name__}")
        return None


def _readiness_vram() -> dict:
    """For the 08:45 readiness check (audit 2026-12-07 05:23 #1): the
    analyst model's share of bytes in VRAM (None if not loaded or
    unreadable), the other GPU processes (_gpu_other_apps) and below_floor
    (share under config OLLAMA_VRAM_SHARE_FLOOR). Never raises."""
    try:
        import config
        from agents import analyst
        share = (analyst._ollama_ps_state() or {}).get("vram_share")
        floor = float(getattr(config, "OLLAMA_VRAM_SHARE_FLOOR", 0.90))
        return {"analyst_vram_share": share, "gpu_other_apps": _gpu_other_apps(),
                "below_floor": share is not None and share < floor}
    except Exception:
        return {}


@app.task(name="tasks.pre_open_readiness")
def pre_open_readiness():
    """08:45 ET on NYSE days: the canary's code checks and stop coverage on
    every held name, before the open rather than at 10:30 (audit 2026-11-08
    11:07 #3). Sends one Telegram message only when something is wrong;
    silence means ready (the watchdog covers a stack that is down). Writes
    one activity row (stage pre_open_readiness) either way. Never raises."""
    from datetime import datetime, time as dtime
    from zoneinfo import ZoneInfo
    try:
        import config
        import db
        from market_calendar import NYSE_HOLIDAYS
        from agents.analyst import _CODE_SHA, _git_code_sha
        et = ZoneInfo("America/New_York")
        today = datetime.now(et).date()
        if today.weekday() >= 5 or today in NYSE_HOLIDAYS:
            return
        counts = db.get_canary_counts(datetime.combine(today, dtime(5, 0), et))
        verdict = _canary_verdict(_CODE_SHA, _git_code_sha(), counts)
        try:
            import ibkr
            open_orders = ibkr.get_open_orders()
        except Exception as e:
            log.warning(f"pre-open readiness: open-order read failed: {e}")
            open_orders = None
        try:
            positions = _snapshot_positions_or_none(30)
        except Exception as e:
            log.warning(f"pre-open readiness: snapshot read failed: {e}")
            positions = None
        coverage = _stop_coverage(positions, open_orders)
        problems = _readiness_problems(verdict, coverage)
        vram = _readiness_vram()
        if vram.get("below_floor"):
            problems.append(f"analyst model only {vram['analyst_vram_share']:.0%} in GPU memory"
                            + (" (other GPU processes: " + ", ".join(o["name"] for o in vram["gpu_other_apps"])
                               + ")" if vram.get("gpu_other_apps") else ""))
        # Sent before the row: in a DB outage (counts_unreadable) the write
        # would fail too, and silence would read as ready (audit 2026-11-08
        # 19:19 #9).
        if problems:
            import alerts
            alerts._send("⚠️ <b>Helios pre-open check</b> (08:45 ET)\n"
                         + "\n".join(f"• {p}" for p in problems))
        try:
            db.log_activity_direct("pre_open_readiness", "",
                                   "pre-open readiness: " + ("ok" if not problems else "; ".join(problems)),
                                   "neutral" if not problems else "alert",
                                   {"day": today.isoformat(), "problems": problems, "stop_coverage": coverage,
                                    "canary_failed": verdict.get("failed"), "env": db.TRADING_ENV,
                                    "deferred_due": _readiness_deferred_due(),
                                    "analyst_vram_share": vram.get("analyst_vram_share"),
                                    "gpu_other_apps": vram.get("gpu_other_apps"),
                                    "fallback_enabled": bool(getattr(config, "STALE_QUOTE_FALLBACK_ENABLED",
                                                                     False))})
        except Exception as e:
            log.warning(f"pre-open readiness row not written: {e}")
    except Exception as e:
        log.warning(f"pre-open readiness did not run: {e}")


def _ledger_by_ticker(trades: list[dict], broker: dict | None, stops: set,
                      open_outcomes: dict) -> dict:
    """Per ticker, from get_ledger_trades rows (oldest first): buys, sells,
    the ledger's net, the broker's quantity (None when positions were
    unreadable), whether a stop record and how many open outcomes exist,
    match (ledger net == broker quantity; None when the broker is unknown)
    and first_negative_at, when the running ledger net first went below
    zero (a sell of shares the ledger never bought). Covers every ticker in
    any of the four sources."""
    out: dict = {}
    names = {t["symbol"] for t in trades} | set(broker or {}) | set(stops) | set(open_outcomes)
    for name in sorted(n for n in names if n):
        rows = [t for t in trades if t["symbol"] == name]
        buys = sells = net = 0.0
        other = 0
        first_negative_at = None
        for t in rows:
            q = t["quantity"]
            if t["side"] == "BUY":
                buys += q
                net += q
            elif t["side"] == "SELL":
                sells += q
                net -= q
            else:
                other += 1          # a side value the net ignores (professor 67h)
            if net < 0 and first_negative_at is None:
                first_negative_at = t["timestamp"].isoformat() if hasattr(t["timestamp"], "isoformat") \
                    else str(t["timestamp"])
        bq = None if broker is None else float(broker.get(name, 0.0))
        out[name] = {"ledger_buys": buys, "ledger_sells": sells, "ledger_net": net,
                     "broker_qty": bq, "stop_record": name in stops,
                     "open_outcomes": int(open_outcomes.get(name, 0)),
                     "match": None if bq is None else abs(net - bq) < 1e-9,
                     "first_negative_at": first_negative_at, "other_side_rows": other,
                     "last_trade_at": (rows[-1]["timestamp"].isoformat()
                                       if rows and hasattr(rows[-1]["timestamp"], "isoformat") else None)}
    return out


@app.task(name="tasks.ledger_reconcile")
def ledger_reconcile():
    """Log-only (audit 2026-11-07 17:17 #3): one activity row (stage
    ledger_reconcile) with the trade ledger's net shares per ticker against
    the broker's quantity, the stop records and the open outcomes. Nothing
    compared them: QBTS and LUNR were sold beyond what the ledger bought.
    A mismatch is logged as a warning; no alert, no repair."""
    import db
    trades = db.get_ledger_trades()
    if trades is None:
        log.warning("ledger reconcile: trades unreadable; skipping")
        return
    try:
        broker = {}
        for p in _get_client().get_all_positions():
            if float(p.qty or 0):
                broker[p.symbol] = broker.get(p.symbol, 0.0) + float(p.qty)
    except Exception as e:
        broker = None
        log.warning(f"ledger reconcile: broker positions unreadable ({e})")
    try:
        stops = {s.get("ticker") for s in db.get_all_position_stops(strict=True)}
        outcomes: dict = {}
        for o in db.get_open_outcomes(strict=True):
            outcomes[o["ticker"]] = outcomes.get(o["ticker"], 0) + 1
    except Exception as e:
        log.warning(f"ledger reconcile: stops or outcomes unreadable ({e}); skipping")
        return
    by_ticker = _ledger_by_ticker(trades, broker, stops, outcomes)
    # None, not [], when the broker wasn't read: no match verdict (SEF 155j).
    mismatched = (sorted(t for t, r in by_ticker.items() if r["match"] is False)
                  if broker is not None else None)
    negative = sorted(t for t, r in by_ticker.items() if r["first_negative_at"])
    try:
        db.log_activity_direct(
            "ledger_reconcile", "",
            (f"ledger reconcile: {len(mismatched)} of {len(by_ticker)} tickers differ from the broker"
             if mismatched is not None else
             f"ledger reconcile: {len(by_ticker)} tickers, broker positions unreadable"),
            "neutral", {"tickers": by_ticker, "mismatched": mismatched, "ledger_negative": negative,
                        "broker_read": broker is not None, "trade_rows": len(trades),
                        "env": db.TRADING_ENV})
    except Exception as e:
        log.warning(f"ledger reconcile: write failed ({e})")
    if mismatched:
        log.warning(f"ledger reconcile: ledger net differs from the broker for {mismatched}")


_YIELD_BASELINE_DAYS = 5     # prior weekdays the day is compared with
_YIELD_DROP_RATIO = 0.5      # flagged below half the baseline mean ...
_YIELD_MIN_BASELINE = 20     # ... when that mean is at least 20 items a day


def _yield_summary(day, counts: list[dict]) -> dict:
    """{source: {"n", "baseline_mean", "baseline_days", "ratio", "drop"}} for
    one ET day from get_seen_item_counts rows covering it and the weeks
    before. The baseline is the prior _YIELD_BASELINE_DAYS weekdays that had
    any item in any source (a missing source on such a day counts as 0); a
    weekday with no items at all (a holiday, the stack down) is skipped, at
    most 10 weekdays back (professor 68a). drop is only set on weekdays."""
    from datetime import timedelta
    by = {}
    totals: dict = {}
    for r in counts:
        by.setdefault(r["source"], {})[r["day"]] = r["n"]
        totals[r["day"]] = totals.get(r["day"], 0) + r["n"]
    prior, skipped, d, looked = [], [], day - timedelta(days=1), 0
    while len(prior) < _YIELD_BASELINE_DAYS and looked < 10:
        if d.weekday() < 5:
            looked += 1
            (prior if totals.get(d, 0) else skipped).append(d)
        d -= timedelta(days=1)
    out = {}
    for src, days in sorted(by.items()):
        n = days.get(day, 0)
        base = [days.get(p, 0) for p in prior]
        mean = round(sum(base) / len(base), 1) if base else 0
        ratio = round(n / mean, 3) if mean else None
        out[src] = {"n": n, "baseline_mean": mean, "baseline_days": [p.isoformat() for p in prior],
                    "baseline_skipped_days": [x.isoformat() for x in skipped],
                    "ratio": ratio,
                    "drop": bool(day.weekday() < 5 and mean >= _YIELD_MIN_BASELINE
                                 and n < _YIELD_DROP_RATIO * mean)}
    return out


@app.task(name="tasks.source_yield")
def source_yield(days_back: int = 4):
    """Log-only (audit 2026-11-07 17:17 #6): one activity row (stage
    source_yield) per finished ET day in the last `days_back` days not yet
    written, with new items per ingestion source (seen_items) against the
    prior weekdays, and the sources whose yield fell below half of it. A
    per-ticker fetch failure is a debug line, and ingestion_health keeps
    only the last poll, so a slow collapse was invisible. A day can have two
    rows (a spilled row replayed after a rewrite); readers take the latest
    computed_at per shadow_key. No alert."""
    from datetime import datetime, time as dtime, timedelta
    from zoneinfo import ZoneInfo
    import db
    et = ZoneInfo("America/New_York")
    today = datetime.now(et).date()
    done = db.get_activity_shadow_keys("source_yield")
    if done is None:
        log.warning("source yield: written days unreadable; skipping")
        return
    # Up to 10 weekdays (about 14 calendar days) before the oldest day
    # written, so a baseline day is never outside the read (professor 68b).
    oldest = today - timedelta(days=days_back + 16)
    counts = db.get_seen_item_counts(datetime.combine(oldest, dtime(0), et),
                                     datetime.combine(today, dtime(0), et))
    if counts is None:
        log.warning("source yield: counts unreadable; skipping")
        return
    # Per feed within a source (news: google_news / yfinance), so one feed's
    # outage shows while the other carries the source (11-09/11-10: yfinance
    # news down, google_news kept "news" level). Added keys only: feeds and
    # feed_drops; the existing keys are unchanged. An unread breakdown is
    # None and the row is still written. feeds.news.<feed>.baseline_days can
    # differ from sources.news.baseline_days: _yield_summary skips a weekday
    # with no items in any of the rows it is given, which here are the news
    # feeds only, while sources skips one with no items in any source. Not
    # read when every day is already written.
    todo = [today - timedelta(days=k) for k in range(days_back, 0, -1)
            if f"{db.TRADING_ENV}:{(today - timedelta(days=k)).isoformat()}" not in done]
    if not todo:
        return
    feed_counts = db.get_news_feed_counts(datetime.combine(oldest, dtime(0), et),
                                          datetime.combine(today, dtime(0), et))
    for day in todo:
        key = f"{db.TRADING_ENV}:{day.isoformat()}"
        summary = _yield_summary(day, counts)
        drops = sorted(s for s, r in summary.items() if r["drop"])
        feeds = feed_drops = None
        if feed_counts is not None:
            try:
                news_feeds = _yield_summary(day, feed_counts)
                feeds = {"news": news_feeds}
                feed_drops = sorted(f"news:{f}" for f, r in news_feeds.items() if r["drop"])
            except Exception as e:
                log.warning(f"source yield: feed breakdown for {day} failed ({e})")
        try:
            db.log_activity_direct(
                "source_yield", "", f"source yield {day}: {sum(r['n'] for r in summary.values())} items, "
                f"{len(drops)} source(s) below half their baseline", "neutral",
                {"day": day.isoformat(), "shadow_key": key, "sources": summary, "drops": drops,
                 "computed_at": datetime.now(ZoneInfo("UTC")).isoformat(), "env": db.TRADING_ENV,
                 "feeds": feeds, "feed_drops": feed_drops})
        except Exception as e:
            log.warning(f"source yield: write for {day} failed ({e})")
            continue
        if drops:
            log.warning(f"source yield {day}: below half the prior weekdays for {drops}")
        if feed_drops:
            log.warning(f"source yield {day}: feed(s) below half the prior weekdays: {feed_drops}")


def _feed_health_sessions(counts: list[dict], today) -> list:
    """NYSE sessions (weekdays, not market_calendar.NYSE_HOLIDAYS) up to and
    including today that had any item in any source, oldest first. A session
    with no items at all is the stack down, not a quiet feed, so it is left
    out (as source_yield does)."""
    from market_calendar import NYSE_HOLIDAYS
    totals: dict = {}
    for r in counts:
        totals[r["day"]] = totals.get(r["day"], 0) + int(r["n"])
    return sorted(d for d, n in totals.items()
                  if n > 0 and d <= today and d.weekday() < 5 and d not in NYSE_HOLIDAYS)


def _feed_health_summary(counts: list[dict], today, excluded=()) -> dict:
    """{source: {n, sessions_judged, zero_sessions, low_sessions,
    baseline_median, baseline_days, flag}} for the last session up to today.

    baseline_median is the median of the source's last
    FEED_HEALTH_BASELINE_SESSIONS non-zero sessions BEFORE the run being
    judged: zero_sessions trailing zeros, or low_sessions trailing sessions
    each under FEED_HEALTH_LOW_RATIO of the baseline from before them, so the
    outage is never part of its own baseline. flag "zero" (at least
    FEED_HEALTH_ZERO_SESSIONS zeros in a row), "low" (at least
    FEED_HEALTH_LOW_SESSIONS sessions under the ratio), or None; no flag
    without FEED_HEALTH_MIN_BASELINE_SESSIONS non-zero sessions before the
    run. Pure; the last session must be today, else {}."""
    import statistics
    import config
    sessions = _feed_health_sessions(counts, today)
    if not sessions or sessions[-1] != today:
        return {}
    by: dict = {}
    for r in counts:
        by.setdefault(r["source"], {})[r["day"]] = int(r["n"])
    keep = int(config.FEED_HEALTH_BASELINE_SESSIONS)
    need = int(config.FEED_HEALTH_MIN_BASELINE_SESSIONS)
    ratio = float(config.FEED_HEALTH_LOW_RATIO)
    out = {}
    for src, days in sorted(by.items()):
        if src in excluded:
            continue
        series = [days.get(d, 0) for d in sessions]

        def baseline(end):
            prior = [(d, n) for d, n in zip(sessions[:end], series[:end]) if n > 0][-keep:]
            if len(prior) < need:
                return None, [d.isoformat() for d, _ in prior]
            return float(statistics.median(n for _, n in prior)), [d.isoformat() for d, _ in prior]
        zeros = 0
        while zeros < len(series) and series[-1 - zeros] == 0:
            zeros += 1
        # The longest trailing run whose every session is under the ratio of
        # the baseline from before that run. Not a first-failure scan: a
        # shorter window's baseline still holds the run's own low sessions
        # (a slow collapse would read as 1). Every k includes the last
        # session, so a run found is always the trailing one.
        low, low_base = 0, (None, [])
        for k in range(1, len(series) + 1):
            b, bdays = baseline(len(series) - k)
            if b is not None and all(n < ratio * b for n in series[-k:]):
                low, low_base = k, (b, bdays)
        zero_base = baseline(len(series) - zeros) if zeros else (None, [])
        flag = None
        if zeros >= int(config.FEED_HEALTH_ZERO_SESSIONS) and zero_base[0] is not None:
            flag, (base, bdays) = "zero", zero_base
        elif low >= int(config.FEED_HEALTH_LOW_SESSIONS):
            flag, (base, bdays) = "low", low_base
        else:
            base, bdays = baseline(len(series) - 1)
        out[src] = {"n": series[-1], "sessions_judged": len(series), "zero_sessions": zeros,
                    "low_sessions": low, "baseline_median": base, "baseline_days": bdays,
                    "flag": flag}
    return out


@app.task(name="tasks.feed_health")
def feed_health():
    """The ingestion yield watch (config FEED_HEALTH_*; see
    _feed_health_summary): one feed_health activity row per run with every
    source's count, baseline and streaks, and one alert listing the flagged
    sources not yet alerted today (one alert per source per day; classified
    by alert_policy, critical like the ingestion health check). Reads
    seen_items only; nothing ingested changes. A no-session day (weekend,
    holiday, stack down all day) writes and sends nothing. Never raises."""
    try:
        import config
        if not getattr(config, "FEED_HEALTH_ENABLED", False):
            return
        from datetime import datetime, time as dtime, timedelta
        from zoneinfo import ZoneInfo
        import db
        et = ZoneInfo("America/New_York")
        now = datetime.now(et)
        today = now.date()
        counts = db.get_seen_item_counts(
            datetime.combine(today - timedelta(days=int(config.FEED_HEALTH_LOOKBACK_DAYS)), dtime(0), et),
            datetime.combine(today + timedelta(days=1), dtime(0), et))
        if counts is None:
            log.warning("feed health: seen-item counts unreadable; skipping")
            return
        excluded = set(getattr(config, "FEED_HEALTH_EXCLUDED_SOURCES", ()))
        if not getattr(config, "QUIVER_ENABLED", False):
            excluded.add("congressional")
        summary = _feed_health_summary(counts, today, excluded)
        if not summary:
            log.info(f"feed health: {today} is not a session with items; nothing judged")
            return
        flagged = sorted(s for s, r in summary.items() if r["flag"])
        due = []
        for src in flagged:
            key = f"feed_health_alerted_{src}"
            if db.get_state(key) != today.isoformat():
                due.append(src)
        if due:
            lines = []
            for src in due:
                r = summary[src]
                base = r["baseline_median"]
                if r["flag"] == "zero":
                    what = f"0 new items for {r['zero_sessions']} sessions in a row"
                else:
                    what = (f"under {float(config.FEED_HEALTH_LOW_RATIO):.0%} of its baseline for "
                            f"{r['low_sessions']} sessions (today {r['n']})")
                lines.append(f"• {src}: {what}; baseline {base:g} a session "
                             f"(median of its last {len(r['baseline_days'])} non-zero sessions)")
            try:
                import alerts
                alerts._send("⚠️ <b>Ingestion yield</b>\n" + "\n".join(lines)
                             + "\nPolls may still report success. Check the source.")
            except Exception as e:
                log.warning(f"feed health alert failed: {e}")
            for src in due:
                try:
                    db.set_state(f"feed_health_alerted_{src}", today.isoformat())
                except Exception as e:
                    log.warning(f"feed health: alerted-state write for {src} failed: {e}")
        if flagged:
            log.warning(f"feed health {today}: flagged {flagged} (alerted now: {due})")
        db.log_activity_direct(
            "feed_health", "", f"feed health {today}: {len(summary)} source(s), "
            f"{len(flagged)} flagged", "negative" if flagged else "neutral",
            {"day": today.isoformat(), "env": db.TRADING_ENV, "computed_at": now.isoformat(),
             "flagged": flagged, "alerted": due, "excluded": sorted(excluded),
             "sources": summary,
             "params": {"baseline_sessions": config.FEED_HEALTH_BASELINE_SESSIONS,
                        "min_baseline_sessions": config.FEED_HEALTH_MIN_BASELINE_SESSIONS,
                        "zero_sessions": config.FEED_HEALTH_ZERO_SESSIONS,
                        "low_ratio": config.FEED_HEALTH_LOW_RATIO,
                        "low_sessions": config.FEED_HEALTH_LOW_SESSIONS}})
    except Exception as e:
        log.warning(f"feed health failed: {type(e).__name__}: {e}")


_FUNNEL_SWING_MIN_N = 50   # screens in the day, and in the prior 7 days
# shadow_keys this process spilled: the spill replays them later, so the next
# run must not write the day again (SEF 154g). Lost on a restart; readers
# dedupe on shadow_key.
_FUNNEL_SPILLED: set = set()


def _funnel_summary(rows: list[dict]) -> dict:
    """Pass counts by tier from get_screen_funnel rows:
    {tier: {"in", "out", "rate", "fallback", "override"}}; a missing tier is
    "unknown". in/out/rate count the 7B's own verdicts only: keyword-fallback
    screens go to "fallback" (any outcome) and held-override passes to
    "override" (professor m622). The raw rows keep every group."""
    out: dict = {}
    for r in rows:
        t = out.setdefault(r.get("tier") or "unknown",
                           {"in": 0, "out": 0, "rate": None, "fallback": 0, "override": 0})
        n = int(r.get("n") or 0)
        if r.get("model") == "keyword_fallback":
            t["fallback"] += n
        elif r.get("override") and r.get("signal") == "SCREENED_IN":
            t["override"] += n
        else:
            t["in" if r.get("signal") == "SCREENED_IN" else "out"] += n
    for t in out.values():
        n = t["in"] + t["out"]
        t["rate"] = round(t["in"] / n, 4) if n else None
    return out


def _funnel_swings(day: dict, prior: dict) -> list[dict]:
    """Tiers whose pass rate today moved by more than half the prior 7 days'
    rate and by at least 2 points, each side with at least
    _FUNNEL_SWING_MIN_N screens. Log-only flag; no alert."""
    swings = []
    for tier, d in day.items():
        p = prior.get(tier)
        if not p or d["rate"] is None or p["rate"] is None:
            continue
        if d["in"] + d["out"] < _FUNNEL_SWING_MIN_N or p["in"] + p["out"] < _FUNNEL_SWING_MIN_N:
            continue
        diff = d["rate"] - p["rate"]
        if abs(diff) >= 0.02 and abs(diff) > 0.5 * p["rate"]:
            swings.append({"tier": tier, "rate": d["rate"], "prior_rate": p["rate"]})
    return swings


@app.task(name="tasks.screen_funnel")
def screen_funnel(days_back: int = 4):
    """Log-only (audit 2026-11-07 15:07 #1): one activity row (stage
    screen_funnel) per finished ET day in the last `days_back` days not yet
    written, with the day's SCREENED_IN/OUT counts by source, tier, held,
    model and prompt version, a by-tier summary against the prior 7 days,
    and the tiers whose pass rate swung. Signal rows before 11-05 have no
    SCREENED_IN, and before run47 no tier or held, so early days count them
    as unknown. A day can have two rows (a spilled row replayed after a
    restart rewrote it); readers take the latest computed_at per shadow_key
    (professor m621). No alert."""
    from datetime import datetime, time as dtime, timedelta
    from zoneinfo import ZoneInfo
    import db
    et = ZoneInfo("America/New_York")
    today = datetime.now(et).date()
    done = db.get_activity_shadow_keys("screen_funnel")
    if done is None:
        log.warning("screen funnel: written days unreadable; skipping")
        return
    for k in range(days_back, 0, -1):
        day = today - timedelta(days=k)
        key = f"{db.TRADING_ENV}:{day.isoformat()}"
        if key in done or key in _FUNNEL_SPILLED:
            continue
        start = datetime.combine(day, dtime(0), et)
        end = datetime.combine(day + timedelta(days=1), dtime(0), et)
        rows = db.get_screen_funnel(start, end)
        prior_rows = db.get_screen_funnel(start - timedelta(days=7), start)
        if rows is None or prior_rows is None:
            log.warning(f"screen funnel: counts for {day} unreadable")
            continue
        summary, prior = _funnel_summary(rows), _funnel_summary(prior_rows)
        swings = _funnel_swings(summary, prior)
        n_in = sum(t["in"] for t in summary.values())
        n_all = n_in + sum(t["out"] for t in summary.values())
        try:
            if not db.log_activity_direct(
                    "screen_funnel", "", f"screen funnel {day}: {n_in}/{n_all} passed", "neutral",
                    {"day": day.isoformat(), "shadow_key": key, "rows": rows, "by_tier": summary,
                     "prior7_by_tier": prior, "swings": swings, "env": db.TRADING_ENV,
                     "computed_at": datetime.now(ZoneInfo("UTC")).isoformat()}):
                _FUNNEL_SPILLED.add(key)
        except Exception as e:
            log.warning(f"screen funnel: write for {day} failed ({e})")
            continue
        if swings:
            log.warning(f"screen funnel {day}: pass rate swing {swings}")


# Drop watch (tasks.dip_watch). Shadow rows are written for any name at or
# below either floor, wider than the review thresholds, so a threshold can
# later be chosen from them.
_DIP_SHADOW_FLOOR_PCT = 3.0
_DIP_SHADOW_FLOOR_ATR = 1.5
_DIP_REVIEW_KEY = "helios:dip_review:{day}:{ticker}"
_DIP_SHADOW_KEY = "helios:dip_shadow:{day}:{ticker}"
_DIP_SHADOW_DEEPER_PP = 2.0


def _atr14(bars: list[dict]) -> float | None:
    """Simple 14-session average true range from daily bars, oldest first."""
    if len(bars) < 15:
        return None
    trs = []
    for prev, b in zip(bars[-15:], bars[-14:]):
        trs.append(max(b["high"] - b["low"], abs(b["high"] - prev["close"]), abs(b["low"] - prev["close"])))
    return sum(trs) / len(trs) if trs else None


def _dip_metrics(last: float, prev_close: float, history: list[dict]) -> dict:
    """Today's move, its size in ATRs, and the distance from the 20-session
    high (cached completed sessions plus today's price)."""
    move = (last / prev_close - 1) * 100 if prev_close else None
    atr = _atr14(history)
    atr_pct = atr / prev_close * 100 if atr and prev_close else None
    hi20 = max([b["high"] for b in history[-20:] if b.get("high")] + [last]) if history else None
    return {"move_pct": round(move, 2) if move is not None else None,
            "atr_pct": round(atr_pct, 2) if atr_pct else None,
            "atr_mult": round(move / atr_pct, 2) if move is not None and atr_pct else None,
            "from_20d_high_pct": round((last / hi20 - 1) * 100, 2) if hi20 else None}


def _today_prices(tickers: list[str], today: str) -> dict[str, dict]:
    """{ticker: {"last", "prev_close"}} from one batched yfinance daily read
    (threads off: threaded yfinance reads crashed in pyarrow, roadmap 04d).
    A ticker whose latest bar isn't dated today is left out."""
    import yfinance as yf
    df = yf.download(tickers, period="5d", interval="1d", group_by="ticker",
                     threads=False, progress=False, auto_adjust=False)
    out = {}
    import pandas as pd
    multi = isinstance(df.columns, pd.MultiIndex)   # yfinance 1.5 keeps it for one ticker too
    for t in tickers:
        try:
            closes = (df[t] if multi else df)["Close"].dropna()
            if len(closes) < 2 or str(closes.index[-1])[:10] != today:
                continue
            out[t] = {"last": float(closes.iloc[-1]), "prev_close": float(closes.iloc[-2])}
        except Exception:
            continue
    return out


def _dip_event(ticker: str, m: dict, held: bool) -> dict:
    """The review event for a drop: no headline, so the text says so and
    points the model at the price sections it actually has."""
    import config
    atr = f" ({abs(m['atr_mult']):.1f}x its ATR)" if m.get("atr_mult") is not None else ""
    hi = (f", {abs(m['from_20d_high_pct']):.1f}% below its 20-day high"
          if m.get("from_20d_high_pct") is not None else "")
    return {
        "ticker": ticker, "source": "dip_watch", "type": "price drop",
        "title": f"{ticker} down {abs(m['move_pct']):.1f}% today{atr}{hi}, no headline trigger",
        "text": (f"Price-only trigger from the drop watch: no news item started this review. "
                 f"{'You hold this position. ' if held else 'You do not hold this stock. '}"
                 + ("Use the PRICE HISTORY and PRICE STRUCTURE sections"
                    if config.BRIEF_PRICE_HISTORY else "Use the PRICE STRUCTURE section")
                 + (f" (the market moved {m['spy_move_pct']:+.1f}% today)" if m.get("spy_move_pct") is not None else "")
                 + " to judge whether this is a "
                 "pullback inside an intact trend and thesis (a chance to buy at a better price) "
                 "or a breakdown (the trend or the thesis is breaking). Decide with the same rules "
                 "as any other verdict."),
    }


@app.task(name="tasks.dip_watch")
def dip_watch(today: str | None = None):
    """Held and watchlist names that fell hard today with no headline (Luke,
    2026-11-08: "if the stock tanks it can see that and decide if it wants
    to buy at a discount"). A name qualifies when today's move is at or
    below -DIP_REVIEW_MIN_DROP_PCT or -DIP_REVIEW_MIN_ATR x ATR(14). With
    DIP_REVIEW_ENABLED off (the default) it writes DIP_WATCH_SHADOW rows
    only; on, it also queues one analyst review per ticker per day through
    the normal event path, so every existing gate applies. Never raises."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        import config
        import db
        from market_calendar import NYSE_HOLIDAYS
        et = ZoneInfo("America/New_York")
        now = datetime.now(et)
        today = today or now.date().isoformat()
        if now.date().weekday() >= 5 or now.date() in NYSE_HOLIDAYS:
            return
        # "Held" for the event text and queue is the broker's view: a sold
        # name with a lingering stop row (m542) must not be told "You hold
        # this position". Stop rows only widen the watched universe, and
        # stand in for held when the broker can't be read.
        # The broker's view comes from the 5-minute portfolio snapshot, not a
        # broker read: this task runs on the ingestion worker, whose forks have
        # no IB_CLIENT_ID and could take main's clientId (audit 2026-11-08
        # 23:22, day-one risk 2).
        broker, stops = None, set()
        try:
            snap = _snapshot_positions_or_none(30)
            if snap is not None:
                broker = {t.upper() for t, p in snap.items()
                          if float((p or {}).get("qty") or 0) > 0}
        except Exception as e:
            log.warning(f"dip watch: portfolio snapshot unreadable ({e})")
        try:
            stops = {r["ticker"] for r in db.get_all_position_stops(strict=True)}
        except Exception as e:
            log.warning(f"dip watch: position stops unreadable ({e})")
        held = broker if broker is not None else stops
        try:
            from knowledge_loader import load_watchlist
            watch = set(load_watchlist() or {})
        except Exception as e:
            log.warning(f"dip watch: watchlist unreadable ({e})")
            watch = set()
        universe = sorted(held | stops | watch)
        if not universe:
            return
        try:
            prices = _today_prices(universe + ["SPY"], today)
        except Exception as e:
            log.warning(f"dip watch: price read failed ({type(e).__name__}: {e})")
            return
        spy = prices.pop("SPY", None)
        spy_move = (round((spy["last"] / spy["prev_close"] - 1) * 100, 2)
                    if spy and spy.get("prev_close") else None)
        try:
            import redis
            rcli = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                                        socket_timeout=2, socket_connect_timeout=2)
        except Exception:
            rcli = None
        reviewed = []
        for t, q in prices.items():
            try:
                m = _dip_metrics(q["last"], q["prev_close"], db.get_price_history(t, days=40))
            except Exception as e:
                log.debug(f"[{t}] dip watch: metrics failed ({e})")
                continue
            m["spy_move_pct"] = spy_move
            m["rel_move_pct"] = round(m["move_pct"] - spy_move, 2) if (
                m["move_pct"] is not None and spy_move is not None) else None
            mv, am = m["move_pct"], m["atr_mult"]
            if mv is None or not (mv <= -_DIP_SHADOW_FLOOR_PCT or (am is not None and am <= -_DIP_SHADOW_FLOOR_ATR)):
                continue
            # One shadow row per ticker-session at the first crossing, and
            # again only if the drop deepened by _DIP_SHADOW_DEEPER_PP (audit
            # 2026-11-08 21:30 #3h). No Redis: write the row anyway.
            row_due, first = True, True
            try:
                key = _DIP_SHADOW_KEY.format(day=today, ticker=t)
                prev = rcli.get(key) if rcli is not None else None
                if prev is not None:
                    first = False
                    row_due = mv <= float(prev) - _DIP_SHADOW_DEEPER_PP
                if row_due and rcli is not None:
                    rcli.set(key, str(mv), ex=86400)
            except Exception:
                pass
            would = mv <= -config.DIP_REVIEW_MIN_DROP_PCT or (am is not None and am <= -config.DIP_REVIEW_MIN_ATR)
            queued = False
            if not row_due and not (would and config.DIP_REVIEW_ENABLED):
                continue
            if would and config.DIP_REVIEW_ENABLED:
                try:
                    if rcli is None:
                        raise RuntimeError("Redis unavailable")
                    if rcli.set(_DIP_REVIEW_KEY.format(day=today, ticker=t), "1", nx=True, ex=86400):
                        deep_analyze_event.apply_async(
                            args=[_dip_event(t, m, t in held), None],
                            queue=LLM_QUEUE_HELD if t in held else LLM_QUEUE_BULK,
                            expires=LLM_EVENT_EXPIRES_SECONDS)
                        queued = True
                        reviewed.append(t)
                except Exception as e:
                    # No Redis, no review: an unbounded repeat is worse than a missed one.
                    log.warning(f"[{t}] dip watch: review not queued ({type(e).__name__}: {e})")
            if not row_due:
                continue
            news_24h = None
            try:
                from datetime import timedelta, timezone as _tz
                cutoff = datetime.now(_tz.utc) - timedelta(hours=24)
                news_24h = sum(1 for n in db.get_recent_news_for_ticker(t, limit=15)
                               if n.get("published_at") and n["published_at"] >= cutoff)
            except Exception:
                pass
            try:
                db.log_signal(t, "DIP_WATCH_SHADOW", 0.0,
                              f"down {abs(mv):.1f}% today"
                              + (f" ({abs(am):.1f}x ATR)" if am is not None else "")
                              + ("; review queued" if queued else "; would review" if would else ""),
                              provenance={**m, "session": today, "held": t in held,
                                          "first_crossing": first, "news_items_24h": news_24h,
                                          "would_review": would, "review_queued": queued,
                                          "review_enabled": bool(config.DIP_REVIEW_ENABLED),
                                          "thresholds": {"min_drop_pct": config.DIP_REVIEW_MIN_DROP_PCT,
                                                         "min_atr": config.DIP_REVIEW_MIN_ATR},
                                          "price_source": "yfinance_daily_batch",
                                          "checked_at": now.isoformat(timespec="seconds")})
            except Exception as e:
                log.warning(f"[{t}] dip watch: signal log failed ({e})")
        log.info(f"dip watch: {len(prices)}/{len(universe)} priced"
                 + (f"; reviews queued: {', '.join(reviewed)}" if reviewed else ""))
    except Exception as e:
        log.warning(f"dip watch did not run: {e}")


@app.task(name="tasks.held_move_shadow")
def held_move_shadow(today: str | None = None):
    """Log-only (audit 2026-11-05-0525 #4): a held name that moved 5% or
    more close to close today. risk_rules.md asks for a review after such a
    move; nothing triggers one. Writes a HELD_MOVE_SHADOW signal row per
    name, no alert and no review. Whether it should trigger a review is
    Luke's (G57)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import db
    import market_data
    today = today or datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    # Held = broker positions plus position_stops rows: either alone misses a
    # case (a holding with no stop row; a stale row for a sold name; m542).
    broker, stops = set(), set()
    read = {"broker": True, "stops": True}   # on every row, so a one-sided held_source is explained
    try:
        broker = {p.symbol for p in _get_client().get_all_positions() if float(p.qty or 0)}
    except Exception as e:
        read["broker"] = False
        log.warning(f"held move shadow: broker positions unreadable ({e})")
    try:
        stops = {r["ticker"] for r in db.get_all_position_stops(strict=True)}
    except Exception as e:
        read["stops"] = False
        log.warning(f"held move shadow: position stops unreadable ({e})")
    no_reading = []
    runs = {}   # every held name, under the threshold too (record only, 05:23 #5)
    for ticker in sorted(broker | stops):
        bars = []
        try:
            bars = market_data.get_bars(ticker, days=21)
            move = _session_move_pct(bars, today)
        except Exception as e:
            log.debug(f"[{ticker}] held move shadow: bars read raised {type(e).__name__}")
            move = None
        cum5, cum10 = _cum_move_pct(bars, today, 5), _cum_move_pct(bars, today, 10)
        runs[ticker] = {"move_pct": move, "cum_move_5s_pct": cum5, "cum_move_10s_pct": cum10}
        if move is None:   # get_historical_bars returns [] on error (m543)
            no_reading.append(ticker)
            continue
        if abs(move) < HELD_MOVE_SHADOW_PCT:
            continue
        source = "both" if ticker in broker and ticker in stops else "broker" if ticker in broker else "stops"
        try:
            db.log_signal(ticker, "HELD_MOVE_SHADOW", 0.0,
                          f"held, moved {move:+.1f}% today; risk_rules.md asks for a review (not triggered)",
                          provenance={"move_pct": move, "session": today, "held_source": source,
                                      "cum_move_5s_pct": cum5, "cum_move_10s_pct": cum10,
                                      "sources_read": dict(read),
                                      "threshold_pct": HELD_MOVE_SHADOW_PCT,
                                      "rule": "risk_rules.md: review after 5%+ single-session move"})
        except Exception as e:
            log.warning(f"[{ticker}] held move shadow: signal log failed ({e})")
    # Multi-session runs on every held name, whatever today's move (record
    # only; activity_feed, not signals). No threshold is applied.
    if runs:
        try:
            db.log_activity("held_run_record", "", "; ".join(
                f"{t} {v['move_pct']}% / 5s {v['cum_move_5s_pct']}% / 10s {v['cum_move_10s_pct']}%"
                for t, v in runs.items())[:500], "neutral",
                extra={"session": today, "names": runs, "sources_read": dict(read),
                       "env": getattr(db, "TRADING_ENV", None)})
        except Exception as e:
            log.warning(f"held move shadow: run record failed ({type(e).__name__})")
    log.info(f"held move shadow: {len(broker | stops)} held names checked, "
             f"{len(no_reading)} with no reading for {today}"
             + (f": {', '.join(no_reading)}" if no_reading else ""))


@app.task(name="tasks.assess_gics_sector_map", bind=True, max_retries=2)
def assess_gics_sector_map(self):
    """Daily full-market GICS sector regime sweep at 9:45 AM ET — see
    agents.market_regime.assess_market_sector_map's docstring."""
    try:
        from agents.market_regime import assess_market_sector_map
        results = assess_market_sector_map()
        summary = ", ".join(f"{etf}={p['score']}" for etf, p in results.items())
        log.info(f"GICS sector map assessed: {summary}")
    except Exception as e:
        log.error(f"assess_gics_sector_map failed: {e}")
        raise self.retry(exc=e, countdown=300)


@app.task(name="tasks.run_candidate_scan", bind=True, max_retries=1)
def run_candidate_scan(self):
    """Weekly new-ticker/watchlist-candidate discovery sweep — see
    agents.candidate_scanner's docstring. Output is a shortlist for human
    review only; nothing here touches the actual watchlist or places any
    order."""
    try:
        from agents.candidate_scanner import run_candidate_scan as scan
        result = scan()
        log.info(result["scan_notes"])
        _heartbeat_ok("candidate_scan", len(result["candidates"]))

        top = result["candidates"][:5]
        if top:
            import alerts
            lines = [f"Watchlist candidate scan: {result['scan_notes']}",
                     f"Price bars: median {result.get('median_bar_age')} weekdays old, "
                     f"{(result.get('stale_ticker_share') or 0):.0%} of tickers stale "
                     f"(newest {result.get('newest_bar') or 'unknown'})"
                     + (" — STALE, movement scores are old" if result.get("stale_bars") else ""), ""]
            for c in top:
                lines.append(
                    f"• {c['ticker']} ({c['company']}) — composite {c['composite_score']}, "
                    f"{c['gics_sector']}"
                )
            alerts._send("\n".join(lines))
    except Exception as e:
        log.error(f"run_candidate_scan failed: {e}")
        _heartbeat_fail("candidate_scan", str(e))
        raise self.retry(exc=e, countdown=600)


@app.task(name="tasks.run_daily_scan", bind=True, max_retries=2)
def run_daily_scan(self):
    """Daily scanner run at 9:35 AM ET — surfaces candidates for analyst."""
    try:
        from agents.market_regime import get_cached_regime
        from agents.scanner import run_scan

        regime    = get_cached_regime()
        scan_result = run_scan(regime)
        candidates  = scan_result.get("candidates", [])
        high_medium = [c for c in candidates if c["priority"] in ("HIGH", "MEDIUM")]
        max_per_run = 5

        log.info(f"Daily scan: {len(high_medium)} candidates to analyze")
        try:
            log.info(_scan_summary(regime, candidates, scan_result.get("disqualified") or []))
        except Exception as e:
            log.debug(f"scan summary failed: {e}")
        if high_medium:
            analyze_candidates.apply_async(
                args=[high_medium], kwargs={"max_per_run": max_per_run},
                queue=LLM_QUEUE_BULK, expires=LLM_EVENT_EXPIRES_SECONDS,
            )
        try:
            # Record only, after the enqueue: one row per pass, counts by
            # watchlist tier (agents/scan_funnel.py). Never raises.
            from agents.scan_funnel import record as _record_scan_funnel
            _record_scan_funnel(scan_result, high_medium, regime, max_per_run,
                                enqueued=bool(high_medium), task_id=self.request.id,
                                attempt=self.request.retries)
        except Exception as e:
            log.warning(f"scan tier funnel row failed: {e}")
    except Exception as e:
        log.error(f"run_daily_scan failed: {e}")
        raise self.retry(exc=e, countdown=300)


_US_EXCHANGES = {"NYQ", "NMS", "NGM", "NCM", "NYS", "ASE", "NAS", "NYSE", "NASDAQ"}


def _find_us_listing(company: str) -> dict | None:
    """A US-listed common stock whose name starts with `company`, or None.
    The yfinance search also returns ETFs, tokenized stocks and funds named
    after the company (checked for Anthropic on 2026-10-28), so only
    quoteType EQUITY on a major US exchange counts."""
    import yfinance as yf
    for q in yf.Search(company, max_results=10).quotes:
        name = (q.get("longname") or q.get("shortname") or "").strip()
        if (q.get("quoteType") == "EQUITY" and q.get("exchange") in _US_EXCHANGES
                and name.lower().startswith(company.lower())):
            return {"symbol": q.get("symbol"), "exchange": q.get("exchange"), "name": name}
    return None


@app.task(name="tasks.check_ipo_watch", bind=True, max_retries=1)
def check_ipo_watch(self):
    """Daily: has any IPO-watch company (knowledge/watchlist.md) listed? One
    Telegram alert per company when it has; the lead then activates it on
    the watchlist and logs that (Luke, 2026-10-28: Anthropic)."""
    import db
    from knowledge_loader import load_ipo_watch
    for entry in load_ipo_watch():
        company = entry["company"]
        key = f"ipo_watch_listed_{company.lower()}"
        if db.get_state(key):
            continue
        try:
            listing = _find_us_listing(company)
        except Exception as e:
            log.warning(f"check_ipo_watch: search for {company} failed: {e}")
            continue
        if not listing:
            log.info(f"check_ipo_watch: {company} not listed yet")
            continue
        db.set_state(key, listing["symbol"])
        log.warning(f"check_ipo_watch: {company} appears listed as {listing['symbol']} "
                    f"({listing['exchange']}, {listing['name']})")
        import alerts
        alerts._send(f"📈 <b>IPO watch</b>: {company} appears listed as "
                     f"<b>{listing['symbol']}</b> ({listing['exchange']}). Not tradeable "
                     f"until it is activated on the watchlist.")


def _scan_summary(regime: dict, candidates: list[dict], disqualified: list[dict] | None = None) -> str:
    """One line per daily scan: regime, threshold, counts by priority, top
    scores, and regime inputs that were unavailable. On 10-15 the regime moved
    55 -> 53, the MEDIUM threshold went 50 -> 65 and candidates fell from 20-33
    a day to 1-2 without anything saying why (audit 2026-10-28 05:00, #4)."""
    from collections import Counter
    from agents.scanner import _regime_threshold
    name = regime.get("regime", "Neutral")
    counts = Counter(c.get("priority") for c in candidates)
    top = sorted((c.get("composite_score") or 0 for c in candidates), reverse=True)[:3]
    missing = regime.get("missing_inputs") or (regime.get("signals") or {}).get("missing_inputs") or []
    return (f"Scan summary: regime {name} score {regime.get('score')} -> threshold "
            f"{_regime_threshold(name)}; HIGH {counts.get('HIGH', 0)} MEDIUM {counts.get('MEDIUM', 0)} "
            # PASS names go to the scan's disqualified list, never to
            # candidates; that list also holds skips (no price data, earnings
            # blackout), counted apart (audit 11-07 01:08 #3, professor 63i).
            f"LOW {counts.get('LOW', 0)} PASS "
            + (f"{sum(1 for d in disqualified if d.get('priority') == 'PASS')} skipped "
               f"{sum(1 for d in disqualified if d.get('priority') != 'PASS')}"
               if disqualified is not None else f"{counts.get('PASS', 0)}")
            + f"; top scores {top}"
            + (f"; regime inputs unavailable: {', '.join(missing)}" if missing else "")
            # Which row and which bars (A0853-1, A1053-2).
            + f"; regime source {regime.get('regime_source') or 'fresh'} @ {regime.get('timestamp')}"
            + f", last bar {(regime.get('signals') or {}).get('last_bar_date')}")


def _log_exit_routes() -> None:
    """One activity row per review run: for each held position, which
    automatic exit routes its bucket has (exempt_by_bucket, audit
    A1031-1453 N3), and how many have none beyond the stop and a model
    TRIM/EXIT. Log-only; never raises."""
    try:
        import db
        from risk_manager import exit_routes_for_bucket
        held = {}
        for rec in db.get_all_position_stops():
            routes = exit_routes_for_bucket(rec.get("thesis_bucket"))
            held[rec["ticker"]] = {"bucket": rec.get("thesis_bucket"),
                                   "exempt": sorted(k for k, on in routes.items() if not on)}
        no_route = sorted(t for t, h in held.items()
                          if not {"profit_target", "stale_flag", "swap_eligible"} - set(h["exempt"]))
        db.log_activity("exit_routes", "",
                        f"{len(no_route)} of {len(held)} held have no target, stale or swap route",
                        "neutral", {"held": held, "no_auto_exit_route": no_route})
    except Exception as e:
        log.warning(f"exit_routes log failed: {e}")


def _queue_review_catch_up(catch_up_of: str | None, attempt: int, now=None) -> bool:
    """After a held review skipped for an unreadable positions read: queue
    tasks.review_positions again in HELD_REVIEW_CATCH_UP_MINUTES when that
    lands in today's regular session at or before HELD_REVIEW_CATCH_UP_LAST_ET
    (limitations audit 2026-12-06 07:23 #1a). catch_up_of is the skipped
    slot's start (UTC ISO), carried through the chain. A live late review the
    same session, not a backfill: nothing runs after that cut-off or on
    another day. True when queued. Never raises."""
    try:
        import config
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo
        from market_calendar import is_regular_session
        if not getattr(config, "HELD_REVIEW_CATCH_UP_ENABLED", False):
            return False
        now = now or datetime.now(timezone.utc)
        mins = float(config.HELD_REVIEW_CATCH_UP_MINUTES)
        eta_et = (now + timedelta(minutes=mins)).astimezone(ZoneInfo("America/New_York"))
        hh, mm = (int(x) for x in str(config.HELD_REVIEW_CATCH_UP_LAST_ET).split(":"))
        now_et = now.astimezone(ZoneInfo("America/New_York"))
        if (eta_et.date() != now_et.date() or (eta_et.hour, eta_et.minute) > (hh, mm)
                or is_regular_session(eta_et) is not True):
            log.warning("review_positions: positions unavailable; no catch-up left today, "
                        "next review at the next scheduled slot")
            return False
        # The beat entry's queue (the held LLM lane, serialised with the other
        # held reviews), and an expiry so a backlog can't run it later.
        review_positions.apply_async(
            kwargs={"catch_up_of": catch_up_of or now.isoformat(), "attempt": attempt + 1},
            countdown=int(mins * 60), queue=LLM_QUEUE_HELD, expires=int(mins * 60) + 1800)
        log.warning(f"review_positions: positions unavailable; catch-up {attempt + 1} "
                    f"queued for {eta_et:%H:%M} ET")
        return True
    except Exception as e:
        log.warning(f"review_positions: catch-up not queued: {e}")
        return False


def _review_catch_up_expired(now=None) -> bool:
    """True when a catch-up run of tasks.review_positions starts outside
    today's regular session or after HELD_REVIEW_CATCH_UP_LAST_ET (a late
    pickup), so it does nothing. Errors count as expired. Never raises."""
    try:
        import config
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        from market_calendar import is_regular_session
        now_et = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
        hh, mm = (int(x) for x in str(config.HELD_REVIEW_CATCH_UP_LAST_ET).split(":"))
        return (now_et.hour, now_et.minute) > (hh, mm) or is_regular_session(now_et) is not True
    except Exception:
        return True


def _log_review_catch_up_ran(catch_up_of: str | None, attempt: int) -> None:
    """Record only: one activity row (stage review_catch_up) when a catch-up
    run of tasks.review_positions got a positions read, with the skipped
    slot's start and the delay in minutes. Never raises."""
    try:
        import db
        from datetime import datetime, timezone
        delay = None
        try:
            delay = round((datetime.now(timezone.utc)
                           - datetime.fromisoformat(str(catch_up_of))).total_seconds() / 60, 1)
        except Exception:
            pass
        db.log_activity_queued("review_catch_up", "PORTFOLIO",
                               f"held review ran as catch-up {attempt}"
                               + (f", {delay:g} min after the skipped slot" if delay is not None
                                  else ""),
                               "neutral", {"catch_up_of": catch_up_of, "attempt": attempt,
                                           "delay_min": delay})
    except Exception as e:
        log.warning(f"review catch-up record failed: {e}")


_RERUN_RECONCILE_LAST_ET = (9, 25)


def _startup_reconcile_rerun_due(now=None) -> str | None:
    """The skipped startup reconcile's stamp (startup_reconcile_skipped_at,
    UTC ISO) when tasks.rerun_startup_reconcile should run it now: it is
    set, not yet re-run (startup_reconcile_rerun_at older than it), dated
    today in ET, and now is before _RERUN_RECONCILE_LAST_ET. Pre-open
    nothing of Helios' is working at the broker (off-hours entries are
    deferred, sales skipped), as at boot; at or after 09:25 a stale market
    BUY may already be live and fills race the cancel, so it is left to the
    next restart, with one alert. Never raises; None when not due."""
    try:
        import db
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        skipped = db.get_state("startup_reconcile_skipped_at")
        if not skipped:
            return None
        done = db.get_state("startup_reconcile_rerun_at")
        if done and str(done) >= str(skipped):
            return None
        now = now or datetime.now(timezone.utc)
        now_et = now.astimezone(et)
        sk_et = datetime.fromisoformat(str(skipped)).astimezone(et)
        if sk_et.date() != now_et.date():
            return None
        if (now_et.hour, now_et.minute) >= _RERUN_RECONCILE_LAST_ET:
            db.set_state("startup_reconcile_rerun_at", now.isoformat())
            try:
                import alerts
                alerts._send("⚠️ <b>Startup reconciliation still not run</b>\n"
                             "The broker was not back before 09:25, so stale market BUYs and "
                             "unstopped positions were not checked today. Restart helios-local "
                             "after the close (or before tomorrow's open) to run it.")
            except Exception:
                pass
            return None
        return str(skipped)
    except Exception as e:
        log.warning(f"startup reconcile re-run check failed: {e}")
        return None


@app.task(name="tasks.rerun_startup_reconcile", ignore_result=True)
def rerun_startup_reconcile():
    """Runs main._startup_reconcile once when the startup pass was skipped
    for a closed broker port and the port is open again before 09:25 ET
    (_startup_reconcile_rerun_due). Claims the run first (state
    startup_reconcile_rerun_at), so overlapping beats run it once. If the
    port is closed the run is not claimed and the next beat tries again."""
    import db
    from datetime import datetime, timezone
    skipped = _startup_reconcile_rerun_due()
    if not skipped:
        return
    import main
    if not main._broker_port_open():
        return
    # The API must answer, not only the port: just after a 2FA login the
    # gateway can accept TCP before its session reads work (audit
    # 2026-12-06 09:23). Left unclaimed for the next beat otherwise.
    # The reconcile adopts from the ib.portfolio() cache, which can read
    # empty or short after a reconnect (ibkr.get_fresh_stock_positions): wait
    # until the cache holds every symbol a fresh reqPositions read returns
    # (audit 2026-12-06 11:23 nit).
    try:
        import ibkr
        fresh = ibkr.get_fresh_stock_positions(timeout=5)
        cached = {p.symbol for p in ibkr.get_client().get_all_positions()}
        ibkr.get_open_orders()
    except Exception as e:
        log.warning(f"Startup reconciliation re-run: broker port open but reads failed "
                    f"({type(e).__name__}); next beat retries")
        return
    missing = sorted(set(fresh) - cached)
    if missing:
        log.warning(f"Startup reconciliation re-run: portfolio cache not yet synced with the "
                    f"broker's positions (missing {', '.join(missing)}); next beat retries")
        return
    # Atomic claim, so two overlapping beats can't both run it.
    try:
        import stop_lock
        if not stop_lock._redis().set(f"helios:rerun_startup_reconcile:{skipped}", "1",
                                      nx=True, ex=6 * 3600):
            return
    except Exception as e:
        log.warning(f"Startup reconciliation re-run: claim unavailable ({e}); not run")
        return
    db.set_state("startup_reconcile_rerun_at", datetime.now(timezone.utc).isoformat())
    log.warning(f"Startup reconciliation skipped at {skipped}; broker back, running it now")
    try:
        main._startup_reconcile()
        import alerts
        alerts._send("🔧 <b>Startup reconciliation run</b>\nThe broker is back before the open; "
                     "the stale-BUY check and unstopped-position adoption that were skipped at "
                     "startup have run now.")
    except Exception as e:
        log.error(f"Startup reconciliation re-run failed: {e}")


@app.task(name="tasks.review_positions", bind=True, max_retries=2)
def review_positions(self, catch_up_of: str | None = None, attempt: int = 0):
    """Scheduled reassessment of already-held positions for TRIM/EXIT/HOLD
    — see agents/crew.py's review_all_held_positions docstring for why this
    exists (nothing else ever asked this question on a schedule).

    2026-08-29 (user request): first asks risk_manager.flag_stale_positions()
    which Accelerator/Moonshot holdings have gone nowhere for longer than
    their regime-appropriate window, and passes those as priority_tickers
    so a stale position gets a fresh LLM look THIS run instead of possibly
    waiting weeks behind other holdings in the normal rotation. Flagging
    failure doesn't block the review itself running -- falls through to
    the unprioritized rotation, same as if nothing were stale."""
    if catch_up_of and _review_catch_up_expired():
        log.warning(f"review_positions: catch-up {attempt} picked up too late; not run")
        return
    try:
        from agents.crew import review_all_held_positions
        stale_tickers: list[str] = []
        try:
            from risk_manager import RiskManager
            rm = RiskManager(_get_client())
            stale_tickers = [f["ticker"] for f in rm.flag_stale_positions()]
        except Exception as e:
            log.warning(f"review_positions: stale-position flagging failed, "
                        f"proceeding without priority: {e}")
        _log_exit_routes()
        report: dict = {}
        review_all_held_positions(max_per_run=10, priority_tickers=stale_tickers, report=report)
        if report.get("skipped") == "positions_unavailable":
            _queue_review_catch_up(catch_up_of, attempt)
        elif catch_up_of:
            _log_review_catch_up_ran(catch_up_of, attempt)
    except Exception as e:
        log.error(f"review_positions failed: {e}")
        if self.request.retries >= self.max_retries:
            # Final attempt: leave a log-only REVIEW_SKIPPED row before the
            # retry call re-raises. Earlier attempts write nothing.
            # The import is guarded too: the failure may be agents.crew itself.
            try:
                from agents.crew import log_review_skipped
                log_review_skipped("PORTFOLIO", f"held review failed: {type(e).__name__}",
                                   {"task": "review_positions",
                                    "reason": "review_failed",
                                    "error_class": type(e).__name__,
                                    "attempts": self.request.retries + 1})
            except Exception as log_e:
                log.warning(f"REVIEW_SKIPPED log failed: {log_e}")
        raise self.retry(exc=e, countdown=300)


def _monitor_price_fields(r: dict) -> dict:
    """current_price, stop_price, rth and pct_vs_stop (price / stop - 1, in
    percent: negative is below the stop) from one monitor result; None where
    the result has no number. Never raises."""
    def num(v):
        try:
            f = float(v)
            return f if f == f and abs(f) != float("inf") else None
        except (TypeError, ValueError):
            return None
    cur, stop = num(r.get("current_price")), num(r.get("stop_price"))
    rth = r.get("rth")
    return {"current_price": cur, "stop_price": stop,
            "rth": rth if isinstance(rth, bool) else None,
            "pct_vs_stop": round((cur / stop - 1) * 100, 2) if cur is not None and stop else None}


def _monitor_print_window() -> dict | None:
    """Record only (limitations audit 2026-12-06 07:23 #2): today's timed
    macro print (FOMC, CPI, jobs; tighten_sizing calendar events) and the
    minutes since it, from agents.crew._macro_print_window, for the
    monitor_action rows. None when none is dated today. Never raises."""
    try:
        from catalyst_service.client import upcoming_events
        from agents.crew import _macro_print_window
        rows = [{"date": e.get("event_date"), "event_type": e.get("event_type")}
                for e in upcoming_events(None, days_ahead=0, include_sector=False)
                if (e.get("action_flags") or {}).get("tighten_sizing")]
        return _macro_print_window(rows)
    except Exception as e:
        return {"error": type(e).__name__}


def _record_monitor_actions(task: str, results) -> None:
    """One activity row (stage monitor_action) per action a price monitor
    returned, with how far into the session it ran: the monitors run every
    30 min from boot, so the first in-session run lands at about 09:30-09:32
    and acts on the opening print (audit 2026-11-07 07:07 #6). Each row also
    carries the price, the stop and the price's distance below the stop, so
    a stop already breached before the open is measured (audit 2026-11-07
    11:07 #2: RGTI 09-14, QBTS 10-13 and NVDA 11-05 were seen breached for
    2.5-4 h and filled at the opening print). Log-only.
    The rows are written on a daemon thread: in check_trailing_stops this
    runs before the backstop sell, which must never wait on the DB
    (professor 65a). Never raises."""
    if not results:
        return
    import threading
    try:
        from market_data import market_session, minutes_since_open
        mins, session = minutes_since_open(), market_session()
        rows = [(str(r.get("ticker") or ""), r.get("action"), _monitor_price_fields(r))
                for r in (x if isinstance(x, dict) else {} for x in results)]
    except Exception as e:
        log.warning(f"monitor action record failed ({task}): {e}")
        return

    def _write():
        try:
            import db
            # On this thread: the calendar read must not delay the monitor.
            print_window = _monitor_print_window()
            for ticker, action, px in rows:
                db.log_activity_direct(
                    "monitor_action", ticker,
                    f"{task}: {action or 'triggered'} at {mins} min after the open", "neutral",
                    {"task": task, "action": action, "minutes_since_open": mins,
                     "market_session": session, **px, "macro_print_window": print_window,
                     "env": db.TRADING_ENV})
        except Exception as e:
            log.warning(f"monitor action record failed ({task}): {e}")
    try:
        threading.Thread(target=_write, name="monitor-action", daemon=True).start()
    except Exception as e:
        log.warning(f"monitor action record failed ({task}): {e}")


@app.task(name="tasks.check_profit_targets", bind=True, max_retries=2)
def check_profit_targets(self):
    """Scheduled regime-adaptive profit-taking for Accelerator/Moonshot
    positions (2026-08-29, user request) -- see risk_manager.
    check_profit_targets's docstring and config.py's PROFIT_TARGET_PCT_BY_STYLE
    for the full rationale. Unlike check_trailing_stops above, the actual
    SELL order is placed inside risk_manager.check_profit_targets() itself
    (there's no "detect vs execute" split to preserve here — a profit
    target crossing isn't racing a live broker stop the way a stop-loss
    trigger is), so this wrapper's job is just invocation, alerting, and
    Celery retry/error handling."""
    failed = will_retry = False
    try:
        import alerts
        from risk_manager import RiskManager

        client = _get_client()
        rm = RiskManager(client)
        sold = rm.check_profit_targets()
        failed = rm.monitor_read_failed is True
        # Log-only, before the alerts so an alert error can't skip it (SEF
        # 148); the write is on a daemon thread, so nothing here waits on it.
        _record_monitor_actions("check_profit_targets", sold)
        for result in sold:
            if result.get("action") == "BREAKEVEN_STOP":
                # No shares sold (the partial rounds to 0); only the stop moved.
                alerts._send(
                    f"🛡️ BREAKEVEN STOP — {result['ticker']}\n"
                    f"Profit target hit ({result['gain_pct']:.1%}, style={result['trade_style']}) "
                    f"but the partial sale rounds to 0 shares. Stop moved to breakeven "
                    f"${result['new_stop']:.2f}; nothing sold."
                )
                continue
            # Price is the fill, not the new stop (audit 2026-10-28 10:53 #3).
            fill = (result.get("order_result") or {}).get("fill_price")
            alerts.send_trade_alert(
                symbol=result["ticker"], side="SELL",
                qty=int(result["shares_sold"]), price=fill or result["new_stop"],
                reason=(f"Profit target hit ({result['gain_pct']:.1%}, "
                        f"style={result['trade_style']}) — partial sell, "
                        f"remainder stop moved to breakeven ${result['new_stop']:.2f}"
                        + ("" if fill else " (fill price unavailable; price shown is the stop)")),
            )
    except Exception as e:
        failed = True
        # Only a run with no retry left counts as a failed check (M146).
        will_retry = self.request.retries < self.max_retries
        log.error(f"check_profit_targets failed: {e}")
        raise self.retry(exc=e, countdown=60)
    finally:
        if not (failed and will_retry):
            _monitor_health("profit_targets", failed)


@app.task(name="tasks.backfill_catalyst_tracking", bind=True, max_retries=1)
def backfill_catalyst_tracking(self, max_per_run: int = 10):
    """On-demand, NOT scheduled (2026-08-30, user request): one-time
    gap-closer for positions held before catalyst/expected-return
    tracking existed -- see agents.crew.backfill_catalyst_tracking's
    docstring. Deliberately not added to beat_schedule; going-forward
    captures already happen automatically at real trade execution
    (execution.py), so there's no ongoing need to run this on a
    schedule once the current backlog is cleared. Naturally resumable:
    call again (or let a retry fire) to continue past whatever
    max_per_run covered this run."""
    try:
        from agents.crew import backfill_catalyst_tracking as _backfill
        results = _backfill(max_per_run=max_per_run)
        backfilled = sum(1 for r in results if r["action"] == "BACKFILLED")
        log.info(f"Catalyst backfill: {backfilled}/{len(results)} tickers backfilled this run")
        return results
    except Exception as e:
        log.error(f"backfill_catalyst_tracking failed: {e}")
        raise self.retry(exc=e, countdown=120)


def _schedule_backstop_retry(ticker: str, alert: dict) -> None:
    """Queue a retry_backstop_sell for a backstop attempt that placed an
    order but got no fill (most commonly: submitted after the close, so
    IBKR queued it for next open per warning 399 instead of filling within
    the 30s wait). Retries at next_market_open() if the market's closed,
    else in 5 minutes (covers a transient broker/connectivity hiccup during
    market hours)."""
    try:
        from datetime import datetime, timedelta, timezone
        from market_data import is_market_hours, next_market_open
        eta = next_market_open() if not is_market_hours() else (
            datetime.now(timezone.utc) + timedelta(minutes=5))
        retry_backstop_sell.apply_async(args=[ticker, alert], eta=eta, queue="ops")
        log.warning(f"[{ticker}] Backstop sell retry scheduled for {eta.isoformat()}")
    except Exception as e:
        log.error(f"[{ticker}] Could not schedule backstop-sell retry: {e}")


def _split_ratio(ticker: str, pos) -> float | None:
    """The split ratio (e.g. 4.0, or 0.1 for 1:10) if the recorded entry and
    the broker's average cost differ by a near-whole factor of 2 or more. The
    broker adjusts its average cost on a split; the stop record doesn't. An
    ADD's blending never moves them that far apart. None if no split is
    suspected or it can't be read."""
    import db
    try:
        entry = float((db.get_position_stop(ticker) or {}).get("entry_price") or 0)
        avg = float(getattr(pos, "avg_entry_price", 0) or 0)
    except Exception:
        return None
    if entry <= 0 or avg <= 0:
        return None
    r = entry / avg
    for c in (r, 1 / r):
        if c >= 1.9 and abs(c - round(c)) / c < 0.04:
            return round(r, 4)
    return None


_BACKSTOP_RETRY_GUARD = "helios:backstop_retry_sent:{ticker}:{day}"


def _claim_backstop_retry_send(ticker: str) -> bool:
    """Once per ticker per trading session, a backstop RETRY may go on to
    cancel stops and sell: several retry_backstop_sell tasks can be queued
    for the same open (one per after-hours check), and each used to sell
    (review of 5f13c44). Redis SET NX, expiring at the 16:00 ET close.
    False if already claimed or Redis can't be reached (unsure: skip)."""
    from datetime import datetime, time as dtime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    now = datetime.now(et)
    close = datetime.combine(now.date(), dtime(16, 0), tzinfo=et)
    ttl = max(60, int((close - now).total_seconds()))
    key = _BACKSTOP_RETRY_GUARD.format(ticker=ticker, day=now.date().isoformat())
    try:
        return bool(stop_lock._redis().set(key, now.isoformat(), ex=ttl, nx=True))
    except Exception as e:
        log.error(f"[{ticker}] backstop retry guard unavailable ({e}); not selling")
        return False


def _backstop_retry_skipped(ticker: str, why: str) -> None:
    log.error(f"[{ticker}] Backstop retry skipped: {why}")
    try:
        import alerts
        alerts._send(f"⚠️ BACKSTOP RETRY SKIPPED — <b>{ticker}</b>\n{why}. Nothing was cancelled or "
                     f"sold. Check the position and its stop in TWS.")
    except Exception:
        pass


def _send_alert_texts(texts: list) -> None:
    """Send alert texts a caller held back while a position had no stop (a
    Telegram send can take tens of seconds), then empty the list, so a later
    call (a finally) doesn't send them twice. Never raises. The same job as
    risk_manager._send_guard_alerts, for the guard's alerts_out texts.

    An entry may also be an (issue_key, text) pair: sent only when
    _reconcile_alert_due(issue_key), so a standing condition doesn't re-alert
    every cycle (professor m118/m124). The check runs here, at send time, so
    a caller holding the texts across a sale adds no DB read before it; a
    failed check sends. The check claims the issue before the send (so two
    senders can't both send it); when the send then fails (alerts._send
    returns no message id, or raises), _reconcile_alert_retry_soon makes the
    issue due again in _HELD_ALERT_RETRY_S instead of after the whole
    throttle window. alerts._send also returns None when Telegram isn't
    configured or alert_policy holds a LOW text for the digest, so such a
    keyed alert re-arms every _HELD_ALERT_RETRY_S too; that is harmless (the
    digest dedupes it, and these held texts classify as critical)."""
    while texts:
        text = texts.pop(0)
        issue_key = None
        if isinstance(text, tuple):
            issue_key, text = text
            try:
                due = _reconcile_alert_due(issue_key)
            except Exception as e:
                log.warning(f"alert throttle check failed ({issue_key}): {e}; sending")
                due = True
            if not due:
                log.info(f"held alert throttled ({issue_key})")
                continue
        sent = False
        try:
            import alerts
            sent = alerts._send(text) is not None
        except Exception as e:
            log.warning(f"held alert failed: {e}")
        if issue_key is not None and not sent:
            try:
                _reconcile_alert_retry_soon(issue_key)
                log.warning(f"held alert not sent ({issue_key}); due again in "
                            f"{_HELD_ALERT_RETRY_S // 60} min")
            except Exception as e:
                log.warning(f"held alert retry stamp failed ({issue_key}): {e}")


def _position_left_after_sale(ticker: str, pre: float | None) -> str | None:
    """None when the pushed position read after a sale that reads as complete
    (execution._pushed_left_after_sale: this process's ib.positions(), no
    reqPositions, read again once if it still shows the pre-sale count pre)
    shows ticker flat; otherwise why it may not be flat, for the log and
    alert: the read failed, or it shows shares or a short. Never raises."""
    from execution import _left_text, _pushed_left_after_sale
    left = _pushed_left_after_sale(ticker, pre)
    if left is None:
        return "the position read after the sale failed"
    if abs(left) > 1e-6:
        return _left_text(left)
    return None


@locked_by_ticker(lambda ticker, *a, **k: ticker, on_busy=False)
def _execute_backstop_sell(ticker: str, alert: dict, _is_retry: bool = False) -> bool | None:
    """Market-sell the full position when its stop level is breached and no
    protective stop exists at the broker. This monitor is the last line of
    defence for exactly that case; the sell only ever reduces exposure.

    Incident 2026-07-29 (AMD): this used to just log an error and give up
    when the market-sell got no fill (both attempts that evening were
    submitted after the close and IBKR queued them for next open rather
    than filling within the 30s wait). Nothing ever revisited it, so 50
    shares -- the exact position this function exists to protect -- sat
    fully naked for ~30 hours until a manual review caught it the next
    day. A zero-fill result now schedules retry_backstop_sell instead of
    dropping the problem.
    """
    stops_cancelled = False
    # Alerts from between the cancel and the market SELL: sent once the SELL
    # is placed, or on the way out (finally) when it isn't.
    held_alerts: list = []
    try:
        import ibkr
        import db

        # get_open_position raises both for "not held" and for a failed
        # read; only a successful read showing no position may drop the
        # stop record (professor M61, the M22 pattern).
        try:
            positions = ibkr.get_client().get_all_positions()
        except Exception as e:
            log.error(f"[{ticker}] Backstop sell: position read failed ({e}); retrying later")
            if not _is_retry:
                _schedule_backstop_retry(ticker, alert)
            else:
                _backstop_retry_skipped(ticker, f"the position could not be read ({e})")
            return False
        pos = next((p for p in positions if p.symbol == ticker), None)
        qty = float(pos.qty) if pos else 0.0
        if qty < 0:
            log.error(f"[{ticker}] Backstop sell: broker shows a SHORT position ({qty:g}); "
                      f"not selling")
            try:
                import alerts
                alerts._send(f"🚨 SHORT POSITION — <b>{ticker}</b>\n{qty:g} shares at the broker. "
                             f"The backstop did not sell. Check TWS now.")
            except Exception:
                pass
            return False
        owned = round(qty, 4)
        if owned <= 0:
            # Stale stop record for a position that no longer exists
            log.info(f"[{ticker}] Backstop: no shares held; stale stop record dropped, nothing to sell")
            db.delete_position_stop(ticker)
            return None  # nothing to do, not a failed sale

        ratio = _split_ratio(ticker, pos)
        if ratio:
            # After a split the price sits far below the recorded stop and
            # the broker stop no longer matches the shares, so this path
            # would sell the whole position at market (audit 14:53, A1453-1).
            log.error(f"[{ticker}] Backstop sell blocked: recorded entry vs broker average cost "
                      f"suggests a {ratio:g}:1 split; stop levels need rescaling")
            try:
                already = ticker in json.loads(db.get_state(_MANUAL_ACTIONS_KEY) or "{}")
            except Exception:
                already = False
            if already:
                return False  # tracked; the hourly STILL OPEN re-alert covers it
            open_manual_action(ticker, f"check a possible {ratio:g}:1 split and rescale the stop "
                                       f"record", clear_on_flat=False)
            try:
                import alerts
                alerts._send(f"⚠️ POSSIBLE SPLIT — <b>{ticker}</b>\nThe recorded entry is about "
                             f"{ratio:g}× the broker's average cost, so the stop check thinks the "
                             f"stop was hit. The backstop sell was blocked. Check the position and "
                             f"stops in TWS; the stop record needs rescaling.")
            except Exception:
                pass
            return False

        # Everything that can abort the sale is checked before any stop is
        # cancelled (audit 2026-11-02 #11). Outside regular hours the market
        # SELL is cancelled after its fill wait (ibkr.place_market_order), so
        # cancelling first left the position with no stop overnight.
        from market_data import is_market_hours
        if not is_market_hours():
            log.warning(f"[{ticker}] Backstop: outside regular hours; stops left in place, "
                        f"sale retried at the open")
            _schedule_backstop_retry(ticker, alert)
            return False
        # A SELL of ours still working that covers every share: nothing to
        # sell, so nothing to cancel.
        working = sum(float(o["qty"]) for o in _resting_sell_stops(ticker, types=("MKT",)))
        if owned - working <= 1e-6:
            log.warning(f"[{ticker}] Backstop: a working SELL for {working:g} shares covers all "
                        f"{owned:g}; nothing cancelled or sold")
            return False
        if _is_retry:
            # A retry runs later than the breach that queued it: re-check
            # that the shares are still unprotected, and sell at most once
            # per session (review of 5f13c44).
            if working > 0:
                _backstop_retry_skipped(ticker, f"a SELL for {working:g} shares is still working")
                return False
            try:
                covered = sum(float(o["qty"]) for o in _resting_sell_stops(ticker))
            except Exception as e:
                _backstop_retry_skipped(ticker, f"the resting stops could not be read ({e})")
                return False
            if covered > 0 and covered >= owned - max(0.01, owned * 0.02):
                log.info(f"[{ticker}] Backstop retry: a stop now covers {covered:g} of {owned:g} "
                         f"shares; not selling")
                return False
            if not _claim_backstop_retry_send(ticker):
                _backstop_retry_skipped(ticker, "a backstop retry already ran this session "
                                                "(or its guard could not be checked)")
                return False

        # The pushed count before the sale (no request; before the cancel):
        # the read after the fill is compared with it, so a position message
        # that lands late gets one more settle instead of a false alert.
        from execution import _pushed_shares_held
        pre_pushed = _pushed_shares_held(ticker)
        stops_cancelled = True  # set before the call: a raise inside it may follow a cancel
        manage_cancel_stop_orders_for(ticker)  # belt-and-braces before selling
        # A stop that wouldn't cancel still protects its shares, and selling
        # those too would short once both fill (same rule as
        # execute_approved, A2253-1): sell only the uncovered part.
        resting = sum(float(o["qty"]) for o in _resting_sell_stops(ticker))
        if resting > 0:
            log.error(f"[{ticker}] Backstop: stops for {resting:g} of {owned:g} shares still "
                      f"resting after the cancel; selling only the rest")
            held_alerts.append((f"backstop_stop_not_cancelled_{ticker}",   # throttled (m124)
                                f"⚠️ BACKSTOP — <b>{ticker}</b>\nA stop for {resting:g} of "
                                f"{owned:g} shares would not cancel; only the uncovered shares "
                                f"are sold. Check TWS."))
            owned = round(owned - resting, 4)
            if owned <= 0:
                return False
        # A SELL of ours still working (an earlier backstop's or an EXIT's
        # remainder) will sell its shares; selling them again would short
        # once both fill (review of 16009ad). Same remainder rule as stops.
        # Market orders only: the bot places no limit sells, and a manual limit
        # above the market (TWS) would not sell into a stop breach. (Read
        # before the cancel above.)
        if working > 0:
            log.warning(f"[{ticker}] Backstop: a SELL for {working:g} shares is still working; "
                        f"selling only what it doesn't cover")
            held_alerts.append((f"backstop_sell_working_{ticker}",   # throttled (m124)
                                f"⚠️ BACKSTOP — <b>{ticker}</b>\nA market SELL for {working:g} of "
                                f"{owned:g} shares is still working, so only the rest is sold. "
                                f"Check TWS if it doesn't fill."))
            owned = round(owned - working, 4)
            if owned <= 0:
                return False
        stop_lock.assert_held(ticker)  # professor M69
        result = ibkr.place_market_order(ticker, "SELL", owned)
        try:   # record only, after the order (never raises)
            from execution import _record_mech_sell_quote
            _record_mech_sell_quote(ticker, "backstop", result)
        except Exception:
            pass
        filled = float(result.get("filled_qty") or 0)
        if filled <= 0:
            log.error(f"[{ticker}] Backstop sell submitted but no fill confirmed "
                      f"(id={result.get('order_id')}) — nothing recorded")
            _schedule_backstop_retry(ticker, alert)
            return False

        fill_price = result.get("fill_price") or alert["current_price"]
        # An orders row like every other sale: a part fill stays 'partial' so
        # reconcile_unconfirmed_orders closes the outcome from the cumulative
        # fill once flat, and the stale-stop lookup leaves these fills out
        # (professor, review of c13548c). Written before the trade row so the
        # trade carries its orders.id (professor m301).
        local_id = None
        try:
            local_id = db.log_order(ticker=ticker, side="SELL", order_type="MARKET", qty=owned,
                                    broker_order_id=result.get("order_id"),
                                    perm_id=result.get("perm_id"),
                                    decision_price=alert.get("current_price"), status="submitted",
                                    intent="BACKSTOP")
            if local_id and local_id > 0:
                db.update_order_fill(local_id, result.get("fill_price"), filled,
                                     "filled" if filled >= owned - 1e-6 else "partial",
                                     filled_at=result.get("fill_time"),
                                     filled_at_source=result.get("fill_time_source"),
                                     fill_time_complete=result.get("fill_time_complete"))
        except Exception as e:
            log.warning(f"[{ticker}] Backstop sale order logging failed: {e}")
        db.log_trade(symbol=ticker, side="SELL", quantity=filled, price=fill_price,
                     price_source="fill" if result.get("fill_price") else "quote",
                     reason=f"Backstop stop-breach sell (stop ${alert['stop_price']:.2f})"
                            + (" [retry]" if _is_retry else ""),
                     order_row_id=local_id if isinstance(local_id, int) and local_id > 0 else None)
        # Shares under a stuck stop, or under our working SELL, are still
        # held: keep the record (so a cancelled order's shares can be
        # backstopped next cycle) and leave the outcome for whichever sale
        # finishes the position (professor M128).
        if resting <= 0 and working <= 0:
            if filled < owned - 1e-6:
                # Part filled: this part's price isn't the exit (professor
                # M121). The rest is still working at the broker; the order
                # is 'partial', so reconcile closes the row from the
                # cumulative fill once flat. The record stays: if the broker
                # cancels the rest, the held shares are backstopped or
                # re-protected next cycle, and while it works the working-sell
                # subtraction stops a second sale (professor, M128 class).
                log.warning(f"[{ticker}] Backstop sell part-filled ({filled:g} of {owned:g}); "
                            f"outcome and stop record kept")
            elif (left := _position_left_after_sale(
                    ticker, pre_pushed if pre_pushed is not None else qty)) is not None:
                # The sale's count came from the cache, which lags a fill by
                # minutes: an ADD just filled is missing from it (audit
                # 2026-11-22 08:56 #3). Shares left, or a failed read: record
                # and outcome kept, and the sale queued like a part-filled
                # EXIT, so the queued re-protect puts the recorded stop on
                # what is held, or, when flat, closes the outcome from this
                # order's fill as a backstop sale (_close_queued_flat_exit).
                log.error(f"[{ticker}] Backstop sell filled {filled:g} of {owned:g}, but {left}; "
                          f"outcome and stop record kept")
                queued = False
                try:
                    _queue_reprotect(ticker, {"intent": "BACKSTOP",
                                              "id": local_id if isinstance(local_id, int) and local_id > 0
                                              else None,
                                              "exit_source": "backstop_sell"}, fill_price)
                    queued = True
                except Exception as e:
                    log.error(f"[{ticker}] Could not queue the re-protect after the backstop sale: {e}")
                held_alerts.append(f"⚠️ BACKSTOP MAY HAVE LEFT SHARES — <b>{ticker}</b>\nSold "
                                   f"{filled:g}, but {left}. The stop record is kept; "
                                   + ("the shares held get the recorded stop on the next reconcile "
                                      "cycle, or the exit closes from this sale's fill once flat."
                                      if queued else
                                      "the re-protect could NOT be queued. Check TWS and protect "
                                      "the shares."))
            else:
                db.delete_position_stop(ticker)
                try:
                    db.close_trade_outcome(ticker, exit_price=fill_price, exit_source="backstop_sell",
                                           exit_price_source="fill" if result.get("fill_price") else "quote",
                                           exit_fill_at=result.get("fill_time"),
                                           exit_fill_at_source=result.get("fill_time_source"),
                                           exit_fill_complete=result.get("fill_time_complete"))
                except Exception as e:
                    log.error(f"[{ticker}] close_trade_outcome failed after the backstop sell: {e}")  # m98
        log.warning(f"[{ticker}] BACKSTOP SELL executed: {filled} shares @ ~${fill_price:.2f}")
        return True
    except Exception as e:
        # The held texts first ("only the uncovered shares are sold"), as
        # before, then this path's own; the finally then finds none.
        _send_alert_texts(held_alerts)
        log.error(f"[{ticker}] Backstop sell FAILED: {e}")
        if not _is_retry:
            _schedule_backstop_retry(ticker, alert)
        elif stops_cancelled:
            # No further retry follows, and the stops may already be gone.
            log.critical(f"[{ticker}] Backstop retry FAILED after its stops were cancelled ({e}); "
                         f"the position may have no stop")
            try:
                import alerts
                alerts._send(f"🚨 BACKSTOP RETRY FAILED — <b>{ticker}</b>\nThe retry failed ({e}) "
                             f"after its stops were cancelled, so the position may have no stop "
                             f"and was not sold. Check the position and its stop in TWS now.")
            except Exception as e2:
                log.error(f"[{ticker}] could not send the backstop retry alert: {e2}")
        else:
            _backstop_retry_skipped(ticker, f"the retry failed before any stop was cancelled ({e})")
        return False
    finally:
        # After the sale is booked (orders row, trade row, stop record): a
        # worker killed during the sends leaves nothing unbooked.
        _send_alert_texts(held_alerts)


@app.task(name="tasks.retry_backstop_sell", bind=True, max_retries=0)
def retry_backstop_sell(self, ticker: str, alert: dict):
    """Retry for a backstop stop-breach sell that _execute_backstop_sell
    couldn't complete on the first attempt -- see that function's docstring
    for the AMD incident this closes the loop on. It does not re-check the
    price against the stop, but _execute_backstop_sell re-checks that the
    shares are still held, uncovered by a stop and not already being sold,
    and lets only one retry per ticker per session sell (review of 5f13c44)."""
    success = _execute_backstop_sell(ticker, alert, _is_retry=True)
    if success:
        log.info(f"[{ticker}] Backstop sell succeeded on retry")
    elif success is None:
        log.info(f"[{ticker}] Backstop sell retry: nothing held, nothing to sell")
    else:
        log.error(f"[{ticker}] Backstop sell retry did not sell; the reason is logged above")


def _first_offhours_stop_alert(ticker: str, alert: dict) -> bool:
    """True when a stop alert should be sent. Outside regular hours a broker
    stop can't fire, so the price stays below it and the 30-minute check
    re-alerted on every run until the open (QBTS 10-13: four alerts, NVDA
    11-05). Called only for a position a working broker stop covers: those
    off-hours alerts go once per ticker per ET day; a state read or write
    failure sends the alert anyway."""
    if alert.get("rth", True):
        return True
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import db
    key = f"stop_alert_offhours:{ticker}"
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    try:
        if db.get_state_strict(key) == today:
            return False
        db.set_state(key, today)
    except Exception as e:
        log.warning(f"[{ticker}] off-hours stop alert state unavailable ({e}); alerting")
    return True


@app.task(name="tasks.check_trailing_stops", bind=True, max_retries=2)
def check_trailing_stops(self):
    """Monitor open positions against their stop levels. Alert on triggers;
    if the stop level is breached and NO protective stop exists at the
    broker, execute a market sell (AUTO_EXECUTE_PROTECTIVE_SELLS)."""
    failed = will_retry = False
    try:
        from risk_manager import RiskManager
        import alerts

        client = _get_client()
        rm = RiskManager(client)
        triggered = rm.check_trailing_stops()
        failed = rm.monitor_read_failed is True
        _record_monitor_actions("check_trailing_stops", triggered)
        if not triggered:
            return

        try:
            from config import AUTO_EXECUTE_PROTECTIVE_SELLS
        except ImportError:
            AUTO_EXECUTE_PROTECTIVE_SELLS = True

        # A live broker stop will fire on its own — never race it with a
        # market sell. Only backstop tickers with no SELL stop at the broker.
        #
        # Found 2026-07-28 (AMKR): this ops-worker connection's local order
        # cache can go stale in exactly one dangerous direction -- IBKR
        # generally only pushes fill/status updates for an order to the
        # clientId that placed it, not to other clients that merely queried
        # it via reqAllOpenOrders(). A stop placed by the execution worker
        # (a different clientId) that later fills is invisible to this
        # connection's cache, which keeps reporting it "PreSubmitted" with
        # filled=0 indefinitely -- so a plain ticker-membership check kept
        # concluding "AMKR still has a live stop" for hours after the real
        # stop had already filled and reduced the position, and the backstop
        # never fired while the remainder sat completely unprotected.
        #
        # Fix: track the covered QUANTITY per ticker, not just presence, and
        # cross-check it against the actual current position size (which
        # updates correctly and promptly via the account's live position
        # feed). A stop genuinely still open for the current position covers
        # it almost exactly; a stop claiming to cover materially more or
        # fewer shares than are actually held cannot be a live, valid stop
        # for what's held right now, and gets treated as unreliable --
        # firing the backstop rather than trusting a number that doesn't
        # match reality.
        import ibkr
        # Cover is working stops plus working market SELLs: a stop sized net
        # of a sale still in progress (M129) is valid, not stale (professor M132).
        try:
            open_orders = ibkr.get_open_orders()
            open_stop_qty: dict[str, float] = {}
            for o in _working_sell_stops(open_orders):
                open_stop_qty[o["ticker"]] = open_stop_qty.get(o["ticker"], 0.0) + o["qty"]
            for t in {o["ticker"] for o in open_orders}:
                selling = _working_mkt_sell_qty(open_orders, t)
                if selling:
                    open_stop_qty[t] = open_stop_qty.get(t, 0.0) + selling
        except Exception as e:
            log.warning(f"Could not fetch open orders for backstop check: {e}")
            open_stop_qty = None  # unknown — don't sell blind

        for alert in triggered:
            ticker = alert["ticker"]
            log.warning(f"STOP TRIGGERED: {ticker} — {alert['reason']}")
            backstopped = False
            # What covers the position: "covered", "uncovered", "not_held",
            # "unknown" (open orders or the position unreadable) or "not_checked".
            cover, cover_note = "not_checked", ""
            if alert.get("action") == "EXIT" and AUTO_EXECUTE_PROTECTIVE_SELLS:
                if open_stop_qty is None:
                    cover = "unknown"
                else:
                    try:
                        held_qty = abs(float(client.get_open_position(ticker).qty))
                    except Exception:
                        held_qty = None
                    stop_qty = open_stop_qty.get(ticker, 0.0)
                    if held_qty is None:
                        cover = "unknown"
                    elif held_qty == 0:
                        cover = "not_held"
                    else:
                        covered = abs(stop_qty - held_qty) < max(0.01, held_qty * 0.02)
                        cover = "covered" if covered else "uncovered"
                        cover_note = (f"the broker stop covers {stop_qty:g} shares" if covered else
                                      f"NO working broker stop covers {held_qty:g} shares "
                                      f"(working: {stop_qty:g})")
                    if cover == "uncovered":
                        if stop_qty:
                            log.warning(f"[{ticker}] Working stops and sells cover {stop_qty} shares but "
                                        f"{held_qty} are actually held — treating as stale/unreliable")
                        backstopped = _execute_backstop_sell(ticker, alert)
            reason = alert["reason"]
            if not alert.get("rth", True) and not backstopped:
                reason += {"covered": f"; {cover_note}, and it fires at the open",
                           "uncovered": f"; {cover_note}; backstop sale not done (see the backstop "
                                        f"log; an off-hours sale is retried at the open)",
                           "not_held": "; the position is not held at the broker",
                           "unknown": "; cover unknown (open orders or position unreadable)",
                           }.get(cover, "; broker cover not checked")
            # Only a covered position is quiet after its first off-hours
            # alert; uncovered or unknown cover alerts every run (professor m541).
            if cover == "covered" and not backstopped and not _first_offhours_stop_alert(ticker, alert):
                continue
            alerts.send_stop_triggered(
                ticker=ticker,
                current_price=alert["current_price"],
                stop_price=alert["stop_price"],
                reason=reason + (" — BACKSTOP SELL EXECUTED" if backstopped else ""),
            )
    except Exception as e:
        failed = True
        # Only a run with no retry left counts as a failed check (M146).
        will_retry = self.request.retries < self.max_retries
        log.error(f"check_trailing_stops failed: {e}")
        raise self.retry(exc=e, countdown=60)
    finally:
        if not (failed and will_retry):
            _monitor_health("trailing_stops", failed)


# ── Existing tasks (updated call signatures) ──────────────────────────────────

MONITOR_FAILS_BEFORE_ALERT = 3


def _monitor_health(name: str, failed: bool) -> None:
    """Consecutive-failure count for a mechanical monitor (audit A1031-1053-8):
    one alert when it reaches MONITOR_FAILS_BEFORE_ALERT, one when it
    recovers. On 10-19 three monitors failed 99 times each with no alert.
    A spell that alerted gets activity_feed rows (stage "monitor_blind") at
    its start and end, so blind time is measurable later (SEF ask)."""
    try:
        from datetime import datetime, timezone
        import alerts
        import db
        from config import TRADING_ENV
        key = f"monitor_fail_count_{name}_{TRADING_ENV}"
        since_key = f"monitor_fail_since_{name}_{TRADING_ENV}"
        # Strict: a failed read must not restart the count (SEF, after M146).
        count = int(db.get_state_strict(key, "0") or 0)
        now = datetime.now(timezone.utc).isoformat()
        spell = {"check": name, "env": TRADING_ENV}
        if failed:
            count += 1
            db.set_state(key, str(count))
            if count == 1:
                db.set_state(since_key, now)
            if count == MONITOR_FAILS_BEFORE_ALERT:
                alerts._send(
                    f"⚠️ MONITOR BLIND — {name} failed {count} checks in a row.\n"
                    f"Resting broker stops still protect positions, but this check isn't "
                    f"running. See the celery logs; a recovery message follows when it works.")
                db.log_activity("monitor_blind", "", f"{name} blind ({count} failed checks)",
                                "alert", {**spell, "event": "start",
                                             "first_fail_at": db.get_state(since_key) or None,
                                             "alerted_at": now})
        elif count:
            db.set_state(key, "0")
            if count >= MONITOR_FAILS_BEFORE_ALERT:
                alerts._send(f"✅ {name} monitor recovered after {count} failed checks.")
                db.log_activity("monitor_blind", "", f"{name} recovered after {count} failed checks",
                                "neutral", {**spell, "event": "end",
                                             "first_fail_at": db.get_state(since_key) or None,
                                             "recovered_at": now, "failed_attempts": count})
    except Exception as e:
        log.warning(f"_monitor_health({name}) failed: {e}")


def _heartbeat_ok(source: str, count: int) -> None:
    try:
        import db
        db.record_ingestion_success(source, count)
    except Exception:
        pass


def _heartbeat_fail(source: str, error: str) -> None:
    # Redacted before it is stored: the error text can carry a request URL
    # with a credential in it, and ingestion_health is shown on the
    # dashboard (professor m139). Log redaction only covers log records.
    try:
        import db
        import log_redaction
        db.record_ingestion_error(source, log_redaction.redact(str(error)))
    except Exception:
        pass


@app.task(name="tasks.poll_edgar", bind=True, max_retries=3)
def poll_edgar(self):
    """Polls SEC EDGAR for new filings and routes through agent pipeline.
    One run at a time: a pass takes ~11 min on a 10 min schedule, and
    overlapping runs doubled the request rate against SEC's limit (A1053-4)."""
    try:
        from ingestion.edgar import poll_once, LAST_PASS
        from ingestion import edgar as _edgar

        def run():
            filings = poll_once(on_filing=lambda f: _dispatch_event(f, seen_source="edgar"))
            log.info(f"EDGAR: {len(filings)} new filing(s)")
            # A backoff-skipped pass leaves the previous pass's list in place
            # (SEF 145e), so it writes no coverage row.
            if not LAST_PASS.get("backoff_skip"):
                _log_ingest_coverage("edgar", {
                    "aged_out_unseen": LAST_PASS.get("aged_out_unseen", 0),
                    "aged_out": [label for _, label in _edgar._AGED_OUT_THIS_PASS[:50]]},
                    change_key=frozenset(acc for acc, _ in _edgar._AGED_OUT_THIS_PASS))
            # A failed pass (ingestion.edgar._note_pass_health) is a failure,
            # not a quiet success, so ingestion_health and the staleness check
            # see it. A pass skipped during a 429 backoff records neither.
            if LAST_PASS.get("backoff_skip"):
                pass
            elif LAST_PASS.get("poll_failed"):
                _heartbeat_fail("edgar", f"{LAST_PASS.get('ok', 0)} of {LAST_PASS.get('tickers', 0)} "
                                         f"tickers ok ({LAST_PASS.get('aborted') or 'full pass'})")
            else:
                _heartbeat_ok("edgar", len(filings))
        _run_singleton("poll_edgar", run, max_hold_s=1200)
    except Exception as e:
        log.error(f"poll_edgar failed: {e}")
        _heartbeat_fail("edgar", str(e))
        raise self.retry(exc=e, countdown=60)


_INGEST_COVERAGE_LAST: dict = {}   # source -> the last written row's change key (this process)


def _log_ingest_coverage(source: str, extra: dict, change_key=None, always: bool = False) -> None:
    """Log-only (professor m603): an activity_feed row (stage
    ingest_coverage) for a poll that cut or aged out unseen items, so the
    Monday boot's coverage can be read from the DB, not only the logs.
    Nothing is written when every count is zero, nor when change_key equals
    the last written one for this source (aged-out items repeat every poll
    and would fill the dashboard feed, 62d), unless `always`. The first row
    after a boot is always written. Never raises."""
    try:
        if not any(v for v in extra.values()):
            _INGEST_COVERAGE_LAST.pop(source, None)   # a set that comes back after a clean poll is new
            return
        if not always and change_key is not None and _INGEST_COVERAGE_LAST.get(source) == change_key:
            return
        _INGEST_COVERAGE_LAST[source] = change_key
        import db
        db.log_activity("ingest_coverage", "", f"{source}: items cut or aged out this poll (log-only)",
                        extra={"source": source, **extra})
    except Exception as e:
        log.debug(f"ingest coverage row for {source} not written: {e}")


_IMPLIED_MOVE_KEY = "options_implied_move_{env}"
_IMPLIED_MOVE_KEEP_DAYS = 7
_IMPLIED_MOVE_LOG_AFTER = (9, 45)      # ET: the daily row is the first computation from here
_IMPLIED_MOVE_EXTRA_EARNINGS_DAYS = 14  # extra expiries for held names and prints this close
_IMPLIED_MOVE_EXTRA_BUDGET_S = 20.0     # all extra chain reads in one cycle (professor 68f)


def _bounded_extra_expiries(ticker: str, earnings_date, today, deadline: float) -> dict:
    """options_free.extra_expiry_moves on a daemon thread, given what is left
    of the cycle's budget (monotonic deadline); {fetched: false, reason:
    budget} when none is left or the call runs past it. Never raises."""
    import threading
    import time
    left = deadline - time.monotonic()
    if left <= 0:
        return {"fetched": False, "reason": "budget"}
    box: dict = {}

    def run():
        try:
            from ingestion.options_free import extra_expiry_moves
            box["v"] = extra_expiry_moves(ticker, earnings_date, today)
        except Exception as e:
            box["v"] = {"fetched": True, "error": type(e).__name__}
    th = threading.Thread(target=run, name="options-extra", daemon=True)
    th.start()
    th.join(left)
    if th.is_alive():
        return {"fetched": False, "reason": "budget"}
    return box.get("v") or {"fetched": False, "reason": "no_result"}


_IMPLIED_MOVE_EXTRA_BOOK_KEYS = ("event_spanning", "dte30")


def _implied_move_book_extras(extras, et_date: str, computed_at: str) -> dict:
    """The event_spanning and dte30 straddles of one extra_expiry_moves
    result as the options_implied_move book keeps them: implied_move_pct,
    expiry, dte (on the date priced), the earnings_date they were priced
    against, and the ET date and time they were priced. A straddle with no
    result is left out. Never raises."""
    out: dict = {}
    try:
        if not isinstance(extras, dict):
            return out
        for name in _IMPLIED_MOVE_EXTRA_BOOK_KEYS:
            mv = extras.get(name)
            if isinstance(mv, dict) and mv.get("implied_move_pct") is not None:
                out[name] = {"implied_move_pct": mv.get("implied_move_pct"),
                             "expiry": mv.get("expiry"), "dte": mv.get("dte"),
                             "earnings_date": extras.get("earnings_date"),
                             "et_date": et_date, "computed_at": computed_at}
    except Exception as e:
        log.debug(f"implied move book extras not kept: {e}")
        return {}
    return out


def _event_move_over_stop(extras, dist) -> float | None:
    """The event-spanning straddle's implied move over the stop distance
    (both percent), or None when either is missing. Never raises."""
    try:
        import math
        ev = extras.get("event_spanning") if isinstance(extras, dict) else None
        pct = float(ev["implied_move_pct"]) if isinstance(ev, dict) and \
            ev.get("implied_move_pct") is not None else None
        if pct is None or not math.isfinite(pct) or dist is None or not dist > 0:
            return None
        return round(pct / dist, 4)
    except Exception:
        return None


def _log_implied_move_shadow(moves: dict, now=None) -> int:
    """Log-only: the nearest-expiry ATM straddle implied move per ticker,
    computed by ingestion.options_free from the chain poll_options_flow
    already downloads. On the daily row, held names and names with a print
    within 14 days also get the event-spanning and ~30-DTE straddles: up to
    two more chain reads each, within a 20 s budget per cycle, in an order
    shuffled with the date as seed so budget misses don't always fall on the
    same names. Overwrites one system_state
    map (latest per ticker) and writes one activity_feed row per ticker
    per ET date (stage options_shadow), the first computation at or after
    09:45 ET. Held tickers also get stop_distance_pct and
    implied_move_over_stop from position_stops (read only), and
    event_move_over_stop, the event-spanning straddle over the same stop
    distance. Each book entry also keeps that day's event_spanning and dte30
    straddles (_implied_move_book_extras), carried across the day's later
    polls and dropped when the ET date changes; the nearest-expiry keys keep
    their meaning. Nothing reads these rows back into a decision. Never
    raises; returns rows written."""
    try:
        if not moves:
            return 0
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        import db
        from config import TRADING_ENV
        from agents.analyst import shadow_versions
        et_now = now or datetime.now(ZoneInfo("America/New_York"))
        et_date = et_now.date().isoformat()
        key = _IMPLIED_MOVE_KEY.format(env=TRADING_ENV)
        try:
            book = json.loads(db.get_state_strict(key, "") or "{}")
        except ValueError:
            book = {}
        if not isinstance(book, dict):
            book = {}
        keep_from = (et_now.date() - timedelta(days=_IMPLIED_MOVE_KEEP_DAYS)).isoformat()
        book = {t: v for t, v in book.items()
                if isinstance(v, dict) and str(v.get("et_date") or "") >= keep_from}
        logged = 0
        fresh_extras: dict = {}   # ticker -> today's event_spanning/dte30, for the book
        due = [t for t in sorted(moves) if (book.get(t) or {}).get("logged_et_date") != et_date]
        if due and (et_now.hour, et_now.minute) >= _IMPLIED_MOVE_LOG_AFTER:
            # Durable dedup (survives a lost state write); None (read failed):
            # skip logging this cycle rather than risk a duplicate.
            done = db.get_activity_shadow_keys("options_shadow")
            if done is not None:
                held = _held_tickers()
                stops = ({s["ticker"].upper(): s for s in db.get_all_position_stops()}
                         if held & set(due) else {})
                versions = shadow_versions()
                try:
                    earn = db.get_earnings_around(due, days_ahead=_IMPLIED_MOVE_EXTRA_EARNINGS_DAYS,
                                                  days_back=0) or {}
                except Exception:
                    earn = {}
                import time as _t
                extra_deadline = _t.monotonic() + _IMPLIED_MOVE_EXTRA_BUDGET_S
                # Shuffled with the date as seed (SEF 158c, professor 68h):
                # with sorted() alone, budget misses always fell late in the
                # alphabet. Reproducible from the date.
                import random
                order = list(due)
                random.Random(et_now.date().toordinal()).shuffle(order)
                for t in order:
                    try:
                        sk = f"{TRADING_ENV}:{t}:{et_date}"
                        if sk not in done:
                            m = moves[t]
                            extra = {"ticker": t, **m, "et_date": et_date,
                                     "computed_at": et_now.isoformat(),
                                     "held": t.upper() in held, "shadow_key": sk, **versions}
                            # The event-spanning and ~30-DTE straddles (audit
                            # 2026-11-07 19:07 #4), only where they matter.
                            if extra["held"] or t in earn:
                                extra["extra_expiries"] = _bounded_extra_expiries(
                                    t, earn.get(t), et_now.date(), extra_deadline)
                                extra["extra_expiries"]["earnings_window_days"] = \
                                    _IMPLIED_MOVE_EXTRA_EARNINGS_DAYS
                                fresh_extras[t] = _implied_move_book_extras(
                                    extra["extra_expiries"], et_date, et_now.isoformat())
                            else:
                                extra["extra_expiries"] = {"fetched": False,
                                                           "reason": "not held, no print within 14 days"}
                            if extra["held"]:
                                stop = (stops.get(t.upper()) or {}).get("stop_price")
                                u = m.get("underlying")
                                dist = (round((u - stop) / u * 100, 4)
                                        if stop and stop > 0 and u and u > 0 else None)
                                extra["stop_distance_pct"] = dist
                                extra["implied_move_over_stop"] = (
                                    round(m["implied_move_pct"] / dist, 4)
                                    if dist is not None and dist > 0
                                    and m.get("implied_move_pct") is not None else None)
                                extra["event_move_over_stop"] = _event_move_over_stop(
                                    extra.get("extra_expiries"), dist)
                            if not db.log_activity(
                                    "options_shadow", t,
                                    f"implied move {t}: {m['implied_move_pct']:.2f}% to {m.get('expiry')} "
                                    f"({m.get('dte')} DTE, {m.get('price_source')})", "neutral", extra):
                                continue
                            logged += 1
                        book.setdefault(t, {})["logged_et_date"] = et_date
                    except Exception as ex:
                        log.debug(f"[{t}] implied move shadow row failed: {ex}")
        for t, m in moves.items():
            prev = book.get(t) or {}
            book[t] = {**m, "et_date": et_date, "computed_at": et_now.isoformat(),
                       "logged_et_date": prev.get("logged_et_date")}
            # Record only: today's event_spanning/dte30 straddles, priced once
            # on the daily row, carried until the ET date changes. New keys
            # beside the nearest-expiry ones, which keep their meaning.
            try:
                for name in _IMPLIED_MOVE_EXTRA_BOOK_KEYS:
                    kept = (fresh_extras.get(t) or {}).get(name) or prev.get(name)
                    if isinstance(kept, dict) and kept.get("et_date") == et_date:
                        book[t][name] = kept
            except Exception as ex:
                log.debug(f"[{t}] implied move book extras not carried: {ex}")
        db.set_state(key, json.dumps(book, default=str))
        return logged
    except Exception as e:
        log.debug(f"implied move shadow failed: {e}")
        return 0


_UW_SHADOW_OFF_WARNED = False


@app.task(name="tasks.poll_options_flow", bind=True, max_retries=3)
def poll_options_flow(self):
    """Checks for unusual options activity across all symbols (Unusual Whales,
    falls back to the free yfinance-based options_free module when no key is set)."""
    try:
        from market_data import _is_market_hours
        if not _is_market_hours():
            # Option chains are stale outside RTH (last-quoted OI/volume,
            # not live) — this poller ran every 5 min around the clock
            # during the awake-but-closed windows (05:00-09:30, 16:00-19:00)
            # for no signal value.
            log.debug("poll_options_flow: market closed, skipping")
            return

        import os
        implied = None
        # The same test as ingestion.options_flow: an empty key used to take
        # the paid path here, turning the implied-move shadow off (audit
        # 2026-11-07 05:07 #6).
        from ingestion.options_flow import _KEY_CONFIGURED as _uw_key_configured
        if not _uw_key_configured:
            from ingestion.options_free import get_all_flow_summaries
            log.info("UNUSUAL_WHALES_API_KEY not configured — using free yfinance options proxy")
            implied = {}       # log-only implied-move shadow, from the same chains
        else:
            from ingestion.options_flow import get_all_flow_summaries
            global _UW_SHADOW_OFF_WARNED
            if not _UW_SHADOW_OFF_WARNED:
                # The implied-move shadow only runs on the free path
                # (audit 2026-11-07 19:07 #4): say so once per process.
                log.warning("poll_options_flow: Unusual Whales key set, implied-move shadow is off")
                _UW_SHADOW_OFF_WARNED = True

        import db
        from datetime import date

        summaries = (get_all_flow_summaries(implied_sink=implied) if implied is not None
                     else get_all_flow_summaries())
        unusual_count = 0
        for ticker, flow in summaries.items():
            if flow.get("unusual"):
                # "Unusual" (OI concentration) is persistent state, not a
                # one-off event — without this dedup the same ticker was
                # dispatched to the full 72B pipeline every 5 minutes,
                # indefinitely. One analysis per ticker per day is the right
                # cadence; this was the single biggest LLM-cost bug found.
                seen_key = f"{ticker}_{date.today().isoformat()}"
                if db.is_seen("options_flow_dispatch", seen_key):
                    continue
                unusual_count += 1
                event = {
                    "source": "options",
                    "ticker": ticker,
                    "title":  f"Unusual options activity: {ticker}",
                    "text":   flow["summary"],
                }
                _dispatch_event(event)
                db.mark_seen("options_flow_dispatch", seen_key)
        # After the dispatch, so the log-only shadow (and its extra chain
        # reads) can't delay an unusual-flow event (professor 68f).
        if implied:
            _log_implied_move_shadow(implied)
        _heartbeat_ok("options_flow", unusual_count)
    except Exception as e:
        log.error(f"poll_options_flow failed: {e}")
        _heartbeat_fail("options_flow", str(e))
        raise self.retry(exc=e, countdown=60)


def _log_would_reassess(live_vix: float) -> None:
    """Log-only (audit A1031-1453-2): the intraday VIX-shock reassessment is
    dead code (should_reassess reads a process cache the ingestion worker
    never fills). Record when it would have fired: live ^VIX more than 5
    points (should_reassess's threshold) from the newest overall regime row.
    One activity_feed row per stored regime row. Market data only."""
    try:
        import math
        import db
        from config import TRADING_ENV
        if not math.isfinite(live_vix):
            return
        row = db.get_latest_regime()
        if not row or not str(row.get("regime_source", "overall")).startswith("overall"):
            return
        stored = ((row.get("signals_json") or {}).get("volatility") or {}).get("vix")
        if stored is None or abs(live_vix - float(stored)) <= 5:
            return
        row_at = str(row.get("timestamp"))
        key = f"would_reassess_logged_{TRADING_ENV}"
        if db.get_state(key, "") == row_at:
            return
        written = db.log_activity("regime_shadow", "", f"would reassess: live VIX {live_vix:.1f} vs "
                                  f"{float(stored):.1f} at the last regime row", "alert",
                                  {"would_reassess": True, "live_vix": round(live_vix, 2),
                                   "stored_vix": round(float(stored), 2),
                                   "delta": round(live_vix - float(stored), 2),
                                   "regime": row.get("regime"), "regime_row_at": row_at})
        # The key only after the row is written: set first, a failed write
        # (log_activity swallows errors) marked the row logged and lost it.
        if written:
            db.set_state(key, row_at)
    except Exception as e:
        log.debug(f"would_reassess log failed: {e}")


@app.task(name="tasks.record_minute_bars")
def record_minute_bars(run=None) -> str:
    """Record only (MINUTE_BARS_ENABLED): scripts/minute_bars_daily.py in its
    own process. One activity_feed row (stage daily_record) when a file was
    added or the run failed. Returns the status. Never raises."""
    try:
        import config
        if not getattr(config, "MINUTE_BARS_ENABLED", False):
            return "off"
        import subprocess
        import daily_records
        import db
        from config import TRADING_ENV
        r = daily_records.run_minute_bars(config.MINUTE_BARS_DIR, run or subprocess.run)
        if r["status"] == "failed":
            log.warning(f"minute bars failed: rc={r['rc']} {r['error']}")
        if r["status"] in ("recorded", "failed"):
            db.log_activity("daily_record", "", f"daily record minute_bars: {r['status']}, "
                            f"{len(r['days'])} day(s)", "neutral", {**r, "env": TRADING_ENV})
        return r["status"]
    except Exception as e:
        log.warning(f"minute bars failed: {type(e).__name__}")
        return "failed"


@app.task(name="tasks.record_input_times")
def record_input_times(now=None) -> int:
    """Record only (INPUT_TIME_CHECK_ENABLED): one activity_feed row, stage
    input_time_check, over today's (New York) stored analyst prompts
    (input_times.summarize). A late input is also logged as a warning. Dedup
    by shadow_key {env}:{date}; verdicts after this run fall in no day's row,
    which "to_id" shows. Returns verdicts checked. Never raises."""
    try:
        import config
        if not getattr(config, "INPUT_TIME_CHECK_ENABLED", False):
            return 0
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        import db
        import input_times
        from config import TRADING_ENV
        ny = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
        day = ny.date().isoformat()
        key = f"{TRADING_ENV}:{day}"
        done = db.get_activity_shadow_keys("input_time_check")
        if done is None or key in done:
            return 0
        since, last, rows = ny.replace(hour=0, minute=0, second=0, microsecond=0), 0, []
        for _ in range(30):
            page = db.get_verdict_prompts(last, since)
            if page is None:
                log.warning(f"input time check {day} skipped: a prompt read failed")
                return 0
            rows += page
            if len(page) < 100:
                break
            last = page[-1][0]
        if not rows:
            return 0
        rec = input_times.summarize(rows)
        if rec["n_late"]:
            log.warning(f"input time check {day}: {rec['n_late']} verdict(s) read an input dated after "
                        f"the brief: {rec['late'][:5]}")
        extra = {"check_date": day, "shadow_key": key, "env": TRADING_ENV,
                 "from_id": rows[0][0], "to_id": rows[-1][0], **rec}
        msg = f"input time check {day}: {rec['n']} verdicts, {rec['n_late']} with a late input"
        return rec["n"] if db.log_activity("input_time_check", "", msg, "neutral", extra) else 0
    except Exception as e:
        log.warning(f"input time check failed: {type(e).__name__}")
        return 0


@app.task(name="tasks.record_watchlist_snapshot")
def record_watchlist_snapshot(now=None) -> int:
    """Record only (WATCHLIST_SNAPSHOT_ENABLED): one activity_feed row, stage
    watchlist_snapshot, for today's knowledge/watchlist.md: its SHA-256, the
    parsed tickers with role and tier, and the ticker rows that didn't parse
    (those names are outside the universe). Dedup by shadow_key
    {env}:{date}:{sha12}, so a mid-day edit adds a second row. Returns rows
    written. Never raises."""
    try:
        import config
        if not getattr(config, "WATCHLIST_SNAPSHOT_ENABLED", False):
            return 0
        import hashlib
        import re
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        import db
        import knowledge_loader
        from config import TRADING_ENV
        now = now or datetime.now(timezone.utc)
        day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        text = knowledge_loader._read("watchlist.md")
        sha = hashlib.sha256(text.encode()).hexdigest()
        # Re-parsed from the file: load_watchlist keeps this process's first
        # read, which is what the workers act on until a restart.
        names = knowledge_loader.load_watchlist.__wrapped__()
        if not names:
            log.warning("watchlist snapshot skipped: no ticker parsed")
            return 0
        key = f"{TRADING_ENV}:{day}:{sha[:12]}"
        done = db.get_activity_shadow_keys("watchlist_snapshot")
        if done is None or key in done:
            return 0
        listed = set(re.findall(r"^\|\s*([A-Z]{1,6})\s*\|", text, re.M))
        extra = {"snapshot_date": day, "shadow_key": key, "env": TRADING_ENV,
                 "taken_at": now.isoformat(), "file_sha256": sha, "n": len(names),
                 "tickers": {t: [e["role"], e["tier"]] for t, e in sorted(names.items())},
                 "rows_not_parsed": sorted(listed - set(names)),
                 "in_use_matches_file": knowledge_loader.load_watchlist() == names}
        msg = f"watchlist snapshot {day}: {len(names)} names, file {sha[:12]}"
        return 1 if db.log_activity("watchlist_snapshot", "", msg, "neutral", extra) else 0
    except Exception as e:
        log.warning(f"watchlist snapshot failed: {type(e).__name__}")
        return 0


@app.task(name="tasks.record_daily_snapshots")
def record_daily_snapshots(now=None, run=None) -> dict:
    """Record only (DAILY_RECORDS_ENABLED): run daily_records' two scripts,
    each in its own process, for today if today is a trading day and not in
    the file yet. One activity_feed row (stage daily_record) per script that
    ran, with counts and an error class only. No broker call, order or
    message. Returns {record: status}. Never raises."""
    try:
        import config
        if not getattr(config, "DAILY_RECORDS_ENABLED", False):
            return {}
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        import subprocess
        import daily_records
        import db
        from config import TRADING_ENV
        from market_calendar import NYSE_HOLIDAYS
        day = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York")).date()
        if day.weekday() >= 5 or day in NYSE_HOLIDAYS:
            return {}
        out = {}
        for r in daily_records.run_all(day, config.DAILY_TRADEABLE_CSV, config.DAILY_NONFINITE_LOG,
                                       run or subprocess.run):
            out[r["record"]] = r["status"]
            if r["status"] not in ("recorded", "failed"):
                continue
            if r["status"] == "failed":
                log.warning(f"daily record {r['record']} {day} failed: rc={r['rc']} {r['error']}")
            db.log_activity("daily_record", "", f"daily record {r['record']} {day}: {r['status']}, "
                            f"{r['rows']} row(s)", "neutral", {**r, "env": TRADING_ENV})
        return out
    except Exception as e:
        log.warning(f"daily records failed: {type(e).__name__}")
        return {}


@app.task(name="tasks.cache_live_vix")
def cache_live_vix():
    """Log-only input: fetch live ^VIX (get_intraday_vix) on this task's own
    thread and keep it in Redis (agents.analyst.VIX_LIVE_KEY, 15 min expiry)
    as {"vix", "at", "error"}; a non-finite or non-positive value is stored
    as None with error non_finite. A failed fetch (any error) does not write
    over a good value under 900 s old: that value is kept with its own "at",
    plus "error" and "fetch_failed_at" (this failure's time), so one failed
    fetch no longer blanks it (roadmap 04em #5). With no such value the
    record is {"vix": None, ...} as before; the next good fetch writes a
    clean record. Never raises."""
    import json
    import math
    from datetime import datetime, timezone
    try:
        import redis
        from agents.analyst import VIX_LIVE_KEY
        from agents.market_regime import get_intraday_vix
        vix, err = None, None
        try:
            v = get_intraday_vix()
            vix = float(v) if v is not None else None
            if vix is not None and (not math.isfinite(vix) or vix <= 0):
                vix, err = None, "non_finite"
            elif vix is None:
                err = "none"
        except Exception as e:
            err = type(e).__name__
        now = datetime.now(timezone.utc)
        rec = {"vix": vix, "at": now.isoformat(), "error": err}
        try:
            from ingestion import source_health
            source_health.note("yfinance_vix", source_health.ERROR if err else source_health.OK)
        except Exception:
            pass
        client = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                                      socket_timeout=2, socket_connect_timeout=2)
        keep_s = 900
        if err:
            try:
                prev = json.loads(client.get(VIX_LIVE_KEY))
                pv = float(prev["vix"]) if prev.get("vix") is not None else None
                age = (now - datetime.fromisoformat(prev["at"])).total_seconds()
                if pv is not None and math.isfinite(pv) and pv > 0 and 0 <= age < keep_s:
                    rec = {"vix": pv, "at": prev["at"], "error": err, "fetch_failed_at": rec["at"]}
            except Exception:
                pass                     # no key, or not a usable record: write this one
        client.set(VIX_LIVE_KEY, json.dumps(rec), ex=keep_s)
        return rec
    except Exception as e:
        log.warning(f"cache_live_vix failed: {e}")
        return None


@app.task(name="tasks.record_macro_print_reaction")
def record_macro_print_reaction():
    """Record only (roadmap 04gx): see ingestion/macro_reaction.py. Never raises."""
    try:
        from ingestion import macro_reaction
        macro_reaction.record()
    except Exception as e:
        log.warning(f"record_macro_print_reaction failed: {type(e).__name__}")


@app.task(name="tasks.record_macro_print_outcome")
def record_macro_print_outcome(only_if_incomplete=False):
    """Record only (roadmap 04gw): see ingestion/macro_outcome.py. Never raises."""
    try:
        from ingestion import macro_outcome
        macro_outcome.record(only_if_incomplete=only_if_incomplete)
    except Exception as e:
        log.warning(f"record_macro_print_outcome failed: {type(e).__name__}")


@app.task(name="tasks.poll_macro", bind=True, max_retries=3)
def poll_macro(self):
    """Fetches macro snapshot, stores in vector memory, and triggers intraday regime reassessment if VIX spikes."""
    try:
        from ingestion.macro import get_macro_summary_text, get_macro_snapshot
        import vector_store
        from datetime import datetime, timezone

        snap    = get_macro_snapshot()
        summary = get_macro_summary_text()
        vector_store.store(
            collection="macro",
            doc_id=f"macro_{datetime.now(timezone.utc).strftime('%Y%m%d_%H')}",
            text=summary,
            metadata={"type": "macro_snapshot"},
        )
        # Cache for context_engine's brief builder — it was calling
        # get_macro_summary_text() itself on every single brief (10 FRED
        # HTTP requests per brief; a 5-candidate scan run made 50 FRED
        # calls). This runs hourly already; the brief just needs to read it.
        import db
        db.set_state("macro_summary_text", summary)
        db.set_state("macro_summary_at", datetime.now(timezone.utc).isoformat())
        log.info("Macro snapshot stored.")

        # Reassess regime if macro conditions changed significantly.
        # Uses live ^VIX (yfinance), not FRED's VIXCLS — FRED is end-of-day
        # and lags a full session, which defeats the point of an "intraday"
        # reassessment trigger (it would just compare yesterday to itself).
        try:
            from agents.market_regime import should_reassess, assess_regime, get_intraday_vix
            vix = get_intraday_vix()
            if vix:
                _log_would_reassess(vix)
            if vix and should_reassess(vix):
                log.info(f"Intraday VIX shift detected ({vix:.1f}) — reassessing market regime")
                assess_regime()
        except Exception as e:
            log.debug(f"Intraday regime check skipped: {e}")

        _heartbeat_ok("macro", 1)
    except Exception as e:
        log.error(f"poll_macro failed: {e}")
        _heartbeat_fail("macro", str(e))
        raise self.retry(exc=e, countdown=120)


@app.task(name="tasks.poll_arxiv", bind=True, max_retries=3)
def poll_arxiv(self):
    """Fetches new quantum/AI papers from arXiv and stores in vector memory.
    Also checks each paper for non-watchlist S&P 500 company mentions --
    see arxiv_watcher.link_paper_to_tickers's docstring for why."""
    try:
        from ingestion.arxiv_watcher import poll_once, link_paper_to_tickers
        from ingestion.sp500_universe import get_sp500_constituents
        import vector_store
        import db

        papers = poll_once()
        log.info(f"arXiv: {len(papers)} new paper(s)")
        constituents = get_sp500_constituents()
        for paper in papers:
            vector_store.store_arxiv(paper)
            for ticker, company in link_paper_to_tickers(paper):
                gics_sector = constituents.get(ticker, {}).get("gics_sector")
                db.log_watchlist_candidate(
                    ticker=ticker, gics_sector=gics_sector,
                    movement_score=0, thesis_match_score=15, composite_score=15,
                    matched_thesis=None,
                    notes=f"arXiv mention: \"{paper['title'][:100]}\" ({paper['url']})",
                )
                log.info(f"arXiv candidate signal: {company} ({ticker}) mentioned in {paper['title'][:60]}")
        _heartbeat_ok("arxiv", len(papers))
    except Exception as e:
        log.error(f"poll_arxiv failed: {e}")
        _heartbeat_fail("arxiv", str(e))
        raise self.retry(exc=e, countdown=300)


@app.task(name="tasks.poll_congressional", bind=True, max_retries=3)
def poll_congressional(self):
    """Polls congressional trading data and processes high-conviction trades."""
    try:
        from ingestion.congressional import poll_once

        trades = poll_once()
        log.info(f"Congressional: {len(trades)} new trade(s)")
        for trade in trades:
            seen_key = trade.pop("_seen_key", None)
            # Only send large purchases through the full pipeline
            if trade.get("side", "").upper() == "PURCHASE":
                if seen_key:
                    trade["_seen_key"] = seen_key
                _dispatch_event(trade, seen_source="congressional")
            else:
                import vector_store
                vector_store.store(
                    collection="congressional",
                    doc_id=f"cong_{trade.get('ticker')}_{trade.get('date')}_{trade.get('representative','')}",
                    text=trade["text"],
                    metadata={"ticker": trade["ticker"], "side": trade.get("side", "")},
                )
                if seen_key:
                    import db
                    db.mark_seen("congressional", seen_key)
        _heartbeat_ok("congressional", len(trades))
    except Exception as e:
        log.error(f"poll_congressional failed: {e}")
        _heartbeat_fail("congressional", str(e))
        raise self.retry(exc=e, countdown=300)


@app.task(name="tasks.poll_insider", bind=True, max_retries=3)
def poll_insider(self):
    """
    Polls Form 4 insider filings. insider.poll_once() now only returns
    filings containing an actual open-market purchase (transaction code "P"),
    so every result here is a genuine buy signal and goes through the full
    analyst pipeline like EDGAR filings and congressional purchases.
    """
    try:
        from ingestion.insider import poll_once, LAST_PASS

        filings = poll_once()
        log.info(f"Insider: {len(filings)} new open-market buy filing(s)")
        for filing in filings:
            # insider.py's own is_seen/mark_seen use source="insider", but
            # each filing's payload carries source="sec_form4" (what the LLM
            # sees) — must pass the dedup source explicitly or _dispatch_event
            # would default to the wrong one and the is_seen check would
            # never match what gets marked.
            _dispatch_event(filing, seen_source="insider")
        # As poll_edgar: a pass where no ticker succeeded is a failure, and
        # one skipped during the SEC 429 backoff records neither.
        if LAST_PASS.get("backoff_skip"):
            pass
        elif LAST_PASS.get("poll_failed"):
            _heartbeat_fail("insider", f"{LAST_PASS.get('ok', 0)} of {LAST_PASS.get('tickers', 0)} "
                                       f"tickers ok ({LAST_PASS.get('aborted') or 'full pass'})")
        else:
            _heartbeat_ok("insider", len(filings))
    except Exception as e:
        log.error(f"poll_insider failed: {e}")
        _heartbeat_fail("insider", str(e))
        raise self.retry(exc=e, countdown=120)


@app.task(name="tasks.poll_analyst_ratings", bind=True, max_retries=3)
def poll_analyst_ratings(self):
    """Polls free analyst upgrade/downgrade + price-target data (yfinance)
    for the watchlist -- see ingestion/analyst_ratings.py's docstring."""
    try:
        from ingestion.analyst_ratings import poll_once

        items = poll_once()
        log.info(f"Analyst ratings: {len(items)} new item(s)")
        for item in items:
            _dispatch_event(item)
        _heartbeat_ok("analyst_ratings", len(items))
    except Exception as e:
        log.error(f"poll_analyst_ratings failed: {e}")
        _heartbeat_fail("analyst_ratings", str(e))
        raise self.retry(exc=e, countdown=300)


def _log_news_dispatch_timing(items, fetched_at: dict, dispatched_at: dict | None = None) -> None:
    """Record only (audit 2026-12-06 09:23 #2c): one activity row (stage
    news_dispatch_timing) per news poll with items, saying how long each
    ticker's items waited between its own fetch and their dispatch. Without
    dispatched_at that is the batch dispatch (poll_once returns only after
    the whole watchlist loop); with it (config
    NEWS_PER_TICKER_DISPATCH_ENABLED), each ticker's own dispatch time
    (ISO), a ticker absent from it being dispatched with the batch. Per
    ticker with items: n, fetched_at, wait_s, per_ticker. Counts and seconds
    only. Never raises."""
    try:
        import db
        from datetime import datetime, timezone
        if not items:
            return
        now = datetime.now(timezone.utc)
        per: dict = {}
        for it in items:
            t = str((it or {}).get("ticker") or "")
            per.setdefault(t, {"n": 0, "fetched_at": (fetched_at or {}).get(t), "wait_s": None,
                               "per_ticker": bool(dispatched_at and t in dispatched_at)})
            per[t]["n"] += 1
        for t, rec in per.items():
            try:
                sent = (datetime.fromisoformat(dispatched_at[t]) if rec["per_ticker"] else now)
                rec["wait_s"] = round((sent - datetime.fromisoformat(rec["fetched_at"]))
                                      .total_seconds(), 1)
            except Exception:
                pass
        waits = [r["wait_s"] for r in per.values() if r["wait_s"] is not None]
        mx = max(waits) if waits else None
        db.log_activity_queued(
            "news_dispatch_timing", "",
            f"news: {len(items)} item(s) from {len(per)} ticker(s) dispatched"
            + (f", longest wait after fetch {mx:g}s" if mx is not None else ""),
            "neutral", {"dispatched_at": now.isoformat(), "n_items": len(items),
                        "max_wait_s": mx, "tickers": per})
    except Exception as e:
        log.warning(f"news dispatch timing record failed: {e}")


# A pass normally takes 7-8 min; one ran 1021.9 s through a network outage
# on 12-07 (audit 2026-12-07 11:23 #4), and with the ingestion pool's 4
# forks the next pass started beside it. The fetch deadline below ends
# fetching early and dispatches what was fetched; the soft limit is the
# backstop (news.py re-raises it through its broad excepts). Items are
# marked seen only when dispatched, so anything not dispatched is fetched
# again.
_POLL_NEWS_SOFT_LIMIT_S = 840
# poll_once stops fetching new tickers after this, leaving time to dispatch
# what it has before the soft limit (audit 2026-12-07 13:23 #1).
_POLL_NEWS_FETCH_DEADLINE_S = 720


@app.task(name="tasks.poll_news", bind=True, max_retries=3,
          soft_time_limit=_POLL_NEWS_SOFT_LIMIT_S, time_limit=_POLL_NEWS_SOFT_LIMIT_S + 45)
def poll_news(self):
    """Polls free news sources (yfinance + Google News RSS) for the watchlist."""
    try:
        from ingestion.news import poll_once
        from ingestion.company_photos import get_fallback_image
        from knowledge_loader import load_watchlist
        import db

        import config
        from datetime import datetime, timezone
        watchlist = load_watchlist()
        sent_ids, dispatched_at = set(), {}

        def _send(item):
            # Logged for the public research site's News section regardless
            # of the screener's trade-relevance verdict below -- a reader
            # wants every headline Yahoo/Google published, not just the
            # subset judged worth a 72B trading analysis. Every headline
            # gets a photo: the article's own thumbnail if yfinance
            # provided one, otherwise a company-related fallback (Google
            # News RSS items never carry one at all).
            ticker = item.get("ticker", "")
            image_url = item.get("image_url")
            if not image_url:
                company = watchlist.get(ticker, {}).get("company", ticker)
                try:
                    image_url = get_fallback_image(ticker, company)
                except Exception as e:
                    log.debug(f"[{ticker}] fallback image lookup failed: {e}")
            try:
                db.log_news_item(ticker, item.get("title", ""), item.get("url", ""), image_url)
            except Exception as e:
                log.debug(f"log_news_item failed: {e}")
            _dispatch_event(item)
            sent_ids.add(id(item))

        def _on_ticker(ticker, fresh):
            for item in fresh:
                _send(item)
            dispatched_at[ticker] = datetime.now(timezone.utc).isoformat()

        per_ticker = bool(getattr(config, "NEWS_PER_TICKER_DISPATCH_ENABLED", False))
        dl = _POLL_NEWS_FETCH_DEADLINE_S
        held = _held_tickers()   # fetched first, so a cut pass never skips them
        items = (poll_once(on_ticker=_on_ticker, deadline_s=dl, first=held) if per_ticker
                 else poll_once(deadline_s=dl, first=held))
        log.info(f"News: {len(items)} new item(s)"
                 + (f", {len(sent_ids)} dispatched per ticker" if per_ticker else ""))
        from ingestion import news as _news
        _log_ingest_coverage("news", {
            "cap_hits": {k: sorted(v) for k, v in _news._CAP_HITS.items()},
            "aged_out_n": sum(_news._AGED_OUT.values()),
            "aged_out": dict(sorted(_news._AGED_OUT.items()))},
            change_key=frozenset(_news._AGED_OUT), always=bool(_news._CAP_HITS))
        for item in items:
            if id(item) not in sent_ids:
                _send(item)
        _log_news_dispatch_timing(items, _news._FETCHED_AT,
                                  dispatched_at if per_ticker else None)
        _heartbeat_ok("news", len(items))
    except SoftTimeLimitExceeded:
        # No retry: the next scheduled pass starts within a minute or so.
        log.error(f"poll_news ran past {_POLL_NEWS_SOFT_LIMIT_S} s and was stopped; "
                  f"the next pass picks up what this one didn't dispatch")
        _heartbeat_fail("news", f"soft time limit {_POLL_NEWS_SOFT_LIMIT_S} s")
    except Exception as e:
        log.error(f"poll_news failed: {e}")
        _heartbeat_fail("news", str(e))
        raise self.retry(exc=e, countdown=120)


_PENDING_FILL_MARKER_TTL_S = 200 * 86400   # longer than any plan horizon (180 d)
# Calendar days before analyst's prune that an expired entry whose bars
# never reach its expiry is logged anyway (window_complete false). The prune
# can first drop an entry on expires + _PENDING_PRUNE_GRACE_DAYS + 1 (15),
# so the fallback is eligible from expires + 7. The checker runs only on
# weekdays, after a successful price refresh, so that leaves at least 4
# weekday runs before the prune.
_PENDING_EXPIRED_SLACK_DAYS = 7


def _check_pending_entries(today=None) -> int:
    """Log-only (audit 2026-11-02 19:27 #2, roadmap 01(c)): for each pending
    shadow entry the analyst recorded (agents.analyst._pending_entry_shadow,
    system_state pending_entries_shadow_<env>), check the daily bars
    refresh_price_history just stored, from the session after the verdict
    to the entry's expiry. The first bar that meets a level (low at or
    under an at_or_below level, high at or over an at_or_above one, the
    close at or over add_trigger) writes one activity_feed row, stage
    entry_shadow, would_fill. Each row also keeps the first touch date,
    the first close date and in_zone_at_verdict per level, so either fill
    test can be counted later. An entry past
    its expiry writes one expired row: would_fill true when any level
    filled, plus bars_in_window, last_bar_date and expired_no_data (no
    bars at all, so missing data rather than a miss) and window_complete.
    The expired row waits until the cache holds a bar on or after the
    expiry, so a late last bar can't be logged as a miss; an entry whose
    bars never get there is logged with window_complete false before its
    prune, as is an entry whose expires can't be parsed. Known
    disagreement: a fill row can still arrive after such an incomplete
    row, whose filled_kinds is then empty; window_complete false marks the
    expired row as not final on fills. Reads the DB cache only: no
    broker or network call. Nothing is queued or traded. Never raises."""
    try:
        import json
        from datetime import date, datetime, timedelta
        from zoneinfo import ZoneInfo
        import db
        import stop_lock
        from config import TRADING_ENV
        from agents.analyst import _PENDING_ENTRIES_KEY, _PENDING_PRUNE_GRACE_DAYS, shadow_versions
        book = json.loads(db.get_state(_PENDING_ENTRIES_KEY.format(env=TRADING_ENV), "") or "{}")
        if not isinstance(book, dict) or not book:
            return 0
        today = (today or datetime.now(ZoneInfo("America/New_York")).date()).isoformat()
        bars = db.get_price_history_bulk(sorted(book), days=260)
        r = stop_lock._redis()
        # Rows already in activity_feed, by shadow_key: survives a Redis
        # flush (professor m267). None (read failed): the Redis markers alone.
        done = db.get_activity_shadow_keys("entry_shadow")
        logged = 0
        for ticker, e in book.items():
            try:
                if e.get("expires") in (None, "", "None"):
                    continue           # no expiry: never recorded since the review fix; skip old ones
                start, expires = str(e["et_date"]), str(e["expires"])
                ident = f"{TRADING_ENV}:{ticker}:{e.get('signal_id') or e.get('at')}"
                window = [b for b in bars.get(ticker, []) if start < b["date"] <= min(expires, today)]
                base = {"verdict_signal_id": e.get("signal_id"), "verdict_et_date": start,
                        "verdict_price": e.get("price"), "trigger": e.get("trigger"),
                        "model_action": e.get("model_action"), "conviction": e.get("conviction"),
                        "expires": expires, **shadow_versions()}
                # Verdicts after this one that recorded no entry of their own
                # (professor m269); a fill row keeps those on or before its date.
                later = [v for v in (e.get("later_verdicts") or []) if isinstance(v, dict)]
                filled = []
                outcomes = {}
                for kind, lv in (e.get("levels") or {}).items():
                    level, below = float(lv["level"]), lv.get("side") == "at_or_below"
                    # The bar field a level fills on: the level's own, else
                    # the intraday low/high, but a close for add_trigger, as
                    # compile_plan defines it (professor M208).
                    field = lv.get("price_field") or (
                        "close" if kind == "add_trigger" else ("low" if below else "high"))
                    touch_f = "low" if below else "high"

                    def first(f):
                        return next((b for b in window
                                     if (b[f] <= level if below else b[f] >= level)), None)
                    touch, close_hit = first(touch_f), first("close")
                    in_zone = lv.get("in_zone_at_verdict")
                    if in_zone is None and e.get("price") is not None:
                        in_zone = (float(e["price"]) <= level if below
                                   else float(e["price"]) >= level)
                    # Both fill tests are kept, so either can be counted later.
                    outcomes[kind] = {"level": level, "side": lv.get("side"), "price_field": field,
                                      "in_zone_at_verdict": in_zone,
                                      "first_touch_date": touch["date"] if touch else None,
                                      "first_close_date": close_hit["date"] if close_hit else None}
                    hit = close_hit if field == "close" else first(field)
                    if hit is None:
                        continue
                    filled.append(kind)
                    marker = f"helios:pending_fill:{ident}:{kind}"
                    if done is not None and f"{ident}:{kind}" in done:
                        continue
                    if not r.set(marker, "1", nx=True, ex=_PENDING_FILL_MARKER_TTL_S):
                        continue
                    if field == "close":
                        est = hit["close"]
                    else:
                        est = min(level, hit["open"]) if below else max(level, hit["open"])
                    ok = db.log_activity(
                        "entry_shadow", ticker,
                        f"would fill: {kind} ${level:.2f} {'closed past' if field == 'close' else 'touched'} "
                        f"{hit['date']} (verdict {start}, {e.get('trigger')})", "neutral",
                        {**base, "would_fill": True, "kind": kind, "side": lv.get("side"),
                         "level": level, "fill_date": hit["date"], "fill_price_est": round(est, 4),
                         "bars_to_fill": window.index(hit) + 1, "price_field": field,
                         "in_zone_at_verdict": in_zone,
                         "fill_bar": {k: hit.get(k) for k in ("open", "high", "low", "close")},
                         "first_touch_date": outcomes[kind]["first_touch_date"],
                         "first_close_date": outcomes[kind]["first_close_date"],
                         "shadow_key": f"{ident}:{kind}",
                         "later_verdicts": [v for v in later
                                            if str(v.get("et_date") or "") <= hit["date"]]})
                    if ok:
                        logged += 1
                    else:
                        r.delete(marker)       # a failed write retries on the next run
                # The window is complete once the cache holds a bar dated on
                # or after the expiry (professor M216): a bar after it covers
                # an expiry on a weekend or holiday. Until then the row stays
                # pending and the next run re-reads the bars. An entry whose
                # bars never arrive still gets one row, window_complete
                # false, before analyst prunes it from the book.
                try:
                    exp_day = date.fromisoformat(expires)
                except ValueError:
                    exp_day = None     # unreadable: no date to wait for, log it now
                complete = exp_day is not None and any(
                    b["date"] >= expires for b in bars.get(ticker, []))
                if exp_day is None:
                    final = True
                elif today > expires and not complete:
                    last_chance = (exp_day + timedelta(
                        days=_PENDING_PRUNE_GRACE_DAYS - _PENDING_EXPIRED_SLACK_DAYS)).isoformat()
                    final = today >= last_chance
                else:
                    final = today > expires
                if final:
                    marker = f"helios:pending_fill:{ident}:expired"
                    if (done is None or f"{ident}:expired" not in done) and \
                            r.set(marker, "1", nx=True, ex=_PENDING_FILL_MARKER_TTL_S):
                        # would_fill says whether any level filled in the
                        # window; an empty window is missing data, not a
                        # miss (professor M207).
                        no_data = not window
                        if db.log_activity(
                                "entry_shadow", ticker, f"pending entry expired {expires} "
                                f"(filled: {', '.join(filled) or 'none'}"
                                f"{'; no bars in the window' if no_data else ''})", "neutral",
                                {**base, "would_fill": bool(filled), "expired": True,
                                 "filled_kinds": filled, "kinds": sorted(e.get("levels") or {}),
                                 "bars_in_window": len(window),
                                 "last_bar_date": window[-1]["date"] if window else None,
                                 "expired_no_data": no_data, "window_complete": complete,
                                 "level_outcomes": outcomes,
                                 "shadow_key": f"{ident}:expired",
                                 "later_verdicts": later}):
                            logged += 1
                        else:
                            r.delete(marker)
            except Exception as ex:
                log.debug(f"[{ticker}] pending entry check failed: {ex}")
        return logged
    except Exception as e:
        log.debug(f"pending entries check failed: {e}")
        return 0


def _check_tranche2_shadow(today=None) -> int:
    """Log-only: size_position buys a 55% first tranche (initial_entry_pct)
    and nothing ever schedules the rest. For each held position (fresh
    portfolio snapshot) whose newest open trade_outcomes row points at an
    approval whose risk_json.plan_compiled has an add_trigger (compile_plan:
    a close above t1's band), check the latest cached daily close. A close
    at or over add_trigger writes one activity_feed row, stage
    tranche2_shadow, with the raw facts: the close, by how much it cleared
    the level, held shares, the recorded first-tranche fraction and what
    the rest of the recorded full size would buy at the entry price. A
    position sized in one go (initial_entry_pct 1.0) is skipped. At most
    one row per approval (shadow_key plus a Redis NX marker; the DB keys
    alone when Redis is down). The first failed write stops the run. Whether
    a cross counts as confirmation is not decided here. Reads the snapshot,
    the approval and the price cache only: no broker call. Nothing is
    queued, sized or traded. Never raises."""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import db
        import stop_lock
        from config import TRADING_ENV
        from agents.analyst import shadow_versions
        positions = _snapshot_positions_or_none(15)
        if not positions:
            if positions is None:
                log.warning("tranche2 shadow: no fresh portfolio snapshot; skipped")
            return 0
        held = {}
        for t, p in positions.items():
            try:
                qty = float((p or {}).get("qty") or 0)
            except (TypeError, ValueError, AttributeError):
                continue
            if qty > 0:
                held[t.upper()] = qty
        if not held:
            return 0
        # Newest open outcome per held ticker: the plan currently in force.
        newest = {}
        for o in db.get_open_outcomes():
            t = (o.get("ticker") or "").upper()
            if t in held and o.get("approval_id") and (
                    t not in newest or str(o.get("entry_date")) >= str(newest[t].get("entry_date"))):
                newest[t] = o
        if not newest:
            return 0
        today = (today or datetime.now(ZoneInfo("America/New_York")).date()).isoformat()
        bars = db.get_price_history_bulk(sorted(newest), days=5)
        done = db.get_activity_shadow_keys("tranche2_shadow")
        try:
            r = stop_lock._redis()
        except Exception:
            r = None              # r.set below then fails over to the DB keys

        def num(v):
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
        logged = 0
        for ticker, o in newest.items():
            try:
                approval = db.get_approval_by_id(int(o["approval_id"])) or {}
                risk = approval.get("risk_json") or {}
                plan = risk.get("plan_compiled") if isinstance(risk, dict) else None
                if not isinstance(plan, dict) or not plan.get("add_trigger"):
                    continue
                add_trigger = float(plan["add_trigger"])
                series = bars.get(ticker) or []
                if not series:
                    continue
                bar = series[-1]
                close = float(bar["close"])
                if close < add_trigger:
                    continue
                ts = approval.get("timestamp")
                if hasattr(ts, "astimezone") and ts.tzinfo is not None and \
                        bar["date"] < ts.astimezone(ZoneInfo("America/New_York")).date().isoformat():
                    continue           # a bar older than the plan: the cache hasn't caught up
                aid = int(approval.get("id") or o["approval_id"])
                key = f"{TRADING_ENV}:{ticker}:a{aid}:tranche2"
                if done is not None and key in done:
                    continue
                init_pct = num(risk.get("initial_entry_pct"))
                rest = round(1 - init_pct, 4) if init_pct is not None else None
                if rest is not None and rest <= 0:
                    continue           # sized in one go (initial_entry_pct 1.0): no second tranche
                full_dollar = num(risk.get("dollar_amount"))
                init_dollar = num(risk.get("initial_dollar"))
                shares_init = num(risk.get("shares_initial"))
                entry = num(o.get("entry_price"))
                # Plain arithmetic at the recorded entry price, whole shares:
                # the recorded full size less what the first tranche spent
                # (initial_dollar, after any cash or risk cap), else the full
                # size in shares less the shares bought.
                t2_shares = None
                if full_dollar and entry and entry > 0:
                    if init_dollar is not None:
                        t2_shares = int((full_dollar - init_dollar) / entry)
                    elif shares_init is not None:
                        t2_shares = int(full_dollar / entry) - int(shares_init)
                marker = f"helios:tranche2_shadow:{key}"
                try:
                    fresh = r.set(marker, "1", nx=True, ex=_PENDING_FILL_MARKER_TTL_S)
                except Exception:
                    fresh, marker = done is not None, None   # Redis down: the DB keys alone
                if not fresh:
                    continue
                prov = (approval.get("analyst_json") or {}).get("provenance")
                sid = prov.get("signal_id") if isinstance(prov, dict) else None
                ok = db.log_activity(
                    "tranche2_shadow", ticker,
                    f"close ${close:.2f} {bar['date']} at or over add_trigger ${add_trigger:.2f} "
                    f"(approval {aid}); second tranche not scheduled", "neutral",
                    {"ticker": ticker, "env": TRADING_ENV, "crossed": True,
                     "add_trigger": add_trigger, "close": close, "close_date": bar["date"],
                     "close_minus_trigger": round(close - add_trigger, 4),
                     "close_over_trigger_pct": round((close - add_trigger) / add_trigger * 100, 4),
                     "bar_is_today": bar["date"] == today,
                     "held_shares": held[ticker],
                     "shares_initial": risk.get("shares_initial"),
                     "initial_entry_pct": init_pct,
                     "full_size_dollar": full_dollar,
                     "initial_dollar": init_dollar,
                     "entry_price": entry,
                     "tranche2_fraction": rest,
                     "tranche2_shares_est": t2_shares,
                     "approval_id": aid, "approval_action": approval.get("action"),
                     "approval_at": ts.isoformat() if hasattr(ts, "isoformat") else ts,
                     "verdict_signal_id": sid,
                     "plan_source": plan.get("source"),
                     "plan_t1": plan.get("t1"),
                     "plan_time_stop": plan.get("time_stop"),
                     "shadow_key": key, **shadow_versions()})
                if ok:
                    logged += 1
                    continue
                if marker:
                    try:
                        r.delete(marker)      # a failed write retries on the next run
                    except Exception:
                        pass
                # The DB is likely down: stop here rather than spill one
                # write per remaining ticker.
                log.warning(f"tranche2 shadow: write failed at {ticker}; stopped after {logged} rows")
                break
            except Exception as ex:
                log.warning(f"[{ticker}] tranche2 shadow failed: {ex}")
        return logged
    except Exception as e:
        log.warning(f"tranche2 shadow failed: {e}")
        return 0


_C6_OUTCOME_HORIZONS = (5, 10, 20)   # trading days
_C6_OUTCOME_EXPIRE_DAYS = 40         # sessions after which an incomplete verdict gets its status
_C6_OUTCOME_LOOKBACK_DAYS = 75       # calendar days of verdict rows re-read each run
_C6_OUTCOME_MARKER_TTL_S = 120 * 86400   # past the lookback plus the 40-session wait
_C6_ACTIONS_TTL_S = 86400                # yfinance splits/dividends cached a day per ticker
_C6_ACTIONS_KEY = "helios:corp_actions:v2:"   # v2: events + raw closes + fetched_at (M320)


_calendar_end_warned = False


def _warn_past_calendar_end(day) -> None:
    """Warn once per process when a session count or check reaches past
    market_calendar.CALENDAR_LAST_YEAR: NYSE_HOLIDAYS lists no holidays
    after it, so those days count as sessions."""
    global _calendar_end_warned
    from market_calendar import CALENDAR_LAST_YEAR
    if _calendar_end_warned or day.year <= CALENDAR_LAST_YEAR:
        return
    _calendar_end_warned = True
    log.warning(f"NYSE holiday calendar ends {CALENDAR_LAST_YEAR}; sessions on or after "
                f"{day.isoformat()} are counted without holidays. Extend "
                f"market_calendar.NYSE_HOLIDAYS")


def _c6_trading_days_after(et_date: str, today: str) -> int:
    """NYSE sessions after et_date up to and including today."""
    from datetime import date, timedelta
    from market_calendar import NYSE_HOLIDAYS
    d, end, n = date.fromisoformat(et_date) + timedelta(days=1), date.fromisoformat(today), 0
    _warn_past_calendar_end(end)
    while d <= end:
        n += d.weekday() < 5 and d not in NYSE_HOLIDAYS
        d += timedelta(days=1)
    return n


def _c6_sessions_after(et_date: str, n: int) -> list[str]:
    """The first n NYSE sessions after et_date, as ISO dates."""
    from datetime import date, timedelta
    from market_calendar import NYSE_HOLIDAYS
    d, out = date.fromisoformat(et_date), []
    while len(out) < n:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in NYSE_HOLIDAYS:
            out.append(d.isoformat())
    _warn_past_calendar_end(d)
    return out


def _c6_corporate_actions(ticker: str, r, cache: dict) -> dict | None:
    """yfinance splits and dividends for a ticker, cached in Redis for a day
    and per run: {"events": [{"date", "kind", "value"}] (kind split: the
    ratio; dividend: per share), "raw_close": {date: Close with
    auto_adjust=False, which yfinance still split-adjusts, so not dividend-
    adjusted only (63d)}, "fetched_at": ISO time of the read}. None when unreadable: the outcome
    row then says unknown, not "none" (professor m602). A year of daily bars
    with actions, unadjusted, 10 s timeout, raising on errors (62p): no bars
    is unknown and not cached, bars with no events has events [] (none
    found). With the split events it gives a fully unadjusted close
    (M320)."""
    if ticker in cache:
        return cache[ticker]
    key = _C6_ACTIONS_KEY + ticker
    out = None
    try:
        hit = r.get(key) if r is not None else None
        if hit:
            out = json.loads(hit)
    except Exception:
        out = None
    if out is None:
        try:
            import yfinance as yf
            acts = yf.Ticker(ticker).history(period="1y", interval="1d", actions=True,
                                             auto_adjust=False, timeout=10, raise_errors=True)
            if acts is None or acts.empty:
                raise ValueError("no bars returned")
            from datetime import datetime, timezone
            out = {"events": [], "raw_close": {},
                   "fetched_at": datetime.now(timezone.utc).isoformat()}
            for ts, row in acts.iterrows():
                d = ts.date().isoformat()
                try:
                    close = float(row.get("Close"))
                    if close == close and close > 0:      # not NaN
                        out["raw_close"][d] = close
                except (TypeError, ValueError):
                    pass
                for col, kind in (("Dividends", "dividend"), ("Stock Splits", "split")):
                    val = float(row.get(col) or 0)
                    if val > 0:
                        out["events"].append({"date": d, "kind": kind, "value": val})
            try:
                if r is not None:
                    r.set(key, json.dumps(out), ex=_C6_ACTIONS_TTL_S)
            except Exception:
                pass
        except Exception as e:
            log.warning(f"[{ticker}] c6 bar outcomes: corporate actions unreadable: {e}")
            out = None
    cache[ticker] = out
    return out


def _check_c6_bar_outcomes(today=None) -> int:
    """Log-only forward outcomes for the c6 bar shadow (agents/c6_shadow.py).
    For each c6_bar_shadow verdict row of the last _C6_OUTCOME_LOOKBACK_DAYS
    days with an entry_ref_price, and each horizon N in
    _C6_OUTCOME_HORIZONS: once the cache holds the bar of the Nth NYSE
    session after the verdict's ET date, one row, stage c6_bar_shadow, kind
    outcome, with that bar's close and its return from entry_ref_price (and
    from the verdict day's close when that bar is cached). The horizon counts
    sessions, not cached bars, so a gap in the cache can't shift it: the row
    carries missing_sessions (sessions up to the horizon with no cached bar)
    and bars_gap (missing_sessions > 0). A horizon whose own session has no
    bar is not logged. Closes are adjusted; see
    the c6_shadow docstring. Each outcome row lists the yfinance splits and
    dividends dated after the verdict day, up to the day the row is written
    (corp_actions_after_verdict; null when unreadable), with
    split_in_window / dividend_in_window for those up to close_date (m602)
    and split/dividend_after_verdict_any for all of them: any of these
    biases return_pct, since the adjusted close is read from a series
    rewritten on each refresh (M320). close_split_adj is yfinance's Close
    (dividends not taken out, splits still are); close_unadjusted multiplies
    back the splits after close_date, and return_pct_unadjusted runs from
    it, both from the same read (corp_actions_fetched_at). A split inside
    the window still breaks the raw-to-raw return (split_in_window). Each verdict also gets one kind outcome_status
    row, so attrition is countable: complete (every horizon logged), no_ref
    (no entry_ref_price), or, _C6_OUTCOME_EXPIRE_DAYS sessions after the
    verdict with horizons missing, missing_bars (some bars cached after the
    verdict, too few) or expired (none). One row per key (shadow_key
    <verdict key>:r<N> / :status, plus a Redis NX marker). The first failed
    write stops the run. A horizon whose bar close is NaN or infinite writes
    one kind outcome row with status "nonfinite" (nonfinite true, close and
    returns None) under <verdict key>:r<N>:nonfinite, and the :r<N> key stays
    unspent, so a repaired bar logs the real row on a later run; at expiry
    with such horizons the outcome_status is "nonfinite" (nonfinite_horizons
    names them). A non-finite verdict-day close or raw (split-adjusted)
    close is left None and listed in the row's nonfinite_fields; a
    non-finite entry_ref_price counts as no_ref. No bar is dropped or
    changed. Reads the DB cache, plus yfinance corporate actions
    (cached a day) for the rows it writes. Never raises."""
    try:
        import math
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import db
        import stop_lock
        from agents.c6_shadow import MARKER_PREFIX, STAGE
        from agents.analyst import shadow_versions
        rows = db.get_activity_rows(STAGE, "verdict", days=_C6_OUTCOME_LOOKBACK_DAYS)
        rows = [v for v in (rows or []) if v.get("shadow_key") and v.get("as_of") and v.get("ticker")]
        import study_hold
        rows, _ = study_hold.scorable(rows, lambda v: v["as_of"])   # study decisions stay unscored
        if not rows:
            return 0
        today = (today or datetime.now(ZoneInfo("America/New_York")).date()).isoformat()
        done = db.get_activity_shadow_keys(STAGE)
        try:
            r = stop_lock._redis()
        except Exception:
            r = None
        bars = db.get_price_history_bulk(sorted({v["ticker"] for v in rows}), days=90)
        logged = 0
        actions_cache: dict = {}

        def write(key, ticker, msg, extra):
            """None when written now, True when already there, False when
            the write failed."""
            if done is not None and key in done:
                return True
            marker = MARKER_PREFIX + key
            try:
                fresh = r.set(marker, "1", nx=True, ex=_C6_OUTCOME_MARKER_TTL_S)
            except Exception:
                fresh, marker = done is not None, None   # Redis down: the DB keys alone
            if not fresh:
                return True
            if db.log_activity(STAGE, ticker, msg, "neutral",
                               {**extra, "shadow_key": key, **shadow_versions()}):
                return None
            if marker:
                try:
                    r.delete(marker)      # a failed write retries on the next run
                except Exception:
                    pass
            return False

        for v in rows:
            ticker = v["ticker"]
            try:
                et_date = datetime.fromisoformat(v["as_of"]).astimezone(
                    ZoneInfo("America/New_York")).date().isoformat()
                base = {"ticker": ticker, "env": v.get("env"), "signal_id": v.get("signal_id"),
                        "verdict_shadow_key": v["shadow_key"], "verdict_et_date": et_date,
                        "would_queue": v.get("would_queue"), "c7_gates": v.get("c7_gates"),
                        "ref_price_source": v.get("ref_price_source")}
                try:
                    ref = float(v.get("entry_ref_price") or 0)
                except (TypeError, ValueError):
                    ref = 0.0
                writes = []
                have = []
                nf_horizons = []
                status = None
                after = []
                if ref <= 0 or not math.isfinite(ref):
                    status = "no_ref"
                else:
                    series = bars.get(ticker) or []
                    after = [b for b in series if b["date"] > et_date]
                    day0 = next((b for b in series if b["date"] == et_date), None)
                    c0 = float(day0["close"]) if day0 else None
                    c0_nf = c0 is not None and not math.isfinite(c0)
                    if c0_nf:
                        c0 = None              # flagged on each row (nonfinite_fields)
                    by_date = {b["date"]: b for b in after}
                    sessions = _c6_sessions_after(et_date, max(_C6_OUTCOME_HORIZONS))
                    for n in _C6_OUTCOME_HORIZONS:
                        bar = by_date.get(sessions[n - 1])
                        if bar is None:
                            continue
                        missing = sum(1 for d in sessions[:n] if d not in by_date)
                        close = float(bar["close"])
                        if not math.isfinite(close):
                            if done is not None and f"{v['shadow_key']}:r{n}" in done:
                                have.append(n)     # the real row is already written
                                continue
                            # Its own key, once; :r<N> stays unspent for a repaired bar.
                            nf_horizons.append(n)
                            writes.append((f"{v['shadow_key']}:r{n}:nonfinite",
                                           f"c6 {v.get('action')} {n}-day return: non-finite close "
                                           f"({bar['date']}; verdict {et_date})",
                                           {**base, "kind": "outcome", "horizon_days": n,
                                            "status": "nonfinite", "nonfinite": True,
                                            "entry_ref_price": ref, "close": None,
                                            "close_date": bar["date"], "return_pct": None,
                                            "missing_sessions": missing, "bars_gap": missing > 0}))
                            continue
                        ca = acts = None
                        if done is None or f"{v['shadow_key']}:r{n}" not in done:
                            ca = _c6_corporate_actions(ticker, r, actions_cache)
                        if ca is not None:
                            acts = [a for a in ca.get("events") or [] if et_date < a["date"] <= today]
                        split_adj = (ca or {}).get("raw_close", {}).get(bar["date"])
                        nf_fields = ["verdict_day_close"] if c0_nf else []
                        try:
                            if split_adj is not None and not math.isfinite(float(split_adj)):
                                split_adj = None
                                nf_fields.append("close_split_adj")
                        except (TypeError, ValueError):
                            pass
                        unadj = None
                        if split_adj:
                            # Un-split: yfinance's Close divides by every split
                            # after the bar up to the read (professor 63d).
                            unadj = split_adj
                            for a in ca.get("events") or []:
                                if a["kind"] == "split" and a["date"] > bar["date"]:
                                    unadj *= float(a["value"])
                        in_win = (None if acts is None else
                                  [a for a in acts if a["date"] <= bar["date"]])
                        writes.append((f"{v['shadow_key']}:r{n}",
                                       f"c6 {v.get('action')} {n}-day return "
                                       f"{(close / ref - 1) * 100:+.2f}% (verdict {et_date})",
                                       {**base, "kind": "outcome", "horizon_days": n,
                                        "entry_ref_price": ref, "close": close,
                                        "close_date": bar["date"],
                                        "return_pct": round((close / ref - 1) * 100, 4),
                                        "verdict_day_close": c0,
                                        "return_from_verdict_close_pct": (
                                            round((close / c0 - 1) * 100, 4) if c0 else None),
                                        "missing_sessions": missing,
                                        "bars_gap": missing > 0,
                                        "corp_actions_after_verdict": acts,
                                        "split_in_window": (None if in_win is None else
                                                            any(a["kind"] == "split" for a in in_win)),
                                        "dividend_in_window": (None if in_win is None else
                                                               any(a["kind"] == "dividend" for a in in_win)),
                                        # Any event after the verdict up to the
                                        # read biases return_pct, in the window
                                        # or not: the adjusted series is
                                        # rewritten on refresh (M320).
                                        "split_after_verdict_any": (None if acts is None else
                                                                    any(a["kind"] == "split" for a in acts)),
                                        "dividend_after_verdict_any": (None if acts is None else
                                                                       any(a["kind"] == "dividend" for a in acts)),
                                        "close_split_adj": split_adj,
                                        "close_unadjusted": (round(unadj, 6) if unadj else None),
                                        "return_pct_unadjusted": (round((unadj / ref - 1) * 100, 4)
                                                                  if unadj else None),
                                        "corp_actions_fetched_at": (ca or {}).get("fetched_at"),
                                        "nonfinite": False,
                                        **({"nonfinite_fields": nf_fields} if nf_fields else {})}))
                        have.append(n)
                    if len(have) == len(_C6_OUTCOME_HORIZONS):
                        status = "complete"
                    elif _c6_trading_days_after(et_date, today) >= _C6_OUTCOME_EXPIRE_DAYS:
                        status = ("nonfinite" if nf_horizons else
                                  "missing_bars" if after else "expired")
                if status:
                    writes.append((f"{v['shadow_key']}:status",
                                   f"c6 {v.get('action')} outcome: {status} (verdict {et_date})",
                                   {**base, "kind": "outcome_status", "status": status,
                                    "horizons_logged": have, "nonfinite_horizons": nf_horizons,
                                    "bars_after_verdict": len(after) if ref > 0 else None}))
                for key, msg, extra in writes:
                    res = write(key, ticker, msg, extra)
                    if res is False:
                        log.warning(f"c6 bar outcomes: write failed at {ticker}; "
                                    f"stopped after {logged} rows")
                        return logged
                    logged += res is None
            except Exception as ex:
                log.warning(f"[{ticker}] c6 bar outcome failed: {ex}")
        return logged
    except Exception as e:
        log.warning(f"c6 bar outcomes failed: {e}")
        return 0


def _sweep_day(now=None):
    """(now ET, the day's cutoff ET) on a trading day with the sweep on, else
    None."""
    import config
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from market_calendar import NYSE_HOLIDAYS
    if not getattr(config, "UNIVERSE_SWEEP_ENABLED", False):
        return None
    et = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    if et.weekday() >= 5 or et.date() in NYSE_HOLIDAYS:
        return None
    h, m = config.UNIVERSE_SWEEP_CUTOFF_ET
    return et, et.replace(hour=h, minute=m, second=0, microsecond=0)


def _sweep_order(tickers, day) -> list[str]:
    """The names in an order fixed by the day (sha256 of day and ticker), so
    a pass cut short does not always miss the same names and the order can
    be rebuilt later."""
    import hashlib
    return sorted(tickers, key=lambda t: hashlib.sha256(f"{day.isoformat()}|{t}".encode()).hexdigest())


@app.task(name="tasks.universe_sweep")
def universe_sweep(now=None) -> dict:
    """Enqueue one analysis per watchlist name not held, once per trading day
    before config.UNIVERSE_SWEEP_CUTOFF_ET (UNIVERSE_SWEEP_ENABLED). The jobs
    go to the last LLM queue and expire at the cutoff. An unreadable broker
    enqueues nothing and leaves the day to the next run. One activity_feed
    row (stage universe_sweep) with the order. Never raises."""
    try:
        window = _sweep_day(now)
        if window is None or window[0] >= window[1]:
            return {}
        et, cutoff = window
        day = et.date()
        import db
        from config import TRADING_ENV
        key = f"universe_sweep_day_{TRADING_ENV}"
        if db.get_state_strict(key) == day.isoformat():
            return {"status": "already_queued"}
        from agents.crew import _get_positions
        from ibkr import IBKRClient
        from knowledge_loader import load_watchlist
        positions = _get_positions(IBKRClient(), strict=True)
        if positions is None:
            log.warning("Universe sweep: broker positions unreadable; the next run tries again")
            return {"status": "no_broker"}
        names = sorted(load_watchlist())
        order = _sweep_order([t for t in names if t not in positions], day)
        # Marked first: a failure part way must not enqueue the names twice.
        # Without a mark that landed nothing is queued (the next run tries).
        if db.set_state_verified([(key, day.isoformat())]):
            log.warning("Universe sweep: the day's mark was not stored; nothing queued")
            return {"status": "not_marked"}
        for t in order:
            universe_sweep_name.apply_async(args=[t, day.isoformat()], queue=SHADOW_LLM_QUEUE,
                                            expires=cutoff)
        held = sorted(t for t in names if t in positions)
        db.log_activity("universe_sweep", "", f"universe sweep {day}: {len(order)} names queued, "
                        f"{len(held)} held left to their own review", "neutral",
                        {"day": day.isoformat(), "queued": order, "held": held,
                         "cutoff": cutoff.isoformat(), "env": TRADING_ENV})
        log.info(f"Universe sweep {day}: {len(order)} names queued")
        return {"status": "queued", "names": len(order), "held": len(held)}
    except Exception as e:
        log.warning(f"universe sweep not queued: {type(e).__name__}: {e}")
        return {"status": "error", "error": type(e).__name__}


@app.task(name="tasks.universe_sweep_name")
def universe_sweep_name(ticker: str, day: str, now=None) -> str:
    """One name of the day's pass (agents.crew.sweep_ticker). Does nothing
    when the switch is off, on another day, at or after the cutoff, or once
    the name is held. No retry: a missed name shows in the 09:20 summary."""
    window = _sweep_day(now)
    if window is None or window[0].date().isoformat() != day or window[0] >= window[1]:
        return "skipped"
    if ticker in _held_tickers():
        return "held"
    from agents.crew import sweep_ticker
    results = sweep_ticker(ticker)
    return (results[0].get("action") or "none") if results else "no_verdict"


@app.task(name="tasks.universe_sweep_summary")
def universe_sweep_summary(now=None) -> dict:
    """Record only: how many of the day's queued names have a verdict from
    the pass, and which do not (activity_feed stage universe_sweep_summary).
    Never raises."""
    try:
        window = _sweep_day(now)
        if window is None:
            return {}
        day = window[0].date().isoformat()
        import db
        from config import TRADING_ENV
        queued, done = db.get_universe_sweep_coverage(day)
        missed = sorted(set(queued) - set(done))
        db.log_activity("universe_sweep_summary", "", f"universe sweep {day}: {len(set(queued) & set(done))} of "
                        f"{len(queued)} names got a verdict", "neutral",
                        {"day": day, "queued": len(queued), "with_verdict": len(set(queued) & set(done)),
                         "missed": missed, "env": TRADING_ENV})
        if missed:
            log.warning(f"Universe sweep {day}: no verdict for {', '.join(missed)}")
        return {"queued": len(queued), "missed": missed}
    except Exception as e:
        log.warning(f"universe sweep summary failed: {type(e).__name__}: {e}")
        return {}


@app.task(name="tasks.verdict_vote_draw", soft_time_limit=470, time_limit=490)
def verdict_vote_draw(payload: dict) -> str:
    """One shadow re-draw of a routed OPEN/ADD's stored prompt (agents/
    verdict_vote.py), on SHADOW_LLM_QUEUE. Record only: it writes at most one
    verdict_vote_shadow row and enqueues the next draw; it never routes.
    Returns at once when config.VERDICT_VOTE_SHADOW_ENABLED is off.
    Results are kept (no ignore_result) so task_track_started writes the
    STARTED key with the llm@ hostname that the research shadows' lane checks
    wait on; the result is a short status string under the default TTL."""
    from agents.verdict_vote import run
    return run(payload)


@app.task(name="tasks.c6_bar_shadow", ignore_result=True, soft_time_limit=20, time_limit=30)
def c6_bar_shadow(payload: dict) -> None:
    """Log-only c6 bar shadow row (agents/c6_shadow.py), enqueued on ops by
    crew's routing so its broker, DB and cache reads never hold up the next
    candidate. Raises only SoftTimeLimitExceeded."""
    from agents.c6_shadow import run
    run(payload)


# Unheld tickers enter the plan_cross_section snapshot when their latest
# analyst verdict is this many days old or newer (timestamp > now - N days).
_CROSS_SECTION_VERDICT_DAYS = 5
# A held ticker's latest verdict is looked up over this many days (a bound
# on the read; an older verdict gives null components).
_CROSS_SECTION_HELD_VERDICT_DAYS = 365
_CROSS_SECTION_MARKER_TTL_S = 10 * 86400
_CROSS_SECTION_SNAPSHOT_MAX_AGE_MIN = 60   # portfolio snapshot fresh enough to say "held"


def _xs_num(v):
    """A finite float, else None (no bools)."""
    import math
    if isinstance(v, bool):
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _xs_dist(level, price):
    """(level - price) / price, None when either is missing."""
    level, price = _xs_num(level), _xs_num(price)
    return round((level - price) / price, 6) if level is not None and price else None


def _plan_cross_section_components(v: dict | None, snapshot_day) -> dict:
    """The compile_plan components a ticker's latest verdict already stored:
    structural_stop / t1 / t2 / compile_source from signals.decision.udr_structural
    (compile_plan run at verdict time), time_stop from decision.pending_entry
    .expires when that was recorded, else compile_plan re-run with no ladder
    on the stored model_output, verdict price and verdict ET date (time_stop
    does not read the ladder, so that part is a pure function of stored
    inputs; the levels do read it and are never recomputed). No LLM call.
    plan_source: stored / stored+time_stop_recomputed / time_stop_stored /
    time_stop_recomputed / none. Missing inputs give None, never an exception."""
    from zoneinfo import ZoneInfo
    out = {"plan_source": "none", "structural_stop": None, "t1": None, "t2": None,
           "time_stop": None, "time_stop_source": None, "compile_source": None,
           "verdict_price": None, "verdict_signal_id": None, "verdict_at": None,
           "verdict_et_date": None, "verdict_age_days": None, "action": None,
           "model_action": None, "conviction": None}
    if not isinstance(v, dict):
        return out
    et = ZoneInfo("America/New_York")
    ts = v.get("timestamp")
    vday = None
    try:
        vday = ts.astimezone(et).date() if ts is not None else None
    except Exception:
        vday = None
    out.update(verdict_signal_id=v.get("signal_id"), action=v.get("signal"),
               model_action=v.get("model_action"), conviction=v.get("conviction"),
               verdict_at=ts.isoformat() if hasattr(ts, "isoformat") else None,
               verdict_et_date=vday.isoformat() if vday else None,
               verdict_age_days=(snapshot_day - vday).days if vday else None)
    udr = v.get("udr_structural") if isinstance(v.get("udr_structural"), dict) else {}
    pend = v.get("pending_entry") if isinstance(v.get("pending_entry"), dict) else {}
    plan = v.get("plan") if isinstance(v.get("plan"), dict) else {}
    out["verdict_price"] = next((p for p in (_xs_num(udr.get("price")), _xs_num(pend.get("price")),
                                             _xs_num(plan.get("price"))) if p), None)
    stored_levels = any(k in udr for k in ("structural_stop", "t1", "t2"))
    if stored_levels:
        out.update(structural_stop=_xs_num(udr.get("structural_stop")), t1=_xs_num(udr.get("t1")),
                   t2=_xs_num(udr.get("t2")), compile_source=udr.get("plan_source"))
    expires = pend.get("expires")
    if expires not in (None, "", "None"):
        out.update(time_stop=str(expires), time_stop_source="stored")
    else:
        parsed = v.get("model_output")
        if isinstance(parsed, dict) and out["verdict_price"] and vday:
            try:
                from agents.plans import compile_plan
                ts_ = compile_plan(parsed, out["verdict_price"], None, None, vday).get("time_stop")
                if ts_ not in (None, "", "None"):
                    out.update(time_stop=str(ts_), time_stop_source="recomputed")
            except Exception:
                pass
    if stored_levels:
        out["plan_source"] = ("stored+time_stop_recomputed"
                              if out["time_stop_source"] == "recomputed" else "stored")
    elif out["time_stop_source"] == "recomputed":
        out["plan_source"] = "time_stop_recomputed"
    elif out["time_stop_source"] == "stored":
        out["plan_source"] = "time_stop_stored"
    return out


def _log_borrow_snapshot(now=None, fetch=None) -> int:
    """Record only (BORROW_SNAPSHOT_RECORD_ENABLED): once per trading day,
    the watchlist's indicative borrow fees and shares available from IBKR's
    public stock-loan file (books/borrow.py). One activity_feed row, stage
    borrow_snapshot, dedup by shadow_key {env}:{date}. One FTP read, no
    broker call, nothing queued or traded. A failed fetch writes nothing and
    is not retried for a past day. Returns rows written. Never raises."""
    try:
        import config
        if not getattr(config, "BORROW_SNAPSHOT_RECORD_ENABLED", False):
            return 0
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        import db
        from config import TRADING_ENV
        from market_calendar import NYSE_HOLIDAYS
        from knowledge_loader import get_all_tickers
        from books import borrow
        now = now or datetime.now(timezone.utc)
        day = now.astimezone(ZoneInfo("America/New_York")).date()
        if day.weekday() >= 5 or day in NYSE_HOLIDAYS:
            return 0
        key = f"{TRADING_ENV}:{day.isoformat()}"
        done = db.get_activity_shadow_keys("borrow_snapshot")
        if done is None:
            log.warning(f"borrow snapshot {day} skipped: the dedup read failed")
            return 0
        if key in done:
            return 0
        snap = borrow.snapshot(get_all_tickers(), (fetch or borrow.fetch)())
        extra = {"snapshot_date": day.isoformat(), "shadow_key": key, "env": TRADING_ENV,
                 "fetched_at": now.isoformat(), "source": "ibkr_shortstock_usa", **snap}
        msg = (f"borrow snapshot {day}: {len(snap['rates'])} names, "
               f"{len(snap['not_listed'])} not listed")
        return 1 if db.log_activity("borrow_snapshot", "", msg, "neutral", extra) else 0
    except Exception as e:
        log.warning(f"borrow snapshot failed: {type(e).__name__}: {e}")
        return 0


def _log_book_plans(now=None) -> int:
    """Record only (BOOK_PLAN_RECORD_ENABLED): once per trading day, after
    the nightly price refresh, the target books (books/planner.py:
    portfolio, industry pairs, rank long-short; each scorer, each industry
    grouping) at the live account size (the latest portfolio snapshot) and
    at the counterfactual sizes. One activity_feed row per (book, scorer,
    grouping), stage book_plan, dedup by shadow_key
    {env}:{date}:{book}:{scorer}:{grouping}. DB and file reads only (the
    S&P 500 cache may refresh from Wikipedia, as elsewhere); no broker call;
    nothing is queued or traded. Returns rows written. Never raises."""
    try:
        import config
        if not getattr(config, "BOOK_PLAN_RECORD_ENABLED", False):
            return 0
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        import db
        from config import TRADING_ENV
        from market_calendar import NYSE_HOLIDAYS
        from knowledge_loader import get_all_tickers, get_etf_tickers
        from agents.analyst import shadow_versions
        from books import planner
        now = now or datetime.now(timezone.utc)
        day = now.astimezone(ZoneInfo("America/New_York")).date()
        if day.weekday() >= 5 or day in NYSE_HOLIDAYS:
            return 0
        snapshot_date = day.isoformat()
        done = db.get_activity_shadow_keys("book_plan")
        if done is None:
            log.warning(f"book plans {snapshot_date} skipped: the dedup read failed")
            return 0
        watch = list(get_all_tickers())
        etfs = set(get_etf_tickers())
        verdicts = db.get_latest_verdicts(days=planner.VERDICT_MAX_AGE_DAYS, tickers=watch)
        info = db.get_industry_beta_bulk(watch)
        if verdicts is None or info is None:
            log.warning(f"book plans {snapshot_date} skipped: the verdict or fundamentals read failed")
            return 0
        bars = db.get_price_history_bulk(watch + [planner.BETA_BENCHMARK], days=planner.BETA_LOOKBACK + 5)
        if not bars:
            log.warning(f"book plans {snapshot_date} skipped: no cached bars")
            return 0
        try:
            from ingestion.sp500_universe import get_sp500_constituents
            sp = get_sp500_constituents() or {}
        except Exception as e:
            log.warning(f"book plans: S&P 500 classification unavailable ({e})")
            sp = {}
        groupings = {
            "gics": {t: sp[t]["gics_sub_industry"] for t in watch
                     if t in sp and sp[t].get("gics_sub_industry")},
            "yahoo": {t: v["industry"] for t, v in info.items() if v.get("industry")},
        }
        hist = db.get_portfolio_history(limit=1)
        live_nav = hist[-1]["total_value"] if hist else None
        records = planner.build_records(verdicts, groupings, bars, live_nav, now=now, exclude=etfs)
        versions = shadow_versions()
        written = 0
        for rec in records:
            key = f"{TRADING_ENV}:{snapshot_date}:{rec['book']}:{rec['scorer']}:{rec['grouping']}"
            if key in done:
                continue
            live = rec["sizes"].get("live") or {}
            extra = {"snapshot_date": snapshot_date, "shadow_key": key, "env": TRADING_ENV,
                     "live_size_known": "live" in rec["sizes"], **versions, **rec}
            msg = (f"book plan {snapshot_date}: {rec['book']} / {rec['scorer']}"
                   f"{' / ' + rec['grouping'] if rec['grouping'] else ''}: "
                   f"{live.get('n_long', 0)} long, {live.get('n_short', 0)} short at the live size")
            if db.log_activity("book_plan", "", msg, "neutral", extra):
                written += 1
            else:
                log.warning(f"book plans {snapshot_date}: write failed at {key}; stopping")
                break
        return written
    except Exception as e:
        log.warning(f"book plans failed: {e}")
        return 0


def _log_plan_cross_section(now=None) -> int:
    """Log-only (audit 2026-11-03 01:29 #5): each ticker is judged alone,
    so nothing records the held and candidate names side by side. Once per
    trading day this writes one activity_feed row (stage
    plan_cross_section) per ticker for every held position and every
    unheld ticker with an analyst verdict in the last
    _CROSS_SECTION_VERDICT_DAYS days: the latest verdict's stored
    compile_plan components (_plan_cross_section_components), the cached
    close (price_history, else the snapshot's mark for a held name), shares
    if held, and plain distances ((level - price) / price). Raw components
    only: no ranking, score, threshold or rotate decision. Dedup by
    shadow_key {env}:{snapshot_date}:{ticker} in activity_feed, with a Redis
    marker when that read fails. DB and Redis reads only; no broker,
    network or LLM call. Nothing is queued or traded. Never raises."""
    try:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        import db
        import stop_lock
        from config import TRADING_ENV
        from market_calendar import NYSE_HOLIDAYS
        from agents.analyst import shadow_versions
        now = now or datetime.now(timezone.utc)
        day = now.astimezone(ZoneInfo("America/New_York")).date()
        _warn_past_calendar_end(day)
        if day.weekday() >= 5 or day in NYSE_HOLIDAYS:
            return 0
        snapshot_date = day.isoformat()

        try:
            positions = _snapshot_positions_or_none(_CROSS_SECTION_SNAPSHOT_MAX_AGE_MIN)
        except Exception:
            positions = None
        broker = {}
        for t, p in (positions or {}).items():
            qty = _xs_num(p.get("qty")) if isinstance(p, dict) else None
            if qty:
                broker[str(t).upper()] = p
        try:
            stop_rows = {str(s["ticker"]).upper() for s in db.get_all_position_stops(strict=True)}
        except Exception:
            stop_rows = None
        if positions is None and stop_rows is None:
            # Neither held source is known: rows would say held=False for
            # every name, so skip the day.
            log.warning(f"plan cross-section {snapshot_date} skipped: no portfolio snapshot "
                        "and the position_stops read failed")
            return 0
        held = set(broker) | (stop_rows or set())

        recent = db.get_latest_verdicts(days=_CROSS_SECTION_VERDICT_DAYS)
        held_v = (db.get_latest_verdicts(tickers=sorted(held), days=_CROSS_SECTION_HELD_VERDICT_DAYS)
                  if held else {})
        if recent is None or held_v is None:
            log.warning(f"plan cross-section {snapshot_date} skipped: the verdict read failed")
            return 0                  # no partial snapshot
        verdicts = {**recent, **held_v}
        tickers = sorted(held | set(recent))
        if not tickers:
            return 0
        bars = db.get_price_history_bulk(tickers, days=1) or {}
        done = db.get_activity_shadow_keys("plan_cross_section")
        try:
            r = stop_lock._redis()
        except Exception:
            r = None              # r.set below then fails over to the DB keys
        versions = shadow_versions()
        logged = 0
        for ticker in tickers:
            try:
                key = f"{TRADING_ENV}:{snapshot_date}:{ticker}"
                if done is not None and key in done:
                    continue
                marker = f"helios:plan_cross_section:{key}"
                try:
                    fresh = r.set(marker, "1", nx=True, ex=_CROSS_SECTION_MARKER_TTL_S)
                except Exception:
                    fresh, marker = done is not None, None   # Redis down: the DB keys alone
                if not fresh:
                    continue
                pos = broker.get(ticker)
                last = (bars.get(ticker) or [None])[-1]
                price, price_src, price_date = None, None, None
                if last and _xs_num(last.get("close")):
                    price, price_src = _xs_num(last["close"]), "price_history_close"
                    price_date = str(last.get("date"))
                elif pos and _xs_num(pos.get("market_value")) and _xs_num(pos.get("qty")):
                    price = round(_xs_num(pos["market_value"]) / _xs_num(pos["qty"]), 4)
                    price_src = "snapshot_mark"
                comp = _plan_cross_section_components(verdicts.get(ticker), day)
                held_broker = (ticker in broker) if positions is not None else None
                held_stop_row = (ticker in stop_rows) if stop_rows is not None else None
                ts = comp["time_stop"]
                try:
                    days_to_ts = ((datetime.strptime(ts, "%Y-%m-%d").date() - day).days
                                  if ts else None)
                except ValueError:
                    days_to_ts = None
                extra = {
                    "snapshot_date": snapshot_date, "shadow_key": key, "env": TRADING_ENV,
                    **versions,
                    "held": ticker in held, "held_broker": held_broker,
                    "held_stop_row": held_stop_row,
                    "shares": _xs_num(pos.get("qty")) if pos else None,
                    "in_recent_window": ticker in recent,
                    "verdict_window_days": _CROSS_SECTION_VERDICT_DAYS,
                    "price": price, "price_source": price_src, "price_date": price_date,
                    **comp,
                    "dist_structural_stop": _xs_dist(comp["structural_stop"], price),
                    "dist_t1": _xs_dist(comp["t1"], price),
                    "dist_t2": _xs_dist(comp["t2"], price),
                    "change_since_verdict": _xs_dist(price, comp["verdict_price"]),
                    "days_to_time_stop": days_to_ts,
                }
                ok = db.log_activity(
                    "plan_cross_section", ticker,
                    f"cross-section {snapshot_date}: {'held' if extra['held'] else 'candidate'}, "
                    f"latest verdict {comp['action'] or 'none'} ({comp['verdict_et_date'] or 'n/a'})",
                    "neutral", extra)
                if ok:
                    logged += 1
                    continue
                if marker:
                    try:
                        r.delete(marker)      # a failed write retries on the next run
                    except Exception:
                        pass
                # The DB is likely down: stop here rather than spill one
                # write per remaining ticker.
                log.warning(f"plan cross-section {snapshot_date}: write failed at {ticker}; "
                            f"stopped after {logged} rows")
                break
            except Exception as ex:
                log.warning(f"[{ticker}] plan cross-section row failed: {ex}")
        return logged
    except Exception as e:
        log.warning(f"plan cross-section snapshot failed: {e}")
        return 0


@app.task(name="tasks.refresh_price_history", bind=True, max_retries=2)
def refresh_price_history(self):
    """Nightly refresh of the price_history cache (watchlist + SPY/QQQ/XLK)."""
    try:
        from ingestion.price_history import refresh_all_price_history
        count = refresh_all_price_history()
        log.info(f"Price history refreshed: {count} tickers updated")
        _heartbeat_ok("price_history", count)
        hooks: dict[str, object] = {}   # per-hook result for one summary line (log-only)
        try:
            hooks["pending_entries"] = _check_pending_entries()   # log-only shadow on the bars just stored
        except Exception as e:
            hooks["pending_entries"] = "failed"
            log.warning(f"pending entries hook failed: {e}")
        try:
            # Record only: gate-blocked buys' reclaim and forward moves, on the same bars.
            from agents.crew import _check_entry_gate_reclaims
            hooks["entry_gate_reclaims"] = _check_entry_gate_reclaims()
        except Exception as e:
            hooks["entry_gate_reclaims"] = "failed"
            log.warning(f"entry gate reclaim hook failed: {e}")
        try:
            # Record only: non-routed verdicts' forward closes, on the same bars.
            from agents.crew import _check_unrouted_verdict_forwards
            hooks["unrouted_verdict_forwards"] = _check_unrouted_verdict_forwards()
        except Exception as e:
            hooks["unrouted_verdict_forwards"] = "failed"
            log.warning(f"unrouted verdict forward hook failed: {e}")
        try:
            hooks["plan_cross_section"] = _log_plan_cross_section()   # log-only snapshot; never fails this task
        except Exception as e:
            hooks["plan_cross_section"] = "failed"
            log.warning(f"plan cross-section hook failed: {e}")
        try:
            hooks["book_plans"] = _log_book_plans()   # record only; never fails this task
        except Exception as e:
            hooks["book_plans"] = "failed"
            log.warning(f"book plans hook failed: {e}")
        try:
            hooks["tranche2_shadow"] = _check_tranche2_shadow()   # log-only; never fails this task
        except Exception as e:
            hooks["tranche2_shadow"] = "failed"
            log.warning(f"tranche2 shadow hook failed: {e}")
        try:
            hooks["c6_bar_outcomes"] = _check_c6_bar_outcomes()   # log-only; never fails this task
        except Exception as e:
            hooks["c6_bar_outcomes"] = "failed"
            log.warning(f"c6 bar outcomes hook failed: {e}")
        try:   # last: the only hook that waits on an outside server
            hooks["borrow_snapshot"] = _log_borrow_snapshot()   # record only; never fails this task
        except Exception as e:
            hooks["borrow_snapshot"] = "failed"
            log.warning(f"borrow snapshot hook failed: {e}")
        log.info("Price history hooks: " + ", ".join(
            f"{k}={v if isinstance(v, (int, str)) else '?'}" for k, v in hooks.items()))
    except Exception as e:
        log.error(f"refresh_price_history failed: {e}")
        _heartbeat_fail("price_history", str(e))
        raise self.retry(exc=e, countdown=300)


def _ladder_stale_bars(now=None) -> dict:
    """Log-only (audit 11-06 17:34 #9): the ladder runs on a clock after
    refresh_price_history, not after it finishes, so it can read yesterday's
    bars (10-28, after a SIGTERM). The latest NYSE session on or before
    today (ET) and the watchlist tickers whose newest cached bar is older.
    Never raises."""
    try:
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        import db
        from knowledge_loader import get_all_tickers
        from market_calendar import NYSE_HOLIDAYS
        d = (now or datetime.now(ZoneInfo("America/New_York"))).date()
        while d.weekday() >= 5 or d in NYSE_HOLIDAYS:
            d -= timedelta(days=1)
        tickers = get_all_tickers()
        newest = db.get_newest_bar_dates(tickers)
        if tickers and not newest:   # {} is also the read's error return
            return {"session": d.isoformat(), "tickers": len(tickers), "error": "no_bar_dates_read"}
        stale = sorted(t for t in tickers if t not in newest or newest[t] < d)
        return {"session": d.isoformat(), "tickers": len(tickers), "stale": stale}
    except Exception as e:
        return {"error": type(e).__name__}


_LADDER_STALE_WAITS = 2        # retries while today's bars are missing
_LADDER_STALE_WAIT_S = 600     # 17:15 -> 17:25 -> 17:35 (price history retries at +5 min)


@app.task(name="tasks.refresh_trade_ladder", bind=True, max_retries=2)
def refresh_trade_ladder(self, waited=0):
    """Nightly per-ticker trade ladder (2026-09-13, swing-trading redesign)
    -- technical rungs (swings/MAs/base/volume-nodes/gaps) + valuation
    layer (fair value, tier). Scheduled after refresh-price-history and
    refresh-fundamentals so it reads same-day-fresh bars and multiples,
    not yesterday's. Write-only: this stage doesn't gate or size anything
    itself, see agents/setup_gates.py (SETUP_GATES_ENABLED) for the
    consumer side."""
    fresh = _ladder_stale_bars()
    retries = getattr(self.request, "retries", 0) or 0
    waited = int(waited or 0)
    if fresh.get("stale") and waited < _LADDER_STALE_WAITS:
        # Audit 2026-12-08 13:23 #6: price history ends ~17:09 (6 min before
        # this run), later after a retry. Wait for the session's bars rather
        # than build on yesterday's; the last attempt builds anyway.
        log.warning(f"Trade ladder: {len(fresh['stale'])} of {fresh['tickers']} tickers have no "
                    f"bar for the {fresh['session']} session yet; waiting {_LADDER_STALE_WAIT_S}s "
                    f"(attempt {waited + 1} of {_LADDER_STALE_WAITS + 1}): " + ", ".join(fresh["stale"][:20]))
        # Waits are counted in `waited`, not against the two error retries
        # (review of 0bb210d3).
        raise self.retry(countdown=_LADDER_STALE_WAIT_S, kwargs={"waited": waited + 1},
                         max_retries=retries + 1)
    try:
        from agents.trade_ladder import refresh_all_ladders
        if fresh.get("error"):
            log.warning(f"Trade ladder: bar-freshness check unavailable ({fresh['error']}); ladder still built")
        elif fresh.get("stale"):
            log.warning(f"Trade ladder: {len(fresh['stale'])} of {fresh['tickers']} tickers have no "
                        f"bar for the {fresh['session']} session yet (after {waited} waits; ladder still built): "
                        + ", ".join(fresh["stale"][:20]))
        count = refresh_all_ladders()
        log.info(f"Trade ladder refreshed: {count} tickers updated")
        _heartbeat_ok("trade_ladder", count)
    except Exception as e:
        log.error(f"refresh_trade_ladder failed: {e}")
        _heartbeat_fail("trade_ladder", str(e))
        raise self.retry(exc=e, countdown=300, kwargs={"waited": waited}, max_retries=waited + 2)


@app.task(name="tasks.refresh_sp500_history", bind=True, max_retries=2)
def refresh_sp500_history(self):
    """Weekly refresh of the price_history cache for the full S&P 500
    universe (minus the watchlist, already refreshed nightly) -- feeds
    market_regime's GICS-sector breadth and candidate_scanner's movement
    screen. Weekly, not nightly: ~400 extra yfinance calls is fine at this
    cadence but wasteful daily for signals that don't need day-fresh data
    (see ingestion/price_history.py's refresh_sp500_price_history docstring)."""
    try:
        from ingestion.price_history import refresh_sp500_price_history

        def run():
            count = refresh_sp500_price_history()
            log.info(f"S&P 500 price history refreshed: {count} tickers updated")
            # 0 means no ticker's newest bar advanced (a current cache is
            # skipped, so this is Yahoo serving stale bars or failing): leave
            # the last heartbeat to age into the staleness alert.
            if count:
                _heartbeat_ok("sp500_history", count)
            else:
                log.warning("S&P 500 price history: no ticker advanced; heartbeat not recorded")
        # One run at a time with the weekday catch-up (ingestion runs 4 wide).
        _run_singleton("sp500_history", run, max_hold_s=_SP500_REFRESH_HOLD_S)
    except Exception as e:
        log.error(f"refresh_sp500_history failed: {e}")
        _heartbeat_fail("sp500_history", str(e))
        raise self.retry(exc=e, countdown=600)


_SP500_REFRESH_HOLD_S = 4 * 3600   # a full pass takes ~2.6 h


@app.task(name="tasks.refresh_sp500_history_catchup", bind=True, max_retries=0)
def refresh_sp500_history_catchup(self):
    """Weekday 05:15: refetch only S&P 500 tickers more than 7 days stale.
    The weekly run has no other catch-up if it dies partway or runs on a
    Saturday the stack happens to be up (10-24: killed at the 19:00 stop,
    stale until the next week). A no-op when the weekly run finished."""
    try:
        from ingestion.price_history import refresh_sp500_price_history

        def run():
            count = refresh_sp500_price_history(max_age_days=7)
            log.info(f"S&P 500 price history catch-up: {count} tickers updated")
            # Only when it did something: a no-op day mustn't keep the
            # weekly run's health check green if that run stopped happening.
            if count:
                _heartbeat_ok("sp500_history", count)
        _run_singleton("sp500_history", run, max_hold_s=_SP500_REFRESH_HOLD_S)
    except Exception as e:
        log.error(f"refresh_sp500_history_catchup failed: {e}")
        _heartbeat_fail("sp500_history", str(e))


@app.task(name="tasks.refresh_sp500_fundamentals", bind=True, max_retries=2)
def refresh_sp500_fundamentals(self):
    """Weekly refresh of the sp500_fundamentals table (2026-09-13,
    broadened Comps) -- ~500 sequential yfinance calls, same cadence
    reasoning as refresh_sp500_history above: peer multiples are a slow-
    moving background signal, not worth the extra ingestion cost nightly.
    Feeds agents.valuation.compute_comps_fair_value's broadened
    industry-based peer search via ingestion.fundamentals.
    get_industry_peer_median."""
    try:
        from ingestion.fundamentals import refresh_sp500_fundamentals as _refresh
        count = _refresh()
        log.info(f"S&P 500 fundamentals refreshed: {count} tickers updated")
        _heartbeat_ok("sp500_fundamentals", count)
    except Exception as e:
        log.error(f"refresh_sp500_fundamentals failed: {e}")
        _heartbeat_fail("sp500_fundamentals", str(e))
        raise self.retry(exc=e, countdown=600)


def _fundamentals_change_record(since) -> None:
    """Record only (config FUNDAMENTALS_FREEZE_*): after a refresh, how many
    tickers' target or forward EPS changed (db.count_fundamentals_changes),
    the run of ET days in a row whose refresh had at most
    FUNDAMENTALS_FREEZE_MAX_CHANGED changed (system_state
    fundamentals_unchanged_streak_<env>, JSON {streak, day, before}), one
    fundamentals_changes activity row, and at FUNDAMENTALS_FREEZE_REFRESHES
    or more a WARN and one alert per ET day (fundamentals_freeze_alerted_<env>).
    A re-run or retry on the same ET day compares against the previous day's
    rows (count_fundamentals_changes) and replaces that day's step in the run
    rather than adding one. A refresh with no ticker that has an earlier row
    leaves the run as it was. Nothing fetched or stored changes. Never
    raises."""
    try:
        import config
        import db
        from datetime import datetime
        from zoneinfo import ZoneInfo
        c = db.count_fundamentals_changes(since)
        if c is None:
            log.warning("fundamentals changes: count unreadable; not recorded")
            return
        import json
        env = db.TRADING_ENV
        streak_key = f"fundamentals_unchanged_streak_{env}"
        today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        try:
            st = json.loads(db.get_state(streak_key) or "{}")
            last_streak, last_day = int(st.get("streak", 0)), st.get("day")
            before = int(st.get("before", 0))
        except (TypeError, ValueError, AttributeError):
            last_streak, last_day, before = 0, None, 0
        # A second run today redoes today's step from the run before it.
        prior = before if last_day == today else last_streak
        judged = c["tickers"] - c["no_prior"]
        if judged <= 0:
            streak = last_streak
        else:
            streak = prior + 1 if c["changed"] <= int(config.FUNDAMENTALS_FREEZE_MAX_CHANGED) else 0
            db.set_state(streak_key, json.dumps({"streak": streak, "day": today, "before": prior}))
        flagged = judged > 0 and streak >= int(config.FUNDAMENTALS_FREEZE_REFRESHES)
        alerted = False
        if flagged:
            log.warning(f"fundamentals: {c['changed']} of {judged} tickers' target or forward EPS "
                        f"changed, {streak} refreshes in a row; the source may be frozen")
            alert_key = f"fundamentals_freeze_alerted_{env}"
            if db.get_state(alert_key) != today:
                try:
                    import alerts
                    mid = alerts._send(f"⚠️ <b>Fundamentals unchanged</b>\n{c['changed']} of {judged} "
                                 f"tickers' analyst target or forward EPS changed, {streak} refreshes "
                                 f"in a row. The refresh still reports success; the source may be "
                                 f"frozen. Check fundamentals_history.")
                    alerted = mid is not None      # _send returns None when it fails
                except Exception as e:
                    log.warning(f"fundamentals freeze alert failed: {e}")
                db.set_state(alert_key, today)
        db.log_activity_direct(
            "fundamentals_changes", "", f"fundamentals refresh: {c['changed']} of {judged} tickers "
            f"changed target or forward EPS (unchanged run {streak})",
            "negative" if flagged else "neutral",
            {**c, "judged": judged, "unchanged_streak": streak, "flagged": flagged,
             "alerted": alerted, "env": env, "since": since.isoformat() if hasattr(since, "isoformat") else since,
             "params": {"refreshes": config.FUNDAMENTALS_FREEZE_REFRESHES,
                        "max_changed": config.FUNDAMENTALS_FREEZE_MAX_CHANGED}})
    except Exception as e:
        log.warning(f"fundamentals change record failed: {type(e).__name__}: {e}")


@app.task(name="tasks.refresh_fundamentals", bind=True, max_retries=2)
def refresh_fundamentals(self):
    """Nightly refresh of fundamental metrics for the watchlist (free, via
    yfinance). Then, record only, the count of tickers whose target or
    forward EPS changed (_fundamentals_change_record)."""
    from datetime import datetime, timedelta, timezone
    # A minute's margin for worker/DB clock skew (recorded_at is the DB's
    # NOW()); the previous refresh is a day earlier, a retry 5 min later.
    started = datetime.now(timezone.utc) - timedelta(seconds=60)
    try:
        from ingestion.fundamentals import refresh_all_fundamentals
        count = refresh_all_fundamentals()
        log.info(f"Fundamentals refreshed: {count} tickers updated")
        _heartbeat_ok("fundamentals", count)
    except Exception as e:
        log.error(f"refresh_fundamentals failed: {e}")
        _heartbeat_fail("fundamentals", str(e))
        raise self.retry(exc=e, countdown=300)
    _fundamentals_change_record(started)


def _get_stale_ingestion_sources() -> list[str]:
    """Shared by check_ingestion_health and send_daily_digest."""
    import db
    from datetime import datetime, timezone

    # Expected max gap per source, generously above its beat schedule interval
    # (sp500_history: 8 days, as a weekly run ends ~2.6 h after it starts and a
    # later finish than the week before must not read as stale).
    expected_minutes = {
        "edgar": 20, "options_flow": 15, "macro": 90, "arxiv": 1560,
        "congressional": 400, "insider": 60, "news": 30, "fundamentals": 1560,
        "price_history": 1560, "sp500_history": 11520, "analyst_ratings": 60,
        # Weekly at Mon 09:00, the same minute as an hourly check: a week
        # plus a day, like sp500_history, so a run still in progress isn't stale.
        "candidate_scan": 11520,
    }

    # Calendar awareness (audit 06:53, A0653-6): options_flow only polls in
    # regular hours, and the weekday-only daily jobs don't run at weekends,
    # so off-hours and Monday checks reported them stale every week.
    from zoneinfo import ZoneInfo
    et = datetime.now(ZoneInfo("America/New_York"))
    try:
        # Holidays and early closes too (A0853-7); 15 min after the open so
        # the first poll has had its chance.
        import market_data
        rth = (market_data.is_market_hours(datetime.now(timezone.utc))
               and (et.hour, et.minute) >= (9, 45))
    except Exception:
        rth = et.weekday() < 5 and (9, 45) <= (et.hour, et.minute) < (16, 0)
    rth_only = {"options_flow"}
    weekday_daily = {"fundamentals", "price_history", "arxiv"}

    stale = []
    now = datetime.now(timezone.utc)
    health = {h["source"]: h for h in db.get_ingestion_health()}
    if not _QUIVER_ENABLED:
        expected_minutes.pop("congressional", None)
    for source, max_gap in expected_minutes.items():
        if source in rth_only and not rth:
            continue
        if source in weekday_daily and et.weekday() == 0:
            max_gap += 2 * 1440  # Friday's run is the last before Monday's
        rec = health.get(source)
        if not rec or not rec.get("last_success_at"):
            stale.append(f"{source}: never succeeded")
            continue
        age_min = (now - rec["last_success_at"]).total_seconds() / 60
        if age_min > max_gap:
            stale.append(f"{source}: last success {age_min:.0f}min ago (expected &lt;{max_gap}min)")
    return stale


import time as _time_mod
_PROCESS_START = _time_mod.time()   # this worker's start (prefork children inherit it)
_INGESTION_GRACE_S = 1800


@app.task(name="tasks.check_ingestion_health", bind=True, max_retries=1)
def check_ingestion_health(self):
    """Alerts when an ingestion source hasn't succeeded within its expected
    cadence. Same standing-condition-spam bug as reconcile_stop_orders had
    (found together 2026-07-27): this ran hourly with no dedup, so a source
    that stayed stale for a full trading day re-sent the identical alert
    every single hour. Throttled per the specific set of stale sources, so
    a genuinely new/different issue still alerts promptly."""
    try:
        import alerts
        import time

        # Pollers can't have run while the stack was down, so every source
        # reads stale on the first checks after a start: an alert every
        # morning that teaches the reader to ignore it (audit 04:53, A0453-7).
        if time.time() - _PROCESS_START < _INGESTION_GRACE_S:
            log.info("check_ingestion_health: within the post-start grace period, skipped")
            return
        stale = _get_stale_ingestion_sources()
        if stale:
            log.warning("Ingestion health issues: " + " | ".join(stale))
            issue_key = "ingestion_" + "_".join(sorted(s.split(":")[0] for s in stale))
            if _reconcile_alert_due(issue_key):
                alerts._send("⚠️ <b>Ingestion Health Check</b>\n" + "\n".join(f"• {s}" for s in stale))
    except Exception as e:
        log.error(f"check_ingestion_health failed: {e}")
        raise self.retry(exc=e, countdown=300)


@app.task(name="tasks.flush_alert_digest")
def flush_alert_digest():
    """One Telegram message listing the low-severity alerts that
    alert_policy held back as repeats since the last flush."""
    try:
        import alerts
        alerts.flush_digest()
    except Exception as e:
        log.error(f"flush_alert_digest failed: {e}")


def _digest_book_lines(positions, pv: float, cash: float | None) -> list[str]:
    """Report-only "Book" lines for the daily digest (audit 2026-11-07 19:07
    #7): the three largest themes by watchlist heading prefix, the
    AI-infrastructure total against its 60% cap (risk_manager.AI_INFRA_TICKERS,
    the set check_concentration uses), and cash
    against the current regime's cash target. Percentages of portfolio
    value only. Nothing here sizes or blocks. Never raises; a part that
    can't be read is left out."""
    lines: list[str] = []
    if not pv:
        return lines
    try:
        weights = {p.symbol: float(p.market_value) / pv for p in positions}
    except Exception:
        return lines
    try:
        from knowledge_loader import load_watchlist
        from risk_manager import _theme_prefix
        wl = load_watchlist()
        themes: dict[str, float] = {}
        for t, w in weights.items():
            theme = _theme_prefix(wl.get(t, {}).get("sector", "")) or "Off watchlist"
            themes[theme] = themes.get(theme, 0.0) + w
        top = sorted(themes.items(), key=lambda kv: -kv[1])[:3]
        if top:
            lines.append("Themes: " + ", ".join(f"{k} {v:.0%}" for k, v in top))
    except Exception as e:
        log.debug(f"digest book themes unavailable: {e}")
    try:
        from config import MAX_AI_INFRA_PCT
        from risk_manager import AI_INFRA_TICKERS
        ai = sum(w for t, w in weights.items() if t in AI_INFRA_TICKERS)
        lines.append(f"AI infrastructure: {ai:.0%} of a {MAX_AI_INFRA_PCT:.0%} cap")
    except Exception as e:
        log.debug(f"digest book AI-infra total unavailable: {e}")
    try:
        if cash is not None:
            import db
            reg = db.get_latest_regime() or {}
            target = (reg.get("portfolio_impact_json") or {}).get("cash_target_pct")
            line = f"Cash: {cash / pv:.0%}"
            if target is not None and reg.get("regime"):
                line += f" (target {target}% in {reg['regime']})"
            lines.append(line)
    except Exception as e:
        log.debug(f"digest book cash line unavailable: {e}")
    return lines


def _digest_exits_today(today_et, tz) -> list[str]:
    """Today's (ET) SELL trades as digest lines, oldest first. A broker stop
    fill is booked by reconcile with no Telegram message, so without this a
    closed position shows only as missing from the list (audit 2026-11-07
    03:08 #3). trades.timestamp is when the row was written, so a fill that
    reconcile books late lists on the day it was booked (professor 63t).
    Never raises; [] when the read fails."""
    import html
    from datetime import timezone
    try:
        import db
        out = []
        for t in reversed(db.get_recent_trades(limit=200)):
            ts = t.get("timestamp")
            if str(t.get("side") or "").upper() != "SELL" or ts is None:
                continue
            if (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(tz).date() != today_et:
                continue
            px = f" @ ${t['price']:,.2f}" if t.get("price") is not None else ""
            reason = str(t.get("reason") or "").strip()
            reason = f" ({html.escape(reason[:60])})" if reason else ""
            out.append(f"{html.escape(str(t.get('symbol')))}: {float(t.get('quantity') or 0):g}sh{px}{reason}")
        return out
    except Exception as e:
        log.debug(f"exits lookup failed for digest: {e}")
        return []


@app.task(name="tasks.send_daily_digest", bind=True, max_retries=2)
def send_daily_digest(self):
    """
    Post-close daily digest — day P&L vs SPY, open positions with stop
    distances, tomorrow's catalysts, pending approvals, ingestion health,
    and halt status. alerts.send_daily_summary() existed but nothing ever
    scheduled it; this is its replacement on the beat schedule.
    """
    # Source health (record only, roadmap 04e4): its own try, before anything
    # the digest needs, so it neither stops the digest nor waits on it. A
    # retried digest reruns it (idempotent within the ET day).
    dead_sources = []
    try:
        from ingestion import source_health
        stale: dict = {}
        dead_sources = [source_health.label(n, stale.get(n))   # "name (stale 3.2 d)"
                        for n in source_health.daily_record(stale_out=stale)]
    except Exception as e:
        log.warning(f"source health record failed: {type(e).__name__}: {e}")
        dead_sources = []
    try:
        import db
        import alerts
        from datetime import date, timedelta, datetime, timezone

        client  = _get_client()
        account = client.get_account()
        pv      = float(account.portfolio_value)

        # Day P&L: compare against the first snapshot recorded today. Both
        # sides are ET calendar dates (the snapshot's own date was UTC, so
        # a 19:00-24:00 EST snapshot counted as the next day's first).
        from zoneinfo import ZoneInfo
        _et = ZoneInfo("America/New_York")
        history = db.get_portfolio_history(limit=500)
        today_et = datetime.now(timezone.utc).astimezone(_et).date()
        todays = [h for h in history
                  if (h["timestamp"] if h["timestamp"].tzinfo else h["timestamp"].replace(tzinfo=timezone.utc))
                  .astimezone(_et).date() == today_et]
        start_of_day_value = todays[0]["total_value"] if todays else pv
        day_pl = pv - start_of_day_value
        day_pl_pct = day_pl / start_of_day_value if start_of_day_value else 0.0

        spy_pl_pct = None
        try:
            import yfinance as yf
            spy_hist = yf.Ticker("SPY").history(period="2d")
            if len(spy_hist) >= 2:
                prev_close, last_close = spy_hist["Close"].iloc[-2], spy_hist["Close"].iloc[-1]
                spy_pl_pct = float((last_close - prev_close) / prev_close)
        except Exception as e:
            log.debug(f"SPY comparison unavailable for digest: {e}")

        positions = client.get_all_positions()
        stops = {s["ticker"]: s for s in db.get_all_position_stops()}
        positions_text = []
        for p in positions:
            stop_rec = stops.get(p.symbol)
            dist = ""
            current = float(p.current_price or 0)
            if stop_rec and current:
                d = (current - stop_rec["stop_price"]) / current
                dist = f", stop {d:+.1%} away"

            # 2026-09-17, user request: entry price, days held, %gain, and
            # current trade thesis alongside what was already here (share
            # count, P&L, stop distance) -- makes the digest answer "why
            # am I holding this and how has it done" without a separate
            # lookup, using the thesis-tracking system already in place
            # (db.get_thesis) rather than duplicating that data.
            entry_line = ""
            thesis_line = ""
            if stop_rec:
                entry_price = stop_rec.get("entry_price")
                opened_at = stop_rec.get("opened_at")
                if entry_price and current:
                    gain_pct = (current - entry_price) / entry_price
                    days_held = (datetime.now(timezone.utc) - opened_at).days if opened_at else None
                    days_str = f", {days_held}d held" if days_held is not None else ""
                    entry_line = f", entry ${entry_price:,.2f}{days_str}, {gain_pct:+.1%}"

                try:
                    thesis = db.get_thesis(p.symbol)
                    if thesis:
                        latest = thesis.get("latest") or thesis.get("original") or {}
                        summary = (latest.get("thesis_summary") or "").strip()
                        if summary:
                            # Keep short -- this runs per position in an
                            # already-long digest, not the place for the
                            # full multi-sentence reasoning.
                            if len(summary) > 140:
                                summary = summary[:137] + "..."
                            thesis_line = f"\n    💭 {summary}"
                except Exception as e:
                    log.debug(f"[{p.symbol}] thesis lookup failed for digest: {e}")

            # Today's analyst verdicts on the holding, so a day of reviews
            # with no action shows (audit 11-06 17:34 #8).
            verdict_line = ""
            try:
                day_start = datetime.combine(today_et, datetime.min.time(), tzinfo=_et).astimezone(timezone.utc)
                vs = db.get_verdict_day_summary(p.symbol, day_start)
                if vs.get("n"):
                    counts = ", ".join(f"{k} {v}" for k, v in sorted(vs["by_signal"].items()))
                    last = vs["last"]
                    verdict_line = (f"\n    📋 Today: {vs['n']} verdict{'s' if vs['n'] != 1 else ''} ({counts}); "
                                    f"last {last['signal']} c{last['conviction']}")
            except Exception as e:
                log.debug(f"[{p.symbol}] verdict summary failed for digest: {e}")

            positions_text.append(
                f"{p.symbol}: {p.qty:.0f}sh{entry_line}, P&amp;L ${float(p.unrealized_pl):+,.0f}{dist}{thesis_line}{verdict_line}"
            )

        catalysts_text, catalysts_label = [], None
        try:
            from catalyst_service.client import query_events
            from market_calendar import NYSE_HOLIDAYS
            # Through the next NYSE session, so a Friday digest shows Monday's
            # events (and the weekend's), held names first (audit 11-06 17:34 #8).
            tomorrow = today_et + timedelta(days=1)
            next_session = tomorrow
            while next_session.weekday() >= 5 or next_session in NYSE_HOLIDAYS:
                next_session += timedelta(days=1)
            events = query_events(start=tomorrow.isoformat(), end=next_session.isoformat())
            held = {p.symbol for p in positions}
            events = sorted(events, key=lambda e: e.get("ticker") not in held)
            dated = next_session != tomorrow
            catalysts_text = [(f"{e.get('event_date')} " if dated else "")
                              + f"{e.get('ticker')}: {e.get('event_type')}"
                              + (" (held)" if e.get("ticker") in held else "") for e in events]
            if dated:
                catalysts_label = f"Catalysts through the next session ({next_session.strftime('%a %b %d')})"
        except Exception as e:
            log.debug(f"Catalyst lookup unavailable for digest: {e}")

        pending_count = len(db.get_pending_approvals())
        from config import TRADING_ENV as _TRADING_ENV
        halted = db.get_state(f"trading_halted_{_TRADING_ENV}", "false") == "true"
        ingestion_issues = _get_stale_ingestion_sources()

        atr_fallback_tickers = None
        try:
            from risk_manager import atr_fallback_tickers_today
            atr_fallback_tickers = atr_fallback_tickers_today()
        except Exception as e:
            log.debug(f"ATR fallback tickers unavailable for digest: {e}")

        exits_text = _digest_exits_today(today_et, _et)
        book_text = _digest_book_lines(positions, pv, getattr(account, "cash", None))

        alerts.send_daily_digest(
            portfolio_value=pv, day_pl=day_pl, day_pl_pct=day_pl_pct,
            spy_pl_pct=spy_pl_pct, positions_text=positions_text,
            exits_text=exits_text, book_text=book_text,
            catalysts_text=catalysts_text, catalysts_label=catalysts_label,
            pending_count=pending_count,
            halted=halted, ingestion_issues=ingestion_issues,
            atr_fallback_tickers=atr_fallback_tickers,
            dead_sources=dead_sources,
        )
    except Exception as e:
        log.error(f"send_daily_digest failed: {e}")
        raise self.retry(exc=e, countdown=300)


@app.task(name="tasks.flag_orphan_outcomes")
def flag_orphan_outcomes():
    """Open trade_outcomes rows whose ticker isn't held get orphaned_at set:
    stale-stop cleanup deletes the stop record but leaves the outcome open
    when no exit fill is found (professor M111; 108 of 113 pilot rows open).
    Held tickers come from the fresh portfolio snapshot, not IBKR. An empty
    snapshot is skipped: stale and flat look the same."""
    import db
    held = _held_qty_tickers(15)
    if not held:
        log.warning("flag_orphan_outcomes: no fresh held positions in the snapshot; skipped")
        return None
    newly, total = db.flag_orphan_outcomes(held)
    log.info(f"flag_orphan_outcomes: {newly} newly flagged, {total} open outcome rows flagged orphaned")
    return total


@app.task(name="tasks.review_plan_level_hit")
def review_plan_level_hit(ticker: str, kind: str, level: str, price: float | None = None):
    """A held name hit its plan level; review it now (PLAN_LEVEL_REVIEW_ENABLED,
    default off). See agents.crew.review_plan_level."""
    try:
        from agents.crew import review_plan_level
        result = review_plan_level(ticker, kind, level, price)
        return (result or {}).get("action")
    except Exception as e:
        log.error(f"[{ticker}] review_plan_level_hit failed: {e}")
        return None


@app.task(name="tasks.review_red_flag_hit")
def review_red_flag_hit(ticker: str, cls: str, title: str, day: str | None = None):
    """A held name had a red-flag headline; review it now
    (RED_FLAG_REVIEW_ENABLED). See agents.crew.review_red_flag."""
    try:
        from agents.crew import review_red_flag
        result = review_red_flag(ticker, cls, title, day)
        return (result or {}).get("action")
    except Exception as e:
        log.error(f"[{ticker}] review_red_flag_hit failed: {e}")
        return None


def _plan_exited(plan: dict, held: dict) -> bool | None:
    """Record-only (limitations audit 2026-11-08 11:07 #2): whether the
    plan's position was sold after the plan was made (a trade_outcomes exit
    after it, entry bounded by the revision chain's first plan, as
    agents.plans.observe checks). A plan stays active until its next
    verdict (PLAN_CLOSE_ON_EXIT off pending G75), so a held_seed plan for a
    name sold and not re-analysed keeps logging level hits; this lets a
    reader tell those rows apart. False when the name is held, None when
    nothing is held (stale snapshot) or the lookup fails."""
    if plan["ticker"] in held:
        return False
    if not held:
        return None
    try:
        import db
        entered = (db.plan_root_created_at(plan["id"]) if plan.get("revision")
                   else None) or plan["created_at"]
        return bool(db.outcome_closed_since(plan["ticker"], plan["created_at"], entered_since=entered))
    except Exception as e:
        log.debug(f"[{plan['ticker']}] plan {plan['id']} exit lookup failed: {e}")
        return None


_PLAN_COMPILED_FIRST_KEY = "helios:plan_compiled_first:{plan_id}:{level}"


def _plan_compiled_hit_record(plan: dict, price, today, r, held: dict, now=None) -> dict | None:
    """Record only (config PLAN_COMPILED_HIT_SHADOW_ENABLED): one
    plan_compiled_hit activity row when one of the plan's compiled levels
    (agents.plans.compiled_level_state) is crossed for the first time since
    the plan was made. A level's first-crossed time is kept in Redis
    (_PLAN_COMPILED_FIRST_KEY, PLAN_COMPILED_HIT_FIRST_TTL_S) and set only
    after the row is written, so a failed write is retried next tick. Only
    plans with compiled levels (levels_source set; NULL before 11-04 and for
    held_seed plans seeded before the 1135 load). The row: env, plan_id, plan_source, levels_source,
    held, price_source ("snapshot" for a held name, else None), newly_crossed
    and per level crossed / direction / first_crossed_at / pct_vs_level /
    reason; no price. Queues nothing, touches no PLAN_LEVEL_HIT field.
    Returns the row's extra, or None. Never raises."""
    try:
        import config
        if not getattr(config, "PLAN_COMPILED_HIT_SHADOW_ENABLED", False):
            return None
        if not plan.get("levels_source"):
            return None
        import db
        from datetime import datetime, timezone
        from agents.plans import compiled_level_state
        now = now or datetime.now(timezone.utc)
        state = compiled_level_state(plan, price, today)
        newly = []
        for name, rec in state.items():
            key = _PLAN_COMPILED_FIRST_KEY.format(plan_id=plan["id"], level=name)
            first = r.get(key)
            if isinstance(first, bytes):
                first = first.decode()
            rec["first_crossed_at"] = first
            if rec["crossed"] is True and first is None:
                rec["first_crossed_at"] = now.isoformat(timespec="seconds")
                newly.append(name)
        if not newly:
            return None
        extra = {"env": config.TRADING_ENV, "plan_id": plan["id"], "plan_source": plan.get("source"),
                 "levels_source": plan.get("levels_source"), "held": plan["ticker"] in held,
                 "price_source": "snapshot" if price is not None else None,
                 "newly_crossed": newly, "levels": state}
        ok = db.log_activity_direct(
            "plan_compiled_hit", plan["ticker"],
            f"plan {plan['id']}: compiled {', '.join(newly)} first crossed; record only",
            "neutral", extra)
        if not ok:
            return None
        ttl = int(getattr(config, "PLAN_COMPILED_HIT_FIRST_TTL_S", 120 * 86400))
        for name in newly:
            r.set(_PLAN_COMPILED_FIRST_KEY.format(plan_id=plan["id"], level=name),
                  state[name]["first_crossed_at"], nx=True, ex=ttl)
        return extra
    except Exception as e:
        log.debug(f"[{plan.get('ticker')}] plan compiled-hit record failed: {type(e).__name__}: {e}")
        return None


# A plan's date hits (agents.plans.level_hits: catalyst_passed, horizon_end)
# happen once per plan: once the date has passed it stays passed, so the
# watcher logs each one once per plan, not once a day. The key outlives any
# plan horizon (the hit fires after the date). Price kinds (invalidation,
# target) keep the one-day key: the price can cross again.
_PLAN_DATE_HIT_KINDS = ("catalyst_passed", "horizon_end")
_PLAN_DATE_HIT_TTL_S = 365 * 86400
_PLAN_PRICE_HIT_TTL_S = 86400


def _plan_hit_ttl(kind: str) -> int:
    return _PLAN_DATE_HIT_TTL_S if kind in _PLAN_DATE_HIT_KINDS else _PLAN_PRICE_HIT_TTL_S


@app.task(name="tasks.watch_plan_levels")
def watch_plan_levels():
    """Log-only (audit A2114-4/-7): during market hours, check every active
    shadow plan's levels and dates against the current price and write one
    PLAN_LEVEL_HIT row per plan and kind per day: what a level-triggered
    review would have re-analysed. Nothing is queued or traded. Prices come
    from the latest portfolio snapshot (held names, under 15 min old; no
    IBKR call from this worker); unheld plans get the date checks only."""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import db
        import market_data
        import stop_lock
        from agents.analyst import shadow_versions
        from agents.plans import level_hits, plan_born_past_catalyst
        if not market_data.is_market_hours():
            return 0
        today = datetime.now(ZoneInfo("America/New_York")).date()
        r = stop_lock._redis()
        held = _held_prices()
        plans_now = db.get_active_plans()
        if not held and plans_now:
            # Indistinguishable from "no level crossed" otherwise (SEF, 10-30).
            log.warning(f"watch_plan_levels: no fresh held prices (snapshot stale or missing, or "
                        f"nothing held); price checks skipped for {len(plans_now)} plan(s), "
                        f"date checks only")
        logged = 0
        for plan in plans_now:
            price = held.get(plan["ticker"])   # None when not held (no position price)
            # Record only: the compiled levels level_hits doesn't watch. Never raises.
            _plan_compiled_hit_record(plan, price, today, r, held)
            for kind, level in level_hits(plan, price, today):
                hit_key = f"helios:plan_hit:{plan['id']}:{kind}"
                # Claimed with the one-day TTL and lengthened only once the row
                # is written (an id back). A spilled or degraded write keeps the
                # one-day claim (tried again the next day, not every tick, so a
                # DB outage doesn't spill a copy per tick).
                if not r.set(hit_key, "1", nx=True, ex=_PLAN_PRICE_HIT_TTL_S):
                    continue
                from config import PLAN_LEVEL_REVIEW_ENABLED
                # At most one queued review per ticker per ET day, whatever
                # the plan or level (review of 2be84b5: two kinds in one tick
                # could stack sells).
                queued = bool(PLAN_LEVEL_REVIEW_ENABLED and plan["ticker"] in held and r.set(
                    f"helios:plan_review:{plan['ticker']}:{today.isoformat()}", "1", nx=True, ex=86400))
                # A date hit is logged once per plan, except while reviews are
                # on and this one's review wasn't queued (the day's cap taken,
                # no fresh held price, or not held yet): then the one-day key,
                # so it gets its review on a later day.
                hit_ttl = _plan_hit_ttl(kind)
                if PLAN_LEVEL_REVIEW_ENABLED and not queued:
                    hit_ttl = _PLAN_PRICE_HIT_TTL_S
                # An unheld name has no snapshot price: "no price" and a null
                # price, not "$0.00" (audit 2026-11-17 #11).
                row_id = db.log_signal(plan["ticker"], "PLAN_LEVEL_HIT", 0.0,
                              f"plan {plan['id']}: {kind} ({level}) "
                              + (f"at ${price:.2f}; " if price is not None else "no price; ")
                              + ("review queued" if queued else "would re-review"),
                              provenance={"plan_id": plan["id"], "kind": kind, "level": level,
                                          "price": price, "plan_source": plan.get("source"),
                                          # Log-only (audit 2026-11-26 08:53 #4): the plan
                                          # was written with its catalyst date already past.
                                          "born_past_catalyst": plan_born_past_catalyst(plan),
                                          "review_queued": queued,
                                          "exited_since_plan": _plan_exited(plan, held),
                                          # From exit-basis: date kinds once per plan.
                                          "hit_dedupe": ("once_per_plan"
                                                         if hit_ttl == _PLAN_DATE_HIT_TTL_S
                                                         else "daily"),
                                          **shadow_versions()})
                if row_id is None:
                    log.warning(f"[{plan['ticker']}] PLAN_LEVEL_HIT plan {plan['id']} {kind}: row not "
                                f"written (spilled or degraded); one-day key kept")
                elif hit_ttl != _PLAN_PRICE_HIT_TTL_S:
                    r.expire(hit_key, hit_ttl)
                if queued:
                    review_plan_level_hit.apply_async(
                        args=[plan["ticker"], kind, str(level), price],
                        queue=LLM_QUEUE_HELD, expires=6 * 3600)
                logged += 1
        return logged
    except Exception as e:
        log.error(f"watch_plan_levels failed: {e}")
        return 0


@app.task(name="tasks.take_portfolio_snapshot", bind=True, max_retries=3)
def take_portfolio_snapshot(self):
    """
    Takes a portfolio snapshot and logs to Supabase for the dashboard.
    Also snapshots SPY/QQQ/XLK (via yfinance — free, no extra IBKR market data
    lines) alongside it, so the equity curve can be compared to a real
    benchmark instead of only a flat starting-dollar-value line.
    """
    try:
        import db
        client    = _get_client()
        account   = client.get_account()
        positions = client.get_all_positions()

        benchmark = {}
        try:
            import yfinance as yf
            for sym in ("SPY", "QQQ", "XLK"):
                price = yf.Ticker(sym).fast_info.last_price
                if price:
                    benchmark[sym] = float(price)
        except Exception as e:
            log.debug(f"Benchmark snapshot fetch failed (non-critical): {e}")

        # The stop record's entry beside the broker's average cost: the broker
        # can move its basis without a trade (an IBKR wash-sale adjustment
        # raised NVDA's 12.5% overnight on 11-06), and the brief reads the
        # broker figure (audit 11-06 05:33 #4). Record only; None if unread.
        try:
            record_entry = {r.get("ticker"): r.get("entry_price") for r in db.get_all_position_stops()}
        except Exception as e:
            log.debug(f"Snapshot stop-record read failed (non-critical): {e}")
            record_entry = {}
        try:   # how each record's entry_price was set (migration 85, professor m590)
            entry_source = db.get_entry_price_sources()
        except Exception as e:
            log.debug(f"Snapshot entry-source read failed (non-critical): {e}")
            entry_source = {}

        def _basis_gap(avg, rec):
            try:
                return round(float(avg) / float(rec) - 1, 4) if rec and float(rec) > 0 else None
            except (TypeError, ValueError):
                return None

        db.log_snapshot(
            total_value=float(account.portfolio_value),
            cash=float(account.cash),
            positions={
                p.symbol: {
                    "qty":              float(p.qty),
                    "market_value":     float(p.market_value),
                    "avg_entry_price":  float(p.avg_entry_price),
                    "unrealized_pl":    float(p.unrealized_pl),
                    "record_entry_price": record_entry.get(p.symbol),
                    "record_entry_source": entry_source.get(p.symbol),
                    "basis_gap_frac":    _basis_gap(p.avg_entry_price, record_entry.get(p.symbol)),
                }
                for p in positions
            },
            benchmark=benchmark or None,
        )
    except Exception as e:
        log.error(f"take_portfolio_snapshot failed: {e}")
        raise self.retry(exc=e, countdown=60)


# ── New tasks: safety, earnings, outcomes, pruning ────────────────────────────

# A deferred entry whose scheduled retry_deferred_entry was lost (worker or
# broker restart, a dropped eta) sat FAILED with nothing to touch it again.
# Alert only: the check never executes, retries, expires or edits a row.
DEFERRED_STUCK_SLACK_MINUTES = 40   # after the expected retry; 45 min for the 5-min re-checks
_DEFERRED_STUCK_ALERTED_KEY = "deferred_entry_stuck_alerted_{env}"
_DEFERRED_RETRY_RAN_KEY = "deferred_entry_retry_ran_{env}"
_DEFERRED_STATE_KEEP_DAYS = 7


def _deferred_state_load(key_fmt: str) -> dict:
    import db
    from config import TRADING_ENV
    try:
        data = json.loads(db.get_state(key_fmt.format(env=TRADING_ENV)) or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _deferred_state_save(key_fmt: str, data: dict) -> None:
    """Writes {approval id: iso time}, dropping entries older than
    _DEFERRED_STATE_KEEP_DAYS so the set stays small."""
    from datetime import datetime, timedelta, timezone
    import db
    from config import TRADING_ENV
    cutoff = datetime.now(timezone.utc) - timedelta(days=_DEFERRED_STATE_KEEP_DAYS)
    kept = {}
    for k, v in data.items():
        try:
            if datetime.fromisoformat(v) >= cutoff:
                kept[str(k)] = v
        except Exception:
            continue
    db.set_state(key_fmt.format(env=TRADING_ENV), json.dumps(kept, sort_keys=True))


def _note_deferred_retry_ran(approval_id: int) -> None:
    """Records that a retry_deferred_entry ran for this approval. A run that
    leaves the row FAILED without rewriting it (the re-size re-check) would
    otherwise look like a lost retry to _check_stuck_deferred_entries."""
    try:
        from datetime import datetime, timezone
        ran = _deferred_state_load(_DEFERRED_RETRY_RAN_KEY)
        ran[str(approval_id)] = datetime.now(timezone.utc).isoformat()
        _deferred_state_save(_DEFERRED_RETRY_RAN_KEY, ran)
    except Exception as e:
        log.warning(f"_note_deferred_retry_ran(#{approval_id}) failed: {e}")


def _mark_deferred_stuck_alerted(approval_id: int) -> None:
    from datetime import datetime, timezone
    alerted = _deferred_state_load(_DEFERRED_STUCK_ALERTED_KEY)
    alerted[str(approval_id)] = datetime.now(timezone.utc).isoformat()
    _deferred_state_save(_DEFERRED_STUCK_ALERTED_KEY, alerted)


def _deferred_retry_due_at(row: dict, ran_at=None):
    """When the retry for a deferred row should have run (UTC). A market-closed
    deferral is due at the next session open after it was written (overnight,
    weekends and holidays included); the timed re-checks (gap, stale price)
    after their longest delay. A retry run recorded after the row's last write
    left it FAILED for a re-size re-check, due DEFERRED_RECHECK_RETRY_MINUTES
    after that run."""
    from datetime import timedelta, timezone
    from config import GAP_CONFIRMATION_RETRY_MINUTES, STALE_PRICE_RETRY_MINUTES
    updated = row["updated_at"]
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    if ran_at is not None and ran_at > updated:
        return ran_at + timedelta(minutes=DEFERRED_RECHECK_RETRY_MINUTES)
    if "market closed" in (row.get("status_reason") or ""):
        from market_data import next_market_open
        return next_market_open(updated)
    return updated + timedelta(minutes=max(GAP_CONFIRMATION_RETRY_MINUTES, STALE_PRICE_RETRY_MINUTES))


def _check_stuck_deferred_entries(now=None) -> list[int]:
    """Alert once per deferred entry whose retry is more than
    DEFERRED_STUCK_SLACK_MINUTES past due. Reads pending_approvals and never
    writes it. Returns the ids alerted. Never raises."""
    try:
        from datetime import datetime, timedelta, timezone
        import alerts
        import db
        now = now or datetime.now(timezone.utc)
        rows = db.get_deferred_entries()
        if not rows:
            return []
        alerted = _deferred_state_load(_DEFERRED_STUCK_ALERTED_KEY)
        ran = _deferred_state_load(_DEFERRED_RETRY_RAN_KEY)
        slack = timedelta(minutes=DEFERRED_STUCK_SLACK_MINUTES)
        new = []
        for row in rows:
            aid = str(row["id"])
            if aid in alerted:
                continue
            try:
                ran_at = datetime.fromisoformat(ran[aid]) if aid in ran else None
                late = _deferred_retry_due_at(row, ran_at) + slack
                if now <= late:
                    continue
            except Exception as e:
                log.warning(f"stuck deferred check: approval #{aid} skipped: {e}")
                continue
            why = (row.get("status_reason") or "")[len(db.DEFERRED_REASON_PREFIX):].strip()[:160]
            # "Hasn't run by", not "never ran": a busy ops queue can still
            # run a late eta task (professor m485 nit).
            from zoneinfo import ZoneInfo
            by = late.astimezone(ZoneInfo("America/New_York")).strftime("%m-%d %H:%M ET")
            alerts._send(
                f"⚠️ DEFERRED ENTRY STUCK — {row.get('ticker', '?')} approval #{aid} "
                f"({row.get('action', '?')}) was deferred ({why}) but its retry hadn't run by {by}. "
                f"Nothing was executed; check and re-approve or expire.")
            log.error(f"stuck deferred check: approval #{aid} {row.get('ticker')} retry hadn't run "
                      f"by {by} ({why})")
            alerted[aid] = datetime.now(timezone.utc).isoformat()
            new.append(row["id"])
        if new:
            _deferred_state_save(_DEFERRED_STUCK_ALERTED_KEY, alerted)
        return new
    except Exception as e:
        log.warning(f"_check_stuck_deferred_entries failed: {e}")
        return []


@app.task(name="tasks.auto_expire_approvals", bind=True, max_retries=2)
def auto_expire_approvals(self):
    """Auto-expire pending approvals that are past their expiry time, sweep
    stuck PROCESSING rows, and alert on deferred entries whose retry was lost."""
    try:
        import db
        import alerts
        count = db.expire_stale_approvals()
        if count:
            log.info(f"Auto-expired {count} stale approval(s)")
            alerts._send(f"⏰ {count} recommendation(s) expired without a decision.")
        stuck = db.sweep_stuck_processing()
        if stuck:
            # The order may have gone out before the status write was lost.
            names = ", ".join(f"#{i} {a} {t}" for i, t, a in stuck)
            log.error(f"Swept {len(stuck)} approval(s) stuck in PROCESSING: {names}")
            alerts._send(f"⚠️ STUCK APPROVAL(S) CLEARED\n{names} sat in PROCESSING over "
                         f"{db.STUCK_PROCESSING_MINUTES} min and are now FAILED. Check TWS for a fill "
                         f"on each: one may have executed. They won't be retried automatically "
                         f"(a scheduled retry is skipped); re-approve if still wanted.")
        _check_stuck_deferred_entries()
    except Exception as e:
        log.error(f"auto_expire_approvals failed: {e}")
        raise self.retry(exc=e, countdown=60)


@app.task(name="tasks.refresh_earnings_calendar", bind=True, max_retries=2)
def refresh_earnings_calendar(self):
    """Refresh earnings dates for all 75 watchlist tickers via yfinance."""
    try:
        from ingestion.earnings_calendar import refresh_all_earnings
        count = refresh_all_earnings()
        log.info(f"Earnings calendar refreshed: {count} tickers updated")
    except Exception as e:
        log.error(f"refresh_earnings_calendar failed: {e}")
        raise self.retry(exc=e, countdown=300)


_EARNINGS_CONSENSUS_SOFT_LIMIT_S = 20 * 60
# The loop stops fetching this long before the soft limit, so the run ends
# with a row per ticker and a heartbeat instead of at the limit.
_EARNINGS_CONSENSUS_DEADLINE_MARGIN_S = 2 * 60
# The per-event record after the fetch (ingestion/earnings_events.py) writes
# for at most this long, well inside the margin above.
_EARNINGS_EVENTS_BUDGET_S = 60


@app.task(name="tasks.refresh_earnings_consensus", bind=True, max_retries=0,
          soft_time_limit=_EARNINGS_CONSENSUS_SOFT_LIMIT_S, time_limit=25 * 60)
def refresh_earnings_consensus(self):
    """Append today's earnings consensus and surprise history per watchlist
    ticker (ingestion/earnings_consensus.py). Log-only: nothing the analyst
    sees, no gate and no routing reads it. Not retried: a missed day is a
    gap in the series, and a retry can't fill it with that day's values.
    At the soft time limit, SoftTimeLimitExceeded reaches the except below
    and records the failed heartbeat."""
    snapshots: dict = {}
    try:
        from ingestion.earnings_consensus import refresh_all_earnings_consensus
        counts = refresh_all_earnings_consensus(
            deadline_s=_EARNINGS_CONSENSUS_SOFT_LIMIT_S - _EARNINGS_CONSENSUS_DEADLINE_MARGIN_S,
            on_record=snapshots.__setitem__)
        _heartbeat_ok("earnings_consensus", counts.get("written", 0))
    except Exception as e:
        log.warning(f"refresh_earnings_consensus failed: {type(e).__name__}: {e}")
        _heartbeat_fail("earnings_consensus", f"{type(e).__name__}: {e}")
        return
    # Record only (ingestion/earnings_events.py): per-event pre/post rows
    # from the same snapshots, no further fetch. Inside the deadline margin,
    # bounded by its own budget; never raises.
    try:
        from ingestion.earnings_events import record_events
        import db
        record_events(snapshots, db.TRADING_ENV, budget_s=_EARNINGS_EVENTS_BUDGET_S)
    except Exception as e:
        log.warning(f"earnings event record failed: {type(e).__name__}: {e}")


@app.task(name="tasks.refresh_macro_calendar", bind=True, max_retries=2)
def refresh_macro_calendar(self):
    """Upsert the FOMC/CPI/jobs-report/election calendar (2026-08-30, user
    request) -- see ingestion/macro_calendar.py's module docstring for why
    this is a maintained table rather than a live feed."""
    try:
        from ingestion.macro_calendar import refresh_macro_calendar as _refresh
        count = _refresh()
        log.info(f"Macro calendar refreshed: {count} events upserted")
    except Exception as e:
        log.error(f"refresh_macro_calendar failed: {e}")
        raise self.retry(exc=e, countdown=300)


@app.task(name="tasks.refresh_sector_calendar", bind=True, max_retries=2)
def refresh_sector_calendar(self):
    """Derive sector-level earnings-cluster events from the already-
    refreshed per-ticker earnings calendar (2026-08-30, user request).
    Scheduled after refresh-earnings so it sees this week's fresh dates."""
    try:
        from ingestion.sector_calendar import refresh_sector_calendar as _refresh
        count = _refresh()
        log.info(f"Sector calendar refreshed: {count} cluster events upserted")
    except Exception as e:
        log.error(f"refresh_sector_calendar failed: {e}")
        raise self.retry(exc=e, countdown=300)


@app.task(name="tasks.alert_catalyst_conflicts", bind=True, max_retries=2)
def alert_catalyst_conflicts(self):
    """Ping Telegram for unresolved catalyst conflicts inside the next 10 days."""
    try:
        from datetime import date, timedelta
        import alerts
        from catalyst_service.storage import query_events

        today = date.today().isoformat()
        end = (date.today() + timedelta(days=10)).isoformat()
        conflicts = query_events(start=today, end=end, confidence="conflicting")
        for event in conflicts:
            alerts.send_catalyst_conflict(
                ticker=event["ticker"],
                event_type=event["event_type"],
                window_start=event.get("window_start"),
                window_end=event.get("window_end"),
                note=event.get("thesis_note"),
            )
        if conflicts:
            log.warning(f"Catalyst conflicts alerted: {len(conflicts)}")
    except Exception as e:
        log.error(f"alert_catalyst_conflicts failed: {e}")
        raise self.retry(exc=e, countdown=300)


IMPLAUSIBLE_READS_BEFORE_HALT = 3


def _log_would_halt_daily_loss(pv: float, now=None) -> None:
    """Log-only daily-loss halt (audit 2026-11-02 19:27 #10, roadmap 01(c)):
    Helios has no daily loss limit. On each plausible equity read in
    check_portfolio_drawdown, compare it with the first portfolio snapshot
    of the ET day with a positive value (a $0 cold-start read is skipped and
    counted, professor m266) and write one activity_feed row (stage risk_shadow,
    would_halt_daily_loss) the first time in the day the loss is past
    config.DAILY_LOSS_SHADOW_PCT (a placeholder; the threshold is Luke's).
    Never sets the halt flag. Never raises."""
    try:
        import math
        import db
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        from config import DAILY_LOSS_SHADOW_PCT, TRADING_ENV
        from agents.analyst import shadow_versions
        if not math.isfinite(pv) or pv <= 0:
            return
        now = now or datetime.now(timezone.utc)
        et_now = now.astimezone(ZoneInfo("America/New_York"))
        day_start = et_now.replace(hour=0, minute=0, second=0, microsecond=0)
        first = db.get_first_snapshot_since(day_start)
        base = float(first["total_value"]) if first else 0.0
        if not math.isfinite(base) or base <= 0:
            return
        pnl_pct = (pv - base) / base
        if pnl_pct > -DAILY_LOSS_SHADOW_PCT:
            return
        key = f"would_halt_daily_loss_logged_{TRADING_ENV}"
        today = et_now.date().isoformat()
        if db.get_state(key, "") == today:
            return
        written = db.log_activity(
            "risk_shadow", "", f"would halt (daily loss): equity {pnl_pct:+.2%} vs the day's "
            f"first snapshot, shadow threshold -{DAILY_LOSS_SHADOW_PCT:.1%}", "neutral",
            {"would_halt_daily_loss": True, "day_pnl_pct": round(pnl_pct * 100, 3),
             "threshold_pct": round(DAILY_LOSS_SHADOW_PCT * 100, 3),
             "baseline_at": str(first.get("timestamp")), "et_date": today,
             "baseline_skipped_nonpositive": first.get("skipped_nonpositive"),
             **shadow_versions()})
        if written:      # as _log_would_reassess: a failed write retries next cycle
            db.set_state(key, today)
    except Exception as e:
        log.debug(f"would_halt_daily_loss log failed: {e}")


@app.task(name="tasks.check_portfolio_drawdown", bind=True, max_retries=2)
def check_portfolio_drawdown(self):
    """
    Circuit breaker: sets the persisted trading_halted flag when drawdown
    from the high-water mark exceeds MAX_DRAWDOWN_PCT, and maintains the HWM.
    """
    failed = will_retry = False
    try:
        import db
        import alerts
        from config import START_VALUE, MAX_DRAWDOWN_PCT, TRADING_ENV

        # Keys scoped by TRADING_ENV (high_water_mark_paper vs
        # high_water_mark_live, etc.) -- found 2026-08-14: an unscoped
        # "high_water_mark" held paper's ~$1.09M baseline, and reconnecting
        # live (~$2k) would hit the implausible-value guard below on EVERY
        # check, not just a transient bad read (what that guard is actually
        # for) -- silently disabling this exact circuit breaker for live.
        hwm_key    = f"high_water_mark_{TRADING_ENV}"
        halted_key = f"trading_halted_{TRADING_ENV}"
        reason_key = f"halt_reason_{TRADING_ENV}"
        breach_key = f"drawdown_breach_count_{TRADING_ENV}"
        implausible_key = f"drawdown_implausible_count_{TRADING_ENV}"
        rebase_key = f"hwm_rebase_candidate_{TRADING_ENV}"

        client = _get_client()
        pv     = float(client.get_account().portfolio_value)

        # Maintain the persisted high-water mark (seed from START_VALUE,
        # which is itself TRADING_ENV-derived — see config.py)
        hwm = float(db.get_state_strict(hwm_key) or START_VALUE)   # M142: no default on a failed read

        # Plausibility guard: a transient broker read of $0 (e.g. an IBKR
        # clientId collision or cold-morning connection race) previously
        # computed as a 100% drawdown and latched the halt flag until a
        # manual /resume — reject readings that can't be a real single-step
        # move instead of trusting them.
        if pv <= 0 or pv < 0.5 * hwm:
            log.warning(f"Implausible portfolio value ${pv:,.2f} (HWM ${hwm:,.2f}) — "
                       f"skipping drawdown check, not updating HWM")
            db.set_state(breach_key, "0")
            # A persistent "implausible" read is either a stale baseline (from
            # 2026-10-11 the live HWM was the $1M paper default and the breaker
            # was off) or a real collapse. It used to rebase the HWM to the
            # current value after 3 reads, so a real collapse would have
            # re-armed the breaker below it instead of halting (audit
            # A1031-0853-4). Now it fails closed: halt buys, alert, and keep
            # the value as a candidate that /rebase applies after a human
            # looks.
            implausible = int(db.get_state_strict(implausible_key, "0") or 0) + 1 if pv > 0 else 0
            db.set_state(implausible_key, str(implausible))
            if implausible >= IMPLAUSIBLE_READS_BEFORE_HALT:
                db.set_state(rebase_key, str(pv))
                # Plain read: a failed one returns "false" and sets the halt (fails closed).
                if db.get_state(halted_key, "false") != "true":
                    from config import IMPLAUSIBLE_HALT_REASON_PREFIX
                    not_saved = db.set_state_verified([
                        (halted_key, "true"),
                        (reason_key, f"{IMPLAUSIBLE_HALT_REASON_PREFIX} on {implausible} checks; "
                                     f"/rebase after checking")])
                    # Logged and alerted either way, marked when the flag couldn't be
                    # confirmed saved (M149): a retry would see it set and stay silent.
                    halt_saved = halted_key not in not_saved
                    db.log_halt_event("auto_halt", "drawdown_task", "implausible reads",
                                      implausible_reads=implausible, verified=halt_saved)
                    log.critical(f"Drawdown check: {implausible} consecutive implausible reads "
                                 f"(value under half of {hwm_key}) — trading HALTED")
                    try:
                        alerts._send(
                            f"🛑 Trading HALTED ({TRADING_ENV}): account value read under half the "
                            f"high-water mark on {implausible} checks in a row.\n"
                            f"Either the baseline is stale or the account really fell. Check TWS. "
                            f"If the value is right and the baseline is stale, send /rebase to "
                            f"make it the new high-water mark and resume. /resume clears the flag "
                            f"without touching the baseline, but each buy still re-checks and is "
                            f"blocked while the value reads under half of it, and the halt returns "
                            f"after 3 more low reads (about 90 min)."
                            + ("" if halt_saved else "\n⚠️ The halt flag could not be confirmed "
                               "saved; check /status and send /halt if it isn't set.")
                        )
                    except Exception:
                        pass
            return
        db.set_state(implausible_key, "0")
        if db.get_state(rebase_key, ""):
            db.set_state(rebase_key, "")   # a plausible read: no reset pending
        _log_would_halt_daily_loss(pv)     # log-only shadow; never halts

        if pv > hwm:
            db.set_state(hwm_key, str(pv))
            hwm = pv

        drawdown = (hwm - pv) / hwm if hwm > 0 else 0

        if drawdown >= MAX_DRAWDOWN_PCT:
            # Require 2 consecutive breaching reads (this task runs every 30
            # min) before halting — a single noisy tick shouldn't be enough,
            # only a sustained drawdown.
            breach_count = int(db.get_state_strict(breach_key, "0") or 0) + 1
            db.set_state(breach_key, str(breach_count))
            if breach_count < 2:
                log.warning(f"Drawdown {drawdown:.1%} breach #1 — waiting for confirmation "
                           f"before halting")
                return
            already_halted = db.get_state(halted_key, "false") == "true"
            not_saved = db.set_state_verified([
                (halted_key, "true"),
                (reason_key, f"Auto: drawdown {drawdown:.1%} from HWM ${hwm:,.2f}")])
            halt_saved = halted_key not in not_saved
            log.critical(f"DRAWDOWN LIMIT HIT: {drawdown:.1%} — trading HALTED"
                         + ("" if halt_saved else " (flag not confirmed saved)"))
            if not already_halted:
                db.log_halt_event("auto_halt", "drawdown_task", "drawdown",
                                  drawdown_pct=round(drawdown, 4), verified=halt_saved)
                alerts.send_halt_alert(pv, hwm)
                if not halt_saved:
                    alerts._send("⚠️ The drawdown halt flag could not be confirmed saved; check "
                                 "/status and send /halt if it isn't set.")
        else:
            db.set_state(breach_key, "0")
            log.debug(f"Drawdown: {drawdown:.1%} (limit: {MAX_DRAWDOWN_PCT:.0%})")
    except Exception as e:
        failed = True
        # Only a run with no retry left counts as a failed check (M146).
        will_retry = self.request.retries < self.max_retries
        log.error(f"check_portfolio_drawdown failed: {e}")
        raise self.retry(exc=e, countdown=60)
    finally:
        if not (failed and will_retry):
            _monitor_health("portfolio_drawdown", failed)


# Stops that refused a cancel from _fix_overstop (a cross-client stop shows
# PendingCancel for ~3 min, then reverts: MRVL 08-04, ibkr.cancel_order).
# In system_state, not memory: reconcile runs in other processes. Kept for
# _CANCEL_REFUSED_TTL_S after the last write.
_CANCEL_REFUSED_KEY = "stop_cancel_refused_{}"
_CANCEL_REFUSED_TTL_S = 24 * 3600


def _cancel_refused_ids(ticker: str) -> set:
    """Identities (risk_manager._stop_identity) of the ticker's stops that
    refused an earlier cancel; empty when none, expired or unreadable."""
    import db
    from datetime import datetime, timezone
    try:
        raw = db.get_state(_CANCEL_REFUSED_KEY.format(ticker))
        if not raw:
            return set()
        rec = json.loads(raw)
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(rec["at"])).total_seconds()
        if age > _CANCEL_REFUSED_TTL_S:
            return set()
        return {(s["kind"], s["id"]) for s in rec.get("stops", []) if s.get("kind") == "perm"}
    except Exception as e:
        log.warning(f"[{ticker}] refused-cancel record unreadable ({e}); treated as none")
        return set()


def _remember_cancel_refused(ticker: str, refused: list, present: list) -> None:
    """Add stops that did not cancel to the ticker's refused-cancel record,
    keeping earlier entries still among the open orders (present). Only
    stops with a permId: an orderId isn't stable across clientIds and
    sessions, so one without is not recorded and the next fix treats it as
    before (cancelled with the rest; cover only while working). Never
    raises: without the record the next fix cancels everything again, as
    before."""
    import db
    import risk_manager
    from datetime import datetime, timezone
    try:
        keep = _cancel_refused_ids(ticker) & {risk_manager._stop_identity(o) for o in present}
        stops = [{"kind": k, "id": i} for k, i in sorted(keep, key=str)]
        for o in refused:
            kind, oid = risk_manager._stop_identity(o)
            if kind == "perm" and (kind, oid) not in keep:
                keep.add((kind, oid))
                stops.append({"kind": kind, "id": oid})
        db.set_state(_CANCEL_REFUSED_KEY.format(ticker), json.dumps(
            {"at": datetime.now(timezone.utc).isoformat(), "stops": stops}))
    except Exception as e:
        log.warning(f"[{ticker}] could not record stops that refused a cancel: {e}")


# Phrases in _fix_overstop lines about a cancel that has not gone through;
# they repeat while a stop refuses, so their alerts are throttled per ticker.
# "won't cancel and exceed" (stops over the position: a short if they fill)
# is not among them and is never throttled.
_CANCEL_REFUSED_PHRASES = ("refused a cancel",)
_CANCEL_NOTE_PHRASES = ("still being cancelled",) + _CANCEL_REFUSED_PHRASES


def _stop_fix_alert_due(ticker: str, msg: str) -> bool:
    """Whether to send a _fix_overstop line as an alert. A line reporting a
    placed stop is always sent, and so is a 🚨 about stops that won't cancel
    and exceed the position. A 🚨 about recorded stops that refused a cancel
    and cover the position has its own throttle key (stop_cancel_refused_<T>),
    so no informational line can hold it back; other lines about a cancel
    still in flight or settled around a refused stop share
    stop_cancelling_<T>. Everything else is sent. An unreadable throttle
    sends."""
    if msg.startswith("🔧") and "placed a stop" in msg:
        return True
    if msg.startswith("🚨"):
        if not any(p in msg for p in _CANCEL_REFUSED_PHRASES):
            return True
        key = f"stop_cancel_refused_{ticker}"
    elif any(p in msg for p in _CANCEL_NOTE_PHRASES):
        key = f"stop_cancelling_{ticker}"
    else:
        return True
    try:
        return _reconcile_alert_due(key)
    except Exception as e:
        log.warning(f"[{ticker}] cancel alert throttle unreadable ({e}); sending")
        return True


def _overstop_guarded_level(ticker: str, stop_price, last: float, resting: list | None,
                            alerts_out: list | None = None) -> float:
    """The recorded stop through the above-market guard
    (risk_manager._stop_below_market, config.STOP_GUARD_MODE; shadow by
    default: a row and an info alert, the level unchanged) for the reconcile
    resize. The callers' refusal of a recorded stop not below the last price
    runs first, so the guard sees a level below last and returns it; it
    guards the placement if that order changes. last is the caller's own
    read, not a fill; resting is the caller's resting-stop read. alerts_out:
    the guard's alert texts are appended there for the caller to send after
    its place (_send_alert_texts), not sent between its cancel and place.
    Never raises: a failure returns stop_price as given."""
    try:
        import risk_manager
        return risk_manager._stop_below_market(ticker, float(stop_price), None, last,
                                               "Reconcile stop resize", path="overstop_resize",
                                               resting=resting, price_is_fill=False,
                                               alerts_out=alerts_out,
                                               # The resize may have just cancelled.
                                               # No effect today: resting is always
                                               # the caller's read, never unread.
                                               cancel_window=True)
    except Exception as e:
        log.warning(f"[{ticker}] reconcile resize guard failed ({type(e).__name__}: {e})")
        return stop_price


def _fix_refused_over_position(ticker: str, mine: list, refused, held: float,
                               stop_price: float, last: float, recheck_try: int = 1) -> str:
    """_fix_overstop when recorded stops that refused a cancel are, while
    working, bigger than the position (a partial sale since, say): if they
    fill, the account goes short. Their cancel is retried once per fix; our
    stops stay unless that cancel lands, so the position is never left to
    the refused stops alone. The alert is never throttled."""
    import db
    import execution
    cancelling_now = execution._CANCELLING_STATUSES
    over = [o for o in mine if refused(o) and o.get("status") not in cancelling_now]
    over_qty = sum(float(o["qty"]) for o in over)
    for o in over:
        try:
            manage_cancel_order(int(o["order_id"]), symbol=ticker, perm_id=o.get("perm_id"))
        except Exception as e:
            log.warning(f"[{ticker}] cancel retry of refused stop {o['order_id']} failed: {e}")
    stuck = _resting_sell_stops(ticker)
    for _ in range(_CANCEL_SETTLE_LOOKS):
        if not any(refused(o) and o.get("status") in cancelling_now for o in stuck):
            break
        import time
        time.sleep(5)
        stuck = _resting_sell_stops(ticker)
    if any(refused(o) for o in stuck):
        ids = ", ".join(str(o["order_id"]) for o in over)
        return (f"🚨 {ticker}: stop order(s) {ids} for {over_qty:g} shares won't cancel and "
                f"exceed the {held:g} held (a short if they fill); cancel retried, our stop "
                f"left in place — cancel them in TWS now")
    ours = sum(float(o["qty"]) for o in stuck if o.get("status") not in cancelling_now)
    need = round(held - ours, 4)
    if need > 0:
        guard_alerts: list = []   # sent after the place, or if it raises
        try:
            placed = float(_overstop_guarded_level(ticker, stop_price, last, stuck, guard_alerts))
            result = manage_stop_place(ticker, need, placed, market_price=last)
            db.set_stop_broker_order_id(ticker, result["order_id"])
        finally:
            _send_alert_texts(guard_alerts)
        return (f"🔧 {ticker}: the refused stop(s) over the {held:g} held cancelled on retry; "
                f"placed a stop for {need:g} @ ${placed:.2f}")
    if ours > held + 1e-6:
        # Ours alone are now over the position: the re-check trims them.
        queued = _queue_stop_coverage_recheck(ticker, recheck_try)
        return (f"⚠️ {ticker}: the refused stop(s) over the {held:g} held cancelled on retry; "
                f"our stops for {ours:g} shares are over-stopped against the {held:g} held"
                + (", re-check queued" if queued else ", reconcile re-checks"))
    return (f"🔧 {ticker}: the refused stop(s) over the {held:g} held cancelled on retry; "
            f"our stops cover {ours:g}")


@locked_by_ticker(lambda ticker, *a, **k: ticker,
                  on_busy=lambda: "over-stop fix skipped: ticker busy (next cycle)")
def _fix_overstop(ticker: str, fresh_qty: float | None = None, allow_cancel: bool = True,
                  max_qty: float | None = None, recheck_try: int = 1,
                  no_cancel_reason: str | None = None, outcome_out: dict | None = None) -> str:
    """Re-read under the lock and make resting SELL stops cover exactly the
    position at the recorded stop. Over-covered: cancel, re-read what is
    still resting (a cross-client stop may refuse to cancel, A2253-6) and
    place stops only for what is left uncovered. Under-covered (A2253-4),
    including no stop at all (A0053-2): add a stop for the uncovered shares.
    Never places a stop at or above the last price, which would sell at
    once. Returns a line for log/alert.

    fresh_qty: the signed quantity a fresh positions read showed for a ticker
    the portfolio cache reads flat (reconcile's `disagree`). It stands in for
    the position only while the cache still shows none, and then this never
    cancels: it only adds a stop for uncovered shares. allow_cancel=False
    (reconcile while the position reads disagree) likewise never cancels or
    shrinks: an over-cover is only reported.

    max_qty: the smaller of the two position reads while they disagree.
    Stops are sized against min(position qty, max_qty), so they never exceed
    the smaller read; resting stops already at or above it get a report and
    nothing is added or cancelled.

    A stop still being cancelled (execution._CANCELLING_STATUSES) is never
    counted as cover when sizing the stop placed: once the cancel lands it
    would leave the position bare. If one is still cancelling, a
    recheck_stop_coverage is queued (recheck_try: which one this is) for the
    over-stop it leaves if the broker rejects the cancel.

    Stops that did not cancel are recorded (_remember_cancel_refused). A
    later fix doesn't cancel them again: it cancels only the other stops, by
    id, and sizes ours to the shares the refused stops leave (none, with a
    🚨, when they cover the position alone), so coverage settles instead of
    every fix cancelling our stop and re-sending the doomed cancel.

    outcome_out (optional dict): "disagree_over_cover" is set to the line
    (no emoji) when stops exceed the position but nothing was cancelled
    because the position reads disagree, for recheck_stop_coverage to look
    again. When an over-cover cancel is about to be sent (set before the
    call, so one that raises counts too; also before the refused-stop
    retry), "cancel_sent" True, "sized_signed" (the signed count this fix
    sized from), "mkt_sell_working" (a working market SELL lowered the count
    covered) and "cancel_at" (UTC) are set, for reconcile's trim fresh
    check. The returned text is the same either way."""
    import db
    import execution
    import ibkr
    try:
        pos = next((p for p in ibkr.get_client().get_all_positions() if p.symbol == ticker), None)
        from_fresh = pos is None and fresh_qty is not None
        signed = float(pos.qty) if pos else (float(fresh_qty) if from_fresh else 0.0)
        held = round(abs(signed), 4)
        open_orders = ibkr.get_open_orders()
        mine = [o for o in _working_sell_stops(open_orders) if o["ticker"] == ticker]
        resting = sum(float(o["qty"]) for o in mine)
        cancelling_qty = sum(float(o["qty"]) for o in mine
                             if o.get("status") in execution._CANCELLING_STATUSES)
        # Never size stops past the smaller position read.
        capped = max_qty is not None and float(max_qty) < held - 1e-6
        if capped:
            held = round(max(float(max_qty), 0.0), 4)
        # Shares a working market SELL is already selling need no stop
        # (professor M129).
        mkt_sell = _working_mkt_sell_qty(open_orders, ticker) if signed > 0 else 0.0
        if signed > 0:
            held = max(round(held - mkt_sell, 4), 0.0)
    except Exception as e:
        return f"⚠️ {ticker}: stop-coverage re-check failed ({e}); check TWS"
    if signed < 0:
        # A SELL stop on a short adds to it (professor M63).
        return f"🚨 {ticker}: broker shows a SHORT of {signed:g}; no stop placed — check TWS now"
    if capped and resting >= held - 1e-6:
        how = "exceed" if resting > held + 1e-6 else "already match"
        body = (f"{ticker}: resting stops for {resting:g} shares {how} the smaller position "
                f"read ({held:g}) while the reads disagree; nothing added or cancelled")
        if outcome_out is not None and resting > held + 1e-6:
            outcome_out["disagree_over_cover"] = body
        return f"🚨 {body} — check the position and its stops in TWS"
    if abs(resting - held) <= 1e-6:
        return f"{ticker}: stop coverage fine on re-check ({resting:g} vs {held:g})"
    stop_price = (db.get_position_stop(ticker) or {}).get("stop_price")
    if not stop_price or held <= 0:
        return (f"🚨 {ticker}: resting stops for {resting:g} shares but {held:g} held and no "
                f"recorded stop to rebuild from — fix the stops in TWS")
    try:
        last = float(ibkr.get_latest_price(ticker) or 0)
    except Exception:
        last = 0.0
    if not last or float(stop_price) >= last:
        return (f"🚨 {ticker}: stops cover {resting:g} of {held:g} shares; recorded stop "
                f"${float(stop_price):.2f} is not below the last price "
                f"({'unknown' if not last else f'${last:.2f}'}), so nothing was placed — "
                f"set the stop in TWS")
    label = (f"stops covered {resting:g} shares but {held:g} held" if resting > held
             else f"stops covered only {resting:g} of {held:g} shares")
    if no_cancel_reason and resting > held:
        # Not a disagreement: the cross-check couldn't be made. Reconcile
        # checks it with its own reads; no alert from here.
        return (f"{ticker}: {label}; {no_cancel_reason}, so nothing cancelled — "
                f"reconcile checks it")
    if (from_fresh or not allow_cancel or max_qty is not None) and resting > held:
        body = f"{ticker}: {label} while the position reads disagree; nothing cancelled"
        if outcome_out is not None:
            outcome_out["disagree_over_cover"] = body
        return f"🚨 {body} — check the stops in TWS"
    def mark_cancel():
        # Before the first cancel call, so a cancel that raises still counts.
        if outcome_out is not None and not outcome_out.get("cancel_sent"):
            from datetime import datetime, timezone
            outcome_out.update(cancel_sent=True, sized_signed=round(signed, 4),
                               mkt_sell_working=mkt_sell > 1e-6,
                               cancel_at=datetime.now(timezone.utc))
    try:
        if resting > held:
            import risk_manager
            cancelling_now = execution._CANCELLING_STATUSES
            refused_ids = _cancel_refused_ids(ticker)

            def refused(o):
                return risk_manager._stop_identity(o) in refused_ids
            # Refused stops count as cover only while working: one still
            # showing the cancel may yet land.
            refused_cover = round(sum(float(o["qty"]) for o in mine
                                      if refused(o) and o.get("status") not in cancelling_now), 4)
            if refused_ids and refused_cover > held + 1e-6:
                mark_cancel()
                return _fix_refused_over_position(ticker, mine, refused, held, stop_price, last,
                                                  recheck_try)
            target = round(max(held - refused_cover, 0.0), 4)
            others = [o for o in mine if not refused(o) and o.get("status") not in cancelling_now]
            sent = False
            if not any(refused(o) for o in mine):
                mark_cancel()
                manage_cancel_stop_orders_for(ticker)
                sent = True
            elif sum(float(o["qty"]) for o in others) > target + 1e-6:
                # Only the stops that didn't refuse: the refused ones stay.
                mark_cancel()
                for o in others:
                    manage_cancel_order(int(o["order_id"]), symbol=ticker, perm_id=o.get("perm_id"))
                sent = True
            stuck = _resting_sell_stops(ticker) if sent else list(mine)
            # A slow cancel often lands within seconds; look again (up to
            # _CANCEL_SETTLE_LOOKS x 5 s) before sizing (professor note on
            # A0253-1).
            for _ in range(_CANCEL_SETTLE_LOOKS if sent else 0):
                if not any(o.get("status") in cancelling_now for o in stuck if not refused(o)):
                    break
                import time
                time.sleep(5)
                stuck = _resting_sell_stops(ticker)
            rest = [o for o in stuck if not refused(o)]
            working = [o for o in rest if o.get("status") not in cancelling_now]
            stuck_qty = sum(float(o["qty"]) for o in working)
            cancelling_qty = round(sum(float(o["qty"]) for o in rest) - stuck_qty, 4)
            if sent and (working or cancelling_qty > 0):
                _remember_cancel_refused(ticker, rest, stuck)
            if refused_ids and refused_cover >= held - 1e-6:
                ids = ", ".join(str(o["order_id"]) for o in stuck if refused(o))
                return (f"🚨 {ticker}: stop order(s) {ids} for {refused_cover:g} shares refused a "
                        f"cancel (won't cancel) and cover the {held:g} held; nothing placed — "
                        f"cancel them in TWS if they aren't wanted")
            if stuck_qty > target + 1e-6:
                ids = ", ".join(str(o["order_id"]) for o in working)
                return (f"🚨 {ticker}: stop order(s) {ids} for {stuck_qty:g} shares won't cancel "
                        f"and exceed the {target:g} held — cancel them in TWS")
            need = round(target - stuck_qty, 4)
            if not sent and need <= 0:
                still = round(sum(float(o["qty"]) for o in mine if refused(o)) - refused_cover, 4)
                return (f"{ticker}: stop coverage settled around stop(s) that refused a cancel "
                        f"({refused_cover:g} working, {still:g} still showing the cancel, "
                        f"{stuck_qty:g} ours vs {held:g} held); nothing cancelled")
        else:
            need = round(held - (resting - cancelling_qty), 4)
            stuck = list(mine)
        if need > 0:
            guard_alerts: list = []   # sent after the place, or if it raises
            try:
                stop_price = _overstop_guarded_level(ticker, stop_price, last, stuck, guard_alerts)
                result = manage_stop_place(ticker, need, float(stop_price), market_price=last)
                db.set_stop_broker_order_id(ticker, result["order_id"])
            finally:
                _send_alert_texts(guard_alerts)
    except Exception as e:
        return f"🚨 {ticker}: {label}; fix failed ({e}) — check TWS now"
    pending = ""
    if cancelling_qty > 0:
        queued = _queue_stop_coverage_recheck(ticker, recheck_try)
        pending = (f"; {cancelling_qty:g} shares of stops still being cancelled"
                   + (", re-check queued" if queued else ", reconcile re-checks"))
    if need <= 0:
        return (f"⚠️ {ticker}: {label}; stop(s) that did not cancel cover the {held:g} held, "
                f"nothing placed{pending} — check the stops in TWS")
    return f"🔧 {ticker}: {label}; placed a stop for {need:g} @ ${float(stop_price):.2f}{pending}"


def _fix_overstop_safe(ticker: str, **kwargs) -> str:
    """_fix_overstop for the reconcile loops: one ticker's failure must not
    skip the remaining tickers and section 3 (audit 02:53, A0253-7)."""
    try:
        return _fix_overstop(ticker, **kwargs)
    except Exception as e:
        log.error(f"[{ticker}] stop coverage fix crashed: {e}")
        return f"🚨 {ticker}: stop coverage fix failed ({e}) — check TWS"


def _recheck_position_reads(ticker: str) -> dict | None:
    """_fix_overstop arguments for recheck_stop_coverage, from the same two
    reads reconcile compares: the portfolio cache _fix_overstop sizes from
    and a fresh reqPositions() read. If they disagree (an ADD the cache
    hasn't caught up with), the fix only adds and never cancels, sized to
    the smaller read, as in reconcile. A fresh read that fails or doesn't
    show the ticker (reconcile treats an empty read as a possible
    reconnect gap) is no cross-check: add-only, unsized, and an over-cover
    is left to reconcile without an alert. A non-empty fresh read without
    the ticker may be a real flat (zero positions are left out of it):
    None, and the re-check does nothing. Reads that disagree on the sign
    get max_qty 0, as reconcile's _smaller_read: no SELL stop is added."""
    import ibkr
    try:
        fresh_all = ibkr.get_fresh_stock_positions()
    except Exception as e:
        log.warning(f"[{ticker}] stop coverage re-check: fresh position read failed ({e}); "
                    f"no cancels this time")
        return {"allow_cancel": False, "no_cancel_reason": "the fresh position read failed"}
    if fresh_all and not fresh_all.get(ticker):
        log.warning(f"[{ticker}] stop coverage re-check: the fresh position read shows other "
                    f"positions but not {ticker} (flat?); nothing done, reconcile checks it")
        return None
    if not fresh_all.get(ticker):
        log.warning(f"[{ticker}] stop coverage re-check: the fresh position read is empty "
                    f"(a reconnect gap?); no cancels this time")
        return {"allow_cancel": False,
                "no_cancel_reason": f"the fresh position read doesn't show {ticker}"}
    fresh = float(fresh_all[ticker])
    try:
        pos = next((p for p in ibkr.get_client().get_all_positions() if p.symbol == ticker), None)
        cache = float(pos.qty) if pos else 0.0
    except Exception as e:
        log.warning(f"[{ticker}] stop coverage re-check: position read failed ({e}); "
                    f"no cancels this time")
        return {"allow_cancel": False, "no_cancel_reason": "the position read failed"}
    if abs(fresh - cache) <= 1e-6:
        return {}
    log.warning(f"[{ticker}] stop coverage re-check: position reads disagree (cache {cache:g}, "
                f"fresh {fresh:g}); adding only, sized to the smaller")
    if cache * fresh < 0:
        log.error(f"[{ticker}] stop coverage re-check: position reads disagree on sign (cache "
                  f"{cache:g}, fresh {fresh:g}); no SELL stop added")
        smaller = 0.0
    else:
        smaller = abs(fresh) if not cache else min(abs(fresh), abs(cache))
    kw = {"allow_cancel": False, "max_qty": smaller}
    if not cache:
        kw["fresh_qty"] = fresh
    return kw


# Re-checks after a restore placed over a stop still being cancelled: one
# per minute while that cancel is pending, then reconcile takes over.
_COVERAGE_RECHECK_TRIES = 6   # last look ~360 s: past a ~180 s cross-client revert
# 5 s looks _fix_overstop gives its own cancel before sizing the stop.
_CANCEL_SETTLE_LOOKS = 3
_RECHECK_COUNTDOWN_S = 60
# The per-ticker "a re-check is queued and hasn't run" key lives this long,
# less than the countdown, so it is gone before that run starts: a request
# it skips always has a run after it (none can fall between a chain's last
# look and the key's removal).
_RECHECK_DEDUPE_S = 50
_RECHECK_KEY = "stop_recheck_pending:{}"
# Left by a request the dedupe skipped, for the queued run it relies on: that
# run counts as its first look and its follow-ups restart at attempt 2, so a
# skip next to a chain's last look still gets _COVERAGE_RECHECK_TRIES looks.
# It outlives the dedupe key and the countdown, so the run finds it.
_RECHECK_RESTART_KEY = "stop_recheck_restart:{}"
_RECHECK_RESTART_S = 600
# Rare windows where a request is still lost: a crash between the SET NX and
# apply_async, a follow-up's apply_async failing, an ETA task redelivered
# after a restart (the key long gone). Reconcile's coverage check backs them up.
_RECHECK_REDIS_TIMEOUT_S = 1.0
_RECHECK_REDIS_CLIENT = None


def _recheck_redis():
    """The Redis client for the re-check dedupe keys: one per process, kept
    as stop_lock._redis keeps its own, with 1 s socket timeouts, so a hung
    Redis holds the caller's ticker lock about a second per call, not a
    connect plus a read each time (patched in tests)."""
    global _RECHECK_REDIS_CLIENT
    if _RECHECK_REDIS_CLIENT is None:
        import redis
        _RECHECK_REDIS_CLIENT = redis.Redis.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"),
            socket_timeout=_RECHECK_REDIS_TIMEOUT_S,
            socket_connect_timeout=_RECHECK_REDIS_TIMEOUT_S)
    return _RECHECK_REDIS_CLIENT


def _recheck_take_restart(ticker: str) -> bool:
    """Whether a request the dedupe skipped left its restart marker
    (_RECHECK_RESTART_KEY) for this run; the marker is taken (deleted).
    False when Redis is unreadable: the chain counts on as before. Never
    raises."""
    try:
        if _recheck_redis().delete(_RECHECK_RESTART_KEY.format(ticker)):
            log.info(f"[{ticker}] stop coverage re-check: a request was skipped for this run; "
                     f"its follow-up looks restart the count")
            return True
    except Exception as e:
        log.warning(f"[{ticker}] stop coverage re-check: restart marker unreadable "
                    f"({type(e).__name__}: {e})")
    return False


def _recheck_put_restart(ticker: str) -> None:
    """Write the restart marker back: a run that took it (_recheck_take_restart)
    and then stops without a look leaves it for the next run. Never raises."""
    try:
        _recheck_redis().set(_RECHECK_RESTART_KEY.format(ticker), "1", ex=_RECHECK_RESTART_S)
    except Exception as e:
        log.warning(f"[{ticker}] stop coverage re-check: restart marker not written back "
                    f"({type(e).__name__}: {e})")


def _queue_stop_coverage_recheck(ticker: str, attempt: int = 1) -> bool:
    """Queue recheck_stop_coverage in 60 s, unless attempt is past
    _COVERAGE_RECHECK_TRIES. Never raises: on a failure the position is left
    to reconcile. True when a re-check is queued: this call's, or (attempt 1)
    one already queued for ticker that hasn't run yet, so a second caller
    within the minute (an ADD's whole-position stop and a re-protect) doesn't
    start a second chain. A skipped request leaves a restart marker
    (_recheck_take_restart), so the run it relies on restarts the count and
    it keeps its full _COVERAGE_RECHECK_TRIES; if the marker can't be
    written, it is queued instead. The chain's own next looks (attempt > 1)
    always queue. The key is in Redis (_RECHECK_KEY, _RECHECK_DEDUPE_S); an
    unreadable Redis queues as before: a missing re-check is worse than a
    duplicate."""
    if attempt > _COVERAGE_RECHECK_TRIES:
        log.warning(f"[{ticker}] stop coverage re-check: {attempt - 1} tries done; "
                    f"reconcile checks the coverage")
        return False
    key = _RECHECK_KEY.format(ticker)
    rcli = None
    try:
        rcli = _recheck_redis()
        if attempt == 1:
            if not rcli.set(key, "1", nx=True, ex=_RECHECK_DEDUPE_S):
                # The queued run counts as this request's first look; the
                # marker restarts that run's follow-up count. A failed write
                # raises to the queue-anyway path below.
                rcli.set(_RECHECK_RESTART_KEY.format(ticker), "1", ex=_RECHECK_RESTART_S)
                log.info(f"[{ticker}] stop coverage re-check already queued (runs within a "
                         f"minute); not queued again, its follow-ups restart the count")
                return True
        else:
            rcli.set(key, "1", ex=_RECHECK_DEDUPE_S)
    except Exception as e:
        log.warning(f"[{ticker}] stop coverage re-check dedupe unreadable "
                    f"({type(e).__name__}: {e}); queued anyway")
        rcli = None
    try:
        recheck_stop_coverage.apply_async(args=[ticker], kwargs={"attempt": attempt},
                                          countdown=_RECHECK_COUNTDOWN_S)
        return True
    except Exception as e:
        log.error(f"[{ticker}] could not queue the stop coverage re-check ({e}); "
                  f"reconcile checks the coverage")
        if rcli is not None:
            try:
                rcli.delete(key)   # nothing queued: don't skip the next request
            except Exception:
                pass
        return False


@app.task(name="tasks.recheck_stop_coverage", max_retries=0)
def recheck_stop_coverage(ticker: str, attempt: int = 1):
    """Queued ~60 s after a stop restore that went on while another stop
    for ticker was still being cancelled (execution._queue_coverage_recheck).
    If that cancel was rejected, both stops rest and _fix_overstop trims
    them back to the position. While a cancel is still pending it waits
    another minute instead: _fix_overstop would count the cancelling stop
    as cover and could leave the position bare once it lands. After
    _COVERAGE_RECHECK_TRIES the 15-min reconcile handles it.

    The pending check and the fix run under one ticker lock, so no other
    stop change gets in between (the lock is re-entrant: _fix_overstop's
    own nests inside it).

    A request the dedupe skipped for this run (_recheck_take_restart): this
    run is its first look, so the follow-up is attempt 2, and attempt 1 when
    the ticker is busy (no look yet)."""
    import execution
    restart = _recheck_take_restart(ticker)
    nxt = 2 if restart else attempt + 1
    try:
        with ticker_lock(ticker):
            try:
                pending = any(o.get("status") in execution._CANCELLING_STATUSES
                              for o in _resting_sell_stops(ticker))
            except Exception as e:
                log.warning(f"[{ticker}] stop coverage re-check: stops unreadable ({e}); "
                            f"reconcile checks it")
                if restart:
                    _recheck_put_restart(ticker)   # no look: the skipped request's stays
                return
            if pending:
                if _queue_stop_coverage_recheck(ticker, nxt):
                    log.info(f"[{ticker}] stop coverage re-check: a cancel is still pending; "
                             f"again in 60 s")
                return
            reads = _recheck_position_reads(ticker)
            if reads is None:
                # Maybe flat, maybe a reconnect gap that clears within a
                # minute: look again (the chain stays capped).
                _queue_stop_coverage_recheck(ticker, nxt)
                return
            fix_out: dict = {}
            msg = _fix_overstop_safe(ticker, recheck_try=nxt, outcome_out=fix_out, **reads)
            over = fix_out.get("disagree_over_cover")
            if over and _queue_stop_coverage_recheck(ticker, nxt):
                # The cache can still show an ADD's pre-fill count after a
                # minute: look again while the chain lasts (capped), not
                # leave the over-stop to a reconcile with agreeing reads.
                # The last try keeps the 🚨.
                msg = f"⚠️ {over} yet; re-checking in 60 s"
    except stop_lock.TickerBusy:
        if _queue_stop_coverage_recheck(ticker, 1 if restart else attempt + 1):
            log.info(f"[{ticker}] stop coverage re-check: ticker busy; again in 60 s")
        return
    log.info(f"[{ticker}] stop coverage re-check after a restore: {msg}")
    if msg.startswith(("🔧", "🚨", "⚠️")) and _stop_fix_alert_due(ticker, msg):
        try:
            import alerts
            alerts._send(f"STOP RECONCILE — {msg}")
        except Exception:
            pass


# The completed-orders read behind an orphan cancel's line: one per reconcile
# run, shared by its orphans, and short so sections 2-3 (the naked-position
# stops) aren't held up. A timeout still drops the session (_bounded_req: the
# read shares a fixed request key with open orders and positions).
_ORPHAN_STATUS_READ_TIMEOUT_S = 5.0


def _orphan_broker_state(o: dict, cache: dict | None) -> tuple[str | None, float | None]:
    """(status, filled_qty) of an orphaned stop after its cancel, from today's
    completed orders (by permId): the completed row's status and filled
    quantity, ("Working", None) when it is not among them, (None, None) when
    it can't be told (no permId, a failed or timed-out read). The cancel ran
    on the orders worker, so its poll status is not in this process. cache
    holds the run's one read ("rows"; None after a failure); None reads
    without sharing."""
    perm = o.get("perm_id")
    if not perm:
        return None, None
    cache = {} if cache is None else cache
    if "rows" not in cache:
        try:
            import ibkr
            cache["rows"] = ibkr.get_completed_orders(timeout=_ORPHAN_STATUS_READ_TIMEOUT_S)
        except Exception as e:
            cache["rows"] = None
            log.warning(f"[{o.get('ticker')}] orphan stop {o.get('order_id')}: completed-orders "
                        f"read failed ({type(e).__name__}); status unknown this run")
    if cache["rows"] is None:
        return None, None
    for c in cache["rows"]:
        if c.get("perm_id") == int(perm):
            return c.get("status") or None, c.get("filled_qty")
    return "Working", None


def _orphan_filled_line(o: dict, status: str | None, filled) -> str | None:
    """The line for an orphaned stop that sold shares (Filled, or part filled
    before its cancel): with no position held, a short. None if it didn't."""
    what = f"SELL {o['qty']} {o['ticker']} orderId={o['order_id']}"
    try:
        part = float(filled or 0) > 0
    except (TypeError, ValueError):
        part = False
    if status == "Filled":
        return (f"🚨 Orphaned stop FILLED while being cancelled: {what} (status Filled) — "
                f"shares were sold with no position held; check TWS for a short")
    if part:
        return (f"🚨 Orphaned stop part-FILLED ({float(filled):g} filled, status {status}): "
                f"{what} — shares were sold with no position held; check TWS for a short")
    return None


def _orphan_cancel_fail_line(o: dict, status: str | None, filled=None) -> str:
    """The action line for an orphaned stop whose cancel was not confirmed,
    by the broker's status. A fill on a flat account is a short."""
    sold = _orphan_filled_line(o, status, filled)
    if sold:
        return sold
    what = f"SELL {o['qty']} {o['ticker']} orderId={o['order_id']}"
    if status in ("Cancelled", "ApiCancelled"):
        return (f"Orphaned stop cancel not confirmed in time: {what} now reads {status} at "
                f"the broker; the next cycle checks it is gone")
    if status == "Inactive":
        return (f"Could NOT cancel orphaned stop: {what} is Inactive at the broker (status "
                f"Inactive, not a confirmed cancel) — verify in TWS")
    return (f"Could NOT cancel orphaned stop: {what} (status {status or 'unknown'}) — likely "
            f"owned by a different clientId or the cancel was rejected, needs manual cancel "
            f"in TWS")


def _cancel_orphan_stop(o: dict, pending_key: str, all_actions: list, new_actions: list,
                        completed: dict | None = None) -> None:
    """reconcile_stop_orders section 1: cancel an orphaned stop confirmed on
    two cycles. A cancel the broker doesn't confirm keeps pending_key, so the
    next cycle retries; its line names the broker's status and alerts at
    most once per orderId per throttle window (cancel_fail_<orderId>). Either
    way a stop that sold shares (filled, or part filled before the cancel)
    gets the check-for-a-short line. completed: the run's shared
    completed-orders read (_orphan_broker_state)."""
    import db
    if manage_cancel_order(o["order_id"], symbol=o["ticker"], perm_id=o.get("perm_id")):
        status, filled = _orphan_broker_state(o, completed)
        msg = _orphan_filled_line(o, status, filled) or (
               f"Cancelled ORPHANED stop: SELL {o['qty']} {o['ticker']} "
               f"@ ${o['stop_price'] or 0:.2f} (no position held on 2 consecutive "
               f"checks — would have shorted)")
        all_actions.append(msg)
        db.set_state(pending_key, "")
        # Found 2026-07-27: this was deliberately left unthrottled
        # on the assumption a successful cancel can't recur for
        # the same order -- SNDK proved that wrong (a cross-
        # clientId order whose status transiently reads
        # "cancelled" in cancel_order's own check without the
        # cancel actually sticking at the broker), firing the
        # identical message ~33x in one trading day. Same
        # order_id-keyed throttle as the other two branches below.
        if _reconcile_alert_due(f"orphan_cancelled_{o['order_id']}"):
            new_actions.append(msg)
    else:
        status, filled = _orphan_broker_state(o, completed)
        msg = _orphan_cancel_fail_line(o, status, filled)
        all_actions.append(msg)
        if _reconcile_alert_due(f"cancel_fail_{o['order_id']}"):
            new_actions.append(msg)


def _reconcile_alert_due(issue_key: str) -> bool:
    """Gate re-alerting the same unresolved reconciliation issue. A standing
    condition (e.g. one position missing a stop) used to re-fire every
    15-minute reconcile cycle — ~96 identical Telegram messages/day. Only
    the first sighting of an issue_key, or one after the throttle window
    has elapsed, is "due"; touching the state also resets the window."""
    import db
    from datetime import datetime, timezone
    from config import RECONCILE_ALERT_THROTTLE_HOURS
    state_key = f"reconcile_alert_{issue_key}"
    last = db.get_state(state_key)
    now = datetime.now(timezone.utc)
    if last:
        try:
            if (now - datetime.fromisoformat(last)).total_seconds() < \
                    RECONCILE_ALERT_THROTTLE_HOURS * 3600:
                return False
        except ValueError:
            pass
    db.set_state(state_key, now.isoformat())
    return True


# After a held alert's send fails, its issue comes due again this long later
# (not after the full RECONCILE_ALERT_THROTTLE_HOURS, and not on every pass).
_HELD_ALERT_RETRY_S = 1800


def _reconcile_alert_retry_soon(issue_key: str) -> None:
    """After _reconcile_alert_due(issue_key) claimed the issue and the send
    then failed: re-stamp it so the issue is due again _HELD_ALERT_RETRY_S
    from now. A failed send then neither spends the whole throttle window
    (a later sighting within it would be silenced, though nothing went out)
    nor turns into a send every reconcile pass while Telegram is down (or
    when a send that reached the chat still reports a failure). Raises on a
    failed write; the caller logs it."""
    import db
    from datetime import datetime, timedelta, timezone
    from config import RECONCILE_ALERT_THROTTLE_HOURS
    window_s = float(RECONCILE_ALERT_THROTTLE_HOURS) * 3600
    stamp = datetime.now(timezone.utc) - timedelta(seconds=max(0.0, window_s - _HELD_ALERT_RETRY_S))
    db.set_state(f"reconcile_alert_{issue_key}", stamp.isoformat())


# Reconcile's multi-cycle confirmations (the orphan and stale-record markers,
# the empty-read counter) count a cycle only this long after the last one, so
# the task's own Celery retries (+2/+4 min) can't stand in for later cycles.
_RECONCILE_MIN_CYCLE_S = 600


def _reconcile_now():
    """The clock reconcile's cycle markers use (a seam for tests)."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _pending_marker_ready(key: str) -> bool:
    """Two-cycle marker: True once the marker was armed at least
    _RECONCILE_MIN_CYCLE_S ago. Otherwise arms it (when missing or
    unreadable; a young marker keeps its time) and returns False."""
    import db
    from datetime import datetime
    now = _reconcile_now()
    raw = db.get_state(key)
    if raw:
        try:
            return (now - datetime.fromisoformat(raw)).total_seconds() >= _RECONCILE_MIN_CYCLE_S
        except (TypeError, ValueError):
            pass
    db.set_state(key, now.isoformat())
    return False


def _reconcile_cycle_alert_due(issue_key: str) -> bool:
    """Once-per-reconcile-cycle gate for an alert that must go out on every
    cycle while its condition holds: True unless the same key fired less
    than _RECONCILE_MIN_CYCLE_S ago (the task's own Celery retries). An
    unreadable or unsavable marker counts as due, so the alert still goes."""
    import db
    from datetime import datetime
    state_key = f"reconcile_cycle_alert_{issue_key}"
    now = _reconcile_now()
    try:
        raw = db.get_state(state_key)
        if raw and (now - datetime.fromisoformat(raw)).total_seconds() < _RECONCILE_MIN_CYCLE_S:
            return False
    except Exception:
        pass
    try:
        db.set_state(state_key, now.isoformat())
    except Exception:
        pass
    return True


# An empty fresh positions read while stop records exist confirms a ticker
# flat only on this many consecutive reconcile cycles with the cache empty too.
_EMPTY_READ_CONFIRM_CYCLES = 3
_EMPTY_READ_KEY = "flat_empty_reads_{ticker}"   # "<count>|<iso time of the last count>"
_EMPTY_READ_GAP_S = 2400                         # a longer gap restarts the count
_empty_read_store_alert_at = 0.0                 # in-process: the store itself may be down


def _count_empty_flat_reads(tickers) -> tuple[set[str], list[str], list[str]] | None:
    """Count one more cycle with both position reads empty for each ticker.
    Returns (tickers still waiting, tickers confirmed flat this cycle, tickers
    seen for the first time), or None when the counter store can't be read
    or written; then nothing is confirmed, with an alert at most hourly."""
    import db
    import time as _time
    from datetime import datetime
    global _empty_read_store_alert_at
    now = _reconcile_now()
    waiting: set[str] = set()
    confirmed: list[str] = []
    first: list[str] = []
    try:
        for ticker in sorted(tickers):
            key = _EMPTY_READ_KEY.format(ticker=ticker)
            raw = db.get_state_strict(key, "") or ""
            n, age = 0, None
            if raw:
                count, _, at = raw.partition("|")
                try:
                    age = (now - datetime.fromisoformat(at)).total_seconds()
                    if age <= _EMPTY_READ_GAP_S:
                        n = int(count)
                except (TypeError, ValueError):
                    n, age = 0, None
            if n and age is not None and age < _RECONCILE_MIN_CYCLE_S:
                counted = False   # too soon after the last count (a retry): row left as is
            else:
                n += 1
                counted = True
                if db.set_state_verified([(key, f"{n}|{now.isoformat()}")]):
                    raise RuntimeError(f"{key} did not save")
            if counted and n == 1:
                first.append(ticker)
            if n < _EMPTY_READ_CONFIRM_CYCLES:
                waiting.add(ticker)
            elif counted and n == _EMPTY_READ_CONFIRM_CYCLES:
                confirmed.append(ticker)
    except Exception as e:
        log.error(f"reconcile_stop_orders: empty-read counter unavailable ({e}); nothing is "
                  f"confirmed flat this cycle")
        if _time.monotonic() - _empty_read_store_alert_at >= 3600 or not _empty_read_store_alert_at:
            _empty_read_store_alert_at = _time.monotonic()
            try:
                import alerts
                alerts._send(f"⚠️ STOP CHECK: the broker shows no positions but stop records exist "
                             f"for {', '.join(sorted(tickers))}, and the confirmation counter can't "
                             f"be read or saved ({e}). Nothing is cancelled or deleted until it can.")
            except Exception as e2:
                log.error(f"reconcile_stop_orders: could not send the counter alert: {e2}")
        return None
    return waiting, confirmed, first


def _clear_empty_flat_reads(tickers) -> None:
    import db
    for ticker in tickers:
        try:
            db.set_state(_EMPTY_READ_KEY.format(ticker=ticker), "")
        except Exception as e:
            log.warning(f"[{ticker}] could not reset the empty-read counter: {e}")


_MISSING_HELD_KEY = "reconcile_fresh_missing_held_since"
_MISSING_HELD_ALERT_S = 1800   # ~2 cycles of the block before it goes to Telegram


def _note_missing_held(missing: list[str], blocked, flat_stopped=(), empty_fresh: bool = False) -> None:
    """Track how long the confirming read has kept leaving out held tickers.
    Past _MISSING_HELD_ALERT_S it alerts (throttled): the cache may show a
    position the broker no longer has, and while it does the other tickers'
    orphan stops can't be cleaned up (one could open a short). Clears when
    the read is complete again. While the hold is on, each flat_stopped
    ticker (flat in both reads, still with a working SELL stop) alerts every
    cycle and gets a manual action (professor M221). empty_fresh: the fresh
    read came back empty (a probable reconnect gap), so "flat" rests on the
    cache alone; the alert then says to confirm in TWS before cancelling
    (professor m304). Never raises."""
    import db
    from datetime import datetime
    try:
        if not missing:
            if db.get_state(_MISSING_HELD_KEY, ""):
                db.set_state(_MISSING_HELD_KEY, "")
            return
        now = _reconcile_now()
        raw = db.get_state(_MISSING_HELD_KEY, "") or ""
        since = last = None
        try:
            if raw:
                a, _, b = raw.partition("|")
                since = datetime.fromisoformat(a)
                last = datetime.fromisoformat(b) if b else since
        except ValueError:
            since = last = None
        # A gap since the last incomplete read (cycles with nothing looking
        # flat skip the check and can't clear the marker) starts a new episode.
        if since is None or (now - last).total_seconds() > 2 * _RECONCILE_MIN_CYCLE_S + 300:
            since = now
        db.set_state(_MISSING_HELD_KEY, f"{since.isoformat()}|{now.isoformat()}")
        _alert_held_flat_stops(flat_stopped, empty_fresh=empty_fresh)
        if (now - since).total_seconds() >= _MISSING_HELD_ALERT_S \
                and _reconcile_alert_due("fresh_read_missing_held"):
            import alerts
            alerts._send(f"🚨 STOP CHECK: the portfolio cache shows {', '.join(missing)} but fresh "
                         f"position reads have left it out since {since:%H:%M}. Orphan-stop "
                         f"cleanup for {', '.join(sorted(blocked))} is on hold until the reads "
                         f"agree; an orphan SELL stop on a flat ticker could open a short. "
                         f"Check positions and open orders in TWS.")
    except Exception as e:
        log.warning(f"reconcile_stop_orders: could not track the missing-held read: {e}")


def _touch_missing_held() -> None:
    """A cycle whose confirming read failed: an open missing-held episode
    stays open (its last-seen time moves to now, its start is kept), so a
    failed read between two incomplete ones can't restart it and hold back
    the 30-min alert (professor M222). Only a live episode is refreshed:
    with no marker, an unreadable one, or one whose last-seen time is past
    the episode gap, nothing changes. It never alerts: with the read failed,
    "flat" would rest on the cache alone. Never raises."""
    import db
    from datetime import datetime
    try:
        raw = db.get_state(_MISSING_HELD_KEY, "") or ""
        if not raw:
            return
        a, _, b = raw.partition("|")
        since = datetime.fromisoformat(a)
        last = datetime.fromisoformat(b) if b else since
        now = _reconcile_now()
        if (now - last).total_seconds() > 2 * _RECONCILE_MIN_CYCLE_S + 300:
            return   # stale: the next incomplete read starts a new episode
        db.set_state(_MISSING_HELD_KEY, f"{a}|{now.isoformat()}")
    except Exception as e:
        log.warning(f"reconcile_stop_orders: could not refresh the missing-held marker: {e}")


def _alert_held_flat_stops(tickers, empty_fresh: bool = False) -> None:
    """While the missing-held hold blocks orphan cancels: each ticker that
    reads flat but still has a working SELL stop alerts once per cycle and
    gets a manual action, since that stop could open a short. Nothing is
    cancelled here. empty_fresh: the fresh read came back empty, so only the
    cache (which can lag a held position) says flat; the text then asks for
    a TWS check before any cancel instead of saying both reads agree
    (professor m304; wording only, same cadence). Never raises."""
    import db
    for t in sorted(set(tickers or ())):
        try:
            if _reconcile_cycle_alert_due(f"hold_flat_stop_{t}"):
                import alerts
                if empty_fresh:
                    alerts._send(f"🚨 STOP CHECK — <b>{t}</b>\nReconcile is on hold: the fresh "
                                 f"positions read came back empty, which is usually a reconnect "
                                 f"gap, so {t} reads flat only in the portfolio cache, which can "
                                 f"lag. A SELL stop for {t} is still working. Do not cancel it on "
                                 f"this alert alone: first confirm in TWS that {t} has no "
                                 f"position. Only if it has none, cancel that stop, because it "
                                 f"could open a short. This repeats every stop check while the "
                                 f"hold lasts.")
                else:
                    alerts._send(f"🚨 STOP CHECK — <b>{t}</b>\nReconcile is on hold (position "
                                 f"reads disagree). {t} reads flat in both reads but a SELL stop is "
                                 f"still working. Check TWS: if {t} is really closed, cancel that "
                                 f"stop, because it could open a short. If {t} is still held, "
                                 f"ignore this. This repeats every stop check while the hold lasts.")
        except Exception as e:
            log.error(f"[{t}] could not send the held-flat-stop alert: {e}")
        try:
            try:
                already = t in json.loads(db.get_state(_MANUAL_ACTIONS_KEY) or "{}")
            except Exception:
                already = False
            if not already:   # re-opening would reset the hourly STILL OPEN clock
                text = ("reconcile is on hold (the fresh positions read came back empty, likely "
                        "a reconnect gap) and it reads flat only in the portfolio cache, with a "
                        "SELL stop still working; confirm in TWS that it has no position before "
                        "cancelling that stop (it could open a short), and leave the stop if it "
                        "is still held" if empty_fresh else
                        "reconcile is on hold (position reads disagree) and it "
                        "reads flat in both reads but a SELL stop is still "
                        "working; if it is really closed, cancel that stop (it "
                        "could open a short), if it is still held, ignore this")
                open_manual_action(t, text, clear_on_flat=False, kind=_HOLD_FLAT_STOP_KIND)
        except Exception as e:
            log.error(f"[{t}] could not open the held-flat-stop manual action: {e}")


_ACCOUNT_FLAT_HEALTHY_S = 1800        # no connectivity error or reconnect for this long
_empty_read_gate_alert_at = 0.0       # in-process hourly throttle for the gate alert


def _account_flat_gate() -> tuple[bool, str]:
    """The server's account-level view must agree before an empty-read flat
    is confirmed: stock value 0 (GrossPositionValue, else StockMarketValue)
    and a connection with no 1100/1101/2110 error or reconnect in the last
    30 min. (False, why) when either disagrees or can't be checked."""
    import ibkr
    try:
        value = float(ibkr.get_account_stock_value())
    except Exception as e:
        return False, f"the account-level position value could not be read ({e})"
    if abs(value) > 0.005:
        # No dollar amount: this text goes to the log and to Telegram.
        return False, "the account-level view shows non-zero account stock value"
    try:
        healthy = ibkr.connectivity_error_free_for(_ACCOUNT_FLAT_HEALTHY_S) is True
    except Exception as e:
        return False, f"the connection health could not be checked ({e})"
    if not healthy:
        return False, "the broker connection had a connectivity error or reconnect in the last 30 min"
    return True, ""


PARTIAL_STOP_SLIPPAGE_STAGE = "stop_slippage_partial"


def _outside_rth_calendar(et) -> bool | None:
    """Record only: the stop_slippage rows' outside_rth_calendar. True when
    the ET time is outside NYSE regular hours by market_calendar: a weekend,
    a full-day holiday, or 13:00 or later on an early close (else 09:30 to
    16:00). outside_rth beside it is unchanged (weekday 09:30-16:00 only);
    which one a reader uses is not chosen here. None when the time can't be
    read or its year is past market_calendar.CALENDAR_LAST_YEAR (no holidays
    are listed then). A table lookup, no I/O. Never raises."""
    try:
        from market_calendar import (CALENDAR_LAST_YEAR, EARLY_CLOSE, NYSE_EARLY_CLOSES,
                                     NYSE_HOLIDAYS, RTH_CLOSE, RTH_OPEN)
        day, t = et.date(), et.time()
        if day.year > CALENDAR_LAST_YEAR:
            return None
        if et.weekday() >= 5 or day in NYSE_HOLIDAYS:
            return True
        close = EARLY_CLOSE if day in NYSE_EARLY_CLOSES else RTH_CLOSE
        return not (RTH_OPEN <= t < close)
    except Exception:
        return None


def _log_stop_slippage(ticker: str, stop_price, fill: dict | None, source: str,
                       stop_order_id=None, prev_close=None, trailing_active=None,
                       stop_method=None, stage: str = "stop_slippage", ident=None,
                       extra: dict | None = None) -> bool:
    """Log-only record of how far a protective SELL stop filled from its stop
    price. After a gap a stop fills at market, below the stop, while the risk
    cap assumes the stop price is the fill. Writes one activity_feed row
    (stage stop_slippage) per stop fill, deduplicated on shadow_key
    ({env}:{ticker}:{stop order id}, else the fill time). No row when the
    record's stop price or the fill price is missing or not positive.

    stop_price, fill_price, shares and slippage_pct keep their original
    meaning on every row: the DB record's stop, and the volume-weighted price
    of ALL the symbol's unrecorded same-day SELLs (which can include a manual
    or backstop sale). Which reference a study uses is not chosen here.

    The filled order (professor M229), in added fields only:
    fill["by_order"] splits those executions by order. When exactly one of
    them is the record's stop order, or a SELL stop reconcile last saw
    resting for this ticker (_STOP_TRIGGER_CACHE_KEY), its own fill is
    matched_fill_price / matched_shares, and fill_match says how it was
    matched: stop_order_perm_id (a cached order whose orderId and permId
    agree) or stop_order_id (orderId only: one side has no permId). No match
    leaves those null, with fill_match symbol_vwap_unrecorded_sells,
    symbol_vwap_ambiguous_orders (more than one order matched) or
    symbol_vwap_perm_id_mismatch (the orderId was seen resting under a
    different permId: orderIds repeat across clientIds, so it is not ours).
    When the matched order was seen resting, broker_trigger_price is its
    last-seen trigger (trailStopPrice for a TRAIL, auxPrice otherwise),
    broker_trigger_seen_at says how old that reading is (reconcile samples
    it once a cycle, so a TRAIL may have ratcheted since), and
    slippage_vs_broker_trigger_pct compares matched_fill_price with it.
    stop_price_source is always db_record (it describes stop_price).

    prev_close: the caller's value, else the newest price_history close dated
    before the fill's ET date (prev_close_date); prev_close_null_reason says
    why it is null.

    stage, ident, extra: the defaults write the stop_slippage row above.
    _book_partial_stop_fills passes PARTIAL_STOP_SLIPPAGE_STAGE, an ident
    naming the booking (the shadow_key's last part; deduplicated within that
    stage) and extra fields merged into the row, with a fill built from the
    one booked execution. Nothing is sent or changed. Never raises; returns
    whether a row was written."""
    try:
        import math
        from datetime import datetime, time as _time
        from zoneinfo import ZoneInfo
        import db
        from config import TRADING_ENV
        from agents.analyst import shadow_versions
        if not fill:
            return False

        def _pos(v):
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f if math.isfinite(f) and f > 0 else None

        record_stop = _pos(stop_price)
        vwap = _pos(fill.get("fill_price"))
        if record_stop is None or vwap is None:
            return False
        _ny = ZoneInfo("America/New_York")
        fill_time = fill.get("fill_time")
        outside_rth = at_open = None
        outside_rth_calendar = None
        if isinstance(fill_time, datetime) and fill_time.tzinfo is not None:
            et = fill_time.astimezone(_ny)
            t = et.time()
            outside_rth = et.weekday() >= 5 or not (_time(9, 30) <= t < _time(16, 0))
            at_open = et.weekday() < 5 and _time(9, 30) <= t < _time(9, 35)
            outside_rth_calendar = _outside_rth_calendar(et)
        else:
            fill_time = None
        if ident is None:
            ident = stop_order_id if stop_order_id else (fill_time.isoformat() if fill_time else None)
        if ident is None:
            ident = datetime.now(_ny).date().isoformat()
        key = f"{TRADING_ENV}:{ticker}:{ident}"
        done = db.get_activity_shadow_keys(stage)
        if done is not None and key in done:
            return False
        shares_total = fill.get("filled_qty")
        order_ids = fill_is_stop = None
        try:
            if isinstance(fill.get("order_ids"), (list, tuple)):
                order_ids = sorted(int(i) for i in fill["order_ids"])
                if stop_order_id:
                    fill_is_stop = order_ids == [int(stop_order_id)]
        except (TypeError, ValueError):
            order_ids = fill_is_stop = None

        # Which order filled, and the trigger it was last seen resting at.
        fill_match = "symbol_vwap_unrecorded_sells"
        group = entry = None
        try:
            groups = [g for g in (fill.get("by_order") or []) if isinstance(g, dict)
                      and g.get("order_id") is not None and _pos(g.get("price"))
                      and _pos(g.get("qty"))]
            if groups:
                cached = [e for e in (_read_stop_trigger_cache() or {}).values()
                          if isinstance(e, dict) and e.get("ticker") == ticker
                          and e.get("order_id") is not None]

                def _perm_clash(g, e):
                    gp, ep = g.get("perm_id"), e.get("perm_id")
                    return (int(g["order_id"]) == int(e["order_id"]) and gp is not None
                            and ep is not None and int(gp) != int(ep))

                def _same(g, e):
                    return int(g["order_id"]) == int(e["order_id"]) and not _perm_clash(g, e)
                clashed = {id(g) for g in groups for e in cached if _perm_clash(g, e)}
                pairs = [(g, e) for g in groups for e in cached if _same(g, e)]
                if stop_order_id:
                    own = [p for p in pairs if int(p[0]["order_id"]) == int(stop_order_id)]
                    pairs = own or pairs
                    if not pairs:   # the record's order filled but was never seen resting
                        pairs = [(g, None) for g in groups
                                 if int(g["order_id"]) == int(stop_order_id)
                                 and id(g) not in clashed]
                if len(pairs) == 1:
                    group, entry = pairs[0]
                    both_perm = (entry is not None and group.get("perm_id") is not None
                                 and entry.get("perm_id") is not None)
                    fill_match = "stop_order_perm_id" if both_perm else "stop_order_id"
                elif pairs:
                    fill_match = "symbol_vwap_ambiguous_orders"
                elif clashed:
                    fill_match = "symbol_vwap_perm_id_mismatch"
        except (TypeError, ValueError, KeyError):
            group = entry = None
            fill_match = "symbol_vwap_unrecorded_sells"
        matched_price = _pos(group["price"]) if group else None
        matched_shares = float(group["qty"]) if group else None
        trigger = _pos(entry.get("trigger")) if entry else None
        trig_slip = (round((matched_price - trigger) / trigger * 100, 4)
                     if trigger is not None and matched_price is not None else None)

        pc = _pos(prev_close)
        pc_date = pc_reason = None
        pc_source = "caller" if pc is not None else None
        if pc is None:
            try:
                fill_day = (fill_time.astimezone(_ny) if fill_time else datetime.now(_ny)).date()
                bars = [b for b in (db.get_price_history(ticker, days=5) or [])
                        if str(b.get("date")) < fill_day.isoformat() and _pos(b.get("close"))]
                if bars:
                    pc, pc_date, pc_source = (float(bars[-1]["close"]), str(bars[-1]["date"]),
                                              "price_history")
                else:
                    pc_reason = "no_price_history_close_before_fill_date"
            except Exception:
                pc, pc_reason = None, "price_history_read_failed"

        stop, price, shares = record_stop, vwap, shares_total
        slip = (price - stop) / stop * 100
        return bool(db.log_activity(
            stage, ticker,
            ("partial " if stage == PARTIAL_STOP_SLIPPAGE_STAGE else "")
            + f"stop fill {ticker}: stop ${stop:.2f}, filled ${price:.2f} ({slip:+.2f}%)",
            "neutral",
            {"ticker": ticker, "stop_price": stop, "fill_price": price,
             "slippage_pct": round(slip, 4),
             "shares": float(shares) if shares is not None else None,
             "fill_time": fill_time.isoformat() if fill_time else None,
             "outside_rth": outside_rth, "at_open": at_open,
             # market_calendar's holidays and 13:00 early closes (outside_rth
             # above is weekday 09:30-16:00 only); a record, read by no one yet.
             "outside_rth_calendar": outside_rth_calendar,
             "prev_close": pc, "source": source,
             "fill_match": fill_match,
             "fill_order_ids": order_ids, "fill_is_stop_order": fill_is_stop,
             "stop_order_id": stop_order_id, "env": TRADING_ENV,
             "stop_price_source": "db_record",
             "matched_order_id": int(group["order_id"]) if group else None,
             "matched_perm_id": group.get("perm_id") if group else None,
             "matched_fill_price": matched_price, "matched_shares": matched_shares,
             "broker_trigger_price": trigger,
             "broker_trigger_seen_at": entry.get("seen_at") if trigger is not None else None,
             "broker_order_type": entry.get("order_type") if entry else None,
             "slippage_vs_broker_trigger_pct": trig_slip,
             "trailing_active": bool(trailing_active) if trailing_active is not None else None,
             "stop_method": stop_method,
             "prev_close_date": pc_date, "prev_close_source": pc_source,
             "prev_close_null_reason": pc_reason,
             **(extra or {}),
             "shadow_key": key, **shadow_versions()}))
    except Exception as e:
        log.debug(f"[{ticker}] stop slippage log failed: {e}")
        return False


_STOP_TRIGGER_CACHE_KEY = "stop_trigger_cache_{env}"
_STOP_TRIGGER_CACHE_MAX_AGE_S = 3 * 86400
_STOP_TRIGGER_CACHE_MAX = 500


def _read_stop_trigger_cache() -> dict | None:
    """The last-seen triggers _cache_stop_triggers keeps, or None if they
    can't be read. Log-only (the stop_slippage row)."""
    try:
        import db
        from config import TRADING_ENV
        raw = db.get_state(_STOP_TRIGGER_CACHE_KEY.format(env=TRADING_ENV), "") or ""
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _cache_stop_triggers(working: list[dict], now=None) -> None:
    """Log-only (professor M229): remember each working SELL stop's trigger
    as this reconcile cycle saw it, keyed by orderId and permId, so the
    stop_slippage row for a later fill can use the order's own trigger
    instead of the DB record, which sits below a native TRAIL's. Entries
    unseen for 3 days are dropped. A failed or unparseable read writes
    nothing, so a DB blip can't wipe the cache. Nothing is sent or changed
    at the broker, and no stop decision reads it. Never raises."""
    try:
        import db
        from datetime import datetime, timezone
        from config import TRADING_ENV
        now = now or datetime.now(timezone.utc)
        try:
            raw = db.get_state_strict(_STOP_TRIGGER_CACHE_KEY.format(env=TRADING_ENV), "") or ""
            cache = json.loads(raw) if raw else {}
        except Exception as e:
            log.debug(f"stop trigger cache read failed; not rewritten this cycle: {e}")
            return
        if not isinstance(cache, dict):
            log.debug("stop trigger cache unreadable; not rewritten this cycle")
            return
        for o in working or ():
            if o.get("order_id") is None or not o.get("ticker"):
                continue
            perm = o.get("perm_id")
            cache[f"{o['order_id']}|{perm or ''}"] = {
                "ticker": o["ticker"], "order_id": int(o["order_id"]),
                "perm_id": int(perm) if perm else None, "order_type": o.get("order_type"),
                "trigger": o.get("stop_price"), "seen_at": now.isoformat()}
        keep = {}
        for k, e in cache.items():
            try:
                age = (now - datetime.fromisoformat(e["seen_at"])).total_seconds()
            except Exception:
                continue
            if age <= _STOP_TRIGGER_CACHE_MAX_AGE_S:
                keep[k] = e
        if len(keep) > _STOP_TRIGGER_CACHE_MAX:
            keep = dict(sorted(keep.items(), key=lambda kv: kv[1]["seen_at"])[-_STOP_TRIGGER_CACHE_MAX:])
        db.set_state(_STOP_TRIGGER_CACHE_KEY.format(env=TRADING_ENV), json.dumps(keep, sort_keys=True))
    except Exception as e:
        log.debug(f"stop trigger cache update failed: {e}")


_SELL_SEEN_KEY = "broker_sell_seen_{env}"   # {"day": ET date, "seen": [order keys]}
_SELL_SEEN_MAX = 500
_SELL_WATCH_OPEN = (9, 25)     # ET; resting stops fill in regular hours
_SELL_WATCH_CLOSE = (16, 30)


def _sell_watch_due(now=None) -> bool:
    """A weekday between _SELL_WATCH_OPEN and _SELL_WATCH_CLOSE, New York time."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    et = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    return et.weekday() < 5 and _SELL_WATCH_OPEN <= (et.hour, et.minute) <= _SELL_WATCH_CLOSE


def _sell_seen_read(day: str) -> list:
    """Order keys already recorded today, in the order they were recorded.
    Raises on a failed read (db.get_state_strict), so the caller writes
    nothing rather than repeat every row of the day. An older day, or content
    that doesn't parse, reads as empty (with a warning for the latter): at
    worst that day's rows are written once more, and the next write repairs
    the state."""
    import db
    from config import TRADING_ENV
    raw = db.get_state_strict(_SELL_SEEN_KEY.format(env=TRADING_ENV), "") or ""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("seen", []), list):
            raise ValueError("not a mapping with a seen list")
    except (ValueError, TypeError) as e:
        log.warning(f"watch_broker_sells: seen state unreadable ({e}); starting the day's set again")
        return []
    if data.get("day") != day:
        return []
    return [str(k) for k in data.get("seen") or []]


def _sell_seen_write(day: str, seen: list) -> None:
    """Keeps the newest _SELL_SEEN_MAX keys, in the order they were recorded."""
    import db
    from config import TRADING_ENV
    db.set_state(_SELL_SEEN_KEY.format(env=TRADING_ENV),
                 json.dumps({"day": day, "seen": list(seen)[-_SELL_SEEN_MAX:]}))


def _watch_broker_sells_body(now=None) -> list[dict]:
    """Record-only (config BROKER_SELL_WATCH_ENABLED): writes one activity row
    (stage broker_sell_seen) the first time a SELL execution appears today
    that the bot did not log as its own order (db.recorded_sell_order_ids):
    a resting stop fill or a sale made at the broker. An order counts as the
    bot's when its permId is among the logged perm_ids or its orderId among
    the logged order_ids (a bot SELL row is written before its fill wait
    with no permId; get_recent_sell_fill excludes the same way). While a bot
    SELL for the ticker is pending (unconfirmed today, in its fill wait, or
    filled and not booked), or that can't be read, the order is left for the
    next run, so a bot sale not logged yet is never recorded. The bot otherwise
    learns of such an exit only when reconcile_stop_orders books it, about
    15-30 min later (its 900 s schedule and two-cycle confirmation); this
    row says when it was first seen. Records the ticker, the order's
    permId/orderId, its first and last execution times, the lag from the
    first execution to this row and whether the newest portfolio snapshot
    still holds the name. No price or quantity. A failed read of the day's
    recorded keys writes nothing that run.

    Reads only: today's executions (one reqExecutions), the bot's logged
    sells, pending-sell markers and the snapshot. Places, cancels and books
    nothing: trades, trade_outcomes and position_stops are still written by
    reconcile alone, and nothing reads these rows. Never raises; returns
    the records written."""
    written: list[dict] = []
    try:
        try:
            from config import BROKER_SELL_WATCH_ENABLED
        except ImportError:
            return written
        if not BROKER_SELL_WATCH_ENABLED:
            return written
        from datetime import datetime, timezone
        now = now or datetime.now(timezone.utc)
        if not _sell_watch_due(now):
            return written
        import db
        import ibkr
        from config import TRADING_ENV
        try:
            execs = ibkr.get_today_sell_executions()
        except Exception as e:
            log.warning(f"watch_broker_sells: execution read failed ({type(e).__name__}); next run retries")
            return written
        if not execs:
            return written
        from zoneinfo import ZoneInfo
        day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        try:
            seen = _sell_seen_read(day)
        except Exception as e:
            log.warning(f"watch_broker_sells: seen-state read failed ({type(e).__name__}); "
                        f"nothing written this run")
            return written
        try:
            pending = (set(db.awaiting_fill_sell_tickers()) | set(db.trade_pending_sell_tickers())
                       | {o["ticker"] for o in db.get_unconfirmed_orders()
                          if o.get("side") == "SELL" and o.get("created_at") is not None
                          and o["created_at"].astimezone(ZoneInfo("America/New_York")).date().isoformat()
                          == day})
        except Exception:
            pending = None
        recorded_by_ticker: dict = {}
        new_seen = list(seen)
        for ex in execs:
            ticker = ex.get("ticker")
            perm, oid = ex.get("perm_id"), ex.get("order_id")
            key = f"{ticker}:perm:{perm}" if perm else f"{ticker}:oid:{oid}"
            if not ticker or key in new_seen:
                continue
            if ticker not in recorded_by_ticker:
                try:
                    recorded_by_ticker[ticker] = db.recorded_sell_order_ids(ticker)
                except Exception:
                    recorded_by_ticker[ticker] = None
            rec_ids = recorded_by_ticker[ticker]
            if rec_ids is None:
                continue                 # unknown which sells are the bot's: look again next run
            order_ids, perm_ids = rec_ids
            if (perm and perm in perm_ids) or oid in order_ids:
                new_seen.append(key)     # the bot's own logged order
                continue
            if pending is None or ticker in pending:
                continue                 # a bot SELL may not be logged yet: classify next run
            if stop_lock.held_elsewhere(ticker) is not False:
                # A stop change is under way (a profit-target sale writes its
                # order row only after the remainder's stop), or the lock
                # can't be read: classify next run.
                continue
            first, last = ex.get("first_exec_at"), ex.get("last_exec_at")
            try:
                held, held_reason, _pos = _broker_held(ticker)
            except Exception:
                held, held_reason = None, "error"
            rec = {"env": TRADING_ENV, "ticker": ticker, "perm_id": perm, "order_id": oid,
                   "first_exec_at": first.isoformat() if first else None,
                   "last_exec_at": last.isoformat() if last else None,
                   "exec_time_source": ex.get("time_source"), "n_execs": ex.get("n_execs"),
                   "seen_at": now.isoformat(),
                   "seen_lag_s": round((now - first).total_seconds(), 1) if first else None,
                   "held_in_snapshot": held, "held_read": held_reason}
            ok = db.log_activity_direct(
                "broker_sell_seen", ticker,
                f"Broker SELL seen for {ticker} (order {perm or oid}), first executed "
                f"{rec['first_exec_at']}; not booked until reconcile; record only", "neutral", rec)
            if ok:
                new_seen.append(key)
                written.append(rec)
        if new_seen != seen:
            try:
                _sell_seen_write(day, new_seen)
            except Exception as e:
                log.debug(f"watch_broker_sells: seen-state write failed: {e}")
    except Exception as e:
        log.warning(f"watch_broker_sells failed: {type(e).__name__}: {e}")
    return written


# The fresh positions read for a reconcile over-cover trim
# (RECONCILE_TRIM_FRESH_CHECK_MODE): this bound, this process's session. A
# timeout drops the session (ibkr._bounded_req), so shadow reads only after
# the cycle's order work, and enforce before the trim with no ticker lock
# held (up to the bound inside 2b once per cycle).
_TRIM_FRESH_TIMEOUT_S = None   # the usual bound (ibkr._REQ_TIMEOUT_S): no ticker lock is held


def _trim_fresh_mode() -> str:
    """config RECONCILE_TRIM_FRESH_CHECK_MODE: "shadow" or "enforce", else "off"."""
    import config
    mode = str(getattr(config, "RECONCILE_TRIM_FRESH_CHECK_MODE", "off") or "off").lower()
    return mode if mode in ("shadow", "enforce") else "off"


def _trim_fresh_check(ticker: str, cache_signed: float | None, cycle_fresh: dict | None,
                      box: dict) -> dict | None:
    """Before reconcile section 2b trims an over-cover (cancel all, re-place for
    the cache's count): does a fresh positions read agree with the cache for
    ticker? None with the mode off (no read). Otherwise {"mode", "block",
    "status", "fresh", "cap"}: block True when the fresh read failed or was
    empty ("failed: <type>" / "empty"), leaves the ticker out ("missing"), or
    shows another signed count ("mismatch"); "agrees" otherwise. fresh is the
    fresh signed count (0.0 when missing). source: "cycle" (section 1's read)
    or "own" (this check's read, read_at its time). cap is the smaller read for the
    add-only fix (0.0 on a sign flip or a missing ticker; None when the read
    failed). cycle_fresh: the cycle's own fresh read when it took one; else
    one read per cycle is kept in box (bounded, no reconnect). Never
    raises."""
    mode = _trim_fresh_mode()
    if mode == "off":
        return None
    out = {"mode": mode, "block": True, "fresh": None, "cap": None, "source": None,
           "read_at": None}
    try:
        if cycle_fresh is not None:
            read, status = cycle_fresh, "ok"
            out["source"] = "cycle"
        else:
            if "read" not in box:
                import ibkr
                from datetime import datetime, timezone
                try:
                    box["read"] = ibkr.get_fresh_stock_positions(timeout=_TRIM_FRESH_TIMEOUT_S,
                                                                 reconnect=False)
                    box["status"] = "ok"
                except Exception as e:
                    box["read"], box["status"] = None, f"failed: {type(e).__name__}"
                box["at"] = datetime.now(timezone.utc)
            read, status = box["read"], box["status"]
            out.update(source="own", read_at=box.get("at"))
        if read is None:
            out["status"] = status
            return out
        if not read:
            out["status"] = "empty"           # a reconnect gap, as reconcile reads it
            return out
        cache = round(float(cache_signed or 0.0), 4)
        if read.get(ticker) is None:
            out.update(status="missing", fresh=0.0, cap=0.0)
            return out
        fresh = round(float(read[ticker]), 4)
        out["fresh"] = fresh
        if abs(fresh - cache) <= 1e-6:
            out.update(block=False, status="agrees")
            return out
        out.update(status="mismatch",
                   cap=0.0 if fresh * cache < 0 else min(abs(fresh), abs(cache)))
        return out
    except Exception as e:
        log.warning(f"[{ticker}] trim fresh check failed: {type(e).__name__}: {e}")
        out["status"] = f"failed: {type(e).__name__}"
        return out


def _record_trim_fresh_check(ticker: str, check: dict, covered: float,
                             cache_signed: float | None, trim: dict | None = None) -> None:
    """Activity row (stage reconcile_trim_fresh_check) for an over-cover trim
    whose fresh read disagreed with the cache or failed: in shadow the trim
    ran and sent a cancel anyway (blocked False), in enforce the add-only
    branch ran instead (blocked True). Fractions of the cache count only, no share counts: fresh_vs_cache
    ((fresh - cache) / cache) and covered_vs_cache (stops / cache). minutes
    since the ticker's last filled BUY order row (None when unknown). trim
    (shadow): _fix_overstop's outcome_out for the trim, whose sized_signed
    is the cache count compared (the count the trim sized from), with
    read_lag_s (the read's time after the cancel), mkt_sell_working and
    buy_fill_after_trim; null in enforce. Record only; never raises."""
    try:
        import db
        from datetime import datetime, timezone
        trim = trim or {}
        cache = abs(float(cache_signed or 0.0))
        fresh = check.get("fresh")
        last = db.last_buy_fill_at(ticker)
        minutes = None
        if last is not None:
            last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
            minutes = round((datetime.now(timezone.utc) - last).total_seconds() / 60, 1)
        cancel_at, read_at = trim.get("cancel_at"), check.get("read_at")
        lag = (round((read_at - cancel_at).total_seconds(), 1)
               if cancel_at is not None and read_at is not None else None)
        after = (last > cancel_at if cancel_at is not None and last is not None
                 else None)
        blocked = check["mode"] == "enforce"
        db.log_activity_direct(
            "reconcile_trim_fresh_check", ticker,
            (f"Over-cover trim {'blocked' if blocked else 'ran'}: the fresh positions read "
             f"{'disagrees with the cache' if check['status'] in ('mismatch', 'missing') else 'failed'} "
             f"({check['status']})"),
            "neutral",
            {"mode": check["mode"], "would_block": True, "blocked": blocked,
             "read_status": check["status"],
             "fresh_vs_cache": (round((float(fresh) - float(cache_signed)) / cache, 4)
                                if fresh is not None and cache else None),
             "covered_vs_cache": round(float(covered) / cache, 4) if cache else None,
             "minutes_since_last_buy_fill": minutes,
             "read_source": check.get("source"), "read_lag_s": lag,
             "mkt_sell_working": trim.get("mkt_sell_working"),
             "buy_fill_after_trim": after, "env": db.TRADING_ENV})
    except Exception as e:
        log.warning(f"[{ticker}] reconcile_trim_fresh_check row not written: {e}")


# _fix_overstop's add-only over-cover reports (nothing cancelled), the only
# lines the enforce alert throttles.
_TRIM_FRESH_ADD_ONLY_PHRASES = (" while the position reads disagree;",
                                " while the fresh positions read ",
                                " the smaller position read ")


def _trim_fresh_enforce_alert(ticker: str, check: dict, msg: str) -> str:
    """The enforce branch's alert for its add-only fix line, which it returns:
    the add-only report (_TRIM_FRESH_ADD_ONLY_PHRASES) is sent once per
    RECONCILE_ALERT_THROTTLE_HOURS (overstop_trim_fresh_<T>, as the other
    over-cover-while-reads-differ alerts); any other line (a short, a failed
    fix, no usable stop level) as _stop_fix_alert_due. When the read failed or came
    back empty, the line says so instead of "the position reads disagree".
    Never raises."""
    if check.get("cap") is None:
        msg = msg.replace(" while the position reads disagree;",
                          f" while the fresh positions read {check.get('status')};")
    try:
        add_only = msg.startswith("🚨") and any(p in msg for p in _TRIM_FRESH_ADD_ONLY_PHRASES)
        due = (_reconcile_alert_due(f"overstop_trim_fresh_{ticker}") if add_only
               else _stop_fix_alert_due(ticker, msg))
        if due:
            import alerts
            alerts._send(f"STOP RECONCILE — {msg}")
    except Exception as e:
        log.error(f"[{ticker}] could not send the trim fresh check alert: {e}")
    return msg


def _flush_trim_fresh_shadow(trims: list, cycle_fresh: dict | None, box: dict) -> None:
    """Shadow (RECONCILE_TRIM_FRESH_CHECK_MODE): after the cycle's order work,
    the fresh read for each over-cover trim that sent a cancel this cycle
    (trims: [(ticker, covered, _fix_overstop's outcome_out)]), compared with
    the signed count that trim sized from (outcome_out sized_signed), and
    one row for each whose read disagreed or failed. Read after the work, so
    a read that times out (and drops the session) can't touch the cycle's
    fixes. A read taken after the trim can also see a fill that came after
    it (an ADD, a market SELL, a stop), so the row carries read_lag_s,
    mkt_sell_working and buy_fill_after_trim. Never raises."""
    for ticker, covered, trim in trims:
        try:
            sized = trim.get("sized_signed")
            check = _trim_fresh_check(ticker, sized, cycle_fresh, box)
            if check is not None and check["block"]:
                _record_trim_fresh_check(ticker, check, covered, sized, trim)
        except Exception as e:
            log.warning(f"[{ticker}] trim fresh shadow check failed: {e}")


@app.task(name="tasks.watch_broker_sells", bind=True, max_retries=0)
def watch_broker_sells(self):
    """Record-only fill watch, every 2 min in market hours: see
    _watch_broker_sells_body. One run at a time."""
    _run_singleton("watch_broker_sells", lambda: _watch_broker_sells_body(), max_hold_s=300)


@app.task(name="tasks.weekly_readouts", bind=True, max_retries=0)
def weekly_readouts(self):
    """Weekly forward readouts, Friday 17:37 ET: one markdown file under
    logs/readouts and one weekly_readouts activity row (see
    weekly_readouts.py). Read-only on the DB, sends nothing. One run at a
    time."""
    import weekly_readouts as _wr
    _run_singleton("weekly_readouts", lambda: _wr.run(), max_hold_s=1800)


@app.task(name="tasks.reconcile_stop_orders", bind=True, max_retries=2)
def reconcile_stop_orders(self):
    """One run at a time (professor M71): a run can outlast the 900 s
    schedule, and two runs could double-book an exit or both fix one
    ticker's coverage. See _reconcile_stop_orders_body for what it does."""
    def run():
        _reconcile_stop_orders_body(self)
        try:
            _review_manual_actions()
        except Exception as e:
            log.warning(f"manual-action review failed: {e}")
    _run_singleton("reconcile_stop_orders", run)


def _run_singleton(name: str, fn, max_hold_s: float = 1800) -> None:
    """Run fn under a renewed Redis run lock; skip if another run holds it
    or Redis is unavailable (audit 00:53 A0053-6, professor M71)."""
    import threading
    import stop_lock
    try:
        run_lock = stop_lock._redis().lock(f"helios:task:{name}", timeout=stop_lock.LOCK_TTL_S,
                                           blocking_timeout=0, thread_local=False)
        if not run_lock.acquire():
            log.info(f"{name}: previous run still going, skipping")
            return
    except Exception as e:
        log.error(f"{name}: run lock unavailable ({e}); skipping this run")
        return
    done = threading.Event()
    threading.Thread(target=stop_lock._keep_renewed, args=(run_lock, name, done, max_hold_s),
                     daemon=True).start()
    try:
        fn()
    finally:
        done.set()
        try:
            run_lock.release()
        except Exception:
            pass


_PARTIAL_STOP_BOOKED_KEY = "partial_stop_booked_{env}"   # {"day": ET date, "perms": {permId: shares}}
_PARTIAL_STOP_BOOKED_MAX = 200   # most recent permIds kept
_PARTIAL_STOP_MIN_AGE_S = 300    # a younger execution may be a bot SELL not logged yet


def _et_today():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def _partial_booked_read() -> dict:
    """{permId (int): shares booked today} by _book_partial_stop_fills. Only
    today's (ET) bookings count: the execution lookups reach only the current
    day, so an older state reads as empty. Raises on a failed or unparseable
    read, so callers wait a cycle rather than book an execution twice; corrupt
    content also alerts (throttled), since it holds stale-stop cleanup back."""
    import db
    from config import TRADING_ENV
    raw = db.get_state_strict(_PARTIAL_STOP_BOOKED_KEY.format(env=TRADING_ENV), "") or ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("perms", {}), dict):
            raise ValueError("partial stop booked state is not a mapping")
        if data.get("day") != _et_today():
            return {}
        return {int(k): float(v) for k, v in data.get("perms", {}).items()}
    except (ValueError, TypeError) as e:
        try:
            if _reconcile_alert_due("partial_booked_state_bad"):
                import alerts
                alerts._send(f"🚨 STOP RECONCILE — system_state "
                             f"{_PARTIAL_STOP_BOOKED_KEY.format(env=TRADING_ENV)} is unreadable "
                             f"({e}); stale-stop exits wait until it is fixed or cleared")
        except Exception:
            pass
        raise ValueError(f"partial stop booked state unreadable: {e}")


def _net_of_partial_bookings(fill: dict | None, booked: dict) -> dict | None:
    """get_recent_sell_fill's result minus the shares _book_partial_stop_fills
    already booked under each permId, so a later lookup (the stale-stop exit,
    or this helper's next cycle) doesn't count them again (review B1). Price and
    quantity are rebuilt from the remaining per-order rows. None when nothing
    unbooked is left. Raises when booked shares are present but the per-order
    split is missing, so the caller retries instead of double counting."""
    if not fill or not booked:
        return fill
    rows = fill.get("by_order")
    if not isinstance(rows, list):
        raise ValueError("fill has no per-order split to net booked shares from")
    kept = []
    for o in rows:
        left = round(float(o["qty"]) - booked.get(int(o.get("perm_id") or 0), 0.0), 4)
        if left > 0:
            kept.append({**o, "qty": left})
    if len(kept) == len(rows) and all(not booked.get(int(o.get("perm_id") or 0)) for o in rows):
        return fill
    total = sum(o["qty"] for o in kept)
    if total <= 0:
        return None
    out = {**fill, "filled_qty": total,
           "fill_price": sum(o["qty"] * float(o["price"]) for o in kept) / total,
           "by_order": kept, "order_ids": sorted({o["order_id"] for o in kept})}
    out.pop("fill_time", None)
    out.pop("fill_time_source", None)
    timed = [o for o in kept if o.get("fill_time") is not None]
    if timed:
        last = max(timed, key=lambda o: o["fill_time"])
        out["fill_time"], out["fill_time_source"] = last["fill_time"], last.get("fill_time_source")
    return out


def _book_partial_stop_fills(held_long: dict, records: list[dict], pending_sell_tickers,
                             skip=frozenset(), now=None) -> list[str]:
    """Record a SELL that closed only part of a long that is still held (roadmap
    04z). On 11-12 the first of NVDA's two stop lots filled at the open and
    nothing was written: the stale-stop path books an exit only once the whole
    position is gone, and the ledger reconcile is log-only.

    A ticker qualifies when the broker still holds it (qty > 0), the trade
    ledger's net is above that qty, no bot SELL for it is pending
    (pending_sell_tickers, as the stale path uses; None skips every ticker), and
    it is not in skip (position reads disagree). Today's SELL executions not
    logged as bot orders (recorded_sell_order_ids) and not already booked here
    are booked per order: only an order's whole unbooked remainder, only when it
    fits in the ledger gap, only after the ticker's latest ledger BUY, and only
    once the execution is _PARTIAL_STOP_MIN_AGE_S old. The booked shares per
    permId are written and verified before the trade row (nothing is booked if
    that write fails, and a spilled trade row keeps the booking); the
    stale-stop path nets them out (_net_of_partial_bookings). Each booking gets
    one Telegram message. No stop_slippage row: that table keeps one row per
    whole exit, written by the stale-stop path, whose price is the VWAP of all
    the day's unrecorded sells (a same-day partial's execution included). A
    booking whose trade row was written gets a row in its own stage instead
    (PARTIAL_STOP_SLIPPAGE_STAGE, record only, one per booking),
    so no execution is counted twice in stop_slippage. Its fill_price is the
    booked order's VWAP over all of that day's executions at booking time
    (get_recent_sell_fill splits by order, not by execution), so a second
    same-day booking of the same permId carries the blended price
    (fill_price_basis "order_day_vwap_at_booking"; the trade row uses the
    same price). shadow_key:
    {env}:{ticker}:partial:{fill ET date}:{permId}:{booked shares for that
    permId that day}; the date keeps a GTC stop's bookings on different days
    apart (the booked state resets each ET day). The trade outcome
    stays open until the final exit. Nothing is sent to the broker. Never
    raises; returns the messages for the reconcile log."""
    msgs: list[str] = []
    try:
        import db
        import ibkr
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        from config import TRADING_ENV
        if not held_long or pending_sell_tickers is None:
            return msgs
        now = now or datetime.now(timezone.utc)
        trades = db.get_ledger_trades()
        if trades is None:
            return msgs
        net: dict = {}
        last_buy: dict = {}
        for t in trades:
            if t["side"] == "BUY":
                net[t["symbol"]] = net.get(t["symbol"], 0.0) + float(t["quantity"])
                ts = t.get("timestamp")
                if isinstance(ts, datetime):
                    ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
                    if t["symbol"] not in last_buy or ts > last_buy[t["symbol"]]:
                        last_buy[t["symbol"]] = ts
            elif t["side"] == "SELL":
                net[t["symbol"]] = net.get(t["symbol"], 0.0) - float(t["quantity"])
        key = _PARTIAL_STOP_BOOKED_KEY.format(env=TRADING_ENV)
        try:
            booked = _partial_booked_read()
        except Exception as e:
            log.warning(f"partial stop fills: booked state unreadable ({e}); waiting a cycle")
            return msgs
        rec_by = {r.get("ticker"): r for r in records or ()}
        for ticker, qty in sorted(held_long.items()):
            gap = round(net.get(ticker, 0.0) - float(qty), 4)
            if float(qty) <= 0 or gap <= 0 or ticker in pending_sell_tickers or ticker in skip:
                continue
            if stop_lock.held_elsewhere(ticker) is not False:
                continue   # a stop change (e.g. a profit-target sale) may not have written its rows yet
            recorded = db.recorded_sell_order_ids(ticker)
            if recorded is None:
                continue
            order_ids, perm_ids = recorded
            try:
                fill = _net_of_partial_bookings(
                    ibkr.get_recent_sell_fill(ticker, frozenset(order_ids), frozenset(perm_ids)), booked)
            except Exception as e:
                log.warning(f"[{ticker}] partial stop fill lookup failed; retrying next cycle: {e}")
                continue
            for o in (fill or {}).get("by_order") or []:
                perm = int(o.get("perm_id") or 0)
                q = round(float(o["qty"]), 4)
                if not perm or q <= 0 or q > gap:
                    continue   # no permId to dedupe on, or more than the ledger gap: not ours to book
                ft = o.get("fill_time")
                if not (isinstance(ft, datetime) and ft.tzinfo is not None):
                    continue   # no reliable time: can't tell it from a SELL before the entry
                if (now - ft).total_seconds() < _PARTIAL_STOP_MIN_AGE_S:
                    continue   # may be a bot SELL whose rows aren't written yet
                if ticker in last_buy and ft <= last_buy[ticker]:
                    continue   # sold before the current position's latest BUY (review SF1)
                booked[perm] = booked.get(perm, 0.0) + q
                while len(booked) > _PARTIAL_STOP_BOOKED_MAX:
                    booked.pop(next(iter(booked)))
                state = json.dumps({"day": _et_today(),
                                    "perms": {str(k): v for k, v in booked.items()}})
                if db.set_state_verified([(key, state)]):
                    log.warning(f"[{ticker}] partial stop fill: booked state write failed; retrying")
                    return msgs
                ok = db.log_trade(
                    symbol=ticker, side="SELL", quantity=q, price=o["price"],
                    reason=("Partial exit: a SELL the bot did not place (a resting stop "
                            "fill or a manual sale) closed part of the position while the "
                            "rest is still held; matched to today's broker execution (orderId "
                            f"{o.get('order_id')}, permId {perm})"),
                    price_source="fill",
                )
                if not ok:
                    # log_trade spilled the row (replay_spill.py writes it later):
                    # the booking stands, or the replay would double it (review SF2).
                    log.warning(f"[{ticker}] partial exit SELL {q:g} spilled to the DB write "
                                f"spill file; booked, not re-tried")
                    gap = round(gap - q, 4)
                    continue
                gap = round(gap - q, 4)
                # No stop_slippage row here: those rows carry all of the day's
                # unrecorded sells (their documented meaning), which the stale
                # path's row still does. Whether partial exits get one is
                # Luke's call (04z). Record only, in its own stage: this one
                # execution against the record's stop and its own trigger.
                rec = rec_by.get(ticker) or {}
                _log_stop_slippage(
                    ticker, rec.get("stop_price"),
                    {"fill_price": float(o["price"]), "filled_qty": q, "fill_time": ft,
                     "fill_time_source": o.get("fill_time_source"),
                     "order_ids": [o["order_id"]], "by_order": [{**o, "qty": q}]},
                    "partial_stop_fill", rec.get("broker_order_id"),
                    trailing_active=rec.get("trailing_active"),
                    stop_method=rec.get("stop_method"),
                    stage=PARTIAL_STOP_SLIPPAGE_STAGE,
                    ident=(f"partial:{ft.astimezone(ZoneInfo("America/New_York")).date().isoformat()}:"
                           f"{perm}:{round(booked[perm], 4):g}"),
                    extra={"perm_id": perm, "booked_qty_for_perm": round(booked[perm], 4),
                           "fill_time_source": o.get("fill_time_source"),
                           "fill_price_basis": "order_day_vwap_at_booking"})
                msg = (f"Untracked partial exit for {ticker} (resting stop or manual): SELL {q:g} "
                       f"@ ${float(o['price']):.2f}; {float(qty):g} still held")
                msgs.append(msg)
                try:
                    import alerts
                    alerts._send(f"🛑 PARTIAL EXIT — <b>{ticker}</b>\n{msg}")
                except Exception as e:
                    log.error(f"[{ticker}] partial stop fill alert failed: {e}")
    except Exception as e:
        log.warning(f"partial stop fills: skipped this cycle ({e})")
    return msgs


def _reconcile_stop_orders_body(self):
    """
    Safety net: diff broker-side sell-stop orders against actual positions.
    - Cancels orphaned stops (stop exists, position doesn't) → prevents
      accidental short positions.
    - Deletes stale DB stop records with no matching position.
    - Flags positions that have NO protective stop at the broker.
    Every corrective action and new/unresolved-and-due issue is logged as a
    WARNING (see _reconcile_alert_due for the per-issue throttle) but no
    longer sent to Telegram — 2026-07-28, user request, after the
    unthrottled-repeat bug that caused this was already fixed the day
    before. That silence originally covered the "no protective stop" case
    too (the same category of gap behind the AMKR incident that same day)
    — as of 2026-07-30 it's escalated to Telegram again, on its own
    sustained-duration + throttle rule below, after AMD sat fully naked
    for ~30 hours with this firing to the log every 15 minutes the whole
    time and nobody reading it. The routine orphan-cancel/stale-record
    actions stay log-only. Check logs/celery_worker.log for "Stop
    reconciliation" WARNING lines, or the dashboard, for everything else.

    Incident 2026-07-29 (KLAC): client.get_all_positions() reads
    ib_async's local portfolio cache (ib.portfolio()), populated
    asynchronously from TWS's updatePortfolio stream rather than a
    synchronous snapshot -- right around market open that cache can
    briefly lag a real position by a cycle or two. This task ran at 09:32
    ET, read a cache that didn't yet include KLAC, and cancelled its
    legitimate 56-share stop as "orphaned" -- deleting real stop coverage
    based on a momentarily-stale read. The orphan-cancel branch now
    requires the SAME ticker to look positionless on two consecutive
    15-minute cycles (a system_state-backed marker, since Celery workers
    are stateless across runs) before actually cancelling anything. A
    transient cache lag self-corrects within one cycle; a genuinely closed
    position is still gone 15 minutes later.
    """
    try:
        import db
        import ibkr
        from datetime import datetime, timezone

        client    = ibkr.get_client()
        positions = client.get_all_positions()
        held      = {p.symbol: round(abs(float(p.qty)), 4) for p in positions}
        cache_qty = {p.symbol: round(float(p.qty), 4) for p in positions}   # signed
        longs     = {p.symbol for p in positions if float(p.qty) > 0}
        open_ords = ibkr.get_open_orders()
        # Section 1 (orphans) cancels any stop order; coverage (2b, 3) counts
        # only working stops by their remainder, as _fix_overstop does.
        stops     = [o for o in open_ords
                     if o["action"] == "SELL" and o["order_type"] in ("STP", "STP LMT", "TRAIL")]
        working   = _working_sell_stops(open_ords)
        _cache_stop_triggers(working)   # log-only: the stop_slippage row's trigger (M229)
        all_actions: list[str] = []   # every cycle, for the debug log
        new_actions: list[str] = []   # unthrottled — logged as warning + alerted

        # Sections 1 and 2 cancel stops and delete records for tickers this
        # read doesn't show. The portfolio cache can read empty or short
        # after a reconnect, and two such cycles in a row used to cancel
        # every stop and delete every record (audit 2026-11-02 #6). Before
        # either acts, a fresh reqPositions() read must agree those tickers
        # are gone. It fails: sections 1 and 2 wait this cycle. It shows a
        # ticker held: that ticker is left out of sections 1 and 2 and an
        # alert goes out. Sections 2b and 3 always run for every held ticker:
        # skipping them left naked positions unfixed and unalerted.
        records = db.get_all_position_stops()
        looks_flat = ({o["ticker"] for o in stops} | {r["ticker"] for r in records}) - set(held)
        # Flat per the cache but still with a working SELL stop: alerted every
        # cycle while the missing-held hold blocks their cleanup (M221).
        working_flat = sorted(looks_flat & {o["ticker"] for o in working})
        flat_confirmed = True
        disagree: list[str] = []
        wait_flat: set[str] = set()   # empty-read flat not yet confirmed: markers arm, nothing acts
        fresh = None
        if looks_flat:
            try:
                fresh = ibkr.get_fresh_stock_positions()
            except Exception as e:
                log.warning(f"reconcile_stop_orders: confirming position read failed ({e}); "
                            f"orphan/stale-record checks wait a cycle for {sorted(looks_flat)}")
                fresh = None
                flat_confirmed = False
                _touch_missing_held()
            if fresh is not None and not fresh and records:
                # An empty fresh read while stop records exist looks like the
                # same reconnect gap as the cache, not a confirmed flat. Only
                # 3 consecutive cycles with both reads empty confirm it, so a
                # truly flat account's orphan stops (which could open a short)
                # still get cleaned up.
                if held:
                    log.warning(f"reconcile_stop_orders: confirming position read is empty while "
                                f"stop records exist; orphan/stale-record checks wait a cycle for "
                                f"{sorted(looks_flat)}")
                    flat_confirmed = False
                    _note_missing_held(sorted(t for t, q in held.items() if q), looks_flat,
                                       working_flat, empty_fresh=True)
                else:
                    counted = _count_empty_flat_reads(looks_flat)
                    if counted is None:
                        flat_confirmed = False
                    else:
                        wait_flat, _, first_seen = counted
                        ready = sorted(set(looks_flat) - wait_flat)
                        confirmed_now: list[str] = []
                        if ready:
                            # Both reads come from the same session; the
                            # server's account-level view must agree too.
                            gate_ok, why = _account_flat_gate()
                            if gate_ok:
                                confirmed_now = [t for t in ready
                                                 if _reconcile_alert_due(f"empty_read_flat_{t}")]
                            else:
                                wait_flat |= set(ready)
                                log.error(f"reconcile_stop_orders: {ready} empty on 3+ cycles of both "
                                          f"reads, but {why}; still waiting")
                                import time as _time
                                global _empty_read_gate_alert_at
                                if (not _empty_read_gate_alert_at
                                        or _time.monotonic() - _empty_read_gate_alert_at >= 3600):
                                    _empty_read_gate_alert_at = _time.monotonic()
                                    try:
                                        import alerts
                                        alerts._send(f"⚠️ STOP CHECK: no position in {', '.join(ready)} "
                                                     f"on 3+ cycles of both position reads, but {why}. "
                                                     f"Nothing cancelled or deleted; still waiting.")
                                    except Exception as e:
                                        log.error(f"reconcile_stop_orders: could not send the "
                                                  f"account-check alert: {e}")
                        log.warning(f"reconcile_stop_orders: both position reads empty while stop "
                                    f"records exist; waiting: {sorted(wait_flat)}, confirmed flat: "
                                    f"{sorted(set(looks_flat) - wait_flat)}")
                        for tickers_, text in (
                                (first_seen, "broker shows no position but stop records exist for "
                                             "{t}; confirming over 3 cycles before any stop is "
                                             "cancelled or record deleted"),
                                (confirmed_now, "no position in {t} on 3 consecutive cycles of both "
                                                "position reads, and the account-level view agrees; "
                                                "treating as flat, cleaning up its orphan stops and "
                                                "stop records now")):
                            if not tickers_:
                                continue
                            try:
                                import alerts
                                alerts._send(f"🚨 STOP CHECK: " + text.format(t=", ".join(tickers_)))
                            except Exception as e:
                                log.error(f"reconcile_stop_orders: could not send the empty-read "
                                          f"alert: {e}")
            elif fresh:
                _clear_empty_flat_reads(looks_flat)   # a non-empty read resets the count
            if fresh is not None and flat_confirmed:
                # A fresh read that leaves out a ticker the cache holds is
                # shown incomplete, so its "no position" for the others can't
                # confirm them flat either: orphan cancels and record deletes
                # wait this cycle (professor M218).
                missing_held = sorted(t for t, q in held.items() if q and t not in fresh)
                if missing_held:
                    flat_confirmed = False
                    log.warning(f"reconcile_stop_orders: the confirming position read leaves out "
                                f"held {missing_held}; orphan/stale-record checks wait a cycle "
                                f"for {sorted(looks_flat)}")
                _note_missing_held(missing_held, looks_flat,
                                   [t for t in working_flat if t not in fresh])
            disagree = sorted(t for t in looks_flat if fresh and t in fresh)
            if disagree:
                msg = (f"position reads disagree: the portfolio cache shows no position in "
                       f"{', '.join(disagree)} but a fresh positions read does; their stops and "
                       f"records are left alone this cycle")
                log.error(f"reconcile_stop_orders: {msg}")
                if _reconcile_alert_due("position_reads_disagree"):
                    try:
                        import alerts
                        alerts._send(f"⚠️ STOP CHECK PAUSED\nBroker {msg}. If it persists, check "
                                     f"the IB gateway connection.")
                    except Exception as e:
                        log.error(f"reconcile_stop_orders: could not send the disagreement alert: {e}")
        skip_flat = set(disagree)   # held per the fresh read: never cancelled or deleted
        stopped_now = {o["ticker"] for o in working}
        reread_box: dict = {}   # one extra fresh read per cycle, shared by every ticker
        trim_box: dict = {}     # the trim fresh check's read, once per cycle
        trim_shadow: list = []  # shadow: trims that sent a cancel, checked after the work

        def _fresh_reread() -> dict | None:
            """A second fresh positions read, taken at most once this cycle,
            for a held ticker the first fresh read left out (professor M210).
            None when it fails."""
            if "read" not in reread_box:
                try:
                    reread_box["read"] = ibkr.get_fresh_stock_positions()
                except Exception as e:
                    log.warning(f"reconcile_stop_orders: second fresh positions read failed ({e})")
                    reread_box["read"] = None
            return reread_box["read"]

        def _smaller_read(t: str) -> float:
            """Smaller of the two position reads (absolute), for sizing stops
            while they disagree; the fresh read alone when the cache is flat,
            and 0 when the two reads disagree on its sign (no SELL stop is
            added). When the fresh read leaves out a ticker the cache holds,
            one more fresh read is taken: if it shows the ticker, the smaller
            of it and the cache is the cap; if not, the cap stays 0 (never an
            oversell) and, while the position is naked, the alert goes out on
            every cycle and a manual action is opened (professor M210)."""
            f_signed = round(float((fresh or {}).get(t) or 0.0), 4)
            if t in held and t not in (fresh or {}):
                again = _fresh_reread()
                if again and round(float(again.get(t) or 0.0), 4) != 0:
                    f_signed = round(float(again[t]), 4)
                    log.warning(f"[{t}] first fresh positions read left it out; a second one "
                                f"shows {f_signed:g} shares (cache {held[t]:g})")
            c_signed = cache_qty.get(t, 0.0)
            if c_signed * f_signed < 0:
                log.error(f"[{t}] position reads disagree on sign (cache {c_signed:g}, fresh "
                          f"{f_signed:g}); no SELL stop added")
                if _reconcile_alert_due(f"sign_flip_{t}"):
                    try:
                        import alerts
                        alerts._send(f"🚨 STOP CHECK — <b>{t}</b>\nThe position reads disagree "
                                     f"on sign: the portfolio cache shows {c_signed:g} shares, a "
                                     f"fresh read shows {f_signed:g}. No SELL stop added and "
                                     f"nothing cancelled. Check the position in TWS now.")
                    except Exception as e:
                        log.error(f"[{t}] could not send the sign-flip alert: {e}")
                return 0.0
            if t in held and f_signed == 0:
                naked = t not in stopped_now
                log.error(f"[{t}] the portfolio cache shows {held[t]:g} shares but two fresh "
                          f"positions reads show none; no SELL stop added"
                          + (" and the position has no stop" if naked else ""))
                # A naked position alerts every cycle (no throttle); one that
                # still has stops keeps the usual throttle.
                due = (_reconcile_cycle_alert_due(f"fresh_missing_{t}") if naked
                       else _reconcile_alert_due(f"fresh_missing_{t}"))
                if due:
                    try:
                        import alerts
                        alerts._send(f"🚨 STOP CHECK — <b>{t}</b>\nThe portfolio cache shows "
                                     f"{held[t]:g} shares but a fresh positions read shows none. "
                                     f"No SELL stop added and nothing cancelled."
                                     + (" It has NO protective stop at the broker; this alert "
                                        "repeats every stop check until it is resolved."
                                        if naked else "")
                                     + " Check the position in TWS now.")
                    except Exception as e:
                        log.error(f"[{t}] could not send the fresh-missing alert: {e}")
                if naked:
                    try:
                        already = t in json.loads(db.get_state(_MANUAL_ACTIONS_KEY) or "{}")
                    except Exception:
                        already = False
                    if not already:   # re-opening would reset the hourly STILL OPEN clock
                        open_manual_action(t, f"the portfolio cache shows {held[t]:g} shares but "
                                              f"fresh position reads show none, and no stop is "
                                              f"placed; check the position and place a stop",
                                           clear_on_flat=False)
                return 0.0
            f = abs(f_signed)
            return f if t not in held else min(held[t], f)

        # Clear any pending-orphan/pending-stale-stop marker for tickers
        # confirmed held this cycle -- a marker set during a transient
        # cache lag shouldn't linger and cause an action on some unrelated
        # future cycle.
        for ticker in set(held) | skip_flat:
            db.set_state(f"orphan_pending_{ticker}", "")
            db.set_state(f"stale_stop_pending_{ticker}", "")
        _clear_empty_flat_reads(set(held) | skip_flat)

        # 1. Orphaned broker stops — stop order with no position on TWO
        # consecutive cycles → cancel. A single missing-this-cycle reading
        # just arms the marker and waits.
        orphan_completed: dict = {}   # one completed-orders read per run (_orphan_broker_state)
        for o in stops:
            if o["ticker"] not in held and flat_confirmed and o["ticker"] not in skip_flat:
                pending_key = f"orphan_pending_{o['ticker']}"
                if not _pending_marker_ready(pending_key):
                    log.info(f"[{o['ticker']}] Stop order {o['order_id']} looks orphaned "
                             f"(no position in this cycle's snapshot) — waiting for the next "
                             f"cycle to confirm before cancelling")
                    continue
                if o["ticker"] in wait_flat:
                    continue   # empty reads not yet confirmed over 3 cycles
                _cancel_orphan_stop(o, pending_key, all_actions, new_actions,
                                    completed=orphan_completed)

        # 2. Stale DB stop records with no position → reconcile the exit
        # against today's broker execution history, THEN delete. Requires
        # the SAME ticker to look positionless on TWO consecutive cycles
        # before acting, same as branch 1's orphan-cancel above.
        #
        # Incident 2026-08-06 (DDOG): this used to just delete the record
        # and move on -- an 84-share position disappeared (its own tracked
        # stop order never filled; it sat orphaned/uncancellable the rest
        # of the day) with no bot-initiated sell anywhere in the logs, and
        # this branch logged it as routine "deleted stale DB stop record"
        # noise. No trade or trade_outcome row was ever written -- the
        # exit, and whatever was gained or lost on it, vanished from every
        # DB table with nothing pointing back at it.
        #
        # Now searches by symbol (ibkr.get_recent_sell_fill) for ANY SELL
        # execution today, not just the specific stop order this system
        # was tracking -- catches an exit via the tracked stop, an
        # unlogged backstop sell, or a manual sale placed directly in TWS.
        # A match gets written as a real trade and closes out the
        # trade_outcome row properly. Same same-trading-day cap as
        # get_fill_for_order (confirmed 2026-08-04): only catches an exit
        # from earlier today. If nothing is found, this no longer silently
        # deletes and forgets -- it escalates to Telegram immediately, same
        # urgency as an unprotected position, since "we don't know what
        # happened to a real position" is at least as serious as "this one
        # doesn't have a stop yet."
        #
        # Incident 2026-08-17 (QBTS, live's first trade): client.get_all_
        # positions() read its cache moments after a fresh fill, before
        # the new position had synced -- the exact same cache-lag shape as
        # the 2026-07-29 KLAC incident that motivated branch 1's two-cycle
        # requirement above, just hitting this branch instead. This branch
        # had no such protection, so it declared QBTS's position
        # "disappeared with no matching SELL execution" on the very first
        # read and deleted the (accurate) DB stop record -- the real
        # broker-side stop order was untouched throughout (branch 1's own
        # two-cycle guard protected it correctly), but local tracking
        # (trailing-stop management, entry/bucket/conviction metadata) was
        # gone until manually restored. Same pending-marker pattern as
        # branch 1 closes this.
        # Tickers with one of our SELLs placed today still unconfirmed or
        # part-filled: reconcile_unconfirmed_orders owns that exit (review of
        # cc72fe3). Today only: the execution lookup below reaches only the
        # current day, so an older order must not hold the cleanup back.
        from zoneinfo import ZoneInfo
        _et = ZoneInfo("America/New_York")
        _today_et = datetime.now(_et).date()
        try:
            pending_sell_tickers = {
                o["ticker"] for o in db.get_unconfirmed_orders()
                if o["side"] == "SELL" and o.get("created_at") is not None
                and o["created_at"].astimezone(_et).date() == _today_et
            }
            # A SELL still in its fill wait, or orphaned there and not yet
            # adopted, is pending too: its fill is not recorded yet.
            pending_sell_tickers |= db.awaiting_fill_sell_tickers()
            # A filled SELL whose trade row reconcile hasn't booked yet.
            pending_sell_tickers |= db.trade_pending_sell_tickers()
            # A queued EXIT/BACKSTOP re-protect owns its flat close: it closes
            # from the sale's own order row (_close_queued_flat_exit), which
            # this path leaves out as a recorded sell, so closing here would
            # orphan the outcome as no_fill (audit 2026-11-22 08:56 #3).
            pending_sell_tickers |= {
                t for t, e in json.loads(db.get_state(_REPROTECT_STATE_KEY) or "{}").items()
                if (e.get("intent") or "").upper() in ("EXIT", "BACKSTOP") or e.get("exit_intent")
            }
        except Exception as e:
            # Unknown is not "none pending": skip stale records this cycle (M126).
            log.warning(f"reconcile_stop_orders: unconfirmed-SELL check failed; stale records wait a cycle: {e}")
            pending_sell_tickers = None
        stop_tickers = {o["ticker"] for o in stops}
        for rec in records:
            if rec["ticker"] not in held and flat_confirmed and rec["ticker"] not in skip_flat:
                ticker = rec["ticker"]
                pending_key = f"stale_stop_pending_{ticker}"
                if not _pending_marker_ready(pending_key):
                    log.info(f"[{ticker}] Position stop record looks stale (no matching "
                             f"position in this cycle's snapshot) — waiting for the next "
                             f"cycle to confirm before reconciling")
                    continue
                if ticker in wait_flat:
                    continue   # empty reads not yet confirmed over 3 cycles
                if ticker in stop_tickers:
                    # Its stop was at the broker this cycle (orphan-cancelled
                    # above, or still resting): the record goes a cycle later,
                    # so it is still there to rebuild from if the position
                    # reappears.
                    log.info(f"[{ticker}] Stale stop record kept: a stop order was at the broker "
                             f"this cycle; deleting no sooner than next cycle")
                    continue
                if pending_sell_tickers is None or ticker in pending_sell_tickers:
                    # Leaving that order's fills out below would orphan the
                    # outcome, so wait for the late-fill reconcile.
                    log.info(f"[{ticker}] Stale stop record: " + (
                        "unconfirmed SELLs unknown (read failed); waiting" if pending_sell_tickers is None
                        else "an unconfirmed SELL order is still being reconciled; waiting"))
                    continue
                try:
                    recorded = db.recorded_sell_order_ids(ticker)   # professor M122
                except Exception:
                    recorded = None
                if recorded is None:
                    # Unknown which sells are already logged: counting them all
                    # would blend them into the exit again. Retry next cycle.
                    log.warning(f"[{ticker}] Stale stop record: recorded-sell lookup failed; retrying "
                                f"next cycle")
                    continue
                try:
                    fill_all = ibkr.get_recent_sell_fill(ticker, *recorded)
                    # The trade row leaves out what _book_partial_stop_fills already
                    # booked today (04z review B1); the outcome keeps the price of
                    # all today's unrecorded sells, as before (review SF4).
                    fill = (_net_of_partial_bookings(fill_all, _partial_booked_read())
                            if fill_all else fill_all)
                except Exception as e:
                    # Unknown is not "no SELL": keep the record and the marker and
                    # look again next cycle, or a real exit is labelled no_fill
                    # and its record deleted.
                    log.warning(f"[{ticker}] Exit-fill lookup failed while reconciling "
                                f"stale stop record; retrying next cycle: {e}")
                    continue
                db.set_state(pending_key, "")

                if fill or fill_all:
                    ok = False
                    if fill:
                        ok = db.log_trade(
                            symbol=ticker, side="SELL", quantity=fill["filled_qty"],
                            price=fill["fill_price"],
                            reason="Reconciled exit — position closed at the broker with no "
                                   "bot-initiated sell on record (resting stop fill or manual "
                                   "close); matched to today's broker execution history during "
                                   "stale-stop cleanup",
                            price_source="fill",
                        )
                    try:
                        db.close_trade_outcome(ticker, exit_price=fill_all["fill_price"], exit_source="broker_exit",
                                               exit_price_source="fill", exit_fill_at=fill_all.get("fill_time"),
                                               exit_fill_at_source=fill_all.get("fill_time_source"))
                    except Exception as e:
                        log.error(f"[{ticker}] close_trade_outcome failed after reconciling "
                                  f"exit: {e}")
                    try:   # log-only: stop price vs fill, once the trade row is written
                        if ok:
                            _log_stop_slippage(ticker, rec.get("stop_price"), fill_all,
                                               "reconcile_stale_stop", rec.get("broker_order_id"),
                                               trailing_active=rec.get("trailing_active"),
                                               stop_method=rec.get("stop_method"))
                    except Exception:
                        pass
                    msg = (f"Reconciled untracked exit for {ticker}: SELL "
                           f"{fill['filled_qty']:g} @ ${fill['fill_price']:.2f}" if fill else
                           f"Reconciled exit for {ticker}: its sells were already booked as "
                           f"partial exits; outcome closed")
                    all_actions.append(msg)
                    new_actions.append(msg)
                else:
                    msg = (f"{ticker} position disappeared with NO matching SELL execution "
                           f"found in today's broker history — trade/outcome NOT recorded, "
                           f"needs manual reconciliation against a broker statement")
                    all_actions.append(msg)
                    new_actions.append(msg)
                    log.error(f"[{ticker}] {msg}")
                    try:
                        db.flag_orphan_outcomes_for(ticker, "no_fill")   # professor M120
                    except Exception as e:
                        log.error(f"[{ticker}] could not flag the open outcome orphaned: {e}")
                    if _reconcile_alert_due(f"unreconciled_exit_{ticker}"):
                        try:
                            import alerts
                            alerts._send(
                                f"🚨 UNRECONCILED EXIT — <b>{ticker}</b>\n"
                                f"Position closed at the broker but no matching SELL execution "
                                f"was found in today's history. Trade and outcome NOT recorded. "
                                f"Check TWS/account statement to reconstruct manually."
                            )
                        except Exception as e:
                            log.error(f"[{ticker}] Could not send unreconciled-exit alert: {e}")

                db.delete_position_stop(ticker)

        # 2b. Resting SELL stops for more shares than held (professor M54,
        # 2026-10-28): the one check that catches every stacked-stop race
        # (a late stop after a lost reply, two paths interleaving). If both
        # trigger they oversell into a short. Two consecutive cycles, like
        # the orphan check, then fix under the ticker lock.
        stop_qty: dict[str, float] = {}
        for o in working:
            stop_qty[o["ticker"]] = stop_qty.get(o["ticker"], 0.0) + float(o["qty"])
        # A partly covered position (some stop, but for fewer shares than
        # held) is fixed the same way (audit 22:53, A2253-4); no stop at all
        # is section 3's alert.
        # Tickers the reads disagree on (the cache reads them flat, a fresh
        # read shows them held) are checked at the fresh-read quantity.
        overstop_check = dict(held)
        for ticker in disagree:
            overstop_check.setdefault(ticker, round(abs(float(fresh[ticker])), 4))
        # While the reads disagree, work out each ticker's smaller read once,
        # up front: its sign-flip / fresh-missing alerts then go out on the
        # first cycle, even for a ticker whose stops match or that is naked.
        smaller = {t: _smaller_read(t) for t in overstop_check} if disagree else {}
        for ticker, qty in overstop_check.items():
            pending_key = f"overstop_pending_{ticker}"
            covered = stop_qty.get(ticker, 0.0)
            in_disagree = ticker in disagree and ticker not in held
            if (ticker in longs) or (in_disagree and float(fresh[ticker]) > 0):
                # a short's SELL adds to it; _fix_overstop alerts on that
                qty = max(round(qty - _working_mkt_sell_qty(open_ords, ticker), 4), 0.0)   # professor M129
            if covered <= 0 or abs(covered - qty) <= 1e-6:
                db.set_state(pending_key, "")
                continue
            if in_disagree and covered > qty:
                # The reads disagree on this ticker, so neither quantity is
                # sure: no over-cover cancel or shrink (roadmap 00 e).
                db.set_state(pending_key, "")
                log.error(f"[{ticker}] resting stops cover {covered:g} vs {qty:g} per the fresh "
                          f"read, but the position reads disagree; over-cover fix skipped")
                if _reconcile_alert_due(f"overstop_disagree_{ticker}"):
                    try:
                        import alerts
                        alerts._send(f"🚨 STOP CHECK — <b>{ticker}</b>\nResting stops cover "
                                     f"{covered:g} shares vs {qty:g} held per a fresh read, but the "
                                     f"position reads disagree, so nothing was cancelled. Check the "
                                     f"position and its stops in TWS.")
                    except Exception as e:
                        log.error(f"[{ticker}] could not send the over-cover alert: {e}")
                continue
            # While any ticker's reads disagree, a held ticker whose fresh-read
            # quantity differs from the cache's is not sure either: no
            # over-cover cancel or shrink for it this cycle. Compared signed,
            # so a sign flip (cache +5, fresh -5) is a difference too.
            fresh_mismatch = bool(disagree) and ticker in held and (
                fresh.get(ticker) is None
                or abs(round(float(fresh.get(ticker)), 4) - cache_qty[ticker]) > 1e-6)
            if fresh_mismatch and covered > qty:
                db.set_state(pending_key, "")
                log.error(f"[{ticker}] resting stops cover {covered:g} vs held {qty:g}, but the "
                          f"fresh read shows {fresh.get(ticker)} vs {held[ticker]:g} in the cache "
                          f"while the position reads disagree; over-cover fix skipped")
                if _reconcile_alert_due(f"overstop_qty_mismatch_{ticker}"):
                    try:
                        import alerts
                        alerts._send(f"🚨 STOP CHECK — <b>{ticker}</b>\nResting stops cover "
                                     f"{covered:g} shares vs {qty:g} held, but a fresh positions "
                                     f"read shows a different quantity while the position reads "
                                     f"disagree, so nothing was cancelled. Check the position and "
                                     f"its stops in TWS.")
                    except Exception as e:
                        log.error(f"[{ticker}] could not send the over-cover alert: {e}")
                continue
            # Under-cover while the reads differ: stops never go past the
            # smaller read. Already at or past it: report, add nothing.
            cap = smaller.get(ticker) if (in_disagree or fresh_mismatch) else None
            if cap is not None and covered >= cap - 1e-6 and fresh_mismatch:
                db.set_state(pending_key, "")
                log.error(f"[{ticker}] resting stops cover {covered:g}, at or above the smaller "
                          f"position read ({cap:g}) while the reads disagree; no stop added")
                if _reconcile_alert_due(f"overstop_min_read_{ticker}"):
                    try:
                        import alerts
                        alerts._send(f"🚨 STOP CHECK — <b>{ticker}</b>\nResting stops cover "
                                     f"{covered:g} shares, which "
                                     f"{'exceeds' if covered > cap + 1e-6 else 'matches'} the "
                                     f"smaller position read ({cap:g}) while the reads disagree. "
                                     f"No stop added and nothing cancelled. Check the position "
                                     f"and its stops in TWS.")
                    except Exception as e:
                        log.error(f"[{ticker}] could not send the smaller-read alert: {e}")
                continue
            if not _pending_marker_ready(pending_key):
                log.warning(f"[{ticker}] resting stops cover {covered:g} vs held {qty:g}; "
                            f"confirming next cycle")
                continue
            db.set_state(pending_key, "")
            if in_disagree:
                msg = _fix_overstop_safe(ticker, fresh_qty=float(fresh[ticker]), allow_cancel=False,
                                         max_qty=cap)
            elif fresh_mismatch:
                msg = _fix_overstop_safe(ticker, allow_cancel=False, max_qty=cap)   # add only
            else:
                # Before a trim (cancel all, re-place for the cache's count), a
                # fresh read should agree with the cache, read even when no
                # ticker looks flat (RECONCILE_TRIM_FRESH_CHECK_MODE): enforce
                # reads it here, shadow after the cycle's order work.
                trim_mode = _trim_fresh_mode() if covered > qty + 1e-6 else "off"
                trim = (_trim_fresh_check(ticker, cache_qty.get(ticker), fresh, trim_box)
                        if trim_mode == "enforce" else None)
                if trim is not None and trim["block"]:
                    msg = _trim_fresh_enforce_alert(
                        ticker, trim, _fix_overstop_safe(ticker, allow_cancel=False,
                                                         max_qty=trim["cap"]))
                    all_actions.append(msg)
                    new_actions.append(msg)
                    _record_trim_fresh_check(ticker, trim, covered, cache_qty.get(ticker))
                    continue
                if trim_mode == "shadow":
                    fix_out: dict = {}
                    msg = _fix_overstop_safe(ticker, outcome_out=fix_out)
                    if fix_out.get("cancel_sent"):
                        trim_shadow.append((ticker, covered, fix_out))
                else:
                    msg = _fix_overstop_safe(ticker)
            all_actions.append(msg)
            new_actions.append(msg)
            try:
                import alerts
                if _stop_fix_alert_due(ticker, msg):
                    alerts._send(f"STOP RECONCILE — {msg}")
            except Exception:
                pass

        # 3. Positions with no protective stop at the broker → alert, and
        # escalate to Telegram once it's been genuinely sustained.
        #
        # Incident 2026-07-29/30 (AMD): this case was silenced to log-only
        # on 2026-07-28 along with the routine orphan-cancel/stale-record
        # noise, but it's a different kind of event -- it's the one thing
        # standing between a real gap and someone actually finding out.
        # AMD sat fully naked for ~30 hours while this fired to the log
        # every 15 minutes (49x) and nobody saw it. Full silence traded too
        # much for the noise fix it was solving.
        #
        # Compromise: still no Telegram ping for a stop that's merely
        # mid-transition (a TRIM/replace can leave a position briefly
        # unstopped for one cycle in the ordinary course of things) -- only
        # once the SAME ticker has been continuously unstopped across 3
        # consecutive cycles (~45 min) does it escalate, and then on the
        # normal RECONCILE_ALERT_THROTTLE_HOURS cadence after that so it
        # doesn't spam every 15 minutes for a known, ongoing issue either.
        stopped_tickers = {o["ticker"] for o in working}
        for ticker in stopped_tickers:
            db.set_state(f"no_stop_since_{ticker}", "")  # has a stop again -- reset
        # A ticker the cache reads flat but a fresh read shows held (disagree)
        # is checked too, at the fresh-read quantity: a naked one gets the
        # alert and the auto-stop like any other (roadmap 00 d).
        naked_check = dict(held)
        for ticker in disagree:
            naked_check.setdefault(ticker, round(abs(float(fresh[ticker])), 4))
        for ticker, qty in naked_check.items():
            if ticker not in stopped_tickers:
                msg = f"⚠️ {ticker} ({qty} shares) has NO protective stop at the broker"
                all_actions.append(msg)
                if _reconcile_alert_due(f"no_stop_{ticker}"):
                    new_actions.append(msg)

                since_key = f"no_stop_since_{ticker}"
                since = db.get_state(since_key)
                # A marker left by a position that closed while naked isn't
                # "the previous cycle": restart the count if this ticker
                # wasn't seen naked within two cycles (audit 02:53, A0253-8).
                seen_key = f"no_stop_seen_{ticker}"
                seen = db.get_state(seen_key)
                now_iso = datetime.now(timezone.utc).isoformat()
                db.set_state(seen_key, now_iso)
                try:
                    stale = not seen or (datetime.now(timezone.utc)
                                         - datetime.fromisoformat(seen)).total_seconds() > 2400
                except ValueError:
                    stale = True
                if since and stale:
                    since = None
                if not since:
                    db.set_state(since_key, datetime.now(timezone.utc).isoformat())
                else:
                    # Naked on two consecutive cycles: put a stop on at the
                    # recorded level instead of only alerting (A0053-2).
                    if ticker in disagree and ticker not in held:
                        fix = _fix_overstop_safe(ticker, fresh_qty=float(fresh[ticker]),
                                                 allow_cancel=False, max_qty=smaller.get(ticker, 0.0))
                    elif disagree:
                        fix = _fix_overstop_safe(ticker, allow_cancel=False,
                                                 max_qty=smaller.get(ticker, 0.0))
                    elif _fresh_read_short(ticker, float(held.get(ticker, 0.0))):
                        # The cache reads long, a fresh read short: a SELL
                        # stop would add to a short (alert sent above).
                        fix = (f"🚨 {ticker}: position reads disagree on sign; no SELL stop "
                               f"placed — check the position in TWS")
                    else:
                        fix = _fix_overstop_safe(ticker)
                    all_actions.append(fix)
                    new_actions.append(fix)
                    if fix.startswith("🔧"):
                        try:
                            import alerts
                            if _stop_fix_alert_due(ticker, fix):
                                alerts._send(f"STOP RECONCILE — {fix}")
                        except Exception:
                            pass
                        continue
                    elapsed_min = (datetime.now(timezone.utc)
                                   - datetime.fromisoformat(since)).total_seconds() / 60
                    if elapsed_min >= 45 and _reconcile_alert_due(f"no_stop_telegram_{ticker}"):
                        try:
                            import alerts
                            alerts._send(
                                f"🚨 UNPROTECTED POSITION — <b>{ticker}</b>\n"
                                f"{qty:g} shares with no protective stop at the broker for "
                                f"{elapsed_min / 60:.1f}+ hours. Place a stop manually in TWS "
                                f"or check why one wasn't placed."
                            )
                        except Exception as e:
                            log.error(f"[{ticker}] Could not send unprotected-position alert: {e}")

        # Part of a held long sold by a resting stop (04z); alerts on its own.
        partial = _book_partial_stop_fills(
            {t: q for t, q in cache_qty.items() if q > 0}, records,
            pending_sell_tickers, skip=set(disagree))
        all_actions.extend(partial)
        new_actions.extend(partial)
        if trim_shadow:
            _flush_trim_fresh_shadow(trim_shadow, fresh, trim_box)

        if all_actions:
            log.info("Stop reconciliation status: " + " | ".join(all_actions))
        else:
            log.info("Stop reconciliation: broker and DB in sync.")

        if new_actions:
            # Logged only, not sent to Telegram — see this task's docstring.
            log.warning("Stop reconciliation — new/unthrottled: " + " | ".join(new_actions))
    except Exception as e:
        log.error(f"reconcile_stop_orders failed: {e}")
        raise self.retry(exc=e, countdown=120)


_OLLAMA_GPU_CHECK_TIMEOUT_S = 300   # see check_ollama_gpu_health docstring
_OLLAMA_RESTART_THROTTLE_S  = 1800  # don't restart more than once per 30 min


def restart_ollama_and_alert(reason: str) -> bool:
    """
    Shared by check_ollama_gpu_health (periodic, low-frequency safety net)
    and agents.analyst._stub_recommendation (reacts to real production
    failures — see its own comment for why that path matters more). Both
    share the same throttle key so they can never double-restart each
    other. Returns True if a restart was actually performed.
    """
    import db
    from datetime import datetime as _dt, timezone as _tz
    last = db.get_state("ollama_restart_at")
    now = _dt.now(_tz.utc)
    due = True
    if last:
        try:
            due = (now - _dt.fromisoformat(last)).total_seconds() >= _OLLAMA_RESTART_THROTTLE_S
        except ValueError:
            pass
    if not due:
        log.warning(f"restart_ollama_and_alert: restarted recently, not restarting again yet ({reason})")
        return False
    db.set_state("ollama_restart_at", now.isoformat())

    import subprocess
    result = subprocess.run(
        ["sudo", "-n", "systemctl", "restart", "ollama.service"],
        capture_output=True, text=True, timeout=30,
    )
    import alerts
    if result.returncode == 0:
        alerts._send(
            f"🔧 <b>Ollama auto-recovery</b>\n{reason} — restarted ollama.service "
            f"automatically. Next analysis may take a minute longer while it reloads."
        )
    else:
        alerts._send(
            f"⚠️ <b>Ollama auto-recovery FAILED</b>\n{reason}, and the automatic restart "
            f"failed (rc={result.returncode}): {result.stderr.strip()[:300]}\n"
            f"Needs a manual `sudo systemctl restart ollama.service`."
        )
    return result.returncode == 0


# Other processes holding GPU memory count as "foreign" above this many MiB
# (a desktop session or a small CUDA context holds a few hundred).
_GPU_FOREIGN_MIN_MIB = 1024
_GPU_QUERY_TIMEOUT_S = 10
_OLLAMA_VRAM_ALERT_THROTTLE_S = 1800
# Process basenames that are ollama's own (never "foreign"). After an ollama
# upgrade, check the runner's name in nvidia-smi: an unlisted runner counts
# as foreign, so recovery falls back to alerts and never unloads.
_GPU_OLLAMA_RUNNERS = frozenset({"ollama", "llama-server", "ollama_llama_server"})


def _gpu_other_apps() -> list[dict] | None:
    """GPU compute processes other than ollama's own runners, from
    nvidia-smi --query-compute-apps (graphics-only contexts aren't listed),
    summed per pid across GPUs: [{"pid", "name", "mib"}], largest first.
    Kept: rows over _GPU_FOREIGN_MIN_MIB, and rows whose memory reads
    unknown ("[N/A]", mib None), which count as foreign. None when
    nvidia-smi can't be read. Never raises."""
    try:
        import subprocess
        r = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
                            "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=_GPU_QUERY_TIMEOUT_S)
        if r.returncode != 0:
            return None
        per: dict = {}
        for line in r.stdout.splitlines():
            if line.count(",") < 2:
                continue
            pid, rest = (x.strip() for x in line.split(",", 1))
            name, mib = (x.strip() for x in rest.rsplit(",", 1))
            base = name.rsplit("/", 1)[-1]
            if base in _GPU_OLLAMA_RUNNERS:
                continue
            try:
                mib = int(float(mib))
            except ValueError:
                mib = None
            e = per.setdefault(pid, {"pid": int(pid) if pid.isdigit() else pid,
                                     "name": base[:60], "mib": 0})
            e["mib"] = None if (mib is None or e["mib"] is None) else e["mib"] + mib
        return sorted((e for e in per.values() if e["mib"] is None or e["mib"] > _GPU_FOREIGN_MIN_MIB),
                      key=lambda e: -(e["mib"] if e["mib"] is not None else 10 ** 9))
    except Exception:
        return None


def _gpu_unlisted_mib() -> int | None:
    """GPU memory in use that no compute process accounts for: the sum of
    nvidia-smi --query-gpu memory.used minus the sum of every compute app's
    used_memory (ollama's included). Graphics-type holders (an emulator, a
    GL/Vulkan app) aren't in --query-compute-apps, so this is how they show
    (audit 2026-12-07 07:23 #3). Normally ~30 MiB per GPU (desktop and
    driver). None when unreadable. Never raises."""
    try:
        import subprocess

        def _q(args):
            r = subprocess.run(["nvidia-smi", *args, "--format=csv,noheader,nounits"],
                               capture_output=True, text=True, timeout=_GPU_QUERY_TIMEOUT_S)
            if r.returncode != 0:
                raise RuntimeError("nvidia-smi")
            return r.stdout.splitlines()
        used = sum(int(float(x.strip())) for x in _q(["--query-gpu=memory.used"]) if x.strip())
        apps = 0
        for line in _q(["--query-compute-apps=pid,used_memory"]):
            if "," in line:
                try:
                    apps += int(float(line.rsplit(",", 1)[1].strip()))
                except ValueError:
                    pass
        return max(0, used - apps)
    except Exception:
        return None


def _throttle_due(key: str, seconds: float, now) -> bool:
    """db state key `key` older than `seconds` (or unset/unreadable).
    Never raises (False on a DB error, so nothing repeats unthrottled)."""
    try:
        import db
        from datetime import datetime as _dt
        last = db.get_state(key)
        if not last:
            return True
        return (now - _dt.fromisoformat(last)).total_seconds() >= seconds
    except ValueError:
        return True
    except Exception:
        return False


def _ollama_vram_alert(text: str, now) -> None:
    """One Telegram alert per _OLLAMA_VRAM_ALERT_THROTTLE_S (state key
    ollama_vram_alert_at), one send attempt (keep-warm's time limit).
    Never raises."""
    try:
        if _throttle_due("ollama_vram_alert_at", _OLLAMA_VRAM_ALERT_THROTTLE_S, now):
            import alerts
            import db
            db.set_state("ollama_vram_alert_at", now.isoformat())
            alerts._send(text, _max_attempts=1)
    except Exception as e:
        log.warning(f"ollama VRAM alert not sent: {type(e).__name__}")


def _ollama_vram_check(share, source: str) -> str | None:
    """What to do about the analyst model's GPU share (config
    OLLAMA_VRAM_RECOVERY_ENABLED; None when off). None when the share is
    unknown or at or above OLLAMA_VRAM_SHARE_FLOOR. Below it:
      - another process holds GPU memory, or nvidia-smi is unreadable: one
        throttled alert, nothing unloaded ("foreign" / "gpu unknown");
      - no other process and no unload within 2 x
        OLLAMA_VRAM_RECOVERY_THROTTLE_S: unload the model (keep_alive 0) so
        the next analysis reloads it onto the GPUs ("unloaded"), never
        within OLLAMA_VRAM_RECOVERY_THROTTLE_S of an ollama restart
        ("throttled"); its own key ollama_vram_unload_at is written only
        after a successful unload;
      - still low after a recent unload: escalate to
        restart_ollama_and_alert (its own 30-min throttle; "restart") once
        the unload is OLLAMA_VRAM_RECOVERY_THROTTLE_S old, else
        "throttled".
    Never raises."""
    try:
        import config
        if not getattr(config, "OLLAMA_VRAM_RECOVERY_ENABLED", False):
            return None          # off: keep-warm behaves as before
        floor = float(getattr(config, "OLLAMA_VRAM_SHARE_FLOOR", 0.90))
        if share is None or share >= floor:
            return None
        import db
        from datetime import datetime as _dt, timezone as _tz
        now = _dt.now(_tz.utc)
        pct = f"{share:.0%}"
        head = (f"⚠️ <b>Analyst model mostly off the GPU</b>\nOnly {pct} of the 72B is in VRAM "
                f"(floor {floor:.0%}), so verdicts run slowly or time out.")
        others = _gpu_other_apps()
        if others is None:
            log.warning(f"analyst model at {pct} in VRAM ({source}); nvidia-smi unreadable, not unloading")
            _ollama_vram_alert(head + " GPU processes unreadable (nvidia-smi); check the GPUs.", now)
            return "gpu unknown"
        if not others:
            unlisted = _gpu_unlisted_mib()
            if unlisted is not None and unlisted > _GPU_FOREIGN_MIN_MIB:
                # Held by a graphics-type process nvidia-smi doesn't list per
                # app: alert, never unload or restart (neither can help).
                others = [{"pid": "?", "name": "unlisted (graphics) GPU memory", "mib": unlisted}]
        if others:
            names = ", ".join(f"{o['name']} (pid {o['pid']}, "
                              + (f"{o['mib'] / 1024:.1f} GB)" if o["mib"] is not None else "memory unknown)")
                              for o in others[:3])
            log.warning(f"analyst model at {pct} in VRAM ({source}); other GPU processes: {names}")
            _ollama_vram_alert(head + f" Other GPU processes: {names}. Stop or pause them; "
                               "Helios reloads the model once the GPUs are free.", now)
            return "foreign"
        throttle = float(getattr(config, "OLLAMA_VRAM_RECOVERY_THROTTLE_S", 900))
        if not _throttle_due("ollama_restart_at", throttle, now):
            log.warning(f"analyst model at {pct} in VRAM ({source}); ollama restarted recently, waiting")
            return "throttled"
        if not _throttle_due("ollama_vram_unload_at", 2 * throttle, now):
            # Unloaded recently and still low with nothing else on the GPUs:
            # an unload doesn't fix it, so escalate to the service restart.
            if not _throttle_due("ollama_vram_unload_at", throttle, now):
                return "throttled"
            log.error(f"analyst model still at {pct} in VRAM ({source}) after an unload: restarting ollama")
            done = restart_ollama_and_alert(f"72B still at {pct} in VRAM after an unload")
            return "restart" if done else "throttled"
        import requests
        from agents import analyst
        try:
            requests.post(f"{analyst.OLLAMA_HOST}/api/generate",
                          json={"model": analyst.ANALYST_MODEL, "keep_alive": 0},
                          timeout=_KEEP_WARM_POST_TIMEOUT_S).raise_for_status()
        except Exception as e:
            log.error(f"analyst model at {pct} in VRAM ({source}); unload failed: {type(e).__name__}")
            return "unload failed"
        db.set_state("ollama_vram_unload_at", now.isoformat())
        log.warning(f"analyst model at {pct} in VRAM ({source}) with no other GPU process: "
                    f"unloaded so the next analysis reloads it onto the GPUs")
        return "unloaded"
    except Exception as e:
        log.warning(f"ollama VRAM check failed: {type(e).__name__}")
        return None


@app.task(name="tasks.check_ollama_gpu_health", bind=True, max_retries=0)
def check_ollama_gpu_health(self):
    """
    Low-frequency safety net for the case where Ollama is stuck with ZERO
    real traffic to reveal it (e.g. overnight) — the primary detection path
    is now agents.analyst._stub_recommendation, which reacts to real
    production timeouts instead of manufacturing synthetic load. This task
    used to run every 10 minutes and turned out to be part of the problem:
    each probe occupies the 72B server's single concurrency slot (-np 1)
    for up to 300s, directly competing with real analyst calls. Found
    2026-07-21: real calls kept failing all day while this reported "OK"
    every time (nothing was ever stuck for hours) — the probe itself was
    adding load to an already-contended resource. Dropped to a 30-minute
    interval (see beat schedule) to cut that footprint roughly 3x while
    still catching a fully-dead-overnight scenario.

    Timeout is 300s, not a tight bound — this call can legitimately queue
    behind a real in-flight analysis (the 72B server only serves one
    request at a time), and real analyses take ~170-195s when healthy. 300s
    gives room for that without much risk of false-positive restarts, while
    still being well under the 400s+ hangs actually observed when stuck.
    """
    try:
        import time as _time
        import requests
        from config import OLLAMA_HOST, ANALYST_MODEL
        t0 = _time.monotonic()
        try:
            resp = requests.post(
                f"{OLLAMA_HOST}/api/generate",
                json={
                    "model": ANALYST_MODEL,
                    "prompt": "Reply with the single word OK.",
                    "stream": False,
                    "options": {"num_predict": 5},
                },
                timeout=_OLLAMA_GPU_CHECK_TIMEOUT_S,
            )
            resp.raise_for_status()
            healthy = bool(resp.json().get("response"))
        except Exception as e:
            log.warning(f"check_ollama_gpu_health: probe failed: {e}")
            healthy = False
        elapsed = _time.monotonic() - t0

        if healthy:
            log.info(f"check_ollama_gpu_health: OK ({elapsed:.1f}s)")
            # A reply doesn't say where the model ran (audit 2026-12-07 05:23 #1).
            try:
                from agents import analyst
                ps = analyst._ollama_ps_state()
                _ollama_vram_check((ps or {}).get("vram_share"), "periodic check")
            except Exception as e:
                log.warning(f"check_ollama_gpu_health: VRAM read failed: {type(e).__name__}")
            return

        log.error(f"check_ollama_gpu_health: {ANALYST_MODEL} unresponsive after "
                  f"{elapsed:.1f}s — likely stuck CPU-only again")
        restart_ollama_and_alert(f"{ANALYST_MODEL} unresponsive after {elapsed:.0f}s (periodic check)")
    except Exception as e:
        log.error(f"check_ollama_gpu_health failed: {e}")


_KEEP_WARM_PS_TIMEOUT_S = 5
_KEEP_WARM_POST_TIMEOUT_S = 15


def _ollama_keep_warm_body() -> str:
    """One keep-warm pass (config OLLAMA_KEEP_WARM_ENABLED). Reads /api/ps;
    only when the analyst model is loaded at the analyst's own context
    length does it send a load-only /api/generate (no prompt) with the
    analyst's model and options (agents.analyst._ollama_options, read, not
    changed) and keep_alive OLLAMA_KEEP_WARM_KEEP_ALIVE_S. On a loaded model
    with the same runner options ollama serves that request from its
    scheduler alone (refreshing the idle timer, no completion, so not the
    single slot), and it never loads or reloads a model. Returns what it
    did, for the log and tests. Never raises."""
    try:
        import config
        if not getattr(config, "OLLAMA_KEEP_WARM_ENABLED", False):
            return "off"
        import requests
        from agents import analyst
        model, host = analyst.ANALYST_MODEL, analyst.OLLAMA_HOST
        options = analyst._ollama_options()
        try:
            models = requests.get(f"{host}/api/ps", timeout=_KEEP_WARM_PS_TIMEOUT_S
                                  ).json().get("models") or []
        except Exception as e:
            log.warning(f"ollama keep-warm: /api/ps unreadable ({type(e).__name__}); skipped")
            return "ps unreadable"
        names = {model, model if ":" in model.split("/")[-1] else f"{model}:latest"}
        m = next((m for m in models if names & {m.get("name"), m.get("model")}), None)
        if m is None:
            return "not loaded"          # the next analysis loads it, as before
        ctx = m.get("context_length")
        if ctx != options.get("num_ctx"):
            return f"loaded at another context ({ctx})"   # a ping would force a reload
        size, vram = m.get("size"), m.get("size_vram")
        share = (vram / size if isinstance(size, (int, float)) and size > 0
                 and isinstance(vram, (int, float)) else None)
        acted = _ollama_vram_check(share, "keep-warm")
        if acted in ("unloaded", "restart"):
            # Don't refresh a model just unloaded or being restarted (audit
            # 2026-12-07 05:23 #1). In the other degraded cases keep it
            # loaded: an expired 24% load would add a reload to every call.
            return f"degraded ({share:.0%}, {acted})"
        keep = int(getattr(config, "OLLAMA_KEEP_WARM_KEEP_ALIVE_S", 600))
        resp = requests.post(f"{host}/api/generate",
                             json={"model": model, "stream": False, "keep_alive": f"{keep}s",
                                   "options": options},
                             timeout=_KEEP_WARM_POST_TIMEOUT_S)
        resp.raise_for_status()
        reason = (resp.json() or {}).get("done_reason")
        return "refreshed" if reason == "load" else f"unexpected reply ({reason})"
    except Exception as e:
        log.warning(f"ollama keep-warm failed: {type(e).__name__}: {e}")
        return f"failed: {type(e).__name__}"


# Limits cover the GPU-split escalation (ps 5 s + nvidia-smi 10 s + a
# service restart up to 30 s + its alert), not just the refresh.
@app.task(name="tasks.ollama_keep_warm", ignore_result=True, soft_time_limit=90, time_limit=120)
def ollama_keep_warm():
    """Ops, every 4 min weekdays 05:00-18:56 ET (beat ollama-keep-warm):
    _ollama_keep_warm_body. Logs only what isn't routine."""
    out = _ollama_keep_warm_body()
    if out in ("refreshed", "not loaded", "off"):
        log.debug(f"ollama keep-warm: {out}")
    else:
        log.info(f"ollama keep-warm: {out}")
    return out


_ib_link_poll_failing = False   # this fork's last poll failed to connect
# After a failed connect this fork skips polls for _IB_LINK_POLL_BACKOFF_S
# (audit 2026-12-07 23:23 #7): with TWS down, get_ib's own warning and its
# connect wait would otherwise repeat every 30 s on an ops fork.
_IB_LINK_POLL_BACKOFF_S = 60.0
_ib_link_poll_skip_until = 0.0


@app.task(name="tasks.ib_link_poll", ignore_result=True, soft_time_limit=20, time_limit=30)
def ib_link_poll():
    """Every 30 s in regular hours on an ops fork (config IB_LINK_POLL_ENABLED):
    reads IBKR link codes TWS has already queued so an outage is stamped in
    the shared link key within about 30 s, not only when a process next
    places or checks an order (audit 2026-12-07 21:23 #2: the guard shadow
    undercounted). Sends nothing to IBKR beyond get_ib's own heartbeat."""
    try:
        from config import IB_LINK_POLL_ENABLED
        if not IB_LINK_POLL_ENABLED:
            return
        from market_data import is_market_hours
        if not is_market_hours():
            return
        import time as _time
        import ibkr
        global _ib_link_poll_failing, _ib_link_poll_skip_until
        if _time.monotonic() < _ib_link_poll_skip_until:
            return
        res = ibkr.poll_ib_link()
        _ib_link_poll_skip_until = (_time.monotonic() + _IB_LINK_POLL_BACKOFF_S
                                    if res.get("error") else 0.0)
        # get_ib already warns on each failed connect; this logs only the
        # change, so a session with TWS down adds one line, not one a poll.
        if res.get("error") and not _ib_link_poll_failing:
            log.warning(f"ib_link_poll: connect failing ({res['error']}); next line when it recovers")
        elif not res.get("error") and _ib_link_poll_failing:
            log.info("ib_link_poll: connect recovered")
        _ib_link_poll_failing = bool(res.get("error"))
    except Exception as e:
        log.warning(f"ib_link_poll failed: {type(e).__name__}: {e}")


# How long the pre-open Yahoo warm-up waits on its read (execution's own
# Yahoo read waits 8 s too). A read still running after that finishes on its
# own thread and still leaves the crumb behind.
_WARM_YAHOO_TIMEOUT_S = 8.0


@app.task(name="tasks.warm_yahoo_fallback", ignore_result=True, soft_time_limit=30, time_limit=45)
def warm_yahoo_fallback():
    """Ops, weekdays 09:20 and 09:27 ET (beat warm-yahoo-fallback), only
    with config STALE_QUOTE_FALLBACK_ENABLED on: one bounded Yahoo read of
    SPY (quote_fallback.warm_fetch) so the stale-quote fallback's first live
    read at the open doesn't also pay for yfinance's cookie and crumb fetch.
    yfinance keeps those per process, and beat can't target a given fork of
    the prefork ops worker: each run warms whichever fork takes it, so two
    runs raise the odds that more than one is warm. Off the order path;
    logs one line and returns what happened. Never raises."""
    try:
        import config
        if not getattr(config, "STALE_QUOTE_FALLBACK_ENABLED", False):
            log.debug("yahoo fallback warm-up: off")
            return "off"
        import time
        import quote_fallback
        t0 = time.monotonic()
        out = quote_fallback.warm_fetch("SPY", _WARM_YAHOO_TIMEOUT_S)
        secs = round(time.monotonic() - t0, 1)
        log.info(f"yahoo fallback warm-up: {out} in {secs:.1f} s (pid {os.getpid()})")
        try:
            # Record only (audit 2026-12-07 03:23 #5): which fork warmed and how.
            import db
            db.log_activity_queued("yahoo_warm", "SPY", f"yahoo fallback warm-up: {out} in {secs:.1f} s",
                                   "neutral", {"result": out, "secs": secs, "pid": os.getpid()})
        except Exception as e:
            log.debug(f"yahoo warm-up row not written: {type(e).__name__}")
        return out
    except Exception as e:
        log.warning(f"yahoo fallback warm-up failed: {type(e).__name__}")
        return f"error:{type(e).__name__}"


_VECTOR_STORE_CHECK_SCRIPT = """
import sys
import vector_store as vs
for name in vs.COLLECTIONS:
    print(f"CHECKING:{name}", flush=True)
    col = vs._get_collection(name)
    n = col.count()
    print(f"OK:{name}:{n}", flush=True)
print("ALL_OK", flush=True)
"""


def _run_vector_store_check() -> tuple[set[str], set[str], "subprocess.CompletedProcess"]:
    """Runs _VECTOR_STORE_CHECK_SCRIPT in a fresh subprocess. Returns
    (collections that started but never reported OK, those that did, the
    finished process)."""
    import subprocess
    import sys as _sys
    result = subprocess.run(
        [_sys.executable, "-c", _VECTOR_STORE_CHECK_SCRIPT],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "CUDA_VISIBLE_DEVICES": ""},
    )
    lines = [l for l in result.stdout.splitlines() if l.strip()]
    checking = {l.split(":", 1)[1] for l in lines if l.startswith("CHECKING:")}
    ok = {l.split(":", 2)[1] for l in lines if l.startswith("OK:")}
    return checking - ok, ok, result


def _check_exit_note(result) -> str:
    """'exit -11 (segfault)' or 'exit 1: <last stderr line>' for the log."""
    rc = result.returncode
    if rc == -11:
        return "exit -11 (segfault)"
    tail = (result.stderr or "").strip().splitlines()[-1:] or [""]
    return f"exit {rc}: {tail[0][:300]}"


# Two 120 s checks plus a rebuild (about 2.5 s per 4,000 documents) fit well inside.
_VECTOR_STORE_HEALTH_SOFT_LIMIT_S = 600


# A pending rebuild snapshot older than this gets a (non-digest) alert, once a day.
_VECTOR_STORE_SNAPSHOT_ALERT_HOURS = 24


def _log_vector_store_rebuild(report: dict) -> bool:
    """One activity_feed row (stage vector_store_rebuild) per rebuild the
    health check ran, skipped or saw fail, and per prune skipped for a
    pending snapshot: collection, docs_before (sqlite records read),
    docs_after (count() afterwards), method (rebuild, snapshot_resume,
    skipped_read_failed, skipped_zero_docs, already_resumed, resume_gave_up,
    resume_failed, rebuild_failed, prune_skipped_snapshot_pending),
    started_at, finished_at, resume_failures, snapshot_age_hours, and error
    when there is one. Never raises; returns whether a row was written."""
    try:
        import db
        extra = {k: report.get(k) for k in ("collection", "docs_before", "docs_after", "method",
                                             "started_at", "finished_at", "docs_found", "restored",
                                             "docs_without_text", "resume_failures",
                                             "snapshot_age_hours", "resume_mode", "upserted",
                                             "landed", "remaining", "dead_lettered")}
        if report.get("error"):
            extra["error"] = report["error"]
        method = str(report.get("method", ""))
        if method.endswith("_failed") and not method.startswith("skipped"):
            message = f"'{report.get('collection')}' {method.replace('_', ' ')}: {report.get('error')}"
        elif method == "prune_skipped_snapshot_pending":
            message = (f"'{report.get('collection')}' prune skipped: rebuild snapshot pending for "
                       f"{report.get('snapshot_age_hours')} h")
        elif method.startswith(("skipped", "already", "resume_gave_up")):
            message = f"'{report.get('collection')}' rebuild skipped ({method}): nothing deleted"
        else:
            message = (f"'{report.get('collection')}' rebuilt ({method}): "
                       f"{report.get('restored')}/{report.get('docs_found')} documents restored")
        bad = method != "already_resumed" and (
            method not in ("rebuild", "snapshot_resume") or report.get("error"))
        return bool(db.log_activity("vector_store_rebuild", "", message,
                                    "negative" if bad else "neutral", extra))
    except Exception as e:
        log.warning(f"check_vector_store_health: activity row for the "
                    f"'{report.get('collection')}' rebuild failed: {e}")
        return False


def _alert_set_aside(vs, name: str, n: int) -> None:
    """Critical alert for records a rebuild set aside, once a day per
    collection. Set-asides inside the throttle window are added up in
    system_state (vector_store_dead_letter_unalerted_<name>) and the next
    alert gives the total since the last one. With n=0 (the hourly flush in
    _alert_unfinished_rebuilds) it sends only a held total, once the
    throttle allows. Never raises."""
    try:
        import db
        key = f"vector_store_dead_letter_unalerted_{name}"
        try:
            total = int(db.get_state(key) or 0) + n
        except Exception:
            total = n
        if not total:
            return
        if not _vector_store_alert_due(f"dead_letter_{name}"):
            db.set_state(key, str(total))
            return
        import alerts
        this_run = f"{n} record(s) set aside in this run, {total}" if n else f"{total} record(s) set aside"
        alerts._send(
            f"⚠️ <b>Vector store records set aside</b>\n"
            f"'{name}': {this_run} since the last alert. "
            f"Each failed to upsert on {vs._MAX_RESUME_FAILURES} resumes in a row. Their text, "
            f"metadata and error are kept in .chromadb/.rebuild-{name}.deadletter.jsonl; restore "
            f"them manually. Until then they are not in the analyst's retrieval.")
        db.set_state(key, "0")
    except Exception as e:
        log.warning(f"check_vector_store_health: set-aside alert for '{name}' failed: {e}")


def _rebuild_and_log(vs, name: str, resume_only: bool = False) -> str | None:
    """Runs vs.rebuild_collection(name), writes its activity row, and
    returns the alert line (None when another run had already resumed it,
    or when retries have stopped: _alert_unfinished_rebuilds covers that).
    A rebuild that raises gets a resume_failed / rebuild_failed row, then
    the exception goes on."""
    from datetime import datetime, timezone
    started = datetime.now(timezone.utc).isoformat()
    try:
        report = vs.rebuild_collection(name, resume_only=resume_only)
    except BaseException as e:
        _log_vector_store_rebuild({
            "collection": name, "method": "resume_failed" if resume_only else "rebuild_failed",
            "error": f"{type(e).__name__}: {e}"[:500], "started_at": started,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "resume_failures": vs.rebuild_state(name).get("failures")})
        raise
    _log_vector_store_rebuild(report)
    if report.get("method") == "skipped_count_failed" and _vector_store_alert_due(f"count_failed_{name}"):
        # Without the count, the three-failure bound can't hold: say so at once.
        import alerts
        alerts._send(
            f"⚠️ <b>Vector store rebuild blocked</b>\n"
            f"'{name}': the resume attempt could not be recorded ({report.get('error')}), "
            f"so it was not resumed. The snapshot is kept and prune stays paused for '{name}'. "
            f"Check free disk space under .chromadb.")
    if report.get("dead_lettered"):
        _alert_set_aside(vs, name, int(report["dead_lettered"]))
    if report.get("method") in ("already_resumed", "resume_gave_up", "skipped_count_failed"):
        return None
    if str(report.get("method", "")).startswith("skipped"):
        return f"{name} NOT rebuilt ({report['method']}: {report.get('error')}; nothing deleted)"
    line = f"{name} ({report.get('restored')}/{report.get('docs_found')} docs restored"
    if report.get("method") == "snapshot_resume":
        line += ", resumed from the snapshot of an unfinished rebuild"
    return line + (f"; {report['error']})" if report.get("error") else ")")


def _vector_store_alert_due(key: str) -> bool:
    """Once a day per key (system_state vector_store_alert_<key>). A state
    read or write failure counts as due: an extra alert beats none."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    try:
        import db
        last = db.get_state(f"vector_store_alert_{key}")
        if last and (now - datetime.fromisoformat(last)).total_seconds() < 24 * 3600:
            return False
        db.set_state(f"vector_store_alert_{key}", now.isoformat())
    except Exception as e:
        log.warning(f"check_vector_store_health: alert throttle state failed ({e}); alerting")
    return True


def _alert_unfinished_rebuilds(vs) -> list[str]:
    """For each pending rebuild snapshot older than
    _VECTOR_STORE_SNAPSHOT_ALERT_HOURS, or whose resumes have stopped after
    vs._MAX_RESUME_FAILURES failures, one alert a day. Its title matches no
    low-severity type in alert_policy, so it is sent at once, not digested:
    while a snapshot is pending, prune skips that collection and old
    documents stay in retrieval. Returns the collections alerted."""
    import alerts
    # Set-asides held back by the daily throttle go out once it allows,
    # without waiting for the next set-aside.
    for name in vs.COLLECTIONS:
        if vs._deadletter_path(name).exists():
            _alert_set_aside(vs, name, 0)
    sent = []
    for name in vs.pending_rebuilds():
        try:
            age = vs.snapshot_age_hours(name) or 0.0
            state = vs.rebuild_state(name)
            failures = int(state.get("failures") or 0)
            gave_up = failures >= vs._MAX_RESUME_FAILURES
            if not gave_up and age <= _VECTOR_STORE_SNAPSHOT_ALERT_HOURS:
                continue
            if not _vector_store_alert_due(f"{'gave_up' if gave_up else 'snapshot_old'}_{name}"):
                continue
            why = (f"resumes stopped after {failures} failures in a row" if gave_up
                   else f"{failures} failed resume(s) so far")
            alerts._send(
                f"⚠️ <b>Vector store rebuild unfinished</b>\n"
                f"'{name}': snapshot pending for {age:.0f} h; {why}.\n"
                f"Last error: {state.get('last_error') or 'none recorded'}\n"
                f"Prune is paused for '{name}' until it finishes, so documents past their age "
                f"limit stay in the analyst's retrieval. The snapshot is kept"
                + (f"; after fixing the cause, delete .chromadb/.rebuild-{name}.state.json to "
                   f"let the hourly health check retry." if gave_up else ".")
            )
            sent.append(name)
        except Exception as e:
            log.error(f"check_vector_store_health: unfinished-rebuild alert for '{name}' failed: {e}")
    return sent


@app.task(name="tasks.check_vector_store_health", bind=True, max_retries=0,
          soft_time_limit=_VECTOR_STORE_HEALTH_SOFT_LIMIT_S)
def check_vector_store_health(self):
    """
    A corrupted ChromaDB collection segfaults the whole process on a bare
    col.count() — happened to the "news" collection on 2026-07-17 (fixed
    with a rebuild + a cross-process write lock in vector_store.store) and
    again on 2026-07-21, three days later, despite that lock — a process
    that crashes/gets killed mid-write can still corrupt the on-disk index
    regardless of locking against concurrent writers. Checking this
    in-process isn't safe (the crash would take down this worker too), so
    each check runs in an isolated subprocess: if it dies, only that
    subprocess dies, and the last "CHECKING:<name>" line with no matching
    "OK:<name>" line tells us exactly which collection to rebuild.

    A failed collection is checked once more with the write lock held, so no
    write is in flight, and only one that fails twice is rebuilt. The rebuild
    (vector_store.rebuild_collection) puts the collection's documents back
    from sqlite; it used to delete them all. The subprocess's exit code and
    last stderr line are logged: before, every failure was reported as a
    segfault, including a plain InternalError from count().

    A rebuild that was killed partway leaves a snapshot of the collection's
    records (vector_store.pending_rebuilds); each run finishes those first.
    Every rebuild, and every one skipped because the records could not be
    read, writes an activity_feed row (stage vector_store_rebuild). A rebuild
    state sidecar left without its snapshot is removed first, so it can't
    keep prune off that collection.

    soft_time_limit: a rebuild cut off by it raises out of rebuild_collection
    with its snapshot kept, and the next run resumes it.
    """
    from celery.exceptions import SoftTimeLimitExceeded
    try:
        import vector_store as vs
        try:
            vs.clear_orphan_rebuild_states()
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            log.error(f"check_vector_store_health: clearing orphan rebuild states failed: {e}")
        # Before the resumes too: a resume that kills this worker (a segfault
        # in count()) must not keep the alert from ever being sent. The
        # once-a-day throttle stops the second call repeating it.
        _alert_unfinished_rebuilds(vs)
        resumed = []
        for name in vs.pending_rebuilds():
            try:
                log.error(f"check_vector_store_health: '{name}' has an unfinished rebuild; resuming it")
                line = _rebuild_and_log(vs, name, resume_only=True)
                if line:
                    resumed.append(line)
            except SoftTimeLimitExceeded:
                raise
            except Exception as e:
                log.error(f"check_vector_store_health: failed to resume the '{name}' rebuild: {e}")
        if resumed:
            import alerts
            alerts._send(
                f"🔧 <b>Vector store auto-recovery</b>\n"
                f"Unfinished rebuild(s) resumed: {', '.join(resumed)}"
            )
        _alert_unfinished_rebuilds(vs)

        corrupted, ok, result = _run_vector_store_check()

        if not corrupted:
            if result.returncode != 0:
                log.warning(f"check_vector_store_health: subprocess exited {result.returncode} "
                            f"but every collection reported OK first — {result.stderr[-500:]}")
            else:
                log.info(f"check_vector_store_health: OK ({len(ok)} collections)")
            return

        first_note = _check_exit_note(result)
        log.warning(f"check_vector_store_health: {sorted(corrupted)} failed count in a fresh "
                    f"process ({first_note}); checking again with writes held")
        with vs._write_lock():
            corrupted_again, _, result2 = _run_vector_store_check()
        corrupted &= corrupted_again
        if not corrupted:
            log.warning("check_vector_store_health: passed on the second check; not rebuilding")
            return

        rebuilt = []
        for name in sorted(corrupted):
            try:
                log.error(f"check_vector_store_health: '{name}' failed count twice "
                          f"({_check_exit_note(result2)}) — rebuilding from its stored documents")
                rebuilt.append(_rebuild_and_log(vs, name))
            except SoftTimeLimitExceeded:
                raise
            except Exception as e:
                log.error(f"check_vector_store_health: failed to rebuild '{name}': {e}")

        if rebuilt:
            import alerts
            alerts._send(
                f"🔧 <b>Vector store auto-recovery</b>\n"
                f"Collection(s) rebuilt: {', '.join(rebuilt)}\n"
                f"Documents were re-embedded from the store's own sqlite records (semantic-memory "
                f"context, not trading state). Nothing else was affected."
            )
    except SoftTimeLimitExceeded:
        log.error(f"check_vector_store_health: stopped at the {_VECTOR_STORE_HEALTH_SOFT_LIMIT_S} s "
                  f"soft time limit; any unfinished rebuild keeps its snapshot and resumes next run")
    except Exception as e:
        log.error(f"check_vector_store_health failed: {e}")


def _checkpoint_target_date(entry_date, days: int) -> str | None:
    """The calendar date a days-day checkpoint is labelled for: entry_date's
    date plus days, the same basis as days_held. None when unreadable."""
    try:
        from datetime import timedelta
        d = entry_date.date() if hasattr(entry_date, "date") else None
        return (d + timedelta(days=days)).isoformat() if d else None
    except Exception:
        return None


def _log_outcome_checkpoint(o: dict, days: int, days_held: int, price: float) -> None:
    """One activity_feed row per checkpoint written, so when and from what
    each 30/60/90-day price was taken can be read back (trade_outcomes keeps
    only the price). Never raises."""
    try:
        import db
        from datetime import datetime, timezone
        db.log_activity("outcome_checkpoint", o.get("ticker") or "",
                        f"{days}d checkpoint written (held {days_held}d)", "neutral",
                        {"outcome_id": o.get("id"), "approval_id": o.get("approval_id"),
                         "env": o.get("trading_env"), "checkpoint_days": days,
                         "days_held": days_held, "price": round(float(price), 4),
                         "source": "yfinance fast_info.last_price",
                         "entry_date": str(o.get("entry_date")),
                         # How late the price is against its label (audit
                         # 2026-11-07 13:07 #7: 278 written on 11-03, a
                         # median 37 days late). The price is today's either way.
                         "days_late": days_held - days,
                         "target_date": _checkpoint_target_date(o.get("entry_date"), days),
                         "written_at": datetime.now(timezone.utc).isoformat()})
    except Exception as e:
        log.warning(f"[{o.get('ticker')}] checkpoint activity row failed: {e}")


@app.task(name="tasks.review_trade_outcomes", bind=True, max_retries=2)
def review_trade_outcomes(self):
    """
    Record 30/60/90-day prices for open trade outcomes.
    Uses >= threshold (not an exact-day match) so a missed run — scheduler
    downtime, a holiday, the box being off — doesn't permanently skip a
    checkpoint; each checkpoint is only ever written once (guarded by the
    review_Xd_price column already being NULL).

    Covers the open rows of both envs (paper rows went unreviewed after the
    switch to live). Price checkpoints only: the price is market data
    (yfinance), the write goes to that row by id, and nothing here reads the
    account or the broker or touches stops or positions.

    Then notes orders still 'submitted' hours after they were sent
    (db.mark_stale_submitted_orders: reconcile_note only, never status).
    """
    try:
        import db
        import yfinance as yf
        from datetime import date

        # days_held keeps its original basis (local date minus entry_date's
        # UTC date): the checkpoint day is part of how outcomes are measured.
        outcomes = db.get_open_outcomes(all_envs=True)
        prices: dict[str, float | None] = {}   # one fetch per ticker per run
        for o in outcomes:
            if not o.get("entry_date"):
                continue
            days_held = (date.today() - o["entry_date"].date()).days

            pending_checkpoints = [
                days for days, col in (
                    (30, "review_30d_price"),
                    (60, "review_60d_price"),
                    (90, "review_90d_price"),
                )
                if days_held >= days and o.get(col) is None
            ]
            if not pending_checkpoints:
                continue

            if o["ticker"] not in prices:
                try:
                    prices[o["ticker"]] = yf.Ticker(o["ticker"]).fast_info.last_price
                except Exception as e:
                    log.warning(f"[{o['ticker']}] price fetch failed: {e}")
                    prices[o["ticker"]] = None
            price = prices[o["ticker"]]
            if not price:
                continue

            for days in pending_checkpoints:
                written = db.update_outcome_price(o["approval_id"], days, price,
                                                  outcome_id=o.get("id"))
                if not written:
                    log.warning(f"[{o['ticker']}] {days}d checkpoint not written "
                                f"(outcome {o.get('id')}, approval {o['approval_id']}): "
                                f"{'write failed' if written is None else 'no open row with it unset'}")
                    continue
                log.info(f"[{o['ticker']}] {days}d checkpoint (held {days_held}d): ${price:.2f}")
                _log_outcome_checkpoint(o, days, days_held, price)

        # Record-keeping: note orders still 'submitted' hours after they were
        # sent (reconcile_note only; status and the broker are not touched).
        try:
            noted = db.mark_stale_submitted_orders()
            if noted:
                log.warning(f"review_trade_outcomes: {noted} order row(s) still 'submitted' "
                            f"noted as {db.STALE_SUBMITTED_NOTE}")
        except Exception as e:
            log.warning(f"review_trade_outcomes: stale submitted-order note failed: {e}")
    except Exception as e:
        log.error(f"review_trade_outcomes failed: {e}")
        raise self.retry(exc=e, countdown=120)


@app.task(name="tasks.prune_vector_store", bind=True, max_retries=1)
def prune_vector_store(self):
    """Age-based pruning of ChromaDB collections to keep context fresh."""
    try:
        import vector_store
        # (collection, max_age_days)
        for collection, max_age in vector_store.PRUNE_MAX_AGE_DAYS.items():
            try:
                age = vector_store.snapshot_age_hours(collection)
                if age is not None:
                    # prune_old_documents would skip it too (under the lock);
                    # this leaves a row so the pause is visible.
                    log.warning(f"prune_vector_store: '{collection}' has a rebuild snapshot pending "
                                f"for {age:.1f} h; not pruned")
                    from datetime import datetime, timezone
                    now = datetime.now(timezone.utc).isoformat()
                    _log_vector_store_rebuild({
                        "collection": collection, "method": "prune_skipped_snapshot_pending",
                        "snapshot_age_hours": round(age, 1), "started_at": now, "finished_at": now})
                    continue
                n = vector_store.prune_old_documents(collection, max_age_days=max_age)
                if n:
                    log.info(f"Pruned {n} docs from '{collection}' (>{max_age}d old)")
            except Exception as e:
                log.warning(f"Could not prune '{collection}': {e}")
        # arxiv is intentionally not pruned (papers are timeless reference material)
    except Exception as e:
        log.error(f"prune_vector_store failed: {e}")
        raise self.retry(exc=e, countdown=300)


@app.task(name="tasks.prune_seen_items", bind=True, max_retries=1)
def prune_seen_items(self):
    """seen_items has no TTL otherwise — a row per distinct news/filing/
    insider/options item ever ingested (75 tickers x multiple sources,
    indefinitely) piles up on the Supabase free tier with nothing ever
    reclaiming it."""
    try:
        import db
        n_general = db.prune_seen_items(days=90)
        n_options = db.prune_seen_items(days=7, source="options_flow_dispatch")
        n_chat = db.prune_chat_history(days=30)
        log.info(f"Pruned seen_items: {n_general} general (>90d), {n_options} options dispatch (>7d), "
                 f"{n_chat} chat_history rows (>30d)")
    except Exception as e:
        log.error(f"prune_seen_items failed: {e}")
        raise self.retry(exc=e, countdown=300)


def _weekly_readout_note(now=None) -> str:
    """One line for the self-review's Telegram text (audit 2026-12-06 09:23
    #1c): where this week's weekly_readouts file is and which sections
    failed, read from the file's header. Not given to the model or stored in
    vector memory. "" when there is no file for today. Never raises."""
    try:
        import os
        import re
        import weekly_readouts as wr
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        now = now or datetime.now(timezone.utc)
        name = f"weekly-{now.astimezone(ZoneInfo('America/New_York')):%Y-%m-%d}.md"
        path = os.path.join(wr.OUT_DIR, name)
        if not os.path.exists(path):
            return ""
        with open(path) as f:
            head = f.read(4000)
        m = re.search(r"Section status: (.*?)\.\n", head, re.S)
        parts = [p.strip() for p in (m.group(1).split(",") if m else []) if p.strip()]
        failed = [p.split(" ", 1)[0] for p in parts if " failed" in p]
        rel = os.path.relpath(path, wr.ROOT)
        status = (f"{len(parts) - len(failed)} of {len(parts)} sections ok"
                  + (f", failed: {', '.join(failed)}" if failed else "")) if parts else "status unread"
        return f"\n\n📊 Weekly readouts: {rel} ({status})"
    except Exception as e:
        log.warning(f"weekly readout note failed: {e}")
        return ""


@app.task(name="tasks.weekly_self_review", bind=True, max_retries=1)
def weekly_self_review(self):
    """
    Weekly performance self-review: closed-trade outcomes + alpha, conviction
    calibration, bucket attribution, slippage, ingestion health — synthesized
    into a narrative by the analyst model, sent to Telegram and stored in
    ChromaDB. This is the closest a solo operator gets to an institutional
    performance-review cadence; the human reads it and adjusts
    knowledge/*.md or config.py accordingly.
    """
    try:
        import db
        import alerts
        from datetime import datetime, timedelta, timezone

        cutoff = datetime.now(timezone.utc) - timedelta(days=7)
        all_outcomes = db.get_all_outcomes(limit=500)
        week_closed = [
            o for o in all_outcomes
            if o.get("exit_date") and o["exit_date"] >= cutoff
        ]
        wins = sum(1 for o in week_closed if o.get("was_correct"))
        alphas = [o["alpha_pct"] for o in week_closed if o.get("alpha_pct") is not None]
        avg_alpha = sum(alphas) / len(alphas) if alphas else None

        calibration = db.get_conviction_calibration()
        attribution = db.get_bucket_attribution()
        slippage = db.get_slippage_summary()
        ingestion_issues = _get_stale_ingestion_sources()

        context_lines = [
            f"=== WEEK OF {datetime.now(timezone.utc).strftime('%Y-%m-%d')} ===",
            f"Closed trades this week: {len(week_closed)}, wins: {wins}"
            + (f" ({wins/len(week_closed):.0%} win rate)" if week_closed else ""),
        ]
        if avg_alpha is not None:
            context_lines.append(f"Average alpha vs SPY on closed trades: {avg_alpha:+.1%}")
        for o in week_closed[:15]:
            context_lines.append(
                f"  {o['ticker']}: {o['action']} conviction={o['conviction']}, "
                f"outcome={o.get('outcome_pct')}, alpha={o.get('alpha_pct')}"
            )

        since = db.track_record_since()
        context_lines.append(
            f"\n=== CONVICTION CALIBRATION ({'trades entered since ' + since if since else 'all-time'}) ===")
        for c in calibration:
            context_lines.append(
                f"  Conviction {c['conviction']}/10: {c['total']} trades, "
                f"{c['win_rate']:.0%} win rate, avg alpha {c.get('avg_alpha_pct')}"
            )

        context_lines.append("\n=== BUCKET ATTRIBUTION (all-time) ===")
        for a in attribution:
            context_lines.append(
                f"  {a['thesis_bucket']}: {a['closed_trades']} trades, "
                f"${a['dollar_pnl']:+,.2f} P&L on ${a['dollar_deployed']:,.2f} deployed"
            )

        context_lines.append(f"\n=== EXECUTION ===\nSlippage: {slippage}")
        if ingestion_issues:
            context_lines.append(f"\n=== DATA HEALTH ISSUES ===\n" + "\n".join(ingestion_issues))

        context = "\n".join(context_lines)

        prompt = (
            "You are reviewing this trading system's performance for the past week. "
            "Write a concise, honest self-review (under 250 words) covering: "
            "1) What worked and what didn't this week, 2) whether conviction calibration "
            "looks accurate or overconfident, 3) whether any bucket is not paying for its risk, "
            "4) one concrete, specific suggestion for the human operator to consider adjusting "
            "(e.g. a knowledge file, a config threshold, or a data source). "
            "Be specific and numeric where the data supports it. Do not pad with generic advice.\n\n"
            f"{context}"
        )

        summary = None
        try:
            import requests
            from config import ANALYST_MODEL, OLLAMA_HOST
            resp = requests.post(
                f"{OLLAMA_HOST}/api/generate",
                json={"model": ANALYST_MODEL, "prompt": prompt, "stream": False,
                      "options": {"temperature": 0.3, "num_predict": 500, "num_ctx": 8192}},
                # Same 400s as analyst.py: 72B calls take ~180-195s, and 180
                # timed out the 2026-10-11 review.
                timeout=400,
            )
            resp.raise_for_status()
            summary = resp.json().get("response", "").strip()
        except Exception as e:
            log.warning(f"Weekly self-review LLM call failed, sending raw stats instead: {e}")

        if not summary:
            summary = context[:1500]

        alerts._send(f"🗓️ <b>Weekly Self-Review</b>\n\n{summary}{_weekly_readout_note()}")

        try:
            import vector_store
            vector_store.store(
                collection="self_review",
                doc_id=f"self_review_{datetime.now(timezone.utc).strftime('%Y%m%d')}",
                text=summary,
                metadata={"type": "weekly_self_review"},
            )
        except Exception as e:
            log.warning(f"Could not store weekly self-review in vector memory: {e}")

    except Exception as e:
        log.error(f"weekly_self_review failed: {e}")
        raise self.retry(exc=e, countdown=600)
