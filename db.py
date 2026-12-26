import contextvars
import json
import logging
import math
import os
import re
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import psycopg2.errors
import psycopg2.extras
import psycopg2.pool
from dotenv import load_dotenv

load_dotenv(dotenv_path=Path(__file__).parent / ".env")

# Scopes every position_stops read/write to the account this process is
# actually connected to -- added 2026-08-14 after switching a live-connected
# process onto a DB whose position_stops table only ever held paper-account
# rows. reconcile_stop_orders read those 41 paper stops, found none of them
# on the (empty) live account, concluded all 41 "disappeared with no
# matching SELL execution," alerted on every one, and deleted all 41
# records -- while the actual paper positions sat completely untouched at
# the broker the whole time. The table had no notion of which account a
# stop belonged to at all.
from config import TRADING_ENV

_pool: psycopg2.pool.ThreadedConnectionPool | None = None

_CREATE_TABLES = """
CREATE TABLE IF NOT EXISTS trades (
    id          SERIAL PRIMARY KEY,
    symbol      VARCHAR(10),
    trading_env VARCHAR(10) NOT NULL DEFAULT 'paper',
    side        VARCHAR(4),
    quantity    DECIMAL,
    price       DECIMAL,
    timestamp   TIMESTAMPTZ DEFAULT NOW(),
    reason      TEXT
);

CREATE TABLE IF NOT EXISTS signals (
    id          SERIAL PRIMARY KEY,
    symbol      VARCHAR(10),
    signal      VARCHAR(30),
    confidence  DECIMAL,
    timestamp   TIMESTAMPTZ DEFAULT NOW(),
    reasoning   TEXT
);

CREATE TABLE IF NOT EXISTS portfolio_snapshots (
    id             SERIAL PRIMARY KEY,
    timestamp      TIMESTAMPTZ DEFAULT NOW(),
    trading_env    VARCHAR(10) NOT NULL DEFAULT 'paper',
    total_value    DECIMAL,
    cash           DECIMAL,
    positions_json JSONB
);

CREATE TABLE IF NOT EXISTS market_regime_log (
    id                   SERIAL PRIMARY KEY,
    timestamp            TIMESTAMPTZ DEFAULT NOW(),
    regime               VARCHAR(20),
    score                DECIMAL,
    confidence           DECIMAL,
    signals_json         JSONB,
    portfolio_impact_json JSONB,
    reasoning            TEXT
);

CREATE TABLE IF NOT EXISTS pending_approvals (
    id                  SERIAL PRIMARY KEY,
    timestamp           TIMESTAMPTZ DEFAULT NOW(),
    trading_env         VARCHAR(10) NOT NULL DEFAULT 'paper',
    ticker              VARCHAR(10),
    action              VARCHAR(10),
    conviction          INTEGER,
    thesis_bucket       VARCHAR(20),
    position_size_pct   DECIMAL,
    stop_loss_price     DECIMAL,
    entry_strategy      TEXT,
    reasoning           TEXT,
    analyst_json        JSONB,
    risk_json           JSONB,
    status              VARCHAR(20) DEFAULT 'PENDING',
    decided_at          TIMESTAMPTZ,
    telegram_message_id BIGINT,
    expires_at          TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS trade_outcomes (
    id              SERIAL PRIMARY KEY,
    approval_id     INTEGER REFERENCES pending_approvals(id),
    trading_env     VARCHAR(10) NOT NULL DEFAULT 'paper',
    ticker          VARCHAR(10),
    action          VARCHAR(10),
    conviction      INTEGER,
    thesis_bucket   VARCHAR(20),
    entry_price     DECIMAL,
    entry_date      TIMESTAMPTZ DEFAULT NOW(),
    review_30d_price DECIMAL,
    review_60d_price DECIMAL,
    review_90d_price DECIMAL,
    exit_price      DECIMAL,
    exit_date       TIMESTAMPTZ,
    outcome_pct     DECIMAL,
    was_correct     BOOLEAN,
    notes           TEXT
);

CREATE TABLE IF NOT EXISTS earnings_calendar (
    id           SERIAL PRIMARY KEY,
    ticker       VARCHAR(10),
    earnings_date DATE,
    confirmed    BOOLEAN DEFAULT FALSE,
    refreshed_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(ticker, earnings_date)
);

CREATE TABLE IF NOT EXISTS position_stops (
    id                  SERIAL PRIMARY KEY,
    ticker              VARCHAR(10),
    trading_env         VARCHAR(10) NOT NULL DEFAULT 'paper',
    entry_price         DECIMAL,
    stop_price          DECIMAL,
    stop_method         TEXT,
    trailing_active     BOOLEAN DEFAULT FALSE,
    trailing_high       DECIMAL,
    trail_distance_pct  DECIMAL,
    thesis_bucket       VARCHAR(20),
    conviction          INTEGER,
    opened_at           TIMESTAMPTZ DEFAULT NOW(),
    updated_at          TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (ticker, trading_env)
);

CREATE TABLE IF NOT EXISTS activity_feed (
    id          SERIAL PRIMARY KEY,
    ts          TIMESTAMPTZ DEFAULT NOW(),
    stage       VARCHAR(40),
    ticker      VARCHAR(10),
    message     TEXT,
    sentiment   VARCHAR(10) DEFAULT 'neutral',
    extra_json  JSONB
);

CREATE INDEX IF NOT EXISTS activity_feed_ts_idx ON activity_feed (ts DESC);

CREATE TABLE IF NOT EXISTS scanner_candidates (
    id                      SERIAL PRIMARY KEY,
    timestamp               TIMESTAMPTZ DEFAULT NOW(),
    ticker                  VARCHAR(10),
    scan_type               VARCHAR(20),
    composite_score         INTEGER,
    technical_score         INTEGER,
    momentum_score          INTEGER,
    catalyst_score          INTEGER,
    thesis_alignment_score  INTEGER,
    priority                VARCHAR(10),
    catalyst_detail         TEXT,
    passed_to_analyst       BOOLEAN,
    regime_at_scan          VARCHAR(20)
);

CREATE TABLE IF NOT EXISTS system_state (
    key         VARCHAR(200) PRIMARY KEY,
    value       TEXT,
    updated_at  TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS seen_items (
    id           SERIAL PRIMARY KEY,
    source       VARCHAR(30) NOT NULL,
    external_id  TEXT NOT NULL,
    first_seen   TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS ingestion_health (
    source           VARCHAR(30) PRIMARY KEY,
    last_success_at  TIMESTAMPTZ,
    last_item_count  INTEGER,
    last_error       TEXT,
    last_error_at    TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS fundamentals (
    ticker              VARCHAR(10) PRIMARY KEY,
    updated_at          TIMESTAMPTZ DEFAULT NOW(),
    revenue_growth_yoy  DECIMAL,
    gross_margin        DECIMAL,
    fcf_margin          DECIMAL,
    price_to_sales      DECIMAL,
    ev_to_ebitda        DECIMAL,
    forward_pe          DECIMAL,
    market_cap          DECIMAL,
    raw_json            JSONB
);

CREATE TABLE IF NOT EXISTS price_history (
    ticker      VARCHAR(10),
    date        DATE,
    open        DECIMAL,
    high        DECIMAL,
    low         DECIMAL,
    close       DECIMAL,
    volume      BIGINT,
    PRIMARY KEY (ticker, date)
);

CREATE INDEX IF NOT EXISTS price_history_ticker_date_idx ON price_history (ticker, date DESC);

CREATE TABLE IF NOT EXISTS orders (
    id                SERIAL PRIMARY KEY,
    broker_order_id   BIGINT,
    trading_env       VARCHAR(10) NOT NULL DEFAULT 'paper',
    ticker            VARCHAR(10),
    side              VARCHAR(4),
    order_type        VARCHAR(20),
    qty               DECIMAL,
    limit_price       DECIMAL,
    stop_price        DECIMAL,
    decision_price    DECIMAL,
    fill_price        DECIMAL,
    filled_qty        DECIMAL,
    slippage_pct      DECIMAL,  -- a fraction (0.013 = 1.3%), not a percent; name kept for compatibility
    status            VARCHAR(20) DEFAULT 'submitted',
    approval_id       INTEGER REFERENCES pending_approvals(id),
    parent_order_id   BIGINT,
    created_at        TIMESTAMPTZ DEFAULT NOW(),
    updated_at        TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS orders_ticker_idx ON orders (ticker, created_at DESC);

CREATE TABLE IF NOT EXISTS chat_history (
    id          SERIAL PRIMARY KEY,
    user_id     VARCHAR(30) NOT NULL,
    role        VARCHAR(10) NOT NULL,
    content     TEXT NOT NULL,
    timestamp   TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS chat_history_user_idx ON chat_history (user_id, timestamp DESC);
"""


_POOL_HEALTH_CHECK_INTERVAL_S = 60
_last_pool_health_check: float = 0.0
# Held only while a process builds its pool. Two threads (a task and the
# activity writer) used to both see no pool and build one each, opening a
# second session on the pooler at first use (screen children, 2026-11-24
# 05:00; roadmap 04e7). Re-created in a forked child, which must not inherit
# a lock another thread of the parent held at the fork.
_POOL_CREATE_LOCK = threading.Lock()


def _new_pool_create_lock_in_child() -> None:
    """After a fork, in the child: fresh pool locks (_POOL_CREATE_LOCK and
    _issued_lock, defined below), never ones a parent thread held."""
    global _POOL_CREATE_LOCK, _issued_lock
    _POOL_CREATE_LOCK = threading.Lock()
    _issued_lock = threading.Lock()


os.register_at_fork(after_in_child=_new_pool_create_lock_in_child)


def _get_pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _pool, _last_pool_health_check
    if _pool is not None:
        # Health check was previously run on EVERY _get_conn() call — an
        # extra network round-trip to Supabase per query, and the SELECT 1
        # opened a transaction that was never committed/rolled back before
        # putconn, so every checkout left a connection "idle in transaction"
        # (Supabase eventually reaps these, but under concurrent workers it
        # could exhaust the pool first). Now throttled to once/minute, and
        # rolled back explicitly.
        now = _time.monotonic()
        if now - _last_pool_health_check < _POOL_HEALTH_CHECK_INTERVAL_S:
            return _pool
        # A failed probe discards only the probed connection. closeall() here
        # closed connections other threads were still using, and their
        # putconn into the new pool raised "unkeyed connection", dropping
        # good reads and reporting committed writes as failed (audit
        # A1031-1653 N2). An exhausted pool is busy, not broken. A connection
        # lost mid-query comes back closed and the pool drops it on putconn.
        _last_pool_health_check = now
        try:
            conn = _pool.getconn()
        except psycopg2.pool.PoolError:
            return _pool
        except Exception as e:
            logging.warning(f"DB pool health check could not connect: {e}")
            return _pool
        try:
            conn.cursor().execute("SELECT 1")
            conn.rollback()
            _pool.putconn(conn)
        except Exception:
            logging.warning("DB pool health check failed — discarding that connection.")
            try:
                _pool.putconn(conn, close=True)
            except Exception:
                pass
        return _pool

    with _POOL_CREATE_LOCK:
        if _pool is not None:      # another thread built it while this one waited
            return _pool
        return _create_pool()


def _create_pool() -> psycopg2.pool.ThreadedConnectionPool:
    """Build this process's pool (called by _get_pool under _POOL_CREATE_LOCK).
    Logs the port and maxconn it uses, never the host or credentials, so the
    session/transaction pooler split shows per process."""
    global _pool, _last_pool_health_check
    maxconn = int(os.getenv("DB_MAXCONN", "5"))
    port = int(os.getenv("SUPABASE_PORT", "5432"))
    for attempt in range(1, 4):
        try:
            _pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=1,
                maxconn=maxconn,
                host=os.getenv("SUPABASE_HOST"),
                port=port,
                dbname=os.getenv("SUPABASE_DB", "postgres"),
                user=os.getenv("SUPABASE_USER", "postgres"),
                password=os.getenv("SUPABASE_PASSWORD"),
                sslmode="require",
                # Keep idle connections alive through the pooler and notice
                # dead ones in about a minute.
                keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
                # A connect that hangs (DNS, pooler) fails in 10 s instead of
                # waiting on the OS TCP timeout; the direct connections use 5 s
                # (audit 2026-11-07 05:07 #5).
                connect_timeout=10,
            )
            logging.info(f"DB connection pool created (port={port}, maxconn={maxconn}, "
                         f"pid={os.getpid()}).")
            _last_pool_health_check = _time.monotonic()
            return _pool
        except Exception as e:
            logging.warning(f"DB pool creation attempt {attempt}/3 failed: {e}")
            if attempt < 3:
                _time.sleep(2 ** attempt)  # 2s, 4s
    raise RuntimeError("Could not connect to PostgreSQL after 3 attempts.")


_issued: dict[int, tuple] = {}   # id(conn) -> (conn, the pool that issued it)
_issued_lock = threading.Lock()


def _get_conn():
    pool = _get_pool()
    conn = pool.getconn()
    with _issued_lock:
        _issued[id(conn)] = (conn, pool)
    return conn


def _put_conn(conn) -> None:
    """Return a connection to the pool that issued it, with no health check
    (that could swap the pool mid-use, audit A1031-1653 N2). If that pool is
    gone or refuses it, close the connection instead of raising: the caller's
    work already finished."""
    with _issued_lock:
        entry = _issued.pop(id(conn), None)
    pool = entry[1] if entry is not None and entry[0] is conn else _pool
    try:
        if pool is None or pool.closed:
            raise psycopg2.pool.PoolError("pool gone")
        pool.putconn(conn)
        return
    except psycopg2.pool.PoolError:
        pass
    except Exception:
        # putconn's rollback of a dead connection raises before it frees the
        # slot; with no pool rebuild, maxconn of those would leave the pool
        # exhausted for good. close=True frees the slot without the rollback.
        try:
            pool.putconn(conn, close=True)
            return
        except Exception:
            pass
    try:
        conn.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Versioned migrations
#
# Each entry is (version, sql). Applied in order, tracked in schema_version
# so re-running init_db() (every process start) is a no-op after the first
# time instead of re-executing every ALTER on every boot. All statements
# remain idempotent (IF NOT EXISTS) as a second line of defense, but the
# version table means `python scripts/setup_db.py` / init_db() logs exactly which
# migrations are new versus already-applied, instead of that being invisible.
# ---------------------------------------------------------------------------
_MIGRATIONS: list[tuple[int, str]] = [
    (1, "ALTER TABLE pending_approvals ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;"),
    (2, "ALTER TABLE pending_approvals ADD COLUMN IF NOT EXISTS decided_at TIMESTAMPTZ;"),
    (3, "ALTER TABLE pending_approvals ADD COLUMN IF NOT EXISTS telegram_message_id BIGINT;"),
    (4, "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS broker_order_id BIGINT;"),
    (5, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS entry_benchmark_price DECIMAL;"),
    (6, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS exit_benchmark_price DECIMAL;"),
    (7, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS benchmark_return_pct DECIMAL;"),
    (8, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS alpha_pct DECIMAL;"),
    (9, "ALTER TABLE portfolio_snapshots ADD COLUMN IF NOT EXISTS benchmark_json JSONB;"),
    # signal VARCHAR(10) silently rejected every log_signal() call using a
    # custom signal type longer than 10 chars — CATALYST_BLOCKED (16),
    # COOLDOWN_SKIPPED (17), SCREENED_OUT (12), SELL_NO_POSITION (17) have
    # all been failing (caught and logged, not crashing the caller, but
    # never actually written) since each was introduced. Found 2026-07-16
    # while testing the screener split.
    (10, "ALTER TABLE signals ALTER COLUMN signal TYPE VARCHAR(30);"),
    # Decomposes the single 1-10 conviction into four independently-
    # calibratable components (see agents/analyst.py's sub-score rubric and
    # get_subscore_calibration below) — added 2026-07-17 so "conviction-8
    # calls underperform" can become "catalyst_quality-5 calls underperform,
    # valuation calls are fine" instead of one blended, less actionable number.
    (11, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS thesis_strength INTEGER;"),
    (12, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS catalyst_quality INTEGER;"),
    (13, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS valuation_risk_reward INTEGER;"),
    (14, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS data_completeness INTEGER;"),
    # Chase risk (agents/chase_risk.py) — deterministic "good thesis, bad
    # entry price" sub-score from Ichimoku Kijun-sen distance, added
    # 2026-07-25, informational only (doesn't affect sizing/gating yet).
    (15, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS chase_risk INTEGER;"),
    (16, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS chase_risk_pct_from_kijun DECIMAL;"),
    # Price action / volume (agents/price_action.py) — deterministic swing-
    # structure + 200DMA-slope + OBV-volume-confirmation sub-score, added
    # 2026-07-26. Already wired into the scanner's composite_score (a real
    # behavior change to screening); this column just makes it trackable/
    # calibratable against real outcomes the same way the other sub-scores are.
    (17, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS price_action INTEGER;"),
    (18, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS price_action_structure VARCHAR(20);"),
    # Sector-specific regime (agents/market_regime.py's assess_sector_regime,
    # added 2026-07-26 after finding the overall SPY-based regime stayed
    # "Neutral" throughout the real June 2026 tech/semis rotation -- SOXX
    # ran +29% vs SPY over 5 weeks then reversed -10% relative in 4 sessions
    # while SPY itself barely moved. regime_type distinguishes rows in the
    # same table rather than standing up a parallel one; NULL/'overall' on
    # every existing row is the pre-existing behavior.
    (19, "ALTER TABLE market_regime_log ADD COLUMN IF NOT EXISTS regime_type VARCHAR(20) DEFAULT 'overall';"),
    (20, "ALTER TABLE market_regime_log ADD COLUMN IF NOT EXISTS sector_etf VARCHAR(10);"),
    # New table, not a repurposed one -- scanner_candidates' schema
    # (catalyst_score, thesis_alignment_score computed from an existing
    # watchlist tier/role entry) doesn't apply to tickers that aren't on
    # the watchlist yet, which is exactly what agents/candidate_scanner.py
    # screens. Added 2026-07-26.
    (21, """
        CREATE TABLE IF NOT EXISTS watchlist_candidates (
            id                SERIAL PRIMARY KEY,
            ticker            VARCHAR(10) NOT NULL,
            gics_sector       VARCHAR(50),
            movement_score    INTEGER,
            thesis_match_score INTEGER,
            composite_score   INTEGER,
            matched_thesis    VARCHAR(50),
            notes             TEXT,
            scanned_at        TIMESTAMPTZ DEFAULT NOW()
        );
    """),
    (22, "CREATE INDEX IF NOT EXISTS idx_watchlist_candidates_scanned_at ON watchlist_candidates (scanned_at DESC);"),
    # Durable news headlines -- added 2026-07-26 for the public research
    # site's News section. Every other public-site table (market_regime_log,
    # trade_outcomes, ...) is written by trading_bot and read directly by
    # helios-research's backend (same Supabase DB); this follows the same
    # pattern rather than the site hitting yfinance/Google RSS live.
    # ChromaDB's news collection can't serve "most recent N headlines"
    # cheaply (no real timestamp-ordered query), so this is a plain table,
    # not a vector_store addition.
    (23, """
        CREATE TABLE IF NOT EXISTS news_log (
            id            SERIAL PRIMARY KEY,
            ticker        VARCHAR(10),
            title         TEXT NOT NULL,
            url           TEXT,
            published_at  TIMESTAMPTZ DEFAULT NOW()
        );
    """),
    (24, "CREATE INDEX IF NOT EXISTS idx_news_log_ticker_published ON news_log (ticker, published_at DESC);"),
    (25, "CREATE INDEX IF NOT EXISTS idx_news_log_published_at ON news_log (published_at DESC);"),
    # Every headline gets a photo -- the article's own thumbnail
    # (yfinance carries one ~90-100% of the time) or, failing that, a
    # company-related fallback image (ingestion/company_photos.py).
    (26, "ALTER TABLE news_log ADD COLUMN IF NOT EXISTS image_url TEXT;"),
    # Incident 2026-07-30: tasks._reconcile_alert_due builds throttle keys
    # like "reconcile_alert_ingestion_<all stale source names joined>" --
    # with several sources stale at once this routinely exceeded 50 chars,
    # so every set_state() call silently failed (caught and logged, not
    # raised) and the throttle could never actually persist. The ingestion-
    # health alert re-fired on every hourly check instead of respecting its
    # cooldown -- the exact "same alert every cycle" bug this table's
    # throttle mechanism exists to prevent, just via a different path.
    (27, "ALTER TABLE system_state ALTER COLUMN key TYPE VARCHAR(200);"),
    # position_stops had no notion of which broker account a stop belonged
    # to -- switching a live-connected process onto the same DB that held
    # 41 paper-account stop rows made reconcile_stop_orders conclude all 41
    # positions had "disappeared with no matching SELL execution" (none of
    # them existed on the empty live account) and delete every record,
    # while the real paper positions sat untouched at the broker the whole
    # time. Existing rows default to 'paper' -- true for every row that
    # could exist before this migration, since live wasn't reachable until
    # tonight. DROP the old single-column UNIQUE (its default Postgres name
    # for an inline `ticker VARCHAR(10) UNIQUE`) before adding the
    # composite one, or the same ticker in both envs would still collide.
    (28, "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS trading_env VARCHAR(10) NOT NULL DEFAULT 'paper'; "
         "ALTER TABLE position_stops DROP CONSTRAINT IF EXISTS position_stops_ticker_key; "
         "ALTER TABLE position_stops DROP CONSTRAINT IF EXISTS position_stops_ticker_trading_env_key; "
         "ALTER TABLE position_stops ADD CONSTRAINT position_stops_ticker_trading_env_key UNIQUE (ticker, trading_env);"),
    # Same class of gap as position_stops (28), audited 2026-08-15 ahead of
    # enabling full unattended live auto-execution -- found by going
    # looking this time, not by another incident. pending_approvals is the
    # actual execution queue (has_active_approval/get_last_executed_approval
    # gate duplicate signals and the rebuy cooldown off it); trade_outcomes
    # feeds agents/analyst.py's real-time conviction calibration
    # (get_subscore_calibration) -- paper's much larger, differently-sized
    # trade history would otherwise silently bias live's own decisions;
    # orders drives fill/slippage reconciliation, keyed in part by
    # broker_order_id, which is NOT globally unique -- paper and live can
    # each independently produce the same order id for two completely
    # unrelated orders. trades/portfolio_snapshots are lower-severity
    # (dashboard/day-P&L display, no decision-making reads) but scoped too
    # for consistency, now that this pass is already being done.
    (29, "ALTER TABLE pending_approvals ADD COLUMN IF NOT EXISTS trading_env VARCHAR(10) NOT NULL DEFAULT 'paper'; "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS trading_env VARCHAR(10) NOT NULL DEFAULT 'paper'; "
         "ALTER TABLE orders ADD COLUMN IF NOT EXISTS trading_env VARCHAR(10) NOT NULL DEFAULT 'paper'; "
         "ALTER TABLE trades ADD COLUMN IF NOT EXISTS trading_env VARCHAR(10) NOT NULL DEFAULT 'paper'; "
         "ALTER TABLE portfolio_snapshots ADD COLUMN IF NOT EXISTS trading_env VARCHAR(10) NOT NULL DEFAULT 'paper';"),
    # Regime-adaptive profit-taking (2026-08-29, see config.py's
    # PROFIT_TARGET_PCT_BY_STYLE) -- tracks whether the partial-sell-at-
    # target has already fired for a position, so check_profit_targets()
    # doesn't re-sell a portion every time it runs (every 30 min once
    # wired into the schedule) once the target's already been taken once.
    (30, "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS profit_target_taken BOOLEAN DEFAULT FALSE;"),
    # Catalyst/expected-return tracking (2026-08-30, user request): promotes
    # what used to live only transiently in pending_approvals.analyst_json
    # (catalyst description, expected return, cited sources) into first-class
    # columns on trade_outcomes -- the table that actually tracks a position
    # long-term (review_30d/60d/90d prices, outcome_pct) -- so a thesis can
    # be checked against what it actually predicted, not just an outcome
    # percentage with no record of what was supposed to happen or why.
    # catalyst_materialized is deliberately nullable with no default: it's
    # populated later by a comparison job once the catalyst_date has passed,
    # not known at entry time.
    (31, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS catalyst_event TEXT; "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS catalyst_date VARCHAR(20); "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS catalyst_is_priced_in BOOLEAN; "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS catalyst_materialized BOOLEAN; "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS expected_return_pct DECIMAL; "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS expected_downside_pct DECIMAL; "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS thesis_summary TEXT; "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS sources_json JSONB; "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS source_count INTEGER;"),
    # Expected-return RATE tracking (2026-08-30, user request): expected_return_pct
    # alone doesn't say whether a trade actually cleared the >=1%/week bar --
    # a 20% target 6 months out and a 3% target tomorrow read identically
    # without the implied weekly rate alongside them. Both are derived at
    # analysis time from catalyst_date/expected_return_pct (see
    # agents/analyst.py's compute_weeks_to_catalyst/expected_return_per_week)
    # and persisted here so the realized outcome can later be compared
    # against what rate was actually predicted, not just the raw pct.
    (32, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS weeks_to_catalyst DECIMAL; "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS expected_return_per_week DECIMAL;"),

    # ------------------------------------------------------------------
    # Swing-trading strategy redesign (2026-09-13, user request): replaces
    # the long-term conviction buckets (Compounder/Accelerator/Moonshot)
    # with setup-defined swing categories (Breakout/Catalyst/Continuation),
    # backed by a per-ticker technical+valuation trade ladder and original/
    # latest thesis tracking. setup_category is added ALONGSIDE the
    # existing thesis_bucket column rather than replacing it in place --
    # thesis_bucket stays populated during the transition (shadow mode,
    # see agents/setup_gates.py) so nothing reading it breaks until the
    # SETUP_GATES_ENABLED cutover is actually flipped.
    # ------------------------------------------------------------------
    (33, """
        CREATE TABLE IF NOT EXISTS trade_ladder (
            ticker              VARCHAR(10) PRIMARY KEY,
            computed_at         TIMESTAMPTZ DEFAULT NOW(),
            current_price       DECIMAL,
            atr                 DECIMAL,
            trend_stage         VARCHAR(20),
            base_detected       BOOLEAN,
            base_ceiling        DECIMAL,
            base_floor          DECIMAL,
            base_contractions   INTEGER,
            base_volume_dryup   BOOLEAN,
            gap_catalyst_active BOOLEAN,
            gap_day_high        DECIMAL,
            gap_day_low         DECIMAL,
            peer_implied_fair_value DECIMAL,
            street_consensus_target DECIMAL,
            fair_value_blended      DECIMAL,
            valuation_pct_of_fair   DECIMAL,
            valuation_tier          VARCHAR(20),
            valuation_outlier       BOOLEAN DEFAULT FALSE,
            rungs               JSONB
        );
    """),
    (34, "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS setup_category VARCHAR(20); "
         "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS valuation_tier_at_entry VARCHAR(20); "
         "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS original_thesis JSONB; "
         "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS latest_thesis JSONB; "
         "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS thesis_updated_at TIMESTAMPTZ;"),
    (35, "ALTER TABLE pending_approvals ADD COLUMN IF NOT EXISTS setup_category VARCHAR(20); "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS setup_category VARCHAR(20); "
         "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS valuation_tier_at_entry VARCHAR(20);"),
    (36, """
        CREATE TABLE IF NOT EXISTS thesis_history (
            id           SERIAL PRIMARY KEY,
            ticker       VARCHAR(10),
            trading_env  VARCHAR(10) NOT NULL DEFAULT 'paper',
            recorded_at  TIMESTAMPTZ DEFAULT NOW(),
            thesis_json  JSONB
        );
    """),
    (37, "CREATE INDEX IF NOT EXISTS idx_thesis_history_ticker_recorded ON thesis_history (ticker, recorded_at DESC);"),
    # sharesOutstanding/targetMeanPrice already flow through yfinance's
    # .info dict (targetMeanPrice already lands in fundamentals.raw_json
    # today but nothing reads it) -- explicit columns make both queryable
    # without unpacking JSON, needed for the peer-implied fair-value calc
    # (agents/trade_ladder.py) and the Street-consensus anchor.
    (38, "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS shares_outstanding DECIMAL; "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS target_mean_price DECIMAL;"),

    # Multi-pronged fundamentals-based valuation ensemble (2026-09-13, user
    # request) -- Street consensus alone was found to skew 60% of the
    # watchlist into "Deep Value" (sell-side targets are structurally
    # optimistic almost everywhere), so it's demoted to a displayed
    # reference range and replaced as the primary valuation driver by four
    # independent fundamentals-based methods (DCF, comps, Rule-of-40
    # multiple, PEG). These new fundamentals columns feed those calcs.
    (39, "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS free_cash_flow DECIMAL; "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS net_cash DECIMAL; "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS beta DECIMAL; "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS earnings_growth DECIMAL; "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS forward_eps DECIMAL; "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS target_low_price DECIMAL; "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS target_high_price DECIMAL;"),
    (40, "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS dcf_fair_value DECIMAL; "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS comps_fair_value DECIMAL; "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS rule40_fair_value DECIMAL; "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS peg_fair_value DECIMAL; "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS valuation_methods_used JSONB; "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS valuation_confidence VARCHAR(10); "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS street_target_low DECIMAL; "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS street_target_high DECIMAL;"),

    # Reverse DCF / "Expectations Investing" (2026-09-13, user request) --
    # PEG and Rule-of-40 demoted out of the blended fair_value_blended
    # median (they're growth-quality CONTEXT, same tier as Street
    # consensus, not price-target inputs) and replaced as a primary
    # decision input by this: instead of assuming a growth rate to get a
    # price, hold price fixed and solve for the growth rate the market is
    # implicitly requiring -- then compare that ask against the ticker's
    # own actual growth. A genuinely different axis (plausibility, not
    # price), so it's NOT part of the dollar-value median either -- see
    # agents/valuation.py's compute_reverse_dcf docstring.
    (41, "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS implied_growth_rate DECIMAL; "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS growth_gap_vs_actual DECIMAL; "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS growth_assumption_flag VARCHAR(20);"),

    # Residual Income (Ohlson model) + Justified Multiple (2026-09-13, user
    # request) -- both CFA-standard, price-producing methods, added to
    # reach a 4-method blend (DCF, Comps, Residual Income, Justified
    # Multiple) after DCF+Comps alone proved too thin (median of 2 = plain
    # average, letting DCF's hypergrowth-undervaluation bias dominate).
    # book_value_per_share/return_on_equity/net_profit_margin are what
    # both new methods need; not previously promoted out of raw_json.
    (42, "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS book_value_per_share DECIMAL; "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS return_on_equity DECIMAL; "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS net_profit_margin DECIMAL;"),
    (43, "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS residual_income_fair_value DECIMAL; "
         "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS justified_multiple_fair_value DECIMAL;"),

    # Fundamentals history (2026-09-13, user request: "approaches that use
    # more of the company's own pricing history and past results"). The
    # `fundamentals` table has only ever stored the LATEST snapshot per
    # ticker (nightly upsert overwrites it) -- no method here can compare
    # a company against its OWN historical multiple/margin trajectory
    # without a real time series, which doesn't exist yet and can't be
    # backfilled. This starts logging one nightly snapshot per ticker
    # going forward (append-only, same pattern as thesis_history) so a
    # genuine "reversion to own historical average multiple" method
    # becomes possible once enough real history accumulates -- it produces
    # nothing useful today, same "can't backfill what wasn't recorded"
    # situation as thesis_history's own backfill-from-approvals earlier.
    (44, """
        CREATE TABLE IF NOT EXISTS fundamentals_history (
            id                  SERIAL PRIMARY KEY,
            ticker              VARCHAR(10) NOT NULL,
            recorded_at         TIMESTAMPTZ DEFAULT NOW(),
            price_to_sales      DECIMAL,
            ev_to_ebitda        DECIMAL,
            forward_pe          DECIMAL,
            revenue_growth_yoy  DECIMAL,
            fcf_margin          DECIMAL,
            net_profit_margin   DECIMAL,
            return_on_equity    DECIMAL
        );
    """),
    (45, "CREATE INDEX IF NOT EXISTS idx_fundamentals_history_ticker_recorded ON fundamentals_history (ticker, recorded_at DESC);"),

    # Broadened Comps universe (2026-09-13) -- the original sector-scoped
    # peer median was drawn only from the ~75-ticker watchlist, which
    # produced fragile/thin peer groups (LUNR's 3-name "Space Data
    # Centers" group spanning a 43x multiple range) and left most of the
    # watchlist at "Insufficient Data." yfinance's own sector/industry
    # classification works for ANY ticker (not just S&P 500 members --
    # confirmed 2026-09-13: RGTI/QBTS/LUNR all have real industry labels
    # despite being too small for index membership), so `industry` is
    # added to `fundamentals` for the watchlist, and a companion
    # sp500_fundamentals table gives a genuinely large peer pool (~500
    # names) to draw from, both grouped by the SAME field.
    (46, "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS sector VARCHAR(50); "
         "ALTER TABLE fundamentals ADD COLUMN IF NOT EXISTS industry VARCHAR(100);"),
    (47, """
        CREATE TABLE IF NOT EXISTS sp500_fundamentals (
            ticker              VARCHAR(10) PRIMARY KEY,
            updated_at          TIMESTAMPTZ DEFAULT NOW(),
            sector              VARCHAR(50),
            industry            VARCHAR(100),
            price_to_sales      DECIMAL,
            ev_to_ebitda        DECIMAL,
            revenue_growth_yoy  DECIMAL,
            gross_margin        DECIMAL,
            fcf_margin          DECIMAL
        );
    """),
    (48, "CREATE INDEX IF NOT EXISTS idx_sp500_fundamentals_industry ON sp500_fundamentals (industry);"),

    # Fixes a real gap found 2026-09-15: agents/scanner.py's shadow setup-
    # gate classification (agents/setup_gates.py, wired in 2026-09-13) was
    # only ever added to the in-memory candidate dict, never persisted --
    # "what did the new Breakout/Catalyst/Continuation system say during
    # today's actual scan" was unanswerable after the fact, even though
    # the classification itself ran. These two columns close that gap
    # going forward (can't backfill what wasn't recorded, same situation
    # as thesis_history's own backfill-from-approvals).
    (49, "ALTER TABLE scanner_candidates ADD COLUMN IF NOT EXISTS setup_category VARCHAR(20); "
         "ALTER TABLE scanner_candidates ADD COLUMN IF NOT EXISTS setup_triggered BOOLEAN;"),

    # 2026-09-17, user request: migration 49 only ever persisted the BEST-
    # match category and whether it triggered -- the full per-gate
    # criteria breakdown (which of the ~4-6 checks each of Breakout/
    # Catalyst/Continuation passed or failed) was computed every run but
    # never stored, so "nothing qualified" and "here's exactly how close
    # it got" were indistinguishable after the fact. This closes that --
    # can't backfill the two days already run before this column existed.
    (50, "ALTER TABLE scanner_candidates ADD COLUMN IF NOT EXISTS setup_gates_detail JSONB;"),
    # signals is the only record of every analyst verdict (WATCH/HOLD and
    # rejected calls never reach pending_approvals), but it had no account,
    # model or provenance (professor M19, 2026-10-28). Old rows stay NULL.
    (51, "ALTER TABLE signals ADD COLUMN IF NOT EXISTS trading_env VARCHAR(10);"),
    (52, "ALTER TABLE signals ADD COLUMN IF NOT EXISTS model VARCHAR(80);"),
    (53, "ALTER TABLE signals ADD COLUMN IF NOT EXISTS provenance JSONB;"),
    # Rows whose catalyst fields were filled after entry by
    # backfill_catalyst_outcome (professor C6 residual, 2026-10-28).
    (54, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS catalyst_backfilled BOOLEAN DEFAULT FALSE;"),
    # Per-verdict decision record: the model's raw action/conviction, each
    # gate that changed it, and the full model JSON (roadmap 0e #8).
    (55, "ALTER TABLE signals ADD COLUMN IF NOT EXISTS decision JSONB;"),
    # Full rendered analyst prompt per verdict (professor M7), so a decision
    # can be replayed. Kept out of `decision` because the brief contains
    # portfolio values: research exports must not copy this column.
    (56, "ALTER TABLE signals ADD COLUMN IF NOT EXISTS prompt TEXT;"),
    # Why an approval ended in its status (SEF ask, 2026-10-28): EXPIRED has
    # several causes (age, superseded, past expires_at). NULL before migration.
    (57, "ALTER TABLE pending_approvals ADD COLUMN IF NOT EXISTS status_reason TEXT;"),
    # Native TRAIL parameters at conversion, so the recorded stop can follow
    # the trail (trailing_high - trail) instead of freezing at the conversion
    # value (limitations audit 2026-10-28 12:53, #3 follow-up).
    (58, "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS trail_amount DECIMAL, "
         "ADD COLUMN IF NOT EXISTS trail_percent DECIMAL;"),
    # Why an order was placed (EXIT, TRIM, PROFIT_TARGET, ...), so a late SELL
    # fill can be finished the way its own path would have (professor M-3,
    # 2026-10-28). NULL on older rows.
    (59, "ALTER TABLE orders ADD COLUMN IF NOT EXISTS intent TEXT;"),
    # Estimate/target revisions and dilution need these over time; the nightly
    # refresh already fetches them (audit 12:53, A1253-3). NULL before 10-30.
    (60, "ALTER TABLE fundamentals_history ADD COLUMN IF NOT EXISTS forward_eps DECIMAL, "
         "ADD COLUMN IF NOT EXISTS target_mean_price DECIMAL, "
         "ADD COLUMN IF NOT EXISTS target_low_price DECIMAL, "
         "ADD COLUMN IF NOT EXISTS target_high_price DECIMAL, "
         "ADD COLUMN IF NOT EXISTS shares_outstanding DECIMAL, "
         "ADD COLUMN IF NOT EXISTS net_cash DECIMAL, "
         "ADD COLUMN IF NOT EXISTS market_cap DECIMAL;"),
    # Which regime row a scan used: score, overall/sector source, row time,
    # last bar date (professor C25). NULL before 10-30.
    (61, "ALTER TABLE scanner_candidates ADD COLUMN IF NOT EXISTS regime_detail JSONB;"),
    # Append-only: the date the refresh believed each day, since a moved date
    # now replaces the old row in earnings_calendar (A1453-2, SEF 10-29).
    (62, "CREATE TABLE IF NOT EXISTS earnings_calendar_history ("
         "id SERIAL PRIMARY KEY, ticker VARCHAR(10) NOT NULL, earnings_date DATE NOT NULL, "
         "confirmed BOOLEAN, recorded_at TIMESTAMPTZ DEFAULT NOW());"),
    # Trade plans, shadow only (roadmap 1, Luke 10-27/10-29): one active plan
    # per ticker built from the analyst's own fields; later verdicts are
    # checked against it (agents/plans.py). Nothing reads it for trading.
    (63, "CREATE TABLE IF NOT EXISTS trade_plans ("
         "id SERIAL PRIMARY KEY, ticker VARCHAR(10) NOT NULL, trading_env VARCHAR(10), "
         "status VARCHAR(16) NOT NULL DEFAULT 'active', source VARCHAR(16), "
         "created_at TIMESTAMPTZ DEFAULT NOW(), closed_at TIMESTAMPTZ, close_reason TEXT, "
         "bucket VARCHAR(16), conviction INTEGER, entry_price DECIMAL, invalidation_price DECIMAL, "
         "target_price DECIMAL, catalyst_event TEXT, catalyst_date DATE, horizon_end DATE, "
         "thesis TEXT, primary_risk TEXT, revision INTEGER DEFAULT 0, replaces_id INTEGER, "
         "verdicts_seen INTEGER DEFAULT 0, last_seen_at TIMESTAMPTZ, last_relation VARCHAR(16)); "
         "CREATE INDEX IF NOT EXISTS trade_plans_active ON trade_plans (ticker, trading_env, status);"),
    # Which ticker/form an EDGAR filing was, so the scanner can score recent
    # 8-Ks from what the poller already saw (Luke D4, 10-29). NULL before 10-30.
    (64, "ALTER TABLE seen_items ADD COLUMN IF NOT EXISTS ticker VARCHAR(10), "
         "ADD COLUMN IF NOT EXISTS form VARCHAR(12);"),
    # Where a trade's price came from: 'fill' (broker), 'quote' or
    # 'decision' (a fallback), 'none' (price NULL). NULL before 10-30.
    (65, "ALTER TABLE trades ADD COLUMN IF NOT EXISTS price_source VARCHAR(10);"),
    # What closed an outcome row: model_exit, model_trim_last, manual_sell,
    # backstop_sell, broker_exit (stop fill or a close at the broker),
    # late_<intent> (a reconciled late sell). NULL before 10-30.
    (66, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS exit_source VARCHAR(30);"),
    # Set when an open outcome row's ticker isn't held (a flag, not a close:
    # no exit price is known). NULL before 10-30 (professor M111).
    (67, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS orphaned_at TIMESTAMPTZ;"),
    # Why orphaned_at was set: sweep (15:45, ticker not held), no_fill (position
    # gone, no exit fill found) or refused_price (exit with an unusable price).
    # NULL before 10-30 (SEF data QA).
    (68, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS orphan_reason VARCHAR(20);"),
    # Where exit_price came from, like trades.price_source: fill (the broker's
    # average fill price) or quote (a fallback last price). NULL before 10-30
    # and for callers that don't say (professor M119).
    (69, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS exit_price_source VARCHAR(10);"),
    # The broker's permanent order id: unique across clientIds and sessions,
    # unlike orderId (professor M127, m102). NULL when unknown at logging.
    (70, "ALTER TABLE orders ADD COLUMN IF NOT EXISTS perm_id BIGINT;"),
    # The broker's time of the last execution, where a late or reconciled
    # fill was read from the execution record. NULL when not captured.
    # exit_date keeps its meaning (the time the close was recorded); which
    # time an outcome uses is a study choice (professor M110).
    (71, "ALTER TABLE orders ADD COLUMN IF NOT EXISTS filled_at TIMESTAMPTZ;"),
    (72, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS exit_fill_at TIMESTAMPTZ;"),
    # Per-share risk as sized (sizing price - stop) and at the fill (fill -
    # the stop placed for the new shares): log-only, so drift at the open
    # that raises the risk taken is measurable (audit A1031-1053-1).
    (73, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS planned_risk_per_share NUMERIC;"),
    (74, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS fill_risk_per_share NUMERIC;"),
    # When an order was sent and the quote then (execution's pre-order price
    # check), so submission is on record apart from the fill. status
    # 'submitted' is not a fill record. NULL before 11-02; submitted_at
    # defaults to the logging time for callers that don't pass it.
    (75, "ALTER TABLE orders ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMPTZ, "
         "ADD COLUMN IF NOT EXISTS submit_price DECIMAL;"),
    # A note from record-keeping checks, never read for trading: e.g.
    # unconfirmed_stale_submitted (still 'submitted' long after it was sent),
    # fill_write_failed, filled_no_price, bracket_fill_assumed. status keeps
    # its values. NULL before 11-02.
    (76, "ALTER TABLE orders ADD COLUMN IF NOT EXISTS reconcile_note VARCHAR(40);"),
    # The verdict an approval came from (signals.id, from log_signal's
    # RETURNING id), so the link isn't a prompt-hash match (professor M174);
    # and whether the approval was written by scripts/fire_test.py. Both NULL
    # before 11-02 (is_test is not backfilled: older test rows carry only
    # the "[TEST RUN]" reasoning prefix).
    (77, "ALTER TABLE pending_approvals ADD COLUMN IF NOT EXISTS signal_id INTEGER, "
         "ADD COLUMN IF NOT EXISTS is_test BOOLEAN;"),
    # The orders row a trade row was booked from (orders.id), so the two join
    # by id instead of a time-window match. Written where the caller has the
    # orders row id when it writes the trade; NULL before 11-03 and for
    # trade rows written before (or without) their orders row. No FOREIGN
    # KEY: a constraint failure must never lose a trade row.
    (78, "ALTER TABLE trades ADD COLUMN IF NOT EXISTS order_row_id INTEGER;"),
    # Earnings consensus and surprise history per watchlist ticker, one row
    # per ticker per fetch (ingestion/earnings_consensus.py). Append-only;
    # fetched_at is the insert time. Log-only: nothing in the analyst's
    # brief, gates or routing reads it. Empty before 11-03.
    (79, "CREATE TABLE IF NOT EXISTS earnings_consensus_history ("
         "id SERIAL PRIMARY KEY, ticker VARCHAR(10) NOT NULL, "
         "fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), source VARCHAR(20) NOT NULL, "
         "status VARCHAR(10) NOT NULL, error_class VARCHAR(60), parts JSONB, "
         "next_earnings_date DATE, next_earnings_is_estimate BOOLEAN, "
         "eps_estimate JSONB, revenue_estimate JSONB, eps_history JSONB); "
         "CREATE INDEX IF NOT EXISTS idx_earnings_consensus_history_ticker_fetched "
         "ON earnings_consensus_history (ticker, fetched_at DESC);"),
    # Where filled_at came from (ibkr._fill_time_and_source): "receipt" (a
    # live Fill's own time) or "execution" (execution.time, relabelled as
    # UTC when it read as future). Written with filled_at, kept when a write
    # has no fill time. Log-only. NULL before 11-06 and when filled_at is.
    (80, "ALTER TABLE orders ADD COLUMN IF NOT EXISTS filled_at_source VARCHAR(20);"),
    # exit_fill_at's source, the same labels as orders.filled_at_source:
    # trade_outcomes has no link to its SELL order row, so it can't be
    # joined. NULL when exit_fill_at is, and before 11-06. Log-only.
    (81, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS exit_fill_at_source VARCHAR(20);"),
    # A shadow plan's named levels from agents.plans.compile_plan (structural
    # stop, first and second target, add trigger) and where they came from
    # ("ladder" or "analyst_only"), written with NEW_PLAN/REVISE plans. Record
    # only: nothing reads them for trading. NULL for held_seed plans, when the
    # compile failed, and before 11-04.
    (82, "ALTER TABLE trade_plans ADD COLUMN IF NOT EXISTS structural_stop DECIMAL, "
         "ADD COLUMN IF NOT EXISTS t1 DECIMAL, ADD COLUMN IF NOT EXISTS t2 DECIMAL, "
         "ADD COLUMN IF NOT EXISTS add_trigger DECIMAL, "
         "ADD COLUMN IF NOT EXISTS levels_source VARCHAR(20);"),
    # Which peer pool the comps fair value used (agents.valuation.
    # compute_comps_fair_value): "industry" (the broad industry pool) or
    # "watchlist_fallback" (watchlist-only sector peers), and how many values
    # its median was taken over. NULL when comps gave no value, and before
    # 11-04. Log-only.
    (83, "ALTER TABLE trade_ladder ADD COLUMN IF NOT EXISTS comps_peer_source VARCHAR(20), "
         "ADD COLUMN IF NOT EXISTS comps_peer_count INTEGER;"),
    # Per level, where a shadow plan's migration-82 levels came from
    # (agents.plans.compile_plan's level_sources: {"structural_stop", "t1",
    # "t2", "add_trigger"} -> "ladder_support", "analyst_invalidation",
    # "ladder_resistance", "analyst_target", "fair_value" or "none"), and the
    # computed_at of the trade_ladder row they were compiled from. Record
    # only. NULL when level_sources/levels_source is (ladder_computed_at also
    # when there was no ladder row), and before 11-04.
    (84, "ALTER TABLE trade_plans ADD COLUMN IF NOT EXISTS level_sources JSONB, "
         "ADD COLUMN IF NOT EXISTS ladder_computed_at TIMESTAMPTZ;"),
    # How position_stops.entry_price was set by its last write (professor
    # m590): "fill" or "quote" (the order's fill price, or the quote when
    # the fill price was missing), "broker_avg" (the broker's average cost:
    # a non-bracket ADD, or an adopted position). Provenance of an existing
    # field. NULL for rows last written before this migration.
    (85, "ALTER TABLE position_stops ADD COLUMN IF NOT EXISTS entry_price_source VARCHAR(20);"),
    # The verdict's imputed_fields (scores a default filled in: conviction 1,
    # a sub-score 3), so a stored 3 can be told from one the model gave
    # (professor 65f). Record only. NULL for rows written before this
    # migration; [] when nothing was imputed.
    (86, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS imputed_fields JSONB;"),
    # When the exit SPY price (exit_benchmark_price) was fetched: at booking,
    # which can be minutes after the fill (audit 2026-11-07 13:07 #3). Record
    # only; which time the alpha should use is an open question. NULL before
    # this migration, or when the fetch failed.
    (87, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS exit_benchmark_at TIMESTAMPTZ;"),
    # Why exit_benchmark_at/price are what they are (professor m624): "ok"
    # (a price was fetched), "no_price" (the fetch returned none) or
    # "fetch_failed" (it raised). Written with exit_benchmark_at after the
    # close commits, so NULL means a row closed before this migration or a
    # failed stamp (logged). The quote's own time isn't available from
    # fast_info; exit_benchmark_at is the fetch time.
    (88, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS exit_benchmark_status VARCHAR(16);"),
    # Three stage names are 21 characters (stale_record_at_entry,
    # candidate_scan_funnel, quote_fallback_shadow), so their rows failed
    # ("value too long for type character varying(20)") and went to the
    # spill file (audit 2026-11-10 16:53 #11). Widening a varchar doesn't
    # rewrite the table.
    (89, "ALTER TABLE activity_feed ALTER COLUMN stage TYPE VARCHAR(40);"),
    # signals had only its primary key, so every per-ticker verdict read
    # (get_recent_verdicts, get_latest_signal_for, recent_event_verdicts, the
    # shadows) and every time-window read (canary counts, screen funnel,
    # recent signals) was a sequential scan over ~99k rows. Built
    # CONCURRENTLY, so writes continue during the build; init_db runs these
    # outside a transaction (_apply_concurrent_index). Additive: no query's
    # result changes.
    (90, "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_signals_symbol_ts "
         "ON signals (symbol, timestamp DESC);"),
    (91, "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_signals_ts ON signals (timestamp DESC);"),
    # The long count the cache showed just before a BUY's order went out
    # (execution._held_before_order), so a late fill of an OPEN can tell an
    # already-held ticker from a fresh entry (roadmap 04ah). NULL for orders
    # before this migration, SELLs, manual orders and an unreadable count.
    (92, "ALTER TABLE orders ADD COLUMN IF NOT EXISTS held_before_qty DECIMAL;"),
    # Whether an immediate market order's fill time saw every execution
    # (ibkr.place_market_order, config.FILL_TIME_WAIT_S; m141): TRUE when the
    # fills' shares reached the filled count, FALSE when the wait's cap ran
    # out first (the time is then from the fills seen, or NULL). NULL for
    # rows before these migrations, on paths that don't stamp (reconcile late
    # fills, broker_exit, bracket fills) and with the wait off. A later fill
    # write that brings its own time from another path resets the orders
    # stamp to NULL. ADD COLUMN with no default: catalog-only.
    (93, "ALTER TABLE orders ADD COLUMN IF NOT EXISTS fill_time_complete BOOLEAN;"),
    (94, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS exit_fill_complete BOOLEAN;"),
    # signals (every analyst verdict and its prompt) is append-only: an
    # UPDATE, DELETE or TRUNCATE raises. No code edits a stored verdict; the
    # one maintenance script that may (scripts/redact_stored_prompts.py) sets
    # helios.signals_edit to 'allow' for its own transaction. This stops
    # accidents, not an owner who drops the trigger; the hash log
    # (agents/commit_log.py) is what shows a deliberate edit. INSERT and
    # ALTER TABLE are unaffected. (95 is taken on another branch.)
    (96, """
CREATE OR REPLACE FUNCTION signals_append_only() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF current_setting('helios.signals_edit', true) = 'allow' THEN
        IF TG_OP = 'UPDATE' THEN RETURN NEW; END IF;
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        RETURN NULL;
    END IF;
    RAISE EXCEPTION 'signals rows are append-only';
END $fn$;
DROP TRIGGER IF EXISTS signals_no_edit ON signals;
CREATE TRIGGER signals_no_edit BEFORE UPDATE OR DELETE ON signals
    FOR EACH ROW EXECUTE FUNCTION signals_append_only();
DROP TRIGGER IF EXISTS signals_no_truncate ON signals;
CREATE TRIGGER signals_no_truncate BEFORE TRUNCATE ON signals
    FOR EACH STATEMENT EXECUTE FUNCTION signals_append_only();
"""),
]

_SCHEMA_VERSION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER PRIMARY KEY,
    applied_at  TIMESTAMPTZ DEFAULT NOW()
);
"""


_MIGRATION_LOCK_TIMEOUT = "30s"
# A migration of this form is built without blocking writes, which Postgres
# allows only outside a transaction block.
_CONCURRENT_INDEX_RE = re.compile(
    r"^\s*CREATE\s+INDEX\s+CONCURRENTLY\s+IF\s+NOT\s+EXISTS\s+(\w+)\s+ON\s", re.I)
# Supabase's transaction pooler: a session SET there can land on a server
# connection another client then uses, so concurrent builds refuse it.
_TRANSACTION_POOLER_PORT = 6543


# One concurrent build at a time across processes (two runners racing could
# drop the other's valid index or record an invalid one): a session advisory
# lock on this constant key, taken without waiting.
_CONCURRENT_INDEX_LOCK_KEY = 0x48454C494F5331   # the bytes of "HELIOS1"


def _index_validity(cur, name: str) -> bool | None:
    """pg_index.indisvalid of public.<name>: True, False (an invalid leftover
    of a failed or cancelled build) or None (no such index)."""
    cur.execute("SELECT i.indisvalid FROM pg_index i "
                "WHERE i.indexrelid = to_regclass('public.' || %s)", (name,))
    row = cur.fetchone()
    return None if row is None else bool(row[0])


def _apply_concurrent_index(conn, version: int, sql: str) -> bool:
    """Apply one CREATE INDEX CONCURRENTLY migration outside a transaction.

    Postgres refuses CONCURRENTLY inside a transaction block, so: commit, then
    autocommit on; a session lock_timeout (_MIGRATION_LOCK_TIMEOUT, RESET
    after) bounds the waits on other sessions; a session advisory lock
    (_CONCURRENT_INDEX_LOCK_KEY, taken without waiting, released in finally)
    keeps two runners from building at once, and a run that can't take it
    skips with a WARNING. A leftover INVALID index of the same name (IF NOT
    EXISTS would skip it forever) is dropped first. After the CREATE the
    index must read valid before schema_version is written.

    Unlike the other migrations a failure does not fail the boot: an index
    only speeds reads, so it is logged at ERROR, an invalid leftover dropped,
    the version left unrecorded, and the next init_db retries. A connection
    lost mid-build is handled the same way. Refused on the transaction pooler
    port (a session SET there can reach another client). Returns True when
    the index is valid and its version recorded."""
    name = _CONCURRENT_INDEX_RE.match(sql).group(1)
    if int(os.getenv("SUPABASE_PORT", "5432")) == _TRANSACTION_POOLER_PORT:
        logging.warning(f"migration {version} ({name}) not applied: CREATE INDEX CONCURRENTLY "
                        f"needs a session connection, not the transaction pooler on "
                        f"{_TRANSACTION_POOLER_PORT}; the next init_db on the session port retries")
        return False
    try:
        conn.commit()                 # no open transaction may remain for CONCURRENTLY
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_CONCURRENT_INDEX_LOCK_KEY,))
            row = cur.fetchone()
            if not (row and row[0]):
                logging.warning(f"migration {version} ({name}) skipped: another session holds the "
                                f"concurrent-index lock; the next init_db retries")
                return False
            try:                      # the lock is held from here: unlocked in finally
                cur.execute(f"SET lock_timeout = '{_MIGRATION_LOCK_TIMEOUT}'")
                try:
                    if _index_validity(cur, name) is False:
                        logging.warning(f"migration {version}: dropping invalid index {name} "
                                        f"before rebuilding")
                        cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                    cur.execute(sql)
                    valid = _index_validity(cur, name)
                    if valid is not True:
                        raise RuntimeError(f"index {name} reads {'missing' if valid is None else 'invalid'} "
                                           f"after the build")
                    cur.execute("INSERT INTO schema_version (version) VALUES (%s) ON CONFLICT DO NOTHING",
                                (version,))
                    return True
                except Exception as e:
                    logging.error(f"migration {version} ({name}) failed, boot continues, retried next "
                                  f"init_db: {type(e).__name__}: {e}")
                    try:
                        if _index_validity(cur, name) is False:
                            cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                    except Exception as e2:
                        logging.error(f"migration {version}: invalid {name} not dropped: {e2}")
                    return False
            finally:
                for stmt, args in (("RESET lock_timeout", None),
                                   ("SELECT pg_advisory_unlock(%s)", (_CONCURRENT_INDEX_LOCK_KEY,))):
                    try:
                        cur.execute(stmt, args)
                    except Exception:
                        pass
    except Exception as e:
        # A lost connection (or a cursor error outside the build): not fatal.
        logging.error(f"migration {version} ({name}) not applied: {type(e).__name__}: {e}")
        return False
    finally:
        try:
            if not conn.closed:
                conn.autocommit = False
        except Exception:
            pass


def apply_concurrent_index_migrations(dry_run: bool = False) -> list[tuple[int, str]]:
    """The pending CREATE INDEX CONCURRENTLY migrations only (scripts/
    apply_concurrent_indexes.py), so they can be built in a quiet window
    ahead of a boot; init_db then finds them recorded. No other migration
    runs. dry_run only reads (no CREATE TABLE): schema_version is read when
    it exists. Returns [(version, status)], status one of "pending",
    "pending (a real run is refused on port 6543)", "applied", "failed",
    "already applied"."""
    refused = int(os.getenv("SUPABASE_PORT", "5432")) == _TRANSACTION_POOLER_PORT
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if dry_run:
                cur.execute("SELECT to_regclass('public.schema_version') IS NOT NULL")
                exists = cur.fetchone()[0]
            else:
                cur.execute(_SCHEMA_VERSION_TABLE)
                exists = True
            applied = set()
            if exists:
                cur.execute("SELECT version FROM schema_version")
                applied = {row[0] for row in cur.fetchall()}
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
        out = []
        for version, sql in _MIGRATIONS:
            if not _CONCURRENT_INDEX_RE.match(sql):
                continue
            if version in applied:
                out.append((version, "already applied"))
            elif dry_run:
                out.append((version, "pending (a real run is refused on port 6543)" if refused
                            else "pending"))
            else:
                out.append((version, "applied" if _apply_concurrent_index(conn, version, sql) else "failed"))
        return out
    except Exception:
        conn.rollback()
        raise
    finally:
        _put_conn(conn)


# The table (and, for ADD COLUMN, the column) a plain migration touches, for
# apply_one_migration's dry run.
_ALTER_TABLE_RE = re.compile(r"^\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(\w+)", re.I)
_ADD_COLUMN_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(\w+)\s", re.I)
# A Postgres duration, the only form the timeouts are interpolated in as.
_TIMEOUT_RE = re.compile(r"^[1-9]\d{0,6}(ms|s|min)$")


def apply_one_migration(version: int, dry_run: bool = False, lock_timeout: str = "5s",
                        statement_timeout: str = "60s") -> dict:
    """Apply exactly one plain migration from _MIGRATIONS ahead of a boot
    (scripts/apply_migration.py), the way init_db does: its SQL and the
    schema_version row in one transaction, so init_db later skips it. Its own
    SET LOCAL lock_timeout and statement_timeout (shorter than init_db's
    _MIGRATION_LOCK_TIMEOUT by default) bound the wait for the table lock.
    A CREATE INDEX CONCURRENTLY migration is refused (apply_concurrent_indexes.py
    builds those); an unknown version raises ValueError.

    dry_run only reads, in a READ ONLY transaction rolled back at the end:
    whether the version is recorded, for ADD COLUMN whether the column exists,
    and the locks other sessions hold on the table right now.

    Returns {"version", "sql", "status", ...}; status is one of "applied",
    "already applied", "pending" (dry run), "refused: ...", "failed: ...".
    """
    for name, value in (("lock_timeout", lock_timeout), ("statement_timeout", statement_timeout)):
        if not _TIMEOUT_RE.match(str(value)):
            raise ValueError(f"{name} must look like 5s, 500ms or 1min, not {value!r}")
    sql = dict(_MIGRATIONS).get(version)
    if sql is None:
        raise ValueError(f"no migration {version} in db._MIGRATIONS")
    out = {"version": version, "sql": sql}
    if _CONCURRENT_INDEX_RE.match(sql):
        out["status"] = "refused: a CREATE INDEX CONCURRENTLY migration (use scripts/apply_concurrent_indexes.py)"
        return out
    table = _ALTER_TABLE_RE.match(sql)
    column = _ADD_COLUMN_RE.match(sql)
    conn = _get_conn()
    try:
        if dry_run:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(f"SET LOCAL statement_timeout = '{statement_timeout}'")
                cur.execute("SELECT to_regclass('public.schema_version') IS NOT NULL")
                recorded = False
                if cur.fetchone()[0]:
                    cur.execute("SELECT 1 FROM schema_version WHERE version = %s", (version,))
                    recorded = cur.fetchone() is not None
                out["recorded"] = recorded
                if column:
                    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
                                "AND table_name = %s AND column_name = %s",
                                (column.group(1).lower(), column.group(2).lower()))
                    out["column_exists"] = cur.fetchone() is not None
                if table:
                    cur.execute("SELECT l.mode, l.granted FROM pg_locks l "
                                "WHERE l.relation = to_regclass('public.' || %s) "
                                "AND l.pid <> pg_backend_pid()", (table.group(1).lower(),))
                    out["other_locks"] = [f"{m}{'' if g else ' (waiting)'}" for m, g in cur.fetchall()]
            conn.rollback()
            out["status"] = "already applied" if out["recorded"] else "pending"
            return out
        with conn.cursor() as cur:
            cur.execute(_SCHEMA_VERSION_TABLE)
        conn.commit()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM schema_version WHERE version = %s", (version,))
                if cur.fetchone() is not None:
                    conn.rollback()
                    out["status"] = "already applied"
                    return out
                cur.execute(f"SET LOCAL lock_timeout = '{lock_timeout}'")
                cur.execute(f"SET LOCAL statement_timeout = '{statement_timeout}'")
                cur.execute(sql)
                cur.execute("INSERT INTO schema_version (version) VALUES (%s)", (version,))
            conn.commit()
            out["status"] = "applied"
        except Exception as e:
            conn.rollback()
            out["status"] = f"failed: {type(e).__name__}: {str(e).strip()[:200]}"
        return out
    except Exception:
        conn.rollback()
        raise
    finally:
        _put_conn(conn)


def init_db() -> None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(_CREATE_TABLES)
            cur.execute(_SCHEMA_VERSION_TABLE)
        conn.commit()

        with conn.cursor() as cur:
            cur.execute("SELECT version FROM schema_version")
            applied = {row[0] for row in cur.fetchall()}

        newly_applied = []
        for version, sql in _MIGRATIONS:
            if version in applied:
                continue
            if _CONCURRENT_INDEX_RE.match(sql):
                if _apply_concurrent_index(conn, version, sql):
                    newly_applied.append(version)
                continue
            with conn.cursor() as cur:
                # An ALTER waits for ACCESS EXCLUSIVE; with no lock timeout a
                # session holding a lock on the table hangs boot and queues
                # every query on that table behind it (audit 2026-11-08 23:22
                # #1). Fail the boot with a clear error instead.
                cur.execute(f"SET LOCAL lock_timeout = '{_MIGRATION_LOCK_TIMEOUT}'")
                cur.execute(sql)
                cur.execute("INSERT INTO schema_version (version) VALUES (%s)", (version,))
            conn.commit()
            newly_applied.append(version)

        if newly_applied:
            logging.info(f"Applied migrations: {newly_applied}")
        logging.info("Database tables ready.")
    except Exception:
        conn.rollback()
        raise
    finally:
        _put_conn(conn)


# Failed verdict/trade writes (professor M40, 2026-10-28). They used to be
# swallowed at ERROR level, which drops rows from the study's record. Now the
# full record goes to a local JSONL spill (never the rendered prompt: it holds
# portfolio values) and an alert goes out at most once an hour per writer.
DEGRADED_SIGNAL_PREFIX = "[degraded-log] "
# HELIOS_DB_SPILL_PATH overrides it; the test suite sets it so no test can
# append to the repo's logs/.
_SPILL_PATH = Path(os.getenv("HELIOS_DB_SPILL_PATH")
                   or Path(__file__).parent / "logs" / "db_write_spill.jsonl")
_LAST_WRITE_ALERT: dict[str, float] = {}
# The kind of record each writer spills, so scripts/replay_spill.py knows
# which table a line belongs to without parsing the writer name.
_SPILL_KINDS = {"log_trade": "trade", "log_signal": "signal", "log_order": "order",
                "log_regime": "regime", "log_pending_approval": "approval",
                "log_activity": "activity"}


def _spill(writer: str, record: dict, error: str) -> None:
    """One JSONL line per failed write. uuid identifies the line for
    scripts/replay_spill.py (its replay ledger); kind names the table; env is
    the process's TRADING_ENV, which not every record carries."""
    import uuid as _uuid
    try:
        _SPILL_PATH.parent.mkdir(exist_ok=True)
        with open(_SPILL_PATH, "a") as f:
            f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "writer": writer,
                                "uuid": _uuid.uuid4().hex, "kind": _SPILL_KINDS.get(writer, writer),
                                "env": TRADING_ENV,
                                "error": error[:300], "record": record}, default=str) + "\n")
    except Exception as e:
        logging.error(f"{writer}: spill failed too: {e}")


def _record_write_failure(writer: str, exc: Exception, record: dict) -> None:
    logging.error(f"{writer} failed: {exc}")
    _spill(writer, record, str(exc))
    now = _time.time()
    if now - _LAST_WRITE_ALERT.get(writer, 0) < 3600:
        return
    _LAST_WRITE_ALERT[writer] = now
    try:
        import alerts
        alerts._send(f"⚠️ DB WRITE FAILED — {writer}\n{str(exc)[:200]}\n"
                     f"Rows are being saved to logs/{_SPILL_PATH.name}; check Postgres.")
    except Exception:
        pass


def _rollback_quietly(conn) -> None:
    """Roll back, ignoring a dead connection: rollback() raising there
    skipped the spill after it, losing the failed row."""
    try:
        conn.rollback()
    except Exception:
        pass


# A failed connect is retried after each of these delays (seconds) when the
# error looks transient (DNS, refused, reset); about 2 s in all, so a short
# blip doesn't spill the row. Writers only: reads keep failing fast. The
# stop and fill writers (upsert_position_stop ... _write_order_fill) retry
# only the fast failures (retry_timeouts=False): most of their calls run
# under a ticker or reconcile lock.
_CONNECT_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.5)
_TRANSIENT_CONNECT_MARKERS = (
    "could not translate host", "temporary failure in name resolution",
    "name or service not known", "connection refused", "connection reset",
    "server closed the connection", "could not connect to server", "timeout expired",
)


# A connect that ran into connect_timeout (10 s each) is a slow failure:
# callers holding a ticker or reconcile lock don't retry it (retry_timeouts).
_SLOW_CONNECT_MARKERS = ("timeout expired", "timed out")
# With retry_timeouts=False, an attempt that took longer than this is slow
# whatever its message says: libpq's host lookup is outside connect_timeout,
# so a "temporary failure in name resolution" can come after a resolver
# timeout of several seconds.
_FAST_CONNECT_MAX_S = 1.0


def _is_transient_connect_error(exc: Exception, retry_timeouts: bool = True) -> bool:
    """True for a connect error worth retrying. retry_timeouts=False leaves
    out the slow ones (_SLOW_CONNECT_MARKERS), whatever else the message says,
    so only fast failures (DNS, refused, reset) are retried."""
    msg = str(exc).lower()
    if not retry_timeouts and any(m in msg for m in _SLOW_CONNECT_MARKERS):
        return False
    return any(m in msg for m in _TRANSIENT_CONNECT_MARKERS)


def _connect_with_retry(writer: str, retry_timeouts: bool = True):
    """A pooled connection, retrying a transient connect error with the same
    short backoff as _writer_conn; raises the last error (no spill).
    retry_timeouts=False: a connect timeout, or any attempt that took
    longer than _FAST_CONNECT_MAX_S, is not retried (it raises at once, as a
    bare _get_conn would), so a writer under a ticker or reconcile lock adds
    at most the backoff (about 2 s) plus two fast attempts to its hold. Only
    the connect is retried, never a statement."""
    delays = list(_CONNECT_RETRY_DELAYS)
    while True:
        started = _time.monotonic()
        try:
            return _get_conn()
        except Exception as e:
            slow = not retry_timeouts and _time.monotonic() - started > _FAST_CONNECT_MAX_S
            if delays and not slow and _is_transient_connect_error(e, retry_timeouts=retry_timeouts):
                delay = delays.pop(0)
                logging.warning(f"{writer}: transient connect error, retrying in {delay}s: {e}")
                _time.sleep(delay)
                continue
            raise


def _stop_writer_conn(writer: str, connect_retry: bool = True):
    """The connection for a stop or fill writer: _connect_with_retry with
    retry_timeouts=False, or with connect_retry=False a bare _get_conn (one
    attempt), for the writes that run before a stop is placed, so a
    placement never waits on a DB retry."""
    if connect_retry:
        return _connect_with_retry(writer, retry_timeouts=False)
    return _get_conn()


def _writer_conn(writer: str, record: dict, connect_retry: bool = True):
    """A pooled connection for a writer, or None after spilling the record.
    Getting the connection used to sit outside the writers' try, so a DNS or
    pool failure lost the row with no spill (limitations audit 18:53, #8).
    A transient connect error is retried with a short backoff first.
    connect_retry=False: one attempt, then the same spill, for a write that
    runs while a fill's shares wait for their stop."""
    delays = list(_CONNECT_RETRY_DELAYS) if connect_retry else []
    while True:
        try:
            return _get_conn()
        except Exception as e:
            if delays and _is_transient_connect_error(e):
                delay = delays.pop(0)
                logging.warning(f"{writer}: transient connect error, retrying in {delay}s: {e}")
                _time.sleep(delay)
                continue
            _record_write_failure(writer, e, record)
            return None


def _insert_trade_row(cur, writer: str, symbol: str, side: str, quantity, price,
                      reason: str, price_source, order_row_id: int | None) -> None:
    """INSERT one trades row on cur. With order_row_id None the statement and
    values are the ones used before migration 78. With an id, it is written
    to trades.order_row_id; if that column doesn't exist yet (migration 78
    pending), rolls back to a savepoint (keeping anything the caller did
    earlier in the transaction) and inserts the row without it, so a
    missing column never loses the trade row. The caller commits. Raises
    on any other error."""
    base_sql = ("INSERT INTO trades (symbol, trading_env, side, quantity, price, reason, "
                "price_source")
    base_vals = (symbol, TRADING_ENV, side, quantity, price, reason, price_source)
    if order_row_id is None:
        cur.execute(base_sql + ") VALUES (%s,%s,%s,%s,%s,%s,%s)", base_vals)
        return
    cur.execute("SAVEPOINT trade_order_row_id")
    try:
        cur.execute(base_sql + ", order_row_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    base_vals + (order_row_id,))
    except psycopg2.errors.UndefinedColumn:
        # Migration 78 not applied yet (it runs in init_db at stack start).
        cur.execute("ROLLBACK TO SAVEPOINT trade_order_row_id")
        logging.warning(f"{writer}: {symbol} trade stored without order_row_id {order_row_id} "
                        f"(migration 78 pending)")
        cur.execute(base_sql + ") VALUES (%s,%s,%s,%s,%s,%s,%s)", base_vals)
    cur.execute("RELEASE SAVEPOINT trade_order_row_id")


def log_trade(symbol: str, side: str, quantity: int, price: float, reason: str,
              price_source: str | None = None, order_row_id: int | None = None,
              connect_retry: bool = True) -> bool:
    """price_source: 'fill', 'quote', 'decision' or None (unknown). A
    missing, zero or non-finite price is stored NULL with source 'none',
    not 0.0 (professor M109). order_row_id: the orders.id this trade was
    booked from, where the caller has it (else NULL). Returns True if the
    row was committed, False if the write failed (and was spilled).
    connect_retry=False: one connect attempt (_writer_conn), for a trade
    row written before the fill's stop is placed."""
    import math
    try:
        ok = float(price) > 0 and math.isfinite(float(price))
    except (TypeError, ValueError):
        ok = False
    if not ok:
        price, price_source = None, "none"
    rec = {"symbol": symbol, "side": side, "quantity": quantity, "price": price, "reason": reason,
           "price_source": price_source}
    if order_row_id is not None:
        rec["order_row_id"] = order_row_id
    # The default call is the one from before connect_retry existed.
    conn = (_writer_conn("log_trade", rec) if connect_retry
            else _writer_conn("log_trade", rec, connect_retry=False))
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            _insert_trade_row(cur, "log_trade", symbol, side, quantity, price, reason,
                              price_source, order_row_id)
        conn.commit()
        return True
    except Exception as e:
        _rollback_quietly(conn)
        _record_write_failure("log_trade", e, rec)
        return False
    finally:
        _put_conn(conn)


def _finite_json(o, replaced: list | None = None, path: str = ""):
    """o with NaN/inf floats replaced by None: Postgres jsonb rejects them,
    and json.loads accepts "NaN" from model output, so one such value lost
    the whole verdict row (professor M106). Appends to `replaced` the dotted
    path of each value swapped (a list item by its index; "" for o itself),
    so the caller can record how many and where."""
    import math
    if isinstance(o, float):
        if math.isfinite(o):
            return o
        if replaced is not None:
            replaced.append(path)
        return None
    if isinstance(o, dict):
        return {k: _finite_json(v, replaced, f"{path}.{k}" if path else str(k))
                for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_finite_json(v, replaced, f"{path}.{i}" if path else str(i))
                for i, v in enumerate(o)]
    return o


def log_signal(symbol: str, signal: str, confidence: float, reasoning: str,
               model: str | None = None, provenance: dict | None = None,
               decision: dict | None = None, prompt: str | None = None) -> int | None:
    """Returns the new row's id, or None if the full row wasn't written
    (a fallback or degraded row, or a spill)."""
    replaced: list = []
    # decision first, so its model_output paths lead nonfinite_paths
    decision = _finite_json(decision, replaced, "decision")
    provenance = _finite_json(provenance, replaced, "provenance")
    if replaced and isinstance(decision, dict):
        decision["nonfinite_replaced"] = len(replaced)   # nulls that were NaN/inf
        decision["nonfinite_paths"] = replaced[:50]      # where (decision.model_output....)
    rec = {"symbol": symbol, "signal": signal, "confidence": confidence, "reasoning": reasoning,
           "trading_env": TRADING_ENV, "model": model, "provenance": provenance,
           "decision": decision}
    conn = _writer_conn("log_signal", rec)
    if conn is None:
        return None
    new_id = None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO signals (symbol, signal, confidence, reasoning, trading_env, model, "
                "provenance, decision, prompt) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (symbol, signal, confidence, reasoning, TRADING_ENV, model,
                 psycopg2.extras.Json(provenance) if provenance is not None else None,
                 psycopg2.extras.Json(decision, dumps=lambda o: json.dumps(o, default=str))
                 if decision is not None else None,
                 prompt),
            )
            row = cur.fetchone()
            new_id = row[0] if row else None
        conn.commit()
        return new_id
    except psycopg2.errors.UndefinedColumn:
        # Migrations 55-56 (or older) not applied yet; they run in init_db at
        # stack start. Keep the verdict: first with env/model/provenance
        # (51-53), else the bare row marked as degraded so it can't pass for
        # a legacy row (professor C11/M40). Both are also spilled in full.
        conn.rollback()
        _spill("log_signal", rec, "missing columns")
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO signals (symbol, signal, confidence, reasoning, trading_env, model, "
                    "provenance) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (symbol, signal, confidence, reasoning, TRADING_ENV, model,
                     psycopg2.extras.Json(provenance) if provenance is not None else None),
                )
            conn.commit()
            logging.warning(f"log_signal: {symbol} stored without decision/prompt (migrations pending)")
        except psycopg2.errors.UndefinedColumn:
            conn.rollback()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO signals (symbol, signal, confidence, reasoning) VALUES (%s,%s,%s,%s)",
                        (symbol, signal, confidence, DEGRADED_SIGNAL_PREFIX + (reasoning or "")),
                    )
                conn.commit()
                logging.warning(f"log_signal: {symbol} stored as a degraded row (migrations pending)")
            except Exception as e:
                _rollback_quietly(conn)
                _record_write_failure("log_signal", e, rec)
        except Exception as e:
            _rollback_quietly(conn)
            _record_write_failure("log_signal", e, rec)
    except Exception as e:
        _rollback_quietly(conn)
        _record_write_failure("log_signal", e, rec)
    finally:
        _put_conn(conn)


def log_snapshot(total_value: float, cash: float, positions: dict,
                 benchmark: dict | None = None) -> None:
    """
    benchmark: optional {"SPY": price, "QQQ": price} snapshot taken at the
    same moment, so the equity curve can be rebased against a real benchmark
    instead of only a flat $-start-value line.
    """
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO portfolio_snapshots (total_value, trading_env, cash, positions_json, benchmark_json) "
                "VALUES (%s,%s,%s,%s,%s)",
                (total_value, TRADING_ENV, cash, psycopg2.extras.Json(_finite_json(positions)),
                 psycopg2.extras.Json(_finite_json(benchmark)) if benchmark else None),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"log_snapshot failed: {e}")
    finally:
        _put_conn(conn)


def get_recent_trades(limit: int = 50) -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT symbol, side, quantity, price, timestamp, reason, price_source "
                "FROM trades WHERE trading_env=%s ORDER BY timestamp DESC LIMIT %s",
                (TRADING_ENV, limit),
            )
            return [
                # price is NULL when no price was known (price_source 'none').
                {"symbol": r[0], "side": r[1], "quantity": r[2],
                 "price": float(r[3]) if r[3] is not None else None, "timestamp": r[4], "reason": r[5],
                 "price_source": r[6]}
                for r in cur.fetchall()
            ]
    except Exception as e:
        logging.error(f"get_recent_trades failed: {e}")
        return []
    finally:
        _put_conn(conn)


def append_chat_message(user_id: str, role: str, content: str) -> None:
    """Persists one turn of a chat_assistant conversation. Keyed by Telegram
    numeric user_id (not display name, which can collide/change) so DB-backed
    history survives process restarts and is shared between the full
    pipeline's telegram_bot.py and the overnight standby_bot.py — a user
    chatting through an evening handoff shouldn't lose context."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chat_history (user_id, role, content) VALUES (%s,%s,%s)",
                (str(user_id), role, content),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"append_chat_message failed: {e}")
    finally:
        _put_conn(conn)


def get_chat_history(user_id: str, limit: int = 12, max_age_hours: float = 4) -> list[dict]:
    """Returns the most recent turns for this user, oldest first, ready to
    prepend to a fresh messages list. Bounded by both count and age — an
    unrelated question hours/days later shouldn't drag in a stale, no-longer-
    relevant conversation (max_age_hours matches REBUY_COOLDOWN_HOURS'
    convention elsewhere in this codebase for "how long is context fresh")."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT role, content FROM chat_history "
                "WHERE user_id = %s AND timestamp > NOW() - (%s || ' hours')::INTERVAL "
                "ORDER BY timestamp DESC LIMIT %s",
                (str(user_id), max_age_hours, limit),
            )
            rows = cur.fetchall()
            return [{"role": r[0], "content": r[1]} for r in reversed(rows)]
    except Exception as e:
        logging.error(f"get_chat_history failed: {e}")
        return []
    finally:
        _put_conn(conn)


# decision key set on every row whose provenance is a copy of its verdict's
# (agents.crew._route_row_fields: the routing-exit rows). Readers that count
# provenance skip these rows so one verdict's provenance counts once.
_VERDICT_COPY_KEY = "route_exit"


# Signal types crew.py logs for routing decisions, not analyst verdicts.
_NON_ANALYST_SIGNALS = ("SCREENED_OUT", "CATALYST_BLOCKED", "COOLDOWN_SKIPPED", "SELL_NO_POSITION",
                        "SELL_POSITION_UNREADABLE", "ROUTE_GUARD_UNREADABLE", "SELL_GUARD_SKIPPED",
                        "EARNINGS_BLOCKED", "ROUTE_APPROVAL_PENDING", "ROUTE_NO_PRICE",
                        "ROUTE_ZERO_SHARES", "ROUTE_CONCENTRATION_ZERO", "ROUTE_NO_BROKER", "NO_VERDICT",
                        # Written at 0.0: read as a verdict it made a healthy
                        # holding look like conviction 0, a swap candidate.
                        "CATALYST_GATE_ERROR", "SHADOW_SWAP",
                        # Log-only plan level watcher (audit A2114-4).
                        "PLAN_LEVEL_HIT",
                        # A sell skipped because the market was closed (A0903-4).
                        "SELL_SKIPPED_CLOSED",
                        # An analysis that produced no verdict (log-only, M166).
                        "ANALYST_FAILED",
                        # A pass not sized because RiskManager could not start.
                        "ROUTE_RISK_INIT_FAILED",
                        # A buy the micro-tier per-name cap left at 0 shares.
                        "ROUTE_MICRO_NAME_CAP",
                        # A buy with no screener new fact behind it.
                        "ROUTE_NO_NEW_FACT",
                        # Routing raised after the verdict was written.
                        "ROUTE_ERROR",
                        # Log-only: a screener pass, and a screen or analysis
                        # task that expired, was revoked or failed for good.
                        "SCREENED_IN", "EVENT_LOST",
                        # Log-only: a held-position review skipped because
                        # broker positions could not be read.
                        "REVIEW_SKIPPED",
                        # Log-only: a held name moved 5%+ today (no review).
                        "HELD_MOVE_SHADOW",
                        # Drop watch row (tasks.dip_watch); a review it queues
                        # writes its own verdict row.
                        "DIP_WATCH_SHADOW",
                        # Trim/exit rule row (agents/trim_exit.py), one per held
                        # review: kept out of the verdict reads, so it confirms
                        # nothing and never reaches the brief.
                        "TRIM_EXIT_RULE", "STOPOUT_REENTRY_SHADOW",
                        "ENTRY_QUALITY_SHADOW",
                        # A buy skipped by the live entry gates
                        # (agents/crew.py:_entry_gate).
                        "ENTRY_GATE_BLOCKED")


def get_latest_signal_for(ticker: str, with_trigger: bool = False,
                          strict: bool = False) -> dict | None:
    """Most recent analysis result for a ticker, regardless of verdict —
    every call to agents.analyst.analyze() logs here (see analyst.py's
    db.log_signal call), including routine HOLDs on positions already
    held, not just actionable OPEN/ADD/TRIM/EXIT ones. This is the
    freshest conviction reading available for a held position between
    its entry and whenever position_stops.conviction next gets touched
    (only on a fresh ADD) — used by RiskManager.find_swap_candidate to
    judge whether a held position still deserves its size, not just what
    conviction it was entered at.

    Skips the routing rows crew.py writes to the same table (SCREENED_OUT and
    CATALYST_BLOCKED at 0.0, COOLDOWN_SKIPPED, SELL_NO_POSITION). Before
    2026-10-27 one screened-out headline made a healthy holding read as
    conviction 0, which passes the swap test.
    with_trigger: also return the row's id and its provenance trigger record
    (for the low-conviction sell's confirmation record, audit 11-06 23:24 #4).
    strict: raise on a DB error instead of returning None, for a caller that
    must tell "no previous verdict" from "unknown"."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            latest = ("SELECT id, timestamp FROM signals "
                      "WHERE symbol=%s AND signal NOT IN %s "
                      # Paper verdicts must not drive live decisions (professor M35).
                      # NULL = rows from before migration 51.
                      "AND (trading_env=%s OR (trading_env IS NULL AND COALESCE(reasoning, '') NOT LIKE %s)) "
                      "ORDER BY timestamp DESC LIMIT 1")
            # The row is picked first and its provenance read by id after,
            # so the trigger JSON is read for one row, not every candidate.
            cur.execute(
                "SELECT s.signal, s.confidence, s.timestamp"
                + (", s.id, s.provenance->'trigger'" if with_trigger else "")
                + f" FROM ({latest}) k JOIN signals s ON s.id = k.id",
                (ticker, _NON_ANALYST_SIGNALS, TRADING_ENV, DEGRADED_SIGNAL_PREFIX + '%'),
            )
            row = cur.fetchone()
            if not row:
                return None
            out = {"signal": row[0], "confidence": float(row[1] or 0), "timestamp": row[2]}
            if with_trigger:
                out.update(id=row[3], trigger=row[4] if isinstance(row[4], dict) else None)
            return out
    except Exception as e:
        logging.error(f"get_latest_signal_for({ticker}) failed: {e}")
        if strict:
            raise
        return None
    finally:
        _put_conn(conn)


# Signal kinds written only for the record (from 11-02): an analysis with no
# verdict (ANALYST_FAILED from the analyst, NO_VERDICT from the scan guard)
# and a scan pass not routed for want of a broker (ROUTE_NO_BROKER); from
# 11-03 also a pass not sized because RiskManager could not start
# (ROUTE_RISK_INIT_FAILED), a routing raise (ROUTE_ERROR), a screener pass
# (SCREENED_IN) and a lost screen or analysis task (EVENT_LOST); from 11-04
# also a held-position review skipped for want of broker positions
# (REVIEW_SKIPPED); from 11-05 a held name that moved 5%+ in a session
# (HELD_MOVE_SHADOW); later the trim/exit rule's row (TRIM_EXIT_RULE).
_RECORD_ONLY_SIGNALS = ("ANALYST_FAILED", "NO_VERDICT", "ROUTE_NO_BROKER", "ROUTE_RISK_INIT_FAILED",
                        "ROUTE_ERROR", "SCREENED_IN", "EVENT_LOST", "REVIEW_SKIPPED", "HELD_MOVE_SHADOW",
                        "DIP_WATCH_SHADOW", "TRIM_EXIT_RULE", "STOPOUT_REENTRY_SHADOW",
                        "ENTRY_QUALITY_SHADOW")


def get_recent_signals(limit: int = 50) -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            # Row kinds added on 11-02 for the record only are left out, so
            # the setup gate's "recent signal" corroboration (and its 50-row
            # window) reads what it read before.
            cur.execute(
                "SELECT symbol, signal, confidence, timestamp, reasoning "
                "FROM signals WHERE signal NOT IN %s ORDER BY timestamp DESC LIMIT %s",
                (_RECORD_ONLY_SIGNALS, limit),
            )
            return [
                {"symbol": r[0], "signal": r[1], "confidence": float(r[2] or 0),
                 "timestamp": r[3], "reasoning": r[4]}
                for r in cur.fetchall()
            ]
    except Exception as e:
        logging.error(f"get_recent_signals failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_portfolio_history(limit: int = 288) -> list[dict]:
    """Returns up to `limit` snapshots in chronological order (288 = 24h at 5-min ticks)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT timestamp, total_value, cash, benchmark_json FROM portfolio_snapshots "
                "WHERE trading_env=%s ORDER BY timestamp DESC LIMIT %s",
                (TRADING_ENV, limit),
            )
            rows = cur.fetchall()
        return [
            {"timestamp": r[0], "total_value": float(r[1]), "cash": float(r[2]),
             "benchmark": r[3] or {}}
            for r in reversed(rows)
        ]
    except Exception as e:
        logging.error(f"get_portfolio_history failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_first_snapshot_since(since: datetime) -> dict | None:
    """The earliest portfolio snapshot at or after `since` for this
    TRADING_ENV with a positive total_value: {"timestamp", "total_value",
    "skipped_nonpositive"} (how many earlier snapshots since `since` read
    $0 or less, e.g. a cold-start read before the broker connected), or None
    (none yet, or a failed read). Read-only; used by the daily-loss shadow."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 5000")
            cur.execute(
                "SELECT timestamp, total_value, "
                "(SELECT COUNT(*) FROM portfolio_snapshots z WHERE z.trading_env=%s "
                " AND z.timestamp >= %s AND z.timestamp < s.timestamp "
                " AND (z.total_value IS NULL OR z.total_value <= 0)) "
                "FROM portfolio_snapshots s "
                "WHERE trading_env=%s AND timestamp >= %s AND total_value > 0 "
                "ORDER BY timestamp ASC LIMIT 1",
                (TRADING_ENV, since, TRADING_ENV, since),
            )
            row = cur.fetchone()
        if not row or row[1] is None:
            return None
        return {"timestamp": row[0], "total_value": float(row[1]),
                "skipped_nonpositive": int(row[2] or 0) if len(row) > 2 else 0}
    except Exception as e:
        logging.error(f"get_first_snapshot_since failed: {e}")
        return None
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Market regime
# ---------------------------------------------------------------------------

def log_regime(
    regime: str,
    score: float,
    confidence: float,
    signals: dict,
    portfolio_impact: dict,
    reasoning: str,
    regime_type: str = "overall",
    sector_etf: str | None = None,
) -> None:
    """Failures (connection or insert) are spilled like the other writers,
    so a lost regime row shows up in the spill count, not only the log."""
    rec = {"regime": regime, "score": score, "confidence": confidence, "signals": signals,
           "portfolio_impact": portfolio_impact, "reasoning": reasoning,
           "regime_type": regime_type, "sector_etf": sector_etf}
    conn = _writer_conn("log_regime", rec)
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO market_regime_log "
                "(regime, score, confidence, signals_json, portfolio_impact_json, reasoning, "
                " regime_type, sector_etf) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    regime, score, confidence,
                    psycopg2.extras.Json(_finite_json(signals)),
                    psycopg2.extras.Json(_finite_json(portfolio_impact)),
                    reasoning, regime_type, sector_etf,
                ),
            )
        conn.commit()
    except Exception as e:
        _rollback_quietly(conn)
        _record_write_failure("log_regime", e, rec)
    finally:
        _put_conn(conn)


def get_latest_sector_regime(sector_etf: str) -> dict | None:
    """Newest sector-regime row for one sector ETF (the GICS sweep, its
    fallback, or the thesis-sector rows), or None. Record-only reader for an
    entry's provenance (audit 11-07 01:08 #5); raises on a DB error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT regime, score, regime_type, timestamp FROM market_regime_log "
                "WHERE sector_etf=%s AND regime_type IN ('gics_sector','gics_sector_fallback','sector') "
                "ORDER BY timestamp DESC LIMIT 1", (sector_etf,))
            row = cur.fetchone()
        if not row:
            return None
        return {"label": row[0], "score": float(row[1]) if row[1] is not None else None,
                "regime_type": row[2], "at": row[3].isoformat() if hasattr(row[3], "isoformat") else row[3]}
    finally:
        _put_conn(conn)


def get_latest_regime() -> dict | None:
    """Newest regime row. Sector rows share the table, so with
    REGIME_OVERALL_ONLY set only overall-market rows (or legacy NULL ones)
    count; without it the newest row of any type wins (default, unchanged
    until Luke decides; A2053-1 / A0853-1)."""
    from config import REGIME_OVERALL_ONLY
    where = ("WHERE regime_type = 'overall' OR regime_type IS NULL "
             if REGIME_OVERALL_ONLY else "")
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT regime, score, confidence, signals_json, portfolio_impact_json, reasoning, timestamp, "
                "regime_type, sector_etf "
                f"FROM market_regime_log {where}ORDER BY timestamp DESC LIMIT 1"
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "regime": row[0],
            "score": float(row[1]),
            "confidence": float(row[2]),
            "signals_json": row[3],
            "portfolio_impact_json": row[4],
            "reasoning": row[5],
            "timestamp": row[6],
            # "overall" or e.g. "gics_sector:XLK" (log-only, A0853-1).
            "regime_source": ":".join(filter(None, (row[7] or "overall", row[8]))),
        }
    except Exception as e:
        logging.error(f"get_latest_regime failed: {e}")
        return None
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Pending approvals
# ---------------------------------------------------------------------------

def has_active_approval(ticker: str, strict: bool = False) -> bool:
    """Return True if this ticker already has a PENDING or PROCESSING approval.
    strict: raise on a DB error instead of reading it as "none", so a buy
    can fail closed (audit 11-06 21:36 #8)."""
    bound = _STATEMENT_BOUND.get()
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if bound is not None:
                cur.execute("SET LOCAL statement_timeout = %s", (bound,))
            cur.execute(
                "SELECT 1 FROM pending_approvals "
                "WHERE ticker=%s AND trading_env=%s AND status IN ('PENDING','PROCESSING') LIMIT 1",
                (ticker, TRADING_ENV),
            )
            return cur.fetchone() is not None
    except Exception as e:
        if bound is not None:
            # A bounded read is a record-only caller's: a WARNING with the
            # marker, so error scans don't read it as a route failure.
            logging.warning(f"has_active_approval failed (gate_route shadow, bounded): {e}")
        else:
            logging.error(f"has_active_approval failed: {e}")
        if strict:
            raise
        return False
    finally:
        if bound is not None:
            try:
                conn.rollback()   # ends the transaction, and the SET LOCAL with it
            except Exception:
                pass
        _put_conn(conn)


def get_last_executed_approval(ticker: str, hours: int, strict: bool = False) -> dict | None:
    """Most recent decided OPEN/ADD for this ticker within the lookback
    window, or None. Used to cool down repeat buys — auto-execute completes
    a decision within seconds, so has_active_approval's PENDING/PROCESSING
    check alone doesn't stop the next independent event from re-buying the
    same ticker minutes later.

    Originally matched status='APPROVED' only -- but a market-closed
    deferral (execution.execute_approved's market-hours gate, 2026-07-28)
    leaves an approval at status='FAILED' with a retry scheduled for the
    next open, and an APPROVED-only filter couldn't see that as "already
    decided." Incident 2026-07-29: the same Teradyne earnings release,
    covered by six different outlets, independently triggered six full
    analyses pre-market; each deferred (never reached APPROVED), so this
    cooldown never blocked the next one, and all six retried and executed
    within the same 20-second window at the open -- 6x the intended
    position, bought chasing the top of the day's gap. FAILED now counts
    too, so the first analysis's deferral alone is enough to cool down a
    same-or-lower-conviction duplicate. EXPIRED/REJECTED are deliberately
    excluded -- a stale-and-discarded or human-vetoed recommendation
    shouldn't suppress a fresh, independent read on the same ticker.
    strict: raise on a DB error instead of returning None (audit 11-06
    21:36 #8)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT conviction, decided_at FROM pending_approvals "
                "WHERE ticker=%s AND trading_env=%s AND action IN ('OPEN','ADD') "
                "AND status IN ('APPROVED','FAILED') "
                "AND decided_at > NOW() - (%s || ' hours')::interval "
                "ORDER BY decided_at DESC LIMIT 1",
                (ticker, TRADING_ENV, hours),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {"conviction": row[0], "decided_at": row[1]}
    except Exception as e:
        logging.error(f"get_last_executed_approval failed: {e}")
        if strict:
            raise
        return None
    finally:
        _put_conn(conn)



def get_open_lots_initial_stops(ticker: str, strict: bool = False) -> list[dict]:
    """The ticker's open lots in this environment (trade_outcomes rows with no
    exit, not orphaned), oldest first: [{lot_id, approval_id, action,
    entry_price, entry_date, fill_risk_per_share, stop_loss_price}], with the
    approval's stop. Read by the record-only per-lot R at an ADD's stop
    (execution._record_add_lot_r). strict: raise on a DB error instead of
    returning []."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT t.id, t.approval_id, t.action, t.entry_price, t.entry_date, "
                "t.fill_risk_per_share, p.stop_loss_price "
                "FROM trade_outcomes t LEFT JOIN pending_approvals p ON p.id = t.approval_id "
                "WHERE t.ticker=%s AND t.trading_env=%s AND t.exit_date IS NULL "
                "AND t.orphaned_at IS NULL ORDER BY t.entry_date, t.id",
                (ticker, TRADING_ENV),
            )
            rows = cur.fetchall()

        def _f(v):
            return float(v) if v is not None else None
        return [{"lot_id": r[0], "approval_id": r[1], "action": r[2], "entry_price": _f(r[3]),
                 "entry_date": r[4].isoformat() if hasattr(r[4], "isoformat") else r[4],
                 "fill_risk_per_share": _f(r[5]), "stop_loss_price": _f(r[6])} for r in rows]
    except Exception as e:
        logging.error(f"get_open_lots_initial_stops({ticker}) failed: {e}")
        if strict:
            raise
        return []
    finally:
        _put_conn(conn)


_OPEN_LOT_FILLS_LIMIT = 500


def get_open_lot_fills(ticker: str, strict: bool = False) -> dict:
    """One bounded read for the record-only entry_basis row (execution.
    _record_entry_basis): the ticker's open lots in this environment
    (trade_outcomes, no exit, not orphaned) with their BUY orders' fills, and
    the SELL trades since the oldest open lot's entry (a partial exit leaves
    its lot open), oldest first. {"lots": [{approval_id, entry_date,
    outcome_entry, fills: [(fill_price, filled_qty)]}], "sells": [{ts, qty}],
    "truncated": the read hit its row limit}.
    strict: raise on a DB error instead of returning empty lists."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '3s'")
            cur.execute(
                "WITH lots AS (SELECT id, approval_id, entry_date, entry_price FROM trade_outcomes "
                "  WHERE ticker=%s AND trading_env=%s AND exit_date IS NULL AND orphaned_at IS NULL) "
                "SELECT 'lot', l.entry_date, l.approval_id, l.entry_price, o.fill_price, o.filled_qty "
                "  FROM lots l LEFT JOIN orders o ON o.approval_id = l.approval_id AND o.side = 'BUY' "
                "  AND o.ticker = %s AND o.trading_env = %s AND o.fill_price IS NOT NULL "
                "  AND o.filled_qty > 0 "
                "UNION ALL "
                "SELECT 'sell', t.timestamp, NULL, NULL, NULL, t.quantity FROM trades t "
                "  WHERE t.symbol=%s AND t.trading_env=%s AND t.side='SELL' "
                "  AND t.timestamp >= (SELECT min(entry_date) FROM lots) "
                f"ORDER BY 2 LIMIT {_OPEN_LOT_FILLS_LIMIT}",
                (ticker, TRADING_ENV, ticker, TRADING_ENV, ticker, TRADING_ENV),
            )
            rows = cur.fetchall()
        conn.rollback()

        def _f(v):
            return float(v) if v is not None else None
        lots: dict = {}
        sells = []
        for kind, ts, approval_id, outcome_entry, fill, qty in rows:
            if kind == "sell":
                if _f(qty):
                    sells.append({"ts": ts, "qty": abs(_f(qty))})
                continue
            lot = lots.setdefault((approval_id, ts), {"approval_id": approval_id, "entry_date": ts,
                                                      "outcome_entry": _f(outcome_entry),
                                                      "fills": []})
            if fill is not None and qty is not None:
                lot["fills"].append((_f(fill), _f(qty)))
        return {"lots": list(lots.values()), "sells": sells,
                "truncated": len(rows) >= _OPEN_LOT_FILLS_LIMIT}
    except Exception as e:
        logging.error(f"get_open_lot_fills({ticker}) failed: {e}")
        if strict:
            raise
        return {"lots": [], "sells": [], "truncated": False}
    finally:
        _put_conn(conn)


def get_universe_sweep_coverage(day: str) -> tuple[list[str], list[str]]:
    """(names queued by the day's universe sweep, names with a verdict from
    it), for the ET day given as an ISO date. Raises on a database error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT extra_json FROM activity_feed WHERE stage='universe_sweep' "
                        "AND ts >= (%s::date)::timestamp AT TIME ZONE 'America/New_York' "
                        "ORDER BY ts DESC LIMIT 5", (day,))
            queued = next((r[0].get("queued") or [] for r in cur.fetchall()
                           if isinstance(r[0], dict) and r[0].get("day") == day
                           and r[0].get("env") == TRADING_ENV), [])
            cur.execute("SELECT DISTINCT symbol FROM signals WHERE trading_env=%s "
                        "AND timestamp >= (%s::date)::timestamp AT TIME ZONE 'America/New_York' "
                        "AND timestamp < (%s::date + 1)::timestamp AT TIME ZONE 'America/New_York' "
                        "AND provenance->'trigger'->>'path' = 'universe_sweep' "
                        "AND signal IN ('OPEN','ADD','HOLD','WATCH','PASS','TRIM','EXIT')",
                        (TRADING_ENV, day, day))
            done = [r[0] for r in cur.fetchall()]
        conn.rollback()
        return list(queued), done
    finally:
        _put_conn(conn)


def get_trend_bypass_inputs(ticker: str, base_before, titles_since) -> dict:
    """Stored inputs of agents/trend_bypass.py for one ticker, in one READ
    ONLY transaction with a 3 s statement timeout: the newest consensus
    record that holds data (status ok or partial: a partial one is never
    passed over for an older complete one), the baseline (the newest at or
    before base_before, else the oldest), the newest fundamentals_history
    row, the stored market cap, the news titles published since titles_since
    and the publication time of the newest of the last 200 headlines stored
    for any name. Raises on a database error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 3000")
            keys = ("fetched_at", "eps_estimate", "revenue_estimate", "eps_history")
            q = ("SELECT fetched_at, eps_estimate, revenue_estimate, eps_history "
                 "FROM earnings_consensus_history WHERE ticker=%s AND status IN ('ok','partial') ")

            def one(tail, *args):
                cur.execute(q + tail, (ticker, *args))
                row = cur.fetchone()
                return dict(zip(keys, row)) if row else None
            newest = one("ORDER BY fetched_at DESC LIMIT 1")
            base = (one("AND fetched_at <= %s ORDER BY fetched_at DESC LIMIT 1", base_before)
                    or one("ORDER BY fetched_at ASC LIMIT 1"))
            cur.execute("SELECT recorded_at, revenue_growth_yoy FROM fundamentals_history "
                        "WHERE ticker=%s ORDER BY recorded_at DESC LIMIT 1", (ticker,))
            f = cur.fetchone()
            cur.execute("SELECT title FROM news_log WHERE ticker=%s AND published_at >= %s "
                        "AND title IS NOT NULL", (ticker, titles_since))
            titles = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT MAX(published_at) FROM (SELECT published_at FROM news_log "
                        "ORDER BY id DESC LIMIT 200) t WHERE published_at <= NOW()")
            news_newest = (cur.fetchone() or [None])[0]
            cur.execute("SELECT market_cap FROM fundamentals WHERE ticker=%s", (ticker,))
            cap = (cur.fetchone() or [None])[0]
        conn.rollback()
        return {"consensus": newest, "consensus_base": base,
                "fundamentals": {"recorded_at": f[0], "revenue_growth_yoy": f[1],
                                 "market_cap": cap} if f else None,
                "titles": titles, "news_newest_at": news_newest}
    finally:
        _put_conn(conn)


def get_last_broker_exit(ticker: str, days: int, strict: bool = False) -> dict | None:
    """The newest exit the bot did not place on this ticker (trade_outcomes
    exit_source 'broker_exit': a resting stop fill, or a sale made at the
    broker; the bot's own backstop_sell and manual_sell are not included)
    within `days`, or None. The lots closed at that same time are grouped:
    hours_since (from the fill time when known, else the reconcile time),
    lots, lot_outcome_pct and lot_alpha_pct (percent, from the stored
    fractions; None when not stored) and lot_convictions.
    entries_since_exit counts the OPEN/ADD approvals decided (APPROVED or
    FAILED, as the rebuy cooldown counts them) after that exit, so a reader
    can tell the first buy back from later ones. Read by the
    stop-out re-entry shadow, whose record the live entry gate
    (agents/crew.py:_entry_gate) reads; never by sizing. A stop fill
    is reconciled up to ~20 min after it fills, so a buy in that gap sees
    no exit. strict: raise on a DB error instead of returning None.
    Inside a statement_bound block the reads have that statement timeout."""
    bound = _STATEMENT_BOUND.get()
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if bound is not None:
                cur.execute("SET LOCAL statement_timeout = %s", (bound,))
            cur.execute(
                "SELECT COALESCE(exit_fill_at, exit_date) AS t, "
                "EXTRACT(EPOCH FROM (NOW() - COALESCE(exit_fill_at, exit_date))) / 3600.0, "
                "outcome_pct, alpha_pct, conviction "
                "FROM trade_outcomes WHERE ticker=%s AND trading_env=%s "
                "AND exit_source='broker_exit' "
                "AND COALESCE(exit_fill_at, exit_date) > NOW() - (%s || ' days')::interval "
                "ORDER BY t DESC LIMIT 20",
                (ticker, TRADING_ENV, int(days)),
            )
            rows = cur.fetchall()
            if not rows:
                return None
            cur.execute(
                "SELECT COUNT(*) FROM pending_approvals "
                "WHERE ticker=%s AND trading_env=%s AND action IN ('OPEN','ADD') "
                "AND status IN ('APPROVED','FAILED') AND decided_at > %s",
                (ticker, TRADING_ENV, rows[0][0]),
            )
            since = cur.fetchone()
        lots = [r for r in rows if r[0] == rows[0][0]]

        def _pct(v):
            return round(float(v) * 100, 2) if v is not None else None
        return {"exit_at": rows[0][0].isoformat() if hasattr(rows[0][0], "isoformat") else str(rows[0][0]),
                "hours_since": round(float(rows[0][1]), 2),
                "lots": len(lots),
                "lot_outcome_pct": [_pct(r[2]) for r in lots],
                "lot_alpha_pct": [_pct(r[3]) for r in lots],
                "lot_convictions": [int(r[4]) if r[4] is not None else None for r in lots],
                "entries_since_exit": int(since[0]) if since and since[0] is not None else None}
    except Exception as e:
        if bound is not None:
            # A bounded read is a record-only caller's: a WARNING with the
            # marker, so error scans don't read it as a route failure.
            logging.warning(f"get_last_broker_exit failed (gate_route shadow, bounded): {e}")
        else:
            logging.error(f"get_last_broker_exit failed: {e}")
        if strict:
            raise
        return None
    finally:
        if bound is not None:
            try:
                conn.rollback()   # ends the transaction, and the SET LOCAL with it
            except Exception:
                pass
        _put_conn(conn)

# Account-level figures left out of a spilled approval (the spill keeps no
# account values, as with log_signal's prompt). Trade-level sizing stays.
# "flags" (exact key) too: its sizing notes quote the cash on hand.
_APPROVAL_SPILL_DROP = ("cash", "equity", "portfolio", "buying_power", "account", "net_liq")


def _approval_spill_record(ticker, action, conviction, bucket, size_pct, stop_price,
                           entry_strategy, reasoning, analyst_json, risk_json,
                           expires_at, signal_id, is_test) -> dict:
    """The spill record for a failed approval write: log_pending_approval's
    argument names (as scripts/replay_spill.py reports them) plus signal_id
    and is_test, with account-level keys dropped from risk_json."""
    risk = ({k: v for k, v in risk_json.items()
             if str(k).lower() != "flags"
             and not any(w in str(k).lower() for w in _APPROVAL_SPILL_DROP)}
            if isinstance(risk_json, dict) else risk_json)
    return {"ticker": ticker, "trading_env": TRADING_ENV, "action": action, "conviction": conviction,
            "bucket": bucket, "size_pct": size_pct, "stop_price": stop_price,
            "entry_strategy": entry_strategy, "reasoning": reasoning,
            "analyst_json": analyst_json, "risk_json": risk, "expires_at": expires_at,
            "signal_id": signal_id, "is_test": bool(is_test)}


def log_pending_approval(
    ticker: str,
    action: str,
    conviction: int,
    bucket: str,
    size_pct: float,
    stop_price: float,
    entry_strategy: str,
    reasoning: str,
    analyst_json: dict,
    risk_json: dict,
    signal_id: int | None = None,
    is_test: bool = False,
) -> int:
    """Insert a pending approval and return its row id, or -1 if the write
    failed. A connection or insert failure is spilled, never raised: the
    caller treats -1 as "not logged" and stops there.

    signal_id: the verdict's signals.id; defaults to
    analyst_json["provenance"]["signal_id"] (set by agents.analyst).
    is_test: True for scripts/fire_test.py approvals."""
    from config import APPROVAL_EXPIRY_HOURS
    expires_at = datetime.now(timezone.utc) + timedelta(hours=APPROVAL_EXPIRY_HOURS)
    if signal_id is None:
        prov = analyst_json.get("provenance") if isinstance(analyst_json, dict) else None
        sid = prov.get("signal_id") if isinstance(prov, dict) else None
        signal_id = sid if isinstance(sid, int) and not isinstance(sid, bool) else None
    rec = _approval_spill_record(ticker, action, conviction, bucket, size_pct, stop_price,
                                 entry_strategy, reasoning, analyst_json, risk_json,
                                 expires_at, signal_id, is_test)
    conn = _writer_conn("log_pending_approval", rec)
    if conn is None:
        return -1
    base_cols = ("ticker, trading_env, action, conviction, thesis_bucket, position_size_pct, "
                 "stop_loss_price, entry_strategy, reasoning, analyst_json, risk_json, expires_at")
    base_vals = (ticker, TRADING_ENV, action, conviction, bucket, size_pct, stop_price,
                 entry_strategy, reasoning,
                 # NaN/inf from model output or sizing would fail the jsonb write.
                 psycopg2.extras.Json(_finite_json(analyst_json)),
                 psycopg2.extras.Json(_finite_json(risk_json)),
                 expires_at)
    try:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"INSERT INTO pending_approvals ({base_cols}, signal_id, is_test) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (*base_vals, signal_id, bool(is_test)),
                )
                row_id: int = cur.fetchone()[0]
        except psycopg2.errors.UndefinedColumn:
            # Migration 77 not applied yet (it runs in init_db at stack start).
            conn.rollback()
            logging.warning(f"log_pending_approval: {ticker} stored without signal_id/is_test "
                            f"(migration 77 pending)")
            with conn.cursor() as cur:
                cur.execute(
                    f"INSERT INTO pending_approvals ({base_cols}) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    base_vals,
                )
                row_id = cur.fetchone()[0]
        conn.commit()
        return row_id
    except Exception as e:
        _rollback_quietly(conn)
        _record_write_failure("log_pending_approval", e, rec)
        return -1
    finally:
        _put_conn(conn)


def claim_approval_for_execution(approval_id: int) -> bool:
    """
    Atomically transition status PENDING → PROCESSING.
    Returns True only if THIS call won the race (exactly one row updated).
    Any concurrent duplicate callback will get False and skip execution.
    """
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE pending_approvals SET status='PROCESSING', decided_at=NOW() "
                "WHERE id=%s AND status='PENDING' RETURNING id",
                (approval_id,),
            )
            claimed = cur.fetchone() is not None
        conn.commit()
        return claimed
    except Exception as e:
        conn.rollback()
        logging.error(f"claim_approval_for_execution failed: {e}")
        return False
    finally:
        _put_conn(conn)


def update_approval_status(
    approval_id: int,
    status: str,
    telegram_message_id: int | None = None,
    reason: str | None = None,
) -> None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            # COALESCE: a status change without a message id keeps the stored
            # one (it used to null it on every update; 2026-10-28).
            if reason is None:
                # Leaves status_reason alone, so a process started before
                # migration 57 ran can still update statuses.
                cur.execute(
                    "UPDATE pending_approvals SET status=%s, decided_at=NOW(), telegram_message_id=COALESCE(%s, telegram_message_id) "
                    "WHERE id=%s",
                    (status, telegram_message_id, approval_id),
                )
            else:
                cur.execute(
                    "UPDATE pending_approvals SET status=%s, decided_at=NOW(), telegram_message_id=COALESCE(%s, telegram_message_id), "
                    "status_reason=%s WHERE id=%s",
                    (status, telegram_message_id, reason, approval_id),
                )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"update_approval_status failed: {e}")
    finally:
        _put_conn(conn)


def set_approval_telegram_id(approval_id: int, telegram_message_id: int) -> None:
    """Store the Telegram message ID without changing status."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE pending_approvals SET telegram_message_id=%s WHERE id=%s",
                (telegram_message_id, approval_id),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"set_approval_telegram_id failed: {e}")
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Activity feed
# ---------------------------------------------------------------------------

def log_activity(
    stage:     str,
    ticker:    str,
    message:   str,
    sentiment: str = "neutral",
    extra:     dict | None = None,
) -> bool:
    """Insert one row into the live activity feed. True if it was written.
    A connection or insert failure is spilled, never raised."""
    import json as _json
    rec = {"stage": stage, "ticker": ticker, "message": message, "sentiment": sentiment,
           "extra": extra}
    conn = _writer_conn("log_activity", rec)
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO activity_feed (stage, ticker, message, sentiment, extra_json)
                   VALUES (%s, %s, %s, %s, %s)""",
                (stage, ticker or "", message, sentiment,
                 _json.dumps(_finite_json(extra)) if extra else None),
            )
        conn.commit()
        return True
    except Exception as e:
        _rollback_quietly(conn)
        _record_write_failure("log_activity", e, rec)
        return False
    finally:
        _put_conn(conn)


def log_halt_event(event: str, source: str, reason: str = "", **fields) -> None:
    """A dated activity_feed row (stage "halt") each time trading is halted,
    resumed or rebased, so halt periods can be reconstructed: system_state
    only keeps the current flag (professor C33). fields carry ratios only
    (drawdown_pct, hwm_change_ratio), never account values."""
    try:
        log_activity("halt", "", f"{event} ({source}){': ' + reason if reason else ''}",
                     "alert" if event.endswith("halt") else "neutral",
                     {"event": event, "source": source, "env": TRADING_ENV, "reason": reason,
                      "at": datetime.now(timezone.utc).isoformat(), **fields})
    except Exception as e:
        logging.warning(f"log_halt_event({event}) failed: {e}")


def log_boot_activity(message: str, extra: dict) -> bool:
    """An activity_feed row (stage "boot") when a process starts: its commit,
    dirty flag, service, pid and start time, so loads that write no signals
    still show in the record (professor M181). Opens and closes its own
    connection instead of using the pool: it runs in a Celery parent before
    the worker pool forks, and a pool created there would be shared by the
    children. A failed write is spilled. Never raises; returns whether the
    row was written."""
    conn = None
    try:
        conn = psycopg2.connect(
            host=os.getenv("SUPABASE_HOST"), port=int(os.getenv("SUPABASE_PORT", "5432")),
            dbname=os.getenv("SUPABASE_DB", "postgres"), user=os.getenv("SUPABASE_USER", "postgres"),
            password=os.getenv("SUPABASE_PASSWORD"), sslmode="require", connect_timeout=5,
            # Bounded so a slow or dead server can't hold up a worker's start.
            keepalives=1, tcp_user_timeout=10000)
        with conn.cursor() as cur:
            # SET LOCAL rather than a startup "options" parameter, which a
            # connection pooler can refuse.
            cur.execute("SET LOCAL statement_timeout = 5000")
            cur.execute(
                "INSERT INTO activity_feed (stage, ticker, message, sentiment, extra_json) "
                "VALUES (%s, %s, %s, %s, %s)",
                ("boot", "", message, "neutral", json.dumps(_finite_json({**extra, "env": TRADING_ENV}), default=str)))
        conn.commit()
        return True
    except Exception as e:
        logging.warning(f"log_boot_activity failed: {e}")
        # Spilled like log_activity_direct, so scripts/replay_spill.py can
        # write a boot row the DB missed (professor m614).
        _spill("log_activity", {"stage": "boot", "ticker": "", "message": message,
                                "sentiment": "neutral", "extra": {**extra, "env": TRADING_ENV}},
               str(e))
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# One writer thread per process for log-only rows written from paths that
# must not wait on the DB (lost tasks, unlocked stop changes): a burst then
# opens one session at a time instead of one per row (professor 66m, the
# EMAXCONNSESSION class). Same pattern as ibkr's commission writer.
_ACTIVITY_QUEUE = None
_ACTIVITY_WRITER = None      # (pid, thread)
_ACTIVITY_START_LOCK = None  # set on first use (a lock made at import isn't fork-safe)
# Bounded, so a long DB outage can't grow memory without limit; a row that
# doesn't fit is spilled like a failed write (professor m620).
_ACTIVITY_QUEUE_MAX = 1000
_ACTIVITY_DRAIN_S = 5.0      # at exit: how long to let the writer catch up


def _activity_writer(q) -> None:
    while True:
        args = q.get()
        try:
            log_activity_direct(*args)
        except Exception as e:
            logging.debug(f"queued activity row failed ({args[0]}): {e}")
        finally:
            q.task_done()


def _activity_spill(args, error: str) -> None:
    stage, ticker, message, sentiment, extra = args
    _spill("log_activity", {"stage": stage, "ticker": ticker, "message": message,
                            "sentiment": sentiment, "extra": extra}, error)


def _drain_activity_queue(q, pid: int) -> None:
    """atexit: give the writer up to _ACTIVITY_DRAIN_S to write what is
    queued, then spill what is left, so queued rows aren't lost at a normal
    exit (professor m620). A hard kill or os._exit skips this. Never
    raises."""
    import queue
    import time
    try:
        if pid != os.getpid():
            return
        end = time.monotonic() + _ACTIVITY_DRAIN_S
        while q.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.05)
        while True:
            try:
                args = q.get_nowait()
            except queue.Empty:
                break
            _activity_spill(args, "activity queue not drained at exit")
            q.task_done()
    except Exception as e:
        logging.debug(f"activity queue drain failed: {e}")


def drain_activity_queue_now() -> None:
    """The atexit drain, run on demand: Celery's prefork children leave
    through os._exit, which skips atexit, so tasks.py calls this from
    worker_process_shutdown (audit 2026-11-08 15:08 #6). Only this
    process's own queue. Never raises."""
    try:
        w = _ACTIVITY_WRITER
        if _ACTIVITY_QUEUE is not None and w is not None and w[0] == os.getpid():
            _drain_activity_queue(_ACTIVITY_QUEUE, os.getpid())
    except Exception as e:
        logging.debug(f"activity queue drain failed: {e}")


def log_activity_queued(stage: str, ticker: str, message: str, sentiment: str = "neutral",
                        extra: dict | None = None) -> None:
    """Queues one log_activity_direct row for this process's writer thread,
    starting it when there is none, when it died, or in a forked child.
    extra gains queued_at (UTC, at enqueue): the row's own timestamp is the
    write time, which a slow DB can push minutes later (professor 66n).
    Returns at once; never raises."""
    global _ACTIVITY_QUEUE, _ACTIVITY_WRITER, _ACTIVITY_START_LOCK
    try:
        import queue
        import threading
        from datetime import datetime, timezone as _utc
        extra = {**(extra or {}), "queued_at": datetime.now(_utc.utc).isoformat()}
        if _ACTIVITY_START_LOCK is None or _ACTIVITY_START_LOCK[0] != os.getpid():
            _ACTIVITY_START_LOCK = (os.getpid(), threading.Lock())
        with _ACTIVITY_START_LOCK[1]:
            w = _ACTIVITY_WRITER
            if _ACTIVITY_QUEUE is None or w is None or w[0] != os.getpid() or not w[1].is_alive():
                import atexit
                _ACTIVITY_QUEUE = queue.Queue(maxsize=_ACTIVITY_QUEUE_MAX)
                t = threading.Thread(target=_activity_writer, args=(_ACTIVITY_QUEUE,),
                                     name="activity-writer", daemon=True)
                t.start()
                _ACTIVITY_WRITER = (os.getpid(), t)
                atexit.register(_drain_activity_queue, _ACTIVITY_QUEUE, os.getpid())
            q = _ACTIVITY_QUEUE
        args = (stage, ticker, message, sentiment, extra)
        try:
            q.put_nowait(args)
        except queue.Full:
            _activity_spill(args, "activity queue full")
    except Exception as e:
        logging.debug(f"log_activity_queued failed ({stage}): {e}")


def log_activity_direct(stage: str, ticker: str, message: str, sentiment: str = "neutral",
                        extra: dict | None = None) -> bool:
    """log_activity on its own short-lived connection, never the shared pool,
    for log-only rows written from side threads (a full pool must not be made
    fuller by them). Bounded like log_boot_activity. A failure is spilled as
    a log_activity row and logged as a warning, with no Telegram alert.
    Never raises; returns whether the row was written."""
    rec = {"stage": stage, "ticker": ticker, "message": message, "sentiment": sentiment,
           "extra": extra}
    conn = None
    try:
        conn = psycopg2.connect(
            host=os.getenv("SUPABASE_HOST"), port=int(os.getenv("SUPABASE_PORT", "5432")),
            dbname=os.getenv("SUPABASE_DB", "postgres"), user=os.getenv("SUPABASE_USER", "postgres"),
            password=os.getenv("SUPABASE_PASSWORD"), sslmode="require", connect_timeout=5,
            keepalives=1, tcp_user_timeout=10000)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 5000")
            cur.execute(
                "INSERT INTO activity_feed (stage, ticker, message, sentiment, extra_json) "
                "VALUES (%s, %s, %s, %s, %s)",
                (stage, ticker or "", message, sentiment,
                 json.dumps(_finite_json(extra), default=str) if extra else None))
        conn.commit()
        return True
    except Exception as e:
        logging.warning(f"log_activity_direct({stage}) failed: {e}")
        _spill("log_activity", rec, str(e))
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def get_canary_counts(since) -> dict | None:
    """For the post-boot canary: since `since`, this env's screens
    (SCREENED_IN/OUT), analyst verdict rows (signals not in
    _NON_ANALYST_SIGNALS, not SCREENED_IN, not degraded, not a route_exit
    routing copy; ANALYST_FAILED is counted apart) and the boot
    rows' code_sha values. None on a failed read."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 15000")
            cur.execute(
                "SELECT COUNT(*) FILTER (WHERE signal IN ('SCREENED_IN', 'SCREENED_OUT')), "
                "COUNT(*) FILTER (WHERE signal NOT IN %s AND signal <> 'SCREENED_IN' "
                "AND COALESCE(reasoning, '') NOT LIKE %s "
                "AND NOT (COALESCE(decision, '{}'::jsonb) ? %s)), "
                "COUNT(*) FILTER (WHERE signal = 'ANALYST_FAILED') "
                "FROM signals WHERE trading_env=%s AND timestamp >= %s",
                (_NON_ANALYST_SIGNALS, DEGRADED_SIGNAL_PREFIX + '%', _VERDICT_COPY_KEY, TRADING_ENV, since))
            screens, verdicts, failed = cur.fetchone()
            cur.execute(
                "SELECT extra_json->>'service', extra_json->>'code_sha' FROM activity_feed "
                "WHERE stage='boot' AND ts >= %s AND (extra_json->>'env' = %s OR extra_json->>'env' IS NULL)",
                (since, TRADING_ENV))
            boots = [{"service": s, "code_sha": c} for s, c in cur.fetchall()]
        return {"screens": int(screens or 0), "verdicts": int(verdicts or 0),
                "analyst_failed": int(failed or 0), "boots": boots}
    except Exception as e:
        logging.error(f"get_canary_counts failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_ledger_trades() -> list[dict] | None:
    """Every trades row of this env, oldest first: {symbol, side, quantity,
    timestamp}. For the ledger reconcile. None on a failed read."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 15000")
            cur.execute("SELECT symbol, side, quantity, timestamp FROM trades WHERE trading_env=%s "
                        "ORDER BY timestamp, id", (TRADING_ENV,))
            return [{"symbol": s, "side": (side or "").upper(), "quantity": float(q or 0), "timestamp": ts}
                    for s, side, q, ts in cur.fetchall()]
    except Exception as e:
        logging.error(f"get_ledger_trades failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_seen_item_counts(start, end) -> list[dict] | None:
    """New ingested items per source per ET day in [start, end), from
    seen_items.first_seen: [{source, day (date), n}]. seen_items has no
    trading_env (shared across envs) and is pruned at 90 days. None on a
    failed read."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 15000")
            cur.execute(
                "SELECT source, (first_seen AT TIME ZONE 'America/New_York')::date, COUNT(*) "
                "FROM seen_items WHERE first_seen >= %s AND first_seen < %s GROUP BY 1, 2",
                (start, end))
            return [{"source": s, "day": d, "n": int(n)} for s, d, n in cur.fetchall()]
    except Exception as e:
        logging.error(f"get_seen_item_counts failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_news_feed_counts(start, end) -> list[dict] | None:
    """New news items per feed per ET day in [start, end), from
    seen_items (source news): [{source: "google_news" | "yfinance", day, n}].
    The feed comes from the seen id the news poller wrote: a Google News RSS
    item is seen by its news.google.com link; a yfinance item by its uuid or,
    without one, its title (ingestion/news.py), so anything else is yfinance.
    A Google item with no link is seen by its title and so counts as
    yfinance here; left as is (the RSS feed gives every item a link).
    None on a failed read."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 15000")
            cur.execute(
                "SELECT CASE WHEN external_id LIKE 'https://news.google.com/%%' THEN 'google_news' "
                "ELSE 'yfinance' END, (first_seen AT TIME ZONE 'America/New_York')::date, COUNT(*) "
                "FROM seen_items WHERE source = 'news' AND first_seen >= %s AND first_seen < %s "
                "GROUP BY 1, 2",
                (start, end))
            return [{"source": s, "day": d, "n": int(n)} for s, d, n in cur.fetchall()]
    except Exception as e:
        logging.error(f"get_news_feed_counts failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_screen_funnel(start, end) -> list[dict] | None:
    """SCREENED_IN and SCREENED_OUT signal counts in [start, end), grouped
    by signal and the screen's provenance source, tier, held, model,
    prompt_template_sha and override (None where a row predates the key).
    None on a failed read."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 15000")
            cur.execute(
                "SELECT signal, provenance->>'source', provenance->>'tier', provenance->>'held', "
                "provenance->>'model', provenance->>'prompt_template_sha', provenance->>'override', "
                "COUNT(*) FROM signals "
                "WHERE signal IN ('SCREENED_IN', 'SCREENED_OUT') AND trading_env=%s "
                "AND timestamp >= %s AND timestamp < %s GROUP BY 1, 2, 3, 4, 5, 6, 7",
                (TRADING_ENV, start, end),
            )
            return [{"signal": sig, "source": src, "tier": tier,
                     "held": None if held is None else held == "true",
                     "model": model, "prompt_template_sha": sha, "override": override, "n": int(n)}
                    for sig, src, tier, held, model, sha, override, n in cur.fetchall()]
    except Exception as e:
        logging.error(f"get_screen_funnel failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_activity_shadow_keys(stage: str) -> set[str] | None:
    """Every extra_json shadow_key already written for an activity_feed
    stage: the durable dedup record for log-only shadows whose Redis
    markers a flush would lose (professor m267). None on a failed read."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 5000")
            cur.execute(
                "SELECT extra_json->>'shadow_key' FROM activity_feed "
                "WHERE stage=%s AND extra_json ? 'shadow_key'",
                (stage,),
            )
            return {r[0] for r in cur.fetchall() if r[0]}
    except Exception as e:
        logging.error(f"get_activity_shadow_keys failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_verdict_prompts(after_id: int, since, limit: int = 100) -> list[tuple] | None:
    """[(id, timestamp, prompt)] of this env's signals rows with a stored
    prompt, id above after_id and timestamp from `since`, by id. None on a
    failed read."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 15000")
            cur.execute("SELECT id, timestamp, prompt FROM signals WHERE trading_env=%s AND id > %s "
                        "AND timestamp >= %s AND prompt IS NOT NULL ORDER BY id LIMIT %s",
                        (TRADING_ENV, after_id, since, limit))
            return cur.fetchall()
    except Exception as e:
        logging.error(f"get_verdict_prompts failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_activity_rows(stage: str, kind: str, days: int = 45) -> list[dict] | None:
    """extra_json of one stage's activity_feed rows of one extra kind from
    the last `days` days, oldest first, with the row's ts. None on a failed
    read."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 5000")
            cur.execute(
                "SELECT ts, extra_json FROM activity_feed WHERE stage=%s "
                "AND extra_json->>'kind' = %s AND ts >= NOW() - make_interval(days => %s) "
                "ORDER BY ts ASC",
                (stage, kind, int(days)),
            )
            out = []
            for ts, extra in cur.fetchall():
                if isinstance(extra, str):
                    extra = json.loads(extra)
                if isinstance(extra, dict):
                    out.append({**extra, "_ts": ts})
            return out
    except Exception as e:
        logging.error(f"get_activity_rows failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_activity_feed(limit: int = 120) -> list[dict]:
    """Return the most recent activity feed rows, newest first."""
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, ts, stage, ticker, message, sentiment, extra_json "
                "FROM activity_feed ORDER BY ts DESC LIMIT %s",
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logging.error(f"get_activity_feed failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_pending_approvals(status: str | None = "PENDING") -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if status is None:
                cur.execute(
                    "SELECT id, ticker, action, conviction, thesis_bucket, position_size_pct, "
                    "stop_loss_price, entry_strategy, reasoning, analyst_json, risk_json, "
                    "status, timestamp, decided_at, expires_at "
                    "FROM pending_approvals WHERE trading_env=%s ORDER BY timestamp DESC",
                    (TRADING_ENV,),
                )
            else:
                cur.execute(
                    "SELECT id, ticker, action, conviction, thesis_bucket, position_size_pct, "
                    "stop_loss_price, entry_strategy, reasoning, analyst_json, risk_json, "
                    "status, timestamp, decided_at, expires_at "
                    "FROM pending_approvals WHERE status=%s AND trading_env=%s ORDER BY timestamp DESC",
                    (status, TRADING_ENV),
                )
            rows = cur.fetchall()
        return [
            {
                "id": r[0], "ticker": r[1], "action": r[2], "conviction": r[3],
                "thesis_bucket": r[4], "position_size_pct": float(r[5] or 0),
                "stop_loss_price": float(r[6] or 0) if r[6] else None,
                "entry_strategy": r[7], "reasoning": r[8],
                "analyst_json": r[9], "risk_json": r[10],
                "status": r[11], "timestamp": r[12], "decided_at": r[13],
                "expires_at": r[14],
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_pending_approvals failed: {e}")
        return []
    finally:
        _put_conn(conn)


def has_newer_buy_approval(ticker: str, approval_id: int) -> bool:
    """True if a later OPEN/ADD approval exists for ticker (pending, in flight,
    executed or itself deferred). retry_deferred_entry drops the older one so
    two deferred buys can't both fire at the open."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM pending_approvals "
                "WHERE ticker=%s AND trading_env=%s AND id>%s AND action IN ('OPEN','ADD') "
                "AND status IN ('PENDING','PROCESSING','APPROVED','FAILED') LIMIT 1",
                (ticker, TRADING_ENV, approval_id),
            )
            return cur.fetchone() is not None
    except Exception as e:
        logging.error(f"has_newer_buy_approval failed: {e}")
        return False
    finally:
        _put_conn(conn)


HELD_SELL_REASON_PREFIX = "skipped: resting stops unreadable"
# A TRIM/EXIT whose position read failed at execution (audit 2026-12-05
# 23:23 #2) is retried the same way, once.
HELD_SELL_POSITION_PREFIX = "skipped: position unreadable"
# ... or because the broker was not connected at the pre-flight (audit
# 2026-12-06 03:23 #3).
HELD_SELL_BROKER_PREFIX = "skipped: IBKR unreachable"


def claim_deferred_entry_for_retry(approval_id: int) -> bool:
    """FAILED -> PROCESSING for a deferred-entry retry, so a duplicate
    delivery of the same retry task can't execute it twice (review of
    fd36f3a, M139 class). Swept rows never match. decided_at is reset so the
    PROCESSING sweep measures from this claim. False on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE pending_approvals SET status='PROCESSING', decided_at=NOW() "
                "WHERE id=%s AND status='FAILED' "
                "AND COALESCE(status_reason, '') NOT LIKE %s RETURNING id",
                (approval_id, f"%{SWEPT_REASON_MARK}%"),
            )
            won = cur.fetchone() is not None
        conn.commit()
        return won
    except Exception as e:
        conn.rollback()
        logging.error(f"claim_deferred_entry_for_retry failed: {e}")
        return False
    finally:
        _put_conn(conn)


DEFERRED_REASON_PREFIX = "deferred:"


def get_deferred_entries(lookback_days: int = 5) -> list[dict]:
    """FAILED approvals in this TRADING_ENV whose status_reason starts with
    "deferred:" (a retry_deferred_entry was scheduled for them), last updated
    within `lookback_days`; swept rows excluded. Read only: the stuck-retry
    check alerts on these and never changes them. [] on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, ticker, action, status_reason, COALESCE(decided_at, timestamp) "
                "FROM pending_approvals "
                "WHERE status='FAILED' AND trading_env=%s AND status_reason LIKE %s "
                "AND status_reason NOT LIKE %s "
                "AND COALESCE(decided_at, timestamp) > NOW() - make_interval(days => %s) "
                "ORDER BY id",
                (TRADING_ENV, f"{DEFERRED_REASON_PREFIX}%", f"%{SWEPT_REASON_MARK}%", lookback_days),
            )
            rows = cur.fetchall()
        conn.commit()
        return [{"id": r[0], "ticker": r[1], "action": r[2], "status_reason": r[3], "updated_at": r[4]}
                for r in rows]
    except Exception as e:
        conn.rollback()
        logging.error(f"get_deferred_entries failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_inflight_buy_approvals(exclude_ticker: str = "") -> list[dict] | None:
    """OPEN/ADD approvals not yet filled in this TRADING_ENV: PENDING or
    PROCESSING from the last day, and deferred entries (FAILED with a
    "deferred:" reason, not swept) from the last 5 days, other than
    exclude_ticker. Each {id, ticker, action, status, pct}: pct is the larger
    of the sized target and order weight (fractions). Read only, for the
    log-only in-flight concentration shadow. None on a query error; a pool
    error raises (the caller marks the shadow errored)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, ticker, action, status, risk_json->>'position_size_pct', "
                "risk_json->>'order_pct' FROM pending_approvals "
                "WHERE trading_env=%s AND action IN ('OPEN','ADD') AND ticker <> %s AND ("
                " (status IN ('PENDING','PROCESSING') AND timestamp > NOW() - INTERVAL '1 day')"
                " OR (status='FAILED' AND status_reason LIKE %s AND status_reason NOT LIKE %s"
                "     AND COALESCE(decided_at, timestamp) > NOW() - INTERVAL '5 days')) "
                "ORDER BY id",
                (TRADING_ENV, exclude_ticker, f"{DEFERRED_REASON_PREFIX}%", f"%{SWEPT_REASON_MARK}%"),
            )
            rows = cur.fetchall()
        conn.commit()

        def f(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0
        return [{"id": r[0], "ticker": r[1], "action": r[2], "status": r[3],
                 "pct": max(f(r[4]), f(r[5]))} for r in rows]
    except Exception as e:
        conn.rollback()
        logging.error(f"get_inflight_buy_approvals failed: {e}")
        return None
    finally:
        _put_conn(conn)


def expire_failed_entry(approval_id: int, reason: str) -> bool:
    """FAILED -> EXPIRED only if still FAILED and not swept; True for the one
    call that made the change. Duplicate deliveries of a stale deferred-entry
    retry each used to expire it unconditionally and queue a re-analysis
    (11-02: 2 of 12 copies for one approval). False on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE pending_approvals SET status='EXPIRED', decided_at=NOW(), status_reason=%s "
                "WHERE id=%s AND status='FAILED' "
                "AND COALESCE(status_reason, '') NOT LIKE %s RETURNING id",
                (reason, approval_id, f"%{SWEPT_REASON_MARK}%"),
            )
            won = cur.fetchone() is not None
        conn.commit()
        return won
    except Exception as e:
        conn.rollback()
        logging.error(f"expire_failed_entry failed: {e}")
        return False
    finally:
        _put_conn(conn)


def claim_failed_sell_for_retry(approval_id: int) -> str | None:
    """FAILED -> PROCESSING for a TRIM/EXIT held because resting stops were
    unreadable, or because its position read failed, once only: a reason already marked "retried at" never matches
    (m127). Returns the held reason for the call that won, else None."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE pending_approvals SET status='PROCESSING', decided_at=NOW() "
                "WHERE id=%s AND status='FAILED' AND action IN ('TRIM','EXIT') "
                "AND (status_reason LIKE %s OR status_reason LIKE %s OR status_reason LIKE %s) "
                "AND status_reason NOT LIKE %s "
                "AND status_reason NOT LIKE %s RETURNING status_reason",
                (approval_id, HELD_SELL_REASON_PREFIX + "%", HELD_SELL_POSITION_PREFIX + "%",
                 HELD_SELL_BROKER_PREFIX + "%", "%retried at%", f"%{SWEPT_REASON_MARK}%"),
            )
            row = cur.fetchone()
        conn.commit()
        return row[0] if row else None
    except Exception as e:
        conn.rollback()
        logging.error(f"claim_failed_sell_for_retry failed: {e}")
        return None
    finally:
        _put_conn(conn)


def has_newer_ticker_activity(ticker: str, approval_id: int, since) -> bool | None:
    """True if a later approval (any action) or a later analyst verdict
    exists for ticker, so a held sell must not fire on an old decision
    (m127). None on error: the caller doesn't retry."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pending_approvals WHERE ticker=%s AND trading_env=%s AND id>%s LIMIT 1",
                        (ticker, TRADING_ENV, approval_id))
            if cur.fetchone() is not None:
                return True
            cur.execute("SELECT 1 FROM signals WHERE symbol=%s AND signal NOT IN %s AND trading_env=%s "
                        "AND timestamp > %s LIMIT 1",
                        (ticker, _NON_ANALYST_SIGNALS, TRADING_ENV, since))
            return cur.fetchone() is not None
    except Exception as e:
        logging.error(f"has_newer_ticker_activity({ticker}) failed: {e}")
        return None
    finally:
        _put_conn(conn)


def get_approval_by_id(approval_id: int) -> dict | None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, ticker, action, conviction, thesis_bucket, position_size_pct, "
                "stop_loss_price, entry_strategy, reasoning, analyst_json, risk_json, status, expires_at, "
                "timestamp, status_reason FROM pending_approvals WHERE id=%s",
                (approval_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "id": row[0], "ticker": row[1], "action": row[2], "conviction": row[3],
            "thesis_bucket": row[4], "position_size_pct": float(row[5] or 0),
            "stop_loss_price": float(row[6] or 0) if row[6] else None,
            "entry_strategy": row[7], "reasoning": row[8],
            "analyst_json": row[9], "risk_json": row[10],
            "status": row[11], "expires_at": row[12],
            # Before 2026-10-28 this was missing, so retry_deferred_entry's
            # 16 h age check always saw None and never fired.
            "timestamp": row[13],
            "status_reason": row[14],
        }
    except Exception as e:
        logging.error(f"get_approval_by_id failed: {e}")
        return None
    finally:
        _put_conn(conn)


def expire_stale_approvals() -> int:
    """Mark PENDING approvals past their expires_at as EXPIRED. Returns count updated."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE pending_approvals SET status='EXPIRED', decided_at=NOW(), "
                "status_reason='past expires_at' "
                "WHERE status='PENDING' AND expires_at IS NOT NULL AND expires_at < NOW()"
            )
            count = cur.rowcount
        conn.commit()
        return count
    except Exception as e:
        conn.rollback()
        logging.error(f"expire_stale_approvals failed: {e}")
        return 0
    finally:
        _put_conn(conn)


STUCK_PROCESSING_MINUTES = 60   # an execution holds its ticker lock for at most 15 min


# A swept row may have sent its order before it stuck: no retry path may act
# on it (professor M139). Reconcile still flips it to APPROVED on a fill.
SWEPT_REASON_MARK = "swept:"


def sweep_stuck_processing(minutes: int = STUCK_PROCESSING_MINUTES) -> list[tuple]:
    """PROCESSING approvals claimed more than `minutes` ago -> FAILED, with
    a note. A process killed (or a status write lost) between the claim and
    the final status left them PROCESSING, and has_active_approval then
    blocked new decisions on the ticker for good (professor M135).
    Returns (id, ticker, action) for each row swept."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE pending_approvals SET status='FAILED', "
                "status_reason=COALESCE(status_reason || ' | ', '') || %s "
                "WHERE status='PROCESSING' AND trading_env=%s "
                "AND decided_at < NOW() - make_interval(mins => %s) RETURNING id, ticker, action",
                (f"{SWEPT_REASON_MARK} stuck in PROCESSING over {minutes} min; check the broker for a fill",
                 TRADING_ENV, minutes),
            )
            rows = cur.fetchall()
        conn.commit()
        return rows
    except Exception as e:
        conn.rollback()
        logging.error(f"sweep_stuck_processing failed: {e}")
        return []
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Position stops
# ---------------------------------------------------------------------------

def upsert_position_stop(
    ticker: str,
    entry_price: float,
    stop_price: float,
    stop_method: str,
    bucket: str,
    conviction: int,
    trail_distance_pct: float | None = None,
    entry_price_source: str | None = None,
    connect_retry: bool = True,
) -> bool:
    """True once the row is committed, False when the write failed (logged).
    Getting a connection can still raise (pool exhausted, DB down), after
    a fast transient connect error is retried (_stop_writer_conn);
    connect_retry=False: one attempt, for a write before a stop placement.
    entry_price_source: how entry_price was set (migration 85), written in
    the same statement so the two commit together (professor 59d); None
    (a caller that doesn't say) clears it. Before migration 85 is applied
    the row is written without it."""
    src_col, src_val, src_set = ", entry_price_source", ",%s", \
        "\n                    entry_price_source = EXCLUDED.entry_price_source,"
    sql = """
                INSERT INTO position_stops
                    (ticker, trading_env, entry_price, stop_price, stop_method, thesis_bucket,
                     conviction, trail_distance_pct, updated_at{col})
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NOW(){val})
                ON CONFLICT (ticker, trading_env) DO UPDATE SET
                    entry_price       = EXCLUDED.entry_price,{set}
                    stop_price        = EXCLUDED.stop_price,
                    stop_method       = EXCLUDED.stop_method,
                    thesis_bucket     = EXCLUDED.thesis_bucket,
                    conviction        = EXCLUDED.conviction,
                    trail_distance_pct= EXCLUDED.trail_distance_pct,
                    trailing_active   = FALSE,
                    trailing_high     = NULL,
                    -- Every caller writes this for a BUY (new, ADD, late fill,
                    -- re-entry, adopted): the fixed stop replaces any trail, so
                    -- its params go too, and the larger position gets its
                    -- profit target back (audit 16:53, A1653-4).
                    trail_amount      = NULL,
                    trail_percent     = NULL,
                    profit_target_taken = FALSE,
                    updated_at        = NOW()
                """
    vals = (ticker, TRADING_ENV, entry_price, stop_price, stop_method, bucket, conviction, trail_distance_pct)
    conn = _stop_writer_conn("upsert_position_stop", connect_retry)
    try:
        with conn.cursor() as cur:
            cur.execute("SAVEPOINT stop_entry_source")
            try:
                cur.execute(sql.format(col=src_col, val=src_val, set=src_set), vals + (entry_price_source,))
            except psycopg2.errors.UndefinedColumn:
                # Migration 85 not applied yet (it runs in init_db at stack start).
                cur.execute("ROLLBACK TO SAVEPOINT stop_entry_source")
                logging.warning(f"{ticker}: stop record stored without entry_price_source "
                                f"(migration 85 pending)")
                cur.execute(sql.format(col="", val="", set=""), vals)
            cur.execute("RELEASE SAVEPOINT stop_entry_source")
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logging.error(f"upsert_position_stop failed: {e}")
        return False
    finally:
        _put_conn(conn)


def get_entry_price_sources() -> dict:
    """{ticker: entry_price_source} for this environment's stop records, for
    the daily snapshot (record only). Raises on a DB error or before
    migration 85; the caller treats that as unknown."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT ticker, entry_price_source FROM position_stops WHERE trading_env=%s",
                        (TRADING_ENV,))
            return {r[0]: r[1] for r in cur.fetchall()}
    except Exception:
        conn.rollback()
        raise
    finally:
        _put_conn(conn)


def update_trailing_stop(ticker: str, new_stop: float, trailing_high: float,
                         native_trail: bool = True, strict: bool = False) -> None:
    """native_trail=False for a fixed STP moved up by code (fallback, ladder
    ratchet): the flag then says the broker holds no TRAIL, so nothing treats
    the recorded stop as a live trail (professor run 7, M-1). strict: re-raise
    a failed write, for callers that report it."""
    conn = _connect_with_retry("update_trailing_stop", retry_timeouts=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE position_stops SET stop_price=%s, trailing_high=%s, "
                "trailing_active=%s, updated_at=NOW() WHERE ticker=%s AND trading_env=%s",
                (new_stop, trailing_high, native_trail, ticker, TRADING_ENV),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"update_trailing_stop failed: {e}")
        if strict:
            raise
    finally:
        _put_conn(conn)


def set_trail_params(ticker: str, trail_amount: float | None, trail_percent: float | None,
                     strict: bool = False) -> None:
    """strict: re-raise a failed write, for callers that report it
    (execution._record_placed_stop)."""
    conn = _connect_with_retry("set_trail_params", retry_timeouts=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE position_stops SET trail_amount=%s, trail_percent=%s, updated_at=NOW() "
                "WHERE ticker=%s AND trading_env=%s",
                (trail_amount, trail_percent, ticker, TRADING_ENV),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"set_trail_params failed: {e}")
        if strict:
            raise
    finally:
        _put_conn(conn)


def clear_trailing_active(ticker: str) -> None:
    """The position's broker stop is a fixed STP again (see
    tasks.manage_stop_place)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE position_stops SET trailing_active=FALSE, updated_at=NOW() "
                "WHERE ticker=%s AND trading_env=%s AND trailing_active",
                (ticker, TRADING_ENV),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"clear_trailing_active failed: {e}")
    finally:
        _put_conn(conn)


# Migrations 82 and 84: compile_plan's named levels, each level's source and
# the ladder's computed_at. Before they are applied, plans are written and
# read without them (the read fills None).
_PLAN_LEVEL_COLS = ("structural_stop", "t1", "t2", "add_trigger", "levels_source",
                    "level_sources", "ladder_computed_at")
_PLAN_COLS = ("id", "ticker", "status", "source", "created_at", "bucket", "conviction",
              "entry_price", "invalidation_price", "target_price", "catalyst_event",
              "catalyst_date", "horizon_end", "thesis", "primary_risk", "revision",
              "verdicts_seen", "last_seen_at", "last_relation") + _PLAN_LEVEL_COLS
_PLAN_PRICE_COLS = ("entry_price", "invalidation_price", "target_price",
                    "structural_stop", "t1", "t2", "add_trigger")


def _plan_level_column_missing(e: Exception) -> bool:
    """True when e is a missing migration-82/84 column (warned once per column)."""
    return any(_is_missing_column(e, c) for c in _PLAN_LEVEL_COLS)


def _select_plans(conn, where_sql: str, params: tuple) -> list[dict]:
    """trade_plans rows as dicts with every _PLAN_COLS key, prices as floats.
    With migration 82 or 84 pending, the level columns read as None."""
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(_PLAN_COLS)} FROM trade_plans {where_sql}", params)
            rows = [dict(zip(_PLAN_COLS, r)) for r in cur.fetchall()]
    except Exception as e:
        if not _plan_level_column_missing(e):
            raise
        conn.rollback()
        base = tuple(c for c in _PLAN_COLS if c not in _PLAN_LEVEL_COLS)
        with conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(base)} FROM trade_plans {where_sql}", params)
            rows = [{**dict.fromkeys(_PLAN_LEVEL_COLS), **dict(zip(base, r))}
                    for r in cur.fetchall()]
    for plan in rows:
        for k in _PLAN_PRICE_COLS:
            if plan[k] is not None:
                plan[k] = float(plan[k])
    return rows


def get_active_plans() -> list[dict]:
    """Every active shadow trade plan in this environment (level watcher)."""
    conn = _get_conn()
    try:
        rows = _select_plans(conn, "WHERE trading_env=%s AND status='active' ORDER BY ticker, id DESC",
                             (TRADING_ENV,))
        out, seen = [], set()
        for plan in rows:
            if plan["ticker"] in seen:
                continue            # newest active plan per ticker, as get_active_plan
            seen.add(plan["ticker"])
            out.append(plan)
        return out
    except Exception as e:
        logging.error(f"get_active_plans failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_active_plan(ticker: str, strict: bool = False) -> dict | None:
    """The ticker's active shadow trade plan (migration 63), or None.
    strict: raise on a DB error instead of returning None (the held-exit
    shadow tells "no plan" from "unknown")."""
    conn = _get_conn()
    try:
        rows = _select_plans(conn, "WHERE ticker=%s AND trading_env=%s AND status='active' "
                                   "ORDER BY id DESC LIMIT 1", (ticker, TRADING_ENV))
        return rows[0] if rows else None
    except Exception as e:
        logging.error(f"get_active_plan failed: {e}")
        if strict:
            raise
        return None
    finally:
        _put_conn(conn)


def insert_plan(plan: dict) -> int | None:
    """Insert a shadow plan; with replaces_id, close that plan as superseded.
    The migration-82/84 level columns are written when the plan has any; with
    either migration pending, the plan is written without them."""
    cols = ("ticker", "source", "bucket", "conviction", "entry_price", "invalidation_price",
            "target_price", "catalyst_event", "catalyst_date", "horizon_end", "thesis",
            "primary_risk", "revision", "replaces_id")

    def insert(cur, cols):
        cur.execute(
            f"INSERT INTO trade_plans (trading_env, {', '.join(cols)}) "
            f"VALUES (%s, {', '.join(['%s'] * len(cols))}) RETURNING id",
            (TRADING_ENV, *[psycopg2.extras.Json(_finite_json(plan[c]))
                            if c == "level_sources" and plan.get(c) is not None
                            else plan.get(c) for c in cols]),
        )
        return cur.fetchone()[0]

    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if plan.get("replaces_id"):
                cur.execute("UPDATE trade_plans SET status='superseded', closed_at=NOW(), "
                            "close_reason='revised' WHERE id=%s AND status='active'",
                            (plan["replaces_id"],))
            if any(plan.get(c) is not None for c in _PLAN_LEVEL_COLS):
                cur.execute("SAVEPOINT plan_levels")
                try:
                    new_id = insert(cur, cols + _PLAN_LEVEL_COLS)
                except Exception as e:
                    if not _plan_level_column_missing(e):
                        raise
                    cur.execute("ROLLBACK TO SAVEPOINT plan_levels")   # keeps the supersede
                    new_id = insert(cur, cols)
            else:
                new_id = insert(cur, cols)
        conn.commit()
        return new_id
    except Exception as e:
        conn.rollback()
        logging.error(f"insert_plan failed: {e}")
        return None
    finally:
        _put_conn(conn)


def touch_plan(plan_id: int, relation: str, close_reason: str | None = None) -> None:
    """Count a verdict against a plan; with close_reason, close it (shadow)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if close_reason:
                cur.execute("UPDATE trade_plans SET verdicts_seen=verdicts_seen+1, last_seen_at=NOW(), "
                            "last_relation=%s, status='closed', closed_at=NOW(), close_reason=%s "
                            "WHERE id=%s", (relation, close_reason, plan_id))
            else:
                cur.execute("UPDATE trade_plans SET verdicts_seen=verdicts_seen+1, last_seen_at=NOW(), "
                            "last_relation=%s WHERE id=%s", (relation, plan_id))
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"touch_plan failed: {e}")
    finally:
        _put_conn(conn)


def outcome_closed_since(ticker: str, since, entered_since=None) -> dict | None:
    """The newest trade_outcomes row on the ticker (this environment) that
    was entered at or after `entered_since` (default `since`; less 5 minutes
    for clock skew) and exited after `since`, by the exit fill time where
    known, else exit_date, as {"id", "exit_date", "exit_at" (the exit fill
    time where known, else exit_date), "exit_source"}, or None. An older position
    closed late by reconcile doesn't count (professor m480); a revised plan
    passes its first version's created_at as `entered_since`, since its trade
    was entered before the revision (M282). Raises on a DB error, so a caller
    can tell "none closed" from "unknown"."""
    if entered_since is None:
        entered_since = since
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, exit_date, COALESCE(exit_fill_at, exit_date), exit_source "
                "FROM trade_outcomes WHERE ticker=%s AND trading_env=%s "
                "AND exit_date IS NOT NULL AND COALESCE(exit_fill_at, exit_date) > %s "
                "AND entry_date >= %s - INTERVAL '5 minutes' ORDER BY exit_date DESC LIMIT 1",
                (ticker, TRADING_ENV, since, entered_since),
            )
            row = cur.fetchone()
        return ({"id": row[0], "exit_date": row[1], "exit_at": row[2], "exit_source": row[3]}
                if row else None)
    finally:
        _put_conn(conn)


def last_closed_plan(ticker: str, timeout_ms: int = 500) -> dict | None:
    """The ticker's newest plan that is no longer active (this environment):
    {"id", "source", "status", "close_reason", "closed_at", "entry_price",
    "invalidation_price"} (prices as floats), or None. The statement is
    capped at timeout_ms. Raises on a DB error or a timeout, so a caller
    can tell "no earlier plan" from "unknown"."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            cur.execute(
                "SELECT id, source, status, close_reason, closed_at, entry_price, invalidation_price "
                "FROM trade_plans WHERE ticker=%s AND trading_env=%s AND status <> 'active' "
                "ORDER BY id DESC LIMIT 1",
                (ticker, TRADING_ENV),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {"id": row[0], "source": row[1], "status": row[2], "close_reason": row[3],
                "closed_at": row[4],
                "entry_price": float(row[5]) if row[5] is not None else None,
                "invalidation_price": float(row[6]) if row[6] is not None else None}
    finally:
        try:
            conn.rollback()        # ends the read and its SET LOCAL
        except Exception:
            pass
        _put_conn(conn)


def breached_plans_since(ticker: str, since, timeout_ms: int = 500,
                         close_reason: str = "price at or below invalidation") -> dict:
    """The ticker's plans closed for close_reason at or after `since` (this
    environment), oldest first, capped at 200: {"n", "first", "last"}, each
    end {"id", "closed_at", "invalidation_price"} (float) or None when n is
    0. Capped at timeout_ms. Raises on a DB error or a timeout."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            cur.execute(
                "SELECT id, closed_at, invalidation_price FROM trade_plans "
                "WHERE ticker=%s AND trading_env=%s AND status <> 'active' "
                "AND close_reason=%s AND closed_at >= %s ORDER BY id LIMIT 200",
                (ticker, TRADING_ENV, close_reason, since),
            )
            rows = cur.fetchall()
        ends = [{"id": r[0], "closed_at": r[1],
                 "invalidation_price": float(r[2]) if r[2] is not None else None}
                for r in (rows[:1] + rows[-1:])] if rows else [None, None]
        return {"n": len(rows), "first": ends[0], "last": ends[-1]}
    finally:
        try:
            conn.rollback()        # ends the read and its SET LOCAL
        except Exception:
            pass
        _put_conn(conn)


def last_closed_outcome(ticker: str) -> dict | None:
    """The newest closed trade_outcomes row on the ticker (this environment),
    by the exit fill time where known, else exit_date: {"id", "entry_date",
    "exit_at", "outcome_pct", "exit_source"}, or None. Raises on a DB error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, entry_date, COALESCE(exit_fill_at, exit_date), outcome_pct, exit_source "
                "FROM trade_outcomes WHERE ticker=%s AND trading_env=%s AND exit_date IS NOT NULL "
                "ORDER BY COALESCE(exit_fill_at, exit_date) DESC LIMIT 1",
                (ticker, TRADING_ENV),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {"id": row[0], "entry_date": row[1], "exit_at": row[2],
                "outcome_pct": float(row[3]) if row[3] is not None else None,
                "exit_source": row[4]}
    finally:
        _put_conn(conn)


def plan_root_created_at(plan_id: int):
    """created_at of the first plan in a revision chain (following
    replaces_id back from plan_id). A missing row stops the walk, giving the
    oldest row reached; None only when plan_id itself is missing. Raises on
    a DB error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "WITH RECURSIVE chain(id, replaces_id, created_at, depth) AS ("
                " SELECT id, replaces_id, created_at, 0 FROM trade_plans WHERE id=%s"
                " UNION ALL SELECT p.id, p.replaces_id, p.created_at, c.depth + 1"
                " FROM trade_plans p JOIN chain c ON p.id = c.replaces_id WHERE c.depth < 100)"
                " SELECT created_at FROM chain ORDER BY depth DESC LIMIT 1",
                (plan_id,),
            )
            row = cur.fetchone()
        return row[0] if row else None
    finally:
        _put_conn(conn)


def get_position_stop(ticker: str, strict: bool = False) -> dict | None:
    """The ticker's stop record, or None. strict: raise on a DB error instead
    of returning None, for a caller that must tell "no record" from
    "unknown" (professor m114)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ticker, entry_price, stop_price, stop_method, trailing_active, "
                "trailing_high, trail_distance_pct, thesis_bucket, conviction, opened_at "
                "FROM position_stops WHERE ticker=%s AND trading_env=%s",
                (ticker, TRADING_ENV),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "ticker": row[0], "entry_price": float(row[1]), "stop_price": float(row[2]),
            "stop_method": row[3], "trailing_active": row[4],
            "trailing_high": float(row[5]) if row[5] else None,
            "trail_distance_pct": float(row[6]) if row[6] else None,
            "thesis_bucket": row[7], "conviction": row[8], "opened_at": row[9],
        }
    except Exception as e:
        logging.error(f"get_position_stop failed: {e}")
        if strict:
            raise
        return None
    finally:
        _put_conn(conn)


def get_recent_verdicts(ticker: str, hours: int = 72, limit: int = 20,
                        strict: bool = False, with_trigger: bool = False) -> list[dict]:
    """Analyst verdicts on ticker in the last `hours` (this env; legacy NULL-env
    rows count, degraded ones don't), newest first: [{timestamp, signal,
    conviction, udr}]. udr is the model's stated upside/downside ratio from
    signals.decision when recorded. with_trigger: each row also carries
    signal_id, its provenance trigger's path and source (trigger_path,
    trigger_source) and the model's own action before any coercion
    (decision.model_action), for the recheck-contradiction record."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            # Rows picked by id first, decision read for those rows only: a
            # sort under LIMIT otherwise reads the jsonb of every matching row.
            cur.execute(
                "SELECT s.timestamp, s.signal, s.confidence, "
                "s.decision->'model_output'->>'upside_downside_ratio'"
                + (", s.id, s.provenance->'trigger'->>'path', s.provenance->'trigger'->>'source', "
                   "s.decision->>'model_action'" if with_trigger else "") + " FROM ("
                "SELECT id, timestamp FROM signals "
                "WHERE symbol=%s AND signal NOT IN %s "
                "AND (trading_env=%s OR (trading_env IS NULL AND COALESCE(reasoning, '') NOT LIKE %s)) "
                "AND timestamp > NOW() - make_interval(hours => %s) "
                "ORDER BY timestamp DESC LIMIT %s) k JOIN signals s ON s.id = k.id "
                "ORDER BY k.timestamp DESC",
                (ticker, _NON_ANALYST_SIGNALS, TRADING_ENV, DEGRADED_SIGNAL_PREFIX + '%', hours, limit),
            )
            rows = cur.fetchall()
        out = []
        for row in rows:
            ts, sig, conf, udr = row[:4]
            try:
                udr = float(udr) if udr is not None else None
            except (TypeError, ValueError):
                udr = None
            rec = {"timestamp": ts, "signal": sig,
                   "conviction": round(float(conf or 0) * 10), "udr": udr}
            if with_trigger:
                rec.update(signal_id=row[4], trigger_path=row[5], trigger_source=row[6],
                           model_action=row[7])
            out.append(rec)
        return out
    except Exception as e:
        logging.error(f"get_recent_verdicts({ticker}) failed: {e}")
        if strict:
            raise
        return []
    finally:
        _put_conn(conn)


def get_same_day_verdicts(ticker: str, since, until, limit: int = 200,
                          timeout_ms: int = 1500) -> list[dict]:
    """Analyst verdicts on ticker with since <= timestamp < until, filtered as
    get_recent_verdicts (this env, legacy NULL-env rows count, degraded ones
    don't, no routing or log-only kinds), newest first, at most `limit`.
    scripts/fire_test.py verdicts are counted: its analyst row carries no
    marker (only its pending_approvals reasoning is "[TEST RUN] ..."):
    [{signal_id, timestamp, signal, conviction, udr, final_pass_to_risk,
    model_action, model_pass_to_risk, story_key}]. conviction is confidence
    x 10, None when the row has no confidence. final_pass_to_risk and
    model_pass_to_risk are the stored decision flags (None when the row
    predates them); story_key is provenance.trigger.story_dedup.story_key
    (None when absent). One round trip (SET LOCAL statement_timeout and the
    SELECT sent together) under timeout_ms; read only (rolled back). Raises
    on any error, a timeout included: the caller records it."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SET LOCAL statement_timeout = %s; "
                "SELECT s.id, s.timestamp, s.signal, s.confidence, "
                "s.decision->'model_output'->>'upside_downside_ratio', "
                "s.decision->>'final_pass_to_risk', s.decision->>'model_action', "
                "s.decision->>'model_pass_to_risk', "
                "s.provenance->'trigger'->'story_dedup'->>'story_key' FROM ("
                "SELECT id, timestamp FROM signals "
                "WHERE symbol=%s AND signal NOT IN %s "
                "AND (trading_env=%s OR (trading_env IS NULL AND COALESCE(reasoning, '') NOT LIKE %s)) "
                "AND timestamp >= %s AND timestamp < %s "
                "ORDER BY timestamp DESC LIMIT %s) k JOIN signals s ON s.id = k.id "
                "ORDER BY k.timestamp DESC",
                (int(timeout_ms), ticker, _NON_ANALYST_SIGNALS, TRADING_ENV,
                 DEGRADED_SIGNAL_PREFIX + '%', since, until, int(limit)),
            )
            rows = cur.fetchall()
        conn.rollback()

        def flag(v):
            return {"true": True, "false": False}.get(str(v).lower()) if v is not None else None
        out = []
        for sid, ts, sig, conf, udr, fpass, maction, mpass, story in rows:
            try:
                udr = float(udr) if udr is not None else None
            except (TypeError, ValueError):
                udr = None
            out.append({"signal_id": sid, "timestamp": ts, "signal": sig,
                        "conviction": round(float(conf) * 10) if conf is not None else None,
                        "udr": udr,
                        "final_pass_to_risk": flag(fpass), "model_action": maction,
                        "model_pass_to_risk": flag(mpass), "story_key": story})
        return out
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        _put_conn(conn)


def get_recent_verdict_levels(ticker: str, hours: int = 24, limit: int = 100) -> list[dict]:
    """The model's stated levels on ticker's verdicts in the last `hours`,
    filtered like get_recent_verdicts, newest first: [{timestamp,
    expected_return_pct, expected_downside_pct, catalyst_date,
    downside_scenario}] (raw model values, unparsed; downside_scenario is
    valuation.downside_scenario's text). Raises on a DB error; the caller
    records it."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            # Ids first, decision for those rows only (as get_recent_verdicts).
            cur.execute(
                "SELECT s.timestamp, s.decision->'model_output'->>'expected_return_pct', "
                "s.decision->'model_output'->>'expected_downside_pct', "
                "s.decision->'model_output'->'catalyst'->>'date', "
                "s.decision->'model_output'->'valuation'->>'downside_scenario' FROM ("
                "SELECT id, timestamp FROM signals "
                "WHERE symbol=%s AND signal NOT IN %s "
                "AND (trading_env=%s OR (trading_env IS NULL AND COALESCE(reasoning, '') NOT LIKE %s)) "
                "AND timestamp > NOW() - make_interval(hours => %s) "
                "ORDER BY timestamp DESC LIMIT %s) k JOIN signals s ON s.id = k.id "
                "ORDER BY k.timestamp DESC",
                (ticker, _NON_ANALYST_SIGNALS, TRADING_ENV, DEGRADED_SIGNAL_PREFIX + '%', hours, limit),
            )
            return [{"timestamp": ts, "expected_return_pct": r, "expected_downside_pct": d,
                     "catalyst_date": c, "downside_scenario": ds}
                    for ts, r, d, c, ds in cur.fetchall()]
    finally:
        _put_conn(conn)


def get_latest_verdicts(days: int | None = None, tickers: list[str] | None = None) -> dict | None:
    """The most recent analyst verdict per ticker (this env; legacy NULL-env
    rows count, degraded ones don't, as in get_recent_verdicts), limited to
    the last `days` days and/or to `tickers`: {ticker: {signal_id,
    timestamp, signal, conviction, model_action, udr_structural,
    pending_entry, model_output, plan}}. The last four are the stored JSON
    from signals.decision / provenance (None when absent). Read-only, for
    the plan_cross_section log. None on a failed read."""
    if tickers is not None and not tickers:
        return {}
    conn = None
    try:
        conn = _get_conn()
        where, args = ["signal NOT IN %s",
                       "(trading_env=%s OR (trading_env IS NULL AND COALESCE(reasoning, '') NOT LIKE %s))"], \
            [_NON_ANALYST_SIGNALS, TRADING_ENV, DEGRADED_SIGNAL_PREFIX + '%']
        if days is not None:
            where.append("timestamp > NOW() - make_interval(days => %s)")
            args.append(int(days))
        if tickers is not None:
            where.append("symbol = ANY(%s)")
            args.append(list(tickers))
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 10000")
            # The newest row per ticker is picked by id first and its JSON
            # read after: DISTINCT ON otherwise reads decision and provenance
            # for every verdict in the window before discarding all but one.
            cur.execute(
                "SELECT s.symbol, s.id, s.timestamp, s.signal, s.confidence, "
                "s.decision->>'model_action', s.decision->'udr_structural', s.decision->'pending_entry', "
                "s.decision->'model_output', s.provenance->'plan' FROM ("
                "SELECT DISTINCT ON (symbol) id, symbol, timestamp FROM signals "
                "WHERE " + " AND ".join(where) + " ORDER BY symbol, timestamp DESC, id DESC"
                ") k JOIN signals s ON s.id = k.id ORDER BY k.symbol, k.timestamp DESC, k.id DESC",
                tuple(args),
            )
            rows = cur.fetchall()
        return {r[0]: {"signal_id": r[1], "timestamp": r[2], "signal": r[3],
                       "conviction": round(float(r[4] or 0) * 10) if r[4] is not None else None,
                       "model_action": r[5], "udr_structural": r[6], "pending_entry": r[7],
                       "model_output": r[8], "plan": r[9]}
                for r in rows if r[0]}
    except Exception as e:
        logging.error(f"get_latest_verdicts failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_position_context(ticker: str, strict: bool = False) -> dict:
    """Thesis and recent verdicts for a held ticker, for the brief's POSITION
    CONTEXT block: {original_thesis, latest_thesis, thesis_updated_at,
    profit_target_taken, recent_verdicts: [{timestamp, signal, conviction}]}.
    Empty dict on error, or raises with strict."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT original_thesis, latest_thesis, thesis_updated_at, profit_target_taken "
                "FROM position_stops WHERE ticker=%s AND trading_env=%s",
                (ticker, TRADING_ENV),
            )
            row = cur.fetchone()
            cur.execute(
                "SELECT timestamp, signal, confidence FROM signals "
                "WHERE symbol=%s AND signal NOT IN %s "
                "AND (trading_env=%s OR (trading_env IS NULL AND COALESCE(reasoning, '') NOT LIKE %s)) ORDER BY timestamp DESC LIMIT 3",
                (ticker, _NON_ANALYST_SIGNALS, TRADING_ENV, DEGRADED_SIGNAL_PREFIX + '%'),
            )
            verdicts = cur.fetchall()
        out = {"recent_verdicts": [{"timestamp": v[0], "signal": v[1],
                                    "conviction": round(float(v[2] or 0) * 10)} for v in verdicts]}
        if row:
            out.update(original_thesis=row[0], latest_thesis=row[1], thesis_updated_at=row[2],
                       profit_target_taken=row[3])
        return out
    except Exception as e:
        conn.rollback()
        logging.error(f"get_position_context failed: {e}")
        if strict:
            raise
        return {}
    finally:
        _put_conn(conn)


def get_verdict_day_summary(ticker: str, since) -> dict:
    """Analyst verdicts on ticker since `since` (a UTC datetime), with the
    same filters as get_position_context: {n, by_signal: {signal: count},
    last: {timestamp, signal, conviction} or None}. For the daily digest;
    {} on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT timestamp, signal, confidence FROM signals "
                "WHERE symbol=%s AND timestamp >= %s AND signal NOT IN %s "
                "AND (trading_env=%s OR (trading_env IS NULL AND COALESCE(reasoning, '') NOT LIKE %s)) "
                "ORDER BY timestamp DESC",
                (ticker, since, _NON_ANALYST_SIGNALS, TRADING_ENV, DEGRADED_SIGNAL_PREFIX + '%'),
            )
            rows = cur.fetchall()
        by_signal: dict = {}
        for r in rows:
            by_signal[r[1]] = by_signal.get(r[1], 0) + 1
        last = ({"timestamp": rows[0][0], "signal": rows[0][1],
                 "conviction": round(float(rows[0][2] or 0) * 10)} if rows else None)
        return {"n": len(rows), "by_signal": by_signal, "last": last}
    except Exception as e:
        conn.rollback()
        logging.error(f"get_verdict_day_summary failed: {e}")
        return {}
    finally:
        _put_conn(conn)


def delete_position_stop(ticker: str) -> None:
    conn = _connect_with_retry("delete_position_stop", retry_timeouts=False)
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM position_stops WHERE ticker=%s AND trading_env=%s", (ticker, TRADING_ENV))
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"delete_position_stop failed: {e}")
    finally:
        _put_conn(conn)


def get_all_position_stops(strict: bool = False) -> list[dict]:
    """strict=True raises on a failed read instead of returning [], for the
    stop and target monitors: an empty list there means nothing to check,
    so a DB error read as a clean pass (professor M146)."""
    conn = _get_conn()
    try:
        base = ("SELECT ticker, entry_price, stop_price, stop_method, trailing_active, "
                "trailing_high, trail_distance_pct, thesis_bucket, conviction, broker_order_id, "
                "opened_at, profit_target_taken, setup_category, valuation_tier_at_entry")
        try:
            with conn.cursor() as cur:
                cur.execute(base + ", trail_amount, trail_percent "
                            "FROM position_stops WHERE trading_env=%s ORDER BY ticker", (TRADING_ENV,))
                rows = cur.fetchall()
        except psycopg2.errors.UndefinedColumn:
            # Migration 58 not applied yet: stop checks must still run.
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(base + ", NULL, NULL "
                            "FROM position_stops WHERE trading_env=%s ORDER BY ticker", (TRADING_ENV,))
                rows = cur.fetchall()
        return [
            {
                "ticker": r[0], "entry_price": float(r[1]), "stop_price": float(r[2]),
                "stop_method": r[3], "trailing_active": r[4],
                "trailing_high": float(r[5]) if r[5] else None,
                "trail_distance_pct": float(r[6]) if r[6] else None,
                "thesis_bucket": r[7], "conviction": r[8],
                "broker_order_id": int(r[9]) if r[9] else None,
                "opened_at": r[10], "profit_target_taken": bool(r[11]),
                "setup_category": r[12], "valuation_tier_at_entry": r[13],
                "trail_amount": float(r[14]) if r[14] else None,
                "trail_percent": float(r[15]) if r[15] else None,
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_all_position_stops failed: {e}")
        if strict:
            raise
        return []
    finally:
        _put_conn(conn)


def get_open_position_symbols() -> set[str]:
    """Returns the set of tickers that have active stop records (proxy for open positions)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT ticker FROM position_stops WHERE trading_env=%s", (TRADING_ENV,))
            return {row[0] for row in cur.fetchall()}
    except Exception as e:
        logging.error(f"get_open_position_symbols failed: {e}")
        return set()
    finally:
        _put_conn(conn)


def set_setup_category(ticker: str, setup_category: str, valuation_tier: str | None = None) -> None:
    """Stamps the live setup-gate classification onto an open position, alongside
    the legacy thesis_bucket (kept populated during the SETUP_GATES_ENABLED
    shadow period -- see agents/setup_gates.py module docstring)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE position_stops SET setup_category=%s, valuation_tier_at_entry=%s "
                "WHERE ticker=%s AND trading_env=%s",
                (setup_category, valuation_tier, ticker, TRADING_ENV),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"[{ticker}] set_setup_category failed: {e}")
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Trade ladder (2026-09-13, swing-trading redesign) -- one row per ticker,
# latest snapshot only. See agents/trade_ladder.py for how `rungs` and the
# valuation fields are computed.
# ---------------------------------------------------------------------------

# Every trade_ladder column the upsert writes besides ticker and computed_at.
_LADDER_COLS = (
    "current_price", "atr", "trend_stage",
    "base_detected", "base_ceiling", "base_floor", "base_contractions", "base_volume_dryup",
    "gap_catalyst_active", "gap_day_high", "gap_day_low",
    "peer_implied_fair_value", "street_consensus_target", "fair_value_blended",
    "valuation_pct_of_fair", "valuation_tier", "valuation_outlier", "rungs",
    "dcf_fair_value", "comps_fair_value", "rule40_fair_value", "peg_fair_value",
    "valuation_methods_used", "valuation_confidence", "street_target_low", "street_target_high",
    "implied_growth_rate", "growth_gap_vs_actual", "growth_assumption_flag",
    "residual_income_fair_value", "justified_multiple_fair_value",
)
# Migration 83: which peer pool comps used. Before it is applied, the ladder
# is written without these (reads use SELECT *, so the keys are just absent).
_LADDER_COMPS_PEER_COLS = ("comps_peer_source", "comps_peer_count")


def _ladder_value(ladder: dict, col: str):
    if col in ("rungs", "valuation_methods_used"):
        return psycopg2.extras.Json(_finite_json(ladder.get(col, [])))
    if col == "valuation_outlier":
        return ladder.get(col, False)
    return ladder.get(col)


def _upsert_ladder_row(conn, ticker: str, ladder: dict, cols: tuple) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO trade_ladder (ticker, computed_at, {', '.join(cols)}) "
            f"VALUES (%s, NOW(), {', '.join(['%s'] * len(cols))}) "
            f"ON CONFLICT (ticker) DO UPDATE SET computed_at = NOW(), "
            + ", ".join(f"{c} = EXCLUDED.{c}" for c in cols),
            (ticker, *[_ladder_value(ladder, c) for c in cols]),
        )


def upsert_trade_ladder(ticker: str, ladder: dict) -> None:
    """Upserts the ticker's ladder row. The migration-83 comps peer columns
    are always written, so a stale value is cleared when comps gives none;
    with that migration pending, the row is written without them."""
    conn = _get_conn()
    try:
        try:
            _upsert_ladder_row(conn, ticker, ladder, _LADDER_COLS + _LADDER_COMPS_PEER_COLS)
        except Exception as e:
            if not any(_is_missing_column(e, c) for c in _LADDER_COMPS_PEER_COLS):
                raise
            conn.rollback()
            _upsert_ladder_row(conn, ticker, ladder, _LADDER_COLS)
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"[{ticker}] upsert_trade_ladder failed: {e}")
    finally:
        _put_conn(conn)


_TRADE_LADDER_DECIMAL_FIELDS = (
    "current_price", "atr", "base_ceiling", "base_floor", "gap_day_high", "gap_day_low",
    "peer_implied_fair_value", "street_consensus_target", "fair_value_blended",
    "valuation_pct_of_fair", "dcf_fair_value", "comps_fair_value", "rule40_fair_value",
    "peg_fair_value", "street_target_low", "street_target_high", "implied_growth_rate",
    "growth_gap_vs_actual", "residual_income_fair_value", "justified_multiple_fair_value",
)


def _normalize_trade_ladder(row: dict) -> dict:
    """psycopg2's RealDictCursor returns DECIMAL columns as decimal.Decimal,
    not float -- found 2026-09-13 wiring agents/setup_gates.py: `ladder.
    get("atr") * 0.5` raised TypeError (Decimal * float unsupported)
    despite the same column reading fine as a value. Every OTHER accessor
    in this file explicitly casts to float; this one didn't because it
    reads via `SELECT *` for schema flexibility. Cast here once instead
    of at every call site. `rungs` (JSONB) is unaffected -- JSON numbers
    round-trip as native float/int, not Decimal."""
    for field in _TRADE_LADDER_DECIMAL_FIELDS:
        if row.get(field) is not None:
            row[field] = float(row[field])
    return row


def get_trade_ladder(ticker: str) -> dict | None:
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM trade_ladder WHERE ticker=%s", (ticker,))
            row = cur.fetchone()
        return _normalize_trade_ladder(dict(row)) if row else None
    except Exception as e:
        logging.error(f"[{ticker}] get_trade_ladder failed: {e}")
        return None
    finally:
        _put_conn(conn)


def get_all_trade_ladders() -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM trade_ladder ORDER BY ticker")
            return [_normalize_trade_ladder(dict(r)) for r in cur.fetchall()]
    except Exception as e:
        logging.error(f"get_all_trade_ladders failed: {e}")
        return []
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Thesis tracking (2026-09-13) -- original_thesis is written once at entry
# (execution.py's fill-confirmation path), latest_thesis is overwritten on
# EVERY scheduled position review regardless of action (fixing the prior
# gap where a plain HOLD verdict's full reasoning was lost, only a 176-char
# activity_feed line survived). thesis_history keeps every snapshot, not
# just the latest, for drift analysis over a position's whole life.
# ---------------------------------------------------------------------------

def _finite_thesis(ticker: str, thesis, writer: str):
    """thesis through _finite_json, with a WARNING naming how many NaN/inf
    values were stored as null (the thesis JSON has no field for it)."""
    replaced: list = []
    clean = _finite_json(thesis, replaced)
    if replaced:
        logging.warning(f"[{ticker}] {writer}: {len(replaced)} non-finite value(s) stored as null "
                        f"({', '.join(replaced[:5])})")
    return clean


def set_original_thesis(ticker: str, thesis: dict) -> None:
    conn = _get_conn()
    try:
        clean = _finite_thesis(ticker, thesis, "set_original_thesis")
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE position_stops SET original_thesis=%s, latest_thesis=%s, thesis_updated_at=NOW() "
                "WHERE ticker=%s AND trading_env=%s",
                (psycopg2.extras.Json(clean), psycopg2.extras.Json(clean), ticker, TRADING_ENV),
            )
        conn.commit()
        log_thesis_history(ticker, clean)     # already finite: warned once, above
    except Exception as e:
        conn.rollback()
        logging.error(f"[{ticker}] set_original_thesis failed: {e}")
    finally:
        _put_conn(conn)


def update_latest_thesis(ticker: str, thesis: dict) -> None:
    conn = _get_conn()
    try:
        clean = _finite_thesis(ticker, thesis, "update_latest_thesis")
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE position_stops SET latest_thesis=%s, thesis_updated_at=NOW() "
                "WHERE ticker=%s AND trading_env=%s",
                (psycopg2.extras.Json(clean), ticker, TRADING_ENV),
            )
        conn.commit()
        log_thesis_history(ticker, clean)     # already finite: warned once, above
    except Exception as e:
        conn.rollback()
        logging.error(f"[{ticker}] update_latest_thesis failed: {e}")
    finally:
        _put_conn(conn)


def get_thesis(ticker: str, strict: bool = False) -> dict | None:
    """Returns {"original": {...}, "latest": {...}, "updated_at": ...}, or
    None only if NEITHER exists yet. Found 2026-09-13 wiring
    review_held_position's latest_thesis capture: a scheduled review can
    legitimately run before an original was ever recorded (a position
    opened before thesis tracking existed, or one whose entry-side
    capture failed) -- checking only original_thesis for None treated a
    real, successfully-captured latest_thesis as if nothing were there at
    all. Callers should treat a None "original" as "no baseline to diff
    against" (db.compute_thesis_drift already can't run without one),
    not as the whole thesis being absent. strict: raise on a DB error
    instead of returning None."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT original_thesis, latest_thesis, thesis_updated_at FROM position_stops "
                "WHERE ticker=%s AND trading_env=%s",
                (ticker, TRADING_ENV),
            )
            row = cur.fetchone()
        if not row or (row[0] is None and row[1] is None):
            return None
        return {"original": row[0], "latest": row[1], "updated_at": row[2]}
    except Exception as e:
        logging.error(f"[{ticker}] get_thesis failed: {e}")
        if strict:
            raise
        return None
    finally:
        _put_conn(conn)


def log_thesis_history(ticker: str, thesis: dict) -> None:
    conn = _get_conn()
    try:
        clean = _finite_thesis(ticker, thesis, "log_thesis_history")
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO thesis_history (ticker, trading_env, thesis_json) VALUES (%s, %s, %s)",
                (ticker, TRADING_ENV, psycopg2.extras.Json(clean)),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"[{ticker}] log_thesis_history failed: {e}")
    finally:
        _put_conn(conn)


def get_thesis_history(ticker: str, limit: int = 30) -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT recorded_at, thesis_json FROM thesis_history "
                "WHERE ticker=%s AND trading_env=%s ORDER BY recorded_at DESC LIMIT %s",
                (ticker, TRADING_ENV, limit),
            )
            return [{"recorded_at": r[0], "thesis": r[1]} for r in cur.fetchall()]
    except Exception as e:
        logging.error(f"[{ticker}] get_thesis_history failed: {e}")
        return []
    finally:
        _put_conn(conn)


# Keyword heuristic (2026-09-15, user request) -- a broad macro event
# (FOMC, CPI, jobs report) is not a company-specific catalyst even when
# it's the most proximate dated event in a situation brief; found reading
# 4 real held positions that LUNR and NVDA's latest thesis both listed
# "FOMC meeting" as THE catalyst, which says nothing about either
# company's own thesis actually playing out. Deliberately a simple
# substring check, not NLP -- transparent and auditable over a fancier
# classifier for a binary "is this actually about the company" signal.
_MACRO_CATALYST_KEYWORDS = (
    "fomc", "cpi", "federal reserve", "fed meeting", "jobs report",
    "nonfarm payroll", "nfp", "pce", "gdp report", "rate decision",
)


def compute_no_near_term_catalyst(catalyst: dict | None, weeks_to_catalyst: float | None) -> bool:
    """True if a position has no genuine, dated, COMPANY-SPECIFIC catalyst
    to justify continued holding -- either no computable timeframe at all
    (weeks_to_catalyst is None), or the stated catalyst is actually a
    broad macro event masquerading as one. Used by thesis capture (agents/
    crew.py, execution.py) to make this a first-class, queryable flag
    instead of something only visible by reading the reasoning prose."""
    if weeks_to_catalyst is None:
        return True
    event = ((catalyst or {}).get("event") or "").lower()
    return any(kw in event for kw in _MACRO_CATALYST_KEYWORDS)


def catalyst_horizon_any(catalyst: dict | None) -> dict:
    """Log-only (audit 11-06 11:34 #4): the thesis snapshot's
    weeks_to_catalyst comes from the rate gate, which runs only for
    Accelerator/Moonshot, so every Compounder snapshot reads None and
    no_near_term_catalyst True by construction. This computes both for any
    bucket, from the catalyst's own date, beside the unchanged fields.
    days_to_catalyst_raw_any is the unfloored ET day count, read as
    decision.catalyst_check reads it ("YYYY-MM" as the 15th), so the
    snapshot needs no join to signals (SEF 139b). Never raises."""
    out = {"weeks_to_catalyst_any": None, "no_near_term_catalyst_any": None,
           "days_to_catalyst_raw_any": None}
    try:
        from agents.analyst import compute_weeks_to_catalyst
        w = compute_weeks_to_catalyst((catalyst or {}).get("date"))
        out["weeks_to_catalyst_any"] = w
        out["no_near_term_catalyst_any"] = compute_no_near_term_catalyst(catalyst, w)
    except Exception:
        pass
    try:
        from agents.catalyst_time import parse_catalyst_date, today_et
        d = parse_catalyst_date((catalyst or {}).get("date"))
        if d is not None:
            out["days_to_catalyst_raw_any"] = (d - today_et()).days
    except Exception:
        pass
    return out


def compute_thesis_drift(original: dict, latest: dict) -> dict:
    """Pure, deterministic diff between a position's original and latest
    thesis snapshot -- no LLM call, same 'compute the hard number in code'
    convention as chase_risk/price_action. `material_change` is the alert
    throttle: most daily reviews won't trip it, so send_thesis_update_alert
    doesn't turn into daily noise."""
    orig_conviction = original.get("conviction")
    latest_conviction = latest.get("conviction")
    conviction_delta = (
        latest_conviction - orig_conviction
        if orig_conviction is not None and latest_conviction is not None else None
    )

    catalyst_status = latest.get("catalyst_status", "pending")
    catalyst_overdue = False
    try:
        from agents.analyst import compute_weeks_to_catalyst
        weeks = compute_weeks_to_catalyst((original.get("catalyst") or {}).get("date"))
        # weeks_to_catalyst is computed relative to "now" -- a negative
        # result would mean the date's already passed, but the helper
        # floors at 1 day out, so overdue is instead detected by comparing
        # the ORIGINAL weeks-out figure against how much wall-clock time
        # has elapsed since the thesis was first recorded.
        orig_weeks = original.get("weeks_to_catalyst")
        as_of = original.get("as_of")
        if orig_weeks is not None and as_of:
            from datetime import datetime, timezone
            recorded = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            elapsed_weeks = (datetime.now(timezone.utc) - recorded).total_seconds() / (7 * 86400)
            catalyst_overdue = elapsed_weeks > orig_weeks and catalyst_status == "pending"
    except Exception:
        pass

    new_risks = list(set(latest.get("key_risks") or []) - set(original.get("key_risks") or []))

    # Found 2026-09-15 reviewing 4 real held positions: QBTS's ORIGINAL
    # thesis was anchored on a specific, named, dated catalyst (a Nasdaq
    # Verafin partnership); its LATEST thesis had quietly replaced that
    # with vague "ongoing" technical milestones -- a real degradation
    # conviction_delta alone doesn't necessarily catch (QBTS's own
    # conviction only dropped 7->5, "material" by the >=2 rule already,
    # but a position could lose its whole dated catalyst while conviction
    # drops by just 1). Distinct from "no_near_term_catalyst persisting" --
    # that would fire every single review forever and defeat the alert
    # throttle; this only fires on an actual CHANGE from having one.
    orig_no_catalyst = original.get("no_near_term_catalyst")
    latest_no_catalyst = latest.get("no_near_term_catalyst")
    catalyst_degraded = bool(orig_no_catalyst is False and latest_no_catalyst is True)

    material_change = bool(
        (conviction_delta is not None and abs(conviction_delta) >= 2)
        or catalyst_status in ("invalidated", "confirmed_negative")
        or (latest.get("action") not in (None, "OPEN", "ADD", "HOLD") and original.get("action") in ("OPEN", "ADD"))
        or catalyst_degraded
    )

    return {
        "conviction_delta": conviction_delta,
        "catalyst_status": catalyst_status,
        "catalyst_overdue": catalyst_overdue,
        "new_risks": new_risks,
        "catalyst_degraded": catalyst_degraded,
        "material_change": material_change,
    }


def set_stop_broker_order_id(ticker: str, broker_order_id: int | None,
                             strict: bool = False) -> None:
    """strict: re-raise a failed write, for callers that report it
    (execution._record_placed_stop)."""
    conn = _connect_with_retry("set_stop_broker_order_id", retry_timeouts=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE position_stops SET broker_order_id=%s, updated_at=NOW() WHERE ticker=%s AND trading_env=%s",
                (broker_order_id, ticker, TRADING_ENV),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"set_stop_broker_order_id failed: {e}")
        if strict:
            raise
    finally:
        _put_conn(conn)


def mark_profit_target_taken(ticker: str, new_stop: float, strict: bool = False,
                             connect_retry: bool = True) -> None:
    """Called once by risk_manager.check_profit_targets() the moment a
    position's profit target is crossed and its partial-sell fires --
    records that the target's been taken (so it isn't re-sold on the next
    check) and moves the recorded stop to breakeven in the same write, so
    a crash between the partial sell and the stop update can't leave the
    remainder both unmarked AND unprotected. strict: re-raise a failed
    write, for callers that report it (execution._record_placed_stop).
    connect_retry=False: one connect attempt, for a mark before a stop
    placement (_stop_writer_conn)."""
    conn = _stop_writer_conn("mark_profit_target_taken", connect_retry)
    try:
        with conn.cursor() as cur:
            cur.execute(
                # Never lowers the recorded stop (a trail may already be above
                # breakeven; limitations audit 12:53, finding 3).
                "UPDATE position_stops SET profit_target_taken=TRUE, "
                "stop_price=GREATEST(COALESCE(stop_price, 0), %s), updated_at=NOW() "
                "WHERE ticker=%s AND trading_env=%s",
                (new_stop, ticker, TRADING_ENV),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"mark_profit_target_taken failed: {e}")
        if strict:
            raise
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# System state (persisted key-value store shared by all processes)
# ---------------------------------------------------------------------------

def get_state(key: str, default: str | None = None) -> str | None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM system_state WHERE key=%s", (key,))
            row = cur.fetchone()
        return row[0] if row else default
    except Exception as e:
        logging.error(f"get_state({key}) failed: {e}")
        return default
    finally:
        _put_conn(conn)


def get_state_strict(key: str, default: str | None = None) -> str | None:
    """get_state that raises on a failed read instead of returning the
    default, for callers that must fail closed (the halt checks): a query
    timeout under /halt read as "false" (professor M142)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM system_state WHERE key=%s", (key,))
            row = cur.fetchone()
        return row[0] if row else default
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        _put_conn(conn)


def set_state_verified(writes: list[tuple[str, str]]) -> list[str]:
    """Write each system_state key and read it back strictly; the keys that
    didn't land. set_state swallows its own errors, so a caller that reports
    or logs success must check (professor M145, M149)."""
    failed = []
    for key, value in writes:
        try:   # set_state's _get_conn can raise before its own try
            set_state(key, value)
            if get_state_strict(key, "") != value:
                failed.append(key)
        except Exception:
            failed.append(key)
    return failed


def set_state(key: str, value: str) -> None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO system_state (key, value, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=NOW()
                """,
                (key, value),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"set_state({key}) failed: {e}")
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Persistent dedupe (survives restarts — replaces in-memory _seen_* sets)
# ---------------------------------------------------------------------------

def seen_ids(source: str) -> set[str] | None:
    """Every external_id already seen for a source, in one query, or None on
    failure. The EDGAR poller checked each entry separately: about 1,500
    round trips at ~230 ms made one pass take 11-18 minutes."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT external_id FROM seen_items WHERE source=%s", (source,))
            return {r[0] for r in cur.fetchall()}
    except Exception as e:
        logging.error(f"seen_ids({source}) failed: {e}")
        return None
    finally:
        _put_conn(conn)


def is_seen(source: str, external_id: str) -> bool:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM seen_items WHERE source=%s AND external_id=%s",
                (source, external_id),
            )
            return cur.fetchone() is not None
    except Exception as e:
        logging.error(f"is_seen({source}, {external_id}) failed: {e}")
        return False  # fail open: worst case is a duplicate event, not a missed one
    finally:
        _put_conn(conn)


def mark_seen(source: str, external_id: str, ticker: str | None = None,
              form: str | None = None) -> None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if ticker or form:
                try:
                    cur.execute(
                        "INSERT INTO seen_items (source, external_id, ticker, form) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT (source, external_id) DO NOTHING",
                        (source, external_id, ticker, form),
                    )
                    conn.commit()
                    return
                except psycopg2.errors.UndefinedColumn:
                    conn.rollback()   # migration 64 not applied yet
            cur.execute(
                "INSERT INTO seen_items (source, external_id) VALUES (%s, %s) "
                "ON CONFLICT (source, external_id) DO NOTHING",
                (source, external_id),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"mark_seen({source}, {external_id}) failed: {e}")
    finally:
        _put_conn(conn)


def recent_filing_tickers(form_prefix: str = "8-K", days: int = 3) -> set[str]:
    """Tickers with a filing of this form first seen in the last `days`
    (migration 64). Empty on error or before the migration."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ticker FROM seen_items WHERE source='edgar' AND ticker IS NOT NULL "
                "AND form LIKE %s AND first_seen > NOW() - make_interval(days => %s)",
                (form_prefix + "%", days),
            )
            return {r[0] for r in cur.fetchall()}
    except Exception as e:
        conn.rollback()
        logging.warning(f"recent_filing_tickers failed: {e}")
        return set()
    finally:
        _put_conn(conn)


def prune_seen_items(days: int = 90, source: str | None = None) -> int:
    """seen_items grows unbounded otherwise — a row per distinct
    news/filing/insider/options item ever ingested, indefinitely. Pass
    source to prune only that source with its own horizon (e.g. the
    options_flow_dispatch dedup keys only need ~7 days). Returns the number
    of rows deleted."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if source:
                cur.execute(
                    "DELETE FROM seen_items WHERE source=%s "
                    "AND first_seen < NOW() - (%s || ' days')::interval",
                    (source, days),
                )
            else:
                cur.execute(
                    "DELETE FROM seen_items WHERE first_seen < NOW() - (%s || ' days')::interval",
                    (days,),
                )
            deleted = cur.rowcount
        conn.commit()
        return deleted
    except Exception as e:
        conn.rollback()
        logging.error(f"prune_seen_items failed: {e}")
        return 0
    finally:
        _put_conn(conn)


def prune_chat_history(days: int = 30) -> int:
    """chat_history is only ever read within a max_age_hours=4 window (see
    get_chat_history) — nothing older than that is functionally used, so it
    just accumulates otherwise. Returns the number of rows deleted."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM chat_history WHERE timestamp < NOW() - (%s || ' days')::interval",
                (days,),
            )
            deleted = cur.rowcount
        conn.commit()
        return deleted
    except Exception as e:
        conn.rollback()
        logging.error(f"prune_chat_history failed: {e}")
        return 0
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Ingestion health (heartbeat per source — detects "dead" vs "quiet")
# ---------------------------------------------------------------------------

def record_ingestion_success(source: str, item_count: int) -> None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ingestion_health (source, last_success_at, last_item_count)
                VALUES (%s, NOW(), %s)
                ON CONFLICT (source) DO UPDATE SET
                    last_success_at = NOW(),
                    last_item_count = EXCLUDED.last_item_count
                """,
                (source, item_count),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"record_ingestion_success({source}) failed: {e}")
    finally:
        _put_conn(conn)


def record_ingestion_error(source: str, error: str) -> None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ingestion_health (source, last_error, last_error_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (source) DO UPDATE SET
                    last_error    = EXCLUDED.last_error,
                    last_error_at = NOW()
                """,
                (source, error[:2000]),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"record_ingestion_error({source}) failed: {e}")
    finally:
        _put_conn(conn)


def get_ingestion_health() -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT source, last_success_at, last_item_count, last_error, last_error_at "
                "FROM ingestion_health ORDER BY source"
            )
            rows = cur.fetchall()
        return [
            {
                "source": r[0], "last_success_at": r[1], "last_item_count": r[2],
                "last_error": r[3], "last_error_at": r[4],
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_ingestion_health failed: {e}")
        return []
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Fundamentals (free, via yfinance)
# ---------------------------------------------------------------------------

def upsert_fundamentals(ticker: str, metrics: dict) -> None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO fundamentals
                    (ticker, updated_at, revenue_growth_yoy, gross_margin, fcf_margin,
                     price_to_sales, ev_to_ebitda, forward_pe, market_cap, raw_json,
                     shares_outstanding, target_mean_price, free_cash_flow, net_cash,
                     beta, earnings_growth, forward_eps, target_low_price, target_high_price,
                     book_value_per_share, return_on_equity, net_profit_margin, sector, industry)
                VALUES (%s, NOW(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (ticker) DO UPDATE SET
                    updated_at         = NOW(),
                    revenue_growth_yoy = EXCLUDED.revenue_growth_yoy,
                    gross_margin       = EXCLUDED.gross_margin,
                    fcf_margin         = EXCLUDED.fcf_margin,
                    price_to_sales     = EXCLUDED.price_to_sales,
                    ev_to_ebitda       = EXCLUDED.ev_to_ebitda,
                    forward_pe         = EXCLUDED.forward_pe,
                    market_cap         = EXCLUDED.market_cap,
                    raw_json           = EXCLUDED.raw_json,
                    shares_outstanding = EXCLUDED.shares_outstanding,
                    target_mean_price  = EXCLUDED.target_mean_price,
                    free_cash_flow     = EXCLUDED.free_cash_flow,
                    net_cash           = EXCLUDED.net_cash,
                    beta               = EXCLUDED.beta,
                    earnings_growth    = EXCLUDED.earnings_growth,
                    forward_eps        = EXCLUDED.forward_eps,
                    target_low_price   = EXCLUDED.target_low_price,
                    target_high_price  = EXCLUDED.target_high_price,
                    book_value_per_share = EXCLUDED.book_value_per_share,
                    return_on_equity     = EXCLUDED.return_on_equity,
                    net_profit_margin    = EXCLUDED.net_profit_margin,
                    sector               = EXCLUDED.sector,
                    industry             = EXCLUDED.industry
                """,
                (
                    ticker,
                    metrics.get("revenue_growth_yoy"),
                    metrics.get("gross_margin"),
                    metrics.get("fcf_margin"),
                    metrics.get("price_to_sales"),
                    metrics.get("ev_to_ebitda"),
                    metrics.get("forward_pe"),
                    metrics.get("market_cap"),
                    json.dumps(_finite_json(metrics.get("raw", {})), default=str),
                    metrics.get("shares_outstanding"),
                    metrics.get("target_mean_price"),
                    metrics.get("free_cash_flow"),
                    metrics.get("net_cash"),
                    metrics.get("beta"),
                    metrics.get("earnings_growth"),
                    metrics.get("forward_eps"),
                    metrics.get("target_low_price"),
                    metrics.get("target_high_price"),
                    metrics.get("book_value_per_share"),
                    metrics.get("return_on_equity"),
                    metrics.get("net_profit_margin"),
                    metrics.get("sector"),
                    metrics.get("industry"),
                ),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"upsert_fundamentals({ticker}) failed: {e}")
    finally:
        _put_conn(conn)


def log_fundamentals_history(ticker: str, metrics: dict) -> None:
    """Append-only nightly snapshot -- see migration 44's comment. Called
    alongside upsert_fundamentals (which only keeps the latest row) so a
    real time series starts accumulating now; failures here are logged,
    not raised, since losing one night's history snapshot should never
    block the (more important) latest-snapshot upsert."""
    cols = ["price_to_sales", "ev_to_ebitda", "forward_pe", "revenue_growth_yoy",
            "fcf_margin", "net_profit_margin", "return_on_equity"]
    # Migration 60's columns (A1253-3); dropped if the migration hasn't run.
    extra = ["forward_eps", "target_mean_price", "target_low_price", "target_high_price",
             "shares_outstanding", "net_cash", "market_cap"]
    conn = _get_conn()
    try:
        for use in (cols + extra, cols):
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"INSERT INTO fundamentals_history (ticker, {', '.join(use)}) "
                        f"VALUES ({', '.join(['%s'] * (len(use) + 1))})",
                        (ticker, *(metrics.get(c) for c in use)),
                    )
                break
            except Exception:
                conn.rollback()
                if use is cols:
                    raise
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"log_fundamentals_history({ticker}) failed: {e}")
    finally:
        _put_conn(conn)


def count_fundamentals_changes(since, prior_before=None) -> dict | None:
    """For the tickers with a fundamentals_history row recorded at or after
    since (one refresh): {"tickers": how many, "changed": how many whose
    latest target_mean_price or forward_eps differs from their last row
    before prior_before, "no_prior": how many have no row before it}.
    prior_before defaults to the start of since's ET day, so a re-run or
    retry of the same day's refresh compares against the previous day's
    rows, not against the run it repeats. Read only. None on a failed read
    (a missing migration-60 column included)."""
    conn = None
    try:
        if prior_before is None:
            from zoneinfo import ZoneInfo
            et = ZoneInfo("America/New_York")
            day = since.astimezone(et).date()
            prior_before = datetime(day.year, day.month, day.day, tzinfo=et)
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 15000")
            cur.execute(
                "WITH latest AS (SELECT DISTINCT ON (ticker) ticker, target_mean_price tp, "
                "forward_eps fe FROM fundamentals_history WHERE recorded_at >= %s "
                "ORDER BY ticker, recorded_at DESC), "
                "prev AS (SELECT DISTINCT ON (h.ticker) h.ticker, h.target_mean_price tp, "
                "h.forward_eps fe FROM fundamentals_history h JOIN latest l ON l.ticker = h.ticker "
                "WHERE h.recorded_at < %s ORDER BY h.ticker, h.recorded_at DESC) "
                "SELECT COUNT(*), COUNT(*) FILTER (WHERE p.ticker IS NOT NULL AND "
                "(l.tp IS DISTINCT FROM p.tp OR l.fe IS DISTINCT FROM p.fe)), "
                "COUNT(*) FILTER (WHERE p.ticker IS NULL) "
                "FROM latest l LEFT JOIN prev p ON p.ticker = l.ticker",
                (since, prior_before))
            n, changed, no_prior = cur.fetchone()
        conn.rollback()
        return {"tickers": int(n), "changed": int(changed), "no_prior": int(no_prior)}
    except Exception as e:
        logging.error(f"count_fundamentals_changes failed: {e}")
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_fundamentals_history(ticker: str, limit: int = 400) -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM fundamentals_history WHERE ticker=%s ORDER BY recorded_at DESC LIMIT %s",
                (ticker, limit),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logging.error(f"get_fundamentals_history({ticker}) failed: {e}")
        return []
    finally:
        _put_conn(conn)


def log_earnings_consensus(ticker: str, rec: dict, errors: list | None = None) -> bool:
    """Append one earnings consensus snapshot (migration 79). Insert only:
    a row is never updated, and the insert time is its knowledge time.
    NaN/inf in the JSON parts become null. Never raises: returns False on
    failure (a connect error included), logged at DEBUG with the error text
    appended to `errors`, so the run warns once rather than per ticker."""
    def js(v):
        return psycopg2.extras.Json(_finite_json(v)) if v is not None else None
    conn = None
    try:
        conn = _connect_with_retry("log_earnings_consensus")
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO earnings_consensus_history (ticker, source, status, error_class, "
                "parts, next_earnings_date, next_earnings_is_estimate, eps_estimate, "
                "revenue_estimate, eps_history) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (ticker, rec.get("source"), rec.get("status"), rec.get("error_class"),
                 js(rec.get("parts")), rec.get("next_earnings_date"),
                 rec.get("next_earnings_is_estimate"), js(rec.get("eps_estimate")),
                 js(rec.get("revenue_estimate")), js(rec.get("eps_history"))),
            )
        conn.commit()
        return True
    except Exception as e:
        if conn is not None:
            _rollback_quietly(conn)
        logging.debug(f"log_earnings_consensus({ticker}) failed: {e}")
        if errors is not None:
            errors.append(f"{type(e).__name__}: {e}")
        return False
    finally:
        if conn is not None:
            _put_conn(conn)


def get_fundamentals(ticker: str) -> dict | None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ticker, updated_at, revenue_growth_yoy, gross_margin, fcf_margin, "
                "price_to_sales, ev_to_ebitda, forward_pe, market_cap, "
                "shares_outstanding, target_mean_price, free_cash_flow, net_cash, "
                "beta, earnings_growth, forward_eps, target_low_price, target_high_price, "
                "book_value_per_share, return_on_equity, net_profit_margin, sector, industry "
                "FROM fundamentals WHERE ticker=%s",
                (ticker,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "ticker": row[0], "updated_at": row[1],
            "revenue_growth_yoy": float(row[2]) if row[2] is not None else None,
            "gross_margin":       float(row[3]) if row[3] is not None else None,
            "fcf_margin":         float(row[4]) if row[4] is not None else None,
            "price_to_sales":     float(row[5]) if row[5] is not None else None,
            "ev_to_ebitda":       float(row[6]) if row[6] is not None else None,
            "forward_pe":         float(row[7]) if row[7] is not None else None,
            "market_cap":         float(row[8]) if row[8] is not None else None,
            "shares_outstanding": float(row[9]) if row[9] is not None else None,
            "target_mean_price":  float(row[10]) if row[10] is not None else None,
            "free_cash_flow":     float(row[11]) if row[11] is not None else None,
            "net_cash":           float(row[12]) if row[12] is not None else None,
            "beta":               float(row[13]) if row[13] is not None else None,
            "earnings_growth":    float(row[14]) if row[14] is not None else None,
            "forward_eps":        float(row[15]) if row[15] is not None else None,
            "target_low_price":   float(row[16]) if row[16] is not None else None,
            "target_high_price":  float(row[17]) if row[17] is not None else None,
            "book_value_per_share": float(row[18]) if row[18] is not None else None,
            "return_on_equity":     float(row[19]) if row[19] is not None else None,
            "net_profit_margin":    float(row[20]) if row[20] is not None else None,
            "sector":               row[21],
            "industry":             row[22],
        }
    except Exception as e:
        logging.error(f"get_fundamentals({ticker}) failed: {e}")
        return None
    finally:
        _put_conn(conn)


def get_newest_bar_dates(tickers: list[str]) -> dict:
    """{ticker: newest cached bar date} for tickers with any bars. {} on
    error, so a caller that skips current tickers just refreshes them all."""
    if not tickers:
        return {}
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT ticker, MAX(date) FROM price_history WHERE ticker = ANY(%s) "
                        "GROUP BY ticker", (list(tickers),))
            return {t: d for t, d in cur.fetchall() if d is not None}
    except Exception as e:
        logging.error(f"get_newest_bar_dates failed: {e}")
        return {}
    finally:
        _put_conn(conn)


def upsert_price_bars(ticker: str, bars: list[dict]) -> int:
    """
    bars: list of {date (YYYY-MM-DD str or date), open, high, low, close, volume}.
    Returns count upserted.
    """
    if not bars:
        return 0
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            _upsert_price_bars_cur(cur, ticker, bars)
        conn.commit()
        return len(bars)
    except Exception as e:
        conn.rollback()
        logging.error(f"upsert_price_bars({ticker}) failed: {e}")
        return 0
    finally:
        _put_conn(conn)


def _finite_bar(b: dict) -> bool:
    """True when the bar's open, high, low and close are all finite numbers."""
    import math
    try:
        return all(math.isfinite(float(b[c])) for c in ("open", "high", "low", "close"))
    except (KeyError, TypeError, ValueError):
        return False


def _upsert_price_bars_cur(cur, ticker: str, bars: list[dict]) -> None:
    """upsert_price_bars' insert loop on an open cursor (no commit). A bar
    with a NaN or infinite price is written only for a date with no row yet:
    Yahoo sometimes returns an empty first bar in a one-year request, and
    those replaced good stored bars about a year back (102 of them by
    2026-12-24)."""
    for b in bars:
        on_conflict = """DO UPDATE SET
                open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low,
                close=EXCLUDED.close, volume=EXCLUDED.volume""" if _finite_bar(b) else "DO NOTHING"
        cur.execute(
            f"""
            INSERT INTO price_history (ticker, date, open, high, low, close, volume)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (ticker, date) {on_conflict}
            """,
            (ticker, b["date"], b["open"], b["high"], b["low"], b["close"], b["volume"]),
        )


def rescale_and_upsert_price_bars(ticker: str, k: float, bars: list[dict], volume_k: float | None = None,
                                  check: tuple | None = None) -> dict | None:
    """In one transaction, under pg_advisory_xact_lock(hashtext('ph:' ||
    ticker)): re-read check's stored close (check = (date, close) from
    ingestion/price_history._scale_check) and abort if it is gone or changed;
    multiply open/high/low/close by k and divide volume by volume_k (default
    k; rounded) on every stored row the upsert won't overwrite, i.e. dated
    before the oldest fetched date, or on or before the newest one and not a
    fetched date; then upsert bars as upsert_price_bars does. One
    transaction, so a failed upsert can't leave the old rows rescaled under an
    unrescaled window (the next night would rescale them again). Returns
    {"rows", "first", "last", "upserted"} (rows rescaled and their date
    range), or None on a failure or an abort, with nothing changed."""
    def pos(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0
    if not bars or not pos(k):
        return None
    vk = volume_k if pos(volume_k) else k
    # A non-finite bar replaces no stored row, so that row is rescaled too.
    dates = sorted({str(b["date"])[:10] for b in bars if _finite_bar(b)})
    if not dates:
        return None
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('ph:' || %s))", (ticker,))
            if check is not None:
                cd, cc = check
                cur.execute("SELECT close FROM price_history WHERE ticker=%s AND date=%s", (ticker, cd))
                row = cur.fetchone()
                now = float(row[0]) if row and row[0] is not None else None
                if now is None or not pos(cc) or abs(now / float(cc) - 1) > 1e-9:
                    logging.warning(f"rescale_and_upsert_price_bars({ticker}): stored close on {cd} "
                                    f"changed since the check; not rescaled")
                    conn.rollback()
                    return None
            cur.execute(
                "UPDATE price_history SET open=open*%s, high=high*%s, low=low*%s, close=close*%s, "
                "volume=ROUND(volume/%s) WHERE ticker=%s AND (date < %s OR "
                "(date <= %s AND NOT (date = ANY(%s::date[])))) RETURNING date",
                (k, k, k, k, vk, ticker, dates[0], dates[-1], dates),
            )
            changed = sorted(r[0] for r in cur.fetchall())
            _upsert_price_bars_cur(cur, ticker, bars)
        conn.commit()
        return {"rows": len(changed), "first": str(changed[0]) if changed else None,
                "last": str(changed[-1]) if changed else None, "upserted": len(bars)}
    except Exception as e:
        try:
            conn.rollback()
        except Exception as e2:
            logging.error(f"rescale_and_upsert_price_bars({ticker}) rollback failed: {e2}")
        logging.error(f"rescale_and_upsert_price_bars({ticker}) failed: {e}")
        return None
    finally:
        _put_conn(conn)


# A bound on get_price_history for one block of code (price_history_bound):
# {"timeout_ms": int, "errors": [exception class names]} or None. Context-local,
# so callers outside the block, and other threads, are unchanged.
_PRICE_HISTORY_BOUND: contextvars.ContextVar = contextvars.ContextVar(
    "price_history_bound", default=None)


class price_history_bound:
    """with price_history_bound(3000) as bound: every get_price_history in
    the block runs under SET LOCAL statement_timeout (its own transaction,
    rolled back after), and each failed read's exception class is appended
    to bound["errors"] whether or not that caller is strict (a non-strict
    caller still gets []). Used by record-only paths that call functions
    which read price_history without a bound of their own."""

    def __init__(self, timeout_ms: int):
        self.state = {"timeout_ms": int(timeout_ms), "errors": []}
        self._token = None

    def __enter__(self) -> dict:
        self._token = _PRICE_HISTORY_BOUND.set(self.state)
        return self.state

    def __exit__(self, *exc) -> bool:
        _PRICE_HISTORY_BOUND.reset(self._token)
        return False


# statement_bound: a statement timeout for the reads that honour it
# (has_active_approval, get_last_broker_exit), set by a record-only caller.
# Context-local, so the route's own calls, and other threads, are unchanged.
_STATEMENT_BOUND: contextvars.ContextVar = contextvars.ContextVar(
    "statement_bound", default=None)


class statement_bound:
    """with statement_bound(1000): has_active_approval and
    get_last_broker_exit in the block run under SET LOCAL statement_timeout
    (their own transaction, rolled back after), and a failed read logs at
    WARNING marked "(gate_route shadow, bounded)" instead of ERROR. The
    timeout is per statement and server-side: it does not bound getting a
    connection from the pool, pooler queueing or a network stall, and
    get_last_broker_exit runs two statements. Outside a block they run as
    before, with no timeout, no rollback and their ERROR log."""

    def __init__(self, timeout_ms: int):
        self.timeout_ms = int(timeout_ms)
        self._token = None

    def __enter__(self) -> int:
        self._token = _STATEMENT_BOUND.set(self.timeout_ms)
        return self.timeout_ms

    def __exit__(self, *exc) -> bool:
        _STATEMENT_BOUND.reset(self._token)
        return False


def get_price_history(ticker: str, days: int = 260, strict: bool = False) -> list[dict]:
    """Returns up to `days` most recent daily bars for ticker, oldest first.
    strict: raise on a failed read instead of returning [] (which reads as
    "no history"). Inside a price_history_bound block the read has that
    statement timeout and a failure is noted on the bound."""
    bound = _PRICE_HISTORY_BOUND.get()
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if bound is not None:
                cur.execute("SET LOCAL statement_timeout = %s", (bound["timeout_ms"],))
            cur.execute(
                "SELECT date, open, high, low, close, volume FROM price_history "
                "WHERE ticker=%s ORDER BY date DESC LIMIT %s",
                (ticker, days),
            )
            rows = cur.fetchall()
        rows.reverse()
        return [
            {"date": str(r[0]), "open": float(r[1]), "high": float(r[2]),
             "low": float(r[3]), "close": float(r[4]), "volume": int(r[5])}
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_price_history({ticker}) failed: {e}")
        if bound is not None:
            bound["errors"].append(type(e).__name__)
        if strict:
            raise
        return []
    finally:
        if bound is not None:
            try:
                conn.rollback()   # ends the transaction, and the SET LOCAL with it
            except Exception:
                pass
        _put_conn(conn)


def get_price_history_bulk(tickers: list[str], days: int = 260) -> dict[str, list[dict]]:
    """
    Same as get_price_history but for many tickers in one round trip.
    `days` is the number of most-recent TRADING bars per ticker (matching
    get_price_history's semantics) — NOT a calendar-date cutoff. An earlier
    version used `date >= CURRENT_DATE - days`, which under-counts by ~30%+
    once weekends/holidays are factored in (e.g. 251 cached trading days
    span ~350 calendar days, so a 210-calendar-day cutoff returned only
    ~150 bars — silently starving the 200-bar breadth/correlation checks).

    Returns full OHLCV per bar (not just close) — added 2026-07-26 for
    agents/candidate_scanner.py, which feeds these bars into agents.scanner's
    technical/momentum scoring, and that in turn calls agents.price_action's
    swing-structure/OBV analysis needing high/low/volume. Those calls were
    already wrapped in try/except (silently degrading to a weaker fallback
    on a KeyError) so this would never have crashed -- it would just have
    quietly scored every single candidate on degraded signals forever.
    Harmless for the existing breadth caller, which only ever reads close.
    """
    if not tickers:
        return {}
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ticker, date, open, high, low, close, volume FROM (
                    SELECT ticker, date, open, high, low, close, volume,
                           ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY date DESC) AS rn
                    FROM price_history
                    WHERE ticker = ANY(%s)
                ) ranked
                WHERE rn <= %s
                ORDER BY ticker, date ASC
                """,
                (tickers, days),
            )
            rows = cur.fetchall()
        result: dict[str, list[dict]] = {}
        for ticker, d, o, h, l, c, v in rows:
            result.setdefault(ticker, []).append({
                "date": str(d), "open": float(o), "high": float(h),
                "low": float(l), "close": float(c), "volume": int(v),
            })
        return result
    except Exception as e:
        logging.error(f"get_price_history_bulk failed: {e}")
        return {}
    finally:
        _put_conn(conn)


def log_order(
    ticker: str,
    side: str,
    order_type: str,
    qty: float,
    broker_order_id: int | None = None,
    limit_price: float | None = None,
    stop_price: float | None = None,
    decision_price: float | None = None,
    approval_id: int | None = None,
    parent_order_id: int | None = None,
    status: str = "submitted",
    intent: str | None = None,
    perm_id: int | None = None,
    submitted_at=None,
    submit_price: float | None = None,
    reconcile_note: str | None = None,
    held_before_qty: float | None = None,
    written: dict | None = None,
    connect_retry: bool = True,
) -> int:
    """Logs a newly-placed order. Returns the local orders.id (-1 on failure).
    submitted_at: when the order was sent (default: now, the logging time);
    submit_price: the quote at submission, where the caller has one;
    reconcile_note: written with the row when given (AWAITING_FILL_NOTE for a
    row written before the fill wait). The missing-column fallback below
    drops it along with submitted_at and submit_price.
    held_before_qty (roadmap 04ah, migration 92): stored with the row when
    given. If only that column is missing, the row is written without it
    (no other column dropped) before the older fallbacks are tried.
    written (optional dict): written["held_before_qty"] is set True when the
    count went in with the row, False otherwise. connect_retry=False: one
    connect attempt (_writer_conn), for a row written before the fill's stop
    is placed."""
    rec = {"ticker": ticker, "side": side, "order_type": order_type, "qty": qty,
           "broker_order_id": broker_order_id, "stop_price": stop_price,
           "decision_price": decision_price, "approval_id": approval_id, "status": status,
           "intent": intent, "perm_id": perm_id, "submitted_at": submitted_at,
           "submit_price": submit_price}
    if reconcile_note is not None:
        rec["reconcile_note"] = reconcile_note
    # The default call is the one from before connect_retry existed.
    conn = (_writer_conn("log_order", rec) if connect_retry
            else _writer_conn("log_order", rec, connect_retry=False))
    if conn is None:
        return -1
    base = (broker_order_id, TRADING_ENV, ticker, side, order_type, qty, limit_price,
            stop_price, decision_price, approval_id, parent_order_id, status, intent,
            perm_id or None)
    note_col, note_val, note_args = ((", reconcile_note", ",%s", (reconcile_note[:40],))
                                     if reconcile_note is not None else ("", "", ()))
    if written is not None:
        written["held_before_qty"] = False

    def insert_full(with_held: bool) -> int:
        held_col, held_val, held_args = ((", held_before_qty", ",%s", (float(held_before_qty),))
                                         if with_held else ("", "", ()))
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO orders
                    (broker_order_id, trading_env, ticker, side, order_type, qty, limit_price,
                     stop_price, decision_price, approval_id, parent_order_id, status, intent,
                     perm_id, submitted_at, submit_price{note_col}{held_col})
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s, NOW()),%s{note_val}{held_val})
                RETURNING id
                """,
                base + (submitted_at, submit_price) + note_args + held_args,
            )
            return cur.fetchone()[0]
    try:
        try:
            if held_before_qty is None:
                order_id = insert_full(False)
            else:
                try:
                    order_id = insert_full(True)
                    if written is not None:
                        written["held_before_qty"] = True
                except psycopg2.errors.UndefinedColumn as e:
                    if not _is_missing_column(e, "held_before_qty"):
                        raise
                    # Migration 92 not applied yet: the same row without the count.
                    conn.rollback()
                    order_id = insert_full(False)
        except psycopg2.errors.UndefinedColumn:
            # Migration 75 not applied yet: keep the order row without them,
            # but with its reconcile_note (migration 76) where that column
            # exists: without awaiting_fill an early row is never adopted.
            conn.rollback()
            order_id = None
            if note_col:
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO orders
                                (broker_order_id, trading_env, ticker, side, order_type, qty,
                                 limit_price, stop_price, decision_price, approval_id,
                                 parent_order_id, status, intent, perm_id, reconcile_note)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                            RETURNING id
                            """,
                            base + note_args,
                        )
                        order_id = cur.fetchone()[0]
                except psycopg2.errors.UndefinedColumn:
                    conn.rollback()
            if order_id is None:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO orders
                            (broker_order_id, trading_env, ticker, side, order_type, qty, limit_price,
                             stop_price, decision_price, approval_id, parent_order_id, status, intent, perm_id)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        RETURNING id
                        """,
                        base,
                    )
                    order_id = cur.fetchone()[0]
            logging.warning(f"log_order: {ticker} stored without submitted_at/submit_price "
                            f"(migration 75 pending)")
        conn.commit()
        return order_id
    except Exception as e:
        _rollback_quietly(conn)
        _record_write_failure("log_order", e, rec)
        return -1
    finally:
        _put_conn(conn)


def compute_slippage_pct(decision_price: float | None, fill_price: float | None,
                         side: str) -> float | None:
    """
    Pure function, no DB access — kept separate from update_order_fill so it
    can be unit-tested without a database connection.
    Positive slippage = paid more than the decision-time price (BUY) or
    received less than it (SELL) — i.e. slippage is always "cost" signed.

    Units: the return value is a FRACTION (0.013 means 1.3%), not a percent,
    despite the name. orders.slippage_pct stores it as is; the column keeps
    its name so existing readers and exports don't break. Multiply by 100
    to show a percent.
    """
    if not decision_price or not fill_price:
        return None
    raw = (fill_price - decision_price) / decision_price
    return raw if side == "BUY" else -raw


# The note on an orders row written before place_market_order's fill wait.
# Every outcome of the wait replaces or clears it (update_order_fill,
# finish_submitted_order, set_order_reconcile_note), so a row still
# 'submitted' with it well after the wait belongs to a worker that died
# during the wait: adopt_orphaned_submitted_orders hands it to reconcile.
AWAITING_FILL_NOTE = "awaiting_fill"
ORPHANED_FILL_WAIT_NOTE = "orphaned_in_fill_wait"
# Set with the fill mark after the wait, cleared once the trade row is
# written: a filled row that keeps it belongs to a worker that stopped in
# between, and reconcile books (or finds) its trade row.
TRADE_PENDING_NOTE = "trade_pending"
TRADE_BOOKED_BY_RECONCILE_NOTE = "trade_booked_by_reconcile"
# trade_pending, but the execution path's trade-row transaction failed and it
# then finished its stop and outcome work: reconcile books only the trade row.
TRADE_PENDING_STOP_DONE_NOTE = "trade_pending_stop_done"
TRADE_PENDING_NOTES = (TRADE_PENDING_NOTE, TRADE_PENDING_STOP_DONE_NOTE)


def set_order_reconcile_note(order_id: int, note: str) -> bool:
    """Sets orders.reconcile_note on one row if it has none (or only the
    AWAITING_FILL_NOTE placeholder). A record-keeping note only: status and
    fill columns are left alone. True if set."""
    if not order_id or order_id < 0:
        return False
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE orders SET reconcile_note=%s WHERE id=%s AND "
                        "(reconcile_note IS NULL OR reconcile_note=%s)",
                        (note[:40], order_id, AWAITING_FILL_NOTE))
            n = cur.rowcount
        conn.commit()
        return n > 0
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"set_order_reconcile_note failed: {e}")
        return False
    finally:
        _put_conn(conn)


def finish_submitted_order(order_id: int, status: str, perm_id: int | None = None) -> bool:
    """Moves a row written before the fill wait from 'submitted' to status
    ('unconfirmed', or 'cancelled' for an order the broker reported dead
    with no fill), clears AWAITING_FILL_NOTE and fills a NULL perm_id. Only
    while the row is still 'submitted'. True if it changed; False if not or
    on error (the note then stays, so reconcile adopts the row later)."""
    if not order_id or order_id < 0:
        return False
    conn = None
    try:
        conn = _get_conn()   # inside the try: a pool error is a False, never a raise
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE orders SET status=%s, perm_id=COALESCE(perm_id, %s), "
                "reconcile_note=NULLIF(reconcile_note, %s), updated_at=NOW() "
                "WHERE id=%s AND status='submitted'",
                (status, perm_id or None, AWAITING_FILL_NOTE, order_id),
            )
            n = cur.rowcount
        conn.commit()
        return n > 0
    except Exception as e:
        if conn is not None:
            _rollback_quietly(conn)
        logging.error(f"finish_submitted_order failed: {e}")
        return False
    finally:
        if conn is not None:
            _put_conn(conn)


def adopt_orphaned_submitted_orders(min_age_minutes: int = 10) -> list[dict] | None:
    """Rows still 'submitted' with AWAITING_FILL_NOTE min_age_minutes after
    they were written: the worker died during the fill wait (or every
    outcome write failed), so nothing recorded a fill or 'unconfirmed'. Sets
    them 'unconfirmed' with ORPHANED_FILL_WAIT_NOTE in this env, so the same
    reconcile run finds a late fill (or a cancel) the usual way. The update
    is guarded on the note, so a row is adopted once. Returns the adopted
    rows (id, ticker, side, broker_order_id), or None on error."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE orders SET status='unconfirmed', reconcile_note=%s, updated_at=NOW() "
                "WHERE status='submitted' AND reconcile_note=%s AND trading_env=%s "
                "AND created_at < NOW() - make_interval(mins => %s) "
                "RETURNING id, ticker, side, broker_order_id",
                (ORPHANED_FILL_WAIT_NOTE, AWAITING_FILL_NOTE, TRADING_ENV, min_age_minutes),
            )
            rows = cur.fetchall()
        conn.commit()
        return [{"id": r[0], "ticker": r[1], "side": r[2], "broker_order_id": r[3]} for r in rows]
    except Exception as e:
        if conn is not None:
            _rollback_quietly(conn)
        logging.error(f"adopt_orphaned_submitted_orders failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


# Reasons of trades rows that are never the execution path's own row for an
# order: backstop, profit-target and stale-stop sells, and reconcile's own
# late-fill bookings.
_NOT_EXECUTION_TRADE_REASONS = ("Backstop%", "Profit target%", "Reconciled exit%",
                                "%Late-fill reconciled%", "Partial exit%")


# trade_logged_near's window: from TRADE_MATCH_BEFORE_S before the order row
# up to the next same-ticker/side order row, capped at TRADE_MATCH_CAP_MINUTES.
# The cap must stay above the adoption and trade_pending recovery ages (both
# 10 min), so any trade row the execution path could still write before
# reconcile acts is inside it.
TRADE_MATCH_BEFORE_S = 5
TRADE_MATCH_CAP_MINUTES = 20


def trade_logged_near(ticker: str, side: str, around, intent: str | None = None,
                      order_id: int | None = None) -> float:
    """The summed quantity of the trades rows the execution path could have
    written for one market order: same ticker, side and env, with that path's
    reason (0.0 if none). Used before booking a fill on an order row whose
    trade row may already exist (adopted from its fill wait, or left
    trade_pending). Raises on error, so the caller waits rather than books
    twice.

    Window: timestamp >= around - TRADE_MATCH_BEFORE_S and < the earlier of
    around + TRADE_MATCH_CAP_MINUTES and the created_at of the next orders
    row (higher id) for the same ticker, side and env (order_id is this
    order's row). The execution path's trade row has no fixed bound after the
    order row (a fill with no price waits on ibkr.get_latest_price, which can
    take minutes on a reconnect, and the DB calls have no timeouts), but it
    can't come after the next same-side order, and reconcile only acts after
    10 min, inside the cap. around is the order row's created_at; both share
    the DB clock, so TRADE_MATCH_BEFORE_S only absorbs rounding.

    Reason: execute_approved writes "<intent> <trigger label> (conviction=N/10)"
    (intent is the approval action), so an approval order matches that prefix
    only. A manual order's reason is the caller's text, so it matches any
    reason except an approval-style one and _NOT_EXECUTION_TRADE_REASONS."""
    cap = "%s + make_interval(mins => %s)"
    sql = ("SELECT COALESCE(SUM(quantity), 0) FROM trades WHERE symbol=%s AND side=%s "
           "AND trading_env=%s AND timestamp >= %s - make_interval(secs => %s) ")
    params = [ticker, side, TRADING_ENV, around, TRADE_MATCH_BEFORE_S]
    if order_id is not None:
        sql += (f"AND timestamp < LEAST(COALESCE((SELECT MIN(o.created_at) FROM orders o "
                f"WHERE o.ticker=%s AND o.side=%s AND o.trading_env=%s AND o.id > %s), {cap}), "
                f"{cap}) ")
        params += [ticker, side, TRADING_ENV, order_id, around, TRADE_MATCH_CAP_MINUTES,
                   around, TRADE_MATCH_CAP_MINUTES]
    else:
        sql += f"AND timestamp < {cap} "
        params += [around, TRADE_MATCH_CAP_MINUTES]
    for pattern in _NOT_EXECUTION_TRADE_REASONS:
        sql += "AND COALESCE(reason, '') NOT LIKE %s "
        params.append(pattern)
    if intent and not intent.upper().startswith("MANUAL"):
        sql += "AND COALESCE(reason, '') LIKE %s"
        params.append(intent.replace("%", r"\%").replace("_", r"\_") + " % (conviction=%")
    else:
        sql += "AND COALESCE(reason, '') NOT LIKE %s"
        params.append("%(conviction=%/10)%")
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            r = cur.fetchone()
            return float(r[0]) if r and r[0] is not None else 0.0
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"trade_logged_near({ticker}) failed: {e}")
        raise
    finally:
        _put_conn(conn)


def claim_trade_pending(order_id: int, note: str | None,
                        expect_note: str = TRADE_PENDING_NOTE) -> int | None:
    """Replace TRADE_PENDING_NOTE on one row with note (None clears it),
    only while the row still has it. Returns the rows changed (1: this
    caller owns what comes next; 0: someone else got there first) or None on
    error. Never raises."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("UPDATE orders SET reconcile_note=%s, updated_at=NOW() "
                        "WHERE id=%s AND reconcile_note=%s",
                        (note, order_id, expect_note))
            n = cur.rowcount
        conn.commit()
        return n
    except Exception as e:
        if conn is not None:
            _rollback_quietly(conn)
        logging.error(f"claim_trade_pending({order_id}) failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def claim_and_log_trade(order_id: int, note: str | None, symbol: str, side: str,
                        quantity: float, price: float, reason: str,
                        price_source: str | None = None,
                        expect_note: str = TRADE_PENDING_NOTE,
                        order_row_id: int | None = None,
                        connect_retry: bool = True) -> bool | None:
    """Claim a trade_pending order row and write its trades row in ONE
    transaction on one connection: replace TRADE_PENDING_NOTE with note
    (None clears it) only while the row has it, then insert the trade row
    (the same columns, price rule and order_row_id handling as log_trade),
    then commit. order_row_id: written to trades.order_row_id when given
    (callers pass order_id); a missing column (migration 78 pending) keeps
    the claim and writes the row without it.
    - True: both written.
    - False: the row no longer had the note (someone else claimed it);
      rolled back, nothing written.
    - None: an error; rolled back, nothing written and NOT spilled, so the
      note stays and reconcile books the trade later.
    The UPDATE's row lock makes a concurrent claim wait for this commit and
    then match no row, so the trade row is written once. Never raises.
    connect_retry=False: one connect attempt (a failure is None, as after
    the retries), for a claim before the fill's stop is placed."""
    import math
    try:
        ok = float(price) > 0 and math.isfinite(float(price))
    except (TypeError, ValueError):
        ok = False
    if not ok:
        price, price_source = None, "none"
    conn = None
    try:
        conn = (_connect_with_retry("claim_and_log_trade") if connect_retry
                else _get_conn())
        with conn.cursor() as cur:
            cur.execute("UPDATE orders SET reconcile_note=%s, updated_at=NOW() "
                        "WHERE id=%s AND reconcile_note=%s",
                        (note, order_id, expect_note))
            if cur.rowcount != 1:
                conn.rollback()
                return False
            _insert_trade_row(cur, "claim_and_log_trade", symbol, side, quantity, price,
                              reason, price_source, order_row_id)
        conn.commit()
        return True
    except Exception as e:
        if conn is not None:
            _rollback_quietly(conn)
        logging.error(f"claim_and_log_trade({order_id}, {symbol}) failed, rolled back: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def order_reconcile_note(order_id: int) -> str | None:
    """One orders row's reconcile_note (None if none or no row). Raises on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT reconcile_note FROM orders WHERE id=%s", (order_id,))
            r = cur.fetchone()
        return r[0] if r else None
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"order_reconcile_note({order_id}) failed: {e}")
        raise
    finally:
        _put_conn(conn)


def position_stop_written(ticker: str) -> dict | None:
    """The write-once fields of the ticker's stop record in this env
    (updated_at, entry_price, stop_method, thesis_bucket, conviction), or
    None when there is no record. Raises on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT updated_at, entry_price, stop_method, thesis_bucket, conviction "
                        "FROM position_stops WHERE ticker=%s AND trading_env=%s",
                        (ticker, TRADING_ENV))
            r = cur.fetchone()
        if not r:
            return None
        return {"updated_at": r[0], "entry_price": float(r[1]) if r[1] is not None else None,
                "stop_method": r[2], "thesis_bucket": r[3], "conviction": r[4]}
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"position_stop_written({ticker}) failed: {e}")
        raise
    finally:
        _put_conn(conn)


def get_stale_trade_pending_orders(min_age_minutes: int = 10) -> list[dict]:
    """filled/partial rows in this env still carrying TRADE_PENDING_NOTE or
    TRADE_PENDING_STOP_DONE_NOTE min_age_minutes after they were written.
    Raises on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            def select(with_source: bool):
                cur.execute(
                    "SELECT id, ticker, side, qty, broker_order_id, decision_price, approval_id, "
                    "intent, stop_price, created_at, filled_qty, fill_price, perm_id, filled_at, status, "
                    + ("reconcile_note, filled_at_source " if with_source else "reconcile_note ")
                    + "FROM orders WHERE status IN ('filled', 'partial') AND reconcile_note IN (%s, %s) "
                    "AND trading_env=%s AND created_at < NOW() - make_interval(mins => %s) "
                    "ORDER BY created_at",
                    (TRADE_PENDING_NOTE, TRADE_PENDING_STOP_DONE_NOTE, TRADING_ENV, min_age_minutes),
                )
            try:
                select(True)
            except Exception as e:
                if not _is_missing_column(e, "filled_at_source"):
                    raise
                conn.rollback()
                select(False)
            rows = cur.fetchall()
        keys = ("id", "ticker", "side", "qty", "broker_order_id", "decision_price", "approval_id",
                "intent", "stop_price", "created_at", "filled_qty", "fill_price", "perm_id",
                "filled_at", "status", "reconcile_note", "filled_at_source")
        out = []
        for r in rows:
            d = dict(zip(keys, r))
            for k in ("qty", "decision_price", "stop_price", "filled_qty", "fill_price"):
                d[k] = float(d[k]) if d[k] is not None else None
            out.append(d)
        return out
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"get_stale_trade_pending_orders failed: {e}")
        raise
    finally:
        _put_conn(conn)


def find_awaiting_order_row(ticker: str, side: str, broker_order_id: int) -> int | None:
    """The id of an orders row in this env still 'submitted' with
    AWAITING_FILL_NOTE for this ticker, side and broker order id, written in
    the last 10 minutes, or None. Checked before the after-the-wait fallback insert:
    the early INSERT can commit while the client sees an error, and a second
    row for the same order would be booked twice. broker_order_id alone is
    not unique (IB order ids are per-client sequences and repeat across
    accounts and sessions), so env, ticker, side, the awaiting state and the
    10-minute window (the fallback runs within ~3 min of the write) all have
    to match: an older or unrelated row is never reused. Raises on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM orders WHERE trading_env=%s AND ticker=%s AND side=%s "
                "AND broker_order_id=%s AND status='submitted' AND reconcile_note=%s "
                "AND created_at > NOW() - INTERVAL '10 minutes' ORDER BY id DESC LIMIT 1",
                (TRADING_ENV, ticker, side, broker_order_id, AWAITING_FILL_NOTE),
            )
            r = cur.fetchone()
            return int(r[0]) if r else None
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"find_awaiting_order_row({ticker}) failed: {e}")
        raise
    finally:
        _put_conn(conn)


def awaiting_fill_sell_tickers() -> set[str]:
    """Tickers with a SELL row in this env still 'submitted' with
    AWAITING_FILL_NOTE: in its fill wait, or orphaned and not adopted yet.
    Only the last day: adoption clears these within minutes, so an older one
    means adoption isn't running, and it must not hold stale-stop cleanup
    back forever; it is logged instead. Raises on error (unknown is not "none")."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT ticker, created_at > NOW() - interval '1 day' FROM orders "
                        "WHERE side='SELL' AND status='submitted' "
                        "AND reconcile_note=%s AND trading_env=%s",
                        (AWAITING_FILL_NOTE, TRADING_ENV))
            rows = cur.fetchall()
        old = sorted({r[0] for r in rows if not r[1]})
        if old:
            logging.warning(f"awaiting_fill SELL rows older than a day, not adopted: {old}")
        return {r[0] for r in rows if r[1]}
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"awaiting_fill_sell_tickers failed: {e}")
        raise
    finally:
        _put_conn(conn)


def trade_pending_sell_tickers() -> set[str]:
    """Tickers with a filled/partial SELL row in this env from the last day
    whose trade row is not confirmed yet (TRADE_PENDING_NOTES): reconcile's
    recovery books it, so stale-stop cleanup must wait. Raises on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT ticker FROM orders WHERE side='SELL' "
                        "AND status IN ('filled', 'partial') AND reconcile_note IN (%s, %s) "
                        "AND trading_env=%s AND created_at > NOW() - interval '1 day'",
                        (*TRADE_PENDING_NOTES, TRADING_ENV))
            return {r[0] for r in cur.fetchall()}
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"trade_pending_sell_tickers failed: {e}")
        raise
    finally:
        _put_conn(conn)


STALE_SUBMITTED_NOTE = "unconfirmed_stale_submitted"


def mark_stale_submitted_orders(min_age_hours: int = 6) -> int | None:
    """Notes orders still 'submitted' min_age_hours after they were sent:
    nothing recorded a fill or a final state for them (a priceless fill, a
    failed fill write, an assumed bracket fill). Sets reconcile_note only,
    never status, in every env, with no broker call. Returns how many rows
    were noted, or None on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE orders SET reconcile_note=%s WHERE status='submitted' AND reconcile_note IS NULL "
                "AND COALESCE(submitted_at, created_at) < NOW() - make_interval(hours => %s)",
                (STALE_SUBMITTED_NOTE, min_age_hours),
            )
            n = cur.rowcount
        conn.commit()
        return n
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"mark_stale_submitted_orders failed: {e}")
        return None
    finally:
        _put_conn(conn)


def set_order_perm_id(order_id: int, perm_id: int) -> bool:
    """Backfills a NULL orders.perm_id (professor M127). True if set."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE orders SET perm_id=%s WHERE id=%s AND perm_id IS NULL", (perm_id, order_id))
            n = cur.rowcount
        conn.commit()
        return n > 0
    except Exception as e:
        conn.rollback()
        logging.error(f"set_order_perm_id failed: {e}")
        return False
    finally:
        _put_conn(conn)


def mark_order_cancelled(order_id: int, expect_filled_qty: float) -> bool:
    """Marks an unconfirmed/partial orders row 'cancelled' once the broker
    reports it done with exactly the recorded fill (professor M127). Applies
    only while the row still has expect_filled_qty. True if it changed."""
    conn = _connect_with_retry("mark_order_cancelled", retry_timeouts=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE orders SET status='cancelled', updated_at=NOW() WHERE id=%s "
                "AND status IN ('unconfirmed', 'partial') AND ABS(COALESCE(filled_qty, 0) - %s) < 0.0001",
                (order_id, expect_filled_qty),
            )
            n = cur.rowcount
        conn.commit()
        return n > 0
    except Exception as e:
        conn.rollback()
        logging.error(f"mark_order_cancelled failed: {e}")
        return False
    finally:
        _put_conn(conn)


_missing_column_warned: set = set()


def _is_missing_column(e: Exception, column: str) -> bool:
    """True when e is Postgres's UndefinedColumn for column (its migration
    not applied yet), warning once per process per column. Matched on the
    server's primary message (str(e) when there is no diag) as a whole
    identifier, so "filled_at" doesn't match a missing "filled_at_source";
    quoted ("col") and table-qualified (orders.col) forms both match."""
    if not isinstance(e, psycopg2.errors.UndefinedColumn):
        return False
    try:
        text = getattr(getattr(e, "diag", None), "message_primary", None) or str(e)
    except Exception:
        text = str(e)
    if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", text or ""):
        return False
    if column not in _missing_column_warned:
        _missing_column_warned.add(column)
        logging.warning(f"column {column} is missing (migration pending); "
                        f"rows are written and read without it")
    return True


def set_order_held_before(order_row_id: int, qty: float) -> bool:
    """Store a BUY order's held count before it went out on its orders row
    (migration 92). False when not written (no row, a missing column, a DB
    error). Never raises."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            # Short bound: it runs on order and stop paths (roadmap 04ah).
            cur.execute("SET LOCAL statement_timeout = 3000")
            cur.execute("UPDATE orders SET held_before_qty = %s WHERE id = %s AND trading_env = %s",
                        (float(qty), int(order_row_id), TRADING_ENV))
            n = cur.rowcount
        conn.commit()
        return n > 0
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        if not _is_missing_column(e, "held_before_qty"):
            logging.error(f"set_order_held_before({order_row_id}) failed: {e}")
        return False
    finally:
        if conn is not None:
            _put_conn(conn)


def count_other_buy_orders_since(ticker: str, since, exclude_id: int) -> int | None:
    """BUY orders rows for ticker (this env), other than exclude_id, whose
    shares could read as held before this order: created or filled at or
    after since, or still working (submitted, unconfirmed or partial: an
    earlier BUY that fills afterwards), except a cancelled or rejected one
    with nothing filled. None on a failed read (the caller treats that as
    "unknown"). Roadmap 04ah. Never raises."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 3000")
            cur.execute(
                "SELECT count(*) FROM orders WHERE ticker = %s AND side = 'BUY' "
                "AND trading_env = %s AND id <> %s "
                "AND (created_at >= %s OR filled_at >= %s "
                "     OR status IN ('submitted', 'unconfirmed', 'partial')) "
                "AND NOT (status IN ('cancelled', 'rejected') AND COALESCE(filled_qty, 0) = 0)",
                (ticker, TRADING_ENV, int(exclude_id), since, since))
            n = cur.fetchone()[0]
        conn.rollback()
        return int(n)
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        logging.error(f"count_other_buy_orders_since({ticker}) failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_order_held_before(order_row_id: int) -> float | None:
    """The held count stored by set_order_held_before, or None: not stored
    (an older order, a failed write), a missing column, or a failed read.
    None means "unknown", and the caller keeps today's behaviour. Never
    raises."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            # Short bound: it runs on order and stop paths (roadmap 04ah).
            cur.execute("SET LOCAL statement_timeout = 3000")
            cur.execute("SELECT held_before_qty FROM orders WHERE id = %s AND trading_env = %s",
                        (int(order_row_id), TRADING_ENV))
            row = cur.fetchone()
        conn.rollback()
        return float(row[0]) if row and row[0] is not None else None
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        if not _is_missing_column(e, "held_before_qty"):
            logging.error(f"get_order_held_before({order_row_id}) failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def update_order_fill(order_id: int, fill_price: float, filled_qty: float, status: str,
                      expect_filled_qty: float | None = None, filled_at=None,
                      filled_at_source: str | None = None,
                      fill_time_complete: bool | None = None,
                      connect_retry: bool = True, stamp_out: dict | None = None) -> bool:
    """Records the fill and computes slippage_pct vs decision_price if one was logged.
    connect_retry=False: one connect attempt, for a fill write before a stop
    placement (_stop_writer_conn).
    Returns False if the write failed (reconcile relies on it, professor M51).
    With expect_filled_qty, the update applies only while the row is still
    unconfirmed/partial with that filled_qty, and returns False if another
    run got there first (audit 22:53, A2253-5). fill_time_complete: see
    _stamp_order_fill_complete; stamp_out: see _write_order_fill."""
    n = _write_order_fill(order_id, fill_price, filled_qty, status,
                          expect_filled_qty=expect_filled_qty, filled_at=filled_at,
                          filled_at_source=filled_at_source,
                          fill_time_complete=fill_time_complete,
                          connect_retry=connect_retry, stamp_out=stamp_out)
    if n is None:
        return False
    return expect_filled_qty is None or n > 0


def mark_submitted_order_fill(order_id: int, fill_price: float, filled_qty: float, status: str,
                              filled_at=None, filled_at_source: str | None = None,
                              fill_time_complete: bool | None = None,
                              connect_retry: bool = True,
                              stamp_out: dict | None = None) -> int | None:
    """update_order_fill for a row written before the fill wait, applied only
    while it is still 'submitted'. Returns the rows updated: 0 means the row
    has moved on (reconcile adopted it from its fill wait and may have booked
    the fill), None means the write failed."""
    return _write_order_fill(order_id, fill_price, filled_qty, status,
                             filled_at=filled_at, filled_at_source=filled_at_source,
                             only_if_submitted=True,
                             note=TRADE_PENDING_NOTE,
                             fill_time_complete=fill_time_complete,
                             writer="mark_submitted_order_fill",
                             connect_retry=connect_retry, stamp_out=stamp_out)


def _write_order_fill(order_id: int, fill_price: float, filled_qty: float, status: str,
                      expect_filled_qty: float | None = None, filled_at=None,
                      only_if_submitted: bool = False, note: str | None = None,
                      filled_at_source: str | None = None,
                      fill_time_complete: bool | None = None,
                      writer: str = "update_order_fill",
                      connect_retry: bool = True,
                      stamp_out: dict | None = None) -> int | None:
    """The fill UPDATE behind update_order_fill and mark_submitted_order_fill.
    writer: the name a retried connect logs under; connect_retry: see
    _stop_writer_conn.
    Rows updated, or None on error. Never raises. After a write that updated
    the row, _stamp_order_fill_complete sets the completeness stamp in its
    own transaction, so it can't touch the fill. stamp_out (a dict): that
    stamp is not written here; its arguments go into the dict instead
    (order_id, complete, reset, and the filled_qty this write recorded),
    only when it would have written a statement, for the caller to write
    later with write_deferred_fill_stamp (config.FILL_STAMP_AFTER_STOP:
    after the stop)."""
    conn = None
    try:
        conn = _stop_writer_conn(writer, connect_retry)   # inside the try: a pool error is a False, never a raise
        with conn.cursor() as cur:
            cur.execute("SELECT decision_price, side FROM orders WHERE id=%s", (order_id,))
            row = cur.fetchone()
            slippage_pct = None
            if row:
                decision_price = float(row[0]) if row[0] else None
                slippage_pct = compute_slippage_pct(decision_price, fill_price, row[1])

            # Clears AWAITING_FILL_NOTE with the fill, so a filled row is
            # never adopted as orphaned (adopt_orphaned_submitted_orders).
            if note is None:
                note_sql, note_arg = "reconcile_note=NULLIF(reconcile_note, %s)", AWAITING_FILL_NOTE
            else:   # replaces the note in the same write (TRADE_PENDING_NOTE at the mark)
                note_sql, note_arg = "reconcile_note=%s", note
            def statement(with_source: bool):
                # The source moves only with a new filled_at, so the two agree.
                src_sql = ("filled_at_source=CASE WHEN %s IS NULL THEN filled_at_source "
                           "ELSE %s END, " if with_source else "")
                sql = ("UPDATE orders SET fill_price=%s, filled_qty=%s, status=%s, slippage_pct=%s, "
                       f"filled_at=COALESCE(%s, filled_at), {src_sql}"
                       f"{note_sql}, updated_at=NOW() WHERE id=%s")
                params = ([fill_price, filled_qty, status, slippage_pct, filled_at]
                          + ([filled_at, filled_at_source] if with_source else [])
                          + [note_arg, order_id])
                if expect_filled_qty is not None:
                    sql += (" AND status IN ('unconfirmed', 'partial') "
                            "AND ABS(COALESCE(filled_qty, 0) - %s) < 0.0001")
                    params.append(expect_filled_qty)
                if only_if_submitted:
                    sql += " AND status='submitted'"
                return sql, params

            try:
                cur.execute(*statement(True))
            except Exception as e:
                if not _is_missing_column(e, "filled_at_source"):
                    raise
                # Migration 80 pending: the fill itself must still land.
                conn.rollback()
                cur.execute(*statement(False))
            updated = cur.rowcount
        conn.commit()
        if updated:
            # Only a write with expect_filled_qty (reconcile, on an unconfirmed
            # or partial row) can land on a row that already carries a stamp:
            # the immediate paths' first write finds it 'submitted'. So the
            # reset (complete None) runs only there, and a first fill write
            # with no stamp adds no statement before the stop.
            reset = expect_filled_qty is not None
            # A deferred stamp is guarded on this filled_qty
            # (write_deferred_fill_stamp). That holds because every write of
            # filled_at (this UPDATE) also writes filled_qty.
            if stamp_out is None:
                _stamp_order_fill_complete(conn, order_id, fill_time_complete, filled_at,
                                           reset=reset)
            elif fill_time_complete is not None or reset:
                stamp_out.update(order_id=order_id, complete=fill_time_complete, reset=reset,
                                 filled_qty=filled_qty)
        return updated
    except Exception as e:
        if conn is not None:
            _rollback_quietly(conn)
        logging.error(f"update_order_fill failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def _stamp_order_fill_complete(conn, order_id: int, complete: bool | None, filled_at,
                               reset: bool = True, if_filled_qty: float | None = None) -> int | None:
    """orders.fill_time_complete (migration 93, m141) after a fill write that
    updated the row. complete True/False (from ibkr.place_market_order's
    result) is stored as given. With complete None and reset, the write came
    from a path that doesn't stamp (reconcile), and it may have added shares
    or a time the stamp didn't see, so a stamp left by an earlier write is
    reset to NULL (a no-op on a row without one); without reset nothing is
    written. Its own short transaction after the fill's commit; a missing
    column (migration pending) is skipped with one warning per process.
    filled_at is unused (kept for the callers' signature). if_filled_qty
    (a deferred stamp, write_deferred_fill_stamp): the UPDATE applies only
    while the row still records that filled_qty, so a reconcile write that
    landed after the fill write (and reset a stamp that wasn't there yet)
    isn't overridden. Returns the UPDATE's rowcount once committed, None when
    nothing was written or the write failed (the inline caller ignores it).
    Log-only; never raises."""
    if complete is None and not reset:
        return None
    guard, guard_args = "", ()
    if if_filled_qty is not None:
        guard, guard_args = " AND ABS(COALESCE(filled_qty, 0) - %s) < 0.0001", (if_filled_qty,)
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 3000")
            if complete is not None:
                cur.execute("UPDATE orders SET fill_time_complete = %s WHERE id = %s" + guard,
                            (bool(complete), order_id) + guard_args)
            else:
                cur.execute("UPDATE orders SET fill_time_complete = NULL "
                            "WHERE id = %s AND fill_time_complete IS NOT NULL" + guard,
                            (order_id,) + guard_args)
            rows = cur.rowcount
        conn.commit()
        return rows
    except Exception as e:
        _rollback_quietly(conn)
        if not _is_missing_column(e, "fill_time_complete"):
            logging.warning(f"fill_time_complete stamp for order row {order_id} failed: {e}")
        return None


def write_deferred_fill_stamp(order_id: int, complete: bool | None, filled_qty: float,
                              reset: bool = False) -> None:
    """_stamp_order_fill_complete on its own connection, for a stamp a fill
    write handed back through stamp_out (written after the stop,
    config.FILL_STAMP_AFTER_STOP): the same value and row, applied only while
    the row still records the fill write's filled_qty (if_filled_qty: a
    reconcile write in between reset the stamp, so it stays NULL, as when
    the stamp came first). One connect attempt, no retry and no backoff
    sleep. It isn't always fast: _get_conn's pool check (its once-a-minute
    probe) and a fresh getconn can each take up to connect_timeout (10 s), so
    the worst case is about 20 s plus the 3 s statement timeout, under the
    ticker lock, after the stop work. A value the guard kept off the row (0
    rows) is logged at INFO; a reset that found no stamp also matches 0 rows,
    so it isn't. Log-only; never raises."""
    conn = None
    try:
        conn = _get_conn()
        rows = _stamp_order_fill_complete(conn, order_id, complete, None, reset=reset,
                                          if_filled_qty=filled_qty)
        if rows == 0 and complete is not None:
            logging.info(f"deferred fill stamp skipped: filled_qty moved (order row {order_id})")
    except Exception as e:
        logging.warning(f"fill_time_complete stamp for order row {order_id} failed: {e}")
    finally:
        if conn is not None:
            _put_conn(conn)


def recorded_sell_order_ids(ticker: str, max_age_hours: int = 24) -> tuple[set[int], set[int]] | None:
    """The SELL orders logged for this ticker in this env (market/bracket
    orders; stops aren't logged here), as (order_ids, perm_ids). Their fills
    are recorded by the execution or late-fill paths, so a symbol-wide
    execution lookup must leave them out (professor M122). A row with a
    perm_id is matched on it alone, since orderIds collide across clientIds
    (professor m102); order_ids holds only the rows that have no perm_id.
    None on error, so the caller can wait rather than blend those fills back
    in."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT broker_order_id, perm_id FROM orders WHERE ticker=%s AND side='SELL' "
                "AND trading_env=%s AND (broker_order_id IS NOT NULL OR perm_id IS NOT NULL) "
                "AND created_at > NOW() - make_interval(hours => %s)",
                (ticker, TRADING_ENV, max_age_hours),
            )
            order_ids, perm_ids = set(), set()
            for oid, perm in cur.fetchall():
                if perm is not None:
                    perm_ids.add(int(perm))
                else:
                    order_ids.add(int(oid))
            return order_ids, perm_ids
    except Exception as e:
        logging.error(f"recorded_sell_order_ids({ticker}) failed: {e}")
        return None
    finally:
        _put_conn(conn)


def last_buy_fill_at(ticker: str):
    """The newest filled_at of a filled or part-filled BUY order row for this
    ticker in this env (aware datetime), None when there is none or the read
    failed (a 3 s statement bound). A BUY still waiting for its fill has no
    filled_at yet, so it isn't counted. Record only:
    tasks._record_trim_fresh_check's minutes since the last BUY fill. Never
    raises."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 3000")
            cur.execute(
                "SELECT max(filled_at) FROM orders WHERE ticker=%s AND side='BUY' "
                "AND status IN ('filled', 'partial') AND trading_env=%s",
                (ticker, TRADING_ENV),
            )
            row = cur.fetchone()
        conn.rollback()
        return row[0] if row else None
    except Exception as e:
        logging.warning(f"last_buy_fill_at({ticker}) failed: {e}")
        if conn is not None:
            _rollback_quietly(conn)
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def get_unconfirmed_orders(max_age_hours: int = 24) -> list[dict]:
    """Orders logged with status='unconfirmed' (no fill seen within
    place_market_order's wait window) in the last max_age_hours. Feeds
    tasks.reconcile_unconfirmed_orders -- see get_fill_for_order's docstring
    in ibkr.py for the incident (CRWD 2026-07-28) that motivated checking
    these against the broker's own execution record instead of assuming
    "unconfirmed" means "never filled".

    Scoped to trading_env -- broker_order_id is NOT globally unique across
    accounts (paper and live can each independently produce the same id
    for two unrelated orders), so an unscoped read here could look up a
    stale paper order's fill status against whichever broker is currently
    connected and get a nonsensical or wrong-order match.

    Also returns 'partial' orders (some shares reconciled, the rest may still
    fill) with the filled_qty/fill_price already recorded (professor M-4)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, ticker, side, qty, broker_order_id, decision_price, approval_id, "
                "intent, stop_price, created_at, filled_qty, fill_price, perm_id, reconcile_note "
                "FROM orders WHERE status IN ('unconfirmed', 'partial') AND broker_order_id IS NOT NULL "
                "AND trading_env=%s "
                "AND created_at > NOW() - INTERVAL '%s hours' ORDER BY created_at",
                (TRADING_ENV, max_age_hours),
            )
            rows = cur.fetchall()
        return [
            {
                "id": r[0], "ticker": r[1], "side": r[2],
                "qty": float(r[3]) if r[3] is not None else None,
                "broker_order_id": r[4], "decision_price": float(r[5]) if r[5] is not None else None,
                "approval_id": r[6], "intent": r[7],
                "stop_price": float(r[8]) if r[8] is not None else None,
                "created_at": r[9],
                "filled_qty": float(r[10]) if r[10] is not None else 0.0,
                "fill_price": float(r[11]) if r[11] is not None else None,
                "perm_id": r[12],
                "reconcile_note": r[13] if len(r) > 13 else None,
            }
            for r in rows
        ]
    except Exception as e:
        # Raise, not []: both callers must tell "none pending" from "unknown"
        # (an empty list let the stale-stop branch close a live exit, M126).
        logging.error(f"get_unconfirmed_orders failed: {e}")
        raise
    finally:
        _put_conn(conn)


def get_order_fill_state(order_id: int) -> dict | None:
    """status, fill_price, filled_qty, broker_order_id, created_at, filled_at,
    filled_at_source and perm_id of one orders row (professor M124; perm_id
    for m117), or None if there is no such row. Raises on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            sql = ("SELECT status, fill_price, filled_qty, broker_order_id, created_at, filled_at, "
                   "filled_at_source, perm_id FROM orders WHERE id=%s AND trading_env=%s")
            try:
                cur.execute(sql, (order_id, TRADING_ENV))
            except Exception as e:
                if not _is_missing_column(e, "filled_at_source"):
                    raise
                conn.rollback()
                # NULL keeps perm_id in the same column.
                cur.execute(sql.replace(", filled_at_source", ", NULL"), (order_id, TRADING_ENV))
            r = cur.fetchone()
        if not r:
            return None
        return {"status": r[0], "fill_price": float(r[1]) if r[1] is not None else None,
                "filled_qty": float(r[2]) if r[2] is not None else 0.0, "broker_order_id": r[3],
                "created_at": r[4], "filled_at": r[5],
                "filled_at_source": r[6] if len(r) > 6 else None,
                "perm_id": r[7] if len(r) > 7 else None}
    except Exception as e:
        logging.error(f"get_order_fill_state failed: {e}")
        raise
    finally:
        _put_conn(conn)


def get_order_fill_complete(order_id: int) -> bool | None:
    """orders.fill_time_complete of one orders row (migration 93, m141), so a
    close booked later from that row (tasks._close_queued_flat_exit) carries
    the same stamp to trade_outcomes.exit_fill_complete. None when NULL, no
    row, the column is missing (one warning per process) or the read fails.
    A separate read, not a column of get_order_fill_state, so that query's
    column positions stay as they are. 3 s bound; never raises."""
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 3000")
            cur.execute("SELECT fill_time_complete FROM orders WHERE id=%s AND trading_env=%s",
                        (order_id, TRADING_ENV))
            r = cur.fetchone()
        conn.rollback()
        return bool(r[0]) if r and r[0] is not None else None
    except Exception as e:
        if conn is not None:
            _rollback_quietly(conn)
        if not _is_missing_column(e, "fill_time_complete"):
            logging.warning(f"get_order_fill_complete({order_id}) failed: {e}")
        return None
    finally:
        if conn is not None:
            _put_conn(conn)


def order_row_exists(ticker: str, side: str, broker_order_id: int | None,
                     perm_id: int | None = None, max_age_hours: int = 72) -> bool:
    """True if an orders row already records this broker order (by permId
    when known, else broker order id within max_age_hours). Used before
    re-writing an order row that failed to log, so a retry can't create a
    second row for the same order. Raises on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if perm_id:
                cur.execute("SELECT 1 FROM orders WHERE trading_env=%s AND ticker=%s AND side=%s "
                            "AND perm_id=%s LIMIT 1", (TRADING_ENV, ticker, side, perm_id))
            else:
                cur.execute("SELECT 1 FROM orders WHERE trading_env=%s AND ticker=%s AND side=%s "
                            "AND broker_order_id=%s AND created_at > NOW() - (%s * INTERVAL '1 hour') "
                            "LIMIT 1", (TRADING_ENV, ticker, side, broker_order_id, max_age_hours))
            return cur.fetchone() is not None
    except Exception as e:
        logging.error(f"order_row_exists failed: {e}")
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        _put_conn(conn)


def get_recent_orders(limit: int = 50) -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, broker_order_id, ticker, side, order_type, qty, limit_price, "
                "stop_price, decision_price, fill_price, filled_qty, slippage_pct, status, "
                "created_at FROM orders WHERE trading_env=%s ORDER BY created_at DESC LIMIT %s",
                (TRADING_ENV, limit),
            )
            rows = cur.fetchall()
        return [
            {
                "id": r[0], "broker_order_id": r[1], "ticker": r[2], "side": r[3],
                "order_type": r[4], "qty": float(r[5]) if r[5] is not None else None,
                "limit_price": float(r[6]) if r[6] is not None else None,
                "stop_price": float(r[7]) if r[7] is not None else None,
                "decision_price": float(r[8]) if r[8] is not None else None,
                "fill_price": float(r[9]) if r[9] is not None else None,
                "filled_qty": float(r[10]) if r[10] is not None else None,
                "slippage_pct": float(r[11]) if r[11] is not None else None,
                "status": r[12], "created_at": r[13],
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_recent_orders failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_slippage_summary() -> dict:
    """Average slippage_pct and count, for the weekly review / dashboard."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*), AVG(slippage_pct) FROM orders "
                "WHERE slippage_pct IS NOT NULL AND trading_env=%s",
                (TRADING_ENV,),
            )
            count, avg = cur.fetchone()
        return {"count": count or 0, "avg_slippage_pct": round(float(avg), 4) if avg else None}
    except Exception as e:
        logging.error(f"get_slippage_summary failed: {e}")
        return {"count": 0, "avg_slippage_pct": None}
    finally:
        _put_conn(conn)


def get_fundamentals_all() -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ticker, revenue_growth_yoy, gross_margin, fcf_margin, "
                "price_to_sales, ev_to_ebitda, forward_pe, market_cap, "
                "shares_outstanding, target_mean_price, free_cash_flow, net_cash, "
                "beta, earnings_growth, forward_eps, target_low_price, target_high_price, "
                "book_value_per_share, return_on_equity, net_profit_margin, sector, industry "
                "FROM fundamentals"
            )
            rows = cur.fetchall()
        return [
            {
                "ticker": r[0],
                "revenue_growth_yoy": float(r[1]) if r[1] is not None else None,
                "gross_margin":       float(r[2]) if r[2] is not None else None,
                "fcf_margin":         float(r[3]) if r[3] is not None else None,
                "price_to_sales":     float(r[4]) if r[4] is not None else None,
                "ev_to_ebitda":       float(r[5]) if r[5] is not None else None,
                "forward_pe":         float(r[6]) if r[6] is not None else None,
                "market_cap":         float(r[7]) if r[7] is not None else None,
                "shares_outstanding": float(r[8]) if r[8] is not None else None,
                "target_mean_price":  float(r[9]) if r[9] is not None else None,
                "free_cash_flow":     float(r[10]) if r[10] is not None else None,
                "net_cash":           float(r[11]) if r[11] is not None else None,
                "beta":               float(r[12]) if r[12] is not None else None,
                "earnings_growth":    float(r[13]) if r[13] is not None else None,
                "forward_eps":        float(r[14]) if r[14] is not None else None,
                "target_low_price":   float(r[15]) if r[15] is not None else None,
                "target_high_price":  float(r[16]) if r[16] is not None else None,
                "book_value_per_share": float(r[17]) if r[17] is not None else None,
                "return_on_equity":     float(r[18]) if r[18] is not None else None,
                "net_profit_margin":    float(r[19]) if r[19] is not None else None,
                "sector":               r[20],
                "industry":             r[21],
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_fundamentals_all failed: {e}")
        return []
    finally:
        _put_conn(conn)


def upsert_sp500_fundamentals(ticker: str, metrics: dict) -> None:
    """Lightweight companion to upsert_fundamentals -- only the fields the
    broadened Comps peer search needs (see ingestion.fundamentals.
    refresh_sp500_fundamentals), not the full valuation-ensemble depth
    the watchlist's own fundamentals table carries."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sp500_fundamentals
                    (ticker, updated_at, sector, industry, price_to_sales,
                     ev_to_ebitda, revenue_growth_yoy, gross_margin, fcf_margin)
                VALUES (%s, NOW(), %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (ticker) DO UPDATE SET
                    updated_at         = NOW(),
                    sector             = EXCLUDED.sector,
                    industry           = EXCLUDED.industry,
                    price_to_sales     = EXCLUDED.price_to_sales,
                    ev_to_ebitda       = EXCLUDED.ev_to_ebitda,
                    revenue_growth_yoy = EXCLUDED.revenue_growth_yoy,
                    gross_margin       = EXCLUDED.gross_margin,
                    fcf_margin         = EXCLUDED.fcf_margin
                """,
                (
                    ticker, metrics.get("sector"), metrics.get("industry"),
                    metrics.get("price_to_sales"), metrics.get("ev_to_ebitda"),
                    metrics.get("revenue_growth_yoy"), metrics.get("gross_margin"),
                    metrics.get("fcf_margin"),
                ),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"upsert_sp500_fundamentals({ticker}) failed: {e}")
    finally:
        _put_conn(conn)


_SP500_FUNDAMENTALS_DECIMAL_FIELDS = (
    "price_to_sales", "ev_to_ebitda", "revenue_growth_yoy", "gross_margin", "fcf_margin",
)


def _normalize_sp500_fundamentals(row: dict) -> dict:
    """Same Decimal-vs-float fix as _normalize_trade_ladder -- found
    2026-09-13 in the same session: get_industry_peer_median mixes these
    rows with get_fundamentals_all's (already float-cast) rows in one
    sorted list, and Decimal/float arithmetic between them raises
    TypeError even though both print identically."""
    for field in _SP500_FUNDAMENTALS_DECIMAL_FIELDS:
        if row.get(field) is not None:
            row[field] = float(row[field])
    return row


def get_sp500_fundamentals_all() -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM sp500_fundamentals")
            return [_normalize_sp500_fundamentals(dict(r)) for r in cur.fetchall()]
    except Exception as e:
        logging.error(f"get_sp500_fundamentals_all failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_sp500_fundamentals_by_industry(industry: str) -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM sp500_fundamentals WHERE industry=%s", (industry,))
            return [_normalize_sp500_fundamentals(dict(r)) for r in cur.fetchall()]
    except Exception as e:
        logging.error(f"get_sp500_fundamentals_by_industry({industry}) failed: {e}")
        return []
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Scanner candidates
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Trade outcomes (feedback loop)
# ---------------------------------------------------------------------------

def log_trade_outcome(
    approval_id: int,
    ticker: str,
    action: str,
    conviction: int,
    bucket: str,
    entry_price: float,
    thesis_strength: int | None = None,
    catalyst_quality: int | None = None,
    valuation_risk_reward: int | None = None,
    data_completeness: int | None = None,
    chase_risk: int | None = None,
    chase_risk_pct_from_kijun: float | None = None,
    price_action: int | None = None,
    price_action_structure: str | None = None,
    catalyst_event: str | None = None,
    catalyst_date: str | None = None,
    catalyst_is_priced_in: bool | None = None,
    expected_return_pct: float | None = None,
    expected_downside_pct: float | None = None,
    thesis_summary: str | None = None,
    sources: list | None = None,
    source_count: int | None = None,
    weeks_to_catalyst: float | None = None,
    expected_return_per_week: float | None = None,
    entry_date=None,
    entry_benchmark_price: float | None = None,
    planned_risk_per_share: float | None = None,
    fill_risk_per_share: float | None = None,
    imputed_fields: list | None = None,
) -> bool:
    """True once the approval has an outcome row (written now or already
    there); False when the write failed, so a caller can retry (M125).
    A retry passes the first attempt's entry_date and SPY price, so a row
    written late keeps the fill-time values."""
    # Stamp the SPY price at entry so we can compute alpha (return vs. benchmark)
    # when the trade eventually closes.
    if entry_benchmark_price is None:
        try:
            import yfinance as yf
            spy_price = yf.Ticker("SPY").fast_info.last_price
            if spy_price:
                entry_benchmark_price = float(spy_price)
        except Exception as e:
            logging.debug(f"log_trade_outcome: SPY benchmark price fetch failed: {e}")

    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            # One outcome row per approval: 07-29 logged two rows seconds apart
            # for approvals 62, 67 and 71 (SEF data QA, 2026-10-27).
            cur.execute(
                "SELECT 1 FROM trade_outcomes WHERE approval_id=%s AND trading_env=%s LIMIT 1",
                (approval_id, TRADING_ENV),
            )
            if cur.fetchone():
                logging.warning(f"log_trade_outcome: approval {approval_id} already has an "
                                f"outcome row — not adding another")
                conn.rollback()
                return True
            cur.execute(
                "INSERT INTO trade_outcomes "
                "(approval_id, trading_env, ticker, action, conviction, thesis_bucket, entry_price, "
                " entry_benchmark_price, thesis_strength, catalyst_quality, "
                " valuation_risk_reward, data_completeness, chase_risk, "
                " chase_risk_pct_from_kijun, price_action, price_action_structure, "
                " catalyst_event, catalyst_date, catalyst_is_priced_in, "
                " expected_return_pct, expected_downside_pct, thesis_summary, "
                " sources_json, source_count, weeks_to_catalyst, expected_return_per_week, entry_date, "
                " planned_risk_per_share, fill_risk_per_share, imputed_fields) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                "COALESCE(%s::timestamptz, NOW()),%s,%s,%s)",
                (approval_id, TRADING_ENV, ticker, action, conviction, bucket, entry_price,
                 entry_benchmark_price, thesis_strength, catalyst_quality,
                 valuation_risk_reward, data_completeness, chase_risk,
                 chase_risk_pct_from_kijun, price_action, price_action_structure,
                 catalyst_event, catalyst_date, catalyst_is_priced_in,
                 expected_return_pct, expected_downside_pct, thesis_summary,
                 psycopg2.extras.Json(_finite_json(sources)) if sources is not None else None, source_count,
                 weeks_to_catalyst, expected_return_per_week, entry_date,
                 planned_risk_per_share, fill_risk_per_share,
                 psycopg2.extras.Json(list(imputed_fields)) if imputed_fields is not None else None),
            )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        logging.error(f"log_trade_outcome failed: {e}")
        return False
    finally:
        _put_conn(conn)


def get_tickers_missing_catalyst_data(tickers: list[str]) -> list[str]:
    """Backfill target list (2026-08-30, user request): a currently-held
    ticker "is missing catalyst data" if its MOST RECENT trade_outcomes
    row (by entry_date) has no catalyst_event -- covers both "bought
    before this tracking existed" and "has a trade_outcomes row, but from
    before this feature shipped." A ticker with zero trade_outcomes rows
    at all also counts as missing (nothing to check against)."""
    if not tickers:
        return []
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (ticker) ticker, catalyst_event "
                "FROM trade_outcomes WHERE trading_env=%s AND ticker = ANY(%s) "
                "ORDER BY ticker, entry_date DESC",
                (TRADING_ENV, tickers),
            )
            latest = {row[0]: row[1] for row in cur.fetchall()}
        return [t for t in tickers if not latest.get(t)]
    except Exception as e:
        logging.error(f"get_tickers_missing_catalyst_data failed: {e}")
        return list(tickers)  # fail toward re-checking, not silently skipping
    finally:
        _put_conn(conn)


def backfill_catalyst_outcome(
    ticker: str,
    conviction: int,
    bucket: str,
    entry_price: float,
    entry_date,
    catalyst_event: str | None,
    catalyst_date: str | None,
    catalyst_is_priced_in: bool | None,
    expected_return_pct: float | None,
    expected_downside_pct: float | None,
    thesis_summary: str | None,
    sources: list | None,
    source_count: int | None,
    weeks_to_catalyst: float | None = None,
    expected_return_per_week: float | None = None,
) -> None:
    """Writes a fresh catalyst/expected-return snapshot for an ALREADY-HELD
    position (2026-08-30, user request) -- distinct from log_trade_outcome,
    which fires at real trade execution. If a trade_outcomes row already
    exists for this ticker (bought before this feature shipped), fills
    its MOST RECENT row's catalyst columns only if they were never set at
    entry (marked in notes), rather than creating a
    confusing duplicate with a fabricated entry price; otherwise inserts a
    new row using position_stops' real entry_price/opened_at as the best
    available entry data, with approval_id left NULL (nullable FK -- no
    real approval exists for a position that predates this tracking)."""
    conn = _get_conn()
    sources_json = psycopg2.extras.Json(_finite_json(sources)) if sources is not None else None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM trade_outcomes WHERE trading_env=%s AND ticker=%s "
                "ORDER BY entry_date DESC LIMIT 1",
                (TRADING_ENV, ticker),
            )
            row = cur.fetchone()
            if row:
                # Only rows with no entry-time snapshot get filled, and they're
                # marked in notes. Overwriting a real entry-time snapshot with
                # today's view was look-ahead (professor C6, 2026-10-28).
                cur.execute(
                    "UPDATE trade_outcomes SET catalyst_event=%s, catalyst_date=%s, "
                    "catalyst_is_priced_in=%s, expected_return_pct=%s, expected_downside_pct=%s, "
                    "thesis_summary=%s, sources_json=%s, source_count=%s, "
                    "weeks_to_catalyst=%s, expected_return_per_week=%s, catalyst_backfilled=TRUE, "
                    "notes=CONCAT_WS('; ', notes, %s) "
                    "WHERE id=%s AND catalyst_event IS NULL AND expected_return_pct IS NULL "
                    "AND thesis_summary IS NULL",
                    (catalyst_event, catalyst_date, catalyst_is_priced_in,
                     expected_return_pct, expected_downside_pct, thesis_summary,
                     sources_json, source_count, weeks_to_catalyst, expected_return_per_week,
                     f"catalyst fields backfilled {datetime.now(timezone.utc).date()}", row[0]),
                )
                if cur.rowcount == 0:
                    logging.info(f"backfill_catalyst_outcome({ticker}): row {row[0]} already has an "
                                 f"entry-time snapshot — left unchanged")
            else:
                cur.execute(
                    "INSERT INTO trade_outcomes "
                    "(approval_id, trading_env, ticker, action, conviction, thesis_bucket, "
                    " entry_price, entry_date, catalyst_event, catalyst_date, catalyst_is_priced_in, "
                    " expected_return_pct, expected_downside_pct, thesis_summary, sources_json, source_count, "
                    " weeks_to_catalyst, expected_return_per_week) "
                    "VALUES (NULL,%s,%s,'BACKFILL',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (TRADING_ENV, ticker, conviction, bucket, entry_price, entry_date,
                     catalyst_event, catalyst_date, catalyst_is_priced_in,
                     expected_return_pct, expected_downside_pct, thesis_summary,
                     sources_json, source_count, weeks_to_catalyst, expected_return_per_week),
                )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"backfill_catalyst_outcome({ticker}) failed: {e}")
    finally:
        _put_conn(conn)


def compute_outcome_metrics(
    entry_price: float,
    exit_price: float,
    entry_benchmark_price: float | None,
    exit_benchmark_price: float | None,
) -> dict:
    """
    Pure function, no DB access — kept separate from close_trade_outcome so
    the outcome/alpha math can be unit-tested without a database connection.
    """
    outcome_pct = (exit_price - entry_price) / entry_price if entry_price else None
    was_correct = (outcome_pct is not None) and (outcome_pct > 0)

    benchmark_return_pct = None
    alpha_pct = None
    if entry_benchmark_price and exit_benchmark_price:
        benchmark_return_pct = (exit_benchmark_price - entry_benchmark_price) / entry_benchmark_price
        if outcome_pct is not None:
            alpha_pct = outcome_pct - benchmark_return_pct

    return {
        "outcome_pct": outcome_pct,
        "was_correct": was_correct,
        "benchmark_return_pct": benchmark_return_pct,
        "alpha_pct": alpha_pct,
    }


def _stamp_exit_fill_complete(conn, ids: list, complete: bool | None) -> None:
    """trade_outcomes.exit_fill_complete (migration 94, m141) on the rows a
    close just committed, when the close passed one (the immediate market
    closes: model_exit, model_trim_last, manual_sell, backstop_sell). None
    leaves the rows NULL. Its own transaction, so it can't touch the close;
    a missing column is skipped with one warning per process. Log-only;
    never raises."""
    if not ids or complete is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 3000")
            cur.execute("UPDATE trade_outcomes SET exit_fill_complete = %s WHERE id = ANY(%s)",
                        (bool(complete), list(ids)))
        conn.commit()
    except Exception as e:
        _rollback_quietly(conn)
        if not _is_missing_column(e, "exit_fill_complete"):
            logging.warning(f"exit_fill_complete stamp failed: {e}")


def _stamp_exit_benchmark_at(conn, ids: list, at, status: str | None = None) -> None:
    """After the close commits: when the exit SPY price was fetched, and the
    fetch's status (migration 88), on the rows just closed. Its own
    transaction, so a failure (a migration not applied, a lost connection)
    can't touch the close. Log-only; never raises."""
    if not ids or (at is None and status is None):
        return
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE trade_outcomes SET exit_benchmark_at=%s, exit_benchmark_status=%s "
                        "WHERE id = ANY(%s)", (at, status, list(ids)))
        conn.commit()
    except Exception as e:
        _rollback_quietly(conn)
        logging.debug(f"exit_benchmark_at stamp failed: {e}")


def close_trade_outcome(ticker: str, exit_price: float, exit_date=None,
                        exit_source: str | None = None, exit_price_source: str | None = None,
                        exit_fill_at=None, exit_fill_at_source: str | None = None,
                        exit_fill_complete: bool | None = None) -> bool:
    """
    Closes every still-open (exit_date IS NULL) trade_outcomes row for this
    ticker: computes outcome_pct, was_correct, and alpha vs. SPY over each
    row's holding window. Called after a confirmed full exit.
    Returns True if any row was closed. exit_fill_complete: see
    _stamp_exit_fill_complete.
    """
    import math
    from datetime import datetime, timezone as _tz

    try:
        exit_ok = float(exit_price) > 0 and math.isfinite(float(exit_price))
    except (TypeError, ValueError):
        exit_ok = False
    if not exit_ok:
        # A 0.0 fallback price would record a -100% outcome (professor M119).
        # Callers only get here after a confirmed full exit, so the rows are
        # flagged orphaned (no trustworthy exit) rather than left looking open.
        n = flag_orphan_outcomes_for(ticker, "refused_price")
        logging.error(f"close_trade_outcome: {ticker} exit price {exit_price!r} unusable; "
                      f"{n} open row(s) flagged orphaned, not closed")
        return False

    exit_date = exit_date or datetime.now(_tz.utc)

    # Every open row for the ticker: the position is gone, so an OPEN
    # followed by ADDs must close all of its rows, not just the newest
    # (professor C5, 2026-10-28). Rows flagged orphaned belong to an earlier
    # position that closed unrecorded; this exit's price isn't theirs
    # (professor M120).
    open_sql = ("SELECT id, entry_price, entry_benchmark_price FROM trade_outcomes "
                "WHERE ticker=%s AND trading_env=%s AND exit_date IS NULL AND orphaned_at IS NULL "
                "ORDER BY entry_date DESC")

    # An unlocked look first, so the SPY fetch below (up to ~30 s when
    # Yahoo hangs) runs with no row lock or pooled connection held.
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(open_sql, (ticker, TRADING_ENV))
            any_open = bool(cur.fetchall())
    except Exception as e:
        logging.error(f"close_trade_outcome failed: {e}")
        return False
    finally:
        _put_conn(conn)
    if not any_open:
        logging.warning(f"close_trade_outcome: no open outcome row for {ticker}")
        return False

    # One SPY price for every row; it doesn't depend on a row's entry date.
    exit_benchmark_price = exit_benchmark_at = None
    exit_benchmark_status = "no_price"
    try:
        import yfinance as yf
        spy_price = yf.Ticker("SPY").fast_info.last_price
        # A NaN quote is truthy: it would be stored as "ok" and make the
        # alpha NaN (SEF 155h, professor 67f).
        if spy_price and math.isfinite(float(spy_price)) and float(spy_price) > 0:
            exit_benchmark_price = float(spy_price)
            exit_benchmark_at = datetime.now(_tz.utc)
            exit_benchmark_status = "ok"
    except Exception as e:
        exit_benchmark_status = "fetch_failed"
        logging.debug(f"close_trade_outcome: SPY exit price fetch failed: {e}")
    closed_ids: list = []

    # the source goes with the time: none without one
    source = exit_fill_at_source if exit_fill_at is not None else None

    def write(conn) -> bool:
        """Locks, re-reads and closes the open rows in one transaction."""
        closed_ids.clear()   # a retried attempt stamps only the rows it closed (professor 66p)
        with conn.cursor() as cur:
            # FOR UPDATE holds the rows until the commit, so a concurrent
            # close of the same ticker waits, then finds them closed and
            # skips them. The rows are re-read here; the write uses these.
            def lock_open_rows():
                cur.execute(open_sql + " FOR UPDATE", (ticker, TRADING_ENV))
                return cur.fetchall()

            open_rows = lock_open_rows()
            if not open_rows:
                conn.rollback()
                logging.warning(f"close_trade_outcome: {ticker}'s open rows were closed by another call")
                return False

            outcome_pct = alpha_pct = None

            def run(rows, with_source: bool) -> int:
                nonlocal outcome_pct, alpha_pct
                closed = 0
                for outcome_id, entry_price, entry_benchmark_price in rows:
                    entry_price = float(entry_price)
                    entry_benchmark_price = float(entry_benchmark_price) if entry_benchmark_price else None
                    metrics = compute_outcome_metrics(
                        entry_price, exit_price, entry_benchmark_price, exit_benchmark_price
                    )
                    outcome_pct = metrics["outcome_pct"]
                    alpha_pct   = metrics["alpha_pct"]
                    vals = (exit_price, exit_date, outcome_pct, metrics["was_correct"],
                            exit_benchmark_price, metrics["benchmark_return_pct"], alpha_pct,
                            exit_source, exit_price_source, exit_fill_at)
                    # exit_date IS NULL: a row another close got to first is
                    # left as that close wrote it
                    cur.execute(
                        "UPDATE trade_outcomes SET exit_price=%s, exit_date=%s, outcome_pct=%s, "
                        "was_correct=%s, exit_benchmark_price=%s, benchmark_return_pct=%s, "
                        "alpha_pct=%s, exit_source=%s, exit_price_source=%s, exit_fill_at=%s"
                        + (", exit_fill_at_source=%s" if with_source else "")
                        + " WHERE id=%s AND exit_date IS NULL",
                        vals + ((source,) if with_source else ()) + (outcome_id,),
                    )
                    closed += cur.rowcount
                    if cur.rowcount:
                        closed_ids.append(outcome_id)
                return closed

            try:
                closed = run(open_rows, True)
            except Exception as e:
                if not _is_missing_column(e, "exit_fill_at_source"):
                    raise
                # Migration 81 pending: the rollback released the locks, so
                # the rows are locked again and every one closed without it.
                conn.rollback()
                closed_ids.clear()
                closed = run(lock_open_rows(), False)
            if not closed:
                conn.rollback()
                logging.warning(f"close_trade_outcome: {ticker}'s open rows were closed by another call")
                return False
        conn.commit()
        _stamp_exit_benchmark_at(conn, closed_ids, exit_benchmark_at, exit_benchmark_status)
        _stamp_exit_fill_complete(conn, closed_ids, exit_fill_complete)
        logging.info(
            f"[{ticker}] Outcome closed: {outcome_pct:+.1%} "
            f"(alpha vs SPY: {alpha_pct:+.1%})" if outcome_pct is not None and alpha_pct is not None
            else f"[{ticker}] Outcome closed: outcome_pct={outcome_pct}"
        )
        return True

    conn = _get_conn()
    try:
        try:
            return write(conn)
        except (psycopg2.errors.DeadlockDetected, psycopg2.errors.SerializationFailure) as e:
            # Lost a lock race (the orphan sweep's multi-row UPDATE): left
            # open, a later sweep could orphan the rows and lose this exit
            # price. One retry re-locks and recomputes, reusing the SPY price.
            _rollback_quietly(conn)
            logging.warning(f"close_trade_outcome: {ticker} write lost a lock race ({e}); retrying once")
            try:
                return write(conn)
            except (psycopg2.errors.DeadlockDetected, psycopg2.errors.SerializationFailure) as e2:
                _rollback_quietly(conn)
                logging.error(f"close_trade_outcome: {ticker} not closed: lost a lock race twice ({e2})")
                return False
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"close_trade_outcome failed: {e}")
        return False
    finally:
        _put_conn(conn)


# Rows the test suite wrote into production before 9eb81fd (professor C9):
# fake NVDA EXITs (approval 1, entry $100) and real NVDA rows closed at the
# fake $100. Kept out of every outcome aggregate that feeds the analyst's
# track record or the stats. A no-op once scripts/repair_test_artifacts.py
# --apply has run; remove it then.
_NOT_TEST_ARTIFACT = (
    "NOT (action='EXIT' AND ticker='NVDA' AND COALESCE(approval_id, 0)=1 AND entry_price=100) "
    "AND NOT (ticker='NVDA' AND COALESCE(exit_price, -1)=100)"
)


def track_record_since() -> str | None:
    """config.TRACK_RECORD_SINCE as an ISO date, or None (no bound) when unset
    or not YYYY-MM-DD. Read here, not in analyst._build_track_record_text, so
    the prompt template's hash is unchanged; the setting is recorded in the
    analyst's treatment config (professor C35). The date is an ET calendar
    date: the queries compare entry_date with its midnight in America/New_York."""
    try:
        import re
        from datetime import date
        import config
        s = (getattr(config, "TRACK_RECORD_SINCE", "") or "").strip()
        if not s:
            return None
        try:
            # fromisoformat alone also takes 20270101; the regex keeps the dashed form.
            ok = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s)) and bool(date.fromisoformat(s))
        except ValueError:
            ok = False
        if not ok:
            logging.warning(f"TRACK_RECORD_SINCE={s!r} is not a YYYY-MM-DD date; track record left unbounded")
            return None
        return s
    except Exception:
        return None


def get_conviction_calibration(since: str | None = None) -> list[dict]:
    """
    Realized win-rate and average alpha grouped by the conviction the analyst
    stated at entry. Used to show the model its own track record (and in the
    weekly review). Only trades entered on or after `since`, which defaults
    to TRACK_RECORD_SINCE; unset, all closed trades, as before (C35).
    """
    since = since or track_record_since()
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT conviction, COUNT(*) AS total, "
                "  COUNT(*) FILTER (WHERE was_correct = TRUE) AS wins, "
                "  AVG(outcome_pct) AS avg_pct, AVG(alpha_pct) AS avg_alpha "
                "FROM trade_outcomes "
                f"WHERE outcome_pct IS NOT NULL AND trading_env=%s AND {_NOT_TEST_ARTIFACT} "
                + ("AND entry_date >= (%s::timestamp AT TIME ZONE 'America/New_York') " if since else "") +
                "GROUP BY conviction ORDER BY conviction DESC",
                (TRADING_ENV,) + ((since,) if since else ()),
            )
            rows = cur.fetchall()
        return [
            {
                "conviction": r[0], "total": r[1], "wins": r[2],
                "win_rate": round(r[2] / r[1], 3) if r[1] else 0,
                "avg_outcome_pct": round(float(r[3]), 4) if r[3] else None,
                "avg_alpha_pct": round(float(r[4]), 4) if r[4] else None,
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_conviction_calibration failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_conviction_calibration_by_position(since: str | None = None) -> list[dict]:
    """Record-only (audit 11-06 23:24 #8): get_conviction_calibration counts
    each OPEN/ADD tranche as a closed trade, unweighted, and an ADD's row
    carries the ADD's conviction. Here the tranches closed at the same exit
    (ticker, exit_date) are one position, scored by its earliest leg (the
    entry's conviction and outcome); legs counts the tranches. A row with no
    exit_date counts alone. Legs closed by separate writes (different
    exit_date) count as separate positions. The since bound applies to each
    position's first leg (m607). Raises on a DB error (the caller records
    it)."""
    since = since or track_record_since()
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                # A row with no exit_date (an orphaned outcome) is its own
                # position, not merged with the ticker's other ones (62v).
                "WITH legs AS (SELECT ticker, COALESCE(exit_date::text, 'row:' || id::text) AS pos_key, "
                "  entry_date, conviction, outcome_pct, alpha_pct, was_correct FROM trade_outcomes "
                f"  WHERE outcome_pct IS NOT NULL AND trading_env=%s AND {_NOT_TEST_ARTIFACT} "
                "), pos AS (SELECT DISTINCT ON (ticker, pos_key) conviction, outcome_pct, alpha_pct, "
                "  was_correct, entry_date, COUNT(*) OVER (PARTITION BY ticker, pos_key) AS legs "
                "  FROM legs ORDER BY ticker, pos_key, entry_date ASC) "
                "SELECT conviction, COUNT(*), COUNT(*) FILTER (WHERE was_correct = TRUE), "
                "  AVG(outcome_pct), AVG(alpha_pct), SUM(legs) FROM pos "
                # The bound is on the position's first leg, so a position
                # opened before it isn't scored by a later ADD (m607).
                + ("WHERE entry_date >= (%s::timestamp AT TIME ZONE 'America/New_York') " if since else "") +
                "GROUP BY conviction ORDER BY conviction DESC",
                (TRADING_ENV,) + ((since,) if since else ()),
            )
            rows = cur.fetchall()
        return [{"conviction": r[0], "positions": r[1], "wins": r[2],
                 "win_rate": round(r[2] / r[1], 3) if r[1] else None,
                 "avg_outcome_pct": round(float(r[3]), 4) if r[3] is not None else None,
                 "avg_alpha_pct": round(float(r[4]), 4) if r[4] is not None else None,
                 "legs": int(r[5] or 0)} for r in rows]
    finally:
        _put_conn(conn)


_SUBSCORE_COLUMNS = (
    "thesis_strength", "catalyst_quality", "valuation_risk_reward", "data_completeness",
    "chase_risk", "price_action",
)


def get_subscore_calibration(dimension: str, since: str | None = None) -> list[dict]:
    """
    Same shape as get_conviction_calibration, but grouped by one of the four
    1-5 sub-scores (see agents/analyst.py) instead of the blended 1-10
    conviction. This is what actually makes the sub-scores useful: instead of
    only knowing "conviction-8 calls win 55% of the time", the model can see
    "catalyst_quality-5 calls win 70%, but valuation_risk_reward-5 calls only
    win 45%" — a specific, actionable signal a single blended number hides.
    """
    if dimension not in _SUBSCORE_COLUMNS:
        raise ValueError(f"Unknown sub-score dimension: {dimension}")
    since = since or track_record_since()     # TRACK_RECORD_SINCE (C35)
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            # Scoped to the current trading_env deliberately -- feeds
            # agents/analyst.py's real-time conviction calibration, so
            # paper's much larger and differently-sized trade history must
            # not silently bias live's own decisions (or vice versa). Live
            # simply has no calibration signal until it accumulates its own
            # trades; analyst.py already handles an empty result gracefully
            # (checks `if r.get("total")` before using a bucket).
            cur.execute(
                f"SELECT {dimension}, COUNT(*) AS total, "
                f"  COUNT(*) FILTER (WHERE was_correct = TRUE) AS wins, "
                f"  AVG(outcome_pct) AS avg_pct, AVG(alpha_pct) AS avg_alpha "
                f"FROM trade_outcomes "
                f"WHERE outcome_pct IS NOT NULL AND {dimension} IS NOT NULL AND trading_env=%s "
                f"AND {_NOT_TEST_ARTIFACT} "
                + ("AND entry_date >= (%s::timestamp AT TIME ZONE 'America/New_York') " if since else "") +
                f"GROUP BY {dimension} ORDER BY {dimension} DESC",
                (TRADING_ENV,) + ((since,) if since else ()),
            )
            rows = cur.fetchall()
        return [
            {
                "score": r[0], "total": r[1], "wins": r[2],
                "win_rate": round(r[2] / r[1], 3) if r[1] else 0,
                "avg_outcome_pct": round(float(r[3]), 4) if r[3] else None,
                "avg_alpha_pct": round(float(r[4]), 4) if r[4] else None,
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_subscore_calibration({dimension}) failed: {e}")
        return []
    finally:
        _put_conn(conn)


def update_outcome_price(approval_id: int, days: int, price: float,
                         outcome_id: int | None = None) -> bool | None:
    """Writes one 30/60/90-day checkpoint price on an open outcome row, once.
    With outcome_id the row is matched by its id; without it, by approval_id
    within this TRADING_ENV. Either way only an open row (exit_date NULL)
    whose checkpoint is still NULL is written: matching on approval_id alone
    wrote every row of an approval that has two. True if a row was written,
    False if none matched, None if the write failed."""
    col_map = {30: "review_30d_price", 60: "review_60d_price", 90: "review_90d_price"}
    col = col_map.get(days)
    if not col:
        return False
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            if outcome_id is not None:
                cur.execute(
                    f"UPDATE trade_outcomes SET {col}=%s WHERE id=%s "
                    f"AND exit_date IS NULL AND {col} IS NULL",
                    (price, outcome_id),
                )
            else:
                cur.execute(
                    f"UPDATE trade_outcomes SET {col}=%s WHERE approval_id=%s AND trading_env=%s "
                    f"AND exit_date IS NULL AND {col} IS NULL",
                    (price, approval_id, TRADING_ENV),
                )
            n = cur.rowcount
        conn.commit()
        return n > 0
    except Exception as e:
        _rollback_quietly(conn)
        logging.error(f"update_outcome_price failed: {e}")
        return None
    finally:
        _put_conn(conn)


def update_outcome_entry_price(approval_id: int, entry_price: float) -> bool | None:
    """Sets an open outcome row's entry_price to the order's cumulative
    average when the rest of a part-filled BUY fills late (professor M121,
    entry side). True if a row was updated, False if no open row, None if
    the write failed."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE trade_outcomes SET entry_price=%s WHERE approval_id=%s AND trading_env=%s "
                "AND exit_date IS NULL",
                (entry_price, approval_id, TRADING_ENV),
            )
            n = cur.rowcount
        conn.commit()
        return n > 0
    except Exception as e:
        conn.rollback()
        logging.error(f"update_outcome_entry_price failed: {e}")
        return None
    finally:
        _put_conn(conn)


def get_open_outcomes(strict: bool = False, all_envs: bool = False) -> list[dict]:
    """Returns trade outcomes where exit_date is NULL (position still open).
    strict: raise on a DB error instead of returning [] (professor m114).
    all_envs: rows of every trading_env, not just this one. Only for the
    price-checkpoint review, which writes by row id and reads market data;
    each row carries its own trading_env."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT approval_id, ticker, action, conviction, thesis_bucket, "
                "entry_price, entry_date, review_30d_price, review_60d_price, review_90d_price, "
                "id, trading_env "
                "FROM trade_outcomes WHERE exit_date IS NULL "
                + ("" if all_envs else "AND trading_env=%s ") + "ORDER BY entry_date",
                () if all_envs else (TRADING_ENV,),
            )
            rows = cur.fetchall()
        return [
            {
                "approval_id": r[0], "ticker": r[1], "action": r[2],
                "conviction": r[3], "thesis_bucket": r[4],
                "entry_price": float(r[5]), "entry_date": r[6],
                "review_30d_price": float(r[7]) if r[7] else None,
                "review_60d_price": float(r[8]) if r[8] else None,
                "review_90d_price": float(r[9]) if r[9] else None,
                "id": r[10], "trading_env": r[11],
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_open_outcomes failed: {e}")
        if strict:
            raise
        return []
    finally:
        _put_conn(conn)


def get_all_outcomes(limit: int = 100) -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT approval_id, ticker, action, conviction, thesis_bucket, "
                "entry_price, entry_date, review_30d_price, review_60d_price, review_90d_price, "
                "exit_price, exit_date, outcome_pct, was_correct, alpha_pct "
                "FROM trade_outcomes WHERE trading_env=%s ORDER BY entry_date DESC LIMIT %s",
                (TRADING_ENV, limit),
            )
            rows = cur.fetchall()
        # is not None: a breakeven 0.0 outcome read as "no outcome".
        return [
            {
                "approval_id": r[0], "ticker": r[1], "action": r[2],
                "conviction": r[3], "thesis_bucket": r[4],
                "entry_price": float(r[5]) if r[5] is not None else None,
                "entry_date": r[6],
                "review_30d_price": float(r[7]) if r[7] is not None else None,
                "review_60d_price": float(r[8]) if r[8] is not None else None,
                "review_90d_price": float(r[9]) if r[9] is not None else None,
                "exit_price": float(r[10]) if r[10] is not None else None,
                "exit_date": r[11],
                "outcome_pct": float(r[12]) if r[12] is not None else None,
                "was_correct": r[13],
                "alpha_pct": float(r[14]) if r[14] is not None else None,
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_all_outcomes failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_outcomes_summary() -> dict:
    """Aggregate win rate and avg outcome grouped by bucket and conviction band."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT thesis_bucket, "
                "  COUNT(*) AS total, "
                "  COUNT(*) FILTER (WHERE was_correct = TRUE) AS wins, "
                "  AVG(outcome_pct) AS avg_pct "
                "FROM trade_outcomes "
                f"WHERE outcome_pct IS NOT NULL AND trading_env=%s AND {_NOT_TEST_ARTIFACT} "
                "GROUP BY thesis_bucket",
                (TRADING_ENV,),
            )
            rows = cur.fetchall()
        return {
            r[0]: {
                "total": r[1],
                "wins": r[2],
                "win_rate": round(r[2] / r[1], 3) if r[1] else 0,
                "avg_outcome_pct": round(float(r[3]), 4) if r[3] else None,
            }
            for r in rows
        }
    except Exception as e:
        logging.error(f"get_outcomes_summary failed: {e}")
        return {}
    finally:
        _put_conn(conn)


def get_bucket_attribution() -> list[dict]:
    """
    Approximate realized dollar P&L contribution per bucket: joins closed
    trade_outcomes to the pending_approvals row that sized them and reads
    the dollar amount actually invested (risk_json->>'initial_dollar') at
    entry, then applies outcome_pct. This is an approximation — it doesn't
    account for later adds/trims to the same position — but it's the first
    time this system can answer "is the Moonshot bucket paying for its risk?"
    with real numbers instead of a guess.
    """
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    o.thesis_bucket,
                    COUNT(*) AS closed_trades,
                    SUM((pa.risk_json->>'initial_dollar')::DECIMAL * o.outcome_pct) AS dollar_pnl,
                    SUM((pa.risk_json->>'initial_dollar')::DECIMAL) AS dollar_deployed
                FROM trade_outcomes o
                JOIN pending_approvals pa ON pa.id = o.approval_id
                WHERE o.outcome_pct IS NOT NULL
                  AND pa.risk_json ? 'initial_dollar'
                  AND o.trading_env = %s
                  AND (NOT (o.action='EXIT' AND o.ticker='NVDA' AND COALESCE(o.approval_id, 0)=1 AND o.entry_price=100) AND NOT (o.ticker='NVDA' AND COALESCE(o.exit_price, -1)=100))
                GROUP BY o.thesis_bucket
                ORDER BY dollar_pnl DESC NULLS LAST
                """,
                (TRADING_ENV,),
            )
            rows = cur.fetchall()
        return [
            {
                "thesis_bucket": r[0], "closed_trades": r[1],
                "dollar_pnl": round(float(r[2]), 2) if r[2] is not None else 0.0,
                "dollar_deployed": round(float(r[3]), 2) if r[3] is not None else 0.0,
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_bucket_attribution failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_category_attribution() -> list[dict]:
    """Same approximation as get_bucket_attribution, grouped by the new
    setup_category (Breakout/Catalyst/Continuation) instead of the legacy
    thesis_bucket -- this is the number that actually tells you whether the
    setup-category reframe (2026-09-13) is working, once enough trades have
    closed under it to be meaningful."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    o.setup_category,
                    COUNT(*) AS closed_trades,
                    SUM(CASE WHEN o.was_correct THEN 1 ELSE 0 END) AS wins,
                    AVG(o.alpha_pct) AS avg_alpha_pct,
                    SUM((pa.risk_json->>'initial_dollar')::DECIMAL * o.outcome_pct) AS dollar_pnl,
                    SUM((pa.risk_json->>'initial_dollar')::DECIMAL) AS dollar_deployed
                FROM trade_outcomes o
                JOIN pending_approvals pa ON pa.id = o.approval_id
                WHERE o.outcome_pct IS NOT NULL
                  AND pa.risk_json ? 'initial_dollar'
                  AND o.trading_env = %s
                  AND (NOT (o.action='EXIT' AND o.ticker='NVDA' AND COALESCE(o.approval_id, 0)=1 AND o.entry_price=100) AND NOT (o.ticker='NVDA' AND COALESCE(o.exit_price, -1)=100))
                  AND o.setup_category IS NOT NULL
                GROUP BY o.setup_category
                ORDER BY dollar_pnl DESC NULLS LAST
                """,
                (TRADING_ENV,),
            )
            rows = cur.fetchall()
        return [
            {
                "setup_category": r[0], "closed_trades": r[1], "wins": r[2],
                "win_rate": round(r[2] / r[1], 3) if r[1] else None,
                "avg_alpha_pct": float(r[3]) if r[3] is not None else None,
                "dollar_pnl": round(float(r[4]), 2) if r[4] is not None else 0.0,
                "dollar_deployed": round(float(r[5]), 2) if r[5] is not None else 0.0,
            }
            for r in rows
        ]
    except Exception as e:
        logging.error(f"get_category_attribution failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_portfolio_heat() -> dict:
    """Total remaining dollar risk across every open position, as a % of
    equity -- NOT position count, NOT capital deployed. A position whose
    trailing stop has moved to/above breakeven contributes zero heat (it
    can no longer lose money, only give back profit), so this differs
    materially from a simple 'positions held' count. Single source of
    truth for the dashboard/digest/Telegram, which must never each
    independently recompute this and risk showing three different numbers.
    Equity is passed in by the caller (risk_manager already knows it from
    the broker) rather than fetched here, keeping this a pure DB+math
    function with no broker dependency of its own.
    """
    stops = get_all_position_stops()
    by_category: dict[str, float] = {}
    total_heat_dollars = 0.0
    for s in stops:
        entry, stop = s.get("entry_price"), s.get("stop_price")
        if entry is None or stop is None:
            continue
        # qty isn't stored on position_stops -- caller must multiply by
        # live share count if per-position dollar heat (not just the
        # per-share risk) is needed; get_portfolio_heat_pct(equity, positions)
        # below does that using broker-supplied quantities.
        per_share_risk = max(0.0, float(entry) - float(stop))
        cat = s.get("setup_category") or s.get("thesis_bucket") or "Unclassified"
        by_category[cat] = by_category.get(cat, 0.0) + per_share_risk
    return {"per_share_risk_by_category": by_category, "stops": stops}


def get_portfolio_heat_pct(equity: float, positions: dict[str, dict]) -> dict:
    """
    positions: {ticker: {"qty": float, ...}} from the broker (ibkr.py's
    get_all_positions), joined here against position_stops' entry/stop to
    get real dollar heat per position, not just per-share.
    Returns {"heat_pct": float, "heat_dollars": float,
             "by_category": {category: heat_dollars}, "positions": [...]}.
    """
    stops = get_all_position_stops()
    by_category: dict[str, float] = {}
    detail = []
    total = 0.0
    for s in stops:
        ticker = s["ticker"]
        pos = positions.get(ticker)
        entry, stop = s.get("entry_price"), s.get("stop_price")
        if not pos or entry is None or stop is None:
            continue
        qty = abs(float(pos.get("qty", 0)))
        per_share_risk = max(0.0, float(entry) - float(stop))
        dollar_risk = per_share_risk * qty
        cat = s.get("setup_category") or s.get("thesis_bucket") or "Unclassified"
        by_category[cat] = by_category.get(cat, 0.0) + dollar_risk
        total += dollar_risk
        detail.append({"ticker": ticker, "category": cat, "heat_dollars": round(dollar_risk, 2)})
    return {
        "heat_pct": round(total / equity, 4) if equity else 0.0,
        "heat_dollars": round(total, 2),
        "by_category": {k: round(v, 2) for k, v in by_category.items()},
        "positions": detail,
    }


# ---------------------------------------------------------------------------
# Earnings calendar
# ---------------------------------------------------------------------------

IMMINENT_EARNINGS_DAYS = 3   # a removed date this close is warned about (log only)


def _warn_imminent_earnings_removed(cur, ticker: str, new_date, gone_dates) -> None:
    """Log only (audit 2026-12-01 19:53 #5): replace_future deletes every
    other future date, including a print 1-3 days out, when the source drops
    it (ZS 12-02 on 12-01, LITE 11-05 on 11-03). A WARNING names a removed
    date within IMMINENT_EARNINGS_DAYS calendar days and whether the ticker
    has a stop row (held). Changes nothing. Never raises."""
    try:
        from datetime import date as _date
        from agents.catalyst_time import today_et
        today = today_et()
        near = []
        for d in gone_dates:
            if isinstance(d, str):
                d = _date.fromisoformat(d[:10])
            if 0 < (d - today).days <= IMMINENT_EARNINGS_DAYS:
                near.append(str(d))
        if not near:
            return
        cur.execute("SAVEPOINT imminent")
        try:
            cur.execute("SELECT 1 FROM position_stops WHERE ticker=%s LIMIT 1", (ticker,))
            held = cur.fetchone() is not None
            cur.execute("RELEASE SAVEPOINT imminent")
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT imminent")
            held = None
        logging.warning(f"[{ticker}] imminent earnings date removed: {', '.join(near)} "
                        f"(within {IMMINENT_EARNINGS_DAYS} days; replaced by {new_date}; "
                        f"held={held}). The pre-print review reads this calendar.")
    except Exception as e:
        logging.debug(f"[{ticker}] imminent earnings check failed: {type(e).__name__}")


def upsert_earnings_date(ticker: str, earnings_date, confirmed: bool = False,
                         replace_future: bool = False) -> None:
    """With replace_future, other future dates for the ticker are removed in
    the same transaction: when the source moves a date, the old row stayed
    and a ticker carried two "next" dates (audit 14:53, A1453-2; the
    META/TSLA conflicts). Removed dates are logged."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            history_ok = True
            if replace_future:
                try:
                    cur.execute("SAVEPOINT hist")
                    cur.execute(
                        "INSERT INTO earnings_calendar_history (ticker, earnings_date, confirmed) "
                        "VALUES (%s,%s,%s)", (ticker, earnings_date, confirmed))
                    cur.execute("RELEASE SAVEPOINT hist")
                except Exception as e:
                    cur.execute("ROLLBACK TO SAVEPOINT hist")
                    history_ok = False
                    logging.warning(f"[{ticker}] earnings history write failed ({e}); "
                                    f"old dates kept this time")
            if replace_future and history_ok:
                # Strictly after today: a pre-market report's row must survive
                # yfinance rolling to next quarter by 08:00 (T+0 review).
                cur.execute(
                    "DELETE FROM earnings_calendar WHERE ticker=%s AND earnings_date > CURRENT_DATE "
                    "AND earnings_date <> %s RETURNING earnings_date",
                    (ticker, earnings_date),
                )
                gone_dates = [r[0] for r in cur.fetchall()]
                gone = [str(d) for d in gone_dates]
                if gone:
                    logging.info(f"[{ticker}] earnings date moved to {earnings_date}; "
                                 f"removed {', '.join(gone)}")
                    _warn_imminent_earnings_removed(cur, ticker, earnings_date, gone_dates)
            cur.execute(
                "INSERT INTO earnings_calendar (ticker, earnings_date, confirmed, refreshed_at) "
                "VALUES (%s,%s,%s,NOW()) "
                "ON CONFLICT (ticker, earnings_date) DO UPDATE SET "
                "confirmed=EXCLUDED.confirmed, refreshed_at=NOW()",
                (ticker, earnings_date, confirmed),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"upsert_earnings_date failed: {e}")
    finally:
        _put_conn(conn)


def flag_orphan_outcomes_for(ticker: str, reason: str) -> int:
    """Flags this ticker's open outcome rows orphaned now, recording `reason`
    (no_fill: position closed at the broker with no exit fill found,
    professor M120; refused_price: exit with an unusable price). Returns the
    number flagged, -1 on error."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE trade_outcomes SET orphaned_at = NOW(), orphan_reason = %s WHERE ticker=%s "
                "AND trading_env=%s AND exit_date IS NULL AND orphaned_at IS NULL", (reason, ticker, TRADING_ENV),
            )
            n = cur.rowcount
        conn.commit()
        return n
    except Exception as e:
        conn.rollback()
        logging.error(f"flag_orphan_outcomes_for({ticker}) failed: {e}")
        return -1
    finally:
        _put_conn(conn)


def flag_orphan_outcomes(held: set[str]) -> tuple[int, int]:
    """Flags open trade_outcomes rows (exit_date NULL, this env) whose ticker
    isn't in `held` and has no position_stops record by setting orphaned_at
    once, skipping rows entered in the last 30 minutes. The stop-record and
    age checks keep one partial snapshot (cache lag, a fill the snapshot
    hasn't seen) from orphaning a live position for good; reconcile's
    stale-stop branch flags those rows when the position is really gone.
    A flag is never cleared: a
    later position in the same ticker is a new position, and
    close_trade_outcome skips flagged rows (professor M120). Returns (newly
    flagged, total flagged open rows). Never closes a row: no exit price is
    known (professor M111). Also skips a ticker with one of our SELLs from
    the last 24 h still unconfirmed or partial: reconcile closes that exit
    from the order's fill, and a flag first would make it skip the row
    (professor m110). And skips a ticker with a SELL filled or submitted in
    the last 30 minutes, or still trade_pending (24 h): every selling path
    deletes the stop record before close_trade_outcome writes (its SPY fetch
    alone can take ~30 s, a queued close waits on 5-minute reconcile runs,
    trade_pending recovery waits 10), and a flag in that gap would make the
    close skip the row and lose the real exit price."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            held_list = sorted(t.upper() for t in held) or [""]
            cur.execute(
                "UPDATE trade_outcomes SET orphaned_at = NOW(), orphan_reason = 'sweep' "
                "WHERE trading_env=%s AND exit_date IS NULL "
                "AND orphaned_at IS NULL AND entry_date < NOW() - INTERVAL '30 minutes' "
                "AND UPPER(ticker) <> ALL(%s) AND NOT EXISTS ("
                "SELECT 1 FROM position_stops ps WHERE UPPER(ps.ticker) = UPPER(trade_outcomes.ticker) "
                "AND ps.trading_env = trade_outcomes.trading_env) AND NOT EXISTS ("
                "SELECT 1 FROM orders o WHERE UPPER(o.ticker) = UPPER(trade_outcomes.ticker) "
                "AND o.trading_env = trade_outcomes.trading_env AND o.side = 'SELL' "
                "AND ((o.status IN ('unconfirmed', 'partial') AND o.broker_order_id IS NOT NULL "
                "AND o.created_at > NOW() - INTERVAL '24 hours') "
                "OR (o.status IN ('filled', 'submitted') AND o.updated_at > NOW() - INTERVAL '30 minutes') "
                "OR (o.reconcile_note = %s AND o.created_at > NOW() - INTERVAL '24 hours')))",
                (TRADING_ENV, held_list, TRADE_PENDING_NOTE),
            )
            newly = cur.rowcount
            cur.execute(
                "SELECT COUNT(*) FROM trade_outcomes WHERE trading_env=%s AND exit_date IS NULL "
                "AND orphaned_at IS NOT NULL", (TRADING_ENV,),
            )
            total = cur.fetchone()[0]
        conn.commit()
        return newly, total
    except Exception as e:
        conn.rollback()
        logging.error(f"flag_orphan_outcomes failed: {e}")
        return 0, -1
    finally:
        _put_conn(conn)


def recent_event_verdicts(ticker: str, minutes: int = 15, strict: bool = False) -> list[dict]:
    """Event-triggered analyst verdicts on the ticker in the last `minutes`
    (this env), newest first: [{timestamp, title, url, model_action,
    signal_id, source, story_cluster}] (story_cluster: the row's
    provenance.trigger.story_dedup.story_cluster, None before it was
    recorded). Debounce shadow, A0700-2; the story de-dup shadow
    (agents/story_dedup.py) reads it with strict=True, which raises on a DB
    error instead of returning []."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT timestamp, provenance->'trigger'->>'title', provenance->'trigger'->>'url', "
                "decision->>'model_action', id, provenance->'trigger'->>'source', "
                "provenance->'trigger'->'story_dedup'->'story_cluster' FROM signals "
                "WHERE symbol=%s AND trading_env=%s AND provenance->'trigger'->>'path' = 'event' "
                "AND signal NOT IN %s "
                "AND timestamp > NOW() - make_interval(mins => %s) ORDER BY timestamp DESC",
                (ticker, TRADING_ENV, _NON_ANALYST_SIGNALS, minutes),
            )
            return [{"timestamp": ts, "title": t, "url": u, "model_action": a,
                     "signal_id": sid, "source": src,
                     "story_cluster": sc if isinstance(sc, dict) else None}
                    for ts, t, u, a, sid, src, sc in cur.fetchall()]
    except Exception as e:
        logging.error(f"recent_event_verdicts({ticker}) failed: {e}")
        if strict:
            raise
        return []
    finally:
        _put_conn(conn)


def recent_new_fact_items(ticker: str, hours: int) -> list[dict] | None:
    """News items on the ticker (this env) the screener marked new_fact true
    and that reached the analyst in the last `hours`, newest first, from the
    verdict rows' provenance.trigger: [{signal_id, timestamp, title, url,
    title_tone}] (title_tone None on rows from before it was recorded).
    None when the read failed (the buy gate then counts no item)."""
    try:
        conn = _get_conn()
    except Exception as e:
        logging.error(f"recent_new_fact_items({ticker}) failed: {e}")
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, timestamp, provenance->'trigger'->>'title', provenance->'trigger'->>'url', "
                "provenance->'trigger'->>'title_tone' "
                "FROM signals WHERE symbol=%s AND trading_env=%s "
                "AND (signal NOT IN %s OR signal = 'ANALYST_FAILED') "
                "AND provenance->'trigger'->>'path' = 'event' "
                "AND provenance->'trigger'->>'new_fact' = 'true' "
                "AND timestamp > NOW() - make_interval(hours => %s) "
                "ORDER BY timestamp DESC LIMIT 5",
                (ticker, TRADING_ENV, _NON_ANALYST_SIGNALS, int(hours)),
            )
            return [{"signal_id": i, "timestamp": str(ts), "title": (t or "")[:200] or None,
                     "url": u, "title_tone": tone} for i, ts, t, u, tone in cur.fetchall()]
    except Exception as e:
        logging.error(f"recent_new_fact_items({ticker}) failed: {e}")
        return None
    finally:
        _put_conn(conn)


def recent_model_udrs(ticker: str, n: int = 2) -> list[float | None]:
    """The model's upside_downside_ratio on the ticker's last n analyst
    verdicts, newest first (None where it gave none). Trim shadow, A0100-3."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            # Ids first, decision for those rows only (as get_recent_verdicts).
            cur.execute(
                "SELECT s.decision->'model_output'->>'upside_downside_ratio' FROM ("
                "SELECT id, timestamp FROM signals "
                "WHERE symbol=%s AND signal NOT IN %s AND decision IS NOT NULL AND trading_env=%s "
                "ORDER BY timestamp DESC LIMIT %s) k JOIN signals s ON s.id = k.id "
                "ORDER BY k.timestamp DESC",
                (ticker, _NON_ANALYST_SIGNALS, TRADING_ENV, n),
            )
            out = []
            for (v,) in cur.fetchall():
                try:
                    out.append(float(v) if v is not None else None)
                except ValueError:
                    out.append(None)
            return out
    except Exception as e:
        logging.error(f"recent_model_udrs failed: {e}")
        return []
    finally:
        _put_conn(conn)


def last_sell_trade(ticker: str, days: int = 14) -> dict | None:
    """Most recent SELL trade on the ticker within `days`, or None."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT timestamp, reason FROM trades WHERE symbol=%s AND side='SELL' "
                "AND trading_env=%s AND timestamp > NOW() - make_interval(days => %s) "
                "ORDER BY timestamp DESC LIMIT 1",
                (ticker, TRADING_ENV, days),
            )
            row = cur.fetchone()
        return {"timestamp": row[0], "reason": row[1]} if row else None
    except Exception as e:
        logging.error(f"last_sell_trade failed: {e}")
        return None
    finally:
        _put_conn(conn)


def sell_trades_since(ticker: str, since, until=None) -> dict | None:
    """SELL trades on the ticker recorded after `since` and, when given, at or
    before `until` (tz-aware datetimes; `until` keeps this read from seeing
    later sales, though a caller's other reads may be current state):
    {"n", "last_trade_id", "last_recorded_at", "last_reason"},
    or None when there are none. TRIMs count too; the reason text tells them
    apart. Times are trades.timestamp, when the row was written, not the fill
    (a reconciled stop fill is written up to a cycle late) (professor m580).
    Raises on a DB error, so a caller can tell "no sale" from "couldn't
    check" (professor m578)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            sql = ("SELECT COUNT(*) OVER (), id, timestamp, reason FROM trades "
                   "WHERE symbol=%s AND side='SELL' AND trading_env=%s AND timestamp > %s")
            args = [ticker, TRADING_ENV, since]
            if until is not None:
                sql += " AND timestamp <= %s"
                args.append(until)
            cur.execute(sql + " ORDER BY timestamp DESC, id DESC LIMIT 1", tuple(args))
            row = cur.fetchone()
            if row is None:
                return None
            # An ISO string: this goes into the verdict provenance, which
            # is written with plain json.dumps.
            return {"n": int(row[0]), "last_trade_id": row[1],
                    "last_recorded_at": row[2].isoformat() if row[2] is not None else None,
                    "last_reason": (row[3] or "")[:120] or None}
    finally:
        _put_conn(conn)


def sell_trade_since(ticker: str, since, until=None) -> bool:
    """Whether sell_trades_since finds any sale. Raises on a DB error."""
    return sell_trades_since(ticker, since, until) is not None


def buy_trades_since(ticker: str, since, until=None) -> dict | None:
    """BUY trades on the ticker recorded after `since` and, when given, at or
    before `until`: {"n", "last_trade_id", "last_recorded_at"}, or None when
    there are none. A trades row is written for a fill (execution and
    reconcile book filled shares), so None means no buy filled in the span.
    Times are trades.timestamp, when the row was written. One read-only
    transaction under a 3 s statement timeout (it runs on the verdict path,
    agents/plans.py), then rolled back. Raises on a DB error or the timeout,
    so a caller can tell "no fill" from "couldn't check"."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 3000")
            sql = ("SELECT COUNT(*) OVER (), id, timestamp FROM trades "
                   "WHERE symbol=%s AND side='BUY' AND trading_env=%s AND timestamp > %s")
            args = [ticker, TRADING_ENV, since]
            if until is not None:
                sql += " AND timestamp <= %s"
                args.append(until)
            cur.execute(sql + " ORDER BY timestamp DESC, id DESC LIMIT 1", tuple(args))
            row = cur.fetchone()
            if row is None:
                return None
            return {"n": int(row[0]), "last_trade_id": row[1],
                    "last_recorded_at": row[2].isoformat() if row[2] is not None else None}
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        _put_conn(conn)


def get_next_earnings_row(ticker: str) -> tuple | None:
    """(next earnings date, confirmed) from earnings_calendar, or None."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT earnings_date, confirmed FROM earnings_calendar "
                "WHERE ticker=%s AND earnings_date >= CURRENT_DATE "
                "ORDER BY earnings_date ASC LIMIT 1",
                (ticker,),
            )
            row = cur.fetchone()
        return (row[0], bool(row[1])) if row else None
    except Exception as e:
        logging.error(f"get_next_earnings_row failed: {e}")
        return None
    finally:
        _put_conn(conn)


def get_next_earnings(ticker: str, strict: bool = False):
    """Returns the next upcoming earnings date for ticker, or None.
    strict: raise on a DB error instead of returning None, for a caller
    that must tell "no row" from "unknown"."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT earnings_date FROM earnings_calendar "
                "WHERE ticker=%s AND earnings_date >= CURRENT_DATE "
                "ORDER BY earnings_date ASC LIMIT 1",
                (ticker,),
            )
            row = cur.fetchone()
        return row[0] if row else None
    except Exception as e:
        logging.error(f"get_next_earnings failed: {e}")
        if strict:
            raise
        return None
    finally:
        _put_conn(conn)


def get_earnings_claim_dates(ticker: str, as_of, timeout_ms: int = 500) -> dict:
    """Every earnings date this DB knows for ticker, by source, for the
    record-only earnings-claim check (earnings_claim.py):
    {"earnings_calendar": [...], "earnings_calendar_history": [...],
    "earnings_consensus_history": [...]}, each a sorted list of distinct
    dates. earnings_calendar is its current rows (past and future); the two
    history tables are limited to rows recorded or fetched at or before
    as_of; earnings_consensus_history is the stored yfinance
    next_earnings_date. One round trip (SET LOCAL statement_timeout and the
    SELECT together) under timeout_ms; read only (rolled back). Raises on any
    error, a timeout included: the caller records it."""
    out = {"earnings_calendar": [], "earnings_calendar_history": [],
           "earnings_consensus_history": []}
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SET LOCAL statement_timeout = %s; "
                "SELECT DISTINCT 'earnings_calendar', earnings_date FROM earnings_calendar "
                "WHERE ticker=%s AND earnings_date IS NOT NULL "
                "UNION SELECT DISTINCT 'earnings_calendar_history', earnings_date "
                "FROM earnings_calendar_history WHERE ticker=%s AND recorded_at <= %s "
                "UNION SELECT DISTINCT 'earnings_consensus_history', next_earnings_date "
                "FROM earnings_consensus_history WHERE ticker=%s AND source='yfinance' "
                "AND next_earnings_date IS NOT NULL AND fetched_at <= %s",
                (int(timeout_ms), ticker, ticker, as_of, ticker, as_of),
            )
            rows = cur.fetchall()
        conn.rollback()
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        _put_conn(conn)
    for src, d in rows:
        out[src].append(d)
    for v in out.values():
        v.sort()
    return out


def get_earnings_around(tickers: list[str], days_ahead: int = 4, days_back: int = 4) -> dict:
    """{ticker: earnings_date} for tickers with an earnings_calendar row in
    [today - days_back, today + days_ahead], nearest date per ticker. Feeds
    the pre/post-earnings position review (crew.review_all_held_positions).
    4 calendar days covers T-2 and T+1 in trading days across a weekend."""
    if not tickers:
        return {}
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT ON (ticker) ticker, earnings_date FROM earnings_calendar "
                "WHERE ticker = ANY(%s) "
                "AND earnings_date BETWEEN CURRENT_DATE - %s AND CURRENT_DATE + %s "
                "ORDER BY ticker, ABS(earnings_date - CURRENT_DATE), earnings_date",
                (list(tickers), days_back, days_ahead),
            )
            return {r[0]: r[1] for r in cur.fetchall()}
    except Exception as e:
        conn.rollback()
        logging.error(f"get_earnings_around failed: {e}")
        return {}
    finally:
        _put_conn(conn)


def is_near_earnings(ticker: str, days: int = 5, strict: bool = False) -> bool | None:
    """Returns True if ticker has an earnings date within `days` calendar days.
    On a DB error returns False, or None with strict=True so the earnings
    blackout can fail closed (limitations audit 2026-10-28, finding 11)."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM earnings_calendar "
                "WHERE ticker=%s AND earnings_date >= CURRENT_DATE "
                "AND earnings_date <= CURRENT_DATE + INTERVAL '%s days' LIMIT 1",
                (ticker, days),
            )
            return cur.fetchone() is not None
    except Exception as e:
        logging.error(f"is_near_earnings failed: {e}")
        return None if strict else False
    finally:
        _put_conn(conn)


def get_earnings_in_range(start, end) -> list[dict]:
    """All watchlist tickers with an earnings_calendar row in [start, end]
    (inclusive), for sector-level earnings-cluster detection (2026-08-30,
    user request) -- ingestion.sector_calendar.refresh_sector_calendar()
    groups these by GICS sector to flag "3+ of a sector's names report
    within the same week" as its own sector-scope catalyst event, distinct
    from any single ticker's own earnings date."""
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ticker, earnings_date, confirmed FROM earnings_calendar "
                "WHERE earnings_date >= %s AND earnings_date <= %s "
                "ORDER BY earnings_date ASC",
                (start, end),
            )
            rows = cur.fetchall()
        return [{"ticker": r[0], "earnings_date": r[1], "confirmed": r[2]} for r in rows]
    except Exception as e:
        logging.error(f"get_earnings_in_range failed: {e}")
        return []
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Scanner candidates
# ---------------------------------------------------------------------------

def log_scanner_candidate(
    ticker: str,
    scan_type: str,
    composite_score: int,
    technical_score: int,
    momentum_score: int,
    catalyst_score: int,
    thesis_alignment_score: int,
    priority: str,
    catalyst_detail: str,
    passed_to_analyst: bool,
    regime_at_scan: str,
    setup_category: str | None = None,
    setup_triggered: bool | None = None,
    setup_gates_detail: dict | None = None,
    regime_detail: dict | None = None,
) -> None:
    base = (
        "INSERT INTO scanner_candidates "
        "(ticker, scan_type, composite_score, technical_score, momentum_score, "
        "catalyst_score, thesis_alignment_score, priority, catalyst_detail, "
        "passed_to_analyst, regime_at_scan, setup_category, setup_triggered, setup_gates_detail{extra}) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s{ph})"
    )
    values = (
        ticker, scan_type, composite_score, technical_score, momentum_score,
        catalyst_score, thesis_alignment_score, priority, catalyst_detail,
        passed_to_analyst, regime_at_scan, setup_category, setup_triggered,
        psycopg2.extras.Json(_finite_json(setup_gates_detail))
        if setup_gates_detail is not None else None,
    )
    conn = _get_conn()
    try:
        try:
            with conn.cursor() as cur:
                cur.execute(base.format(extra=", regime_detail", ph=",%s"),
                            values + (psycopg2.extras.Json(_finite_json(regime_detail))
                                      if regime_detail is not None else None,))
        except Exception as e:
            # Usually migration 61 not applied yet: log the row without it,
            # and say why (professor m59).
            logging.warning(f"[{ticker}] scanner row without regime_detail: {e}")
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(base.format(extra="", ph=""), values)
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"log_scanner_candidate failed: {e}")
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# Watchlist candidates (new-ticker discovery — agents/candidate_scanner.py)
# ---------------------------------------------------------------------------

def log_watchlist_candidate(
    ticker: str,
    gics_sector: str | None,
    movement_score: int,
    thesis_match_score: int,
    composite_score: int,
    matched_thesis: str | None,
    notes: str,
) -> None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO watchlist_candidates "
                "(ticker, gics_sector, movement_score, thesis_match_score, "
                "composite_score, matched_thesis, notes) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (ticker, gics_sector, movement_score, thesis_match_score,
                 composite_score, matched_thesis, notes),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"log_watchlist_candidate failed: {e}")
    finally:
        _put_conn(conn)


def get_recent_watchlist_candidates(days: int = 7, limit: int = 25) -> list[dict]:
    """Latest scan's top candidates, deduped to each ticker's most recent
    row (a ticker can appear across multiple weekly scans)."""
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT DISTINCT ON (ticker) ticker, gics_sector, movement_score, "
                "thesis_match_score, composite_score, matched_thesis, notes, scanned_at "
                "FROM watchlist_candidates "
                "WHERE scanned_at > NOW() - (%s || ' days')::interval "
                "ORDER BY ticker, scanned_at DESC",
                (days,),
            )
            rows = cur.fetchall()
        rows.sort(key=lambda r: r["composite_score"], reverse=True)
        return rows[:limit]
    except Exception as e:
        logging.error(f"get_recent_watchlist_candidates failed: {e}")
        return []
    finally:
        _put_conn(conn)


# ---------------------------------------------------------------------------
# News headlines (public research site's News section)
# ---------------------------------------------------------------------------

def log_news_item(ticker: str, title: str, url: str, image_url: str | None = None) -> None:
    conn = _get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO news_log (ticker, title, url, image_url) VALUES (%s,%s,%s,%s)",
                (ticker, title, url, image_url),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logging.error(f"log_news_item failed: {e}")
    finally:
        _put_conn(conn)


def get_recent_news(limit: int = 30) -> list[dict]:
    """Latest headlines across the whole watchlist, newest first."""
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT ticker, title, url, image_url, published_at FROM news_log "
                "ORDER BY published_at DESC LIMIT %s",
                (limit,),
            )
            return cur.fetchall()
    except Exception as e:
        logging.error(f"get_recent_news failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_recent_news_for_ticker(ticker: str, limit: int = 15) -> list[dict]:
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT ticker, title, url, image_url, published_at FROM news_log "
                "WHERE ticker = %s ORDER BY published_at DESC LIMIT %s",
                (ticker.upper(), limit),
            )
            return cur.fetchall()
    except Exception as e:
        logging.error(f"get_recent_news_for_ticker({ticker}) failed: {e}")
        return []
    finally:
        _put_conn(conn)


def get_industry_beta_bulk(tickers: list[str]) -> dict[str, dict] | None:
    """{ticker: {"industry", "sector", "beta"}} from the fundamentals table
    (Yahoo's industry and sector labels; beta as Yahoo reports it), for the
    portfolio-book planners. Missing tickers are absent; a value Yahoo didn't
    give is None. Read-only. None on a failed read."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 10000")
            cur.execute("SELECT ticker, industry, sector, beta FROM fundamentals WHERE ticker = ANY(%s)",
                        (list(tickers),))
            rows = cur.fetchall()
        conn.commit()
        return {r[0]: {"industry": r[1], "sector": r[2],
                       "beta": float(r[3]) if r[3] is not None else None} for r in rows}
    except Exception as e:
        logging.error(f"get_industry_beta_bulk failed: {e}")
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn is not None:
            _put_conn(conn)
