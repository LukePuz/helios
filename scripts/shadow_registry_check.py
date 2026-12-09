"""Row readout for the shadow registry (engineering inventory, not a study
analysis): for each batch shadow card and record card in helios-research
"08 Helios Engineering/shadow-registry.md" (STAGES) it reports

  - rows since the load date (--load-date; default BATCH_LOAD_DEFAULT, the
    batch-1124 load day; pass the deploy's restart time once known),
  - rows since the start of the last SESSIONS NYSE sessions (ET; the
    session in progress counts when today is one),
  - the newest row's time (all time, ET),
  - for a conditional stage that names one, its trigger's rows since
    max(load, the first of those sessions),
  - the switch as this clone's config.py loads it, and whether it records.

Each stage says how its rows should come (expect_rows):
  - always: rows every session (a daily task, or event verdicts). Silent
    when the switch records and no row is in the last SESSIONS sessions.
  - conditional: rows only when something happens (an ADD, a partial stop
    fill, a new earnings date). Silent only when its trigger (a named source,
    where one exists) had rows since max(load, the first of those sessions)
    and the stage had none in the same span. With no trigger rows, or no
    trigger named, 0 rows is expected: "no trigger yet", never silent.
  - alarm: rows only when something went wrong (a sub-check raised, an
    unusable high-water mark). Never silent; any row in the last SESSIONS
    sessions is flagged "alarm".
These are presence flags only: no readout or switch criterion is applied
here (those are Luke's), and no count is judged. A stage with no switch (it
always records, as shipped) shows "no switch".

Known ways a conditional stage reads "silent" when nothing is wrong:
  - a buy-triggered stage whose only OPEN/ADD approval in the span came from
    a path outside crew routing (a deferred retry, a manual approval);
  - add_loser_gate with ADD_LOSER_GATE_MODE "enforce": an approved ADD then
    carries no risk_json key (it ships as "shadow");
  - a trigger row seconds old when this runs, before its record is written;
  - same_day_consensus counts approvals only, though it is also written on
    the routing row: approvals are a lower bound for its trigger;
  - broker_sell_seen when reconcile booked the sell under its order id
    before the watch saw it (the watch then skips it; batch_verify's
    broker_sell_seen note lists such exits).

"Records" is mechanical: a True bool, or a mode other than "off". A switch
config lacks is "absent" (this clone predates the card), not recording; so
is a no-switch stage whose writer token is not in this clone's file.
The registry's default-off (env-controlled) features are not listed: their
rows are written while their switch is off, so "switch on" doesn't mean the
rows should be coming in.

Sources: signals, pending_approvals, orders and trades rows are this
TRADING_ENV only (approvals is_test excluded); activity_feed has no env
column, so a row is counted when its extra_json.env is this env or missing.
A card with two sources (recheck_contradiction, add-to-loser gate) sums them.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/shadow_registry_check.py [--load-date "2026-11-23 19:00"] [--json]

Read-only: SUPABASE_PORT must be 6543 (the transaction pooler; the script
exits otherwise). One transaction, SET TRANSACTION READ ONLY with a statement
timeout, then rolled back. Counts and times only: no prices, quantities or
account values.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

NY = ZoneInfo("America/New_York")
REQUIRED_PORT = "6543"
SESSIONS = 5
BATCH_LOAD_DEFAULT = "2026-11-23"          # batch-1124 load day (Mon evening restart)
STATEMENT_TIMEOUT_MS = 15000

# Row sources. Each is (table, condition); the table fixes the time column
# and the env filter (_SQL_BASE).
_SIG = "signals"
_APR = "pending_approvals"
_ACT = "activity_feed"
_ORD = "orders"
_TRD = "trades"
_SQL_BASE = {
    _SIG: ("SELECT timestamp FROM signals WHERE trading_env = %(env)s AND ({cond}) "
           "AND timestamp >= %(since)s",
           "SELECT max(timestamp) FROM signals WHERE trading_env = %(env)s AND ({cond})"),
    _APR: ("SELECT timestamp FROM pending_approvals WHERE trading_env = %(env)s "
           "AND COALESCE(is_test, false) = false AND ({cond}) AND timestamp >= %(since)s",
           "SELECT max(timestamp) FROM pending_approvals WHERE trading_env = %(env)s "
           "AND COALESCE(is_test, false) = false AND ({cond})"),
    _ACT: ("SELECT ts FROM activity_feed WHERE COALESCE(extra_json->>'env', %(env)s) = %(env)s "
           "AND ({cond}) AND ts >= %(since)s",
           "SELECT max(ts) FROM activity_feed WHERE COALESCE(extra_json->>'env', %(env)s) = %(env)s "
           "AND ({cond})"),
    _ORD: ("SELECT created_at FROM orders WHERE trading_env = %(env)s AND ({cond}) "
           "AND created_at >= %(since)s",
           "SELECT max(created_at) FROM orders WHERE trading_env = %(env)s AND ({cond})"),
    _TRD: ("SELECT timestamp FROM trades WHERE trading_env = %(env)s AND ({cond}) "
           "AND timestamp >= %(since)s",
           "SELECT max(timestamp) FROM trades WHERE trading_env = %(env)s AND ({cond})"),
}
EXPECT = ("always", "conditional", "alarm")
TRIGGERS_KEY = "__triggers__"   # fetch's {stage: [trigger row times]}

# Triggers: rows that make a conditional stage due (a superset is avoided:
# each is a row the stage's writer runs on).
_BUY_APPROVALS = (_APR, "action IN ('OPEN', 'ADD')")
_ADD_APPROVALS = (_APR, "action = 'ADD'")
_ADD_FILLS = (_ORD, "side = 'BUY' AND intent = 'ADD' AND status IN ('filled', 'partial')")
# A BUY fill reconcile booked late (tasks._book_late_fill's trade row,
# _late_fill_reason). A trade_pending row whose stop work was already done
# ("the trade row failed") is booked without _book_late_fill, so it is left out.
_LATE_BUY_FILLS_COND = ("side = 'BUY' AND reason LIKE '%%Late-fill reconciled (%%' "
                        "AND reason NOT LIKE '%%(filled within the wait, the trade row failed)'")
_LATE_BUY_FILLS = (_TRD, _LATE_BUY_FILLS_COND)
# Of those, an OPEN's with a stored held count (tasks._late_fill_held_decide
# writes no row when orders.held_before_qty is NULL).
_LATE_OPEN_HELD_FILLS = (_TRD, _LATE_BUY_FILLS_COND + " AND order_row_id IN (SELECT id FROM orders "
                               "WHERE intent = 'OPEN' AND held_before_qty IS NOT NULL)")
# A SELL the bot did not place, booked by reconcile (tasks.py's untracked
# exit and partial-exit trade rows). Stops aren't in recorded_sell_order_ids,
# so a stop fill is one: the broker sell watch records it before this row.
_UNPLACED_SELLS = (_TRD, "side = 'SELL' AND (reason LIKE 'Reconciled exit — position closed at the "
                         "broker with no bot-initiated sell%%' OR reason LIKE 'Partial exit: a SELL "
                         "the bot did not place%%')")


def _stage(cond: str) -> tuple[str, str]:
    return (_ACT, f"stage = '{cond}'")


def _risk(key: str) -> tuple[str, str]:
    return (_APR, f"risk_json ? '{key}'")


def _et_session_sql(ts: str) -> str:
    """SQL that is true when ts (an ET timestamp expression) falls in an NYSE
    session as market_data.is_market_hours reads market_calendar: a weekday
    that is not a full-day holiday, 09:30 to 16:00, or to 13:00 on an early
    close, both ends included. Past CALENDAR_LAST_YEAR no holiday is listed."""
    from market_calendar import NYSE_EARLY_CLOSES, NYSE_HOLIDAYS
    hol = ", ".join(f"'{d.isoformat()}'" for d in sorted(NYSE_HOLIDAYS))
    early = ", ".join(f"'{d.isoformat()}'" for d in sorted(NYSE_EARLY_CLOSES))
    return (f"extract(isodow from {ts}) < 6 AND ({ts})::date NOT IN ({hol}) "
            f"AND ({ts})::time BETWEEN '09:30' AND "
            f"(CASE WHEN ({ts})::date IN ({early}) THEN '13:00' ELSE '16:00' END)::time")


_BRIEF_BUILT_ET = ("(provenance->'trigger'->>'brief_built_at')::timestamptz "
                   "AT TIME ZONE 'America/New_York'")


# One entry per record named on a registry card, in the registry's order.
# switch None: no switch, the record is always written as shipped; "writer"
# (file, token) is how a clone that predates it is told apart (writer_present).
# source_yield_feeds counts only rows whose per-feed breakdown was read
# (feeds is null when it was not).
STAGES = (
    {"stage": "held_exit_candidates", "card": "held-exit candidates",
     "switch": "HELD_EXIT_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "signal = 'TRIM_EXIT_RULE'"),
     "sources": ((_SIG, "signal = 'TRIM_EXIT_RULE' AND decision ? 'held_exit_candidates'"),)},
    {"stage": "plan_compiled_hit", "card": "plan compiled-level hits",
     "switch": "PLAN_COMPILED_HIT_SHADOW_ENABLED", "expect_rows": "conditional",
     "sources": (_stage("plan_compiled_hit"),)},
    {"stage": "rr_vs_stop", "card": "reward-to-risk vs the placed stop",
     "switch": "RR_VS_STOP_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": _BUY_APPROVALS, "sources": (_risk("rr_vs_stop"),)},
    {"stage": "add_loser_gate", "card": "add-to-loser gate",
     "switch": "ADD_LOSER_GATE_MODE", "expect_rows": "conditional", "trigger": _ADD_APPROVALS,
     "sources": (_risk("add_loser_gate"), _stage("add_loser_gate_shadow"))},
    {"stage": "recheck_contradiction", "card": "recheck contradiction",
     "switch": "RECHECK_CONTRADICTION_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": _BUY_APPROVALS,
     "sources": (_risk("recheck_contradiction"),
                 (_SIG, "decision ? 'recheck_contradiction'"))},
    {"stage": "story_dedup", "card": "story de-duplication and staleness",
     "switch": "STORY_DEDUP_SHADOW_ENABLED", "expect_rows": "always",
     "sources": ((_SIG, "provenance->'trigger' ? 'story_dedup'"),)},
    {"stage": "vol_target_shadow", "card": "volatility target and stop-in-sigmas",
     "switch": "VOL_TARGET_SIZING_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": _BUY_APPROVALS, "sources": (_risk("vol_target_shadow"),)},
    {"stage": "stop_vol", "card": "volatility target and stop-in-sigmas",
     "switch": "VOL_TARGET_SIZING_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": _BUY_APPROVALS, "sources": (_risk("stop_vol"),)},
    {"stage": "book_heat", "card": "book heat",
     "switch": "BOOK_HEAT_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": _BUY_APPROVALS, "sources": (_risk("book_heat"),)},
    {"stage": "add_lot_r", "card": "per-lot R at an ADD's stop",
     "switch": "ADD_LOT_R_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": _ADD_FILLS, "sources": (_stage("add_lot_r"),)},
    # Written only when a stop level is at or above the market price or no
    # price is usable (risk_manager._stop_guard_row): its writer runs on
    # every stop placement, so a placement trigger would read every normal
    # one as silent. An alarm, as in batch_verify.ALARM_STAGES.
    {"stage": "stop_above_market_guard", "card": "above-market stop guard",
     "switch": "STOP_GUARD_MODE", "expect_rows": "alarm",
     "sources": (_stage("stop_above_market_guard"),)},
    {"stage": "late_fill_expect", "card": "late BUY fill: wait for the cache",
     "switch": "LATE_FILL_EXPECT_MODE", "expect_rows": "conditional",
     "trigger": _LATE_BUY_FILLS, "sources": (_stage("late_fill_expect"),)},
    {"stage": "late_fill_held_before", "card": "late fill of an OPEN on a held ticker",
     "switch": "LATE_FILL_HELD_BEFORE_MODE", "expect_rows": "conditional",
     "trigger": _LATE_OPEN_HELD_FILLS, "sources": (_stage("late_fill_held_before"),)},
    {"stage": "entry_basis", "card": "ADD entry basis vs the bot's fills",
     "switch": "ENTRY_BASIS_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": _ADD_FILLS, "sources": (_stage("entry_basis"),)},
    {"stage": "verdict_vote_shadow", "card": "self-consistency vote on routed entries",
     "switch": "VERDICT_VOTE_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": _BUY_APPROVALS, "sources": (_stage("verdict_vote_shadow"),)},
    {"stage": "book_gap_risk", "card": "book overnight gap risk",
     "switch": "GAP_RISK_RECORD_ENABLED", "expect_rows": "always",
     "sources": (_stage("book_gap_risk"),)},
    {"stage": "book_deployment", "card": "book deployment vs the cash target",
     "switch": "BOOK_DEPLOYMENT_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": _stage("position_exit_frame"), "sources": (_stage("book_deployment"),)},
    # On every position_exit_frame row (tasks._add_open_risk_to_stop); the
    # trigger is those rows, so silent means frame rows without the key.
    {"stage": "open_risk_to_stop", "card": "open risk to the stop on the exit frame",
     "switch": "OPEN_RISK_TO_STOP_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": _stage("position_exit_frame"),
     "sources": ((_ACT, "stage = 'position_exit_frame' AND extra_json ? 'open_risk_book'"),)},
    # On every position_exit_frame row (tasks._exit_frame_plan_keys); the
    # trigger is those rows, so silent means frame rows without the key.
    {"stage": "exit_frame_plan", "card": "plan keys: the active plan on the exit frame, and REVISE fills",
     "switch": "PLAN_KEYS_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": _stage("position_exit_frame"),
     "sources": ((_ACT, "stage = 'position_exit_frame' AND extra_json ? 'plan_read'"),)},
    # On every position_exit_frame row (tasks._near_stop_record); the
    # trigger is those rows, so silent means frame rows without the record
    # (a failed record stores near_stop null, which doesn't count).
    {"stage": "near_stop", "card": "price distance above the stop in percent and ATRs",
     "switch": "NEAR_STOP_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": _stage("position_exit_frame"),
     "sources": ((_ACT, "stage = 'position_exit_frame' AND jsonb_typeof(extra_json->'near_stop') = 'object'"),)},
    # On every routed OPEN/ADD approval's correlation_cut
    # (crew._correlation_pairs_keys; pairs_basis is there on every path).
    {"stage": "correlation_pairs", "card": "correlation pairs checked and skipped",
     "switch": "CORRELATION_PAIRS_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": _BUY_APPROVALS,
     "sources": ((_APR, "risk_json->'correlation_cut' ? 'pairs_basis'"),)},
    # agents/plans.py's rung-edge record, three places. compile_plan's
    # output on every routed OPEN/ADD approval's plan_compiled (crew
    # _compiled_plan; rung_count is there on every compiled path).
    {"stage": "plan_edge_compiled", "card": "plan rung edges: compiled plan",
     "switch": "PLAN_EDGE_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": _BUY_APPROVALS,
     "sources": ((_APR, "risk_json->'plan_compiled' ? 'rung_count'"),)},
    # On the plan observation of an OPEN/ADD judged against an active plan;
    # the trigger is the sibling key classify writes on those verdicts.
    {"stage": "plan_add_trigger_now", "card": "plan rung edges: add trigger at the verdict's price",
     "switch": "PLAN_EDGE_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "provenance->'plan' ? 'price_vs_add_trigger_pct'"),
     "sources": ((_SIG, "provenance->'plan' ? 'add_trigger_now_status'"),)},
    # On the plan observation of a verdict that writes a plan.
    {"stage": "plan_ladder_snapshot", "card": "plan rung edges: ladder snapshot",
     "switch": "PLAN_EDGE_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "provenance->'plan'->>'relation' IN ('NEW_PLAN', 'SEEDED', 'REVISE')"),
     "sources": ((_SIG, "provenance->'plan' ? 'ladder_snapshot_status'"),)},
    # A held name's non-buy verdict that would have revised its plan.
    {"stage": "plan_amendment", "card": "plan amendment a non-OPEN/ADD verdict would make",
     "switch": "PLAN_AMENDMENT_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "provenance->'plan'->>'would_revise' = 'true' "
                       "AND provenance->'plan'->>'verdict_dir' <> 'buy'"),
     "sources": ((_SIG, "provenance->'plan' ? 'amendment'"),)},
    {"stage": "feed_health", "card": "ingestion feed health",
     "switch": "FEED_HEALTH_ENABLED", "expect_rows": "always",
     "sources": (_stage("feed_health"),)},
    {"stage": "broker_sell_seen", "card": "broker sells the bot did not place",
     "switch": "BROKER_SELL_WATCH_ENABLED", "expect_rows": "conditional",
     "trigger": _UNPLACED_SELLS, "sources": (_stage("broker_sell_seen"),)},
    {"stage": "hwm_guard", "card": "unusable high-water mark",
     "switch": "HWM_GUARD_MODE", "expect_rows": "alarm", "sources": (_stage("hwm_guard"),)},
    {"stage": "risk_subcheck_fail", "card": "concentration sub-check failures",
     "switch": "RISK_SUBCHECK_FAIL_MODE", "expect_rows": "alarm",
     "sources": (_stage("risk_subcheck_fail"),)},
    {"stage": "entry_ref_age", "card": "entry price-reference age",
     "switch": None, "writer": ("execution.py", '"entry_ref_age"'),
     "expect_rows": "conditional",
     "trigger": (_ORD, "side = 'BUY' AND intent IN ('OPEN', 'ADD')"),
     "sources": (_stage("entry_ref_age"),)},
    {"stage": "stop_slippage_partial", "card": "partial stop fill slippage",
     "switch": None, "writer": ("tasks.py", '"stop_slippage_partial"'),
     "expect_rows": "conditional",
     "trigger": (_TRD, "side = 'SELL' AND reason LIKE 'Partial exit%%'"),
     "sources": (_stage("stop_slippage_partial"),)},
    {"stage": "fundamentals_changes", "card": "fundamentals refresh changes",
     "switch": None, "writer": ("tasks.py", '"fundamentals_changes"'),
     "expect_rows": "always",
     "sources": (_stage("fundamentals_changes"),)},
    # One row per trade ladder refresh (17:15 ET), record only.
    {"stage": "dcf_branch", "card": "DCF growth branch and step",
     "switch": None, "writer": ("agents/valuation_audit.py", 'DCF_BRANCH_STAGE = "dcf_branch"'),
     "expect_rows": "always",
     "sources": (_stage("dcf_branch"),)},
    {"stage": "source_yield_feeds", "card": "per-feed news yield",
     "switch": None, "writer": ("tasks.py", '"feed_drops"'),
     "expect_rows": "always",
     "sources": ((_ACT, "stage = 'source_yield' AND jsonb_typeof(extra_json->'feeds') = 'object'"),)},
    {"stage": "earnings_event_record", "card": "per-event earnings records",
     "switch": None, "writer": ("ingestion/earnings_events.py", '"earnings_event_record"'),
     "expect_rows": "conditional",
     "sources": (_stage("earnings_event_record"),)},
    {"stage": "order_quote", "card": "quote a market order was sent on",
     "switch": None, "writer": ("ibkr.py", '"order_quote"'),
     "expect_rows": "conditional",
     "trigger": (_ORD, "order_type = 'MARKET'"), "sources": (_stage("order_quote"),)},
    # Also written on the routing row (signals decision), so approvals are a
    # lower bound for its trigger: silent means approvals without the key.
    {"stage": "same_day_consensus", "card": "same-day consensus on OPEN/ADD routing",
     "switch": "SAME_DAY_CONSENSUS_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": _BUY_APPROVALS, "sources": (_risk("same_day_consensus"),)},
    # On every analyst verdict with a model reply (signals decision); the
    # trigger is those verdicts, so silent means replies without the key.
    {"stage": "source_mix", "card": "external sources vs the corroboration gate",
     "switch": None, "writer": ("agents/analyst.py", '"source_mix"'),
     "expect_rows": "conditional", "trigger": (_SIG, "decision ? 'model_output'"),
     "sources": ((_SIG, "decision ? 'source_mix'"),)},
    # On every verdict's regime_used (agents/analyst.py _regime_inputs_record);
    # the trigger is the rows with regime_used, so silent means rows without it.
    {"stage": "regime_inputs", "card": "regime inputs unavailable and the vix_gap reason",
     "switch": None, "writer": ("agents/analyst.py", '"vix_gap_reason"'),
     "expect_rows": "conditional", "trigger": (_SIG, "provenance ? 'regime_used'"),
     "sources": ((_SIG, "provenance->'regime_used' ? 'vix_gap_reason'"),)},
    # On a held name's analyst verdict (agents/analyst.py _held_udr_record),
    # written in the same block as tighten_sizing_shadow; the trigger is
    # those verdicts, so silent means held verdicts without the key.
    {"stage": "held_udr", "card": "held verdict: UDR at entry vs now",
     "switch": None, "writer": ("agents/analyst.py", '"held_udr"'),
     "expect_rows": "conditional", "trigger": (_SIG, "provenance ? 'tighten_sizing_shadow'"),
     "sources": ((_SIG, "provenance ? 'held_udr'"),)},
    # Written by a side thread after each verdict on config.NEWS_TIMELINE_PATHS
    # (event, scan and the three held-review paths), so a verdict seconds old
    # reads silent until its row lands.
    {"stage": "news_timeline", "card": "ticker news timeline (last 7 days)",
     "switch": "NEWS_TIMELINE_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "decision ? 'model_output' "
                       "AND provenance->'trigger'->>'path' IN ('event', 'daily_scan', "
                       "'scheduled_review', 'earnings_review', 'plan_level_review', "
                       "'red_flag_review')"),
     "sources": (_stage("news_timeline"),)},
    # On the plan observation (signals provenance.plan) of a verdict that
    # writes a NEW_PLAN or SEEDED plan; the trigger is those verdicts.
    {"stage": "plan_ledger_record", "card": "plan re-seed after an invalidation breach",
     "switch": "PLAN_RESEED_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "provenance->'plan'->>'relation' IN ('NEW_PLAN', 'SEEDED')"),
     "sources": ((_SIG, "provenance->'plan' ? 'reseed'"),)},
    # On the plan observation of a REVISE verdict (agents/plans.py
    # _revise_execution_record); the trigger is those verdicts.
    {"stage": "plan_revise_fill", "card": "plan keys: the active plan on the exit frame, and REVISE fills",
     "switch": "PLAN_KEYS_RECORD_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "provenance->'plan'->>'relation' = 'REVISE'"),
     "sources": ((_SIG, "provenance->'plan' ? 'revise_fill_check'"),)},
    # On the plan observation of a held event verdict (agents/analyst.py, from
    # agents/adverse_vs_plan.py); the trigger is those verdicts, so silent
    # means held event verdicts without the key.
    {"stage": "adverse_vs_plan", "card": "held event verdict beside the plan's primary risk (resolution-catalyst flag)",
     "switch": None, "writer": ("agents/analyst.py", '"adverse_vs_plan"'),
     "expect_rows": "conditional",
     "trigger": (_SIG, "provenance->'trigger'->>'path' = 'event' "
                       "AND provenance->'plan'->>'held' = 'true'"),
     "sources": ((_SIG, "provenance->'plan' ? 'adverse_vs_plan'"),)},
    # On the provenance of every SCREENED_OUT row that has one (crew.py, from
    # agents/own_ticker.py); the trigger is those rows.
    {"stage": "own_ticker_rejected", "card": "own-ticker new fact screened out on other names",
     "switch": None, "writer": ("agents/own_ticker.py", '"own_ticker_rejected"'),
     "expect_rows": "conditional",
     "trigger": (_SIG, "signal = 'SCREENED_OUT' AND provenance IS NOT NULL"),
     "sources": ((_SIG, "provenance ? 'own_ticker_rejected'"),)},
    # On the provenance of every SCREENED_OUT row that has one (crew.py, from
    # agents/material_event.py); the trigger is those rows. The deal record
    # it feeds is a system_state key (deal_state_<env>), not counted here.
    {"stage": "material_event_terms", "card": "deal / offering / guidance / management / legal / credit-rating terms in a screened-out title",
     "switch": None, "writer": ("agents/material_event.py", '"material_event_terms"'),
     "expect_rows": "conditional",
     "trigger": (_SIG, "signal = 'SCREENED_OUT' AND provenance IS NOT NULL"),
     "sources": ((_SIG, "provenance ? 'material_event_terms'"),)},
    # Beside fallback_reason on a SCREENED_OUT row the keyword fallback
    # judged (agents/screener.py); the trigger is those rows. A screened-in
    # fallback item carries it as trigger.screener_fallback_cause instead.
    {"stage": "screen_fallback_cause", "card": "why a screen fell back to keywords (7B timeout, refused, bad reply)",
     "switch": None, "writer": ("agents/screener.py", '"fallback_cause"'),
     "expect_rows": "conditional",
     "trigger": (_SIG, "signal = 'SCREENED_OUT' AND provenance ? 'fallback_reason'"),
     "sources": ((_SIG, "provenance ? 'fallback_cause'"),)},
    # On the provenance of every screen with one (agents/screener.py, from
    # agents/filing_lag.py): SCREENED_IN and SCREENED_OUT rows, tagged
    # false on most.
    {"stage": "filing_lag_tag", "card": "13F / holdings / insider-trade title beside new_fact",
     "switch": None, "writer": ("agents/screener.py", '"filing_lag_tag"'),
     "expect_rows": "always",
     "sources": ((_SIG, "provenance ? 'filing_lag_tag'"),)},
    # On the provenance of every screen (agents/screener.py, from
    # agents/dated_event.py): the dates and weekdays a title names; null on
    # most.
    {"stage": "dated_event", "card": "dates, weekdays and event words a screened title names",
     "switch": None, "writer": ("agents/screener.py", '"dated_event"'),
     "expect_rows": "always",
     "sources": ((_SIG, "provenance ? 'dated_event'"),)},
    # On the decision of every SCREENED_IN and SCREENED_OUT row (agents/crew.py:
    # published_at_fields): the feed's published_at as given, with its status
    # ("absent" on sources that don't set it).
    {"stage": "screen_published_at", "card": "the item's feed published_at on each screen row",
     "switch": None, "writer": ("agents/crew.py", '"published_at_status"'),
     "expect_rows": "always",
     "sources": ((_SIG, "decision ? 'published_at_status'"),)},
    # On the trigger of every event verdict (agents/crew.py:
    # _price_predates_event_record, beside row 9's derived stale flag; the
    # hours are None when either time is unknown), as story_dedup is.
    {"stage": "price_predates_event", "card": "brief price time vs the item's time (hours)",
     "switch": None, "writer": ("agents/crew.py", '"price_predates_event_h"'),
     "expect_rows": "always",
     "sources": ((_SIG, "provenance->'trigger' ? 'price_predates_event_h'"),)},
    # Only events whose ticker has a held related symbol write a row, so no
    # trigger is named: 0 rows reads "no trigger yet".
    {"stage": "target_anchor", "card": "bull target vs the brief's targets",
     "switch": "TARGET_ANCHOR_RECORD_ENABLED", "expect_rows": "always",
     "sources": ((_SIG, "decision ? 'target_anchor'"),)},
    {"stage": "downside_anchor", "card": "downside vs the brief's support / stop / 52-week low",
     "switch": "DOWNSIDE_ANCHOR_RECORD_ENABLED", "expect_rows": "always",
     "sources": ((_SIG, "decision ? 'downside_anchor'"),)},
    {"stage": "read_through", "card": "read-through to held names",
     "switch": "READ_THROUGH_RECORD_ENABLED", "expect_rows": "conditional",
     "sources": (_stage("read_through"),)},
    # Nightly after the price refresh, per gate-blocked buy: a reclaim row once,
    # forward rows at 5/10/20 sessions, an expired row. No trigger named: the
    # first row of a block comes sessions after it, so a block with no row yet
    # is not "silent".
    {"stage": "entry_gate_reclaim_shadow", "card": "reclaim of gate-blocked buys",
     "switch": "ENTRY_GATE_RECLAIM_SHADOW_ENABLED", "expect_rows": "conditional",
     "sources": (_stage("entry_gate_reclaim_shadow"),)},
    # On the route's ENTRY_GATE_BLOCKED row (a deferred retry's block, which
    # carries entry_gate.path, gets none: its approval has the real sizing).
    {"stage": "would_be_sizing", "card": "would-be sizing of gate-blocked buys",
     "switch": "BLOCKED_SIZING_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "signal = 'ENTRY_GATE_BLOCKED' AND NOT (decision->'entry_gate' ? 'path')"),
     "sources": ((_SIG, "signal = 'ENTRY_GATE_BLOCKED' AND decision ? 'would_be_sizing'"),)},
    # Inside story_dedup on every event verdict (version 2 of that record).
    {"stage": "story_dedup_event_cluster", "card": "event cluster of event verdicts",
     "switch": "STORY_DEDUP_SHADOW_ENABLED", "expect_rows": "always",
     "sources": ((_SIG, "provenance->'trigger'->'story_dedup' ? 'event_cluster'"),)},
    # Beside it in the same record on every event verdict (its own version).
    {"stage": "story_dedup_overlap_cluster", "card": "overlap cluster of event verdicts",
     "switch": "STORY_DEDUP_SHADOW_ENABLED", "expect_rows": "always",
     "sources": ((_SIG, "provenance->'trigger'->'story_dedup' ? 'overlap_cluster'"),)},
    # One row per daily scan pass (09:35 ET, Mon-Fri), after its enqueue.
    {"stage": "scan_tier_funnel", "card": "daily scan funnel by watchlist tier",
     "switch": "SCAN_TIER_FUNNEL_RECORD_ENABLED", "expect_rows": "always",
     "sources": (_stage("scan_tier_funnel"),)},
    # On decision.catalyst_check of every full verdict; non-null only when the
    # catalyst names earnings with a day date and the dates read worked. The
    # trigger's "earnings" match is a subset of the writer's wording rule.
    {"stage": "earnings_claim", "card": "earnings claim vs the earnings calendars",
     "switch": None, "writer": ("earnings_claim.py", '"earnings_claim_unmatched"'),
     "expect_rows": "conditional",
     "trigger": (_SIG, "decision->'model_output'->'catalyst'->>'event' ~* 'earnings' "
                       "AND decision->'model_output'->'catalyst'->>'date' "
                       "~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'"),
     "sources": ((_SIG, "decision->'catalyst_check'->>'earnings_claim_unmatched' IS NOT NULL"),)},
    # On decision.catalyst_check of every full verdict, from the same reads.
    {"stage": "catalyst_kind", "card": "catalyst date vs the verdict day and the calendars",
     "switch": None, "writer": ("earnings_claim.py", '"catalyst_kind"'),
     "expect_rows": "always",
     "sources": ((_SIG, "decision->'catalyst_check' ? 'catalyst_kind'"),)},
    # Nightly only (agents/crew.py:_check_unrouted_verdict_forwards, after the
    # price refresh). No trigger: a record's first row (forward_5) comes 5
    # sessions after its verdict, and an off-watchlist name only ever gets
    # expired, so a verdict with no row yet isn't silent.
    {"stage": "unrouted_verdict_forward_shadow", "card": "forward closes after non-routed verdicts",
     "switch": "UNROUTED_VERDICT_FORWARD_SHADOW_ENABLED", "expect_rows": "conditional",
     "sources": (_stage("unrouted_verdict_forward_shadow"),)},
    {"stage": "source_health", "card": "per-source data health",
     "switch": "SOURCE_HEALTH_RECORD_ENABLED", "expect_rows": "always",
     "sources": (_stage("source_health"),)},
    {"stage": "reconcile_trim_fresh_check", "card": "fresh read before a reconcile trim",
     "switch": "RECONCILE_TRIM_FRESH_CHECK_MODE", "expect_rows": "conditional",
     "sources": (_stage("reconcile_trim_fresh_check"),)},
    # Inside story_dedup on every event verdict while both switches are on.
    {"stage": "story_cluster", "card": "story clusters of event verdicts",
     "switch": "STORY_CLUSTER_SHADOW_ENABLED", "expect_rows": "always",
     "sources": ((_SIG, "provenance->'trigger'->'story_dedup' ? 'story_cluster'"),)},
    # On a held name's screener override (SCREENED_IN) or its cooldown skip
    # (SCREENED_OUT); null on every other screener row. The trigger is those rows.
    {"stage": "held_override_ticker", "card": "held-override item tied to the ticker by the 7B",
     "switch": None, "writer": ("agents/screener.py", '"held_override_ticker"'),
     "expect_rows": "conditional",
     "trigger": (_SIG, "(signal = 'SCREENED_IN' AND provenance->>'override' = 'held_negative_or_rating') "
                       "OR (signal = 'SCREENED_OUT' AND "
                       "provenance->'would_pass_held_negative'->>'override_skipped' = 'cooldown')"),
     "sources": ((_SIG, "jsonb_typeof(provenance->'held_override_ticker') = 'object'"),)},
    # On every 72B verdict row (signals decision) while the switch is on,
    # whatever the action (agents/crew.py:_gate_route_record).
    {"stage": "gate_route", "card": "would the live buy gates block this name (gate-aware routing)",
     "switch": "GATE_ROUTE_SHADOW_ENABLED", "expect_rows": "always",
     "sources": ((_SIG, "jsonb_typeof(decision->'gate_route') = 'object'"),)},
    # On a held name's SCREENED_OUT row that the override didn't fire on
    # (agents/screener.py:_wider_tone_record); null on every other screener
    # row. The trigger is those rows. The live tone lists it widens
    # (title_tone, TONE_SHA) route the held-negative override, so a change to
    # them changes which held items reach the analyst: sample-affecting.
    {"stage": "tone_wider", "card": "held-override with wider tone words (record only; the live "
                                    "tone lists, TONE_SHA, are sample-affecting)",
     "switch": "TONE_WIDER_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "signal = 'SCREENED_OUT' AND provenance->>'held' = 'true'"),
     "sources": ((_SIG, "jsonb_typeof(provenance->'would_override_wider_tone') = 'object'"),)},
    # On a held name's SCREENED_OUT row (agents/screener.py:
    # _held_own_name_record, audit 2026-12-08 11:23 #4); null on every other
    # screener row. Always on, no switch.
    {"stage": "held_own_name", "card": "held name's screened-out own-name item and its material-news "
                                       "words (record only)",
     "switch": None, "writer": ("agents/screener.py", '"held_own_name_shadow"'),
     "expect_rows": "conditional",
     "trigger": (_SIG, "signal = 'SCREENED_OUT' AND provenance->>'held' = 'true'"),
     "sources": ((_SIG, "jsonb_typeof(provenance->'held_own_name_shadow') = 'object'"),)},
    # On a held name's 72B verdict row (agents/stale_catalyst.py); a held
    # review (decision.held_review) always is one, so those rows trigger it.
    {"stage": "stale_catalyst_streak", "card": "held position's run of stale-catalyst verdicts",
     "switch": "STALE_CATALYST_STREAK_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "decision ? 'model_output' AND decision->>'held_review' = 'true'"),
     "sources": ((_SIG, "jsonb_typeof(decision->'stale_catalyst_streak') = 'object'"),)},
    # On every screener row with a title while the switch is on
    # (agents/title_xticker.py); screens run every session.
    {"stage": "title_xticker", "card": "same title screened for another ticker (record only)",
     "switch": "TITLE_XTICKER_SHADOW_ENABLED", "expect_rows": "always",
     "sources": ((_SIG, "jsonb_typeof(provenance->'title_xticker') = 'object'"),)},
    # One activity row per event verdict whose brief price was the latest
    # quote's stale daily-bar fallback in regular hours (queued by
    # agents/crew.py:_brief_yahoo_queue, written by tasks.
    # brief_price_yahoo_shadow on ops). The trigger is those verdicts, by the
    # brief build time in ET, in an NYSE session as the writer's
    # is_market_hours reads it (market_calendar: no holidays; 13:00 on an
    # early close), so a holiday or early-afternoon brief is not a trigger.
    {"stage": "brief_price_yahoo", "card": "Yahoo 1-minute bar beside a stale brief price",
     "switch": "BRIEF_PRICE_YAHOO_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": (_SIG, "provenance->'trigger'->>'brief_price_quote_source' = 'daily_fallback' "
                       "AND provenance->'trigger'->>'brief_price_is_stale' = 'true' "
                       "AND " + _et_session_sql(_BRIEF_BUILT_ET)),
     "sources": (_stage("brief_price_yahoo"),)},
    # At execute_approved's drift step (execution.py:_stale_sizing_drift_shadow),
    # a BUY sized on a stale, daily-bar or unknown-source price that passed the
    # guard. No trigger named: most such approvals stop earlier (the stale-quote
    # re-checks, a drift abort), so an approval with no row is not "silent".
    {"stage": "stale_sizing_drift", "card": "buy sized on a stale price that passed the drift guard",
     "switch": "STALE_SIZING_DRIFT_SHADOW_ENABLED", "expect_rows": "conditional",
     "sources": (_stage("stale_sizing_drift"),)},
    # One row per stale_sizing_drift row (published by execute_approved's
    # finally after the order, written by tasks.stale_sizing_yahoo_shadow on
    # ops), so those rows are its trigger. A task not started within its
    # 10 min expiry, or cut by its time limit before the write, leaves a
    # trigger with no row.
    {"stage": "stale_sizing_yahoo", "card": "Yahoo 1-minute bar beside a stale-sized buy",
     "switch": "STALE_SIZING_DRIFT_SHADOW_ENABLED", "expect_rows": "conditional",
     "trigger": _stage("stale_sizing_drift"), "sources": (_stage("stale_sizing_yahoo"),)},
    # One row per earnings calendar refresh (tasks.refresh_earnings_calendar,
    # weekdays 08:00 ET; ingestion/earnings_calendar.py:_record_earnings_checks).
    {"stage": "earnings_calendar_check", "card": "earnings calendar: checked per ticker, and the result",
     "switch": "EARNINGS_CHECK_RECORD_ENABLED", "expect_rows": "always",
     "sources": (_stage("earnings_calendar_check"),)},
    # One row per event sent to the held screen queue (tasks._record_screen_lane),
    # written only while SCREEN_HELD_PRIORITY_ENABLED is on. No trigger: a
    # held-ticker dispatch leaves no other row to key on, and a day with no
    # held-name news has no rows.
    {"stage": "screen_lane", "card": "held-name screening priority: the lane each event took",
     "switch": "SCREEN_HELD_PRIORITY_ENABLED", "expect_rows": "conditional",
     "sources": (_stage("screen_lane"),)},
)


# ---------------------------------------------------------------- pure parts

def _entry_funnel():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "entry_funnel.py")
    spec = importlib.util.spec_from_file_location("entry_funnel", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def session_window(now: datetime, n: int = SESSIONS) -> tuple[list[date], datetime]:
    """The last n NYSE sessions (today counts when it is one, so the session
    in progress is included) and the UTC start of the first one's rows
    (entry_funnel.window: from the day after the session before it)."""
    ef = _entry_funnel()
    d = now.astimezone(NY).date()
    while not ef._is_session(d):
        d -= timedelta(days=1)
    sessions = ef.sessions_until(d, n)
    start, _ = ef.window(sessions)
    return sessions, start


def parse_load(text: str | None) -> datetime:
    """'YYYY-MM-DD' (00:00) or 'YYYY-MM-DD HH:MM', ET; default BATCH_LOAD_DEFAULT."""
    text = (text or BATCH_LOAD_DEFAULT).strip()
    if len(text) <= 10:
        return datetime.combine(date.fromisoformat(text), time(0), tzinfo=NY)
    return datetime.fromisoformat(text).replace(tzinfo=NY)


def switch_state(cfg, name: str | None, writer_present: bool = True) -> dict:
    """{"value": the value as loaded (str), "records": bool}. A True bool or a
    mode other than "off" records; a name config lacks is "absent"; no
    switch (None) is "no switch" and records, or "absent" when the clone
    lacks its writer (writer_present False)."""
    if name is None:
        if not writer_present:
            return {"value": "absent", "records": False}
        return {"value": "no switch", "records": True}
    if not hasattr(cfg, name):
        return {"value": "absent", "records": False}
    v = getattr(cfg, name)
    if isinstance(v, bool):
        return {"value": str(v), "records": v}
    if isinstance(v, str):
        return {"value": v, "records": v.strip().lower() != "off"}
    return {"value": repr(v), "records": bool(v)}


def _aware(t):
    if t is None:
        return None
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t


def summarize(stage: dict, per_source: list[dict], load: datetime, window_start: datetime,
              switch: dict, trigger_times: list | None = None) -> dict:
    """One stage's line from its sources' rows. per_source: [{"times": [row
    times since min(load, window_start)], "newest": max time or None}].
    trigger_times: the stage's trigger rows over the same read (None when it
    names no trigger). The silent and alarm flags follow expect_rows (module
    docstring)."""
    load_u, win_u = load.astimezone(timezone.utc), window_start.astimezone(timezone.utc)
    span_u = max(load_u, win_u)
    times = [_aware(t) for s in per_source for t in s["times"] if t is not None]
    newest = [_aware(s["newest"]) for s in per_source if s.get("newest") is not None]
    n_window = sum(1 for t in times if t >= win_u)
    expect = stage.get("expect_rows", "always")
    n_trig = (sum(1 for t in trigger_times if t is not None and _aware(t) >= span_u)
              if trigger_times is not None else None)
    if expect == "always":
        silent = bool(switch["records"] and n_window == 0)
    elif expect == "conditional":
        silent = bool(switch["records"] and n_trig
                      and not any(t >= span_u for t in times))
    else:
        silent = False
    out = {"stage": stage["stage"], "card": stage["card"], "switch": stage["switch"],
           "switch_value": switch["value"], "records": switch["records"],
           "expect_rows": expect,
           "rows_since_load": sum(1 for t in times if t >= load_u),
           "rows_last_sessions": n_window,
           "trigger_rows": n_trig,
           "newest": max(newest).astimezone(NY).isoformat(timespec="minutes") if newest else None,
           "silent": silent,
           "alarm": bool(expect == "alarm" and n_window > 0),
           "no_trigger_yet": bool(expect == "conditional" and not silent and n_window == 0
                                  and not n_trig)}
    return out


def writer_present(root: str, writer) -> bool:
    """True when the clone at root has the stage's writer: writer is (file
    relative to root, token) and the file contains the token. No writer
    named: True. An unreadable file: False."""
    if not writer:
        return True
    try:
        with open(os.path.join(root, writer[0]), encoding="utf-8") as fh:
            return writer[1] in fh.read()
    except OSError:
        return False


def build(results: dict, cfg, load: datetime, window_start: datetime,
          root: str | None = None) -> list[dict]:
    """results: {stage: per_source list} (fetch). A stage missing from
    results (its read failed) gets read_error and counts of None. root:
    the clone whose writers a no-switch stage is checked against (None:
    not checked, every writer taken as present)."""
    lines = []
    triggers = results.get(TRIGGERS_KEY) or {}
    for st in STAGES:
        present = True if root is None else writer_present(root, st.get("writer"))
        sw = switch_state(cfg, st["switch"], present)
        got = results.get(st["stage"])
        if isinstance(got, Exception) or got is None:
            lines.append({"stage": st["stage"], "card": st["card"], "switch": st["switch"],
                          "switch_value": sw["value"], "records": sw["records"],
                          "expect_rows": st.get("expect_rows", "always"),
                          "rows_since_load": None, "rows_last_sessions": None,
                          "trigger_rows": None, "newest": None,
                          "silent": None, "alarm": None, "no_trigger_yet": None,
                          "read_error": type(got).__name__ if got is not None else "not read"})
            continue
        trig = triggers.get(st["stage"]) if st.get("trigger") else None
        lines.append(summarize(st, got, load, window_start, sw,
                               trig if st.get("trigger") else None))
    return lines


def render_text(lines: list[dict], meta: dict) -> str:
    out = [f"Shadow registry check — {meta['env']}, clone {meta['clone']}",
           f"Generated {meta['generated']} ET. Load date {meta['load']} ET. "
           f"Last {len(meta['sessions'])} sessions: {meta['sessions'][0]} .. {meta['sessions'][-1]} "
           f"(rows since {meta['window_start']} ET).",
           "silent: an always stage with no row in those sessions, or a conditional stage "
           "whose trigger had rows since the later of the load and the first session, with "
           "none of its own. alarm: an alarm stage with rows. Presence flags only.",
           ""]
    head = ("stage", "expect", "switch", "since load", f"last {len(meta['sessions'])}",
            "trigger", "newest (ET)", "")
    rows = []
    for ln in lines:
        if ln.get("read_error"):
            flag = f"read error: {ln['read_error']}"
        elif ln.get("silent"):
            flag = "silent"
        elif ln.get("alarm"):
            flag = "alarm"
        elif ln.get("no_trigger_yet"):
            flag = "no trigger yet"
        else:
            flag = ""
        sw = (f"{ln['switch']}={ln['switch_value']}" if ln["switch"]
              else ("no switch" if ln["switch_value"] == "no switch"
                    else "no switch, writer absent"))
        rows.append((ln["stage"], ln.get("expect_rows") or "always",
                     sw + ("" if ln["records"] else " (not recording)"),
                     "-" if ln["rows_since_load"] is None else str(ln["rows_since_load"]),
                     "-" if ln["rows_last_sessions"] is None else str(ln["rows_last_sessions"]),
                     "-" if ln.get("trigger_rows") is None else str(ln["trigger_rows"]),
                     ln["newest"] or "none", flag))
    widths = [max(len(r[i]) for r in rows + [head]) for i in range(len(head))]
    for r in [head] + rows:
        out.append("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    n_silent = sum(1 for ln in lines if ln.get("silent"))
    n_alarm = sum(1 for ln in lines if ln.get("alarm"))
    out += ["", f"{n_silent} silent, {n_alarm} alarm of {len(lines)} stages."]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- I/O

def fetch(conn, env: str, since: datetime) -> dict:
    """{stage: [{"times": [...], "newest": t}, ...]} for every STAGES entry,
    or {stage: exception} when its read failed, plus out[TRIGGERS_KEY] =
    {stage: [trigger row times since `since`]} for stages that name a
    trigger. One READ ONLY transaction, rolled back. Never writes."""
    out: dict = {TRIGGERS_KEY: {}}
    trig_rows: dict = {}
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            for st in STAGES:
                per = []
                try:
                    for table, cond in st["sources"]:
                        rows_sql, max_sql = _SQL_BASE[table]
                        args = {"env": env, "since": since}
                        cur.execute(rows_sql.format(cond=cond), args)
                        times = [r[0] for r in cur.fetchall()]
                        cur.execute(max_sql.format(cond=cond), args)
                        row = cur.fetchone()
                        per.append({"times": times, "newest": row[0] if row else None})
                    trig = st.get("trigger")
                    if trig:
                        if trig not in trig_rows:      # one read per trigger, shared
                            table, cond = trig
                            cur.execute(_SQL_BASE[table][0].format(cond=cond),
                                        {"env": env, "since": since})
                            trig_rows[trig] = [r[0] for r in cur.fetchall()]
                        out[TRIGGERS_KEY][st["stage"]] = list(trig_rows[trig])
                    out[st["stage"]] = per
                except Exception as e:
                    out[st["stage"]] = e
                    break           # a failed statement aborts the transaction
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
    return out


def _git_head(root: str) -> str:
    import subprocess
    try:
        return subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=10).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Rows per record in the shadow registry")
    ap.add_argument("--load-date", help="ET 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM'; "
                                        f"default {BATCH_LOAD_DEFAULT}")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT", "") != REQUIRED_PORT:
        print(f"SUPABASE_PORT must be {REQUIRED_PORT} (the transaction pooler); not reading.",
              file=sys.stderr)
        return 2
    import config
    import db
    now = datetime.now(timezone.utc)
    load = parse_load(args.load_date)
    sessions, win_start = session_window(now)
    conn = db._get_conn()
    try:
        results = fetch(conn, config.TRADING_ENV, min(load.astimezone(timezone.utc), win_start))
    finally:
        db._put_conn(conn)
    lines = build(results, config, load, win_start, ROOT)
    meta = {"env": config.TRADING_ENV, "clone": _git_head(ROOT),
            "generated": now.astimezone(NY).isoformat(timespec="minutes"),
            "load": load.isoformat(timespec="minutes"),
            "sessions": [d.isoformat() for d in sessions],
            "window_start": win_start.astimezone(NY).isoformat(timespec="minutes")}
    if args.json:
        print(json.dumps({"meta": meta, "stages": lines}, indent=2))
    else:
        print(render_text(lines, meta), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
