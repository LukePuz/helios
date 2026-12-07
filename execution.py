"""
Order execution — the one place that actually talks to the broker for a
BUY/SELL, shared by every trade-initiating path in the system:
  - agents/crew.py's auto-execute pipeline (analyst recommendation -> risk
    sizing -> straight to the broker, no human tap, per 2026-07-14 decision)
  - Telegram callback approvals (Approve button, when a human does review one)
  - !urgent chat commands (telegram_bot._execute_chat_order)
  - the dashboard's manual trade form

Before this module existed, each of those four had its own copy (or a near
copy) of stop-placement / phantom-fill / owned-quantity-clamp logic. The
dashboard's manual BUY in particular skipped stop placement entirely (the
position was invisible to the trailing-stop monitor) and its manual SELL
neither cancelled existing stops nor clamped to owned shares. One execution
path now backs all four call sites, so a fix here fixes it everywhere.
"""
import logging

from stop_lock import locked_by_ticker
import threading

log = logging.getLogger(__name__)


def _now_utc():
    """Timezone-aware now, for the orders.submitted_at record."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _capture_original_thesis_if_new(ticker: str, approval: dict) -> None:
    """Writes original_thesis once, at genuine first entry -- never
    overwritten by a later ADD to the same position (db.get_thesis
    returning something means it's already set). Fixes the gap found
    2026-09-13: a HOLD verdict's full analyst reasoning was previously
    lost after a scheduled review, only a 176-char activity_feed line
    survived; this is the entry-side half of that fix (the review-side
    half is agents/crew.py's review_held_position). Failures are logged,
    never raised -- losing a thesis snapshot must never block a real
    fill from completing."""
    try:
        import db
        from datetime import datetime, timezone
        if db.get_thesis(ticker):
            return
        analyst_json = approval.get("analyst_json") or {}
        thesis = {
            "as_of": datetime.now(timezone.utc).isoformat(),
            "setup_category": None,  # not yet classified live -- setup_gates.py runs in shadow mode
            "action": approval.get("action"),
            "conviction": approval.get("conviction"),
            "thesis_summary": analyst_json.get("thesis_summary"),
            "gate_criteria": None,
            "catalyst": analyst_json.get("catalyst"),
            "catalyst_status": "pending",
            "expected_return_pct": analyst_json.get("expected_return_pct"),
            "expected_downside_pct": analyst_json.get("expected_downside_pct"),
            "weeks_to_catalyst": analyst_json.get("weeks_to_catalyst"),
            "no_near_term_catalyst": db.compute_no_near_term_catalyst(
                analyst_json.get("catalyst"), analyst_json.get("weeks_to_catalyst")),
            **db.catalyst_horizon_any(analyst_json.get("catalyst")),
            "valuation_tier": None,
            "key_risks": analyst_json.get("key_risks", []),
            "reasoning": analyst_json.get("reasoning"),
        }
        db.set_original_thesis(ticker, thesis)
    except Exception as e:
        # WARNING, not debug -- same reasoning as agents/crew.py's
        # _capture_latest_thesis (2026-09-17): losing this snapshot is
        # real data loss for the drift-tracking system, not something
        # that should require a debug-level grep to discover after the fact.
        log.warning(f"[{ticker}] original thesis capture failed (non-fatal to the fill, but the snapshot is lost): {e}")


# ---------------------------------------------------------------------------
# Approval-driven execution (auto-execute pipeline + Telegram Approve button)
# ---------------------------------------------------------------------------

_POSITION_MISMATCH_ALERT = (
    "🚨 POSITION MISMATCH — {ticker}\n"
    "Sell filled; {expected} shares should remain but the broker shows none. "
    "No stop placed (it could open a short); the stop record is kept. Check TWS.")


def _unworked_remainder(ticker: str, remaining: float, local_working: float = 0.0,
                        floor: float | None = None) -> float:
    """Shares left after a part-filled sell that its still-working rest won't
    sell, so the stop placed now isn't over-sized once it fills (professor
    62i, as _reprotect_after_late_sell sizes it). An unreadable open-order
    read subtracts the rest this sell knows it left working (local_working:
    ordered minus filled): stopping all of them would leave the account short
    once both fill, the M129 case (professor M321). It also queues a RESTORE,
    which re-sizes from a fresh read. If the working rest is later cancelled
    (a DAY expiry), its shares are left unstopped until the stop coverage
    check sees them."""
    import tasks
    try:
        import ibkr
        selling = tasks._working_mkt_sell_qty(ibkr.get_open_orders(), ticker)
    except Exception as e:
        selling = max(float(local_working or 0.0), 0.0)
        log.warning(f"[{ticker}] open-order read failed after a part fill ({e}); "
                    f"stopping {max(remaining - selling, 0.0):g} of {remaining:g} "
                    f"({selling:g} still working by this sell), restore queued")
        try:
            tasks._queue_reprotect(ticker, {"intent": "RESTORE", "floor": floor}, None)
        except Exception as e2:
            log.error(f"[{ticker}] Could not queue the stop restore after the part fill: {e2}")
    return round(max(remaining - selling, 0.0), 4)


def _alert_no_stop_record(ticker: str, what: str, remaining: float, seed_px: float | None) -> None:
    """A sell left shares with no stop record: the stop was cancelled before
    the sell, so nothing protects them. Alert and open a manual action now
    (professor 62i); the highest stop read before the cancel (M228) is
    offered as the price. With that price known, a RESTORE is also queued
    carrying it as seed_stop (m606): the retry places it only against a
    fresh price above it, and no stop record is invented (the record's entry,
    bucket and conviction are unknown here)."""
    import tasks
    px = f" @ ${float(seed_px):.2f} (the stop that rested before the sell)" if seed_px else ""
    queued = False
    if seed_px:
        try:
            tasks._queue_reprotect(ticker, {"intent": "RESTORE", "seed_stop": float(seed_px)}, None)
            queued = True
        except Exception as e:
            log.error(f"[{ticker}] Could not queue the seeded stop restore: {e}")
    try:
        import alerts as alert_module
        alert_module._send(f"🚨 UNPROTECTED POSITION — {ticker}\n{what}: {remaining:g} shares left and "
                           f"no stop on record. Place one in TWS{px}."
                           + (" A stop at that price is queued and retried each reconcile cycle; "
                              "check it's in TWS." if queued else ""))
    except Exception:
        pass
    tasks.open_manual_action(ticker, f"place a stop{px} for {remaining:g} shares after {what.lower()}")


# After a sale's fill, how long the event loop runs before the position read,
# so the position message TWS pushes with the fill has landed.
POST_SELL_SETTLE_S = 0.75


def _pushed_shares_held(ticker: str, after_fill: bool = False) -> float | None:
    """Shares of ticker (signed: a short reads negative) from this process's
    push-updated ib.positions() subscription (ibkr.get_broker_stock_qty,
    settle=True), not the portfolio cache, which lags a fill by minutes: an
    ADD that filled just before an EXIT was missing from it, so the EXIT sold
    only the old shares and deleted the stop record for all of them (audit
    2026-11-22 08:56 #3). after_fill: run the event loop for
    POST_SELL_SETTLE_S first, so the sale's own position message lands. No
    reqPositions request: a slow one times out and drops the shared session,
    and the next reads after the reconnect can come back empty (audit
    2026-11-02 #6). None when the read fails. Never raises."""
    try:
        import ibkr
        if after_fill:
            ibkr.get_ib().sleep(POST_SELL_SETTLE_S)
        return round(float(ibkr.get_broker_stock_qty(ticker, settle=True)), 4)
    except Exception as e:
        log.warning(f"[{ticker}] pushed position read failed ({type(e).__name__}: {e})")
        return None


# When the first read after the fill still shows the pre-sale count (the
# sale's position message not in yet), one more settle before the read that
# decides: at most POST_SELL_SETTLE_S + POST_SELL_RESETTLE_S in all.
POST_SELL_RESETTLE_S = 1.0


def _left_text(left: float) -> str:
    """The log and alert wording for a non-flat read after a sale."""
    if left < 0:
        return f"the position read after the sale shows a SHORT of {-left:g} shares"
    return f"the position read after the sale shows {left:g} shares still held"


def _pushed_left_after_sale(ticker: str, pre: float | None) -> float | None:
    """The pushed position read after a sale's fill (_pushed_shares_held,
    after the settle wait). pre: the count before the sale (the pushed read,
    else the cache). A first read equal to it, and not flat, means the
    sale's position message may not have landed yet: wait
    POST_SELL_RESETTLE_S more and read once again, logging both reads, so
    a late message doesn't read as shares left. None when a read fails.
    Never raises."""
    first = _pushed_shares_held(ticker, after_fill=True)
    if first is None or pre is None or abs(first) <= 1e-6 or abs(first - float(pre)) > 1e-6:
        return first
    try:
        import ibkr
        ibkr.get_ib().sleep(POST_SELL_RESETTLE_S)
    except Exception:
        pass   # the read below fails the same way and returns None
    second = _pushed_shares_held(ticker)
    log.warning(f"[{ticker}] position read after the sale: {first:g} (the pre-sale count) after "
                f"{POST_SELL_SETTLE_S:g}s, then "
                f"{'unread' if second is None else f'{second:g}'} after {POST_SELL_RESETTLE_S:g}s more")
    return second


def _remaining_after_sell(ticker: str, owned: float, filled_qty: float) -> float | None:
    """Shares left after a sell, for re-placing the stop. Before this, any
    error reading the position counted as 0 shares left, which deleted the
    stop record while the broker stop was already cancelled: the remaining
    shares sat unprotected with no record (professor M22, 2026-10-28).
    Now the expected remainder (owned - filled) is the fallback, and a
    broker read can only lower it, so a lagging portfolio read can't size
    a stop above what is held. Returns None when the broker shows no
    position but shares were expected: a SELL stop for shares that aren't
    there could open a short, so the caller alerts instead of placing one."""
    import ibkr
    expected = max(round(owned - filled_qty, 4), 0.0)
    try:
        positions = ibkr.get_client().get_all_positions()
    except Exception as e:
        log.warning(f"[{ticker}] Position read after sell failed ({e}); "
                    f"using expected remainder {expected}")
        return expected
    held = next((p for p in positions if p.symbol == ticker), None)
    if held is None:
        if expected > 0:
            log.error(f"[{ticker}] Broker shows no position but {expected} shares "
                      f"expected after the sell; not placing a stop")
            return None
        return 0.0
    return min(round(abs(float(held.qty)), 4), expected)


def _finish_dead_sell_row(ticker: str, order_row_id: int, order_result: dict) -> None:
    """A SELL the broker reported dead with nothing filled: its row written
    before the fill wait becomes 'cancelled' (no late fill can come). If that
    write fails the row is adopted later as 'unconfirmed', and reconcile marks
    it cancelled from the broker's completed orders. Never raises: callers
    run it after the stop restore, and nothing here may skip what follows."""
    try:
        import db
        if db.finish_submitted_order(order_row_id, "cancelled", perm_id=order_result.get("perm_id")):
            return
    except Exception as e:
        log.error(f"[{ticker}] dead SELL's order row {order_row_id} update raised: {e}")
    log.error(f"[{ticker}] dead SELL's order row {order_row_id} not set cancelled; "
              f"reconcile adopts it")


def _early_order_row(connect_retry: bool = True, **row):
    """An on_submitted callback for ibkr.place_market_order, and the state it
    fills. The callback writes the orders row (status 'submitted',
    AWAITING_FILL_NOTE) as soon as the broker has the order, before the fill
    wait, so a worker killed during the wait leaves a row that reconcile
    adopts (db.adopt_orphaned_submitted_orders). state["id"] is the row id,
    or None when the write failed: the caller then writes the row after the
    wait as before. Never raises. connect_retry=False: one connect attempt,
    for an order whose stop is placed after the fill (the callback runs
    before the fill-wait clock starts, so its time delays that stop)."""
    import db
    state = {"id": None, "perm_id": None, "attempted": False}

    def on_submitted(order_id, perm_id):
        state["perm_id"] = perm_id
        state["attempted"] = True
        written = {}
        try:
            oid = db.log_order(**row, broker_order_id=order_id, perm_id=perm_id,
                               status="submitted", reconcile_note=db.AWAITING_FILL_NOTE,
                               connect_retry=connect_retry,
                               **({"written": written} if "held_before_qty" in row else {}))
            if written.get("held_before_qty") and (oid or -1) > 0:
                state["held_stored"] = True   # roadmap 04ah: the count went in with the row
        except Exception as e:
            log.error(f"[{row.get('ticker')}] order row before the fill wait not written: {e}")
            oid = -1
        if (oid or -1) > 0:
            state["id"] = oid
        else:
            log.error(f"[{row.get('ticker')}] order row before the fill wait not written; "
                      f"writing it after the wait instead")
    return on_submitted, state


def _held_before_mode_on() -> bool:
    """config LATE_FILL_HELD_BEFORE_MODE is "shadow" or "enforce" (roadmap 04ah)."""
    try:
        import config
        return getattr(config, "LATE_FILL_HELD_BEFORE_MODE", None) in ("shadow", "enforce")
    except Exception:
        return False


def _store_held_before(order_row_id, ticker: str, qty: float | None) -> bool:
    """Store a BUY's held count before its order on its orders row, for
    reconcile's late-fill booking (config LATE_FILL_HELD_BEFORE_MODE, roadmap
    04ah). Only in "shadow" or "enforce", for a known count and a written row.
    Record keeping: nothing at execution reads it. True when stored. Never
    raises."""
    try:
        import config
        if getattr(config, "LATE_FILL_HELD_BEFORE_MODE", None) not in ("shadow", "enforce"):
            return False
        if qty is None or not order_row_id or order_row_id <= 0:
            return False
        import db
        if db.set_order_held_before(order_row_id, qty):
            return True
        log.warning(f"[{ticker}] held count before the order not stored on order row "
                    f"{order_row_id}; a late fill of it is booked as before")
    except Exception as e:
        log.warning(f"[{ticker}] held count before the order not stored: {e}")
    return False


def _with_held_before(on_submitted, early: dict, ticker: str, qty: float | None):
    """on_submitted, then the held count stored on the row it wrote, so the
    count is on the row before the fill wait (a worker killed during the
    wait leaves a row reconcile books late). Never raises past on_submitted."""
    def wrapped(order_id, perm_id):
        on_submitted(order_id, perm_id)
        if not early.get("held_stored"):   # not already in with the row's INSERT
            early["held_stored"] = _store_held_before(early.get("id"), ticker, qty)
    return wrapped


def _recover_early_row(ticker: str, side: str, early: dict, order_result: dict) -> None:
    """The early write reported a failure: its INSERT may still have
    committed (an error after the commit). Look for that row before anything
    falls back to inserting a second one for the same broker order, and use
    it as the early row if found. If the lookup fails, the fallback insert
    goes ahead as before, with an alert that the order may have two rows.
    Never raises."""
    if early.get("id") or not early.get("attempted") or order_result.get("order_id") is None:
        return
    import db
    try:
        found = db.find_awaiting_order_row(ticker, side, order_result["order_id"])
    except Exception as e:
        log.error(f"[{ticker}] could not check for an order row written before the wait: {e}")
        try:
            import alerts as alert_module
            alert_module._send(
                f"⚠️ ORDER ROW CHECK FAILED — <b>{ticker}</b>\n"
                f"The order row for {side} order {order_result.get('order_id')} reported a failed "
                f"write before the fill wait, and the check for it failed too, so a new row is "
                f"written. If the first write did land, the order has two rows: check the orders "
                f"table for broker order {order_result.get('order_id')}.")
        except Exception as e2:
            log.error(f"[{ticker}] order-row-check alert failed: {e2}")
        return
    if found:
        log.warning(f"[{ticker}] the order row before the wait was written after all (id {found}); "
                    f"using it instead of a second row")
        early["id"] = found


def _mark_early_row_filled(ticker: str, early: dict, order_result: dict,
                           filled_qty: float, qty: float, stamp_out: dict | None = None) -> bool:
    """Record a fill seen within the wait on the row written before it:
    'partial' when part filled (reconcile books the rest, professor M53),
    else 'filled'; a fill without a price is recorded with none. Runs BEFORE
    the trade row is written: once the row is marked it can't be adopted
    from its fill wait and booked a second time. A failed write gets the
    fill_write_failed note in place of AWAITING_FILL_NOTE, and the reconcile
    adoption checks the trades table too. Also fills in the perm id TWS
    assigned during the wait.

    The mark applies only while the row is still 'submitted'. If it updates
    no row, reconcile has already adopted the order from its fill wait (this
    worker stalled past the adoption delay) and may have booked the fill:
    returns False, after a critical alert, and the caller must not write the
    trade row or touch stops. True otherwise, including when the write fails
    (the caller goes on as before). stamp_out: passed to the fill write (its
    fill_time_complete stamp is handed back, not written; see
    _flush_fill_stamp). Never raises."""
    import db
    order_row_id = early["id"]
    try:
        # One connect attempt: a stop may be placed after this (connect_retry).
        n = db.mark_submitted_order_fill(order_row_id, order_result.get("fill_price"), filled_qty,
                                         "partial" if filled_qty < float(qty) - 1e-6 else "filled",
                                         filled_at=order_result.get("fill_time"),
                                         filled_at_source=order_result.get("fill_time_source"),
                                         fill_time_complete=order_result.get("fill_time_complete"),
                                         connect_retry=False, **_stamp_kw(stamp_out))
    except Exception as e:
        log.error(f"[{ticker}] fill write for order row {order_row_id} raised: {e}")
        n = None
    if n == 0:
        log.critical(f"[{ticker}] order row {order_row_id} was already adopted by reconcile; "
                     f"this fill is left to reconcile (no trade row, no stop work here)")
        try:
            import alerts as alert_module
            alert_module._send(
                f"🚨 FILL LEFT TO RECONCILE — <b>{ticker}</b>\n"
                f"Order {order_result.get('order_id')} filled {filled_qty:g}, but its order row "
                f"was already taken over by reconcile (this worker stalled after the fill wait), "
                f"so reconcile books the fill and handles the stop. Nothing was recorded here. "
                f"Check the trade rows and the stop against TWS.")
        except Exception as e:
            log.error(f"[{ticker}] fill-left-to-reconcile alert failed: {e}")
        return False
    if n:
        early["trade_pending"] = True   # the mark set TRADE_PENDING_NOTE
    if n is None:
        # The write may have committed although it reported an error: then
        # the row is trade_pending and the trade row must go through the
        # claim, or reconcile could book it again.
        try:
            if db.order_reconcile_note(order_row_id) == db.TRADE_PENDING_NOTE:
                log.warning(f"[{ticker}] fill write for order row {order_row_id} reported an "
                            f"error but landed")
                early["trade_pending"] = True
                n = 1
        except Exception as e:
            log.error(f"[{ticker}] could not re-read order row {order_row_id}: {e}")
    if n is None:
        log.warning(f"[{ticker}] fill write failed for order row {order_row_id}")
        try:
            db.set_order_reconcile_note(order_row_id, "fill_write_failed")
        except Exception as e:
            log.error(f"[{ticker}] fill_write_failed note for order row {order_row_id} raised: {e}")
    perm = order_result.get("perm_id")
    if perm and not early.get("perm_id"):
        try:
            db.set_order_perm_id(order_row_id, perm)
        except Exception as e:
            log.warning(f"perm id backfill failed for order row {order_row_id}: {e}")
    return True


def _stamp_kw(stamp_out: dict | None) -> dict:
    """{"stamp_out": stamp_out} for a fill write whose stamp is deferred, else
    {} (the call is then exactly as before the switch)."""
    return {"stamp_out": stamp_out} if stamp_out is not None else {}


def _stamp_after_stop(side: str, action: str, bracket_used: bool) -> bool:
    """config.FILL_STAMP_AFTER_STOP for an execute_approved fill that a stop
    placement may follow: a market BUY (OPEN or ADD; a bracket's stop is
    placed with its entry) or a TRIM (its re-stop when shares remain; a TRIM
    of the whole position has none, and its stamp is then written at the end
    of the SELL branch all the same)."""
    import config
    return bool(getattr(config, "FILL_STAMP_AFTER_STOP", False)) and (
        (side == "BUY" and not bracket_used) or action == "TRIM")


def _flush_fill_stamp(ticker: str, pending: dict | None) -> None:
    """Writes the orders.fill_time_complete stamp a fill write handed back
    (stamp_out), once: after the BUY's stop work and its alerts, at the end of
    the SELL branch, or from execute_approved's finally on any path that left
    before them. The same value and row as the fill write's own stamp, unless
    a reconcile write changed the row's filled_qty in between (then none, as
    its reset would have left; db.write_deferred_fill_stamp). Never raises."""
    if not pending:
        return
    item = dict(pending)
    pending.clear()
    try:
        import db
        db.write_deferred_fill_stamp(item["order_id"], item["complete"], item.get("filled_qty"),
                                     reset=bool(item.get("reset")))
    except Exception as e:
        log.warning(f"[{ticker}] fill_time_complete stamp for order row "
                    f"{item.get('order_id')} failed: {e}")


# The _outcome reason prefix for a fill whose recording was left to reconcile:
# the order filled, so callers record the approval APPROVED, not FAILED.
_LEFT_TO_RECONCILE = "skipped: fill left to reconcile"


def approval_outcome(success: bool) -> tuple[str, str | None]:
    """(status, reason) for an approval after execute_approved: APPROVED on
    success, and also when the fill was left to reconcile (it filled; only its
    recording moved), else FAILED with the outcome reason."""
    if success:
        return "APPROVED", None
    reason = last_outcome_reason()
    if reason and reason.startswith(_LEFT_TO_RECONCILE):
        return "APPROVED", reason
    return "FAILED", reason


def _write_trade_row(ticker: str, early: dict, order_result: dict, filled_qty: float,
                     connect_retry: bool = True, **trade) -> bool:
    """Write the execution path's trade row. For a row marked trade_pending,
    the note is cleared and the trade row inserted in one transaction
    (db.claim_and_log_trade), so it and reconcile's recovery can't both book
    it. Returns False when reconcile has already claimed the row (this worker
    stalled past the recovery delay): the caller then writes nothing more and
    does no stop work, and a critical alert goes out. True otherwise. If the
    transaction fails, nothing is written or spilled, the note stays and
    reconcile books the trade after its delay; the caller still does the stop
    work now (reconcile's later stop work sizes to what resting stops leave,
    and the outcome row is written once per approval). Never raises.
    connect_retry=False: one connect attempt, for a trade row written while
    the fill's shares wait for their stop (a failure is spilled, or left
    trade_pending for reconcile, as after the retries)."""
    import db
    if not early.get("trade_pending"):
        # The row written before the fill wait, when there is one; without
        # it the orders row is written after the trade row and this is NULL.
        db.log_trade(**trade, order_row_id=early.get("id") or None, connect_retry=connect_retry)
        return True
    try:
        r = db.claim_and_log_trade(early["id"], None, **trade, order_row_id=early["id"],
                                   connect_retry=connect_retry)
    except Exception as e:
        log.error(f"[{ticker}] trade row transaction for order row {early['id']} raised: {e}")
        r = None
    if r is True:
        return True
    if r is None:
        log.error(f"[{ticker}] trade row for order row {early['id']} not written (rolled back); "
                  f"it stays trade_pending and reconcile books it")
        early["trade_row_failed"] = True   # _stop_work_done marks the row when the rest is done
        return True
    log.critical(f"[{ticker}] order row {early['id']} was already recovered by reconcile; "
                 f"no trade row or stop work here")
    try:
        import alerts as alert_module
        alert_module._send(
            f"🚨 FILL LEFT TO RECONCILE — <b>{ticker}</b>\n"
            f"Order {order_result.get('order_id')} filled {filled_qty:g}; this worker stalled "
            f"before recording the trade and reconcile has already done it (with the stop "
            f"work). Nothing was recorded here. Check the trade rows and the stop against TWS.")
    except Exception as e:
        log.error(f"[{ticker}] fill-left-to-reconcile alert failed: {e}")
    return False


def _stop_work_done(ticker: str, early: dict) -> None:
    """The trade-row transaction failed but the stop and outcome work after it
    is done: mark the row trade_pending_stop_done (only while it is still
    trade_pending), so reconcile books only the trade row and doesn't redo
    the stop record, stop or outcome. If this write fails the row stays
    trade_pending, and reconcile's recovery keeps a stop record written after
    the order. Never raises."""
    if not early.get("trade_row_failed"):
        return
    import db
    try:
        n = db.claim_trade_pending(early["id"], db.TRADE_PENDING_STOP_DONE_NOTE)
    except Exception as e:
        log.error(f"[{ticker}] stop-done note for order row {early['id']} raised: {e}")
        n = None
    if n != 1:
        log.error(f"[{ticker}] order row {early['id']} not marked stop-done (result {n}); "
                  f"reconcile keeps the stop record written for it")


def _log_unconfirmed_order(order_row_id: int | None = None, held_before: float | None = None,
                           **row) -> bool:
    """Write the 'unconfirmed' orders row that reconcile_unconfirmed_orders
    uses to find a late fill. With order_row_id (the row written before the
    fill wait) that row is set 'unconfirmed' instead and nothing is
    inserted; if that update fails the row keeps AWAITING_FILL_NOTE and
    reconcile adopts it as 'unconfirmed' (a second row would be booked
    twice). db.log_order returns -1 on failure without
    raising, and that used to be ignored: a late fill then left a live
    position with no stop and no trade row, invisible to reconcile (audit
    2026-11-02 #7). On a failed write the row goes into the untracked-order
    store (Redis and system_state), which reconcile re-writes from every
    cycle (that is the retry), and one ORDER UNTRACKED alert goes out.
    Ownership: db.log_order spills every failed write itself, so this only
    spills when log_order raised instead of returning -1. This alert is the
    one alert for the event: db's generic hourly "DB WRITE FAILED" for
    log_order is held off for this call. Returns True if the row was written.

    held_before: a BUY's held count before its order not yet on its row
    (roadmap 04ah, _store_held_before), stored on the row this writes or
    updates. A row that goes to the untracked-order store is re-written
    later without it, and its late fill is booked as before."""
    import time
    import db
    import tasks
    import alerts as alert_module
    ticker = row.get("ticker")
    if order_row_id:
        try:
            if db.finish_submitted_order(order_row_id, "unconfirmed", perm_id=row.get("perm_id")):
                if held_before is not None:
                    _store_held_before(order_row_id, ticker, held_before)
                return True
        except Exception as e:
            log.error(f"[{ticker}] order row {order_row_id} unconfirmed update raised: {e}")
        log.error(f"[{ticker}] order row {order_row_id} not set unconfirmed; it stays 'submitted' "
                  f"({db.AWAITING_FILL_NOTE}) and reconcile adopts it")
        return False
    throttle = getattr(db, "_LAST_WRITE_ALERT", None)
    prev = throttle.get("log_order") if isinstance(throttle, dict) else None
    if isinstance(throttle, dict):
        throttle["log_order"] = time.time()   # this call's alert is ORDER UNTRACKED below
    try:
        new_id = db.log_order(**row) or -1
        if new_id > 0:
            if held_before is not None:
                _store_held_before(new_id, ticker, held_before)
            if isinstance(throttle, dict):
                if prev is None:
                    throttle.pop("log_order", None)
                else:
                    throttle["log_order"] = prev
            return True
        log.error(f"[{ticker}] unconfirmed order row not written (log_order returned -1; spilled by db)")
    except Exception as e:
        log.error(f"[{ticker}] unconfirmed order row not written: {e}")
        try:
            db._spill("log_order", row, str(e))
        except Exception as e2:
            log.error(f"[{ticker}] unconfirmed order spill failed: {e2}")
    try:
        saved = tasks._save_untracked_order(row)
    except Exception as e:
        log.error(f"[{ticker}] could not save the untracked order for reconcile: {e}")
        saved = False
    try:
        alert_module._send(
            f"🚨 ORDER UNTRACKED — {ticker}\n"
            f"{row.get('side')} {row.get('qty')} (order id {row.get('broker_order_id')}, "
            f"perm id {row.get('perm_id')}) has no fill confirmed and its order row could not "
            f"be written. "
            + ("Reconcile retries the row every cycle; " if saved else
               "It could NOT be queued for reconcile either; ")
            + "check TWS for a late fill and protect any shares by hand."
        )
    except Exception:
        pass
    try:
        tasks.open_manual_action(ticker, f"check order {row.get('broker_order_id')} for a late "
                                         f"fill (order row not written)")
    except Exception as e:
        log.error(f"[{ticker}] could not open the manual action for the untracked order: {e}")
    return False


def _schedule_held_sell_retry(approval: dict, trigger: str) -> None:
    """One retry ~5 min after a TRIM/EXIT held on unreadable stops (m127);
    never from the retry itself."""
    if trigger == "held_sell_retry" or approval.get("id") is None:
        return
    try:
        from tasks import retry_held_sell, HELD_SELL_RETRY_DELAY_S
        retry_held_sell.apply_async(args=[approval["id"]], countdown=HELD_SELL_RETRY_DELAY_S, queue="ops")
    except Exception as e:
        log.error(f"[{approval.get('ticker')}] could not schedule the held-sell retry: {e}")


def _stops_still_resting(ticker: str, prices_out: list | None = None,
                         rows_out: list | None = None) -> float | None:
    """Total quantity of SELL stops still working at the broker for ticker,
    or None if it can't be read. A sell must not go out on top of a resting
    stop: after an EXIT that stop would short the account (limitations audit
    22:53, A2253-1). A failed read is tried once more (a timed-out read drops
    the session, so the second one reconnects).

    prices_out (optional list): filled with the stop prices of a successful
    read, so a sell path's pre-cancel check also gives _floor_before_cancel
    its floor without a second broker read. rows_out (optional list): filled
    with the rows themselves (tasks._resting_sell_stops), for a re-place's
    floor and above-market guard."""
    import tasks
    for attempt in (1, 2):
        try:
            stops = tasks._resting_sell_stops(ticker)
            total = sum(float(o["qty"]) for o in stops)
        except Exception as e:
            log.warning(f"[{ticker}] could not re-read resting stops (try {attempt}/2): {e}")
            continue
        if prices_out is not None:
            prices_out[:] = [o.get("stop_price") for o in stops]
        if rows_out is not None:
            rows_out[:] = stops
        return total
    return None


# A stop being cancelled. tasks._NOT_WORKING counts it as working (the
# cancel can still be rejected), which is right for "is it safe to sell /
# place on top?", but not for a restore: cancel_stop_orders_for returns with
# a cancel still pending after its poll, and counting that stop as cover
# would leave the position bare once the cancel lands.
_CANCELLING_STATUSES = frozenset({"PendingCancel", "ApiPendingCancel"})


def _restore_cover(ticker: str, cancelling_out: list | None = None) -> float | None:
    """Shares a restore can count as already covered: working SELL stops
    other than ones being cancelled, or None if the read fails (tried
    twice). A stop still being cancelled gets one second look after ~5 s
    (same as reconcile and _fix_overstop, tasks.py): a slow cancel usually
    lands by then. If one is still cancelling and the broker then rejects
    the cancel, the restore leaves the position over-stopped; the caller
    queues a coverage re-check for that (_queue_coverage_recheck).
    Unprotected is worse than over-stopped, so a pending cancel never skips
    the restore.

    cancelling_out (optional list): filled with the shares still being
    cancelled after the second look ([0.0] when none)."""
    import tasks
    looked_again = False
    for attempt in (1, 2):
        try:
            stops = tasks._resting_sell_stops(ticker)
            if not looked_again and any(o.get("status") in _CANCELLING_STATUSES for o in stops):
                looked_again = True
                import time
                time.sleep(5)   # a slow cancel; one more look before sizing the restore
                stops = tasks._resting_sell_stops(ticker)
            cancelling = sum(float(o["qty"]) for o in stops
                             if o.get("status") in _CANCELLING_STATUSES)
            covered = sum(float(o["qty"]) for o in stops
                          if o.get("status") not in _CANCELLING_STATUSES)
        except Exception as e:
            log.warning(f"[{ticker}] could not read resting stops for the restore "
                        f"(try {attempt}/2): {e}")
            continue
        if cancelling:
            log.warning(f"[{ticker}] {cancelling:g} shares of stops are still being cancelled; "
                        f"not counted as cover for the restore")
        if cancelling_out is not None:
            cancelling_out[:] = [cancelling]
        return covered
    return None


def _queue_coverage_recheck(ticker: str, cancelling: list) -> None:
    """A restore went on while another stop was still being cancelled
    (_restore_cover's cancelling_out). If the broker rejects that cancel the
    stop goes back to working and both rest; a fast drop could fill both and
    open a short. Queue tasks.recheck_stop_coverage (_fix_overstop) for ~60 s
    out so that is trimmed then, not at the next reconcile (up to 15 min).
    Never raises: reconcile still catches it if the queue is down."""
    if not cancelling or not cancelling[0]:
        return
    try:
        import tasks
        if tasks._queue_stop_coverage_recheck(ticker):
            log.warning(f"[{ticker}] restore placed while {cancelling[0]:g} shares of stops were "
                        f"still being cancelled; stop coverage re-check queued in 60 s")
    except Exception as e:
        log.error(f"[{ticker}] could not queue the stop coverage re-check ({e}); "
                  f"reconcile checks the coverage")


def _alert_stop_unknown(ticker: str, qty: float, stop_price: float) -> None:
    """A stop placement got no reply: it may or may not be resting. Say so
    instead of retrying (professor C24); reconcile_stop_orders confirms over
    two cycles and fixes the coverage either way."""
    import alerts as alert_module
    log.error(f"[{ticker}] Stop placement result unknown ({qty:g} @ ${stop_price:.2f}); "
              f"not retrying, reconcile will fix coverage")
    try:
        alert_module._send(
            f"⚠️ STOP STATUS UNKNOWN — {ticker}\n"
            f"A stop for {qty:g} shares @ ${stop_price:.2f} got no reply from the broker. "
            f"Not retried (it may be resting); the stop check fixes coverage within ~30 min. "
            f"Check TWS if this repeats."
        )
    except Exception:
        pass


def _alert_stop_refused(ticker: str, qty: float, err: Exception) -> None:
    """The broker layer refused the stop: it shows fewer shares long than the
    stop is for, so it would open or add to a short (professor run 11). When
    its positions re-read failed, the count is the cached one (m120), and the
    alert says so instead of blaming position lag."""
    import alerts as alert_module
    log.error(f"[{ticker}] Stop for {qty:g} refused: {err}")
    why = ("The positions re-read failed, so that count is the cached one, not a fresh "
           "broker read" if "positions read failed" in str(err)
           else "Usually the broker's position hasn't caught up with the fill yet")
    try:
        alert_module._send(
            f"⚠️ STOP REFUSED — {ticker}\n{err}. {why}; the stop is queued and retried each "
            f"reconcile cycle. If this repeats, check the position and stops in TWS."
        )
    except Exception:
        pass


def _queue_stop_for_retry(ticker: str, qty: float, stop_price: float, alert: bool = True,
                          own_stop: float | None = None) -> None:
    """A stop request never reached the orders worker (busy or stuck):
    nothing was sent. Hand it to the reconcile re-protect queue, which
    places the recorded stop for the held shares every cycle until done,
    instead of blocking this worker on retries (audit 04:53, A0453-3).
    own_stop (a BUY's fill-anchored stop for its new shares) rides on the
    entry as the above-market guard's fallback."""
    import alerts as alert_module
    import tasks
    log.error(f"[{ticker}] Stop request not picked up by the orders worker; queued for the "
              f"reconcile retry ({qty:g} @ ${stop_price:.2f})")
    try:
        tasks._queue_reprotect(ticker, {"intent": "BUY", **({"own_stop": own_stop}
                                                             if own_stop is not None else {})}, None)
    except Exception as e:
        log.error(f"[{ticker}] Could not queue the stop retry: {e}")
    if not alert:
        return  # the caller already sent its own alert (professor M81)
    try:
        alert_module._send(
            f"⚠️ STOP DELAYED — {ticker}\n"
            f"The orders worker didn't pick up the stop for {qty:g} shares @ ${stop_price:.2f} "
            f"(nothing was sent). It is queued and retried every reconcile cycle; check the "
            f"orders worker if this repeats."
        )
    except Exception:
        pass


def _write_stop_record(ticker: str, **fields) -> bool:
    """db.upsert_position_stop for the paths that write the record and then
    place the stop. A DB failure here (pool exhausted, DB down) used to raise
    before the stop was placed and leave the fill unprotected. Now it never
    raises: False means the record is missing, the caller places the stop
    anyway and then calls _alert_stop_record_missing. The placement is never
    delayed by a retry here."""
    import db
    try:
        # One connect attempt: the stop is placed after this (connect_retry).
        ok = db.upsert_position_stop(ticker=ticker, connect_retry=False, **fields)
    except Exception as e:
        log.error(f"[{ticker}] stop record write failed ({type(e).__name__}: {e}); "
                  f"placing the stop anyway")
        return False
    if ok is False:   # upsert_position_stop logged and swallowed the error
        log.error(f"[{ticker}] stop record write failed; placing the stop anyway")
        return False
    return True


def _set_stop_order_id(ticker: str, order_id) -> None:
    """db.set_stop_broker_order_id right after a stop was placed. It runs
    inside the placement retry loops, where a DB error raised here read as a
    failed placement and put a second stop on. Never raises."""
    import db
    try:
        db.set_stop_broker_order_id(ticker, order_id)
    except Exception as e:
        log.error(f"[{ticker}] stop {order_id} is placed but its order id could not be "
                  f"recorded: {type(e).__name__}: {e}")


def _record_placed_stop(ticker: str, what: str, order_id, writes) -> bool:
    """The DB writes that follow a stop the broker has ACCEPTED. Once the
    stop is placed nothing may place another for the ticker, so a write
    failure (pool exhausted: db._get_conn raises outside the writers' own
    try) must not reach a caller's fallback or restore path, which would
    stack a second full-size stop (professor M227).

    writes: [(label, zero-arg callable)], each tried on its own. Never
    raises. A failure is logged and alerted once, and the record is left as
    it is for the next stop check / reconcile to work from. True when all
    writes went through."""
    failed = []
    for label, fn in writes:
        try:
            fn()
        except Exception as e:
            failed.append(f"{label}: {type(e).__name__}: {e}")
    if not failed:
        return True
    detail = "; ".join(failed)
    log.error(f"[{ticker}] {what}: stop {order_id} is placed at the broker but the record "
              f"write failed ({detail}); nothing else placed, record left for reconcile")
    try:
        import alerts as alert_module
        alert_module._send(
            f"⚠️ STOP RECORD NOT UPDATED — {ticker}\n"
            f"{what}: the new stop (order {order_id}) is resting at the broker, but its DB "
            f"record could not be updated ({detail}). No other stop was placed. The record "
            f"may still show the old stop until the next stop check or reconcile; check TWS "
            f"if this repeats."
        )
    except Exception:
        pass
    return False


def _restore_sized_stop(ticker: str, held: float, stop_price: float, what: str,
                        market_price: float | None = None) -> tuple[str, dict | None]:
    """Put a stop back after a failed replacement, for the shares no working
    SELL stop covers. The failed call may still have placed its stop (an
    error after ib.placeOrder that isn't OrdersCallUnknown, a lost worker),
    so a full-size restore without this read could stack two (professor
    M227 follow-up). Same rule as _restore_stop_after_failed_sell.

    Returns ("placed", result), ("covered", None) when nothing is uncovered,
    ("unread", None) when coverage could not be read: then nothing is
    placed, the restore is queued for the reconcile retry and an alert sent,
    or ("sign_flip", None) when the cache reads long and a fresh read short:
    no SELL stop is placed (it would add to a short), the sign-flip alert is
    sent (throttled with reconcile's) and the restore is queued, its retry
    checking the sign again. A placement error raises to the caller."""
    import alerts as alert_module
    import tasks
    # Size to what is held now: the caller's quantity was read before its
    # cancel and failed placement, and a fill since then changes it. A failed
    # or flat read keeps the caller's (the portfolio cache can lag a fill,
    # and the broker layer refuses a stop larger than the position).
    try:
        import ibkr
        pos = next((p for p in ibkr.get_client().get_all_positions() if p.symbol == ticker), None)
        if pos is not None and float(pos.qty) > 0:
            fresh = round(float(pos.qty), 4)
            try:   # the cache can lag a sale: never above a fresh read that shows the ticker
                direct = float(ibkr.get_fresh_stock_positions().get(ticker, 0.0))
                if direct > 0:
                    fresh = round(min(fresh, direct), 4)
                elif direct < 0:
                    # Same rule as reconcile's _smaller_read: reads that
                    # disagree on the sign get no SELL stop. The stop was
                    # already cancelled, so alert and queue the restore (the
                    # queued retry re-checks the sign before placing).
                    log.error(f"[{ticker}] {what}: position reads disagree on sign (cache "
                              f"{fresh:g}, fresh {direct:g}); no stop restored")
                    tasks._sign_flip_alert(ticker, fresh, direct)
                    try:
                        tasks._queue_reprotect(ticker, {"intent": "RESTORE"}, None)
                    except Exception as e:
                        log.error(f"[{ticker}] Could not queue the stop restore: {e}")
                    return "sign_flip", None
                else:
                    # Left at the cache: under-cover is worse than a stop the
                    # broker layer refuses for being over the position.
                    log.warning(f"[{ticker}] {what}: the fresh position read shows no {ticker} "
                                f"(cache {fresh:g}); restore sized from the cache")
            except Exception as e:
                log.warning(f"[{ticker}] {what}: fresh position read failed ({e}); using the cache")
            if abs(fresh - float(held)) > 1e-6:
                log.warning(f"[{ticker}] {what}: {fresh:g} shares held now (was {float(held):g}); "
                            f"restore sized to {fresh:g}")
            held = fresh
    except Exception as e:
        log.warning(f"[{ticker}] {what}: position re-read failed ({e}); restore sized to "
                    f"{float(held):g}")
    cancelling = []
    covered = _restore_cover(ticker, cancelling)
    if covered is None:
        log.error(f"[{ticker}] {what}: stop restore skipped, resting stops could not be read")
        queued = False
        try:
            tasks._queue_reprotect(ticker, {"intent": "RESTORE"}, None)
            queued = True
        except Exception as e:
            log.error(f"[{ticker}] Could not queue the stop restore: {e}")
        try:
            alert_module._send(
                f"⚠️ CHECK STOPS — {ticker}\n"
                f"{what} failed and the resting stops could not be read, so no stop was "
                f"restored" + (" yet; it is queued and retried every reconcile cycle" if queued
                               else "") + f". Check TWS; restore level ${float(stop_price):.2f}."
            )
        except Exception:
            pass
        return "unread", None
    qty = round(float(held) - covered, 4)
    if qty <= 0:
        log.warning(f"[{ticker}] {what}: {covered:g} shares already covered by working stops; "
                    f"no restore placed")
        return "covered", None
    result = tasks.manage_stop_place(ticker, qty, float(stop_price), market_price=market_price)
    log.info(f"[{ticker}] {what}: stop restored @ ${float(stop_price):.2f} for {qty:g} uncovered shares")
    _queue_coverage_recheck(ticker, cancelling)
    return "placed", result


def _raise_record_writes(ticker: str, placed_px: float, record_px: float, stop_rec: dict) -> list:
    """The record write for a stop placed above its record (raised to a
    resting TRAIL's trigger): [] when it isn't higher."""
    import db
    if float(placed_px) <= float(record_px) + 1e-9:
        return []
    return [("record stop", lambda: db.update_trailing_stop(
        ticker, float(placed_px), (stop_rec or {}).get("trailing_high"), native_trail=False,
        strict=True))]   # strict: _record_placed_stop reports a failed write


def _floor_before_cancel(ticker: str, prices: list, what: str) -> float | None:
    """Highest working SELL stop from the read the sell path made just before
    its cancel (_stops_still_resting's prices_out), so the stop put back
    afterwards (restore or re-place) is never below a native TRAIL's trigger
    (professor M228). No extra broker read. None when there is no stop, no
    prices were read, or a price was unreadable (logged and alerted,
    throttled): the caller then uses the record, as before."""
    if not prices:
        return None
    if any(p is None for p in prices):
        log.warning(f"[{ticker}] {what}: a resting stop has no readable price; the stop put "
                    f"back after the sell uses the record, without the no-loosen floor")
        try:
            import tasks
            if tasks._reconcile_alert_due(f"stop_no_loosen_floor_price_{ticker}"):
                import alerts as alert_module
                alert_module._send(
                    f"⚠️ STOP FLOOR UNREAD — <b>{ticker}</b>\n{what}: a resting stop has no "
                    f"readable price, so a stop put back after the sell may sit below a resting "
                    f"TRAIL it replaced. Check the stop in TWS.")
        except Exception as e:
            log.warning(f"[{ticker}] no-loosen alert failed: {e}")
        return None
    return max(float(p) for p in prices)


_MANUAL_ACTION_CLEARS = ("This reminder clears once resting stops cover the position, not "
                         "when the record is back, so the record has to be fixed by hand.")


def _stop_outcome_text(outcome: str) -> tuple[str, str]:
    """(what happened to the stop, what to do) for the record alerts.
    outcome: "placed", "unknown" (no reply, may be resting), or
    "queued"/"failed" (not placed)."""
    if outcome == "placed":
        return "was placed at the broker", ""
    if outcome == "unknown":
        return ("got no reply from the broker (it may or may not be resting)",
                " If it isn't resting in TWS, place it in TWS now.")
    return ("was NOT placed",
            " It was handed to the retry queue, but the queue can't place a stop "
            "without the record: place it in TWS now.")


def _alert_stop_record_missing(ticker: str, qty: float, stop_price: float, outcome: str,
                               stale_stop: float | None = None) -> None:
    """One alert, and a manual action, when the stop went to the broker (or
    was tried) without its position_stops row.

    The stop check leaves a stop alone while its position is held (it
    cancels only stops with no position), but nothing trails it, and neither
    the reprotect queue nor the stop check places a stop without a record.
    The record comes back through the startup adoption (main._adopt_position,
    record-only), which skips a ticker that still has a record: after an ADD
    (stale_stop = the old record's stop) the old record stays as it is.

    The manual action clears once resting stops cover the position or it is
    flat (tasks._review_manual_actions); there is no "record exists" check."""
    import alerts as alert_module
    import tasks
    how, todo = _stop_outcome_text(outcome)
    if stale_stop is not None:
        repair = (f" A stale record remains at the old stop ${stale_stop:.2f} (the position "
                  f"before this add), and the next Helios start will NOT fix it: adoption "
                  f"skips a ticker that has a record. Fix the record by hand.")
    else:
        repair = " The next Helios start adopts the record from the resting stop."
    log.error(f"[{ticker}] stop @ ${stop_price:.2f} for {qty:g} shares {how}, but its DB "
              f"record is missing")
    try:
        alert_module._send(
            f"⚠️ STOP RECORD MISSING — {ticker}\n"
            f"The protective stop for {qty:g} shares @ ${stop_price:.2f} {how}, but its DB "
            f"record (position_stops) could not be written.{todo} The stop check won't cancel "
            f"a stop while the position is held, but nothing trails or re-places it until the "
            f"record is back.{repair} {_MANUAL_ACTION_CLEARS}"
        )
    except Exception:
        pass
    try:
        tasks.open_manual_action(ticker, f"the stop record @ ${stop_price:.2f} is missing; "
                                         f"check the stop in TWS and restore the record by hand",
                                 clear_on_flat=True)
    except Exception as e:
        log.error(f"[{ticker}] could not open the manual action: {e}")


def _alert_prior_stop_unread(ticker: str, qty: float, stop_price: float, outcome: str,
                             prior, reason: str | None = None,
                             old_stop_filled: bool = False, exit_possible: bool = False) -> None:
    """A BUY that may have added to a position whose prior stop record could
    not be read. The record write was skipped (an overwrite would hand the
    trail and ladder code the new shares' level for the whole position), the
    old stop was left resting, and only the new shares got a stop.

    prior is a fresh read made after placement: the kept record (dict) or
    "unknown" (that read failed too; then the alert covers both "kept" and
    "missing"). With no record the caller writes one instead of calling
    this. Opens a manual action.

    old_stop_filled: the old stop FILLED while an ADD was cancelling it
    (_whole_position_stop): the alert says the old shares may be sold, not
    that their stop was left in place.

    exit_possible: an ADD whose reads showed no more than the fill with
    nothing held before the order and whose open orders couldn't be read
    (_whole_position_stop): the old shares may have been sold already, so the
    kept record is not called right for them."""
    import alerts as alert_module
    import tasks
    how, todo = _stop_outcome_text(outcome)
    cause = reason or "the prior stop record could not be read"
    kept = "" if old_stop_filled else "the old stop was left in place and "
    lines = [f"When this BUY filled, {cause}, so {kept}only the {qty:g} new shares got their "
             f"own stop @ ${stop_price:.2f}, which {how}.{todo}"]
    # Trail, ladder, breakeven and profit-target moves floor at the highest
    # resting stop; reconcile's coverage fix (_fix_overstop) places at the
    # record's level with no floor, so it is the one that can lower the new
    # shares' stop (third review of 04af).
    lower = (" If reconcile later resizes this position's stops, it places them at the record's "
             "level, which could LOWER the new shares' stop")
    if isinstance(prior, dict):
        old = prior.get("stop_price")
        old_txt = f"${float(old):.2f}" if old is not None else "its old level"
        line = f"The existing record was KEPT, not overwritten: it still holds the old stop {old_txt}."
        if old is None or float(stop_price) > float(old):
            line += lower + f" below ${stop_price:.2f}."
        lines.append(line)
    else:
        lines.append(f"Whether a record exists is unknown (the read failed again). If one "
                     f"exists, it was KEPT, not overwritten; if the new stop is above its old "
                     f"stop, a later resize by reconcile from it could LOWER the new shares' stop "
                     f"below ${stop_price:.2f}. If none exists, STOP RECORD MISSING: nothing "
                     f"trails or re-places these stops.")
    if old_stop_filled:
        lines.append(f"The old shares may already be sold by that stop: check the position "
                     f"and any other old stop in TWS, and fix the record by hand if the position "
                     f"changed. {_MANUAL_ACTION_CLEARS}")
    elif isinstance(prior, dict) and exit_possible:
        lines.append(f"If the old shares are still held, the record is right for them: check in "
                     f"TWS that both stops rest (old shares and new shares). If they were sold, "
                     f"the record still carries the old position's entry, trail state and stop "
                     f"order: fix it by hand. {_MANUAL_ACTION_CLEARS}")
    elif isinstance(prior, dict):
        lines.append(f"The record is right for the old shares. Check in TWS that both stops rest "
                     f"(old shares and new shares). {_MANUAL_ACTION_CLEARS}")
    else:
        lines.append(f"Check every stop on this position in TWS and fix the record by hand. "
                     f"{_MANUAL_ACTION_CLEARS}")
    log.error(f"[{ticker}] possible add with an unknown prior position ({cause}); record write "
              f"skipped, {qty:g} new shares stopped @ ${stop_price:.2f} ({outcome})")
    try:
        head = "🚨 CHECK POSITION" if old_stop_filled else "⚠️ CHECK STOPS"
        alert_module._send(f"{head} — {ticker}\n" + " ".join(lines))
    except Exception:
        pass
    try:
        what = ("check the position in TWS (the old stop filled during the cancel)"
                if old_stop_filled
                else "check in TWS that both stops rest" if isinstance(prior, dict)
                else "check the stops and fix the stop record by hand")
        tasks.open_manual_action(ticker, f"{what} after an add where {cause}",
                                 clear_on_flat=True)
    except Exception as e:
        log.error(f"[{ticker}] could not open the manual action: {e}")


# Order states after which nothing can fill (ib_async OrderStatus).
_DEAD_ORDER_STATUSES = ("Cancelled", "ApiCancelled", "Inactive")

# How each execute_approved trigger reads in trades.reason (professor M134).
_TRIGGER_LABELS = {
    "auto": "auto-executed",
    "telegram": "approved via Telegram",
    "auto_retry": "executed on a deferred retry",
    "held_sell_retry": "executed on a held-sell retry",
}


def _restore_stop_after_failed_sell(ticker: str, floor: float | None = None) -> None:
    """A TRIM/EXIT cancels the broker stop before its market SELL. If the
    order then fails to go in, put the stop back for what's held (limitations
    audit 2026-10-27, finding 8). Before this the position was left with no
    broker stop until someone noticed.

    floor: the highest working SELL stop read before the cancel
    (_floor_before_cancel). The stop goes back at the higher of it and the
    record, so a native TRAIL's trigger isn't given back (professor M228)."""
    import alerts as alert_module
    import db
    import ibkr
    import tasks
    stop_rec = db.get_position_stop(ticker)
    if not stop_rec or not stop_rec.get("stop_price"):
        return
    try:
        pos = ibkr.get_client().get_open_position(ticker)
        held = round(abs(float(pos.qty)), 4)
        # Only the part not already covered by a stop that never got
        # cancelled, or the two together would oversell (A2253-1). A stop
        # still PendingCancel doesn't count (_restore_cover).
        cancelling = []
        covered = _restore_cover(ticker, cancelling)
        if covered is None:
            # Unknown coverage: a full stop on top of one that is still
            # working would oversell, so place nothing and say so (A0053-2).
            # Queued: the reprotect retry waits while coverage is unreadable
            # and sizes to what other stops leave once it can read (m116), so
            # the stop comes back in ~5 min rather than at reconcile section 3
            # (professor M131).
            log.error(f"[{ticker}] Stop restore skipped: resting stops could not be read")
            queued = False
            try:
                tasks._queue_reprotect(ticker, {"intent": "RESTORE"}, None)
                queued = True
            except Exception as e2:
                log.error(f"[{ticker}] Could not queue the stop restore: {e2}")
            try:
                alert_module._send(
                    f"⚠️ CHECK STOPS — {ticker}\n"
                    f"A sell did not go through and the resting stops could not be read, "
                    f"so no stop was restored"
                    + (" yet; it is queued and retried every reconcile cycle" if queued else "")
                    + f". Check TWS; recorded stop ${float(stop_rec['stop_price']):.2f}."
                )
            except Exception:
                pass
            return
        qty = round(held - covered, 4)
        if qty <= 0:
            return
        import risk_manager
        record_px = float(stop_rec["stop_price"])
        # The position read's last price: a floor at/above it would fill at once.
        px = risk_manager._floored_level(ticker, record_px, floor, getattr(pos, "current_price", None),
                                         "Stop restore after a failed sell")
        result = tasks.manage_stop_place(ticker, qty, px)
        _queue_coverage_recheck(ticker, cancelling)
        # Placed: a record write failure must not read as a failed restore (M227).
        _record_placed_stop(ticker, "Stop restore after a failed sell", result.get("order_id"),
                            [("order id", lambda: db.set_stop_broker_order_id(ticker, result["order_id"], strict=True))]
                            + _raise_record_writes(ticker, px, record_px, stop_rec))
        log.info(f"[{ticker}] Sell failed; stop restored @ ${px:.2f} for {qty} shares")
    except Exception as e:
        log.error(f"[{ticker}] Sell failed and the stop could not be restored: {e}")
        # Hand it to the reconcile retry queue, which re-reads coverage under
        # the lock and places the recorded stop: a lapsed lock (LockLost) or a
        # busy worker shouldn't leave recovery to a manual step (A0653-5).
        queued = False
        try:
            tasks._queue_reprotect(ticker, {"intent": "RESTORE"}, None)
            queued = True
        except Exception as e2:
            log.error(f"[{ticker}] Could not queue the stop restore: {e2}")
        try:
            alert_module._send(
                f"🚨 UNPROTECTED POSITION — {ticker}\n"
                f"A sell failed after its stop was cancelled, and the stop could not be "
                f"restored. "
                + ("It is queued and retried every reconcile cycle; " if queued else "")
                + f"place stop @ ${float(stop_rec['stop_price']):.2f} manually if it isn't back "
                f"within ~15 min."
            )
        except Exception:
            pass
        tasks.open_manual_action(ticker, f"restore the stop @ ${float(stop_rec['stop_price']):.2f}")


# entry_record_basis values (stale_record_at_entry rows). Record only: the
# record is never reset here; would_reset says whether a fresh record would
# be started if that were ever enforced.
_BASIS_FRESH = "fresh_after_confirmed_exit"
_BASIS_LAGGED = "inherited_lagged_read"
_BASIS_UNKNOWN = "inherited_unknown"
# The broker reads behind prior_order_status: a short bound, this process's
# session only (no reconnect). They run after the new shares' stop is placed.
_STALE_EVIDENCE_TIMEOUT_S = 5.0
# prior_order_status values that show the old stop's shares were sold or its
# order ended with them: no longer open, filled, or cancelled.
_EXIT_STATUSES = frozenset({"not_open", "Filled", "Cancelled", "ApiCancelled"})


def _entry_record_basis(filled_qty: float, held_before: float | None,
                        post_fill_qty: float | None, over_leftover: bool = False,
                        prior_order_status: str | None = None,
                        prior_sell_fill_seen: bool | None = None,
                        old_stop_state: str | None = None) -> str:
    """Which case a BUY filled over an existing stop record is (pure; no I/O):
    _BASIS_LAGGED when the old position looks still held (the old stop is
    still working at the broker, or a count above 0 was read before the order
    and it isn't a reclassified OPEN over a leftover record), _BASIS_FRESH
    when its exit looks confirmed (nothing held before the order, or an OPEN
    over a leftover record; the post-fill count is exactly the fill; and the
    old stop is no longer open at the broker, or listed filled or cancelled,
    or a SELL execution for an order the bot didn't log was seen today), else
    _BASIS_UNKNOWN: a read is missing or failed, the old stop is listed with
    no status, or a count held before the order meets exit evidence. An
    Inactive (rejected) stop is no evidence either way.

    old_stop_state: what the stop-path check before the new stop saw for
    ANY working SELL stop of the ticker (execution._old_stop_state: working /
    absent / unread; None when it didn't run). The record's own order id can
    be stale or missing, so "working" there is lagged whatever that id's
    status, and "unread" never gives _BASIS_FRESH."""
    if old_stop_state == "working" or _stop_status_working(prior_order_status):
        return _BASIS_LAGGED
    exit_seen = prior_order_status in _EXIT_STATUSES or prior_sell_fill_seen is True
    if held_before is not None and held_before > 1e-6 and not over_leftover:
        # A count held before the order says the old position was there; exit
        # evidence against it leaves the case unknown, not lagged.
        return _BASIS_UNKNOWN if exit_seen else _BASIS_LAGGED
    nothing_before = (held_before is not None and held_before <= 1e-6) or over_leftover
    exact = post_fill_qty is not None and abs(float(post_fill_qty) - float(filled_qty)) <= 1e-6
    if nothing_before and exact and exit_seen and old_stop_state != "unread":
        return _BASIS_FRESH
    return _BASIS_UNKNOWN


def _stop_status_working(status: str | None) -> bool:
    """A prior_order_status that names a working stop: a broker status other
    than a dead one (tasks._NOT_WORKING), "not_open", "read_error" or
    "unknown" (listed with no status)."""
    import tasks
    return (status is not None and status not in ("not_open", "read_error", "unknown")
            and status not in tasks._NOT_WORKING)


def _stale_entry_evidence(ticker: str, prior_order) -> dict:
    """prior_order_status and prior_sell_fill_seen for a stale_record_at_entry
    row. prior_order_status (only when the record has a broker order id): its
    status in the broker's open orders, "not_open" when it isn't among them
    (filled or cancelled), "read_error" when the read failed.
    prior_sell_fill_seen (only when that status isn't a working stop): True
    or False for a SELL execution of ticker today for an order the bot
    didn't log as its own (db.recorded_sell_order_ids: every SELL order row
    of the last 24 h, as reconcile's exit lookup, so a same-day TRIM is no
    exit; a logged EXIT whose fill was never booked is left out too, which
    errs toward unknown, never toward would_reset), None when it couldn't be
    read or the session is down. Today only: an older exit isn't visible. One bounded
    read each on this process's session as it is: no connect, no heartbeat,
    and a timeout doesn't drop the session for the executions read. Never
    raises."""
    import db
    import ibkr
    out: dict = {}
    if prior_order is not None:
        try:
            orders = ibkr.get_open_orders(timeout=_STALE_EVIDENCE_TIMEOUT_S, reconnect=False)
            match = next((o for o in orders if o.get("ticker") == ticker
                          and str(o.get("order_id")) == str(prior_order)), None)
            out["prior_order_status"] = ((str(match.get("status") or "") or "unknown")
                                         if match is not None else "not_open")
        except Exception as e:
            log.info(f"[{ticker}] stale-record evidence: open orders unreadable: {e}")
            out["prior_order_status"] = "read_error"
    if not _stop_status_working(out.get("prior_order_status")):
        try:
            ib = getattr(ibkr, "_ib", None)
            if ib is None or not ib.isConnected():
                raise ConnectionError("IBKR not connected")
            recorded = db.recorded_sell_order_ids(ticker)
            if recorded is None:
                raise RuntimeError("recorded sells unreadable")
            order_ids, perm_ids = recorded
            execs = ibkr._bounded_req(ib, "reqExecutions", ib.reqExecutions, drop_session=False,
                                      timeout=_STALE_EVIDENCE_TIMEOUT_S)
            out["prior_sell_fill_seen"] = any(
                e.contract.symbol == ticker and e.execution.side == "SLD"
                and (getattr(e.execution, "permId", 0) or None) not in perm_ids
                and e.execution.orderId not in order_ids
                for e in execs or [])
        except Exception as e:
            log.info(f"[{ticker}] stale-record evidence: executions unreadable: {e}")
            out["prior_sell_fill_seen"] = None
    return out


def _prior_stop_order_id(ticker: str) -> tuple:
    """(broker_order_id, "ok") of the ticker's stop record, (None, "error")
    when the read failed. The old stop's order id goes in each
    stale_record_at_entry row so it can be checked later: an old order filled
    or cancelled means a real exit, one still working means a lagged position
    read (professor m586). get_position_stop doesn't select the order id;
    this read is rare. Strict, so a null id from a failed read is told apart
    from a record with no order id (professor run 58); its own guard, so a
    pool error leaves the id null instead of losing the row (SEF 133c).
    Never raises."""
    try:
        import db
        return (next((r.get("broker_order_id") for r in db.get_all_position_stops(strict=True)
                      if r.get("ticker") == ticker), None), "ok")
    except Exception:
        return None, "error"


_STALE_ENTRY_TEXT = {
    _BASIS_FRESH: "BUY filled over a stop record whose position looks closed, its exit not booked",
    _BASIS_LAGGED: "BUY filled while a stop record exists and the position reads may lag the fill "
                   "(no exit confirmed)",
    _BASIS_UNKNOWN: "BUY filled while a stop record exists; whether its position closed is unknown",
}


def _record_stale_entry(ticker: str, prior: dict, filled_qty: float, broker_qty: float | None,
                        path: str = "execution", decision_basis: str | None = None,
                        held_before: float | None = None, post_fill_qty: float | None = None,
                        over_leftover: bool = False, read_broker: bool = False,
                        prior_order_ref: tuple | None = None,
                        old_stop_state: str | None = None) -> None:
    """Activity row (stage stale_record_at_entry) for a BUY filled while a stop
    record exists that the BUY's own reads don't place under a held
    position. path
    names the caller: "execution" (broker_qty from the position read),
    "reconcile" or "reconcile_manual" (a late fill; broker_qty None, the
    approval's action or a position read decided), "bracket" or "manual".
    decision_basis says what called the position fresh: "post_fill_read",
    "approval_action", "position_read" or "pre_order_read".

    entry_record_basis (always) says which case it is (_entry_record_basis):
    a confirmed exit, a possibly lagging read, or unknown; would_reset
    (always) is True only for a confirmed exit. Record only: the record keeps
    its opened_at and entry thesis either way. held_before: the count read
    before the order (None: not read or unreadable); post_fill_qty: the
    freshest post-fill count (default broker_qty); over_leftover: a
    reclassified OPEN over a leftover record (_whole_position_stop).
    read_broker: also read prior_order_status / prior_sell_fill_seen
    (_stale_entry_evidence); only callers whose new stop is already placed
    pass it (execute_approved after its stop work, the bracket path), so the
    reads never delay a stop (on a raise before the place, execute_approved
    still writes its row, with the reads, from its finally). Without it those
    two keys are absent.
    prior_order_ref: (broker order id, "ok"/"error") read before the record
    was rewritten (_prior_stop_order_id); a row written after the caller's
    record write must pass it, or the new stop's id would be read.
    old_stop_state: the stop path's own read of the ticker's working SELL
    stops, when one ran (status["old_stop_state"] from _whole_position_stop);
    stamped on the row (null when none ran) and used by _entry_record_basis.
    Never raises."""
    try:
        import db
        versions = {}
        try:
            from agents.analyst import shadow_versions
            versions = shadow_versions()
        except Exception:
            pass
        opened = prior.get("opened_at")
        prior_order, order_read = (prior_order_ref if prior_order_ref is not None
                                   else _prior_stop_order_id(ticker))
        evidence = _stale_entry_evidence(ticker, prior_order) if read_broker else {}
        basis = _entry_record_basis(filled_qty, held_before,
                                    broker_qty if post_fill_qty is None else post_fill_qty,
                                    over_leftover, evidence.get("prior_order_status"),
                                    evidence.get("prior_sell_fill_seen"), old_stop_state)
        log.warning(f"[{ticker}] BUY filled while a stop record exists (opened {opened}; {basis}): "
                    f"the new position keeps that record's opened_at and entry thesis")
        db.log_activity_direct(
            "stale_record_at_entry", ticker,
            f"{_STALE_ENTRY_TEXT[basis]} (opened {opened})",
            "neutral",
            {"prior_opened_at": opened.isoformat() if hasattr(opened, "isoformat") else opened,
             "prior_stop_method": prior.get("stop_method"),
             "prior_bucket": prior.get("thesis_bucket"),
             "prior_entry_price": prior.get("entry_price"), "prior_broker_order_id": prior_order,
             "prior_order_read": order_read, "decision_basis": decision_basis,
             "filled_qty": filled_qty, "broker_qty": broker_qty, "path": path, "env": db.TRADING_ENV,
             "code_sha": versions.get("code_sha"), "env_sha": versions.get("env_sha"),
             "entry_record_basis": basis, "would_reset": basis == _BASIS_FRESH,
             "held_before": held_before, "old_stop_state": old_stop_state, **evidence})
    except Exception as e:
        log.warning(f"[{ticker}] stale-record entry row not written: {e}")


def _note_stale_record(ticker: str, filled_qty: float, action: str | None, path: str,
                       decision_basis: str | None = None, held_before: float | None = None,
                       read_broker: bool = False, defer_out: dict | None = None) -> None:
    """The stale_record_at_entry check for the BUY paths that write the stop
    record without _whole_position_stop: bracket and manual (professor m586).
    Call before the record is written over. Fresh vs added is decided as on
    the late-fill path (tasks._held_before_fill: the action when it is ADD
    or OPEN, else a position read). held_before / read_broker: passed to
    _record_stale_entry. defer_out (a dict): instead of writing the row, put
    its arguments there, with the old order id read now (prior_order_ref),
    for the caller to write after its record write (the bracket path, so
    its broker reads never hold up the record). Record only; never raises."""
    try:
        import db
        import tasks
        try:
            prior = db.get_position_stop(ticker, strict=True)
        except Exception as e:
            log.warning(f"[{ticker}] stale-record check skipped, stop record unreadable: {e}")
            return
        if not prior:
            return
        seen: dict = {}
        if tasks._held_before_fill(ticker, filled_qty, action, seen=seen):
            return
        basis = decision_basis or ("approval_action" if action in ("ADD", "OPEN") else "position_read")
        kw = {"path": path, "decision_basis": basis, "held_before": held_before,
              "read_broker": read_broker}
        if defer_out is not None:
            defer_out.update(prior=prior, filled_qty=filled_qty, broker_qty=seen.get("broker_qty"),
                             prior_order_ref=_prior_stop_order_id(ticker), **kw)
            return
        _record_stale_entry(ticker, prior, filled_qty, seen.get("broker_qty"), **kw)
    except Exception as e:
        log.warning(f"[{ticker}] stale-record check failed: {e}")


def _held_before_order(ticker: str) -> float | None:
    """The long quantity the portfolio cache shows just before a BUY's order
    goes out (nothing of this order is in flight yet), for
    _whole_position_stop: an ADD's check that the post-fill reads include the
    new shares; a count above 0 also has an OPEN's stop handled as an ADD's
    (the ticker was already held). 0.0 when the cache
    has no position; None when it can't be read: the checks are then skipped."""
    try:
        import ibkr
        return max(0.0, float(ibkr.get_client().get_open_position(ticker).qty))
    except Exception as e:
        if str(e).startswith("No open position"):
            return 0.0
        log.info(f"[{ticker}] held count before the BUY order unreadable: {e}")
        return None


def _old_stop_state(ticker: str) -> str:
    """For _whole_position_stop's stale-record branch on an ADD with nothing
    held before the order: "working" when any SELL stop for ticker is still
    working at the broker (all clients' open orders; a cancelling stop counts:
    it may still fill), "absent" when a successful read shows none, "unread"
    when the read failed. One bounded read on this process's session, no
    reconnect (the reprotect path's bound). Never raises."""
    import tasks
    try:
        stops = tasks._resting_sell_stops(ticker, timeout=tasks._REPROTECT_FRESH_TIMEOUT_S,
                                          reconnect=False)
    except Exception as e:
        log.warning(f"[{ticker}] ADD check: open orders unreadable ({type(e).__name__}: {e})")
        return "unread"
    return "working" if stops else "absent"


def _record_add_stale(ticker: str, prior: dict, new_stop: float, filled_qty: float,
                      cache_qty: float | None, fresh_qty: float | None,
                      held_before: float | None, reclassified_open: bool,
                      record: str, old_stop_state: str | None = None) -> None:
    """Activity row (stage add_stale_record) when an ADD takes
    _whole_position_stop's stale-record branch (not an OPEN over a leftover
    record): the position reads show no more than the fill, so the old stop
    is not cancelled and the new shares get their own stop at new_stop.
    record says what happens to the stop record: "kept_unconfirmed" (the
    record and the old stop are kept and the caller alerts) or
    "rewritten_at_new_stop" (the caller rewrites the record at that level).
    old_stop_state (_old_stop_state; an ADD by the approval with no count
    above 0 held before the order, else None) decided which: "working" or
    "unread" keeps the record, "absent" (no SELL stop working: usually the
    old position exited, but an old position resting with no stop reads the
    same) rewrites it. Before that check every such ADD rewrote it (the 11-10 NVDA case,
    whose lagging read left the old shares' stop resting outside the
    record). Levels are given
    as percent from the old record's stop. No broker read; queued write, so
    the stop placement never waits on it. Record only; never raises."""
    try:
        import db
        opened = prior.get("opened_at")
        old = float(prior["stop_price"])
        pct = round((float(new_stop) / old - 1) * 100, 3) if old > 0 else None
        db.log_activity_queued(
            "add_stale_record", ticker,
            f"ADD on the stale-record branch: reads show {cache_qty} after a {filled_qty:g}-share "
            + (f"fill; the record and the old stop are kept, the new shares get their own stop "
               f"({pct}% vs the old record)" if record == "kept_unconfirmed" else
               f"fill; no SELL stop is working, so the record is rewritten at the new shares' "
               f"stop ({pct}% vs the old record)" if old_stop_state == "absent" else
               f"fill; the record is rewritten at the new shares' stop ({pct}% vs the old record), "
               f"the old stop is not cancelled"),
            "neutral",
            {"record": record, "old_stop_state": old_stop_state,
             "new_stop_vs_prior_stop_pct": pct,
             "filled_qty": filled_qty, "cache_qty": cache_qty, "fresh_qty": fresh_qty,
             "held_before": held_before, "reclassified_open": reclassified_open,
             "prior_opened_at": opened.isoformat() if hasattr(opened, "isoformat") else opened,
             "prior_stop_method": prior.get("stop_method")})
    except Exception as e:
        log.warning(f"[{ticker}] add_stale_record row not written: {type(e).__name__}: {e}")


def _add_stop_qty(ticker: str, read_qty: float, filled_qty: float, cache_qty: float | None,
                  fresh_qty: float | None, held_before: float | None,
                  alerts_out: list | None = None) -> float:
    """The share count for an ADD's whole-position stop (config
    ADD_STOP_QTY_FROM_BROKER): this process's ib.positions() count
    (ibkr.cached_stock_qty: no request, no reconnect). read_qty, from the portfolio cache and the
    fresh reqPositions read that chose the whole-position path, sized it
    before. Since 7ba0857 the deduplicated fresh read and this count should
    agree, so this is a safety net against a duplicated fresh read (11-13
    NVDA: cache 1, fresh 4 from a duplicated row, broker 2; the stop for 4
    was refused and the position had no stop for about 2 min), not an
    independent third source, and not the orders worker's own count.

    An unreadable, zero, short (negative) or non-finite count keeps read_qty
    and alerts. A usable count is used; it alerts, and the row is marked
    negative, whenever it is below read_qty, not above the fill, or below
    the shares held before the order plus the fill: never a silent
    undersize. One activity row (stage add_stop_qty) per call. alerts_out:
    when a list, the alert texts are appended to it instead of sent (it runs
    before the ADD's cancel, while the new shares have no stop; the caller
    sends them after its place). Never raises."""
    import config
    if not getattr(config, "ADD_STOP_QTY_FROM_BROKER", False):
        return read_qty
    import math
    import alerts as alert_module
    import db

    def send(text: str) -> None:
        if alerts_out is not None:
            alerts_out.append(text)
        else:
            alert_module._send(text)
    broker, read = None, "ok"
    try:
        import ibkr
        # No request and no get_ib() (its heartbeat or a reconnect would sit
        # in the window where the new shares have no stop); one event-loop
        # run applies position messages already received. Not connected
        # raises and keeps read_qty with the alert below.
        broker = float(ibkr.cached_stock_qty(ticker))
    except Exception as e:
        read = f"error: {type(e).__name__}"
    expected = (held_before + filled_qty) if held_before is not None and held_before > 1e-6 else None
    if broker is not None and not math.isfinite(broker):
        read = "not_finite"
    elif broker is not None and broker < -1e-6:
        read = "short"
    elif broker is not None and broker <= 1e-6:
        read = "zero"
    if read != "ok":
        used, source = read_qty, "position_reads"
    else:
        used, source = round(broker, 4), "broker"
    short_of = []
    if source == "broker":
        if used + 1e-6 < read_qty:
            short_of.append(f"below the position reads ({read_qty:g})")
        if used <= filled_qty + 1e-6:
            short_of.append(f"not above this fill ({filled_qty:g})")
        if expected is not None and used + 1e-6 < expected:
            short_of.append(f"below the {expected:g} expected after the fill")
    rec = {"source": source, "broker_read": read, "broker_qty": broker, "cache_qty": cache_qty,
           "fresh_qty": fresh_qty, "read_qty": read_qty, "used_qty": used,
           "filled_qty": filled_qty, "held_before": held_before, "expected_qty": expected,
           "undersize_flags": short_of}
    try:
        db.log_activity_queued("add_stop_qty", ticker,
                               f"ADD whole-position stop sized from the {source.replace('_', ' ')}"
                               f" ({used:g}; cache {cache_qty}, fresh {fresh_qty}, broker {broker})",
                               "neutral" if source == "broker" and not short_of else "negative", rec)
    except Exception as e:
        log.warning(f"[{ticker}] add_stop_qty row not written: {e}")
    try:
        if source != "broker":
            log.warning(f"[{ticker}] ADD: position count unusable ({read}); stop sized from the "
                        f"position reads ({read_qty:g})")
            send(f"⚠️ ADD STOP SIZE UNCONFIRMED — <b>{ticker}</b>\nThe position "
                 f"count could not be used ({read}), so the whole-position stop is "
                 f"sized from the position reads ({read_qty:g} shares). Check the "
                 f"stop covers the position in TWS.")
        elif short_of:
            log.warning(f"[{ticker}] ADD: position count {used:g} is " + "; ".join(short_of)
                        + "; stop sized to it")
            send(f"⚠️ ADD STOP MAY NOT COVER — <b>{ticker}</b>\nThe position count "
                 f"is {used:g} shares, " + "; ".join(short_of) + f". The stop is "
                 f"for {used:g}. Reconcile covers the rest if it shows up; check "
                 f"TWS.")
        elif abs(used - read_qty) > 1e-6:
            log.warning(f"[{ticker}] ADD: position reads gave {read_qty:g} (cache {cache_qty}, "
                        f"fresh {fresh_qty}); the position count is {used:g}: stop sized to it")
    except Exception as e:
        log.warning(f"[{ticker}] add_stop_qty alert failed: {e}")
    return used


# Cancel status of a stop that did not cancel but is not resting either:
# nothing is left to over-stop the position (cancel-order-confirm returns it
# as unconfirmed). NotFound is not here: a stop that left openTrades between
# the listing and its cancel may have filled. Inactive counts as not resting
# to match tasks._NOT_WORKING, though TWS can reactivate one.
_STUCK_NOT_RESTING = ("Inactive",)


def _stuck_pairs(stuck) -> list[tuple]:
    """manage_cancel_stop_orders_for's stuck_out as (orderId, status) pairs:
    ibkr gives tuples, the orders worker lists, and a worker from before the
    statuses (or a test fake) bare orderIds, whose status is None."""
    out = []
    for item in stuck or ():
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((item[0], item[1] if isinstance(item[1], str) else None))
        else:
            out.append((item, None))
    return out


def _wants_coverage_recheck(prior_info: dict) -> bool:
    """execute_approved: _whole_position_stop asked for the stop coverage
    re-check after the place (an unconfirmed cancel, or an old stop that
    filled during it)."""
    return bool(prior_info.get("cancel_unconfirmed") or prior_info.get("recheck_after_place"))


def _whole_position_stop(ticker: str, new_stop: float, filled_qty: float,
                         status: dict | None = None, market_price: float | None = None,
                         action: str | None = None, held_before: float | None = None,
                         price_is_fill: bool = True):
    """Stop handling when a BUY adds to a position that already has a stop.

    Before 2026-10-27 an ADD overwrote entry_price with the add's fill price
    and placed a broker stop for only the added shares, leaving the first
    tranche on an older stop the DB no longer knew about. Now: one stop for
    the whole position, at the higher of the old and new stop (never
    loosened), with the broker's average cost as the entry price.

    Returns (stop_price, (avg_cost, total_qty)) for an add, or
    (new_stop, None) for a fresh position or when the broker lookup fails
    (then the old behaviour applies: a stop for the filled shares only).

    status (optional dict) is filled in for the caller's alerts:
    "prior_stop" = the existing record's stop price on an add, and
    "prior_unreadable" = True whenever the record read failed (pool exhausted,
    DB down, or a query error: the read is strict). Then only the filled
    shares are stopped, at new_stop, and the old stop is not cancelled: the
    earlier shares keep their resting stop, and no whole-position level is
    guessed without the old one. The caller writes the record only once a
    read after placement shows none exists. status["alerts_out"], when the
    caller puts a list there: the stop-size, floor-read and above-market
    guard alert texts go into it instead of being sent, and the caller sends
    them after its place (they run before the cancel, while the new shares
    have no stop). status["cancel_unconfirmed"]: set when the old stop's
    cancel raised or left a stop that didn't cancel and may still rest (any
    status but Inactive); the whole-position stop still goes on, and the
    caller queues the stop coverage re-check after its place (the CHECK
    STOPS text is in alerts_out). NotFound counts as unconfirmed: a stop
    gone from openTrades between the listing and its cancel may have filled,
    and the CHECK STOPS plus the re-check (which trims an over-stop) cost
    less than a short. status["old_stop_filled"]: an old stop
    FILLED during the cancel; then, as on prior_unreadable (also set), only
    the filled shares get a stop at new_stop and the record is kept, the
    held texts about the whole-position stop are dropped, and
    status["recheck_after_place"] asks the caller for the coverage re-check.
    An old stop whose cancel the broker confirmed after part of it filled
    takes the same route (ibkr records it "Filled"): the new lot is stopped,
    and the re-check covers the old shares that are left.

    An ADD (by the approval) whose post-fill reads show no more than the
    fill, with no count above 0 held before the order, reads the ticker's
    working SELL stops (_old_stop_state). One still working, or a failed
    read, takes the kept-record route (prior_unreadable, no re-check; on a
    failed read status["exit_possible"]: the old shares may have been
    sold). None working takes the fresh-entry route, as before. Either way
    status["old_stop_state"] says what the read saw (record only).
    """
    import db
    import ibkr
    import tasks
    held_alerts = status.get("alerts_out") if isinstance(status, dict) else None
    if not isinstance(held_alerts, list):
        held_alerts = None
    reclassified_open = False
    if action == "OPEN" and held_before is not None and held_before > 1e-6:
        # An OPEN on a ticker the broker already held before the order (the
        # analyst saw it unheld: a stale view or a lagging cache) is an add:
        # stopping it from the cache alone left the same unstopped windows an
        # ADD had (roadmap 04af). Only a held count read before the order
        # decides, never a post-fill read: a still-filling OPEN can show more
        # shares than its fill (review 15:2x #4).
        log.warning(f"[{ticker}] OPEN filled on a ticker that held {held_before:g} before the "
                    f"order; handling its stop as an ADD")
        action, reclassified_open = "ADD", True
    try:
        prior = db.get_position_stop(ticker, strict=True)   # a query error is "unknown", not "none"
    except Exception as e:
        log.warning(f"[{ticker}] prior stop record unreadable ({type(e).__name__}: {e}); "
                    f"stopping only the {filled_qty:g} filled shares and leaving any old stop")
        # Always "unknown", never read from the positions: the portfolio
        # cache lags a fill (tasks.py, QBTS note) and can show a real add as
        # flat or as exactly this fill.
        if status is not None:
            status["prior_unreadable"] = True
        return new_stop, None
    if not prior or not prior.get("stop_price"):
        return new_stop, None
    try:
        pos = ibkr.get_client().get_open_position(ticker)
        total_qty = round(abs(float(pos.qty)), 4)
        avg_cost = float(pos.avg_entry_price)
    except Exception as e:
        if not (action == "ADD" and str(e).startswith("No open position")):
            log.warning(f"[{ticker}] ADD: position lookup failed, stopping only the added shares: {e}")
            # A real lookup error: the old stop is kept, so the record is too
            # (the caller skips its write): the new shares' level over it
            # would reset the trail. An OPEN with no position still rewrites
            # a leftover record.
            if status is not None and not str(e).startswith("No open position"):
                status["prior_unreadable"] = True
                status["unknown_reason"] = "the broker position lookup failed"
            return new_stop, None
        # An ADD the cache doesn't show at all (it can read empty after a
        # reconnect): the fresh read below decides.
        total_qty, avg_cost = 0.0, None
    cache_qty, fresh_qty = total_qty, None
    if action == "ADD":
        # The portfolio cache lags a fill: on 2026-11-10 an NVDA ADD read the
        # pre-fill quantity here, so the add got its own looser stop and the
        # record was rewritten for the new share only. For an ADD (the
        # analyst saw the ticker held; an unheld ADD is routed as OPEN), a
        # fresh reqPositions() read decides. It runs on every ADD, not only
        # when the cache shows no more than the fill: with 5 held and the
        # cache still at 5 after an ADD of 2, the stop was sized for 5 and the
        # 2 new shares went unstopped (review of roadmap 04ae, 2026-11-13).
        # Which count wins (review of 04af, 2026-11-13): the old stop is
        # cancelled only when the whole position is known. A fresh read at
        # or above the cache is taken (the cache is the source that lags a
        # fill). A fresh read below the cache is ambiguous: a stale-high
        # cache (a stop fill or manual sale it hasn't caught up with), or a
        # fresh read that ended before the post-fill row arrived. Either way
        # one of the two counts leaves shares bare after the cancel, so the
        # old stop and record are kept and only the filled shares get a stop
        # (prior_unreadable; the caller alerts). Reconcile counts both stops
        # as coverage; they merge at the next trail, ladder, breakeven or
        # profit-target move, which cancels all and places one stop: trail
        # and ladder skip a level below the highest resting stop, breakeven
        # and profit-target floor at it. A failed fresh read does the same,
        # whatever the cache shows: a lagging cache above the fill (5 held,
        # ADD 2, cache 5) would size the stop for 5 (third review of 04af).
        # Known gap (roadmap 04af): both reads stale at the pre-fill count
        # (F == C > fill) still look whole; closing it needs the held count
        # read before the order, as the manual BUY path does (held_before).
        def _ambiguous(reason):
            if status is not None:
                status["prior_unreadable"] = True
                status["unknown_reason"] = reason
            return new_stop, None
        try:
            fresh_qty, fresh_cost = ibkr.get_fresh_stock_position(ticker)
            fresh_qty = round(float(fresh_qty), 4)
        except Exception as e:
            log.warning(f"[{ticker}] ADD check: fresh position read failed ({e}); "
                        f"stopping only the {filled_qty:g} filled shares and keeping the old record")
            return _ambiguous("a fresh position read (to tell an ADD from a fresh entry) failed")
        if fresh_qty < total_qty and total_qty > filled_qty:
            log.warning(f"[{ticker}] ADD check: a fresh read shows {fresh_qty:g}, the cache "
                        f"{total_qty:g}, after a {filled_qty:g}-share fill; keeping the old stop "
                        f"and stopping only the filled shares")
            return _ambiguous(f"the broker's position reads disagree ({fresh_qty:g} fresh, "
                              f"{total_qty:g} cached) right after the fill")
        if fresh_qty > total_qty and fresh_qty > filled_qty:
            log.warning(f"[{ticker}] position cache showed {total_qty:g} after a {filled_qty:g}-share "
                        f"ADD fill, a fresh read shows {fresh_qty:g}: one stop for the whole position")
            total_qty = fresh_qty
            if fresh_cost:
                avg_cost = float(fresh_cost)
            elif avg_cost is None:
                return _ambiguous("the position's average cost could not be read")
    # A reclassified OPEN whose reads agree on exactly the fill, with a
    # different count held before the order: the earlier shares are gone (a
    # stop fill the pre-order cache hadn't dropped yet), so this is a fresh
    # entry over a leftover record, not an add with lagging reads. A lagging
    # read shows the pre-fill count, which equals the fill only when
    # held_before == filled_qty; that case stays unknown (review of the
    # OPEN-on-held change, 2026-11-14).
    # Reads below the fill haven't caught up with it: that stays unknown too.
    open_over_leftover = (reclassified_open and abs(total_qty - filled_qty) <= 1e-6
                          and abs(held_before - filled_qty) > 1e-6)
    if (action == "ADD" and not open_over_leftover and held_before is not None
            and held_before > 1e-6 and total_qty + 1e-6 < held_before + filled_qty):
        # Both reads can still show the pre-fill count (a fresh read that
        # ended before the fill's row, with a lagging cache): 5 held, ADD 2,
        # both reads 5. The count read before the order says 7 should be
        # there, so the whole position isn't known yet (third review of 04af).
        log.warning(f"[{ticker}] ADD check: reads show {total_qty:g} but {held_before:g} were held "
                    f"before this {filled_qty:g}-share fill; keeping the old stop and stopping "
                    f"only the filled shares")
        if status is not None:
            status["prior_unreadable"] = True
            status["unknown_reason"] = (f"the broker's position reads ({total_qty:g}) don't yet show "
                                        f"the {filled_qty:g} new shares on top of the {held_before:g} "
                                        f"held before the order")
        return new_stop, None
    if total_qty <= filled_qty:
        # The reads show nothing held before this fill, yet a stop record
        # exists: either the old position's exit isn't booked yet or the
        # reads lag the fill (11-10 NVDA). Either way this entry keeps its
        # opened_at and entry thesis (audit 11-06 03:34 #5); the row's
        # entry_record_basis says which case it looks like. Log-only.
        stale_kw = {"decision_basis": "post_fill_read", "held_before": held_before,
                    "post_fill_qty": fresh_qty if fresh_qty is not None else total_qty,
                    "over_leftover": open_over_leftover}
        if status is not None:
            # The caller writes the row after its stop work, with the broker
            # reads (prior_order_status), so they never delay the new stop. A
            # caller that passes status must write status["stale_entry"]
            # (execute_approved does, in its finally), or the row is lost.
            status["stale_entry"] = {"prior": prior, "filled_qty": filled_qty,
                                     "broker_qty": total_qty,
                                     # Now: the caller's write replaces the order id.
                                     "prior_order_ref": _prior_stop_order_id(ticker), **stale_kw}
        else:
            _record_stale_entry(ticker, prior, filled_qty, total_qty, **stale_kw)
        # An ADD by the approval (the analyst saw the ticker held) with no
        # held count above 0 read before the order: the position reads alone
        # don't tell a lagging read (11-10 NVDA: the old shares' stop still
        # rested, outside the rewritten record) from a real exit not yet
        # booked. The old stop's state decides (_old_stop_state): still
        # working, or unreadable, takes the kept-record route (the record and
        # the old stop are kept, the new shares get their own stop, the
        # caller alerts; reconcile checks the two stops, as after the guard
        # above); none working keeps the fresh-entry path below, as before
        # (usually an exit not yet booked, so no old stop is left behind; an
        # old position resting with no stop at all reads the same, and is
        # stopped and recorded at the new shares' level). An OPEN with no
        # count held before keeps the fresh-entry path as before.
        add_unconfirmed = (action == "ADD" and not reclassified_open
                           and (held_before is None or held_before <= 1e-6))
        old_stop = _old_stop_state(ticker) if add_unconfirmed else None
        keep = old_stop in ("working", "unread")
        if status is not None and old_stop is not None:
            # Record only: what this check saw, for the caller's
            # stale_record_at_entry row (its case must agree with the route).
            status["old_stop_state"] = old_stop
        if action == "ADD" and not open_over_leftover:
            # Not a reclassified OPEN over a leftover record, whose earlier
            # shares are gone.
            _record_add_stale(ticker, prior, new_stop, filled_qty, total_qty, fresh_qty,
                              held_before, reclassified_open,
                              record="kept_unconfirmed" if keep else "rewritten_at_new_stop",
                              old_stop_state=old_stop)
        if keep:
            before = "unreadable" if held_before is None else f"{held_before:g}"
            log.warning(f"[{ticker}] ADD check: reads show {total_qty:g} after a {filled_qty:g}-share "
                        f"fill, the count held before the order was {before} and the old stop is "
                        f"{old_stop}; keeping the old stop and record and stopping only the "
                        f"filled shares")
            if status is not None:
                status["prior_unreadable"] = True
                if old_stop == "unread":
                    status["exit_possible"] = True
                status["unknown_reason"] = (
                    f"the broker's position reads ({total_qty:g}) showed no more than the "
                    f"{filled_qty:g} new shares with no count above 0 held before the order "
                    f"({'unreadable' if held_before is None else 'none'}), and "
                    + ("a SELL stop for it is still working (a lagging read)"
                       if old_stop == "working" else
                       "its open orders couldn't be read to tell a lagging read from an exit "
                       "not yet booked"))
            return new_stop, None
        if status is not None:
            # Record only (execution._record_add_lot_r): the record is about
            # to be rewritten at the new shares' stop over an existing one.
            status["stale_record"] = True
        return new_stop, None
    # The held texts from here on describe the whole-position stop; an old
    # stop that fills during the cancel below means it is never placed.
    held_mark = len(held_alerts) if held_alerts is not None else 0
    if action == "ADD":
        total_qty = _add_stop_qty(ticker, total_qty, filled_qty, cache_qty, fresh_qty, held_before,
                                  alerts_out=held_alerts)
    stop = max(new_stop, float(prior["stop_price"]))
    # A native TRAIL's trigger can sit above the record: the whole-position
    # stop never goes below the highest resting stop it cancels. Read before
    # the cancel; a failed read keeps the level (professor M228).
    # market_price is the fill's price from the caller; an implausible one
    # (None, NaN, <= 0, > 1e9) counts as missing (risk_manager._plausible_price).
    import risk_manager
    floor_read: dict = {}
    stop, _ = risk_manager._floor_at_resting_stop(ticker, stop, "ADD whole-position stop",
                                                  market_price=market_price,
                                                  resting_out=floor_read, alerts_out=held_alerts)
    # Never a whole-position SELL stop at or above the price: the record kept
    # by the ambiguous path can sit above it once the old shares' own stop
    # has filled. The new shares' own stop is the fallback.
    # Shadow by default (config.STOP_GUARD_MODE): the level comes back
    # unchanged. Enforced, a lowered level reaches the record only when
    # market_price is this order's fill (price_is_fill); otherwise
    # status["record_stop"] keeps the higher one for the caller's record.
    unguarded = stop
    # The guard reuses the rows the floor just read (no second broker read
    # before the cancel); a failed floor read is not repeated.
    stop = risk_manager._stop_below_market(ticker, stop, new_stop, market_price,
                                           "ADD whole-position stop", path="add_whole_position",
                                           resting=floor_read.get("rows"),
                                           resting_unread="rows" not in floor_read,
                                           cancel_window=False,   # before the cancel below
                                           record_follows=price_is_fill,
                                           price_is_fill=price_is_fill, alerts_out=held_alerts)
    if stop < unguarded - 1e-9 and not price_is_fill and status is not None:
        status["record_stop"] = unguarded
    # A cancel that raised (OrdersCallUnknown included: the worker may still
    # be cancelling) or left a stop that didn't cancel: the whole-position
    # stop goes on all the same, for every share at this level, so no share
    # is left bare when a late cancel lands. Unprotected is worse than
    # over-stopped: the stop coverage re-check (_fix_overstop) trims the
    # over-stop against the record.
    stuck: list = []
    unconfirmed = None
    try:
        tasks.manage_cancel_stop_orders_for(ticker, stuck_out=stuck)
    except Exception as e:
        # OrdersCallFailed: the worker's raise, named by its own type.
        kind = getattr(e, "error_type", None) or type(e).__name__
        unconfirmed = f"the old stop's cancel failed ({kind})"
    pairs = _stuck_pairs(stuck)
    filled = [oid for oid, st in pairs if st == "Filled"]
    if filled:
        # An old stop FILLED during the cancel: those shares are sold, so a
        # stop for total_qty (read before the cancel) could sell more than is
        # held, at a level already traded through. As _ambiguous: only the
        # filled shares of this buy get a stop, the record is kept, and the
        # caller's alert names the fill.
        reason = (f"{len(filled)} old stop(s) FILLED during the cancel (orderIds {filled}), "
                  f"so the older shares may be sold")
        log.error(f"[{ticker}] ADD: {reason}; stopping only the {filled_qty:g} filled shares "
                  f"and keeping the record")
        if held_alerts is not None and len(held_alerts) > held_mark:
            log.info(f"[{ticker}] ADD: {len(held_alerts) - held_mark} held whole-position stop "
                     f"alert(s) dropped: that stop is not placed")
            del held_alerts[held_mark:]
        if status is not None:
            status["prior_unreadable"] = True
            status["old_stop_filled"] = True
            status["unknown_reason"] = reason
            # Another old stop may have cancelled (its shares bare) or still
            # rest sized for sold shares: the coverage re-check sizes the
            # stops from a fresh read. The caller queues it after its place.
            status["recheck_after_place"] = True
        else:
            tasks._queue_stop_coverage_recheck(ticker)
            try:
                import alerts as alert_module
                alert_module._send(f"🚨 CHECK POSITION — <b>{ticker}</b>\nADD: {reason}. Only "
                                   f"the {filled_qty:g} new shares get a stop; check the position "
                                   f"in TWS.")
            except Exception as e:
                log.warning(f"[{ticker}] ADD filled-stop alert failed: {e}")
        return new_stop, None
    resting = [oid for oid, st in pairs if st not in _STUCK_NOT_RESTING]
    if unconfirmed is None and resting:
        unconfirmed = f"{len(resting)} old stop(s) did not confirm their cancel"
    elif unconfirmed is None and pairs:
        # Inactive only: nothing rests to over-stop (ibkr logged each
        # status), so no re-check or CHECK STOPS for them.
        log.info(f"[{ticker}] ADD: {len(pairs)} old stop(s) ended "
                 + ", ".join(sorted({str(st) for _, st in pairs})) + " (not resting); "
                 f"no coverage re-check")
    if unconfirmed is not None:
        text = (f"⚠️ CHECK STOPS — <b>{ticker}</b>\nADD: {unconfirmed}, so one stop for all "
                f"{total_qty:g} shares @ ${stop:.2f} is being placed anyway. The position may "
                f"be over-stopped until the stop coverage re-check (about 1-6 min) trims it "
                f"against the record. Check the stops in TWS.")
        log.warning(f"[{ticker}] ADD: {unconfirmed}; placing the whole-position stop anyway "
                    f"and re-checking the coverage")
        if status is not None:
            status["cancel_unconfirmed"] = unconfirmed   # the caller queues the re-check
        else:
            tasks._queue_stop_coverage_recheck(ticker)
        try:
            if held_alerts is not None:
                held_alerts.append(text)
            else:
                import alerts as alert_module
                alert_module._send(text)
        except Exception as e:
            log.warning(f"[{ticker}] ADD cancel alert failed: {e}")
    log.info(f"[{ticker}] ADD: one stop for all {total_qty} shares @ ${stop:.2f} "
             f"(old ${float(prior['stop_price']):.2f}, new ${new_stop:.2f}); avg cost ${avg_cost:.2f}")
    if status is not None:
        status["prior_stop"] = float(prior["stop_price"])
    return stop, (avg_cost, total_qty)


def add_lot_r(lots: list[dict], placed_stop, threshold: float = 1.2) -> dict:
    """Per-lot R at a placed stop, ratios only. Each lot is {lot_id,
    approval_id, entry_date, entry_price, own_stop, own_stop_source}; R at
    the placed stop = (entry - placed) / (entry - own_stop), so 1.0 means the
    placed stop sits at the lot's own initial stop and 1.88 means a stop-out
    there loses 1.88 times the lot's planned risk. A lot whose own stop is
    missing or not below its entry gets r None. Prices are not returned:
    own_stop_pct and placed_stop_pct are percent from the lot's entry.
    placed_stop is the requested level (before tick rounding at placement).
    lots_over_threshold compares the unrounded R. Pure; never raises on bad
    values; a bool is not a price."""
    import math

    def _f(v):
        if isinstance(v, bool):
            return None
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None
    placed = _f(placed_stop)
    out_lots, rs, raw = [], [], []
    for lot in lots or []:
        entry, own = _f(lot.get("entry_price")), _f(lot.get("own_stop"))
        rec = {"lot_id": lot.get("lot_id"), "approval_id": lot.get("approval_id"),
               "entry_date": lot.get("entry_date"), "own_stop_source": lot.get("own_stop_source"),
               "own_stop_pct": None, "placed_stop_pct": None, "r_at_placed_stop": None}
        if entry and entry > 0:
            if own is not None:
                rec["own_stop_pct"] = round((own / entry - 1) * 100, 3)
            if placed is not None:
                rec["placed_stop_pct"] = round((placed / entry - 1) * 100, 3)
            if own is not None and placed is not None and own < entry:
                r = (entry - placed) / (entry - own)
                rec["r_at_placed_stop"] = round(r, 3)
                rs.append(rec["r_at_placed_stop"])
                raw.append(r)
        out_lots.append(rec)
    return {"lots": out_lots, "n_lots": len(out_lots), "n_with_r": len(rs),
            "max_lot_r": max(rs) if rs else None, "threshold": threshold,
            "lots_over_threshold": sum(1 for r in raw if r > threshold)}


def entry_basis(lots: list[dict], sells: list[dict], broker_avg, total_qty, bucket: str | None,
                ladder_applies: bool = False) -> dict:
    """The fill-weighted average of the bot's own fills over the open lots,
    against the broker's average cost that an ADD writes as the stop
    record's entry. Pure.

    lots: oldest first, each {"price", "qty"} (qty None when the lot has no
    fill on record). sells: [{"qty"}], the SELL trades since the oldest open
    lot, taken from the oldest lots first (FIFO: a partial exit leaves its
    lot open in trade_outcomes). basis_gap_frac = broker_avg / fill_avg - 1,
    the snapshot's definition. The shifts say where each legacy threshold
    sits measured from the fill basis when the record holds broker_avg:
    (1 + threshold) * (1 + gap) - 1; breakeven sits at the gap itself.
    ladder_applies: SETUP_GATES_ENABLED with a ladder bucket, where these
    tables are not used. IBKR's averageCost includes commission and any
    wash-sale adjustment, so a small positive gap is expected with no wash
    sale; qty_coverage (remaining fill qty over the broker's) above 1 means
    duplicate order rows, below 1 shares the bot has no fill for."""
    from config import TRAILING_STOP_ACTIVATE, PROFIT_TARGET_PCT_BY_STYLE
    known = [dict(l) for l in lots if l.get("qty") and l.get("price")]
    sold = sum(float(s.get("qty") or 0) for s in sells)
    for lot in known:                       # FIFO: oldest lots absorb the sells
        take = min(lot["qty"], sold)
        lot["qty"], sold = lot["qty"] - take, sold - take
    rem = sum(l["qty"] for l in known)
    fill_avg = (sum(l["qty"] * l["price"] for l in known) / rem) if rem > 0 else None
    gap = (float(broker_avg) / fill_avg - 1) if fill_avg and broker_avg else None

    def _shift(t):
        return round((1 + t) * (1 + gap) - 1, 4) if gap is not None and t is not None else None
    act = TRAILING_STOP_ACTIVATE.get(bucket)
    pt = {style: _shift(sum(tbl[bucket]) / 2) for style, tbl in PROFIT_TARGET_PCT_BY_STYLE.items()
          if bucket in tbl}
    return {"broker_avg": float(broker_avg) if broker_avg else None,
            "fill_avg": round(fill_avg, 4) if fill_avg else None,
            "basis_gap_frac": round(gap, 4) if gap is not None else None,
            "n_lots": len(lots), "lots_without_fill": len(lots) - len(known),
            "sold_since_oldest_lot": round(sum(float(s.get("qty") or 0) for s in sells), 4),
            "unmatched_sold": round(sold, 4),
            "qty_coverage": round(rem / float(total_qty), 4) if total_qty else None,
            "bucket": bucket, "legacy_tables_apply": not ladder_applies,
            "trail_arm": act, "trail_arm_vs_fill": _shift(act),
            "pt_by_style": {style: sum(tbl[bucket]) / 2
                            for style, tbl in PROFIT_TARGET_PCT_BY_STYLE.items() if bucket in tbl},
            "pt_vs_fill_by_style": pt,
            "breakeven_vs_fill": round(gap, 4) if gap is not None else None}


def _record_entry_basis(ticker: str, approval: dict, broker_avg, total_qty, fill_price,
                        filled_qty, record_ok, stop_outcome: str | None,
                        fill_source: str | None = None) -> None:
    """Record only (config ENTRY_BASIS_RECORD_ENABLED): one activity row,
    stage entry_basis, when an ADD writes the broker's average cost as the
    stop record's entry_price. One bounded read (db.get_open_lot_fills),
    made after the stop work, never before; this fill is its own lot (its
    trade_outcomes row is written later). The row goes through the activity
    writer queue. Changes nothing written to position_stops; never raises."""
    try:
        import config
        if not getattr(config, "ENTRY_BASIS_RECORD_ENABLED", False):
            return
        import db
        read = "ok"
        try:
            got = db.get_open_lot_fills(ticker, strict=True)
        except Exception as e:
            got, read = {"lots": [], "sells": []}, f"error: {type(e).__name__}"
        lots = []
        for lot in got["lots"]:
            if lot.get("approval_id") is not None and lot.get("approval_id") == approval.get("id"):
                continue                      # this fill's own row, if already written
            fills = lot.get("fills") or []
            q = sum(f[1] for f in fills)
            lots.append({"price": (sum(f[0] * f[1] for f in fills) / q) if q else lot.get("outcome_entry"),
                         "qty": q or None, "approval_id": lot.get("approval_id")})
        lots.append({"price": float(fill_price) if fill_price else None,
                     "qty": float(filled_qty) if filled_qty else None,
                     "approval_id": approval.get("id")})
        bucket = approval.get("thesis_bucket", "Accelerator")
        ladder = bool(getattr(config, "SETUP_GATES_ENABLED", False)
                      and bucket in getattr(config, "CATEGORY_RISK_PCT_PER_TRADE", {}))
        rec = entry_basis(lots, got["sells"], broker_avg, total_qty, bucket, ladder)
        rec.update({"read": read, "truncated": bool(got.get("truncated")),
                    "approval_id": approval.get("id"), "action": approval.get("action"),
                    "record_written": bool(record_ok), "stop_outcome": stop_outcome,
                    "this_fill_source": fill_source,
                    "env": getattr(config, "TRADING_ENV", None)})
        gap = rec["basis_gap_frac"]
        gap_txt = f"gap {gap:+.2%}" if gap is not None else "gap unknown"
        msg = (f"ADD record entry is the broker average: {gap_txt} vs the bot's fills; record only"
               if record_ok else
               f"ADD record write failed; the broker average would be the entry: {gap_txt} vs "
               f"the bot's fills; record only")
        db.log_activity_queued("entry_basis", ticker, msg, "neutral", rec)
    except Exception as e:
        log.warning(f"[{ticker}] entry_basis record failed: {type(e).__name__}: {e}")


def _iso_utc(t) -> str | None:
    """An aware datetime (or ISO string with a zone) as a UTC ISO string;
    None for anything else, a naive time included. Never raises."""
    from datetime import datetime, timezone
    try:
        if isinstance(t, str):
            t = datetime.fromisoformat(t.replace("Z", "+00:00"))
        if isinstance(t, datetime) and t.tzinfo is not None:
            return t.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        pass
    return None


def _record_mech_sell_quote(ticker: str, path: str, order_result) -> bool:
    """Record only (limitations audit 2026-12-06 07:23 nit): the
    sell_quote_at_submit row for a sale sent outside execute_approved
    (path "profit_target": risk_manager's partial sale; "backstop": the stop
    backstop), from the bid/ask/last snapshot ibkr.place_market_order took
    before placeOrder (its quote: market data type and age). Called after
    the order returned, queued through db.log_activity_queued. No
    get_priced_quote read here, so quote_stale_at_sell is None. Never
    raises; True once the row is queued."""
    try:
        import db
        res = order_result if isinstance(order_result, dict) else {}
        q = res.get("quote") if isinstance(res.get("quote"), dict) else {}
        extra = {
            "path": path, "submit_attempted": True, "quote_stale_at_sell": None,
            "no_quote": not q,
            "bid": q.get("bid"), "ask": q.get("ask"), "last": q.get("last"),
            "quote_time": q.get("quote_time"), "quote_age_s": q.get("quote_age_s"),
            "md_type_label": q.get("md_type_label"),
            "broker_order_id": res.get("order_id"), "status": res.get("status"),
            "filled": float(res.get("filled_qty") or 0) > 0 if res else None,
        }
        age = q.get("quote_age_s")
        db.log_activity_queued(
            "sell_quote_at_submit", ticker,
            f"{path} sale {ticker}: " + (f"quote {age:g}s old" if isinstance(age, (int, float))
                                         and not isinstance(age, bool) else "quote age unknown"),
            "neutral", extra)
        return True
    except Exception as e:
        log.warning(f"[{ticker}] {path} sell quote record failed: {e}")
        return False


def _record_sell_quote(ticker: str, approval: dict, action: str, pq, submitted_at,
                       submit_attempted: bool | None = None) -> bool:
    """Record only (limitations audit 2026-12-05 23:23 #3): one activity row
    (stage sell_quote_at_submit) per TRIM/EXIT that reached the submit point,
    with the pre-submit quote it went out on (pq, market_data.
    get_priced_quote's dict, or None): quote_stale_at_sell (its is_stale;
    None with no quote), price_source ("1min" or "daily_fallback"),
    age_minutes, bar_time_utc, market_open and the quote price. Queued from
    execute_approved's finally through db.log_activity_queued, after the
    order, so nothing is added before placeOrder. submit_attempted: True once
    the broker place call was made (a raise inside it may still have sent the
    order), False when something raised before it, so nothing was sent.
    Nothing is sent or changed. Never raises; True once the row is queued."""
    try:
        import db
        q = pq if isinstance(pq, dict) else {}
        st = q.get("is_stale")
        bt = q.get("bar_time_utc")
        extra = {
            "path": "execute_approved",
            "approval_id": approval.get("id"), "action": action,
            "submitted_at": submitted_at.isoformat() if hasattr(submitted_at, "isoformat")
                            else submitted_at,
            "quote_stale_at_sell": bool(st) if st is not None else None,
            "no_quote": not q,
            "price_source": q.get("price_source"), "age_minutes": q.get("age_minutes"),
            "bar_time_utc": bt.isoformat() if hasattr(bt, "isoformat") else bt,
            "market_open": q.get("market_open"), "quote_price": q.get("price"),
            "outcome_reason": last_outcome_reason(),
            "submit_attempted": submit_attempted,
        }
        label = ("no quote" if not q else
                 f"{'stale' if st else 'fresh'} {q.get('price_source') or '?'} quote")
        verb = "not sent; had a" if submit_attempted is False else "sent on a"
        db.log_activity_queued("sell_quote_at_submit", ticker,
                               f"{action} {ticker}: {verb} {label}", "neutral", extra)
        return True
    except Exception as e:
        log.warning(f"[{ticker}] sell quote record failed: {e}")
        return False


def _entry_ref_at_submit(risk_json: dict, pq, submitted_at) -> dict:
    """The price references an OPEN/ADD BUY is sent on, from values already in
    hand at submit (no I/O, so nothing is added before placeOrder): the
    sizing price's bar time from risk_json.arrival (crew._arrival_record;
    None on approvals sized before it was recorded) and the pre-submit
    quote's (pq, market_data.get_priced_quote's dict, or None). Bar times
    are the bar's label (its start), in UTC; a 1-minute bar's close can be up
    to 60 s later, or the latest trade for a bar still forming. Ages are
    submitted_at minus the bar time, in seconds (1 dp). Never raises."""
    rec = {"submitted_at": None, "sizing_price_source": None,
           "sizing_bar_time": None, "sizing_at": None, "sizing_price_is_stale": None,
           "submit_price_source": None, "submit_bar_time": None,
           "submit_quote_is_stale": None, "ref_age_s": None, "submit_ref_age_s": None,
           "sizing_to_submit_s": None, "submit_price": None}
    try:
        from datetime import datetime
        rec["submitted_at"] = _iso_utc(submitted_at)
        arr = (risk_json or {}).get("arrival")
        arr = arr if isinstance(arr, dict) else {}
        rec["sizing_price_source"] = arr.get("sizing_price_source")
        rec["sizing_price_is_stale"] = arr.get("sizing_price_is_stale")
        rec["sizing_bar_time"] = _iso_utc(arr.get("sizing_bar_time"))
        rec["sizing_at"] = _iso_utc(arr.get("sizing_at"))
        if isinstance(pq, dict):
            rec["submit_price_source"] = pq.get("price_source")
            # The price the BUY was sent on (plan_at_fill's pre-submit
            # invalidation distance; entry_ref_age's row lists its own keys).
            rec["submit_price"] = pq.get("price")
            st = pq.get("is_stale")
            rec["submit_quote_is_stale"] = bool(st) if st is not None else None
            rec["submit_bar_time"] = _iso_utc(pq.get("bar_time_utc"))
        sub = rec["submitted_at"] and datetime.fromisoformat(rec["submitted_at"])
        for out, key in (("ref_age_s", "sizing_bar_time"), ("submit_ref_age_s", "submit_bar_time"),
                         ("sizing_to_submit_s", "sizing_at")):
            if sub and rec[key]:
                rec[out] = round((sub - datetime.fromisoformat(rec[key])).total_seconds(), 1)
    except Exception as e:
        rec["error"] = type(e).__name__
    return rec


def _record_entry_ref_age(ticker: str, approval: dict, action: str, ref: dict | None) -> bool:
    """Record only: one activity row (stage entry_ref_age) per OPEN/ADD BUY
    that reached the submit point, queued from execute_approved's finally
    (after the stop, the outcome row and the alert) through
    db.log_activity_queued, so a slow DB never holds the ticker lock.

    ref: _entry_ref_at_submit's dict, plus what the submit returned:
    order_result (its quote is the bid/ask/last snapshot ibkr.place_market_order
    took before placeOrder, with its market data type and age; None on a
    bracket or when the call raised), order_type, submit_error (the
    exception's class when the submit raised) and early (the order row
    written at submission). submit_attempted is True once the broker place
    call was made (bracket or market; a raise inside it may still have sent
    the order) and False when something raised between the submit point and
    that call, so nothing was sent; order_type is then None. outcome_reason
    is last_outcome_reason() (None when the entry went through). Every key is
    always present, None when unknown. Nothing is sent or changed. Never
    raises; returns True once the row is queued, False when there was
    nothing to queue or building it failed."""
    try:
        import db
        from config import TRADING_ENV
        if not isinstance(ref, dict):
            return False
        res = ref.get("order_result") if isinstance(ref.get("order_result"), dict) else {}
        q = res.get("quote") if isinstance(res.get("quote"), dict) else {}
        early = ref.get("early") if isinstance(ref.get("early"), dict) else {}
        extra = {k: ref.get(k) for k in (
            "submitted_at", "sizing_price_source", "sizing_bar_time", "sizing_at",
            "sizing_price_is_stale", "submit_price_source", "submit_bar_time",
            "submit_quote_is_stale", "ref_age_s", "submit_ref_age_s", "sizing_to_submit_s")}
        extra.update({
            "bid": q.get("bid"), "ask": q.get("ask"), "last": q.get("last"),
            "quote_time": q.get("quote_time"), "quote_age_s": q.get("quote_age_s"),
            "md_type_label": q.get("md_type_label"),
            "approval_id": approval.get("id"), "action": action, "env": TRADING_ENV,
            "order_type": ref.get("order_type"), "broker_order_id": res.get("order_id"),
            "perm_id": res.get("perm_id"), "order_row_id": early.get("id"),
            "status": res.get("status"),
            # None on a bracket (its fill is assumed, not confirmed) or no result.
            "filled": ((float(res.get("filled_qty") or 0) > 0)
                       if res and ref.get("order_type") != "BRACKET" else None),
            "submit_attempted": ref.get("order_type") is not None,
            "submit_error": ref.get("submit_error"), "outcome_reason": last_outcome_reason(),
            "ref_error": ref.get("error"),
            # Latency ledger (config LATENCY_RECORD_ENABLED; None when off,
            # on a bracket, or when no stop place loop ran): _note_stop_done.
            "fill_to_stop_ms": ref.get("fill_to_stop_ms"),
            "stop_place_outcome": ref.get("stop_place_outcome"),
            "stop_place_attempts": ref.get("stop_place_attempts"),
            # True: the fill's completeness stamp was written after the stop
            # (config.FILL_STAMP_AFTER_STOP), so fill_to_stop_ms leaves out its
            # transaction; False: written with the fill (counted in it); None:
            # no fill write reached.
            "fill_stamp_after_stop": ref.get("fill_stamp_after_stop")})
        age = extra["ref_age_s"]
        db.log_activity_queued(
            "entry_ref_age", ticker,
            f"{action} {ticker}: sizing bar " + (f"{age:g}s old at submit" if age is not None
                                                 else "age unknown"),
            "neutral", extra)
        return True
    except Exception as e:
        log.warning(f"[{ticker}] entry reference record failed: {e}")
        return False


# The relations whose verdict wrote the active plan: its stored entry, target
# and invalidation are the verdict's own (agents/plans.plan_from_verdict).
_PLAN_AT_FILL_STORED = ("NEW_PLAN", "REVISE")

_PLAN_AT_FILL_KEYS = (
    "entry_to_fill_pct", "target_dist_pct_at_entry", "target_dist_pct_at_fill",
    "invalidation_dist_pct_at_entry", "invalidation_dist_pct_at_fill",
    "rr_at_entry", "rr_at_fill")


def _plan_at_fill_math(entry, target, invalidation, fill) -> dict:
    """Percent distances and reward/risk for one BUY fill against a plan's
    levels. entry_to_fill_pct is fill / entry - 1; target_dist is target /
    price - 1 and invalidation_dist is 1 - invalidation / price (both in
    percent of the price they are measured from: the entry, then the fill);
    rr is target_dist / invalidation_dist, None unless invalidation_dist > 0.
    Any input that is missing, non-positive or non-finite makes the values
    that need it None. Pure; never raises."""
    import math

    def pos(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if math.isfinite(f) and f > 0 else None

    def fin(v, nd):
        return round(v, nd) if v is not None and math.isfinite(v) else None

    out = {k: None for k in _PLAN_AT_FILL_KEYS}
    try:
        entry, target, inv, fill = pos(entry), pos(target), pos(invalidation), pos(fill)
        raw = {}
        if entry and fill:
            raw["entry_to_fill_pct"] = (fill / entry - 1) * 100
        for tag, px in (("entry", entry), ("fill", fill)):
            t = (target / px - 1) * 100 if target and px else None
            i = (1 - inv / px) * 100 if inv and px else None
            raw[f"target_dist_pct_at_{tag}"] = t
            raw[f"invalidation_dist_pct_at_{tag}"] = i
            raw[f"rr_at_{tag}"] = t / i if t is not None and i is not None and i > 0 else None
        for k, v in raw.items():
            out[k] = fin(v, 3 if k.startswith("rr_") else 2)
    except Exception:
        pass
    return out


def _plan_at_fill_age_min(approval: dict, now=None):
    """Minutes from the approval's timestamp to now (the fill record), 1 dp;
    None when the timestamp is missing or not a datetime. Never raises."""
    try:
        from datetime import datetime, timezone
        ts = approval.get("timestamp")
        if not isinstance(ts, datetime):
            return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return round(((now or datetime.now(timezone.utc)) - ts).total_seconds() / 60, 1)
    except Exception:
        return None


def _record_plan_at_fill(ticker: str, approval: dict, action: str, ref: dict | None,
                         trigger: str | None = None) -> bool:
    """Record only (config PLAN_AT_FILL_RECORD_ENABLED; audit 2026-12-06-1523
    #3): one activity row, stage plan_at_fill, per OPEN/ADD market BUY with a
    confirmed fill price, queued from execute_approved's finally through
    db.log_activity_queued after every order, stop and alert step. No read:
    the levels come from the approval's own analyst_json (the verdict's
    valuation fields at the verdict's brief price, provenance.plan.price,
    through agents/plans.plan_from_verdict, the same rule that writes a
    plan). plan says what they are: "stored" when the verdict wrote the
    active plan (NEW_PLAN / REVISE, so plan_id's row holds these levels),
    "verdict" for any other relation (the stored plan the verdict was judged
    against may hold other levels; plan_id names it), "none" when the
    approval has no plan observation or no verdict price. Percentages and
    labels only; None for any value that can't be computed. trigger is
    execute_approved's (auto_retry = a deferred buy retried at the open) and
    approval_age_min the approval's age at the fill: for a deferred fill
    entry_to_fill_pct includes the move since the verdict, not only
    slippage. Nothing is sent or changed. Never raises; returns True once
    the row is queued."""
    try:
        import config
        if not getattr(config, "PLAN_AT_FILL_RECORD_ENABLED", False):
            return False
        if action not in ("OPEN", "ADD") or not isinstance(ref, dict):
            return False
        res = ref.get("order_result") if isinstance(ref.get("order_result"), dict) else {}
        fill = res.get("fill_price")
        if ref.get("order_type") != "MARKET" or not fill:
            return False   # no confirmed fill price (unfilled, or a bracket's assumed fill)
        import db
        aj = approval.get("analyst_json") or {}
        if isinstance(aj, str):
            import json
            aj = json.loads(aj)
        aj = aj if isinstance(aj, dict) else {}
        prov = aj.get("provenance") if isinstance(aj.get("provenance"), dict) else {}
        pl = prov.get("plan") if isinstance(prov.get("plan"), dict) else None
        relation = (pl or {}).get("relation")
        price = (pl or {}).get("price")
        levels = {}
        basis = "none"
        plan_id, inval_src = (pl or {}).get("plan_id"), None
        if pl is not None and price:
            from datetime import date
            from agents.plans import _dollars, plan_from_verdict
            levels = plan_from_verdict(ticker, aj, 0, float(price), date.today())
            # "stored" only when the verdict's own plan row exists: REVISE
            # wrote new_plan_id, NEW_PLAN plan_id (None when the insert
            # failed, then the levels are only the verdict's).
            if relation == "REVISE":
                plan_id = pl.get("new_plan_id")
            stored = relation in _PLAN_AT_FILL_STORED and plan_id is not None
            basis = "stored" if stored else "verdict"
            if levels.get("invalidation_price") is not None:
                # The stored plan read the raw expected_downside_pct; the
                # approval's copy is coerced, so a pct fallback can differ.
                val = aj.get("valuation") if isinstance(aj.get("valuation"), dict) else {}
                inval_src = ("dollar" if _dollars(val.get("downside_scenario")) is not None
                             else "pct_fallback")
        extra = {
            "approval_id": approval.get("id"), "action": action, "plan": basis,
            "trigger": trigger, "approval_age_min": _plan_at_fill_age_min(approval),
            "plan_relation": relation,
            "plan_id": plan_id,
            "invalidation_source": inval_src,
            **_plan_at_fill_math(levels.get("entry_price"), levels.get("target_price"),
                                 levels.get("invalidation_price"), fill),
            "has_target": levels.get("target_price") is not None if basis != "none" else None,
            "has_invalidation": (levels.get("invalidation_price") is not None
                                 if basis != "none" else None),
            # The quote the BUY was submitted on (market_data.get_priced_quote's
            # price_source, or "yahoo_1m" when the stale-quote fallback was
            # used), and the sizing price's source; the fill itself is the
            # broker's confirmed fill price.
            "fill_price_source": ref.get("submit_price_source"),
            # The invalidation distance at the price the BUY was submitted on
            # (the price a pre-submit invalidation check would have seen),
            # percent of that price; None without both.
            "pre_submit_invalidation_dist_pct": _plan_at_fill_math(
                None, None, levels.get("invalidation_price"),
                ref.get("submit_price"))["invalidation_dist_pct_at_fill"],
            "sizing_price_source": ref.get("sizing_price_source"),
            "sizing_price_is_stale": ref.get("sizing_price_is_stale"),
            "partial": (float(res.get("filled_qty") or 0)
                        < float((approval.get("risk_json") or {}).get("shares_initial") or 0) - 1e-6),
            "basis": ("entry is the verdict's brief price; target and invalidation from the "
                      "verdict's valuation fields (plans.plan_from_verdict); fill is the "
                      "broker's confirmed fill price; dist pct of the entry or fill price; "
                      "rr = target_dist / invalidation_dist (0 or negative at or above the "
                      "target, None at or below invalidation); fill_price_source is the "
                      "pre-submit quote's source; invalidation_source pct_fallback rows may "
                      "differ from the stored plan"),
        }
        rr0, rr1 = extra["rr_at_entry"], extra["rr_at_fill"]
        db.log_activity_queued(
            "plan_at_fill", ticker,
            f"{action} {ticker}: plan at fill ({basis}), R:R "
            + (f"{rr0:g}" if rr0 is not None else "n/a") + " at entry, "
            + (f"{rr1:g}" if rr1 is not None else "n/a") + " at fill",
            "neutral", extra)
        return True
    except Exception as e:
        log.warning(f"[{ticker}] plan at fill record failed: {e}")
        return False


def _note_fill_seen(ref: dict | None) -> None:
    """Record only (config LATENCY_RECORD_ENABLED): stamps the monotonic time
    the market order call returned (its fill wait over) on the entry_ref
    dict, for _note_stop_done. A clock read, no I/O, so it can stand before
    the stop. Never raises."""
    try:
        import config
        if isinstance(ref, dict) and getattr(config, "LATENCY_RECORD_ENABLED", False):
            import time
            ref["_fill_seen_mono"] = time.monotonic()
    except Exception:
        pass


def _note_stop_done(ref: dict | None, outcome: str | None, attempts: int | None) -> None:
    """Record only (config LATENCY_RECORD_ENABLED): at the end of an OPEN/ADD
    market BUY's stop place loop, sets ref's fill_to_stop_ms (monotonic ms,
    1 dp, from _note_fill_seen's stamp: the trade and order row writes, the
    whole-position stop work, the stop record write and the place attempts),
    stop_place_outcome (placed / queued / unknown / failed) and
    stop_place_attempts, for the entry_ref_age row written from the finally.
    A clock read, no I/O. Never raises."""
    try:
        import config
        if not isinstance(ref, dict) or not getattr(config, "LATENCY_RECORD_ENABLED", False):
            return
        import time
        seen = ref.get("_fill_seen_mono")
        ref["fill_to_stop_ms"] = (round((time.monotonic() - seen) * 1000.0, 1)
                                  if isinstance(seen, float) else None)
        ref["stop_place_outcome"] = outcome
        ref["stop_place_attempts"] = attempts
    except Exception:
        pass


def _record_add_lot_r(ticker: str, approval: dict, placed_stop, new_lot_entry, new_lot_stop,
                      path: str, stop_outcome: str | None) -> None:
    """Record only (config ADD_LOT_R_SHADOW_ENABLED): one activity row (stage
    add_lot_r) when a BUY's stop is placed over an existing stop record.
    path is "whole_position" (an ADD's one stop for all shares) or
    "stale_record" (the record rewritten at the new shares' stop while the
    old record's order may still rest at the broker: an OPEN over an existing
    record, or an ADD with no SELL stop working; an ADD whose old stop still
    works, or whose open orders can't be read, keeps the record and writes
    no row). The lots are the open
    trade_outcomes lots (db.get_open_lots_initial_stops, strict) plus this
    fill's own lot (its row is written after the stop). A lot's own initial
    stop is entry - fill_risk_per_share (the stop placed for its shares at
    its fill) when stored, else its approval's stop; this fill's is the
    fill-anchored stop for its shares. placed_stop is the requested level
    (before tick rounding). read is "ok" or "error: <class>". The row goes
    through the activity writer queue, so it never waits on the pool.
    Never changes the stop; never raises."""
    try:
        import config
        if not getattr(config, "ADD_LOT_R_SHADOW_ENABLED", False):
            return
        import db
        threshold = float(getattr(config, "ADD_LOT_R_THRESHOLD", 1.2))
        lots, read = [], "ok"
        try:
            for r in db.get_open_lots_initial_stops(ticker, strict=True):
                if r.get("approval_id") is not None and r.get("approval_id") == approval.get("id"):
                    continue                  # this fill's own row, if already written
                entry, frps = r.get("entry_price"), r.get("fill_risk_per_share")
                if entry is not None and frps is not None and frps > 0:
                    own, src = entry - frps, "fill_risk_per_share"
                else:
                    own, src = r.get("stop_loss_price"), "approval_stop"
                lots.append({"lot_id": r.get("lot_id"), "approval_id": r.get("approval_id"),
                             "entry_date": r.get("entry_date"), "entry_price": entry,
                             "own_stop": own, "own_stop_source": src})
        except Exception as e:
            read = f"error: {type(e).__name__}"
        lots.append({"lot_id": None, "approval_id": approval.get("id"), "entry_date": None,
                     "entry_price": new_lot_entry, "own_stop": new_lot_stop,
                     "own_stop_source": "this_fill"})
        rec = add_lot_r(lots, placed_stop, threshold)
        rec.update({"path": path, "read": read, "approval_id": approval.get("id"),
                    "action": approval.get("action"), "stop_outcome": stop_outcome})
        db.log_activity_queued("add_lot_r", ticker,
                        f"{path}: max lot R at the placed stop {rec['max_lot_r']} "
                        f"({rec['lots_over_threshold']} over {threshold}); record only",
                        "neutral", rec)
    except Exception as e:
        log.warning(f"[{ticker}] add_lot_r record failed: {type(e).__name__}: {e}")


def log_buy_outcome(approval: dict, ticker: str, action: str, entry_price: float,
                    entry_date=None, entry_benchmark_price: float | None = None) -> bool:
    """The trade_outcomes row for a filled BUY, with the analyst's scores from
    the approval. Called at the fill and by reconcile for a BUY that filled
    after the wait window (professor M123). False if the write failed."""
    import db
    analyst_json = approval.get("analyst_json") or {}
    try:
        planned_rps, fill_rps = _risk_per_share(approval, entry_price)
    except Exception as e:                 # log-only: never block the outcome row
        # warning, not debug: a silent failure leaves both columns NULL
        # with nothing in the log to say why.
        log.warning(f"[{ticker}] risk-per-share record failed: {e}")
        planned_rps, fill_rps = None, None
    return db.log_trade_outcome(
        approval_id=approval["id"],
        ticker=ticker,
        action=action,
        conviction=approval.get("conviction", 5),
        bucket=approval.get("thesis_bucket", ""),
        entry_price=entry_price,
        thesis_strength=analyst_json.get("thesis_strength"),
        catalyst_quality=analyst_json.get("catalyst_quality"),
        valuation_risk_reward=analyst_json.get("valuation_risk_reward"),
        data_completeness=analyst_json.get("data_completeness"),
        chase_risk=analyst_json.get("chase_risk"),
        chase_risk_pct_from_kijun=analyst_json.get("chase_risk_pct_from_kijun"),
        price_action=analyst_json.get("price_action"),
        price_action_structure=analyst_json.get("price_action_structure"),
        # Catalyst/expected-return tracking (2026-08-30, user request) --
        # promotes what used to only live in this same analyst_json blob
        # into first-class trade_outcomes columns so it can actually be
        # compared against what happens later, not just referenced at
        # the moment of the original call.
        catalyst_event=(analyst_json.get("catalyst") or {}).get("event"),
        catalyst_date=(analyst_json.get("catalyst") or {}).get("date"),
        catalyst_is_priced_in=(analyst_json.get("catalyst") or {}).get("is_priced_in"),
        expected_return_pct=analyst_json.get("expected_return_pct"),
        expected_downside_pct=analyst_json.get("expected_downside_pct"),
        thesis_summary=analyst_json.get("thesis_summary"),
        sources=analyst_json.get("sources"),
        source_count=analyst_json.get("source_count"),
        weeks_to_catalyst=analyst_json.get("weeks_to_catalyst"),
        expected_return_per_week=analyst_json.get("expected_return_per_week"),
        entry_date=entry_date,
        entry_benchmark_price=entry_benchmark_price,
        planned_risk_per_share=planned_rps,
        fill_risk_per_share=fill_rps,
        imputed_fields=analyst_json.get("imputed_fields"),
    )


# Why the last execute_approved call in this thread returned False, for the
# approval's status_reason. Every False used to be recorded as a bare FAILED,
# whether it was a scheduled retry, a deliberate skip or a real failure
# (professor M-6, 2026-10-28). The status stays FAILED (retry_deferred_entry
# keys on it); the reason says which.
_OUTCOME = threading.local()


def _outcome(reason: str) -> bool:
    _OUTCOME.reason = reason
    return False


def last_outcome_reason() -> str | None:
    return getattr(_OUTCOME, "reason", None)


def outcome_deferred(reason: str | None) -> bool:
    """True when execute_approved returned False because it scheduled a
    retry_deferred_entry re-run (market closed, stale price, gap check) and
    already sent its own deferral alert. The approval stays FAILED (the retry
    claims it FAILED -> PROCESSING), but callers must not report it as an
    execution failure. A retry that couldn't be scheduled is a "failed:"
    reason instead, so it still alerts."""
    return bool(reason) and reason.startswith("deferred:")


_BUY_RESERVE_TTL_S = 300   # a sent buy's cost counts against cash at most this long
_SIZING_DRIFT_TOLERANCE = 1.08   # same 8% the drift guard allows


def _buy_reservations() -> list[dict]:
    """Buys approved in the last few minutes: {ticker, notional, cash_before, ts}.
    IBKR's cash figure doesn't subtract unfilled orders and refreshes on a timer."""
    import stop_lock
    r = stop_lock._redis()
    out = []
    for key in r.scan_iter("helios:buy_reserve:*", count=1000):
        val = r.get(key)
        if not val:
            continue
        try:
            notional, cash_before, ts = (float(x) for x in val.decode().split("|"))
        except ValueError:
            log.warning(f"Ignoring malformed buy reservation {key!r}")
            continue
        key = key.decode() if isinstance(key, bytes) else key
        out.append({"ticker": key.split(":")[2], "notional": notional,
                    "cash_before": cash_before, "ts": ts})
    return out


def _unreflected(reserved: list[dict], cash_now: float) -> float:
    """Reserved spend not yet visible in IBKR's cash. Once cash has dropped
    by a buy's cost since it was reserved, that buy has filled and is in the
    figure already (third pre-pull review #1: otherwise counted twice)."""
    if not reserved:
        return 0.0
    drop = max(r["cash_before"] for r in reserved) - cash_now
    pending = 0.0
    for r in sorted(reserved, key=lambda r: r["ts"]):
        if drop >= 0.9 * r["notional"]:
            drop -= r["notional"]
        else:
            pending += r["notional"]
    return pending


_RESERVATION = threading.local()   # this thread's last reservation key, by ticker


def _reserve_buy(ticker: str, notional: float, cash_before: float) -> None:
    """One key per order (review 4 #5: a per-ticker key let a second buy of
    the same name overwrite the first one's reservation)."""
    import time
    import stop_lock
    now = time.time()
    key = f"helios:buy_reserve:{ticker}:{time.time_ns()}"
    stop_lock._redis().set(key, f"{notional}|{cash_before}|{now}", ex=_BUY_RESERVE_TTL_S)
    if not hasattr(_RESERVATION, "keys"):
        _RESERVATION.keys = {}
    _RESERVATION.keys[ticker] = key


def _release_buy(ticker: str) -> None:
    """The buy definitely didn't go out: free its cash and slot now."""
    key = getattr(_RESERVATION, "keys", {}).pop(ticker, None)
    if key is None:
        return
    try:
        import stop_lock
        stop_lock._redis().delete(key)
    except Exception as e:
        log.warning(f"[{ticker}] buy reservation not released (expires in {_BUY_RESERVE_TTL_S}s): {e}")


def _buy_room_at_execution(ticker: str, action: str, shares: int, price: float | None,
                           sized_at: float | None = None) -> tuple[int, str | None]:
    """Re-check cash and the position cap when a buy is actually sent.

    Sizing checks both, but a buy sized before the open runs later with its
    stored share count, and buys deferred to the same open run in parallel
    against the same cash (pre-pull reviews 10-29). One check at a time
    (a Redis lock), each subtracting buys approved in the last 5 minutes that
    IBKR's cash doesn't show yet, under the same per-trade cash limits as
    sizing (with the drift guard's 8% tolerance). Returns (shares to buy,
    None), or (0, reason) to skip. Fails closed, including without Redis."""
    if not price:
        return 0, "no price to check cash against at execution"
    try:
        import ibkr
        import stop_lock
        from config import (ALLOW_ONE_SHARE_ABOVE_ALLOCATION, MAX_TRADE_PCT_OF_CASH_RESERVE,
                            ONE_SHARE_MAX_PCT_OF_CASH, get_active_limits)
        from risk_manager import RiskManager
        stop_lock._redis().ping()   # ticker_lock runs unlocked without Redis; this must not
        with stop_lock.ticker_lock("__BUY_ROOM__", wait=60):
            rm = RiskManager(ibkr.get_client())
            # All reservations count toward cash, the own ticker's too (a
            # second buy of it within 5 minutes); the cap ignores the own
            # ticker since buying more of a name takes no new slot.
            reserved = _buy_reservations()
            limits = get_active_limits(rm.portfolio_value())
            cap = limits.get("max_concurrent_positions")
            if action == "OPEN" and cap is not None:
                held = {p.symbol for p in rm._client.get_all_positions()}
                taken = held | {r["ticker"] for r in reserved if r["ticker"] != ticker}
                if ticker not in taken and len(taken) >= cap:
                    return 0, f"position cap reached at execution ({len(taken)} of {cap} held or being bought)"
            cash_now = rm.cash()
            cash = max(cash_now - _unreflected(reserved, cash_now), 0)
            # The caps are exact against today's cash. The drift tolerance
            # applies to the price only: a buy sized at sized_at may still
            # count its shares at that price if the price has moved up by no
            # more than 8% since (professor M98: it used to widen the caps).
            cap_price = (sized_at if sized_at and price <= sized_at * _SIZING_DRIFT_TOLERANCE
                         else price)
            cap_price = min(cap_price, price)
            affordable = int(cash * MAX_TRADE_PCT_OF_CASH_RESERVE / cap_price)
            if (affordable < 1 and ALLOW_ONE_SHARE_ABOVE_ALLOCATION
                    and cap_price <= cash * ONE_SHARE_MAX_PCT_OF_CASH):
                affordable = 1
            if affordable < 1:
                return 0, "not enough cash at execution under the per-trade cash limits"
            if shares > affordable:
                log.warning(f"[{ticker}] {action} cut from {shares} to {affordable} shares: "
                            f"cash changed since sizing")
                shares = affordable
            _reserve_buy(ticker, shares * price, cash_now)
            return shares, None
    except Exception as e:
        return 0, f"cash/position check failed at execution ({str(e)[:100]})"


def _manual_buy_room(ticker: str, qty: float, price: float | None) -> str | None:
    """Cash check for a manual BUY (dashboard, !urgent). The size is the
    human's choice, so no per-trade cap; but it may not spend more than the
    cash left after buys still in flight, and it reserves its cost so
    automated buys sent meanwhile see it (professor M99). Returns a reason
    to block, or None. Fails closed, including without Redis."""
    if not price:
        return "no price to check cash against"
    try:
        import ibkr
        import stop_lock
        from risk_manager import RiskManager
        stop_lock._redis().ping()
        with stop_lock.ticker_lock("__BUY_ROOM__", wait=60):
            rm = RiskManager(ibkr.get_client())
            cash_now = rm.cash()
            cash = max(cash_now - _unreflected(_buy_reservations(), cash_now), 0)
            if qty * price > cash:
                return (f"not enough cash: {qty:g} x ${price:,.2f} is more than the cash left "
                        f"after buys in flight")
            _reserve_buy(ticker, qty * price, cash_now)
            return None
    except Exception as e:
        return f"cash check failed ({str(e)[:100]})"


_STOP_MIN_GAP_BELOW_FILL = 0.01
_MANUAL_FALLBACK_STOP_PCT = 0.08   # the flat fallback's widest band in calculate_stop


def _stop_anchored_to_fill(ticker: str, stop: float, sized_at: float | None,
                           fill: float | None) -> float:
    """The stop was set from the sizing price. If the fill came in lower (a
    pre-market price that faded by the open, review 5 #1) and left the stop
    at, above or within 1% of the fill, move it to the planned distance below
    the fill. A stop still safely below the fill keeps its level, so a
    structural stop at support isn't moved (28323dd review #2/#3)."""
    anchored = _anchored_stop(stop, sized_at, fill)
    if anchored != stop:
        log.warning(f"[{ticker}] Stop moved from ${stop:.2f} to ${anchored:.2f}: filled at "
                    f"${fill:.2f}, below the ${sized_at:.2f} sizing price")
    return anchored


def _anchored_stop(stop: float, sized_at: float | None, fill: float | None) -> float:
    """_stop_anchored_to_fill's rule, without the log line."""
    if not (sized_at and fill and 0 < stop < sized_at and fill < sized_at):
        return stop
    if stop < fill * (1 - _STOP_MIN_GAP_BELOW_FILL):
        return stop
    return round(min(stop, fill * stop / sized_at), 2)


def _risk_per_share(approval: dict, fill: float | None) -> tuple[float | None, float | None]:
    """(as sized, at the fill) per-share risk to the stop for a BUY, log-only
    (audit A1031-1053-1). The fill side uses the stop placed for the new
    shares (anchored to a lower fill), before an ADD merges stops."""
    risk_json = approval.get("risk_json") or {}
    try:
        stop = float(approval.get("stop_loss_price") or risk_json.get("stop_loss_price") or 0)
        sized_at = float(risk_json.get("price_at_sizing") or 0) or None
    except (TypeError, ValueError):
        return None, None
    if stop <= 0:
        return None, None
    planned = round(sized_at - stop, 4) if sized_at and sized_at > stop else None
    at_fill = round(float(fill) - _anchored_stop(stop, sized_at, float(fill)), 4) if fill else None
    return planned, at_fill


def _stale_sizing_qty_fields(qty: float, sized: float, fresh: float, stop: float,
                             fresh_stop: float, dollar_amount) -> dict:
    """At the fresh price: the % change in risk per share to the stop
    (fresh - fresh_stop) against the planned (sized - stop, the approval's
    stop), and the % difference
    from qty of two would-be qtys, whole shares:
      budget: the same realized risk dollars (qty x planned risk per share)
        at the fresh risk per share;
      capped: the smaller of that and the sizing dollar amount at the fresh
        price (risk_json.dollar_amount: the allocation, or qty x the sizing
        price where size_position's risk cap bound), as size_position takes
        the smaller of its allocation and risk share counts. None when the
        dollar amount is unknown.
    Which one is the right comparison is not decided here. All None when the
    stop is not below the sizing price or fresh_stop not below the fresh
    price. Raises on bad input."""
    import math
    out = {"risk_per_share_change_pct": None, "budget_qty_vs_actual_pct": None,
           "capped_qty_vs_actual_pct": None}
    if not (stop > 0 and fresh_stop > 0 and sized > stop and fresh > fresh_stop and qty > 0):
        return out
    planned, at_fresh = sized - stop, fresh - fresh_stop
    out["risk_per_share_change_pct"] = round((at_fresh / planned - 1) * 100, 3)
    budget = math.floor(qty * planned / at_fresh + 1e-9)
    out["budget_qty_vs_actual_pct"] = round((budget - qty) / qty * 100, 3)
    dollars = float(dollar_amount or 0)
    if dollars > 0 and math.isfinite(dollars):
        capped = min(budget, int(dollars / fresh))
        out["capped_qty_vs_actual_pct"] = round((capped - qty) / qty * 100, 3)
    return out


def _stale_sizing_drift_record(approval: dict, action: str, shares, price_at_sizing,
                               fresh_price, pq: dict | None, trigger: str | None = None,
                               gap_retry_attempt=None, price_retry_attempt=None) -> dict | None:
    """The stale-sizing drift record (record only; see
    _stale_sizing_drift_shadow), or None when the sizing price's source was
    known, fresh and not the daily-bar fallback, or a price is missing.

    Sizing source: risk_json.arrival (sizing_price_source,
    sizing_price_is_stale); its bar source from
    risk_json.price_source_buy.fresh_quote_source (crew's sizing quote,
    PRICE_SOURCE_BUY_SHADOW_ENABLED), else risk_json.arrival.
    sizing_price_quote_source. Fresh: the pre-order quote execution already
    read (pq). The qty fields (_stale_sizing_qty_fields) are given twice: at
    the approval's stop ("raw") and at the stop execution would place for a
    fill at the fresh price (_anchored_stop, as _risk_per_share does), which
    moves a stop left at or within 1% under a lower fill. trigger,
    gap_retry_attempt and price_retry_attempt are execute_approved's, since
    one approval can reach this step once per gap re-check. Percentages and
    flags only: no prices or share counts. Raises on bad input; the caller
    swallows it."""
    import math
    risk_json = approval.get("risk_json") or {}
    arr = risk_json.get("arrival") if isinstance(risk_json.get("arrival"), dict) else {}
    psb = (risk_json.get("price_source_buy")
           if isinstance(risk_json.get("price_source_buy"), dict) else {})
    src = arr.get("sizing_price_source")
    stale = arr.get("sizing_price_is_stale")
    bars = psb.get("fresh_quote_source") or arr.get("sizing_price_quote_source")
    reasons = []
    if src is None:
        reasons.append("unknown")
    if stale is True:
        reasons.append("stale")
    if bars == "daily_fallback":
        reasons.append("daily_fallback")
    sized, fresh = float(price_at_sizing or 0), float(fresh_price or 0)
    if not reasons or not (sized > 0 and fresh > 0 and math.isfinite(sized) and math.isfinite(fresh)):
        return None
    stop = float(approval.get("stop_loss_price") or risk_json.get("stop_loss_price") or 0)
    qty = float(shares or 0)
    rec = {"approval_id": approval.get("id"), "action": action, "trigger": trigger,
           "gap_retry_attempt": gap_retry_attempt, "price_retry_attempt": price_retry_attempt,
           "reasons": reasons, "sizing_price_source": src, "sizing_price_is_stale": stale,
           "sizing_price_quote_source": bars,
           "fresh_source": (pq or {}).get("price_source"),
           "fresh_age_min": (pq or {}).get("age_minutes"),
           "fresh_is_stale": (pq or {}).get("is_stale"),
           "drift_pct": round((fresh - sized) / sized * 100, 3),
           "stop_known": stop > 0, "stop_below_fresh": (fresh > stop) if stop > 0 else None,
           "stop_anchored": None, "mode": "shadow"}
    raw = _stale_sizing_qty_fields(qty, sized, fresh, stop, stop, risk_json.get("dollar_amount"))
    rec.update({f"{k}_raw": v for k, v in raw.items()})
    anchored_stop = _anchored_stop(stop, sized, fresh) if stop > 0 else stop
    rec["stop_anchored"] = (anchored_stop != stop) if stop > 0 else None
    rec.update(_stale_sizing_qty_fields(qty, sized, fresh, stop, anchored_stop,
                                        risk_json.get("dollar_amount")))
    return rec


def _stale_sizing_drift_shadow(ticker: str, approval: dict, action: str, shares,
                               price_at_sizing, fresh_price, pq: dict | None,
                               trigger: str | None = None, gap_retry_attempt=None,
                               price_retry_attempt=None) -> list | None:
    """Record only (config.STALE_SIZING_DRIFT_SHADOW_ENABLED): a BUY that
    passed the drift guard although its sizing price came from a stale or
    daily-bar-fallback quote, or from an unknown source, gets one queued
    activity row (stage stale_sizing_drift; _stale_sizing_drift_record):
    the sizing and fresh sources, the fresh quote's age, the signed drift,
    execute_approved's trigger and retry counts, and at the fresh price the
    % change in risk per share to the stop and the % difference from the
    approval's qty at this step (before the execution cash re-check) of the
    qty the same realized risk budget would buy and of that qty capped by
    the sizing dollar amount, at the approval's stop and at the anchored
    stop. The quote is the one execution already read: no broker call. The
    order, its qty, stop and timing are unchanged. Never raises.

    Returns the args for _queue_stale_sizing_yahoo when a row was queued
    (None otherwise): execute_approved publishes them from its finally,
    after the order call and everything after it, so no broker publish sits
    on the order path. seen_at in them is now, the quote-read time; the
    attempt numbers let a reader pair the two rows of one execution."""
    try:
        import config
        if not getattr(config, "STALE_SIZING_DRIFT_SHADOW_ENABLED", False):
            return
        rec = _stale_sizing_drift_record(approval, action, shares, price_at_sizing,
                                         fresh_price, pq, trigger, gap_retry_attempt,
                                         price_retry_attempt)
        if rec is None:
            return
        import db
        rec["env"] = db.TRADING_ENV
        db.log_activity_queued(
            "stale_sizing_drift", ticker,
            f"{action} sized on a {'/'.join(rec['reasons'])} price passed the drift guard "
            f"(drift {rec['drift_pct']:+.2f}%)", "neutral", rec)
        from datetime import datetime as _dt, timezone as _tz
        return [ticker, approval.get("id"), _dt.now(_tz.utc).isoformat(),
                float(price_at_sizing), float(fresh_price),
                (pq or {}).get("age_minutes"), (pq or {}).get("price_source"),
                gap_retry_attempt, price_retry_attempt]
    except Exception as e:
        try:
            log.warning(f"[{ticker}] stale sizing drift record not written: {type(e).__name__}")
        except Exception:
            pass
    return None


def _queue_stale_sizing_yahoo(args: list | None) -> None:
    """Record only: publish tasks.stale_sizing_yahoo_shadow (ops, expires
    600 s, through tasks.publish_bounded: one attempt, about
    config.BROKER_PUBLISH_TIMEOUT_S on a refused or silent broker, at most
    about 2 s on a slow one) with _stale_sizing_drift_shadow's args. The
    task compares Yahoo's 1-minute bar at the quote-read time with the
    sizing and fresh prices (the fresh IBKR bar is delayed data); join key
    approval_id. Called from execute_approved's finally, after the order.
    Never raises."""
    if not args:
        return
    try:
        from tasks import publish_bounded, stale_sizing_yahoo_shadow
        st = publish_bounded(stale_sizing_yahoo_shadow, args, queue="ops", expires=600)
        if st != "ok":
            log.info(f"[{args[0]}] stale sizing Yahoo shadow not queued: {st}")
    except Exception as e:
        try:
            log.debug(f"[{args[0]}] stale sizing Yahoo shadow not queued: {type(e).__name__}")
        except Exception:
            pass


def _log_skipped_sell(ticker: str, action: str, shares, approval: dict,
                      read_price: bool = True) -> None:
    """Log-only (audit A0903-4): a TRIM/EXIT decided while the market is
    closed is dropped, where a buy is deferred to the open. Record the
    decision and the price then, so the cost of not deferring sells can be
    measured against the next open before anything changes. Never raises."""
    try:
        import db
        import ibkr
        price = None
        # With the broker unreachable the read only burns get_ib's retries
        # under the ticker's lock to record None (audit 2026-12-06 05:23).
        if read_price:
            try:
                price = ibkr.get_latest_price(ticker)
            except Exception:
                price = None
        db.log_signal(ticker, "SELL_SKIPPED_CLOSED", 0.0,
                      f"{action} {shares} not sent: market closed; would defer to the open",
                      provenance={"approval_id": approval.get("id"), "action": action,
                                  "shares": shares, "conviction": approval.get("conviction"),
                                  "price_at_skip": price})
    except Exception as e:
        log.warning(f"[{ticker}] could not log the skipped sell: {e}")


def _send_wait_alert(text: str, attempt: int, ticker: str) -> None:
    """A WAITING notice goes out on the first check of a wait only; later
    checks of the same wait are logged (audit 2026-11-07 19:07 #7: one ANET
    order sent 3 WAITING notices, then ORDER ABORTED). The final result
    (executed, aborted, skipped) is still sent on its own. Never raises."""
    if attempt > 1:
        log.info(f"[{ticker}] waiting notice not re-sent (check {attempt}): {text.splitlines()[0]}")
        return
    try:
        import alerts as alert_module
        alert_module._send(text + "\nLater re-checks of this wait send no notice; the result is sent when it's known.")
    except Exception:
        pass


def _price_text(price) -> str | None:
    """"$12.34" for a usable price, else None: the stale-price alerts must
    not raise on a BUY that has no quote at all."""
    if price is None:
        return None
    try:
        return f"${float(price):.2f}"
    except (TypeError, ValueError):
        return None


class _SkipShadow(Exception):
    """_stale_buy_outcome: the live Yahoo check ran, so the shadow is not queued."""


def _stale_buy_outcome(ticker: str, approval: dict, action: str, pq: dict | None, price,
                       price_at_sizing, gap_retry_attempt: int, price_retry_attempt: int,
                       no_quote: str | None = None) -> bool:
    """execute_approved's BUY branch when its pre-order quote can't guard
    drift: a stale quote, no quote at all (no_quote="none"), or a quote check
    that raised (no_quote="error: <class>"). Queues the log-only Yahoo
    shadow, then re-checks on the bounded STALE_PRICE_* schedule and skips
    after the last check. Sends no order. price is the stale price shown in
    the alerts, None when there is none."""
    import alerts as alert_module
    from config import STALE_PRICE_MAX_RETRIES, STALE_PRICE_RETRY_MINUTES
    shown = _price_text(price)
    try:   # log-only: would a Yahoo quote have been fresh? (off the order path)
        import config as _cfg
        if getattr(_cfg, "STALE_QUOTE_FALLBACK_ENABLED", False):
            # The live check (_stale_quote_fallback) already read Yahoo and
            # queued its quote_fallback_used row with the same fields.
            raise _SkipShadow()
        from datetime import datetime as _dt, timezone as _tz
        from tasks import publish_bounded, stale_quote_fallback_shadow
        # A slow broker must not hold this path (m545): publish_bounded makes
        # one attempt with 0.5 s connect/socket timeouts, about 0.5 s on a
        # refused or silent broker and at most about 2 s on a slow one
        # (retry=False alone took about 6 s refused and over 60 s silent).
        st = publish_bounded(
            stale_quote_fallback_shadow,
            [ticker, approval.get("id"), price_retry_attempt,
             pq.get("age_minutes") if pq else None, _dt.now(_tz.utc).isoformat(),
             price_at_sizing, pq.get("price_source") if pq else no_quote],
            queue="ops", expires=600)
        if st != "ok":
            log.info(f"[{ticker}] quote fallback shadow not queued: {st}")
    except _SkipShadow:
        pass
    except Exception as e:
        log.debug(f"[{ticker}] quote fallback shadow not queued: {e}")
    if price_retry_attempt < STALE_PRICE_MAX_RETRIES:
        from datetime import datetime, timedelta, timezone
        eta = datetime.now(timezone.utc) + timedelta(minutes=STALE_PRICE_RETRY_MINUTES)
        log.warning(
            f"[{ticker}] Could not get a fresh price "
            f"(attempt {price_retry_attempt}/{STALE_PRICE_MAX_RETRIES}) — "
            f"re-checking at {eta.isoformat()} rather than risk an unguarded gap"
        )
        scheduled = False
        try:
            from tasks import retry_deferred_entry
            retry_deferred_entry.apply_async(
                args=[approval["id"], gap_retry_attempt, price_retry_attempt + 1],
                eta=eta, queue="ops",
            )
            scheduled = True
        except Exception as e:
            log.error(f"[{ticker}] Could not schedule stale-price re-check: {e}")
        seen = (f"Only a stale price ({shown}) was available" if shown
                else "No price could be read")
        _send_wait_alert(
            f"⏸️ WAITING FOR FRESH PRICE — {ticker}\n"
            f"{seen} "
            f"(check {price_retry_attempt}/{STALE_PRICE_MAX_RETRIES}) — IBKR's "
            f"intraday feed usually catches up within a few minutes of the open. "
            f"Will re-check in {STALE_PRICE_RETRY_MINUTES} min.",
            price_retry_attempt, ticker)
        if not scheduled:
            return _outcome("failed: stale price, re-check not scheduled")
        return _outcome("deferred: stale price, re-check scheduled")
    log.error(
        f"[{ticker}] Could not get a fresh price after "
        f"{STALE_PRICE_MAX_RETRIES} checks — giving up rather than "
        f"risk an unguarded gap"
    )
    try:
        still = f"still only a stale price ({shown})" if shown else "still no price"
        alert_module._send(
            f"⚠️ ORDER ABORTED — Price Unavailable\n"
            f"<b>{ticker}</b> {action}: {still} "
            f"after {STALE_PRICE_MAX_RETRIES} "
            f"checks over ~{STALE_PRICE_MAX_RETRIES * STALE_PRICE_RETRY_MINUTES} min "
            f"— can't rule out a large gap since this was sized. "
            f"Re-run analysis or check TWS."
        )
    except Exception:
        pass
    return _outcome("skipped: price still stale after retries")


# Each Yahoo read (_stale_quote_fallback) waits at most this long; a
# timeout is no fallback. It runs under the ticker's stop lock.
_STALE_QUOTE_FALLBACK_TIMEOUT_S = 8.0

# A deferred BUY retried at 09:30:00 reads Yahoo at about 09:30:10-15, when
# Yahoo may not have published the 09:30 bar yet (the last bar is then the
# 09:29 pre-market one, or none at all; _RTH_REREAD_REASONS). In that
# first minute only, _stale_quote_fallback waits until about 09:30:30 ET (earlier when the first
# read returned before 09:30:10, as the wait is capped; at least
# _RTH_REREAD_MIN_WAIT_S, at most _RTH_REREAD_MAX_WAIT_S) and reads once
# more, instead of taking the 3-minute stale re-check. Shadow rows: 1 of 2
# first reads at 09:30:12 had no regular-hours bar; every read from 09:33
# had one (limitations audit 2026-12-06 17:23 #3).
_RTH_REREAD_TARGET_S = 30
# The first-read rejects that mean "the 09:30 bar is not out yet": the last
# bar is the 09:29 pre-market one (bar_not_rth), or Yahoo returned no bar at
# all (no_price; the one first-minute miss in the shadow rows, QUBT 11-13).
_RTH_REREAD_REASONS = ("bar_not_rth", "no_price")
_RTH_REREAD_MIN_WAIT_S = 5
_RTH_REREAD_MAX_WAIT_S = 20


def _rth_reread_wait_s(now=None) -> float:
    """Seconds to wait before the one Yahoo re-read after a first-read
    reject in _RTH_REREAD_REASONS: 0 (no re-read) unless the New York time is a weekday 09:30:00 to
    09:30:59; otherwise the time to 09:30:30 clamped to
    [_RTH_REREAD_MIN_WAIT_S, _RTH_REREAD_MAX_WAIT_S]. Pure; never raises."""
    try:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        et = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
        if et.weekday() >= 5 or et.hour != 9 or et.minute != 30:
            return 0.0
        secs = et.second + et.microsecond / 1e6
        return float(min(_RTH_REREAD_MAX_WAIT_S,
                         max(_RTH_REREAD_MIN_WAIT_S, _RTH_REREAD_TARGET_S - secs)))
    except Exception:
        return 0.0


def _rth_reread_sleep(seconds: float) -> None:
    import time
    time.sleep(seconds)


def _fallback_row_gap_fields(gap) -> dict:
    """The quote_fallback_used row's Yahoo gap fields from the check's gap
    dict (quote_fallback.fallback_gap): yf_gap_pct and yf_retracement_pct as
    fractions, as in that dict and check_gap_confirmation's, and
    yf_rth_bars, the regular-hours bar count the rule read ("pending" is
    fewer than 10). None when not computed or no read ran. Never raises."""
    out = {"yf_gap_pct": None, "yf_retracement_pct": None, "yf_rth_bars": None}
    try:
        if isinstance(gap, dict):
            for key, src in (("yf_gap_pct", "gap_pct"), ("yf_retracement_pct", "retracement_pct")):
                v = gap.get(src)
                out[key] = round(float(v), 6) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
            n = gap.get("rth_bars")
            out["yf_rth_bars"] = int(n) if isinstance(n, int) and not isinstance(n, bool) else None
    except Exception:
        pass
    return out


def _fallback_row_sizing_fields(approval: dict) -> dict:
    """The quote_fallback_used row's sizing-price provenance, from the keys
    crew already writes into risk_json (no new read): risk_json.arrival's
    sizing_price_source, sizing_price_is_stale and sizing_price_age_s, and
    the sizing quote's own bars (sizing_price_quote_source: "1min" or
    "daily_fallback") from risk_json.price_source_buy.fresh_quote_source,
    else arrival's, as _stale_sizing_drift_record reads them. None when
    absent. Labels, a flag and an age only. Never raises."""
    out = {"sizing_price_source": None, "sizing_price_is_stale": None,
           "sizing_price_quote_source": None, "sizing_price_age_s": None}
    try:
        risk_json = (approval or {}).get("risk_json") or {}
        arr = risk_json.get("arrival") if isinstance(risk_json.get("arrival"), dict) else {}
        psb = (risk_json.get("price_source_buy")
               if isinstance(risk_json.get("price_source_buy"), dict) else {})
        out.update(sizing_price_source=arr.get("sizing_price_source"),
                   sizing_price_is_stale=arr.get("sizing_price_is_stale"),
                   sizing_price_quote_source=(psb.get("fresh_quote_source")
                                              or arr.get("sizing_price_quote_source")),
                   sizing_price_age_s=arr.get("sizing_price_age_s"))
    except Exception:
        pass
    return out


def _stale_quote_fallback(ticker: str, approval: dict, side: str, pq: dict | None,
                          price_at_sizing, no_quote: str | None = None) -> dict | None:
    """execute_approved's BUY, at each place it would take _stale_buy_outcome
    (a stale IBKR quote, none, or a quote check that raised): with config
    STALE_QUOTE_FALLBACK_ENABLED on and the market open, one bounded Yahoo
    read (quote_fallback.live_fallback_check), plus one re-read when the first
    is rejected "bar_not_rth" or "no_price" in the first minute after the open
    (_rth_reread_wait_s). Returns a get_priced_quote-
    shaped dict built from the Yahoo bar (price_source "yahoo_1m", is_stale
    False, plus "fallback": the check's record) when every rule passed, so
    the drift check and the rest of the BUY run on that price; None
    otherwise, and the caller takes _stale_buy_outcome as before. With the
    switch off, or for a SELL, returns None having read nothing. When the
    read ran, one activity row (stage quote_fallback_used, accepted True or
    False with the reason) is queued. Never raises."""
    try:
        import config
        if side != "BUY" or not getattr(config, "STALE_QUOTE_FALLBACK_ENABLED", False):
            return None
        from market_data import is_market_hours
        if is_market_hours():
            import quote_fallback
            max_age = getattr(config, "STALE_QUOTE_FALLBACK_MAX_AGE_MIN", None)
            rec = quote_fallback.live_fallback_check(
                ticker, price_at_sizing, max_age, timeout_s=_STALE_QUOTE_FALLBACK_TIMEOUT_S)
            first_reason = rec.get("reason")
            wait = _rth_reread_wait_s() if first_reason in _RTH_REREAD_REASONS else 0.0
            if wait > 0:
                first_bar_at = rec.get("bar_at")
                log.info(f"[{ticker}] Yahoo 09:30 bar not out yet; re-reading in {wait:.0f}s")
                _rth_reread_sleep(wait)
                rec = quote_fallback.live_fallback_check(
                    ticker, price_at_sizing, max_age, timeout_s=_STALE_QUOTE_FALLBACK_TIMEOUT_S)
                rec["rth_reread"] = {"wait_s": round(wait, 1), "first_reason": first_reason,
                                     "first_bar_at": first_bar_at}
        else:
            rec = {"accepted": False, "reason": "market_closed", "source": "yahoo_1m"}
    except Exception as e:
        log.warning(f"[{ticker}] quote fallback check raised ({type(e).__name__}); not used")
        return None
    accepted = rec.get("accepted") is True
    try:
        import db
        extra = {"approval_id": approval.get("id"), "accepted": accepted,
                 "reason": rec.get("reason"), "yf_source": rec.get("source"),
                 "yf_price": rec.get("price"), "yf_bar_at": rec.get("bar_at"),
                 "yf_age_min": rec.get("age_min"), "bar_in_rth": rec.get("in_rth"),
                 "max_age_min": rec.get("max_age_min"), "price_at_sizing": price_at_sizing,
                 "drift_pct": rec.get("drift_pct"),
                 "would_pass_drift": rec.get("would_pass_drift"),
                 "yf_gap_status": rec.get("gap_status"), "error": rec.get("error"),
                 "ibkr_price_source": (pq or {}).get("price_source") if pq else no_quote,
                 "ibkr_age_min": (pq or {}).get("age_minutes"),
                 "rth_reread": rec.get("rth_reread")}
        extra.update(_fallback_row_gap_fields(rec.get("gap")))
        extra.update(_fallback_row_sizing_fields(approval))
        # A NaN or inf (yfinance can return a NaN bar) would make jsonb
        # reject the whole row: store None for those values instead.
        import math
        extra = {k: (None if isinstance(v, float) and not math.isfinite(v) else v)
                 for k, v in extra.items()}
        db.log_activity_queued(
            "quote_fallback_used", ticker,
            f"BUY {ticker}: Yahoo quote fallback " +
            ("used" if accepted else f"not used ({rec.get('reason')})"),
            "neutral", extra)
    except Exception as e:
        log.warning(f"[{ticker}] quote fallback record failed: {type(e).__name__}")
    if not accepted:
        log.info(f"[{ticker}] Yahoo quote fallback not used: {rec.get('reason')}")
        return None
    try:
        from datetime import datetime, timezone
        bar = datetime.fromisoformat(rec["bar_at"])
        bar_utc = bar.astimezone(timezone.utc) if bar.tzinfo is not None else None
        out = {"price": float(rec["price"]), "is_stale": False, "age_minutes": rec.get("age_min"),
               "market_open": True, "price_source": rec.get("source") or "yahoo_1m",
               "bar_time": bar.replace(tzinfo=None),   # wall-clock label, as get_priced_quote
               "bar_time_utc": bar_utc, "fallback": rec}
    except Exception as e:
        log.warning(f"[{ticker}] quote fallback result unusable ({type(e).__name__}); not used")
        return None
    log.warning(f"[{ticker}] IBKR quote stale/missing; using the Yahoo 1-min quote "
                f"${out['price']:.2f} (bar {rec.get('bar_at')}, {rec.get('age_min')} min old, "
                f"gap {rec.get('gap_status')})")
    return out


def _gap_with_yahoo_fallback(ticker: str, yf_quote: dict) -> dict:
    """The opening-gap check for a BUY running on a Yahoo fallback quote
    (_stale_quote_fallback): IBKR's market_data.check_gap_confirmation
    first; a readable IBKR verdict (no_gap, confirmed, pending, failed)
    governs as always. When it is "unreadable" or raises (IBKR has no
    intraday bars yet: the reason the fallback was used), the Yahoo gap
    gap dict the fallback recorded (quote_fallback.fallback_gap, same fields)
    stands in for this order only when its status is in LIVE_GAP_USABLE, so
    the gap section proceeds, waits (pending) or aborts a fade (failed) on
    it exactly as on IBKR's; otherwise "unreadable" stays. Never raises."""
    try:
        from market_data import check_gap_confirmation
        gap = check_gap_confirmation(ticker)
        # "no_gap" with no gap_pct is check_gap_confirmation's answer when
        # IBKR's 1-min request returned only the previous session: no bars
        # today, the same reason the quote was stale. Not a verdict.
        prior_session_only = gap.get("status") == "no_gap" and gap.get("gap_pct") is None
        if gap.get("status") != "unreadable" and not prior_session_only:
            return gap
        why = "previous session only" if prior_session_only else "unreadable"
    except Exception as e:
        why = f"raised {type(e).__name__}"
    import quote_fallback
    yf_gap = ((yf_quote or {}).get("fallback") or {}).get("gap")
    status = yf_gap.get("status") if isinstance(yf_gap, dict) else None
    if status not in quote_fallback.LIVE_GAP_USABLE:
        return {"status": "unreadable"}
    log.warning(f"[{ticker}] IBKR gap check {why}; using the Yahoo gap status {status!r}")
    return {**yf_gap, "source": "yahoo_1m"}


def _drawdown_blocked_text(ticker: str, action: str, latch: dict | None) -> str:
    """ORDER BLOCKED for a drawdown halt. An already-set halt (empty latch)
    gets the usual text. When this buy's check latched the halt (latch
    filled by is_halted), the alert leads with the halt and carries its
    numbers and notes, instead of a second alert. Percentages only."""
    if not latch:
        return (f"🛑 ORDER BLOCKED — Drawdown Halt\n"
                f"<b>{ticker}</b> {action} order was approved but cannot execute.\n"
                f"Portfolio drawdown limit is active. No new BUY entries allowed.\n"
                f"Review and reset the halt flag when drawdown is resolved.")
    text = f"🚨 <b>TRADING HALTED — DRAWDOWN LIMIT</b> · ORDER BLOCKED — {ticker}\n"
    try:
        from config import TRADING_ENV
        text += (f"Drawdown: -{float(latch['drawdown_pct']):.1%} from the high-water mark "
                 f"(limit {float(latch['limit_pct']):.0%}). This buy's check latched the halt "
                 f"({TRADING_ENV}, per-buy check).\n")
    except Exception:
        text += "This buy's check latched the halt (per-buy check).\n"
    text += (f"<b>{ticker}</b> {action} order was approved but not sent. No new buys.\n"
             f"Sells and stops are unaffected. /resume clears the flag, but each buy "
             f"re-checks and halts again while the drawdown is at or past the limit.")
    if latch.get("saved") is not True:
        text += ("\n⚠️ The halt flag could not be confirmed saved; check /status and send "
                 "/halt if it isn't set.")
    return text


def tasks_cap_hours():
    """tasks.DEFERRED_ENTRY_MAX_AGE_HOURS for alert text; '16' if unreadable."""
    try:
        import tasks
        return tasks.DEFERRED_ENTRY_MAX_AGE_HOURS
    except Exception:
        return 16


def _deferral_path(approval: dict, eta) -> tuple[str | None, float | None]:
    """Which path a market-closed deferral will take at eta (limitations
    audit 2026-12-03 17:23 #1, roadmap 04gs): tasks.retry_deferred_entry
    expires an approval older than DEFERRED_ENTRY_MAX_AGE_HOURS and, unless
    STALE_ENTRY_EXPIRE_ONLY, queues a fresh 72B analysis instead of the
    drift/gap retry. Returns (path, age in hours at eta): "retry",
    "reanalyse", "expire_only", or (None, None) when it can't be told.
    Wording only: nothing reads it to decide. Never raises."""
    try:
        from datetime import datetime, timezone
        import tasks
        from config import STALE_ENTRY_EXPIRE_ONLY
        ts = approval.get("timestamp")
        if not isinstance(ts, datetime) or not isinstance(eta, datetime):
            return None, None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age_at_eta = (eta - ts).total_seconds() / 3600
        if age_at_eta <= tasks.DEFERRED_ENTRY_MAX_AGE_HOURS:
            return "retry", age_at_eta
        return ("expire_only" if STALE_ENTRY_EXPIRE_ONLY else "reanalyse"), age_at_eta
    except Exception:
        return None, None


def _broker_unreachable(approval: dict, trigger: str, conn_err) -> bool:
    """execute_approved's outcome when the pre-flight broker connect fails
    (limitations audit 2026-12-06 03:23 #3). Outside market hours the order
    would not have been sent anyway, so it takes the same path as with a
    broker: an OPEN/ADD is deferred to the next open (the retry runs the
    whole of execute_approved again, halt check included), a TRIM/EXIT is
    the closed-market skip. In market hours no order is sent; a TRIM/EXIT
    is held for one retry, stop left in place. Never raises."""
    import db
    ticker, action = approval.get("ticker"), approval.get("action")
    risk_json = approval.get("risk_json") or {}
    try:
        import alerts as alert_module
    except Exception:
        alert_module = None

    def send(text):
        try:
            if alert_module is not None:
                alert_module._send(text)
        except Exception:
            pass

    try:
        from market_data import is_market_hours, next_market_open
        market_open = is_market_hours()
    except Exception:
        market_open = True          # unknown: the in-hours path (no order, no deferral)
    if not market_open and action in ("OPEN", "ADD"):
        try:
            from datetime import datetime as _dt
            from tasks import retry_deferred_entry
            eta = next_market_open()
            if not isinstance(eta, _dt):
                raise TypeError(type(eta).__name__)
            retry_deferred_entry.apply_async(args=[approval["id"]], eta=eta, queue="ops")
            try:
                path, age = _deferral_path(approval, eta)
            except Exception:
                path, age = None, None
            if path in ("reanalyse", "expire_only"):
                nxt = (f"At the next open it will be {age:.1f}h old, past the {tasks_cap_hours()}h "
                       f"limit, so it will be expired"
                       f"{' and the ticker re-analysed' if path == 'reanalyse' else ''} instead of filled.")
            else:
                nxt = "It will be retried at the next open with a fresh price, drift and halt check."
            send(f"⏸️ ORDER DEFERRED — Market Closed\n<b>{ticker}</b> {action} was approved while "
                 f"the market is closed (and the broker is not connected). Not submitting now. {nxt}")
            return _outcome("deferred: market closed, retry scheduled for the open (broker unreachable now)")
        except Exception as e:
            log.error(f"[{ticker}] {action}: broker unreachable and market-open retry not scheduled: {e}")
    if not market_open and action in ("TRIM", "EXIT"):
        send(f"⏸️ {action} NOT SENT — <b>{ticker}</b>\nThe market is closed (and the broker is not "
             f"connected). The protective stop is unchanged; the next analysis during market "
             f"hours can repeat the {action}.")
        _log_skipped_sell(ticker, action, risk_json.get("shares_initial", 0), approval,
                          read_price=False)
        return _outcome("skipped: market closed, sell not sent (stop kept)")
    if market_open and action in ("TRIM", "EXIT"):
        _schedule_held_sell_retry(approval, trigger)
        send(f"⚠️ {action} NOT SENT — <b>{ticker}</b>\nThe broker is not connected ({conn_err}). "
             f"No order was sent and the stop is left in place. One retry in about 5 min. Check TWS.")
        return _outcome(f"{db.HELD_SELL_BROKER_PREFIX}, sell not sent (stop left in place)")
    send(f"⚠️ IBKR CONNECTION FAILED\nNo order was sent for <b>{ticker}</b> {action}.\n"
         f"Error: {conn_err}\nThe approval is not retried; a new verdict will route again.")
    return _outcome("failed: IBKR unreachable")



# The whole execution holds the ticker's stop lock: a SELL cancels the stop,
# sells and re-places it; a BUY places the first stop (stop_lock).
@locked_by_ticker(lambda approval, *a, **k: approval["ticker"],
                  on_busy=lambda: _outcome("skipped: another stop change held the ticker"))
def execute_approved(
    approval: dict, trigger: str = "telegram",
    gap_retry_attempt: int = 1, price_retry_attempt: int = 1,
) -> bool:
    """
    Submit the approved order to IBKR via TWS, log the trade and stop.

    trigger names how this fired, for the trades.reason audit trail
    (_TRIGGER_LABELS): "auto" for the crew.py pipeline (no human ever saw
    this), "telegram" for an actual Approve-button tap, "auto_retry" for
    tasks.retry_deferred_entry and "held_sell_retry" for tasks.retry_held_sell.
    The one behavior difference: a held_sell_retry that is held again is not
    re-scheduled (_schedule_held_sell_retry).

    gap_retry_attempt counts opening-gap-confirmation re-checks (see the
    gap-confirmation block below and tasks.retry_deferred_entry).
    price_retry_attempt counts stale-price re-checks (see the price-
    freshness block below) -- a separate counter, since a BUY can hit either
    gate independently of the other. Both are distinct from the
    market-hours-closed retry, which always starts fresh attempt counts of 1.

    Returns True on success; on False, last_outcome_reason() says why.
    """
    _OUTCOME.reason = None
    ticker    = approval["ticker"]
    action    = approval["action"]
    risk_json = approval.get("risk_json") or {}
    entry_ref = None   # an OPEN/ADD's price references at submit (record only)
    sell_quote = None  # a TRIM/EXIT's pre-submit quote, recorded from the finally
    fill_stamp = None  # a fill write's deferred completeness stamp (_flush_fill_stamp)
    stale_yahoo_args = None   # published from the finally, after the order (record only)

    # Pre-flight: verify IBKR is reachable before touching the market
    try:
        import ibkr as _ibkr_check
        _ibkr_check.get_ib()  # retries 3× internally
    except Exception as conn_err:
        log.error(f"[{ticker}] IBKR not connected — cannot execute order: {conn_err}")
        return _broker_unreachable(approval, trigger, conn_err)

    try:
        import ibkr
        import tasks
        import db
        import alerts as alert_module

        shares = risk_json.get("shares_initial", 0)
        if shares <= 0:
            log.error(f"[{ticker}] No shares_initial in risk_json — cannot execute")
            return _outcome("failed: no shares_initial in risk_json")

        # Drawdown halt — block new BUY entries if portfolio is in drawdown
        if action in ("OPEN", "ADD"):
            # One alert for a buy this check blocks: is_halted's own latch
            # alert is skipped and its numbers go into ORDER BLOCKED below
            # (or into the failure alert, if the check latched and then broke).
            latch: dict = {}
            try:
                from risk_manager import RiskManager
                rm = RiskManager(ibkr.get_client())
                if rm.is_halted(alert=False, latch_out=latch):
                    if getattr(rm, "halt_unknown", False) is True:
                        log.error(f"[{ticker}] Order blocked — halt state or account value unreadable")
                        alert_module._send(
                            f"🛑 ORDER BLOCKED — halt check unreadable\n"
                            f"<b>{ticker}</b> {action} was approved but not sent: the halt state or "
                            f"the account value couldn't be read safely. No halt is set; "
                            f"nothing to reset. Sells and stops are unaffected."
                        )
                        return _outcome("blocked: halt check unreadable")
                    log.error(f"[{ticker}] Order blocked — portfolio drawdown halt active")
                    alert_module._send(_drawdown_blocked_text(ticker, action, latch))
                    return _outcome("blocked: drawdown halt active")
            except Exception as halt_err:
                # Fail closed: an unchecked halt must not let a buy through
                # (A1031-1053-2). It ends FAILED; only a manual retry re-runs it.
                log.warning(f"[{ticker}] Drawdown halt check failed: {halt_err} — blocking")
                try:
                    alert_module._send(
                        _drawdown_blocked_text(ticker, action, latch) if latch else
                        f"🛑 ORDER BLOCKED — halt check failed\n"
                        f"<b>{ticker}</b> {action} was approved but not sent: the drawdown halt "
                        f"check errored. No halt is set. Sells and stops are unaffected."
                    )
                except Exception:
                    pass
                return _outcome("blocked: halt check failed")

        if action in ("OPEN", "ADD"):
            side = "BUY"
            # New-entry orders only, gated on market hours -- found
            # 2026-07-26: an auto-executed ADD submitted a DAY market BUY
            # while the market was closed (Sunday evening). IBKR doesn't
            # reject that, it queues the order for the next session
            # (warning 399), so it sat live at the broker while our own
            # 30s fill-wait declared the trade FAILED with nothing
            # recorded -- an orphaned, unprotected order that would have
            # tried to fill at next open with no stop and no trade log
            # entry. A stale, hours-old recommendation shouldn't silently
            # execute at whatever price next open brings anyway; the
            # analyst should re-run fresh when the market's actually open.
            # Risk-reducing SELLs (TRIM/EXIT) are deliberately NOT gated
            # here -- ibkr.place_market_order's own market-closed check is
            # the backstop for those, since blocking a protective sell
            # outright would go against the "never abort a risk-reducing
            # order" principle elsewhere in this file.
            # Fail closed: no error in this block lets the order through. An
            # errored check places no order (it isn't known that the market is
            # open); once a retry is scheduled, the deferral stands whatever
            # fails after it, so the order isn't placed now and again at the open.
            try:
                from market_data import is_market_hours, next_market_open
                market_open = is_market_hours()
            except Exception as e:
                log.error(f"[{ticker}] {action} not sent — market-hours check errored: {e}")
                try:
                    alert_module._send(
                        f"🛑 ORDER NOT SENT — market-hours check errored\n"
                        f"<b>{ticker}</b> {action} was approved but not sent: the market-hours "
                        f"check errored, so it isn't known whether the market is open. "
                        f"No retry is scheduled. Sells and stops are unaffected.\n"
                        f"The approval is not retried; a new verdict will route again."
                    )
                except Exception:
                    pass
                return _outcome("failed: market-hours check errored")
            if not market_open:
                try:
                    # Aliased: execute_approved imports datetime locally further
                    # down, so the bare name would be unbound here.
                    from datetime import datetime as _mh_datetime
                    eta = next_market_open()
                    if not isinstance(eta, _mh_datetime):
                        raise TypeError(f"next_market_open returned {type(eta).__name__}")
                except Exception as e:
                    log.error(f"[{ticker}] {action} not sent — market is closed and the next "
                              f"open couldn't be found, so no retry is scheduled: {e}")
                    try:
                        alert_module._send(
                            f"🛑 ORDER NOT SENT — market closed, no retry scheduled\n"
                            f"<b>{ticker}</b> {action} was approved but the market is closed, "
                            f"and the next open couldn't be worked out, so no market-open retry "
                            f"is scheduled. Sells and stops are unaffected.\n"
                            f"The approval is not retried; a new verdict will route again."
                        )
                    except Exception:
                        pass
                    return _outcome("failed: market closed, market-open retry not scheduled")
                path, age_at_eta = _deferral_path(approval, eta)
                log.warning(f"[{ticker}] {action} blocked — market is closed, "
                            f"not submitting a new entry order; retry scheduled for "
                            f"{eta.isoformat()} (path at the open: {path or 'unknown'}"
                            f"{f', {age_at_eta:.1f}h old' if age_at_eta is not None else ''})")
                scheduled = False
                try:
                    from tasks import retry_deferred_entry
                    retry_deferred_entry.apply_async(
                        args=[approval["id"]], eta=eta, queue="ops",
                    )
                    scheduled = True
                except Exception as e:
                    log.error(f"[{ticker}] Could not schedule market-open retry "
                              f"for approval #{approval.get('id')}: {e}")
                try:
                    from zoneinfo import ZoneInfo
                    eta_et = eta.astimezone(ZoneInfo("America/New_York"))
                    when = eta_et.strftime('%a %I:%M %p ET')
                    if path == "reanalyse":
                        nxt = (f"At the next open ({when}) it will be {age_at_eta:.1f}h old, past "
                               f"the {tasks_cap_hours()}h limit, so it will be expired and the "
                               f"ticker re-analysed from scratch instead of filled.")
                    elif path == "expire_only":
                        nxt = (f"At the next open ({when}) it will be {age_at_eta:.1f}h old, past "
                               f"the {tasks_cap_hours()}h limit, so it will be expired without "
                               f"a re-analysis.")
                    elif path == "retry":
                        nxt = (f"Will retry automatically at the next open ({when}) with a "
                               f"fresh price/drift check.")
                    else:
                        nxt = (f"At the next open ({when}) it will be retried with a fresh "
                               f"price/drift check or, if it is past the {tasks_cap_hours()}h "
                               f"age limit by then, expired and re-analysed.")
                    alert_module._send(
                        f"⏸️ ORDER DEFERRED — Market Closed\n"
                        f"<b>{ticker}</b> {action} was approved but the market is closed.\n"
                        f"Not submitting now — a stale recommendation shouldn't fill blind. "
                        f"{nxt}"
                    )
                except Exception as e:
                    log.warning(f"[{ticker}] Market-closed deferral alert failed: {e}")
                if not scheduled:
                    return _outcome("failed: market closed, market-open retry not scheduled")
                return _outcome("deferred: market closed, retry scheduled for the open")
        elif action in ("TRIM", "EXIT"):
            side = "SELL"
            # Clamp to what we actually hold — a TRIM sized larger than the
            # position must never flip the account short.
            try:
                qty   = ibkr.get_client().get_open_position(ticker).qty
                owned = round(abs(float(qty)), 4)
            except Exception:
                owned = 0.0
            if owned <= 0:
                # The portfolio cache raises both for "not held" and for a
                # failed or empty read (just after a reconnect it can be
                # empty). Ask the pushed position read before giving up, and
                # hold the sale for one retry when that can't be read either
                # (limitations audit 2026-12-05 23:23 #2).
                from market_data import is_market_hours as _imh
                try:
                    _open = _imh()
                except Exception:
                    _open = True     # on purpose: hold the sale (in-hours path), never skip it as closed
                if not _open:
                    # Off-hours the sale is skipped whatever the position read
                    # says: record and word it as the closed-market skip below,
                    # not as an unreadable position (audit 2026-12-06 01:23 #2).
                    log.warning(f"[{ticker}] {action} not sent: market closed; stop left in place")
                    try:
                        alert_module._send(
                            f"⏸️ {action} NOT SENT — <b>{ticker}</b>\n"
                            f"The market is closed, so the sell order would be cancelled unfilled. "
                            f"The protective stop is unchanged; the next analysis during market "
                            f"hours can repeat the {action}."
                        )
                    except Exception:
                        pass
                    _log_skipped_sell(ticker, action, shares, approval)
                    return _outcome("skipped: market closed, sell not sent (stop kept)")
                pushed_owned = _pushed_shares_held(ticker)
                try:
                    _has_record = db.get_position_stop(ticker, strict=True) is not None
                except Exception:
                    _has_record = True       # record unknown: check the broker afresh
                if pushed_owned is not None and pushed_owned <= 0 and _has_record:
                    # Both reads say nothing is held but a stop record says
                    # otherwise: ask a fresh reqPositions once, as reconcile
                    # does before it trusts "gone" (audit 2026-12-06 01:23 #3).
                    try:
                        fresh = ibkr.get_fresh_stock_positions(timeout=5, reconnect=False)
                        # Signed: a short stays negative and is "no position" below.
                        pushed_owned = round(float(fresh.get(ticker, 0) or 0), 4)
                        log.warning(f"[{ticker}] {action}: both position reads were 0 with a stop "
                                    f"record; the fresh read shows {pushed_owned:g}")
                    except Exception as e:
                        log.warning(f"[{ticker}] {action}: fresh position read failed ({type(e).__name__})")
                        pushed_owned = None
                if pushed_owned is not None and pushed_owned > 0 and action == "EXIT":
                    # An EXIT sells the whole position and its post-fill check
                    # uses the pushed read too, so that count is safe to use.
                    log.warning(f"[{ticker}] EXIT: the portfolio cache shows no position, the pushed "
                                f"position read shows {pushed_owned:g} shares; using that")
                    owned = pushed_owned
                elif pushed_owned is None or pushed_owned > 0:
                    # Unreadable, or a TRIM whose remainder's stop would be sized
                    # from the same empty cache: hold it, stop left in place, and
                    # retry once in market hours (review of 2232d91f).
                    why = "could not be read" if pushed_owned is None else "is missing from the portfolio cache"
                    log.error(f"[{ticker}] {action} not sent: position {why}; stop left in place")
                    _schedule_held_sell_retry(approval, trigger)
                    retry_note = " One retry in about 5 min."
                    try:
                        alert_module._send(
                            f"⚠️ {action} NOT SENT — <b>{ticker}</b>\n"
                            f"The broker position {why}, so the sell was held and the stop left "
                            f"in place.{retry_note} Check TWS."
                        )
                    except Exception:
                        pass
                    return _outcome(f"{db.HELD_SELL_POSITION_PREFIX}, sell not sent (stop left in place)")
            if owned <= 0:
                log.error(f"[{ticker}] {action} requested but no position found")
                return _outcome("failed: no position to sell")
            if action == "EXIT":
                # The cache lags a fill by minutes: an ADD just filled is
                # missing from it. Sell the larger of the cache and the pushed
                # position read; a failed read leaves the cache's count.
                pushed_owned = _pushed_shares_held(ticker)
                if pushed_owned is not None and pushed_owned > owned + 1e-6:
                    log.warning(f"[{ticker}] EXIT: the pushed position read shows {pushed_owned:g} "
                                f"shares (cache {owned:g}); selling that count")
                    owned = pushed_owned
            shares = owned if action == "EXIT" else min(shares, owned)
            # A sale the trim/exit rule routed (agents/trim_exit.py): its
            # switches, the exemption list, its context, the shares a TRIM
            # leaves and whether a one-share EXIT is still one share are
            # checked again before the stop is touched. A failed check is a
            # skip too.
            if risk_json.get("trim_exit"):
                try:
                    from agents import trim_exit
                    rule_block = trim_exit.execution_block(ticker, action, shares, owned,
                                                           risk_json["trim_exit"])
                except Exception as e:
                    rule_block = f"recheck failed ({type(e).__name__})"
                if rule_block:
                    log.warning(f"[{ticker}] {action} not sent: trim/exit rule {rule_block}; "
                                f"stop left in place")
                    return _outcome(f"skipped: trim/exit rule {rule_block} (stop kept)")
            # Outside regular hours ibkr.place_market_order cancels the DAY
            # order anyway, but the stop was already gone and was never put
            # back, so the position sat unprotected into the open (limitations
            # audit 20:53, A2053-3). Don't touch the stop or send the order:
            # same outcome for the sale, stop kept.
            from market_data import is_market_hours
            if not is_market_hours():
                log.warning(f"[{ticker}] {action} not sent: market closed; stop left in place")
                try:
                    alert_module._send(
                        f"⏸️ {action} NOT SENT — <b>{ticker}</b>\n"
                        f"The market is closed, so the sell order would be cancelled unfilled. "
                        f"The protective stop is unchanged; the next analysis during market "
                        f"hours can repeat the {action}."
                    )
                except Exception:
                    pass
                _log_skipped_sell(ticker, action, shares, approval)
                return _outcome("skipped: market closed, sell not sent (stop kept)")
            # NOTE: broker stops are cancelled AFTER the drift check below —
            # cancelling first meant a drift abort left the position both
            # unsold and unprotected.
        else:
            log.info(f"[{ticker}] Action {action} does not require order submission")
            return True

        # Price freshness check — reject if market moved >8% since sizing.
        # Uses the staleness-aware quote so a last-RTH price hours after the
        # close can't masquerade as "no drift".
        price_at_sizing = risk_json.get("price_at_sizing")
        current_price_pre = None
        pq = None
        stale_buy_entered = False   # the BUY stale branch below ran (never enter it twice)
        yf_quote = None   # a BUY's Yahoo quote in place of a stale IBKR one (_stale_quote_fallback)
        try:
            from market_data import get_priced_quote
            pq = get_priced_quote(ticker)
            if pq and pq["is_stale"] and side == "BUY":
                # Incident 2026-07-29 (TER): right at the open, IBKR's
                # intraday 1-min bars aren't populated yet ("HMDS query
                # returned no data"), so get_priced_quote falls back to a
                # daily-bar close that can be many hours old. The staleness
                # was correctly detected and logged/alerted below, but the
                # drift check still used that stale price for the
                # comparison -- against a price_at_sizing computed from the
                # same pre-gap close, so it looked like ~0% drift and six
                # queued market-open retries all bought straight into a
                # ~13% earnings gap with the guard never firing. Give the
                # intraday feed a few seconds to catch up (it usually does)
                # before treating the price as unusable for a BUY.
                import time as _time
                for _ in range(3):
                    _time.sleep(3)
                    # A None on a re-check keeps the last quote: replacing it
                    # with None skipped the stale abort and the drift check.
                    pq = get_priced_quote(ticker) or pq
                    if pq and not pq["is_stale"]:
                        break
            if pq is None and side == "BUY":
                # No 1-min or daily bar at all: the ageless latest price
                # can't rule out a gap since sizing either, so a BUY takes
                # the stale branch (bounded re-check, then skip). A SELL
                # goes on as below.
                log.warning(f"[{ticker}] No priced quote for the BUY; treated as stale")
                # Off by default (config STALE_QUOTE_FALLBACK_ENABLED): None.
                yf_quote = _stale_quote_fallback(ticker, approval, side, None, price_at_sizing,
                                                 no_quote="none")
                if yf_quote is None:
                    stale_buy_entered = True
                    return _stale_buy_outcome(ticker, approval, action, None, None, price_at_sizing,
                                              gap_retry_attempt, price_retry_attempt, no_quote="none")
                pq = yf_quote   # fresh, so the stale branch below is not taken
            if pq is None:
                # No 1-min or daily bar at all: use the latest price, as on
                # an exception below, so the drift check still runs.
                log.warning(f"[{ticker}] No priced quote for the {side}; drift check uses the latest price")
                current_price_pre = ibkr.get_latest_price(ticker)
            if pq:
                current_price_pre = pq["price"]
                if pq["is_stale"]:
                    log.warning(
                        f"[{ticker}] Price is STALE (age={pq['age_minutes']}min, "
                        f"market_open={pq['market_open']}, "
                        f"source={pq.get('price_source')}) — drift check unreliable"
                    )
                    if side == "BUY":
                        # A stale price can't rule out a large gap since
                        # sizing -- proceeding would compare a stale price
                        # to itself and silently defeat the drift guard
                        # (exactly what let TER's six retries chase a 13%
                        # gap). Abort rather than buy blind; sells are
                        # unaffected -- a risk-reducing order already
                        # proceeds through drift by design (see below).
                        #
                        # Incident 2026-07-30/31: this used to just abort
                        # for good here, with no retry at all -- unlike the
                        # market-hours-closed gate and the gap-confirmation
                        # gate below, both of which reschedule themselves.
                        # IBKR's HMDS intraday-bar service reliably has no
                        # data for the first few minutes after the open, so
                        # this fired (and permanently killed) 5 conviction
                        # 7-8 approvals on 2026-07-31 alone, every one of
                        # them a data feed catching up, not a real problem.
                        # Now retries on the same bounded, ever-later-eta
                        # shape as GAP_CONFIRMATION_* instead of giving up
                        # on the first miss.
                        #
                        # Off by default (config STALE_QUOTE_FALLBACK_ENABLED):
                        # a Yahoo 1-min quote that passes every rule stands in
                        # for the stale one; else the stale branch as before.
                        yf_quote = _stale_quote_fallback(ticker, approval, side, pq,
                                                         price_at_sizing)
                        if yf_quote is None:
                            stale_buy_entered = True
                            return _stale_buy_outcome(ticker, approval, action, pq,
                                                      current_price_pre, price_at_sizing,
                                                      gap_retry_attempt, price_retry_attempt)
                        pq, current_price_pre = yf_quote, yf_quote["price"]
                    if yf_quote is None:
                        try:
                            alert_module._send(
                                f"⚠️ STALE PRICE — {ticker}\n"
                                f"Latest price ${current_price_pre:.2f} is from a stale bar "
                                f"(market open: {pq['market_open']}). "
                                f"Order will proceed but verify the price in TWS."
                            )
                        except Exception:
                            pass
        except Exception as e:
            if side == "BUY":
                # The check raised: a BUY takes the stale branch rather than
                # proceed on the ageless latest price; one that raised inside
                # that branch fails without an order (its re-check may
                # already be queued, so it is not entered twice).
                if stale_buy_entered:
                    log.error(f"[{ticker}] Stale-price branch raised ({type(e).__name__}); "
                              f"{action} not sent")
                    return _outcome("failed: stale-price check raised")
                log.warning(f"[{ticker}] Price freshness check raised ({type(e).__name__}); "
                            f"BUY treated as stale")
                # Off by default (config STALE_QUOTE_FALLBACK_ENABLED): None.
                yf_quote = _stale_quote_fallback(ticker, approval, side, None, price_at_sizing,
                                                 no_quote=f"error: {type(e).__name__}")
                if yf_quote is None:
                    try:
                        return _stale_buy_outcome(ticker, approval, action, None, None,
                                                  price_at_sizing, gap_retry_attempt,
                                                  price_retry_attempt,
                                                  no_quote=f"error: {type(e).__name__}")
                    except Exception as e2:
                        log.error(f"[{ticker}] Stale-price branch raised ({type(e2).__name__}); "
                                  f"{action} not sent")
                        return _outcome("failed: stale-price check raised")
                pq, current_price_pre = yf_quote, yf_quote["price"]
            else:
                current_price_pre = ibkr.get_latest_price(ticker)
        if price_at_sizing and current_price_pre:
            drift = abs(current_price_pre - price_at_sizing) / price_at_sizing
            if drift > 0.08:
                if side == "BUY":
                    log.error(
                        f"[{ticker}] Price drift {drift:.1%} since sizing "
                        f"(was ${price_at_sizing:.2f}, now ${current_price_pre:.2f}) — aborting order"
                    )
                    try:
                        alert_module._send(
                            f"⚠️ ORDER ABORTED — Price Drift\n"
                            f"<b>{ticker}</b> moved {drift:.1%} since recommendation was sized.\n"
                            f"Sized at: <b>${price_at_sizing:.2f}</b> | Now: <b>${current_price_pre:.2f}</b>\n"
                            f"Re-run analysis to get fresh sizing before approving."
                        )
                    except Exception:
                        pass
                    return _outcome("skipped: price drifted since sizing")
                # A risk-reducing SELL must never be blocked by drift — a big
                # move is often exactly why we're exiting. Warn and proceed.
                log.warning(
                    f"[{ticker}] Price drift {drift:.1%} since sizing on SELL "
                    f"(was ${price_at_sizing:.2f}, now ${current_price_pre:.2f}) — proceeding anyway"
                )

        # Record only: a BUY sized on a stale, daily-bar or unknown-source
        # price that passed the drift guard (no broker call; never raises).
        if side == "BUY":
            try:
                stale_yahoo_args = _stale_sizing_drift_shadow(
                    ticker, approval, action, shares, price_at_sizing, current_price_pre, pq,
                    trigger, gap_retry_attempt, price_retry_attempt)
            except Exception as e:
                log.warning(f"[{ticker}] stale sizing drift record raised: {type(e).__name__}")

        # Opening-gap confirmation — added 2026-07-29 after TER: a stock
        # that gaps hard on an overnight catalyst can give the entire move
        # back within the first half hour once real regular-session volume
        # shows up (premarket/opening price discovery runs on a fraction of
        # normal volume). This is a separate check from the drift guard
        # above -- drift compares against price_at_sizing and can pass
        # cleanly even for a real gap if the analysis itself was done after
        # the gap already happened. Only gates BUYs; a risk-reducing SELL
        # is never held up waiting for confirmation.
        if side == "BUY":
            try:
                from market_data import check_gap_confirmation
                from config import GAP_CONFIRMATION_MAX_RETRIES, GAP_CONFIRMATION_RETRY_MINUTES
                if yf_quote is None:
                    gap = check_gap_confirmation(ticker)
                else:
                    gap = _gap_with_yahoo_fallback(ticker, yf_quote)
                if gap["status"] == "unreadable":
                    # Same path as a raised check: retry, then skip (M148).
                    raise RuntimeError("gap check could not read the bars")
                if gap["status"] == "failed":
                    log.error(
                        f"[{ticker}] Opening gap already reversing "
                        f"({gap['retracement_pct']:.0%} given back of a {gap['gap_pct']:.1%} gap) "
                        f"— aborting {action} rather than chase a fading move"
                    )
                    alert_module._send(
                        f"⚠️ ORDER ABORTED — Gap Reversing\n"
                        f"<b>{ticker}</b> gapped {gap['gap_pct']:+.1%} from prior close "
                        f"(${gap['prior_close']:.2f} → ${gap['open_price']:.2f}) but has already "
                        f"given back {gap['retracement_pct']:.0%} of that move "
                        f"(now ${gap['current_price']:.2f}). Skipping — this looks like a fade, "
                        f"not a move that's holding."
                    )
                    return _outcome("skipped: opening gap fading")
                if gap["status"] == "pending":
                    if gap_retry_attempt >= GAP_CONFIRMATION_MAX_RETRIES:
                        log.warning(
                            f"[{ticker}] Opening gap ({gap['gap_pct']:+.1%}) never confirmed "
                            f"within {GAP_CONFIRMATION_MAX_RETRIES} checks — giving up"
                        )
                        alert_module._send(
                            f"⚠️ ORDER SKIPPED — Gap Unconfirmed\n"
                            f"<b>{ticker}</b> gapped {gap['gap_pct']:+.1%} but price action never "
                            f"clearly confirmed or failed within the check window. Skipping this "
                            f"entry rather than guess — re-run analysis if the thesis still holds."
                        )
                        return _outcome("skipped: opening gap unconfirmed after max checks")
                    from datetime import datetime, timedelta, timezone
                    eta = datetime.now(timezone.utc) + timedelta(minutes=GAP_CONFIRMATION_RETRY_MINUTES)
                    log.info(
                        f"[{ticker}] Opening gap ({gap['gap_pct']:+.1%}) not yet confirmed "
                        f"(attempt {gap_retry_attempt}/{GAP_CONFIRMATION_MAX_RETRIES}) — "
                        f"re-checking at {eta.isoformat()}"
                    )
                    scheduled = False
                    try:
                        from tasks import retry_deferred_entry
                        retry_deferred_entry.apply_async(
                            args=[approval["id"], gap_retry_attempt + 1], eta=eta, queue="ops",
                        )
                        scheduled = True
                    except Exception as e:
                        log.error(f"[{ticker}] Could not schedule gap re-check: {e}")
                    _send_wait_alert(
                        f"⏸️ WAITING FOR CONFIRMATION — {ticker}\n"
                        f"Gapped {gap['gap_pct']:+.1%} from prior close — waiting to see if the "
                        f"move holds before entering (check {gap_retry_attempt}/{GAP_CONFIRMATION_MAX_RETRIES}). "
                        f"Will re-check in {GAP_CONFIRMATION_RETRY_MINUTES} min.",
                        gap_retry_attempt, ticker)
                    if not scheduled:
                        return _outcome("failed: gap re-check not scheduled")
                    return _outcome("deferred: waiting for gap confirmation, re-check scheduled")
                # "confirmed" or "no_gap" -- proceed normally.
            except Exception as e:
                # Fails closed like the stale-price check above (limitations
                # audit 2026-10-28 14:53, #8): retry later, then skip.
                from config import GAP_CONFIRMATION_MAX_RETRIES, GAP_CONFIRMATION_RETRY_MINUTES
                if gap_retry_attempt < GAP_CONFIRMATION_MAX_RETRIES:
                    from datetime import datetime, timedelta, timezone
                    eta = datetime.now(timezone.utc) + timedelta(minutes=GAP_CONFIRMATION_RETRY_MINUTES)
                    log.warning(f"[{ticker}] Gap-confirmation check failed ({e}); "
                                f"re-checking at {eta.isoformat()}")
                    try:
                        from tasks import retry_deferred_entry
                        retry_deferred_entry.apply_async(
                            args=[approval["id"], gap_retry_attempt + 1], eta=eta, queue="ops",
                        )
                    except Exception as e2:
                        log.error(f"[{ticker}] Could not schedule gap re-check: {e2}")
                        return _outcome("failed: gap re-check not scheduled")
                    _send_wait_alert(
                        f"⏸️ WAITING FOR CONFIRMATION — {ticker}\n"
                        f"The opening-gap check could not run ({str(e)[:120]}); re-checking in "
                        f"{GAP_CONFIRMATION_RETRY_MINUTES} min "
                        f"(check {gap_retry_attempt}/{GAP_CONFIRMATION_MAX_RETRIES}).",
                        gap_retry_attempt, ticker)
                    return _outcome("deferred: gap re-check scheduled")
                log.error(f"[{ticker}] Gap-confirmation check failed again ({e}); skipping {action}")
                alert_module._send(
                    f"⚠️ ORDER SKIPPED — Gap Check Failed\n"
                    f"<b>{ticker}</b>: the opening-gap check could not run ({str(e)[:120]}). "
                    f"Skipping this entry rather than buy unchecked."
                )
                return _outcome("skipped: gap check could not run")

        if side == "BUY":
            shares, room_block = _buy_room_at_execution(
                ticker, action, shares, current_price_pre or price_at_sizing, price_at_sizing)
            if room_block:
                log.error(f"[{ticker}] {action} not sent: {room_block}")
                try:
                    alert_module._send(f"⏸️ {action} NOT SENT — <b>{ticker}</b>\n{room_block}.")
                except Exception:
                    pass
                return _outcome(f"skipped: {room_block}")

        pre_cancel_prices: list = []   # filled by the read below (professor M228)
        if side == "SELL" and _stops_still_resting(ticker, prices_out=pre_cancel_prices) is None:
            # Unreadable before the cancel: hold the sell with the stop still
            # in place, rather than cancel it and then find out (professor M131).
            log.error(f"[{ticker}] {action} not sent: resting stops could not be read; stop left in place")
            try:
                alert_module._send(
                    f"⚠️ {action} NOT SENT — <b>{ticker}</b>\n"
                    f"The broker's resting stops could not be read, so the sell was held and the "
                    f"stop left in place. Check TWS."
                )
            except Exception:
                pass
            _schedule_held_sell_retry(approval, trigger)
            return _outcome("skipped: resting stops unreadable, sell not sent (stop left in place)")

        # Highest resting stop, read before the cancel: a restore or the TRIM
        # re-place never goes below a native TRAIL's trigger (professor M228).
        sell_floor = _floor_before_cancel(ticker, pre_cancel_prices, f"{action} stop") \
            if side == "SELL" else None
        if side == "SELL":
            # Cancel the existing broker stop only now that the sell is
            # definitely going ahead, so the fill can't race the stop and
            # leave an order that would short the account.
            try:
                cancelled = tasks.manage_cancel_stop_orders_for(ticker)
                if cancelled:
                    log.info(f"[{ticker}] Cancelled {cancelled} stop order(s) before {action}")
            except Exception as e:
                log.warning(f"[{ticker}] Could not cancel existing stops before {action}: {e}")
            # The cancel above sees only this client's stops; a resting stop
            # another client placed shows only in this read, so an unreadable
            # broker is treated as a stop still resting.
            resting = _stops_still_resting(ticker)
            if resting or resting is None:
                log.error(f"[{ticker}] {action} not sent: " + (
                    "resting stops could not be read" if resting is None
                    else f"stop(s) for {resting} shares still resting"))
                try:
                    # The cancel may have taken some stops before one stuck;
                    # put back what is now uncovered (A0053-2). Before the
                    # alert: a Telegram send can take tens of seconds, and
                    # the shares may be unstopped until the restore lands.
                    _restore_stop_after_failed_sell(ticker, floor=sell_floor)
                    if resting is None:
                        _schedule_held_sell_retry(approval, trigger)
                finally:
                    try:
                        alert_module._send(
                            f"⚠️ {action} NOT SENT — <b>{ticker}</b>\n" + (
                                "The broker's resting stops could not be read" if resting is None
                                else "An existing stop could not be cancelled")
                            + ", and selling on top of a stop could short the account. "
                              "Check the stop orders in TWS."
                        )
                    except Exception:
                        pass
                return _outcome("skipped: resting stops unreadable, sell not sent" if resting is None
                                else "skipped: stop still resting, sell not sent")

        stop_price_for_entry = approval.get("stop_loss_price") or risk_json.get("stop_loss_price")

        try:
            from config import USE_BRACKET_ORDERS
        except Exception:
            USE_BRACKET_ORDERS = False

        bracket_used = False
        held_before_order = None   # an ADD's held count before its order (_whole_position_stop)
        held_retry_id = None       # a row still without that count: stored after the stop (04ah)
        early = {"id": None, "perm_id": None}   # the row written before the fill wait
        submitted_at = _now_utc()   # record-keeping only (orders.submitted_at)
        if side == "BUY" and action in ("OPEN", "ADD"):
            # Record only, no I/O: written from the finally below. A raise
            # here must never stop the order.
            try:
                entry_ref = _entry_ref_at_submit(risk_json, pq, submitted_at)
            except Exception as e:
                entry_ref = None
                log.warning(f"[{ticker}] entry reference record skipped: {e}")
        elif side == "SELL" and action in ("TRIM", "EXIT"):
            # Record only, no I/O here; submit_attempted set at the place call.
            sell_quote = {"pq": pq, "submitted_at": submitted_at, "submit_attempted": False}
        if side == "BUY" and USE_BRACKET_ORDERS and stop_price_for_entry:
            # Native bracket: entry + stop linked by parentId — TWS enforces
            # the pairing atomically, so this can't produce an orphaned stop.
            if entry_ref is not None:
                entry_ref["order_type"] = "BRACKET"
            try:
                bracket_result = ibkr.place_bracket_order(
                    ticker, side, shares, stop_loss_price=float(stop_price_for_entry),
                )
                bracket_used = True
                order_result = {"order_id": bracket_result["parent_order_id"], "fill_price": None, "filled_qty": None}
                if entry_ref is not None:
                    entry_ref.update(order_result=order_result, order_type="BRACKET")
                log.info(f"[{ticker}] Bracket order submitted: {side} {shares} shares "
                        f"(parent={bracket_result['parent_order_id']}, stop={bracket_result['stop_order_id']})")
            except Exception as e:
                log.warning(f"[{ticker}] Bracket order failed, falling back to market+separate stop: {e}")
                bracket_used = False

        if not bracket_used:
            # Submit market order — result includes the confirmed fill price
            try:
                import stop_lock
                stop_lock.assert_held(ticker)  # professor M69
            except Exception:
                if side == "SELL":
                    _restore_stop_after_failed_sell(ticker, floor=sell_floor)
                else:
                    _release_buy(ticker)   # nothing was sent
                raise
            # Read before the callback is built (no I/O there), still before
            # the order goes out, so the row written at submission carries it.
            if side == "BUY" and action in ("ADD", "OPEN"):
                held_before_order = _held_before_order(ticker)
            on_submitted, early = _early_order_row(
                # One connect attempt where a stop follows the fill: not an
                # EXIT, nor a TRIM of the whole position (nothing left to stop).
                connect_retry=action == "EXIT" or (side == "SELL" and shares >= owned - 1e-6),
                ticker=ticker, side=side, order_type="MARKET", qty=shares,
                decision_price=price_at_sizing, approval_id=approval["id"], intent=action,
                submitted_at=submitted_at, submit_price=current_price_pre,
                # 04ah: the held count goes in with the row's INSERT (no extra
                # round trip); _with_held_before stores it only if it didn't.
                **({"held_before_qty": held_before_order}
                   if side == "BUY" and _held_before_mode_on() else {}),
            )
            if side == "BUY" and held_before_order is not None:
                on_submitted = _with_held_before(on_submitted, early, ticker, held_before_order)
            if entry_ref is not None:
                entry_ref.update(order_type="MARKET", early=early)
            if sell_quote is not None:
                sell_quote["submit_attempted"] = True
            try:
                order_result = ibkr.place_market_order(ticker, side, shares,
                                                       on_submitted=on_submitted)
            except Exception as e:
                # A buy's reservation stays until it expires: the order may
                # have been sent before the error and can still fill (review 4 #6).
                if side == "SELL":
                    _restore_stop_after_failed_sell(ticker, floor=sell_floor)
                if entry_ref is not None:
                    entry_ref["submit_error"] = type(e).__name__
                raise
            if entry_ref is not None:
                entry_ref["order_result"] = order_result
                _note_fill_seen(entry_ref)   # record only: a clock read
            log.info(f"[{ticker}] Order submitted: {side} {shares} shares (id={order_result['order_id']})")
            _recover_early_row(ticker, side, early, order_result)
            if side == "BUY" and early.get("id") and not early.get("held_stored"):
                # Not on the row yet (the store at submission failed, or the
                # row is the one _recover_early_row found): stored after the
                # stop, not between the fill wait and the stop. An unconfirmed
                # return stores it through _log_unconfirmed_order instead.
                held_retry_id = early["id"]

        if not bracket_used:
            filled_qty = float(order_result.get("filled_qty") or 0)
            if filled_qty <= 0 and side == "BUY" and \
                    order_result.get("status") in _DEAD_ORDER_STATUSES:
                _release_buy(ticker)   # rejected/cancelled: no late fill can come
            if filled_qty <= 0 and side == "SELL" and \
                    order_result.get("status") in _DEAD_ORDER_STATUSES:
                # Definitely not working at the broker, so no late fill can
                # come: put the stop back now (A2053-3).
                log.error(f"[{ticker}] SELL came back {order_result.get('status')} unfilled; "
                          f"restoring the stop")
                _restore_stop_after_failed_sell(ticker, floor=sell_floor)
                if early["id"]:
                    _finish_dead_sell_row(ticker, early["id"], order_result)
                return _outcome(f"skipped: sell {order_result.get('status')} unfilled, stop restored")
            if filled_qty <= 0:
                # Nothing confirmably filled within the wait window. Never
                # fabricate a fill — a phantom trade row plus a stop for
                # shares that may not exist silently diverges DB state from
                # the broker.
                log.error(f"[{ticker}] No fill confirmed within wait window "
                          f"(id={order_result.get('order_id')}) — nothing recorded")
                _log_unconfirmed_order(
                    order_row_id=early["id"],
                    ticker=ticker, side=side, order_type="MARKET",
                    qty=shares, broker_order_id=order_result.get("order_id"),
                    perm_id=order_result.get("perm_id"),
                    decision_price=price_at_sizing, approval_id=approval["id"],
                    status="unconfirmed", intent=action,
                    submitted_at=submitted_at, submit_price=current_price_pre,
                    # the main late-fill case: the count goes on the row here
                    held_before=(held_before_order if side == "BUY"
                                 and not early.get("held_stored") else None),
                )
                try:
                    stop_note = ""
                    if side == "SELL":
                        # Not restored automatically: the sell may still fill
                        # late, and a full-size stop would then short.
                        stop_note = ("\nThe broker stop was cancelled before the sell and NOT "
                                     "re-placed. Check the position and re-place it if needed.")
                    alert_module._send(
                        f"⚠️ FILL UNCONFIRMED — <b>{ticker}</b>\n"
                        f"{side} {shares} shares submitted (order id "
                        f"{order_result.get('order_id')}) but no fill confirmed within "
                        f"the wait window. Nothing recorded — reconcile in TWS.{stop_note}"
                    )
                except Exception:
                    pass
                return _outcome("unconfirmed: no fill within the wait window (reconcile checks later)")
        else:
            # Bracket path returns no fill info by design — TWS enforces the
            # entry+stop pairing atomically, so assume the requested size.
            filled_qty = shares

        # The fill writes' completeness stamp waits until after the stop
        # (config.FILL_STAMP_AFTER_STOP); None: written with the fill, as before.
        fill_stamp = {} if _stamp_after_stop(side, action, bracket_used) else None
        if entry_ref is not None:
            # Record only: which order this row's fill_to_stop_ms measured
            # (deferred: without the stamp's own transaction).
            entry_ref["fill_stamp_after_stop"] = fill_stamp is not None
        if early["id"]:
            # The order row first, then the trade row (see _mark_early_row_filled).
            if not _mark_early_row_filled(ticker, early, order_result, filled_qty, shares,
                                          **_stamp_kw(fill_stamp)):
                _store_held_before(held_retry_id, ticker, held_before_order)   # 04ah, for reconcile
                return _outcome(f"{_LEFT_TO_RECONCILE} (order row already adopted)")

        # Real fill price; fall back to latest quote only if fill unconfirmed
        current_price = order_result.get("fill_price") or ibkr.get_latest_price(ticker) or 0.0
        price_source = "fill" if order_result.get("fill_price") else ("quote" if current_price else None)

        # Log trade — reason reflects how this actually fired (see trigger
        # docstring above); it used to always say "approved via Telegram"
        # even for fully autonomous crew.py executions no human ever saw.
        # Every trigger named: the retries used to read "approved via Telegram"
        # too (professor M134). A deferred retry may come from either path.
        trigger_label = _TRIGGER_LABELS.get(trigger, f"executed (trigger={trigger})")
        # The writes before the stop make one connect attempt where the
        # fill's shares wait for it: not a bracket (its stop is at the
        # broker), not an EXIT and not a sale of the whole position (nothing
        # is left to stop).
        log_retry = (bracket_used or action == "EXIT"
                     or (side == "SELL" and filled_qty >= owned - 1e-6))
        if not _write_trade_row(
                ticker, early, order_result, filled_qty, connect_retry=log_retry,
                symbol=ticker,
                side=side,
                quantity=filled_qty,
                price=current_price,
                reason=f"{action} {trigger_label} (conviction={approval['conviction']}/10)",
                price_source=price_source):
            _store_held_before(held_retry_id, ticker, held_before_order)   # 04ah, for reconcile
            return _outcome(f"{_LEFT_TO_RECONCILE} (trade row recovered)")

        # Order-lifecycle + slippage logging (decision price = price used at sizing time)
        local_order_id = early["id"]   # already marked filled above
        try:
            if not early["id"]:
                local_order_id = db.log_order(
                    ticker=ticker, side=side,
                    order_type="BRACKET" if bracket_used else "MARKET",
                    qty=shares, broker_order_id=order_result.get("order_id"),
                    perm_id=order_result.get("perm_id"),
                    decision_price=price_at_sizing, approval_id=approval["id"],
                    status="submitted", intent=action,
                    submitted_at=submitted_at, submit_price=current_price_pre,
                    connect_retry=log_retry,
                )
                if side == "BUY":
                    held_retry_id = local_order_id   # stored after the stop is placed
            if not early["id"] and local_order_id > 0 and (
                    order_result.get("fill_price")
                    or (filled_qty > 0 and not bracket_used)):   # bracket qty is assumed
                # Part filled within the wait: the rest may still be working,
                # so leave it 'partial' for reconcile_unconfirmed_orders to
                # pick up the remainder (professor M53). A fill confirmed
                # without a price is still a fill: record it with no price
                # rather than leaving the row 'submitted' (professor run 17).
                partial = not bracket_used and filled_qty < float(shares) - 1e-6
                # One connect attempt: a stop may be placed after this.
                if not db.update_order_fill(local_order_id, order_result.get("fill_price"),
                                            filled_qty, "partial" if partial else "filled",
                                            filled_at=order_result.get("fill_time"),
                                            filled_at_source=order_result.get("fill_time_source"),
                                            fill_time_complete=order_result.get("fill_time_complete"),
                                            connect_retry=False, **_stamp_kw(fill_stamp)):
                    # The row stays 'submitted'; say why (a note, not a status).
                    log.warning(f"[{ticker}] fill write failed for order row {local_order_id}")
                    db.set_order_reconcile_note(local_order_id, "fill_write_failed")
            elif local_order_id > 0 and bracket_used:
                db.set_order_reconcile_note(local_order_id, "bracket_fill_assumed")
        except Exception as e:
            log.debug(f"[{ticker}] Order/slippage logging failed (non-critical): {e}")

        # Stop lifecycle on SELL: EXIT removes the stop record entirely;
        # TRIM re-places the stop for the remaining shares.
        if side == "SELL":
            if action == "EXIT":
                part_filled = filled_qty < float(shares) - 1e-6
                # A fill of the whole count deletes the record only when the
                # pushed position read shows the position flat: the count may
                # have come from the cache, which can miss an ADD just filled
                # (audit 2026-11-22 08:56 #3). Shares left, or a failed read,
                # take the part-fill path below: record and outcome kept, the
                # recorded stop queued for what is held, and an alert. The
                # queued entry's flat close books this as a model exit.
                left = (None if part_filled else
                        _pushed_left_after_sale(ticker, pushed_owned if pushed_owned is not None
                                                else owned))
                if part_filled or left is None or abs(left) > 1e-6:
                    # Part filled: the order stays 'partial' and reconcile
                    # closes the outcome from the cumulative fill once the
                    # rest fills (professor M121), not at this part's price.
                    # The stop record stays until the position is flat: the
                    # unsold shares were left with no stop and no record when
                    # the remainder was cancelled (audit 2026-11-02 #2). The
                    # queued re-protect puts the recorded stop on whatever a
                    # working sell won't sell, and closes the exit when flat.
                    why = ("" if part_filled else
                           "the position read after the sale failed" if left is None else
                           _left_text(left))
                    if part_filled:
                        log.info(f"[{ticker}] EXIT part-filled ({filled_qty:g} of {shares}); outcome "
                                 f"left open for reconcile, stop record kept until flat")
                    else:
                        log.error(f"[{ticker}] EXIT filled {filled_qty:g} of {shares}, but {why}; "
                                  f"outcome left open, stop record kept until flat")
                    queued = False
                    try:
                        tasks._queue_reprotect(
                            ticker, {"intent": "EXIT",
                                     "id": local_order_id if (local_order_id or 0) > 0 else None,
                                     # The whole count filled here: when the
                                     # queued close finds it flat, it is this
                                     # path's model exit.
                                     **({} if part_filled else {"exit_source": "model_exit"})},
                            current_price or None)
                        queued = True
                    except Exception as e:
                        log.error(f"[{ticker}] Could not queue the stop for the EXIT remainder: {e}")
                    try:
                        alert_module._send(
                            (f"⚠️ EXIT PART-FILLED — {ticker}\n"
                             f"Sold {filled_qty:g} of {shares}. The stop record is kept; "
                             if part_filled else
                             f"⚠️ EXIT MAY HAVE LEFT SHARES — {ticker}\n"
                             f"Sold {filled_qty:g}, but {why}. The stop record is kept; ")
                            + ("the unsold shares get the recorded stop on the next reconcile "
                               "cycle unless the rest of the sell is still working."
                               if queued else
                               "the stop retry could NOT be queued. Check TWS and protect the "
                               "unsold shares.")
                        )
                    except Exception:
                        pass
                else:
                    db.delete_position_stop(ticker)
                    log.info(f"[{ticker}] Position closed — stop record deleted")
                    try:
                        db.close_trade_outcome(ticker, exit_price=current_price, exit_source="model_exit",
                                              exit_price_source=price_source,
                                              exit_fill_at=order_result.get("fill_time"),
                                              exit_fill_at_source=order_result.get("fill_time_source"),
                                              exit_fill_complete=order_result.get("fill_time_complete"))
                    except Exception as e:
                        log.warning(f"[{ticker}] close_trade_outcome failed: {e}")
            else:  # TRIM — re-place stop at same price for remaining quantity
                remaining = _remaining_after_sell(ticker, owned, filled_qty)
                try:
                    stop_rec = db.get_position_stop(ticker, strict=True)
                    rec_read = True
                except Exception as e:
                    log.error(f"[{ticker}] Stop record unreadable after TRIM: {e}")
                    stop_rec, rec_read = None, False
                part_filled = filled_qty < float(shares) - 1e-6
                # Part filled: the rest may still be working, so the stop goes
                # on what it won't sell, placed now (professor 62i).
                stop_qty = (_unworked_remainder(ticker, remaining, float(shares) - filled_qty, sell_floor)
                            if part_filled and stop_rec and remaining else remaining)
                if remaining is None:
                    alert_module._send(_POSITION_MISMATCH_ALERT.format(
                        ticker=ticker, expected=round(owned - filled_qty, 4)))
                elif remaining > 0 and rec_read and not stop_rec:
                    # No record: the stop was cancelled before the sell and
                    # the retry can't price one (audit 11-06 21:36 #4).
                    log.warning(f"[{ticker}] TRIM left {remaining:g} shares with no stop on record")
                    _alert_no_stop_record(ticker, "A TRIM", remaining, sell_floor)
                elif remaining > 0 and not rec_read:
                    log.warning(f"[{ticker}] TRIM: stop record unreadable; stop for the remaining shares queued")
                    queued = False
                    try:
                        tasks._queue_reprotect(
                            ticker, {"intent": "RESTORE",
                                     "id": local_order_id if (local_order_id or 0) > 0 else None,
                                     "floor": sell_floor},
                            current_price or None)
                        queued = True
                    except Exception as e:
                        log.error(f"[{ticker}] Could not queue the stop after the TRIM: {e}")
                    try:
                        alert_module._send(
                            f"⚠️ TRIM STOP RECORD UNREADABLE — {ticker}\n"
                            f"{remaining:g} shares left after the sell. "
                            + ("The stop is retried on the next reconcile cycle." if queued else
                               "The stop retry could NOT be queued. Check TWS and protect the shares.")
                        )
                    except Exception:
                        pass
                elif remaining > 0 and stop_qty <= 0:
                    log.info(f"[{ticker}] TRIM part-filled; the working sell covers the "
                             f"remaining {remaining:g} shares, no stop placed")
                elif remaining > 0 and stop_rec:
                    guard_alerts = []
                    try:
                        import risk_manager
                        replace_px = risk_manager._floored_level(
                            ticker, float(stop_rec["stop_price"]), sell_floor, current_price,
                            "Stop re-place after TRIM")
                        # Above-market guard (config.STOP_GUARD_MODE; shadow
                        # by default: a row and an info alert, the level
                        # unchanged). A record kept above the price would
                        # sell the rest at once. The fallback is the resting
                        # stop the sell cancelled; the record keeps its level.
                        # No resting read and no alert before the place (the
                        # shares are unstopped until it lands).
                        placed_px = risk_manager._stop_below_market(
                            ticker, replace_px, sell_floor, current_price,
                            "Stop re-place after TRIM", path="trim_replace", resting=[],
                            price_is_fill=price_source == "fill", alerts_out=guard_alerts,
                            # Inside the sell's cancel-to-place window. No effect
                            # today: resting=[] is never an unread set.
                            cancel_window=True)
                        new_stop = tasks.manage_stop_place(ticker, stop_qty, placed_px,
                                                           market_price=current_price)
                        _record_placed_stop(   # placed: a write failure is not "unprotected" (M227)
                            ticker, "Stop re-place after TRIM", new_stop.get("order_id"),
                            [("order id", lambda: db.set_stop_broker_order_id(ticker, new_stop["order_id"], strict=True))]
                            + _raise_record_writes(ticker, replace_px, stop_rec["stop_price"], stop_rec))
                        log.info(f"[{ticker}] Stop re-placed for {stop_qty:g} of the remaining {remaining:g} shares")
                    except Exception as e:
                        log.error(f"[{ticker}] Failed to re-place stop after TRIM: {e}")
                        queued = False
                        try:
                            tasks._queue_reprotect(ticker, {"intent": "RESTORE", "floor": sell_floor},
                                                   None)  # m39
                            queued = True
                        except Exception as e2:
                            log.error(f"[{ticker}] Could not queue the stop restore: {e2}")
                        alert_module._send(
                            f"🚨 UNPROTECTED POSITION — {ticker}\n"
                            f"TRIM filled but stop re-placement failed. "
                            + ("It is queued and retried every reconcile cycle; " if queued else "")
                            + f"place stop @ ${stop_rec['stop_price']:.2f} for {remaining} shares "
                            f"manually if it isn't back within ~15 min."
                        )
                        tasks.open_manual_action(ticker, f"re-place the stop @ "
                                                         f"${float(stop_rec['stop_price']):.2f} after a TRIM")
                    if guard_alerts:   # sent after the place; the guard ran, so risk_manager is imported
                        risk_manager._send_guard_alerts(ticker, guard_alerts)
                elif remaining <= 0:
                    # A TRIM that sold the last share closes the position:
                    # close its outcome row too, or it stays open and a later
                    # EXIT closes it at that later price (professor C10).
                    db.delete_position_stop(ticker)
                    try:
                        db.close_trade_outcome(ticker, exit_price=current_price, exit_source="model_trim_last",
                                              exit_price_source=price_source,
                                              exit_fill_at=order_result.get("fill_time"),
                                              exit_fill_at_source=order_result.get("fill_time_source"),
                                              exit_fill_complete=order_result.get("fill_time_complete"))
                    except Exception as e:
                        log.warning(f"[{ticker}] close_trade_outcome failed: {e}")
            # The end of the SELL branch: a TRIM's deferred stamp, after its
            # re-stop when shares remain (a no-op for an EXIT, never deferred).
            _flush_fill_stamp(ticker, fill_stamp)

        # Log stop level and place stop order with IBKR.
        # Skipped when a bracket order already placed the stop atomically —
        # re-placing it here would create a second, redundant stop.
        stop_price = approval.get("stop_loss_price") or risk_json.get("stop_loss_price")
        if stop_price and side == "BUY" and bracket_used:
            # The check runs before the record is written over; its row (with
            # the broker reads) is written after the record and its order id.
            bracket_stale: dict = {}
            _note_stale_record(ticker, filled_qty, action, path="bracket",
                               held_before=held_before_order, read_broker=True,
                               defer_out=bracket_stale)
            try:
                db.upsert_position_stop(
                    ticker=ticker,
                    entry_price=current_price,
                    stop_price=float(stop_price),
                    stop_method=risk_json.get("stop_method", ""),
                    bucket=approval.get("thesis_bucket", "Accelerator"),
                    conviction=approval.get("conviction", 5),
                    trail_distance_pct=risk_json.get("trailing_stop_distance_pct"),
                    entry_price_source=price_source,
                )
                db.set_stop_broker_order_id(ticker, bracket_result["stop_order_id"])
                _capture_original_thesis_if_new(ticker, approval)
                log.info(f"[{ticker}] Bracket stop recorded (orderId={bracket_result['stop_order_id']})")
            finally:
                if bracket_stale:   # record only, after the record write (or its raise); never raises
                    _record_stale_entry(ticker, bracket_stale.pop("prior"),
                                        bracket_stale.pop("filled_qty"),
                                        bracket_stale.pop("broker_qty"), **bracket_stale)
        elif stop_price and side == "BUY":
            stop_price = _stop_anchored_to_fill(ticker, float(stop_price), price_at_sizing, current_price)
            new_lot_stop = float(stop_price)      # this fill's own stop, before any merge
            entry_for_stops, stop_qty = current_price, filled_qty
            # alerts_out: the whole-position stop's alert texts, sent after
            # the place loop and its own alerts below (the new shares have no
            # stop until then).
            prior_info: dict = {"alerts_out": []}
            try:
                # Inside the try: if it ever raises, the texts it already
                # held still go out (finally below).
                stop_price, add_to_existing = _whole_position_stop(
                    ticker, float(stop_price), filled_qty, status=prior_info,
                    market_price=current_price, action=action,
                    held_before=held_before_order, price_is_fill=price_source == "fill")
                entry_source = price_source
                if add_to_existing:
                    entry_for_stops, stop_qty = add_to_existing
                    entry_source = "broker_avg"
                # Prior record unreadable on a possible ADD: keep whatever record
                # exists. The new shares' level written over it would let a later
                # trail or ladder ratchet re-stop the whole position from it, below
                # the old shares' stop.
                prior_unread = bool(prior_info.get("prior_unreadable"))
                record_ok = prior_unread or _write_stop_record(
                    ticker,
                    entry_price=entry_for_stops,
                    # The guard's lowered level only on a fill price (else the higher one).
                    stop_price=float(prior_info.get("record_stop", stop_price)),
                    stop_method=risk_json.get("stop_method", ""),
                    bucket=approval.get("thesis_bucket", "Accelerator"),
                    conviction=approval.get("conviction", 5),
                    trail_distance_pct=risk_json.get("trailing_stop_distance_pct"),
                    entry_price_source=entry_source,
                )
                # The thesis snapshot is taken after the stop work below (place
                # loop, record checks, failed-place alert): on an ADD the old stop
                # is already cancelled, and its DB read and write change no order.
                stop_placed = False
                stop_outcome = "failed"   # for the record-missing alert
                placed_order_id = None
                for stop_attempt in range(1, 4):
                    try:
                        stop_result = tasks.manage_stop_place(ticker, stop_qty, float(stop_price),
                                                             market_price=current_price)
                        placed_order_id = stop_result["order_id"]
                        if not prior_unread:
                            # A kept record still points at the old shares' stop;
                            # it is set below if no record turns out to exist.
                            _set_stop_order_id(ticker, placed_order_id)
                        stop_placed, stop_outcome = True, "placed"
                        break
                    except Exception as e:
                        log.warning(f"[{ticker}] Stop order attempt {stop_attempt}/3 failed: {e}")
                        if type(e).__name__ == "SellExceedsPosition":
                            # The broker shows fewer shares than the stop is for.
                            # Right after a fill that is usually position lag, so
                            # hand it to the retry queue (re-reads every cycle; a
                            # real short just fails again) rather than drop it or
                            # retry inline (professor run 11 follow-up). Queued
                            # before the alert: a Telegram send can take tens of
                            # seconds and the retry queue drains every 5 min.
                            _queue_stop_for_retry(ticker, stop_qty, float(stop_price), alert=False,
                                                  own_stop=new_lot_stop)
                            _alert_stop_refused(ticker, stop_qty, e)
                            stop_placed, stop_outcome = True, "queued"
                            break
                        if isinstance(e, tasks.OrdersCallUnknown):
                            # The stop may be resting already; a retry could stack
                            # a second one. Reconcile fixes coverage either way
                            # within two cycles (professor C24).
                            _alert_stop_unknown(ticker, stop_qty, float(stop_price))
                            stop_placed, stop_outcome = True, "unknown"  # not "failed": alerted above
                            break
                        if isinstance(e, tasks.OrdersCallExpired) or type(e).__name__ == "LockLost":
                            # The orders worker is busy or stuck, or our ticker lock
                            # lapsed (another process may be changing stops);
                            # retrying here only repeats that. The queue re-reads
                            # coverage under a fresh lock (A0453-3, m39).
                            _queue_stop_for_retry(ticker, stop_qty, float(stop_price),
                                                  own_stop=new_lot_stop)
                            stop_placed, stop_outcome = True, "queued"  # handed to the retry queue
                            break
                        if stop_attempt < 3:
                            import time as _time
                            _time.sleep(2 * stop_attempt)
                _note_stop_done(entry_ref, stop_outcome, stop_attempt)   # record only: a clock read
                if _wants_coverage_recheck(prior_info):
                    # Right after the place, so a slow alert send below can't
                    # delay it; the finally queues it only if this didn't run.
                    # Never raises.
                    prior_info["recheck_queued"] = True
                    tasks._queue_stop_coverage_recheck(ticker)
                if prior_unread:
                    try:   # one read, after placement: a record, none, or unknown
                        prior_now = db.get_position_stop(ticker, strict=True)
                    except Exception:
                        prior_now = "unknown"
                    if prior_now is None:
                        # No record: a fresh entry after all (or an add with
                        # none): the healthy path's write, now after placement.
                        if prior_info.get("old_stop_filled"):
                            log.warning(f"[{ticker}] no stop record after the ADD "
                                        f"({prior_info.get('unknown_reason')}); writing one "
                                        f"for the {stop_qty:g} new shares")
                        record_ok = _write_stop_record(
                            ticker,
                            entry_price=entry_for_stops,
                            stop_price=float(stop_price),
                            stop_method=risk_json.get("stop_method", ""),
                            bucket=approval.get("thesis_bucket", "Accelerator"),
                            conviction=approval.get("conviction", 5),
                            trail_distance_pct=risk_json.get("trailing_stop_distance_pct"),
                            entry_price_source=entry_source,
                        )
                        if not record_ok:
                            _alert_stop_record_missing(ticker, stop_qty, float(stop_price),
                                                       stop_outcome)
                        elif placed_order_id is not None:
                            _set_stop_order_id(ticker, placed_order_id)
                    else:
                        _alert_prior_stop_unread(ticker, stop_qty, float(stop_price), stop_outcome,
                                                 prior_now, reason=prior_info.get("unknown_reason"),
                                                 exit_possible=bool(prior_info.get("exit_possible")),
                                                 old_stop_filled=bool(prior_info.get("old_stop_filled")))
                elif not record_ok:
                    _alert_stop_record_missing(
                        ticker, stop_qty, float(stop_price), stop_outcome,
                        stale_stop=prior_info.get("prior_stop") if add_to_existing else None)
                if not stop_placed:
                    log.error(f"[{ticker}] CRITICAL — stop order failed after 3 attempts. Position is UNPROTECTED.")
                    queued = False
                    try:
                        tasks._queue_reprotect(ticker, {"intent": "BUY", "own_stop": new_lot_stop},
                                               None)  # m39
                        queued = True
                    except Exception as e:
                        log.error(f"[{ticker}] Could not queue the stop retry: {e}")
                    unconfirmed = prior_info.get("cancel_unconfirmed")
                    try:
                        alert_module._send(
                            f"🚨 UNPROTECTED POSITION — ACTION REQUIRED\n"
                            f"<b>{ticker}</b>: entry order was filled but stop order failed after 3 attempts.\n"
                            f"Stop target: <b>${float(stop_price):.2f}</b> for {stop_qty} shares.\n"
                            + (f"The old stop's cancel was not confirmed ({unconfirmed}), so it may "
                               f"still rest on the older shares: check its size before placing.\n"
                               if unconfirmed else "")
                            + ("It is queued and retried every reconcile cycle, but " if queued else "")
                            + "place the stop manually in TWS now."
                        )
                        tasks.open_manual_action(
                            ticker, f"place a stop @ ${float(stop_price):.2f}"
                            + ("; the old stop may still rest, check its size first" if unconfirmed
                               else ""))
                    except Exception:
                        pass
            finally:
                if _wants_coverage_recheck(prior_info) and not prior_info.get("recheck_queued"):
                    # The old stop's cancel wasn't confirmed, so the position
                    # may be over-stopped: queue the coverage re-check (60 s
                    # out) on a raise before the one after the place loop.
                    # Never raises.
                    tasks._queue_stop_coverage_recheck(ticker)
                # After the place, its record and UNPROTECTED alerts and the
                # reprotect queueing (so those never wait behind them), or on
                # any raise in between: the texts _whole_position_stop held
                # back. Once each; never raises.
                tasks._send_alert_texts(prior_info.get("alerts_out") or [])
                # After the stop work: the place loop, the record checks, the
                # reprotect queueing and the alerts (or a raise among them):
                # the deferred completeness stamp of this BUY's fill write.
                # Never raises.
                _flush_fill_stamp(ticker, fill_stamp)
                stale = prior_info.get("stale_entry")
                if stale:
                    # Record only, last: the stale_record_at_entry row
                    # _whole_position_stop left for after the stop work, with
                    # its broker reads. Never raises.
                    _record_stale_entry(ticker, stale["prior"], stale["filled_qty"],
                                        stale["broker_qty"], decision_basis=stale["decision_basis"],
                                        held_before=stale["held_before"],
                                        post_fill_qty=stale["post_fill_qty"],
                                        over_leftover=stale["over_leftover"], read_broker=True,
                                        prior_order_ref=stale["prior_order_ref"],
                                        # Set by the stale branch's old-stop check where it runs.
                                        old_stop_state=prior_info.get("old_stop_state"))
            _capture_original_thesis_if_new(ticker, approval)
            if add_to_existing or prior_info.get("stale_record"):
                # Record only: per-lot R at the stop just placed. Last in the
                # branch, after the reprotect and alert. Never raises.
                _record_add_lot_r(ticker, approval, stop_price, current_price, new_lot_stop,
                                  "whole_position" if add_to_existing else "stale_record",
                                  stop_outcome)
            if add_to_existing:
                # Record only: the broker average just written as the entry
                # vs the bot's own fills. After the stop work. Never raises.
                _record_entry_basis(ticker, approval, add_to_existing[0], add_to_existing[1],
                                    current_price, filled_qty, record_ok, stop_outcome,
                                    fill_source=price_source)
        if held_retry_id:
            # The held count (roadmap 04ah) for a row that didn't get it at
            # submission; after the stop, so its DB write can't delay it.
            _store_held_before(held_retry_id, ticker, held_before_order)

        # Log outcome record for feedback loop — sub-scores live in
        # analyst_json (the full analyst.analyze() result), not as their own
        # pending_approvals columns, since only conviction/thesis_bucket are
        # promoted to top-level columns there.
        analyst_json = approval.get("analyst_json") or {}
        # BUYs only (professor C5, 2026-10-27). A SELL used to add an EXIT
        # outcome row right after close_trade_outcome closed the BUY's row,
        # and nothing ever closed it.
        if side == "BUY":
            # A failed write is queued for reconcile to retry (professor M125).
            try:
                from tasks import _apply_buy_outcome
                _apply_buy_outcome(approval["id"], {"kind": "insert", "ticker": ticker, "action": action,
                                                    "entry_price": current_price}, approval)
            except Exception as e:
                log.error(f"[{ticker}] outcome row write/queue failed: {e}")
        _stop_work_done(ticker, early)

        # Send trade alert — full rationale + all conviction scores + bucket,
        # not just the bare fill details, per explicit user request.
        alert_module.send_trade_alert(
            symbol=ticker,
            side=side,
            qty=filled_qty,
            price=current_price,
            reason=f"{action} {trigger_label}",
            conviction=approval.get("conviction"),
            thesis_bucket=approval.get("thesis_bucket"),
            reasoning=approval.get("reasoning") or analyst_json.get("reasoning"),
            thesis_strength=analyst_json.get("thesis_strength"),
            catalyst_quality=analyst_json.get("catalyst_quality"),
            valuation_risk_reward=analyst_json.get("valuation_risk_reward"),
            data_completeness=analyst_json.get("data_completeness"),
            chase_risk=analyst_json.get("chase_risk"),
            price_action=analyst_json.get("price_action"),
        )

        return True

    except Exception as e:
        log.error(f"[{ticker}] Order execution failed: {e}")
        return _outcome("failed: exception during execution")
    finally:
        # A deferred stamp no stop flush wrote (an early return or a raise).
        _flush_fill_stamp(ticker, fill_stamp)
        if entry_ref is not None:
            # Last, after the stop, outcome row and alert; a raise here must
            # not replace the return value.
            try:
                _record_entry_ref_age(ticker, approval, action, entry_ref)
            except Exception as e:
                log.warning(f"[{ticker}] entry reference record failed: {e}")
            # Record only, no read: the plan's levels against the fill
            # (config PLAN_AT_FILL_RECORD_ENABLED). A raise here must not
            # replace the return value.
            try:
                _record_plan_at_fill(ticker, approval, action, entry_ref, trigger)
            except Exception as e:
                log.warning(f"[{ticker}] plan at fill record failed: {e}")
        if sell_quote is not None:
            try:
                _record_sell_quote(ticker, approval, action, sell_quote["pq"],
                                   sell_quote["submitted_at"], sell_quote["submit_attempted"])
            except Exception as e:
                log.warning(f"[{ticker}] sell quote record failed: {e}")
        if stale_yahoo_args is not None:
            # Last: the publish waits until the order call and all after it
            # are done (or raised); a raise here must not replace the return.
            try:
                _queue_stale_sizing_yahoo(stale_yahoo_args)
            except Exception:
                pass


def _stop_record_or_none(ticker: str) -> dict | None:
    """The position's stop record, or None if it can't be read (a manual
    ADD then falls back to the normal BUY stop path rather than failing
    after the fill)."""
    import db
    try:
        return db.get_position_stop(ticker)
    except Exception as e:
        log.warning(f"[{ticker}] could not read the stop record: {e}")
        return None


# ---------------------------------------------------------------------------
# Manual / !urgent execution (dashboard form, chat !urgent command)
# ---------------------------------------------------------------------------

@locked_by_ticker(lambda ticker, *a, **k: ticker, on_busy={
    "success": False, "filled_qty": 0.0, "fill_price": 0.0, "stop_price": None,
    "message": "Another stop change is in progress for this ticker; try again shortly."})
def execute_manual(
    ticker: str,
    side: str,
    qty: float,
    reason: str,
    bucket: str = "Accelerator",
    conviction: int = 7,
) -> dict:
    """
    Executes a manually-initiated BUY or SELL (dashboard form, !urgent chat
    command) with the same safety properties as the approval path:
    phantom-fill-safe, SELL is clamped to owned shares and cancels existing
    stops first, BUY gets an ATR-based stop placed and recorded in
    position_stops (previously the dashboard's manual BUY skipped this
    entirely, leaving the position invisible to the trailing-stop monitor).

    The work is _execute_manual_body, under this function's ticker lock.
    config.FILL_STAMP_AFTER_STOP: the fill write's orders.fill_time_complete
    stamp, when a stop may follow it (a BUY, or a SELL of less than the
    position), is handed back and written here once the body returns or
    raises: after its stop work and alerts (_flush_fill_stamp). Off: the
    body writes it with the fill, as before.

    Returns {"success": bool, "filled_qty": float, "fill_price": float,
    "message": str, "stop_price": float | None}.
    """
    import config
    fill_stamp = {} if getattr(config, "FILL_STAMP_AFTER_STOP", False) else None
    try:
        return _execute_manual_body(ticker, side, qty, reason, bucket, conviction,
                                    fill_stamp=fill_stamp)
    finally:
        _flush_fill_stamp(ticker, fill_stamp)   # never raises


def _execute_manual_body(ticker: str, side: str, qty: float, reason: str,
                         bucket: str, conviction: int,
                         fill_stamp: dict | None = None) -> dict:
    """execute_manual's work, under its ticker lock (see execute_manual).
    bucket and conviction have no defaults here: execute_manual's are the
    only ones (tasks reads its conviction default). fill_stamp: the dict a
    deferred fill stamp is handed back into (the caller writes it), or None
    to write it with the fill."""
    import ibkr
    import tasks
    import db
    import alerts as alert_module
    from risk_manager import RiskManager

    try:
        rm = RiskManager(ibkr.get_client())
    except Exception as e:
        return {"success": False, "filled_qty": 0, "fill_price": None,
                "stop_price": None, "message": f"RiskManager init failed: {e}"}

    if side == "BUY" and rm.is_halted():
        return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                "message": "Blocked — portfolio drawdown halt is active. No new buys."}

    sell_floor = None   # set before the SELL's stop cancel (professor M228)
    if side == "SELL":
        try:
            owned = round(abs(float(ibkr.get_client().get_open_position(ticker).qty)), 4)
        except Exception:
            owned = 0.0
        if owned <= 0:
            return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                    "message": f"No position in {ticker} — nothing to sell."}
        qty = min(qty, owned)
        from market_data import is_market_hours
        if not is_market_hours():
            # Would be cancelled unfilled after the stop was removed (A2053-3).
            return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                    "message": f"Market is closed: SELL {ticker} not sent, stop left in place. "
                               f"Send it again during market hours."}
        pre_cancel_prices: list = []   # filled by the read below (professor M228)
        if _stops_still_resting(ticker, prices_out=pre_cancel_prices) is None:
            # Unreadable before the cancel: hold with the stop in place (M131).
            return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                    "message": f"SELL {ticker} not sent: the broker's resting stops could not be "
                               f"read, so the stop was left in place. Check TWS."}
        # Highest resting stop, read before the cancel (professor M228).
        sell_floor = _floor_before_cancel(ticker, pre_cancel_prices, "Manual SELL stop")
        # Cancel existing stops first so the fill can't race the stop and
        # leave an order that would short the account.
        try:
            cancelled = tasks.manage_cancel_stop_orders_for(ticker)
            if cancelled:
                log.info(f"[{ticker}] Cancelled {cancelled} stop order(s) before manual SELL")
        except Exception as e:
            log.warning(f"[{ticker}] Could not cancel existing stops before manual SELL: {e}")
        resting = _stops_still_resting(ticker)
        if resting or resting is None:
            _restore_stop_after_failed_sell(ticker, floor=sell_floor)  # A0053-2
            return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                    "message": f"SELL {ticker} not sent: " + (
                        "the broker's resting stops could not be read" if resting is None
                        else "an existing stop could not be cancelled")
                        + " (selling on top of a stop could short). Check TWS."}

    order_intent = f"MANUAL_{side}"
    held_before = 0.0
    quote_price = None   # the BUY room check's quote; orders.submit_price
    if side == "BUY":
        # Read before sending, so a late fill knows whether it opened or added
        # (a read right after a fill can be stale; A0253-4).
        try:
            held_before = abs(float(ibkr.get_client().get_open_position(ticker).qty))
            order_intent = "MANUAL_ADD" if held_before > 0 else "MANUAL_OPEN"
        except Exception as e:
            order_intent = "MANUAL_OPEN" if str(e).startswith("No open position") else "MANUAL_BUY"
        try:
            import market_data
            q = market_data.get_priced_quote(ticker)
            quote_price = float(q["price"]) if q and q.get("price") else None
        except Exception:
            quote_price = None
        block = _manual_buy_room(ticker, qty, quote_price)
        if block:
            return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                    "message": f"BUY {ticker} not sent: {block}."}

    try:
        import stop_lock
        stop_lock.assert_held(ticker)  # professor M69
    except Exception as e:
        if side == "SELL":
            _restore_stop_after_failed_sell(ticker, floor=sell_floor)
        else:
            _release_buy(ticker)   # nothing was sent
        return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                "message": f"Order submission failed: {e}"}
    submitted_at = _now_utc()   # record-keeping only (orders.submitted_at)
    on_submitted, early = _early_order_row(
        # One connect attempt where a stop follows the fill: a BUY, or a SELL
        # of less than the position (its stop was cancelled above).
        connect_retry=not (side == "BUY" or qty < owned - 1e-6),
        ticker=ticker, side=side, order_type="MARKET", qty=qty, intent=order_intent,
        submitted_at=submitted_at, submit_price=quote_price,
    )
    try:
        order_result = ibkr.place_market_order(ticker, side, qty, on_submitted=on_submitted)
    except Exception as e:
        if side == "SELL":
            # Same as execute_approved: the stop was cancelled above, so put
            # it back (limitations audit 2026-10-28, finding 9).
            _restore_stop_after_failed_sell(ticker, floor=sell_floor)
        # A BUY keeps its reservation: the order may have gone out.
        return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                "message": f"Order submission failed: {e}"}
    _recover_early_row(ticker, side, early, order_result)

    filled_qty = float(order_result.get("filled_qty") or 0)
    if filled_qty <= 0 and side == "BUY" and order_result.get("status") in _DEAD_ORDER_STATUSES:
        _release_buy(ticker)   # rejected/cancelled: no late fill can come
    if filled_qty <= 0 and side == "SELL" and order_result.get("status") in _DEAD_ORDER_STATUSES:
        _restore_stop_after_failed_sell(ticker, floor=sell_floor)
        if early["id"]:
            _finish_dead_sell_row(ticker, early["id"], order_result)
        return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                "message": f"SELL {ticker} came back {order_result.get('status')} unfilled; "
                           f"the stop was restored."}
    if filled_qty <= 0:
        # No confirmed fill — never fabricate one; a phantom trade row plus
        # a stop for shares that may not exist would diverge DB state from
        # the broker.
        log.error(f"[{ticker}] No fill confirmed for manual {side} {qty} "
                  f"(id={order_result.get('order_id')}) — no trade recorded")
        # An orders row lets reconcile_unconfirmed_orders book a late fill
        # and protect it; without one a late manual fill stayed invisible
        # (professor M108). No decision price: slippage stats stay
        # approval-path only.
        _log_unconfirmed_order(order_row_id=early["id"],
                               ticker=ticker, side=side, order_type="MARKET", qty=qty,
                               broker_order_id=order_result.get("order_id"),
                               perm_id=order_result.get("perm_id"),
                               status="unconfirmed", intent=order_intent,
                               submitted_at=submitted_at, submit_price=quote_price)
        stop_note = (" The broker stop was cancelled before the sell and NOT re-placed "
                     "(a late fill plus a full-size stop could short); check it."
                     if side == "SELL" else "")
        return {"success": False, "filled_qty": 0, "fill_price": None, "stop_price": None,
                "message": f"Order submitted (id {order_result.get('order_id')}) but no fill "
                           f"confirmed within the wait window. No trade recorded; a late fill "
                           f"is reconciled automatically — check TWS.{stop_note}"}

    # The completeness stamp waits for the stop work when one may follow (a
    # BUY, or a SELL of less than the position: the same test as the one
    # connect attempt below) and there is one to write; execute_manual
    # writes it after the body. Otherwise the fill writes are as before: a
    # SELL of the whole position stays inline even when the re-read below
    # then finds shares left to re-stop (accepted).
    stamp_out = (fill_stamp if order_result.get("fill_time_complete") is not None
                 and (side == "BUY" or filled_qty < owned - 1e-6) else None)
    if early["id"]:
        # The order row first, then the trade row (see _mark_early_row_filled).
        if not _mark_early_row_filled(ticker, early, order_result, filled_qty, qty,
                                      **_stamp_kw(stamp_out)):
            return {"success": False, "filled_qty": filled_qty,
                    "fill_price": order_result.get("fill_price"), "stop_price": None,
                    "message": f"{side} {ticker} filled {filled_qty:g}, but reconcile had already "
                               f"taken over its order row, so reconcile records the fill and the "
                               f"stop. Nothing was recorded here; check TWS."}
    fill_price = order_result.get("fill_price") or ibkr.get_latest_price(ticker) or 0.0
    # As the order row above: one connect attempt while shares wait for a stop.
    log_retry = not (side == "BUY" or filled_qty < owned - 1e-6)
    if not _write_trade_row(ticker, early, order_result, filled_qty, connect_retry=log_retry,
                            symbol=ticker, side=side, quantity=filled_qty, price=fill_price,
                            reason=reason,
                            price_source="fill" if order_result.get("fill_price") else
                            ("quote" if fill_price else None)):
        return {"success": False, "filled_qty": filled_qty,
                "fill_price": order_result.get("fill_price"), "stop_price": None,
                "message": f"{side} {ticker} filled {filled_qty:g}, but reconcile had already "
                           f"recorded the fill and the stop. Nothing was recorded here; check TWS."}
    local_order_id = None   # the stop retry below reads it even if the order row failed
    try:
        local_order_id = early["id"] or db.log_order(
            ticker=ticker, side=side, order_type="MARKET", qty=qty,
            broker_order_id=order_result.get("order_id"), perm_id=order_result.get("perm_id"),
            status="submitted", intent=order_intent,
            submitted_at=submitted_at, submit_price=quote_price, connect_retry=log_retry)
        if not early["id"] and local_order_id > 0 and filled_qty > 0:
            # A part fill stays 'partial' so reconcile books the rest (M53);
            # a fill confirmed without a price is recorded with none.
            # One connect attempt: a stop may be placed after this.
            if not db.update_order_fill(local_order_id, order_result.get("fill_price"), filled_qty,
                                        "partial" if filled_qty < float(qty) - 1e-6 else "filled",
                                        filled_at=order_result.get("fill_time"),
                                        filled_at_source=order_result.get("fill_time_source"),
                                        fill_time_complete=order_result.get("fill_time_complete"),
                                        connect_retry=False, **_stamp_kw(stamp_out)):
                log.warning(f"[{ticker}] fill write failed for order row {local_order_id}")
                db.set_order_reconcile_note(local_order_id, "fill_write_failed")
    except Exception as e:
        log.debug(f"[{ticker}] Manual order logging failed (non-critical): {e}")

    stop_price = None
    if side == "SELL":
        # Keep DB stop records in sync with what remains at the broker
        remaining = _remaining_after_sell(ticker, owned, filled_qty)
        if remaining is None:
            import alerts
            alerts._send(_POSITION_MISMATCH_ALERT.format(
                ticker=ticker, expected=round(owned - filled_qty, 4)))
        elif remaining <= 0:
            db.delete_position_stop(ticker)
            try:
                db.close_trade_outcome(ticker, exit_price=fill_price, exit_source="manual_sell",
                                       exit_price_source="fill" if order_result.get("fill_price") else "quote",
                                       exit_fill_at=order_result.get("fill_time"),
                                       exit_fill_at_source=order_result.get("fill_time_source"),
                                       exit_fill_complete=order_result.get("fill_time_complete"))
            except Exception:
                pass  # no open outcome row is expected for positions not opened via approval
        else:
            try:
                stop_rec = db.get_position_stop(ticker, strict=True)
                rec_read = True
            except Exception as e:
                log.error(f"[{ticker}] Stop record unreadable after a manual sell: {e}")
                stop_rec, rec_read = None, False
            part_filled = filled_qty < float(qty) - 1e-6
            stop_qty = (_unworked_remainder(ticker, remaining, float(qty) - filled_qty, sell_floor)
                        if part_filled and stop_rec else remaining)
            if rec_read and not stop_rec:
                # No record (audit 11-06 21:36 #4): nothing protects the rest
                # and the retry can't price a stop.
                log.warning(f"[{ticker}] Manual sell left {remaining:g} shares with no stop on record")
                _alert_no_stop_record(ticker, "A manual sell", remaining, sell_floor)
            elif not rec_read:
                log.warning(f"[{ticker}] Manual sell: stop record unreadable; stop for the remaining shares queued")
                queued = False
                try:
                    tasks._queue_reprotect(
                        ticker, {"intent": "RESTORE",
                                 "id": local_order_id if (local_order_id or 0) > 0 else None,
                                 "floor": sell_floor},
                        fill_price or None)
                    queued = True
                except Exception as e:
                    log.error(f"[{ticker}] Could not queue the stop after the manual sell: {e}")
                try:
                    alert_module._send(
                        f"⚠️ MANUAL SELL STOP RECORD UNREADABLE — {ticker}\n"
                        f"{remaining:g} shares left. "
                        + ("The stop is retried on the next reconcile cycle." if queued else
                           "The stop retry could NOT be queued. Check TWS and protect the shares."))
                except Exception:
                    pass
            elif stop_qty <= 0:
                log.info(f"[{ticker}] Manual sell part-filled; the working sell covers the "
                         f"remaining {remaining:g} shares, no stop placed")
            elif stop_rec:
                guard_alerts = []
                try:
                    import risk_manager
                    replace_px = risk_manager._floored_level(
                        ticker, float(stop_rec["stop_price"]), sell_floor, fill_price,
                        "Stop re-place after a manual sell")
                    # Above-market guard, as on the TRIM re-place.
                    placed_px = risk_manager._stop_below_market(
                        ticker, replace_px, sell_floor, fill_price,
                        "Stop re-place after a manual sell", path="manual_sell_replace",
                        resting=[], price_is_fill=bool(order_result.get("fill_price")),
                        alerts_out=guard_alerts,
                        # Inside the sell's cancel-to-place window. No effect
                        # today: resting=[] is never an unread set.
                        cancel_window=True)
                    new_stop = tasks.manage_stop_place(ticker, stop_qty, placed_px,
                                                       market_price=fill_price)
                    _record_placed_stop(   # placed: a write failure is not "unprotected" (M227)
                        ticker, "Stop re-place after a manual sell", new_stop.get("order_id"),
                        [("order id", lambda: db.set_stop_broker_order_id(ticker, new_stop["order_id"], strict=True))]
                        + _raise_record_writes(ticker, replace_px, stop_rec["stop_price"], stop_rec))
                except Exception as e:
                    log.error(f"[{ticker}] Failed to re-place stop after manual sell: {e}")
                    # Queue and track it like the other failed re-places (M87).
                    try:
                        tasks._queue_reprotect(ticker, {"intent": "RESTORE", "floor": sell_floor}, None)
                    except Exception as e2:
                        log.error(f"[{ticker}] Could not queue the stop restore: {e2}")
                    try:
                        alert_module._send(
                            f"🚨 UNPROTECTED POSITION — {ticker}\nA manual sell filled but the stop "
                            f"for the remaining {remaining:g} shares failed. It is queued and retried "
                            f"every reconcile cycle; place stop @ ${float(stop_rec['stop_price']):.2f} "
                            f"manually if it isn't back within ~15 min.")
                    except Exception:
                        pass
                    tasks.open_manual_action(ticker, f"re-place the stop @ "
                                                     f"${float(stop_rec['stop_price']):.2f} after a manual sell")
                if guard_alerts:   # sent after the place; the guard ran, so risk_manager is imported
                    risk_manager._send_guard_alerts(ticker, guard_alerts)
    elif order_intent == "MANUAL_ADD" and (add_rec := _stop_record_or_none(ticker)):
        # Added to a held position: keep its stop record (a fresh ATR stop
        # from this fill could loosen it) and protect the whole position at
        # that level, not just the new shares (professor M115).
        stop_price = float(add_rec["stop_price"])
        placed = None
        add_out: dict = {}
        try:
            placed = tasks._reprotect_after_late_sell(ticker, {}, None, from_queue=True,
                                                      expect_at_least=held_before + filled_qty,
                                                      outcome_out=add_out)
        except Exception as e:
            log.error(f"[{ticker}] Re-protecting after a manual ADD failed: {e}")
        if placed is not True:
            try:
                tasks._queue_reprotect(ticker, {"intent": "BUY"}, None)
            except Exception as e:
                log.error(f"[{ticker}] Could not queue the stop retry: {e}")
            # The old stop may already be cancelled, or not cover the new
            # shares: treat the position as unprotected until a retry lands.
            # A wait that cancelled nothing while the resting stops (not
            # being cancelled) still cover the shares held before the ADD:
            # only the added shares may be bare.
            cover = add_out.get("cover")
            whole = held_before + filled_qty
            try:
                if cover is not None and held_before > 0 and cover >= held_before - 1e-6:
                    alert_module._send(
                        f"⚠️ STOP NOT YET RESIZED — {ticker}\nManual ADD filled; the old stop "
                        f"still rests and covers {cover:g} of {whole:g} shares, but the stop for "
                        f"the whole position (@ ${stop_price:.2f}) isn't confirmed, so the added "
                        f"shares may be bare. It is queued and retried every reconcile cycle; "
                        f"place it manually if it isn't back within ~15 min.")
                else:
                    alert_module._send(
                        f"🚨 UNPROTECTED POSITION — {ticker}\nManual ADD filled, but the stop for "
                        f"the whole position (@ ${stop_price:.2f}) isn't confirmed. It is queued "
                        f"and retried every reconcile cycle; place it manually if it isn't back "
                        f"within ~15 min.")
            except Exception:
                pass
            tasks.open_manual_action(ticker, f"confirm the stop @ ${stop_price:.2f} covers the whole "
                                             f"position after a manual ADD")
    else:  # BUY — place an ATR stop and make the position visible to the monitor
        # The read before the order decides here; the read after a fill can
        # lag. MANUAL_ADD lands here when the ADD branch found no record.
        # MANUAL_BUY: the read before the order failed (professor 58j).
        pre_order = {"MANUAL_OPEN": "OPEN", "MANUAL_ADD": "ADD"}.get(order_intent)
        # MANUAL_OPEN: the read before the order showed nothing held.
        _note_stale_record(ticker, filled_qty, pre_order, path="manual",
                           decision_basis="pre_order_read" if pre_order else None,
                           held_before=0.0 if pre_order == "OPEN" else None)
        try:
            stop_price, stop_method = rm.calculate_stop(ticker, fill_price, bucket,
                                                        log_caller="post_fill")
        except Exception as e:
            log.warning(f"[{ticker}] calculate_stop failed: {e}")
            stop_price, stop_method = None, ""
        import math
        try:
            fill_ok = float(fill_price) > 0 and math.isfinite(float(fill_price))
        except (TypeError, ValueError):
            fill_ok = False
        if not stop_price and fill_ok:
            # Never leave a manual buy without a stop (professor M107): fall
            # back to a flat stop below the fill and say so, never above the
            # last quote (a stale fill price could otherwise put it there).
            stop_price = round(float(fill_price) * (1 - _MANUAL_FALLBACK_STOP_PCT), 2)
            if quote_price and stop_price >= quote_price:
                stop_price = round(quote_price * (1 - _MANUAL_FALLBACK_STOP_PCT), 2)
            stop_method = f"fallback flat {_MANUAL_FALLBACK_STOP_PCT:.0%} (ATR stop failed)"
            log.error(f"[{ticker}] ATR stop unavailable for a manual BUY; using {stop_method} @ ${stop_price:.2f}")
            try:
                alert_module._send(f"⚠️ {ticker}: manual BUY filled but the ATR stop couldn't be computed; "
                                   f"placing a fallback stop @ ${stop_price:.2f}. Review it.")
            except Exception:
                pass
        if not stop_price:
            log.error(f"[{ticker}] Manual BUY filled with no fill price and no stop")
            try:
                alert_module._send(f"🚨 UNPROTECTED POSITION — {ticker}\nManual BUY filled, but no stop "
                                   f"could be computed (no fill price). Place a stop manually now.")
            except Exception:
                pass
            tasks.open_manual_action(ticker, "place a stop after a manual BUY (no stop could be computed)")
        if stop_price:
            record_ok = _write_stop_record(
                ticker, entry_price=fill_price,
                stop_price=float(stop_price), stop_method=stop_method or "manual ATR stop",
                bucket=bucket, conviction=conviction, trail_distance_pct=None,
                entry_price_source="fill" if order_result.get("fill_price") else "quote",
            )
            stop_placed = False
            stop_outcome = "failed"   # for the record-missing alert
            for attempt in range(1, 4):
                try:
                    stop_result = tasks.manage_stop_place(ticker, filled_qty, float(stop_price),
                                                         market_price=fill_price)
                    _set_stop_order_id(ticker, stop_result["order_id"])
                    stop_placed, stop_outcome = True, "placed"
                    break
                except Exception as e:
                    log.warning(f"[{ticker}] Stop attempt {attempt}/3: {e}")
                    if type(e).__name__ == "SellExceedsPosition":
                        # Queued before the alert, as on the approval path.
                        _queue_stop_for_retry(ticker, filled_qty, float(stop_price), alert=False)
                        _alert_stop_refused(ticker, filled_qty, e)
                        stop_placed, stop_outcome = True, "queued"
                        break
                    if isinstance(e, tasks.OrdersCallUnknown):
                        _alert_stop_unknown(ticker, filled_qty, float(stop_price))  # C24
                        stop_placed, stop_outcome = True, "unknown"
                        break
                    if isinstance(e, tasks.OrdersCallExpired):
                        _queue_stop_for_retry(ticker, filled_qty, float(stop_price))  # A0453-3
                        stop_placed, stop_outcome = True, "queued"
                        break
                    if attempt < 3:
                        import time as _time
                        _time.sleep(2 * attempt)
            if not record_ok:
                _alert_stop_record_missing(ticker, filled_qty, float(stop_price), stop_outcome)
            if not stop_placed:
                try:
                    tasks._queue_reprotect(ticker, {"intent": "BUY"}, None)  # M87
                except Exception as e:
                    log.error(f"[{ticker}] Could not queue the stop retry: {e}")
                try:
                    alert_module._send(
                        f"🚨 UNPROTECTED POSITION — {ticker}\n"
                        f"Manual order filled but stop failed. It is queued and retried every "
                        f"reconcile cycle, but place stop @ ${stop_price:.2f} manually now."
                    )
                except Exception:
                    pass
                tasks.open_manual_action(ticker, f"place a stop @ ${float(stop_price):.2f} after a manual BUY")

    _stop_work_done(ticker, early)
    return {
        "success": True,
        "filled_qty": filled_qty,
        "fill_price": fill_price,
        "stop_price": float(stop_price) if stop_price else None,
        "message": f"{side} {filled_qty:g} {ticker} @ ~${fill_price:.2f}"
                   + (f", stop @ ${stop_price:.2f}" if stop_price else ""),
    }
