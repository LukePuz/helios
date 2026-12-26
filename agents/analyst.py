"""
Analyst Agent — deep thesis evaluation using the local LLM.

Evaluates scanner candidates and event-triggered opportunities.
Produces a structured recommendation matching analyst_agent.md spec:
  action: OPEN | ADD | HOLD | TRIM | EXIT | WATCH | PASS
  conviction: 1-10 integer
  thesis_bucket: Compounder | Accelerator | Moonshot
  expectation_gap, catalyst, valuation, upside_downside_ratio, key_risks

Designed for 72B model reasoning quality; degrades gracefully on smaller models.
"""
import json
import logging
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import time as _time
import requests
from dotenv import load_dotenv

load_dotenv(dotenv_path=Path(__file__).parent.parent / ".env")

log = logging.getLogger(__name__)

try:
    from config import MIN_EXPECTED_RETURN_PCT_PER_WEEK, SETUP_GATES_ENABLED
except ImportError:
    MIN_EXPECTED_RETURN_PCT_PER_WEEK = 1.0
    SETUP_GATES_ENABLED = False

OLLAMA_HOST   = os.getenv("OLLAMA_HOST",    "http://localhost:11434")
ANALYST_MODEL = os.getenv("ANALYST_MODEL",  "qwen2.5:72b")

# qwen2.5 3b/7b/72b all support this context length natively — raised from
# the previous 8192, which risked silent truncation once briefs got large.
_NUM_CTX = 32768
_BRIEF_MAX_CHARS = 24_000  # ~6k tokens; the token-budget guard handles the rest


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------

_SUBSCORE_LABELS = {
    "thesis_strength":       "thesis_strength",
    "catalyst_quality":      "catalyst_quality",
    "valuation_risk_reward": "valuation_risk_reward",
    "data_completeness":     "data_completeness",
}


def _track_record_since() -> str | None:
    """The track record's date bound, for provenance (professor C35)."""
    try:
        import db
        return db.track_record_since()
    except Exception:
        return None


def _build_track_record_text() -> str:
    """
    Realized win-rate and alpha-vs-SPY by conviction level AND by each 1-5
    sub-score, so the model can weigh its own stated confidence — and each
    individual component of it — against how it has actually performed.
    Returns "" when there isn't enough closed-trade history yet.

    The per-dimension breakdown is the actual point of having sub-scores at
    all: "conviction-8 calls win 55%" doesn't say why, but "catalyst_quality
    -5 calls win 70%, valuation_risk_reward-5 calls only win 45%" tells the
    model specifically which kind of judgment to trust more.
    """
    try:
        import db
        calibration = db.get_conviction_calibration()
    except Exception:
        return ""

    rows = [c for c in calibration if c.get("total")]
    if not rows:
        return ""

    lines = ["Historical calibration — realized outcome by conviction you stated at entry:"]
    for c in rows:
        alpha = c.get("avg_alpha_pct")
        alpha_str = f"{alpha:+.1%} alpha vs SPY" if alpha is not None else "alpha unknown"
        lines.append(
            f"  Conviction {c['conviction']}/10: {c['total']} closed trades, "
            f"{c['win_rate']:.0%} win rate, {alpha_str}"
        )

    for field, label in _SUBSCORE_LABELS.items():
        try:
            sub_rows = [r for r in db.get_subscore_calibration(field) if r.get("total")]
        except Exception:
            sub_rows = []
        if not sub_rows:
            continue
        lines.append(f"\nBy {label} (1-5):")
        for r in sub_rows:
            alpha = r.get("avg_alpha_pct")
            alpha_str = f"{alpha:+.1%} alpha vs SPY" if alpha is not None else "alpha unknown"
            lines.append(
                f"  {label}={r['score']}: {r['total']} closed trades, "
                f"{r['win_rate']:.0%} win rate, {alpha_str}"
            )

    lines.append(
        "\nWeigh this record when you state your own conviction and sub-scores — if past "
        "conviction-9 calls realized a much lower win rate than 9/10 implies, or one specific "
        "sub-score consistently overstates its dimension, that overconfidence should be "
        "corrected now, specifically on the dimension the data shows is miscalibrated."
    )
    return "\n".join(lines)


def _estimate_tokens(text: str) -> int:
    """Rough heuristic (~4 chars/token) — good enough for a budget guard, not exact."""
    return len(text) // 4


# Reserved for the model's own output (num_predict) plus a safety margin so
# the budget check doesn't cut it razor-thin.
_NUM_PREDICT = 1600  # was 1200; headroom now that action/conviction come last
_OUTPUT_TOKEN_RESERVE = _NUM_PREDICT + 300


_PROVENANCE_STATIC: dict | None = None


_GIT_DEADLINE_S = 15.0   # total for one _git_code_sha (three git commands)


def _git_code_sha() -> dict:
    """Commit identity of the checkout, read once at import so it names the
    code this process loaded, not whatever is checked out when the first
    analysis runs (professor 0k, 2026-10-28).

    code_sha: last commit that touched anything outside research-log/ (from
    2026-10-28; before, it was HEAD, usually the research-log commit after
    the code commit). head_sha: HEAD. Both get -dirty if the checkout has
    uncommitted tracked changes outside research-log/ or untracked .py files,
    including ones inside untracked directories (untracked modules
    running live was the C2 failure mode; professor C3-residual)."""
    import subprocess
    import time
    repo = str(Path(__file__).resolve().parent.parent)
    deadline = time.monotonic() + _GIT_DEADLINE_S

    def git(*args):
        # Up to 10 s and one retry per command: under 72B load with swap in
        # use, a 5 s limit timed out and the disk check then read as "not
        # mixed" (M190). All three commands share one _GIT_DEADLINE_S budget,
        # so a check never blocks longer than that; no retry once it's spent.
        for attempt in (1, 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                raise subprocess.TimeoutExpired(["git", *args], 0)
            try:
                return subprocess.run(["git", "-C", repo, *args], capture_output=True,
                                      text=True, timeout=min(10.0, remaining)).stdout
            except subprocess.TimeoutExpired:
                if attempt == 2:
                    raise
    try:
        head = git("rev-parse", "--short=12", "HEAD").strip()
        code = git("log", "-1", "--format=%h", "--abbrev=12", "--", ".",
                   ":(exclude)research-log").strip()
        # Not stripped: porcelain's leading space is part of the XY column.
        # --untracked-files=all lists each file in a new untracked directory;
        # the default collapses it to "?? pkg/", which has no .py suffix, so
        # an untracked package imported live read as clean (professor M186).
        status = git("status", "--porcelain", "--untracked-files=all").splitlines()
        dirty = "-dirty" if [l for l in status
                             if not l[3:].startswith("research-log/")
                             and (not l.startswith("??") or l.rstrip().endswith(".py"))] else ""
        return {"code_sha": (code + dirty) if code else None,
                "head_sha": (head + dirty) if head else None}
    except Exception:
        return {"code_sha": None, "head_sha": None}


_CODE_SHA = _git_code_sha()
# This process at the moment _CODE_SHA was read (M181).
_BOOT = {"pid": os.getpid(), "code_read_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
_DISK_CHECK: dict = {"at": 0.0, "value": None}


def _file_sha(path: Path) -> str | None:
    import hashlib
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    except Exception:
        return None


def _venv_record() -> dict:
    """A hash of the installed distributions (name==version, sorted, the
    content of `pip freeze` for normal installs) read from package metadata,
    without running pip (m248)."""
    import hashlib
    from importlib import metadata
    try:
        pkgs = sorted({f"{(d.metadata['Name'] or '').lower()}=={d.version}"
                       for d in metadata.distributions()})
        return {"venv_sha": hashlib.sha256("\n".join(pkgs).encode()).hexdigest()[:12],
                "venv_packages": len(pkgs)}
    except Exception as e:
        return {"venv_sha": None, "venv_error": type(e).__name__}


# Installed versions of the libraries a verdict's inputs and routing go
# through (m4): key -> distribution names tried in order (psycopg2 is often
# installed as psycopg2-binary). Read once per process.
_LIB_DISTS = {"ib_async": ("ib_async",), "ib_insync": ("ib_insync",), "yfinance": ("yfinance",),
              "celery": ("celery",), "kombu": ("kombu",),
              "psycopg2": ("psycopg2", "psycopg2-binary")}
_LIB_VERSIONS: dict = {}


def _lib_versions() -> dict:
    """{key: installed version or None} for _LIB_DISTS, from package metadata,
    cached. Never raises."""
    if not _LIB_VERSIONS:
        from importlib import metadata
        out = {}
        for key, dists in _LIB_DISTS.items():
            out[key] = None
            for dist in dists:
                try:
                    out[key] = metadata.version(dist)
                    break
                except Exception:
                    continue
        _LIB_VERSIONS.update(out)
    return dict(_LIB_VERSIONS)


def boot_record(service: str) -> dict:
    """What a process started with (M181): commit, dirty flag, service, pid,
    process start time, plus hashes of inputs code_sha can't see (m248): the
    S&P 500 universe cache (gitignored) and the installed packages, and
    spill_path_default (the db-write spill is at the repo default path)."""
    import platform
    import sys
    started = None
    try:
        import psutil
        started = datetime.fromtimestamp(psutil.Process().create_time(), timezone.utc
                                         ).isoformat(timespec="seconds")
    except Exception:
        pass
    code = _CODE_SHA.get("code_sha")
    repo = Path(__file__).resolve().parent.parent
    # True when the db-write spill goes to the repo default, i.e.
    # HELIOS_DB_SPILL_PATH (a test-suite override) is not in effect.
    spill_default = None
    try:
        import db
        spill_default = (Path(db._SPILL_PATH).resolve()
                         == (Path(db.__file__).parent / "logs" / "db_write_spill.jsonl").resolve())
    except Exception:
        pass
    # A TRACK_RECORD_SINCE set but rejected (not a YYYY-MM-DD date) leaves the
    # track record unbounded; the boot row shows it, not only the log (61).
    trs = None
    try:
        import config
        import db
        raw = (getattr(config, "TRACK_RECORD_SINCE", "") or "").strip()
        trs = {"set": raw or None, "applied": db.track_record_since()}
        trs["rejected"] = bool(raw) and trs["applied"] is None
    except Exception:
        pass
    return {"service": service, "pid": os.getpid(), "process_started_at": started,
            "spill_path_default": spill_default, "track_record_since": trs,
            "db_port": os.getenv("SUPABASE_PORT", "5432"),
            "code_read_at": _BOOT["code_read_at"], "code_read_pid": _BOOT["pid"],
            "code_sha": code, "head_sha": _CODE_SHA.get("head_sha"),
            "dirty": code.endswith("-dirty") if code else None,
            "sp500_cache_sha": _file_sha(repo / "ingestion" / ".sp500_cache.json"),
            "python": platform.python_version(), "executable_in_venv": sys.prefix != sys.base_prefix,
            **_venv_record()}


def record_boot(service: str) -> dict | None:
    """Write the boot row: activity_feed stage 'boot'. Log-only; never raises.
    Uses a one-off connection (db.log_boot_activity), not the pool, because
    it runs in a Celery parent before the pool forks."""
    try:
        rec = boot_record(service)
    except Exception as e:
        log.warning(f"boot record unavailable: {e}")
        return None
    try:
        # Duplicate and unparsed watchlist rows, logged loudly (audit
        # 2026-11-07 15:07 #4). Which row loads is unchanged.
        import watchlist_check
        rec["watchlist_issues"] = watchlist_check.check_and_warn()
    except Exception as e:
        log.warning(f"watchlist check unavailable: {e}")
    try:
        # The bracket and limit entry paths book an assumed fill and aren't
        # safe to enable yet (audit 2026-11-07 17:17 #4): say if one is on.
        import config
        rec["use_bracket_orders"] = bool(config.USE_BRACKET_ORDERS)
        if rec["use_bracket_orders"]:
            log.warning("USE_BRACKET_ORDERS is on: the bracket entry path assumes the requested size filled")
    except Exception as e:
        log.warning(f"bracket flag unreadable: {e}")
    try:
        # Which options backend runs: with the Unusual Whales key set the
        # implied-move shadow writes no rows (SEF 158b). A bool, never the key.
        from ingestion.options_flow import _KEY_CONFIGURED
        rec["options_backend"] = "unusual_whales" if _KEY_CONFIGURED else "free_yfinance"
    except Exception as e:
        log.warning(f"options backend unreadable: {e}")
    try:
        import db
        db.log_boot_activity(f"{service} started at {rec.get('code_sha')} (pid {rec['pid']})", rec)
    except Exception as e:
        log.warning(f"boot row not written: {e}")
    return rec
# Template hashes, filled in at the end of this module's import (they hash
# functions defined below), so they describe the code this process loaded
# at the same moment as _CODE_SHA, not the files on disk at the first
# verdict (M187). See _template_shas().
_TEMPLATE_SHAS: dict = {}


def _code_mixed_check() -> dict:
    """HEAD on disk now vs the HEAD this process read at import. Modules
    imported later come from the files on disk, so a difference means this
    process may be running a mix of commits (professor M75, 2026-10-29: a
    pull without a restart). Cached 60 s; one git call per minute at most.
    code_mixed is None, not False, when either commit can't be read (a git
    timeout or error): unknown must not read as "not mixed" (M190)."""
    import time
    now = time.monotonic()
    if _DISK_CHECK["value"] is None or now - _DISK_CHECK["at"] > 60:
        disk_all = _git_code_sha()
        # code_sha (last commit outside research-log/, -dirty kept) so a
        # log-only pull isn't flagged and a hot edit is (professor M75 b, c).
        disk, boot = disk_all.get("code_sha"), _CODE_SHA.get("code_sha")
        _DISK_CHECK.update(at=now, value={
            "disk_head_sha": disk_all.get("head_sha"),
            "disk_code_sha": disk,
            "code_mixed": (disk != boot) if (disk and boot) else None,
        })
    return _DISK_CHECK["value"]


def _rule_shadows(ticker: str, action: str, brief: str) -> dict | None:
    """Log-only checks of rules Luke wants watched before they can block
    (D13-D15, 10-29): a buy soon after selling the name, a buy with no
    earnings date on file, and a Moonshot ADD below the recorded entry
    (average down). Recorded on OPEN/ADD verdicts only. Never raises."""
    if action not in ("OPEN", "ADD"):
        return None
    out = {}
    try:
        import db
        from datetime import datetime, timezone
        sell = db.last_sell_trade(ticker, days=14)
        out["recent_exit_days"] = ((datetime.now(timezone.utc) - sell["timestamp"]).days
                                   if sell else None)
        out["recent_exit_reason"] = (sell["reason"] or "")[:80] if sell else None
        out["earnings_date_missing"] = db.get_next_earnings_row(ticker) is None
        stop = db.get_position_stop(ticker)
        from agents.plans import brief_price
        price = brief_price(brief)
        out["average_down_moonshot"] = bool(
            action == "ADD" and stop and stop.get("thesis_bucket") == "Moonshot"
            and price and price < stop["entry_price"])
    except Exception as e:
        out["error"] = str(e)[:120]
    return out


_TRIM_SHADOW_STREAK = 3   # reviews in a row with UDR below 1


def _trim_shadow(ticker: str, action: str, parsed: dict, brief: str) -> dict | None:
    """Log-only (audit A0100-3): a held name the model keeps at HOLD/WATCH
    while its own upside/downside is below 1 on several reviews in a row, or
    whose price has reached its plan target. Asymmetry is only checked at
    entry today, so a fully priced holding is never trimmed. Never raises."""
    if action not in ("HOLD", "WATCH"):
        return None
    try:
        import db
        from agents.plans import brief_price
        if db.get_position_stop(ticker) is None:
            return None
        udr = parsed.get("upside_downside_ratio")
        udr = float(udr) if isinstance(udr, (int, float)) else None
        history = [udr] + db.recent_model_udrs(ticker, _TRIM_SHADOW_STREAK - 1)
        streak = 0
        for v in history:
            if v is None or v >= 1:
                break
            streak += 1
        plan = db.get_active_plan(ticker)
        price = brief_price(brief)
        at_target = bool(plan and plan.get("target_price") and price and price >= plan["target_price"])
        return {"udr": udr, "udr_below_1_streak": streak, "at_plan_target": at_target,
                "would_trim_review": streak >= _TRIM_SHADOW_STREAK or at_target}
    except Exception as e:
        return {"error": str(e)[:120]}


_ENTRY_UDR_FLOOR = 2.0   # keep equal to the OPEN/ADD UDR gate in analyze_candidate
_MIN_DISTINCT_SOURCES = 2   # the corroboration gate's bar; the records below read it too


def _hold_fails_entry_rule(action: str, udr, parsed: dict, candidate: dict,
                           conviction=None, source_count=None) -> dict | None:
    """Log-only (audit 2026-11-02 19:27 #4, roadmap 01(c)): a HOLD on a held
    name faces no "would I buy it today" check, so a holding whose UDR has
    fallen under the OPEN/ADD floor is kept anyway. Records whether this
    HOLD would fail the entry rule (a would-trim). `udr` is the value the
    entry gate reads (a missing UDR reads as 0 there too). Final HOLD
    verdicts only: a HOLD on an unheld name is already a WATCH. Nothing
    routes on it. Never raises.

    Scope (professor m270): `fails` tests only the entry rule's UDR clause
    (UDR under _ENTRY_UDR_FLOOR). The full OPEN/ADD rule also needs
    conviction >= 5 and corroboration, which this does not test; `checks`
    names the clause tested, and `conviction` is recorded so the conviction
    clause can be applied later. `source_count` (count_distinct_sources, the
    corroboration gate's own count) and `sources_ok` (>= 2) record the third
    clause the same way (audit 11-06 09:31 #2); `fails` is unchanged."""
    if action != "HOLD":
        return None
    try:
        import math
        u = float(udr)
        raw = (parsed or {}).get("upside_downside_ratio")
        fails = (u < _ENTRY_UDR_FLOOR) if math.isfinite(u) else None
        return {"fails": fails, "would_trim": fails, "udr": u if math.isfinite(u) else None,
                "udr_floor": _ENTRY_UDR_FLOOR, "checks": "udr_floor_only",
                "conviction": conviction,
                "source_count": source_count,
                "sources_ok": (source_count >= _MIN_DISTINCT_SOURCES) if isinstance(source_count, int) else None,
                "udr_stated": isinstance(raw, (int, float)) and not isinstance(raw, bool),
                "held_at_gate": (candidate or {}).get("held")}
    except Exception as e:
        return {"error": str(e)[:120]}


def _udr_check(parsed: dict, brief: str) -> dict:
    """Log-only (audit A0700-5): the gate uses the UDR the model writes,
    which swings 1.1-2.9 on one name within minutes. Recompute it from the
    model's own % fields and from its dollar targets against the brief's
    price, and flag when the 2.0 gate would decide differently. Never raises."""
    import math

    def num(v):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    try:
        from agents.plans import _dollars, brief_price
        model = num(parsed.get("upside_downside_ratio"))
        up, down = num(parsed.get("expected_return_pct")), num(parsed.get("expected_downside_pct"))
        from_pcts = round(up / abs(down), 2) if up is not None and down else None
        val = parsed.get("valuation") if isinstance(parsed.get("valuation"), dict) else {}
        target, floor = _dollars(val.get("bull_case_target")), _dollars(val.get("downside_scenario"))
        price = brief_price(brief)
        from_targets = (round((target - price) / (price - floor), 2)
                        if price and target and floor and target > price > floor else None)
        computed = [v for v in (from_pcts, from_targets) if v is not None]
        # Price at which the model's own target/floor give 2:1 (audit A2059-2):
        # a WATCH under the gate becomes "buy at X"; touches are scored offline.
        p2 = round((target + 2 * floor) / 3, 2) if target and floor and target > floor else None
        return {"model": model, "from_pcts": from_pcts, "from_targets": from_targets,
                "gate_disagrees": (model is not None and bool(computed)
                                   and any((v >= 2.0) != (model >= 2.0) for v in computed)),
                "price_for_2r": p2,
                "price_for_2r_pct": round((p2 / price - 1) * 100, 2) if p2 and price else None}
    except Exception as e:
        return {"error": str(e)[:120]}


def _udr_structural(ticker: str, parsed: dict, udr, brief: str) -> dict:
    """Log-only: the reward-to-risk from compile_plan's structural levels,
    (t1 - price) / (price - structural_stop) and the same with t2, next to
    the model's own upside_downside_ratio (`udr`, the value the gate reads).
    A ratio is None unless stop < price < target. One DB read (the trade
    ladder). Nothing routes on it. Never raises."""
    import math

    def num(v):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    out = {"udr_structural": None, "udr_structural_t2": None}
    try:
        raw = (parsed or {}).get("upside_downside_ratio")
        out.update(model_udr=num(udr),
                   model_udr_stated=isinstance(raw, (int, float)) and not isinstance(raw, bool))
        import db
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from agents.plans import brief_price, compile_plan
        price = num(brief_price(brief))
        if not price or price <= 0:
            out["why_null"] = "no price in the brief"
            return out
        compiled = compile_plan(parsed, price, db.get_trade_ladder(ticker), None,
                                datetime.now(ZoneInfo("America/New_York")).date())
        stop, t1, t2 = (num(compiled.get(k)) for k in ("structural_stop", "t1", "t2"))
        out.update(price=price, structural_stop=stop, t1=t1, t2=t2,
                   plan_source=compiled.get("source"),
                   stop_from_support=compiled.get("support_types") is not None)
        if stop is not None and t1 is not None and stop < price < t1:
            out["udr_structural"] = round((t1 - price) / (price - stop), 2)
        if stop is not None and t2 is not None and stop < price < t2:
            out["udr_structural_t2"] = round((t2 - price) / (price - stop), 2)
        if out["udr_structural"] is None:
            out["why_null"] = ("no structural stop" if stop is None else "no t1" if t1 is None
                               else "levels not stop < price < t1")
        return out
    except Exception as e:
        out["error"] = str(e)[:120]
        return out


_PENDING_ENTRY_MIN_CONVICTION = 6
_PENDING_ENTRIES_KEY = "pending_entries_shadow_{env}"
_PENDING_ENTRIES_MAX = 200
_PENDING_PRUNE_GRACE_DAYS = 14   # the checker logs an expired row before the entry is pruned


def _level_in_zone(lv: dict, price) -> bool | None:
    """Whether price already meets a pending-entry level (at or under an
    at_or_below level, at or over an at_or_above one); None without a
    price."""
    try:
        price, level = float(price), float(lv["level"])
    except (TypeError, ValueError, KeyError):
        return None
    return price <= level if lv.get("side") == "at_or_below" else price >= level


def _pending_entry_shadow(ticker: str, action: str, conviction: int, model_action: str,
                          parsed: dict, brief: str) -> dict | None:
    """Log-only (audit 2026-11-02 19:27 #2, roadmap 01(c)): a c>=6 WATCH, or
    an OPEN/ADD the gates turned into a WATCH, leaves no pending entry, so
    whether its level was ever reached is never known. This records the
    entry levels the plans already carry:
      plan_entry    the active plan row's entry, as plans.plan_says reads it
                    (a buy at or under entry x 1.05)
      price_for_2r  the price where the model's own target and floor give
                    2:1 (_udr_check, audit A2059-2), a buy at or under
      add_trigger   compile_plan's breakout level, a close at or over
    and the expiry (compile_plan's time_stop: catalyst + grace, or the
    bucket horizon). Each level carries the bar field the checker tests
    (price_field: low / high, close for add_trigger) and
    in_zone_at_verdict, whether the verdict price already met it. tasks._check_pending_entries logs would_fill against
    daily bars later. None when the verdict doesn't qualify. Nothing
    routes on it. Never raises."""
    gated = model_action in ("OPEN", "ADD") and action == "WATCH"
    if not (gated or (action == "WATCH" and conviction >= _PENDING_ENTRY_MIN_CONVICTION)):
        return None
    out = {"recorded": False, "trigger": "gated_down" if gated else "watch_c6",
           "model_action": model_action, "conviction": conviction}
    try:
        import db
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from agents.plans import brief_price, compile_plan
        price = brief_price(brief)
        if not price:
            out["why_not"] = "no price in the brief"
            return out
        today = datetime.now(ZoneInfo("America/New_York")).date()
        compiled = compile_plan(parsed, price, db.get_trade_ladder(ticker), None, today)
        plan = db.get_active_plan(ticker)
        levels = {}
        if plan and plan.get("entry_price"):
            levels["plan_entry"] = {"side": "at_or_below",
                                    "level": round(float(plan["entry_price"]) * 1.05, 2),
                                    "plan_id": plan.get("id")}
        p2 = _udr_check(parsed, brief).get("price_for_2r")
        if p2:
            levels["price_for_2r"] = {"side": "at_or_below", "level": float(p2)}
        if compiled.get("add_trigger"):
            # compile_plan defines it as a close above t1's band
            levels["add_trigger"] = {"side": "at_or_above", "level": float(compiled["add_trigger"]),
                                     "price_field": "close"}
        for lv in levels.values():
            lv.setdefault("price_field", "low" if lv["side"] == "at_or_below" else "high")
            # already met at the verdict price, so it can "fill" by
            # construction on the next bar (professor M208)
            lv["in_zone_at_verdict"] = _level_in_zone(lv, price)
        out.update(price=price, et_date=today.isoformat(), expires=compiled.get("time_stop"),
                   levels=levels, structural_stop=compiled.get("structural_stop"),
                   invalidation_analyst=compiled.get("invalidation_analyst"))
        if out["expires"] in (None, "", "None"):
            out["expires"] = None
            out["why_not"] = "no_expiry"
            return out
        if not levels:
            out["why_not"] = "no entry level in the plans"
            return out
        out["recorded"] = True
        return out
    except Exception as e:
        out["error"] = str(e)[:120]
        return out


_PENDING_LATER_MAX = 20   # later verdicts kept per pending entry


def _note_later_verdict(ticker: str, signal_id, action: str | None) -> None:
    """A verdict that records no pending entry leaves the ticker's old one
    in place (professor m269). Append it to that entry's later_verdicts
    (signal_id, ET date, final action), so a would_fill after, say, a real
    OPEN can be told apart later. Log-only. Never raises."""
    try:
        import db
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from config import TRADING_ENV
        key = _PENDING_ENTRIES_KEY.format(env=TRADING_ENV)
        book = json.loads(db.get_state_strict(key, "") or "{}")
        e = book.get(ticker) if isinstance(book, dict) else None
        if not isinstance(e, dict):
            return
        sid = signal_id if isinstance(signal_id, int) and not isinstance(signal_id, bool) else None
        later = [v for v in (e.get("later_verdicts") or []) if isinstance(v, dict)]
        later.append({"signal_id": sid, "action": action,
                      "et_date": datetime.now(ZoneInfo("America/New_York")).date().isoformat()})
        e["later_verdicts"] = later[-_PENDING_LATER_MAX:]
        db.set_state(key, json.dumps(book, default=str))
    except Exception as ex:
        log.debug(f"[{ticker}] pending entry later-verdict note failed: {ex}")


def _store_pending_entry(ticker: str, rec: dict | None, signal_id,
                         action: str | None = None) -> None:
    """Keep a recorded pending entry in system_state (one per ticker), for
    tasks._check_pending_entries. A verdict that records none is noted on
    the ticker's existing entry instead (_note_later_verdict). Only the analyst writes the key (the LLM
    worker runs one task at a time); the checker only reads it, so there is
    no write race. Entries are pruned _PENDING_PRUNE_GRACE_DAYS after their
    expiry, so the checker has logged their expired row first. A newer
    verdict that replaces a ticker's entry, or the size cap evicting one,
    writes an entry_shadow row (superseded / evicted) so that outcome is
    censored, not lost. Log-only. Never raises."""
    try:
        if not rec or not rec.get("recorded"):
            _note_later_verdict(ticker, signal_id, action)
            return
        import db
        from datetime import date, datetime, timedelta, timezone
        from config import TRADING_ENV
        key = _PENDING_ENTRIES_KEY.format(env=TRADING_ENV)
        try:
            book = json.loads(db.get_state_strict(key, "") or "{}")
        except (TypeError, ValueError):
            book = {}
        if not isinstance(book, dict):
            book = {}
        today = rec["et_date"]
        keep_from = (date.fromisoformat(today) - timedelta(days=_PENDING_PRUNE_GRACE_DAYS)).isoformat()
        book = {t: e for t, e in book.items()
                if isinstance(e, dict) and str(e.get("expires") or "9999") >= keep_from}
        sid = signal_id if isinstance(signal_id, int) and not isinstance(signal_id, bool) else None
        dropped = []
        if ticker in book:
            dropped.append((ticker, book[ticker], "superseded"))
        book[ticker] = {**{k: rec.get(k) for k in ("trigger", "model_action", "conviction", "price",
                                                   "et_date", "expires", "levels")},
                        "signal_id": sid, "at": datetime.now(timezone.utc).isoformat()}
        if len(book) > _PENDING_ENTRIES_MAX:
            ordered = [kv for kv in sorted(book.items(), key=lambda kv: kv[1].get("at") or "")
                       if kv[0] != ticker]
            cut = len(book) - _PENDING_ENTRIES_MAX
            dropped += [(t, e, "evicted") for t, e in ordered[:cut]]
            book = {**dict(ordered[cut:]), ticker: book[ticker]}
        db.set_state(key, json.dumps(book, default=str))
        for t, e, why in dropped:
            try:
                levels = e.get("levels") if isinstance(e.get("levels"), dict) else {}
                db.log_activity(
                    "entry_shadow", t, f"pending entry {why} (verdict {e.get('et_date')})", "neutral",
                    {"would_fill": None, why: True, "verdict_signal_id": e.get("signal_id"),
                     "verdict_et_date": e.get("et_date"), "expires": e.get("expires"),
                     "trigger": e.get("trigger"), "kinds": sorted(levels),
                     "censored_et_date": today, "replaced_by_signal_id": sid,
                     **shadow_versions()})
            except Exception as ex:
                log.debug(f"[{t}] pending entry {why} row failed: {ex}")
    except Exception as e:
        log.debug(f"[{ticker}] pending entry store failed: {e}")


_DEBOUNCE_SHADOW_MIN = 15


def _event_burst(ticker: str, trigger: dict | None, gates: list[str]) -> dict | None:
    """Log-only (audit A0700-2): events on one ticker are analysed one at a
    time, so several reports minutes apart never corroborate each other
    (five MSFT target raises in 7 minutes on 10-29, five separate WATCHes).
    Records the other event verdicts on this ticker in the last 15 minutes,
    whether a debounce would have merged this one with them, and whether the
    2-source gate downgraded it. Never raises."""
    if not trigger or trigger.get("path") != "event":
        return None
    try:
        import db
        prior = db.recent_event_verdicts(ticker, _DEBOUNCE_SHADOW_MIN)
        keys = {p.get("url") or p.get("title") for p in prior} - {None, ""}
        this = trigger.get("url") or trigger.get("title")
        return {"window_min": _DEBOUNCE_SHADOW_MIN,
                "window_end": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "published_at": trigger.get("published_at"), "prior_events": len(prior),
                "other_distinct_events": len(keys - {this}),
                "would_merge": bool(keys - {this}),
                "source_gate_hit": any(g.startswith("sources ") for g in gates)}
    except Exception as e:
        return {"error": str(e)[:120]}


def _module_source(name: str) -> str | None:
    """A module's source text read from disk without importing it (the
    same text inspect.getsource returns for the module)."""
    try:
        import importlib.util
        spec = importlib.util.find_spec(name)
        if spec is None or not spec.origin:
            return None
        with open(spec.origin, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None


def _brief_template_sha() -> str | None:
    import hashlib
    src = _module_source("context_engine")
    return hashlib.sha256(src.encode()).hexdigest()[:12] if src is not None else None


# Modules whose source shapes the situation brief (brief_template_full_sha):
# context_engine and the section builders it calls.
_BRIEF_MODULES = ("context_engine", "ingestion.macro", "ingestion.polygon_stream",
                  "ingestion.options_flow", "ingestion.fundamentals", "vector_store",
                  "market_data", "agents.price_action", "agents.chase_risk",
                  "catalyst_service.client")


def _prompt_template_full_text() -> str:
    """Everything in this module that shapes the prompt text or the call,
    besides _build_prompt itself (M171): the track-record text, the
    philosophy section filter and its headings, the caps and budgets, the
    request (_call_ollama) and the sampling options, plus knowledge_loader,
    which picks the thesis and philosophy files."""
    import inspect
    parts = [inspect.getsource(f) for f in (
        _build_prompt, _build_track_record_text, _philosophy_sections, _estimate_tokens,
        _ollama_options, _call_ollama)]
    parts.append(repr({
        "_NUM_CTX": _NUM_CTX, "_BRIEF_MAX_CHARS": _BRIEF_MAX_CHARS, "_NUM_PREDICT": _NUM_PREDICT,
        "_OUTPUT_TOKEN_RESERVE": _OUTPUT_TOKEN_RESERVE, "_THESIS_CAP": _THESIS_CAP,
        "_PHILOSOPHY_CAP": _PHILOSOPHY_CAP, "_PHILOSOPHY_KEEP": _PHILOSOPHY_KEEP,
        "_BUCKET_HEADINGS": _BUCKET_HEADINGS, "_SUBSCORE_LABELS": _SUBSCORE_LABELS,
        "options": _ollama_options()}))
    parts.append(_module_source("knowledge_loader") or "<knowledge_loader unreadable>")
    return "\n\x00\n".join(parts)


# db functions whose queries feed the prompt or the brief (m596): the track
# record's calibration and its date bound, and POSITION CONTEXT's verdicts.
_PROMPT_DB_FUNCS = ("get_conviction_calibration", "get_subscore_calibration",
                    "track_record_since", "get_position_context", "get_position_stop")


def _prompt_db_queries_text() -> str:
    """Source of _PROMPT_DB_FUNCS plus the test-artifact filter they use. Not
    part of prompt_template_full_sha, which keeps its old definition."""
    import inspect
    import db
    parts = [inspect.getsource(getattr(db, n)) for n in _PROMPT_DB_FUNCS]
    parts.append(repr(getattr(db, "_NOT_TEST_ARTIFACT", None)))
    return "\n\x00\n".join(parts)


def _template_shas() -> dict:
    """Template hashes, computed once at import (M187).
    prompt_template_sha and brief_template_sha keep their old definitions
    (the source of _build_prompt; the source of context_engine).
    prompt_template_full_sha and brief_template_full_sha are the wider ones
    (M171): see _prompt_template_full_text and _BRIEF_MODULES. The rendered
    prompt actually sent (all of it: there is no separate system prompt on
    /api/generate) is hashed per verdict as prompt_sha."""
    import hashlib
    import inspect
    out = {"prompt_template_sha": None, "brief_template_sha": None,
           "prompt_template_full_sha": None, "brief_template_full_sha": None}
    try:
        out["prompt_template_sha"] = hashlib.sha256(
            inspect.getsource(_build_prompt).encode()).hexdigest()[:12]
    except Exception as e:
        log.warning(f"prompt template hash unavailable: {e}")
    out["brief_template_sha"] = _brief_template_sha()
    try:
        out["prompt_template_full_sha"] = hashlib.sha256(
            _prompt_template_full_text().encode()).hexdigest()[:12]
    except Exception as e:
        log.warning(f"full prompt template hash unavailable: {e}")
    try:
        out["prompt_db_queries_sha"] = hashlib.sha256(
            _prompt_db_queries_text().encode()).hexdigest()[:12]
    except Exception as e:
        out["prompt_db_queries_sha"] = None
        log.warning(f"prompt db queries hash unavailable: {e}")
    srcs = [f"{m}\n{_module_source(m) or '<unreadable>'}" for m in _BRIEF_MODULES]
    out["brief_template_full_sha"] = hashlib.sha256("\n\x00\n".join(srcs).encode()).hexdigest()[:12]
    # The default-off add-on block (scenarios, event_plan), hashed on its own
    # so prompt_template_full_sha keeps its series: with the add-ons off the
    # prompt sent is unchanged, and analyst_addons says what was asked.
    try:
        out["addon_template_sha"] = hashlib.sha256(
            inspect.getsource(_addon_instructions).encode()).hexdigest()[:12]
    except Exception as e:
        out["addon_template_sha"] = None
        log.warning(f"addon template hash unavailable: {e}")
    return out


# Env-backed config names left out of the config hash (config_env.EXCLUDED):
# a per-process identity (each worker sets its own IB_CLIENT_ID) and an
# account figure.
_CONFIG_ENV_EXCLUDED = ("IB_CLIENT_ID", "START_VALUE")
_CONFIG_ENV_CACHE: dict = {}


def _config_env_names() -> dict:
    """{config name: env var} for every env-reading assignment in config.py
    (config_env.env_names; M182)."""
    import config_env
    return config_env.env_names(_module_source("config") or "")


def _config_env_record() -> dict:
    """A hash of every env-overridable setting in config.py (name and value),
    the number hashed, and which of their env vars are set in this process
    (names only, no values); config_env.env_record. Log-only; the hand-kept
    `config` block stays as it was. Computed once per process: config values
    are fixed at import."""
    if _CONFIG_ENV_CACHE:
        return _CONFIG_ENV_CACHE
    try:
        import config_env
        rec = config_env.env_record(_config_env_names(), _CONFIG_ENV_EXCLUDED)
    except Exception as e:
        return {"error": type(e).__name__}
    if "error" in rec:
        return rec
    _CONFIG_ENV_CACHE.update(rec)
    return _CONFIG_ENV_CACHE


def shadow_versions() -> dict:
    """code_sha and env_sha for a log-only shadow row's extras, so the row
    names the code and config it came from without relying on boot rows
    (professor m268). Never raises."""
    try:
        return {"code_sha": _CODE_SHA.get("code_sha"),
                "env_sha": _config_env_record().get("env_sha"),
                "lib_versions": _lib_versions()}
    except Exception:
        return {"code_sha": None, "env_sha": None, "lib_versions": None}


def _treatment_config() -> dict:
    import config
    return {**{k: getattr(config, k, None) for k in (
        "EARNINGS_ENTRY_BLACKOUT_DAYS", "ALLOW_ONE_SHARE_ABOVE_ALLOCATION", "SETUP_GATES_ENABLED",
        "ANALYST_MODEL", "SCREENER_MODEL", "MIN_EXPECTED_RETURN_PCT_PER_WEEK",
        "BRIEF_PRICE_STRUCTURE", "BRIEF_POSITION_CONTEXT", "REGIME_OVERALL_ONLY",
        # Added 10-29 (professor M96): switches that shipped that evening.
        "REGIME_COMPLETED_BARS", "QUIVER_ENABLED", "ONE_SHARE_MAX_PCT_OF_CASH",
        "TIER_MAX_CONCURRENT_POSITIONS", "MAX_TRADE_PCT_OF_CASH_RESERVE",
        "ETF_FUNDAMENTALS_CAP_EXEMPT", "PLAN_LEVEL_REVIEW_ENABLED",
        # Added 10-31 (A1031-0253-1): the month-only catalyst reading.
        "CATALYST_MONTH_MIDPOINT_ENABLED",
        # Added 11-04 (packet G50): the brief price's last-fallback order.
        "PRICE_FALLBACK_SESSION_ORDER",
        # Added 11-06 (professor m585): whether a sold analyst plan closes.
        "PLAN_CLOSE_ON_EXIT",
        # Added 11-06 (professor C35): the track record's date bound.
        "TRACK_RECORD_SINCE",
        # Added 11-07 (audit 09:07 #9): whether a text sub-score is imputed.
        "SUBSCORE_TEXT_IMPUTE_ENABLED",
        # Added 11-08 (Luke): analyst add-ons, price history, drop watch.
        "ANALYST_SCENARIOS_ENABLED", "ANALYST_EVENT_PLAN_ENABLED", "BRIEF_PRICE_HISTORY",
        "DIP_REVIEW_ENABLED", "DIP_REVIEW_MIN_DROP_PCT", "DIP_REVIEW_MIN_ATR",
        "DIP_REVIEW_COUNTS_AS_NEW_FACT",
        # Added 11-08 (audit 21:30 #8): the switches that decide routing.
        "BUY_REQUIRES_NEW_FACT", "BUY_NEW_FACT_SCOPE", "BUY_NEW_FACT_WINDOW",
        "TRIM_FRACTION", "REBUY_COOLDOWN_HOURS",
        # The trim/exit rule's switches (agents/trim_exit.py).
        "TRIM_EXIT_ENABLED", "TRIM_EXIT_LIVE")},
        # Added 11-03: fixed, not a switch (a malformed catalyst makes the
        # verdict WATCH); separates verdicts from before it. "watch" was
        # unscoped; "watch_rate_scoped" flags expected_return_pct only at
        # the rate gate.
        "malformed_catalyst_policy": MALFORMED_CATALYST_POLICY}


_OLLAMA_ID_TTL_S = 600
_OLLAMA_ID_FAIL_TTL_S = 60          # a failed read is retried after this
_OLLAMA_ID_TIMEOUT = (2, 3)         # (connect, read) seconds per request
_OLLAMA_ID: dict = {"at": 0.0, "value": None}


def _ollama_identity() -> dict:
    """The analyst model's digest, the Ollama server version, and the model's
    own default parameters (top_p, top_k, stop... whatever its Modelfile
    sets; the call sends only _ollama_options). Cached _OLLAMA_ID_TTL_S, not
    for the life of the process, so the digest names the weights in use
    after an `ollama pull` (M7). A read without a digest is cached only
    _OLLAMA_ID_FAIL_TTL_S, so an outage costs at most one try a minute; when
    /api/tags fails, /api/version and /api/show aren't tried.
    Log-only; never raises."""
    import hashlib
    import time
    now = time.monotonic()
    cached = _OLLAMA_ID["value"]
    if cached is not None:
        ttl = _OLLAMA_ID_TTL_S if cached.get("model_digest") else _OLLAMA_ID_FAIL_TTL_S
        if now - _OLLAMA_ID["at"] < ttl:
            return cached
    out = {"model_digest": None, "ollama_version": None, "model_parameters": None,
           "model_template_sha": None, "model_quantization": None,
           "ollama_identity_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    t0 = _time.monotonic()
    try:
        tags = requests.get(f"{OLLAMA_HOST}/api/tags", timeout=_OLLAMA_ID_TIMEOUT).json().get("models", [])
        digest = next((m.get("digest") for m in tags if m.get("name") == ANALYST_MODEL), None)
        out["model_digest"] = digest[:12] if digest else None
    except Exception:
        _OLLAMA_ID.update(at=now, value=out)
        return out
    if _time.monotonic() - t0 > 2:
        # A slow server: skip the other two reads rather than hold up the
        # verdict, and keep this partial read only as long as a failed one.
        _OLLAMA_ID.update(at=now - (_OLLAMA_ID_TTL_S - _OLLAMA_ID_FAIL_TTL_S), value=out)
        return out
    try:
        out["ollama_version"] = requests.get(f"{OLLAMA_HOST}/api/version",
                                             timeout=_OLLAMA_ID_TIMEOUT).json().get("version")
    except Exception:
        pass
    try:
        show = requests.post(f"{OLLAMA_HOST}/api/show", json={"model": ANALYST_MODEL, "name": ANALYST_MODEL},
                             timeout=_OLLAMA_ID_TIMEOUT).json()
        params = show.get("parameters")
        out["model_parameters"] = params[:1000] if isinstance(params, str) else None
        tmpl = show.get("template")
        out["model_template_sha"] = (hashlib.sha256(tmpl.encode()).hexdigest()[:12]
                                     if isinstance(tmpl, str) else None)
        details = show.get("details")
        out["model_quantization"] = details.get("quantization_level") if isinstance(details, dict) else None
    except Exception:
        pass
    _OLLAMA_ID.update(at=now, value=out)
    return out


def _provenance(prompt: str) -> dict:
    """What produced this decision (professor C3/M7, 2026-10-27): code commit
    (with -dirty if the checkout has uncommitted tracked changes), the
    model's digest rather than its tag, a hash of the prompt template, and a
    hash of the full rendered prompt. Stored with the result in
    pending_approvals.analyst_json and the thesis snapshots, so a decision
    can be tied to the exact code, model and prompt that made it."""
    global _PROVENANCE_STATIC
    if _PROVENANCE_STATIC is None:
        _PROVENANCE_STATIC = {
            "code_sha": _CODE_SHA["code_sha"],
            "head_sha": _CODE_SHA["head_sha"],
            # Env-overridable treatment switches: the same code_sha can run
            # with different values (professor C3-residual, 2026-10-28).
            "config": _treatment_config(),
            "model": ANALYST_MODEL,
            # Both read at import (M187). The brief builder changes what the
            # model sees without touching _build_prompt (professor C29, 10-29).
            "prompt_template_sha": _TEMPLATE_SHAS.get("prompt_template_sha"),
            "brief_template_sha": _TEMPLATE_SHAS.get("brief_template_sha"),
            # Wider hashes (M171): every function and constant in this module
            # that shapes the prompt or the call, and every brief section module.
            "prompt_template_full_sha": _TEMPLATE_SHAS.get("prompt_template_full_sha"),
            "brief_template_full_sha": _TEMPLATE_SHAS.get("brief_template_full_sha"),
            # The db queries behind the track record and POSITION CONTEXT (m596).
            "prompt_db_queries_sha": _TEMPLATE_SHAS.get("prompt_db_queries_sha"),
            # The add-on block's text (11-08); applies only where
            # provenance.analyst_addons says it was requested.
            "addon_template_sha": _TEMPLATE_SHAS.get("addon_template_sha"),
        }
    import hashlib
    # model_digest, ollama_version and the model's default parameters, re-read
    # every _OLLAMA_ID_TTL_S so an `ollama pull` mid-process shows up (M7);
    # a failed read is retried on the next verdict (professor M77).
    return {**_PROVENANCE_STATIC, **_ollama_identity(), **_code_mixed_check(),
            # Every env-overridable config.py setting, hashed (M182).
            "config_env": _config_env_record(),
            # Installed library versions (m4).
            "lib_versions": _lib_versions(),
            # Which process, and when it read code_sha (joins to its boot row).
            "process": {"pid": os.getpid(), "code_read_pid": _BOOT["pid"],
                        "code_read_at": _BOOT["code_read_at"]},
            "prompt_sha": hashlib.sha256(prompt.encode()).hexdigest()[:12]}


# The prefix caps in _build_prompt (kept out of it: its source is hashed into
# prompt_template_sha). Keep these equal to the slices there.
_THESIS_CAP, _PHILOSOPHY_CAP = 6000, 4500

# Sections of portfolio_philosophy.md every verdict gets, plus the stock's own
# bucket. The prefix cut kept 2,000 of 8,458 chars, so the exit, cash and
# bucket rules never reached the model (A1053-1; Luke D10, 10-29).
_PHILOSOPHY_KEEP = ("Primary Mission", "Core Beliefs", "Investment Style", "Concentration Philosophy",
                    "Cash Management", "Risk Tolerance", "When to Hold Through Drawdown",
                    "When to Exit Despite Thesis", "Conviction Tiers")
_BUCKET_HEADINGS = {"Compounder": "Compounders", "Accelerator": "Accelerators", "Moonshot": "Moonshots"}


def _philosophy_sections(text: str, role: str) -> str:
    """The kept sections, in file order, with their headings. Falls back to
    the full text if the file has none of them (the prompt's cap then applies)."""
    import re
    heads = [(m.start(), m.group(1).strip()) for m in re.finditer(r"^#{2,3}\s+(.+)$", text, re.M)]
    bucket = _BUCKET_HEADINGS.get(role, "Accelerators")
    parts = []
    for i, (pos, title) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(text)
        if title in _PHILOSOPHY_KEEP or title.startswith(bucket):
            parts.append(text[pos:end].strip())
    return "\n\n".join(parts) if parts else text


def _knowledge_coverage(ticker: str, thesis_text: str, philosophy_text: str,
                        prompt: str | None = None) -> dict:
    """Log-only record of how much of each knowledge file the prompt kept
    and which headings the prefix cut dropped (audit 10:53, A1053-1). With
    the final prompt, a heading counts as cut if it isn't in the prompt, so
    the later token-budget trim is covered too (professor M82)."""
    import re

    def one(text, cap):
        heads = [(m.start(), m.group(0).strip()) for m in re.finditer(r"^#{1,4}\s+(.+)$", text, re.M)]
        if prompt is not None:
            cut = [h.lstrip("#").strip() for _, h in heads if h not in prompt]
        else:
            cut = [h.lstrip("#").strip() for pos, h in heads if pos >= cap]
        return {"chars": len(text), "cap_kept": min(len(text), cap), "cut_headings": cut}
    try:
        from knowledge_loader import load_watchlist
        entry = load_watchlist().get(ticker.upper())
        thesis_file = entry["thesis_file"] if entry else "ai_infrastructure.md (fallback)"
    except Exception:
        thesis_file = None
    return {"thesis_file": thesis_file, "thesis": one(thesis_text, _THESIS_CAP),
            "philosophy": one(philosophy_text, _PHILOSOPHY_CAP)}


_ACCOUNT_FIGURE_RE = re.compile(
    r"((?:Portfolio Value|Cash Available|Buying Power):\s*|\| Value: )\$[\d,]+(?:\.\d+)?")


def redact_account_figures(prompt: str) -> str:
    """The stored copy of a prompt goes into research data: drop the account's
    dollar figures (portfolio value, cash, buying power, position values).
    prompt_sha is still taken from the unredacted prompt (audit 14:53,
    A1453-3). The model itself still sees them."""
    return _ACCOUNT_FIGURE_RE.sub(r"\1$[REDACTED]", prompt or "")


def _gate_flags(ticker: str, action: str, conviction: int, source_count: int,
                passes: bool, model_action: str | None = None, model_conviction: int | None = None,
                now=None) -> dict:
    """Log-only counters for gate questions that are Luke's (audits
    A1031-0253-2, A1031-0453-3/-4), on the final action and conviction:
    model_sell_pass_unconfirmed  a c>=5 TRIM/EXIT passing on the model's own
                                 flag, with no confirming verdict;
    rubric_gate_conflict         the model's own OPEN/ADD at c7 citing >=2
                                 sources, before the gates (the rubric's 7 is
                                 one piece of evidence; review of 7756153);
    verdicts_today               earlier verdicts on the ticker this ET day,
                                 i.e. how many draws came before this one."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    out = {"model_sell_pass_unconfirmed": bool(passes and action in ("TRIM", "EXIT")
                                               and conviction > LOW_CONVICTION_SELL_MAX),
           "rubric_gate_conflict": model_action in ("OPEN", "ADD") and model_conviction == 7
                                   and source_count >= _MIN_DISTINCT_SOURCES}
    try:
        import db
        et = ZoneInfo("America/New_York")
        today = (now or datetime.now(timezone.utc)).astimezone(et).date()
        out["verdicts_today"] = sum(
            1 for v in db.get_recent_verdicts(ticker, hours=24, limit=200, strict=True)
            if v.get("timestamp") and v["timestamp"].astimezone(et).date() == today)
    except Exception:
        out["verdicts_today"] = None
    return out


def _held_at_gate(candidate: dict, now=None) -> dict:
    """The held flag the gates used, when that broker read was taken, and
    its age here (M138): the 72B call sits between the read and the gates."""
    as_of = candidate.get("held_as_of")
    now = now or datetime.now(timezone.utc)
    return {"held_at_gate": candidate.get("held"), "held_at_gate_as_of": as_of,
            "held_at_gate_age_s": (round((now - datetime.fromisoformat(as_of)).total_seconds())
                                   if as_of else None)}


def _brief_exposure(ticker: str, prompt: str) -> dict:
    """Log-only: what the brief showed the model about its own position and
    past verdicts, and whether the broker holds the ticker (audit A1031-0453
    -1/-2). Read from the prompt text, so it is what the model saw. Since
    BRIEF_POSITION_CONTEXT, repeats on held names see their last verdicts and
    aren't independent draws; the section keys on a stop row, not the broker.
    held_broker is None when unknown; held_broker_reason says why.
    prior_verdicts_before_open (shown sections only): how many of the
    section's recent verdicts predate the stop record's opened_at, so a
    re-entry's brief showing the earlier position's verdicts can be counted
    (audit 11-06 05:33 #2d); None when it can't be read. stop_shown and
    stop_shown_pct: the protective stop that section printed, when shown.
    conviction_shown (shown sections only): the "conviction at entry" that
    section printed (the stop record's, which every BUY overwrites; None
    for n/a), beside entry_conviction, the original thesis's, and
    conviction_mismatch (None unless both are known); entry_conviction_read
    is ok, no_thesis or "error: <class>". Record only."""
    out = {"position_context_shown": False, "prior_verdicts_shown": []}
    shown_conv = None
    try:
        # Why the section is in or out (audit 11-06 23:24 #10); None when
        # the brief was built in another process or over 10 min ago.
        import context_engine
        out["position_context_status"] = context_engine.position_context_status(ticker)
    except Exception:
        out["position_context_status"] = None
    # Only inside the position section: event text above it is raw news.
    in_section = False
    for line in (prompt or "").splitlines():
        if line.startswith("=== POSITION CONTEXT"):
            in_section = out["position_context_shown"] = True
        elif line.startswith("==="):
            in_section = False
        elif in_section and line.startswith("Entry $"):
            # The stop the model was shown (context_engine's POSITION CONTEXT
            # line), to test whether its downside copies it (audit 11-06 13:30 #4).
            m = re.search(r"protective stop \$([\d.]+)(?: \(([+-][\d.]+)% from current price\))?", line)
            if m:
                out["stop_shown"] = float(m.group(1))
                out["stop_shown_pct"] = float(m.group(2)) if m.group(2) else None
        elif in_section and line.startswith("Recent verdicts: "):
            out["prior_verdicts_shown"] = [v.strip() for v in line[len("Recent verdicts: "):].split(";")
                                           if v.strip()]
        elif in_section and line.startswith("Held ") and shown_conv is None:
            m = re.search(r"conviction at entry (\d+|n/a)", line)
            if m:
                shown_conv = int(m.group(1)) if m.group(1).isdigit() else "n/a"
    rec = None
    # When the post-call reads below ran (they follow the model call by its
    # run time, so a fill or stop-out in between shows here, m599).
    out["read_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        import db
        rec = db.get_position_stop(ticker, strict=True)
        out["has_stop_row"] = rec is not None
    except Exception:
        out["has_stop_row"] = None
    if out["position_context_shown"]:
        out["prior_verdicts_before_open"] = None
        try:
            opened = (rec or {}).get("opened_at")
            if opened is not None:
                # The section's own query (db.get_position_context), read
                # again; it returns {} on a query error, which stays None.
                ctx = db.get_position_context(ticker) or {}
                if "recent_verdicts" in ctx:
                    out["prior_verdicts_before_open"] = sum(
                        1 for v in ctx["recent_verdicts"] if v["timestamp"] < opened)
        except Exception:
            pass
        out.update(_entry_conviction_record(ticker, shown_conv))
    try:
        import tasks
        out["held_broker"], out["held_broker_reason"], _ = tasks._broker_held(ticker)
    except Exception:
        out["held_broker"], out["held_broker_reason"] = None, "error"
    return out


def _entry_conviction_record(ticker: str, shown) -> dict:
    """_brief_exposure's conviction fields (see there). shown is the
    conviction parsed from the brief's "Held ..." line: an int, "n/a", or
    None when the line was absent. Never raises."""
    out = {"conviction_shown": shown if isinstance(shown, int) else None,
           "entry_conviction": None, "conviction_mismatch": None, "entry_conviction_read": None,
           "entry_plan_available": None}
    try:
        import db
        ctx = db.get_position_context(ticker, strict=True) or {}
        orig = ctx.get("original_thesis")
        if not isinstance(orig, dict):
            out["entry_conviction_read"] = "no_thesis"
            return out
        out["entry_plan_available"] = _entry_plan_available(orig)
        ec = orig.get("conviction")
        out["entry_conviction"] = (int(ec) if isinstance(ec, (int, float))
                                   and not isinstance(ec, bool) and float(ec).is_integer()
                                   else ec)
        out["entry_conviction_read"] = "ok"
        if out["conviction_shown"] is not None and isinstance(out["entry_conviction"], int):
            out["conviction_mismatch"] = out["conviction_shown"] != out["entry_conviction"]
    except Exception as e:
        out["entry_conviction_read"] = f"error: {type(e).__name__}"
    return out


def _entry_plan_available(orig: dict) -> dict:
    """Record only (audit 2026-12-01 14:53 #1): which parts of the stored
    entry plan (position_stops.original_thesis) exist for this held name.
    The brief shows only its thesis line; this sizes what an entry-plan
    block would have to show. Booleans only, no values."""
    cat = orig.get("catalyst") if isinstance(orig.get("catalyst"), dict) else {}
    risks = orig.get("key_risks")
    return {"catalyst": bool(cat.get("event") or cat.get("description") or cat.get("name")),
            "catalyst_date": bool(cat.get("date")),
            "expected_return_pct": orig.get("expected_return_pct") is not None,
            "expected_downside_pct": orig.get("expected_downside_pct") is not None,
            "key_risks": bool(risks) if isinstance(risks, (list, str)) else False}


def _downside_vs_stop_shown(parsed: dict, stop_shown) -> float | None:
    """Log-only: the verdict's downside_scenario dollar figure over the
    protective stop the brief showed, minus 1 (0.0 = the downside is the
    stop). None when either is missing (audit 11-06 13:30 #4)."""
    try:
        from agents.plans import _dollars
        val = parsed.get("valuation") if isinstance(parsed.get("valuation"), dict) else {}
        floor = _dollars(val.get("downside_scenario"))
        return round(floor / stop_shown - 1, 4) if floor and stop_shown else None
    except Exception:
        return None


def _track_record_text_sha(prompt: str) -> str | None:
    """sha256[:12] of the YOUR TRACK RECORD block as the model saw it (the
    lines after its header, up to the next === header), so verdicts that saw
    the same track record can be grouped (professor C35). None when the
    block isn't in the prompt."""
    import hashlib
    head = "=== YOUR TRACK RECORD ===\n"
    i = (prompt or "").find(head)
    if i < 0:
        return None
    body = prompt[i + len(head):]
    j = body.find("\n===")
    return hashlib.sha256((body if j < 0 else body[:j]).strip().encode()).hexdigest()[:12]


VIX_LIVE_KEY = "helios:vix_live"    # written by tasks.cache_live_vix every 2 min, 05:00-18:59 ET weekdays
_VIX_LIVE_MAX_AGE_S = 300


def _vix_cache_get() -> dict | None:
    """The cached live ^VIX record {"vix", "at", "error"}, or None when the
    key is absent. Redis with a 0.5 s socket bound; raises on a failed read."""
    import json
    import redis
    client = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                                  socket_timeout=0.5, socket_connect_timeout=0.5)
    raw = client.get(VIX_LIVE_KEY)
    return json.loads(raw) if raw else None


def _vix_live_record(vix_regime) -> dict:
    """Log-only (audit 2026-11-07 17:17 #2): live ^VIX next to the VIX the
    regime row was scored on, which is FRED's prior-session close (16.6 all
    of 11-05 while live VIX ran 24-28). Read from the Redis value that
    tasks.cache_live_vix keeps fresh: no Yahoo call or thread on the verdict
    path (the daemon-thread read segfaulted in pyarrow, roadmap 04d/04e).
    vix_live_at is when that value was fetched. vix_live_status: ok,
    no_cache (key absent), stale (fetched more than 5 min ago; vix_live is
    then None), the fetch's own error (none, non_finite or an exception
    name), or read_error:<Type> (Redis). vix_live_fetch_failed_at, only
    when the cached record carries it: the latest fetch failed and the cache
    kept the earlier good value (its own "at"); the status is unchanged by
    it (roadmap 04em #5). Never raises."""
    from datetime import datetime, timezone
    rec = {"vix_regime": None, "vix_live": None, "vix_live_at": None, "vix_gap": None,
           "vix_live_status": None}
    try:
        rec["vix_regime"] = float(vix_regime) if vix_regime is not None else None
        try:
            c = _vix_cache_get()
        except Exception as e:
            rec["vix_live_status"] = f"read_error:{type(e).__name__}"
            return rec
        if not c:
            rec["vix_live_status"] = "no_cache"
            return rec
        rec["vix_live_at"] = c.get("at")
        if c.get("fetch_failed_at"):
            rec["vix_live_fetch_failed_at"] = c["fetch_failed_at"]
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(c["at"])).total_seconds()
        if age > _VIX_LIVE_MAX_AGE_S:
            rec["vix_live_status"] = "stale"
        elif c.get("vix") is None:
            rec["vix_live_status"] = c.get("error") or "none"
        else:
            rec["vix_live"], rec["vix_live_status"] = float(c["vix"]), "ok"
        if rec["vix_live"] is not None and rec["vix_regime"] is not None:
            rec["vix_gap"] = round(rec["vix_live"] - rec["vix_regime"], 2)
    except Exception as e:
        rec["error"] = type(e).__name__
    return rec


VIX_GAP_REASONS = ("ok", "regime_vix_missing", "live_vix_missing", "both_missing", "no_regime")


def _regime_inputs_record(rp, vix_rec: dict) -> dict:
    """Record-only (audit 2026-11-27 16:53 #1): which regime inputs were
    unavailable on the packet this verdict used, and why vix_gap is or isn't
    set. Nothing reads either.
    regime_missing_inputs: the packet's signals.missing_inputs as given (a
    list of input names, e.g. "volatility" when FRED VIX was missing), the
    same list the regime row stores in signals_json; "absent" when the
    packet's signals have no such key (sector regime rows never write it);
    None with no packet, a non-list value or an error.
    vix_gap_reason, from the VIX record's own values: "ok" (both VIXes,
    vix_gap set), "regime_vix_missing" (no regime VIX, live VIX read),
    "live_vix_missing" (regime VIX, no live VIX: see vix_live_status),
    "both_missing", "no_regime" (no regime packet). None on an error.
    Never raises."""
    out = {"regime_missing_inputs": None, "vix_gap_reason": None}
    try:
        if not rp:
            out["vix_gap_reason"] = "no_regime"
            return out
        sig = rp.get("signals")
        if not isinstance(sig, dict) or "missing_inputs" not in sig:
            out["regime_missing_inputs"] = "absent"
        elif isinstance(sig.get("missing_inputs"), list):
            out["regime_missing_inputs"] = [str(x) for x in sig["missing_inputs"]]
        reg = vix_rec.get("vix_regime") is not None
        live = vix_rec.get("vix_live") is not None
        out["vix_gap_reason"] = ("ok" if reg and live else "regime_vix_missing" if live
                                 else "live_vix_missing" if reg else "both_missing")
    except Exception:
        out["vix_gap_reason"] = None
    return out


def _decision_inputs_record(ticker: str, regime_packet: dict | None) -> dict:
    """Log-only, after the model call: which regime row this verdict used
    (professor C25; a sector row here is A0853-1) and the nightly reverse-DCF
    numbers it was not shown, to compare with its own current_price_implies
    text (audit 12:53, A1253-2)."""
    out = {}
    rp = regime_packet or {}
    out["regime_used"] = {
        "label": rp.get("regime"), "score": rp.get("score"),
        "source": rp.get("regime_source") or ("fresh" if rp.get("agent") else None),
        "timestamp": str(rp.get("timestamp")) if rp.get("timestamp") else None,
        "last_bar_date": (rp.get("signals") or {}).get("last_bar_date"),
        **_vix_live_record(((rp.get("signals") or {}).get("volatility") or {}).get("vix")),
    }
    out["regime_used"].update(_regime_inputs_record(regime_packet, out["regime_used"]))
    try:
        import db
        ladder = db.get_trade_ladder(ticker) or {}
        out["implied_growth"] = {
            k: ladder.get(k) for k in ("implied_growth_rate", "growth_gap_vs_actual",
                                       "growth_assumption_flag")}
        if ladder.get("computed_at"):
            out["implied_growth"]["as_of"] = str(ladder["computed_at"])
    except Exception as e:
        log.debug(f"[{ticker}] implied growth record failed: {e}")
    return out


def _udr_num(v) -> float | None:
    """A finite float UDR, or None (bools, text, NaN and inf are None)."""
    import math
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


_HELD_UDR_STATEMENT_TIMEOUT_MS = 3000   # _book_heat_inputs' bound: the record runs before routing


def _held_udr_inputs(ticker: str) -> dict:
    """The held_udr record's reads, in one read transaction under a 3 s
    statement timeout (it runs between the model call and routing, like
    crew._book_heat_inputs), rolled back: this env's open trade_outcomes
    lots of the ticker (oldest entry first, as db.get_open_outcomes orders
    them), the first and last lot's approvals (analyst_json, risk_json), the
    active trade_plans row (as db.get_active_plan picks it) and the
    position_stops stop. The plan and stop reads sit in savepoints: a
    failure there is noted in plan_error / stop_error and keeps the lots.
    Raises when the lot or approval read fails. No broker call."""
    import db
    from config import TRADING_ENV
    t = (ticker or "").upper()
    out = {"lots": [], "approvals": {}, "plan": None, "stop_price": None,
           "plan_error": None, "stop_error": None}
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = %s", (_HELD_UDR_STATEMENT_TIMEOUT_MS,))
            cur.execute("SELECT approval_id, ticker, action, entry_date FROM trade_outcomes "
                        "WHERE exit_date IS NULL AND trading_env=%s AND UPPER(ticker)=%s "
                        "ORDER BY entry_date, id", (TRADING_ENV, t))
            out["lots"] = [{"approval_id": r[0], "ticker": r[1], "action": r[2], "entry_date": r[3]}
                           for r in cur.fetchall()]
            ids = sorted({int(lot["approval_id"]) for lot in (out["lots"][:1] + out["lots"][-1:])
                          if lot.get("approval_id")})
            if ids:
                cur.execute("SELECT id, analyst_json, risk_json FROM pending_approvals "
                            "WHERE id = ANY(%s)", (ids,))
                out["approvals"] = {r[0]: {"analyst_json": r[1], "risk_json": r[2]}
                                    for r in cur.fetchall()}
            for name, sql, params in (
                    ("plan", "SELECT id, revision, source, target_price, t1 FROM trade_plans "
                             "WHERE ticker=%s AND trading_env=%s AND status='active' "
                             "ORDER BY id DESC LIMIT 1", (ticker, TRADING_ENV)),
                    ("stop", "SELECT stop_price FROM position_stops "
                             "WHERE ticker=%s AND trading_env=%s", (ticker, TRADING_ENV))):
                cur.execute("SAVEPOINT held_udr_read")
                try:
                    cur.execute(sql, params)
                    row = cur.fetchone()
                    if name == "plan" and row:
                        out["plan"] = dict(zip(("id", "revision", "source", "target_price", "t1"), row))
                    elif name == "stop" and row:
                        out["stop_price"] = row[0]
                    cur.execute("RELEASE SAVEPOINT held_udr_read")
                except Exception as e:
                    cur.execute("ROLLBACK TO SAVEPOINT held_udr_read")
                    out[f"{name}_error"] = type(e).__name__
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db._put_conn(conn)
    return out


def _code_udr_now(price, stop_price, plan: dict | None) -> dict:
    """Pure: the code-computed UDR now, (level - price) / (price - stop), where
    level is the active plan's t1, else its target_price (audit 2256 #6), the
    price is this verdict's brief price and the stop the position_stops stop.
    Raw inputs as fractions of the price beside it, so another definition can
    be recomputed: t1_vs_price_frac, target_vs_price_frac, stop_vs_price_frac
    (level / price - 1). read: ok, no_price, no_plan, no_level, no_stop,
    price_at_or_below_stop or error. No price or dollar value is kept.
    Never raises."""
    rec = {"read": None, "udr": None, "level_source": None, "plan_id": None,
           "plan_revision": None, "plan_source": None, "t1_vs_price_frac": None,
           "target_vs_price_frac": None, "stop_vs_price_frac": None,
           "price_source": "brief_price", "stop_source": "position_stops",
           "definition": "(t1, else target_price, - price) / (price - stop)"}
    try:
        px, stop = _udr_num(price), _udr_num(stop_price)
        p = plan if isinstance(plan, dict) else None
        if p:
            rec.update(plan_id=p.get("id"), plan_revision=p.get("revision"), plan_source=p.get("source"))
        if px is None or px <= 0:
            rec["read"] = "no_price"
            return rec

        def vs(x):
            x = _udr_num(x)
            return round(x / px - 1, 6) if x is not None and x > 0 else None
        t1, target = (_udr_num(p.get("t1")), _udr_num(p.get("target_price"))) if p else (None, None)
        rec.update(t1_vs_price_frac=vs(t1), target_vs_price_frac=vs(target), stop_vs_price_frac=vs(stop))
        level = t1 if t1 is not None and t1 > 0 else target if target is not None and target > 0 else None
        if p is None:
            rec["read"] = "no_plan"
        elif level is None:
            rec["read"] = "no_level"
        elif stop is None or stop <= 0:
            rec["read"] = "no_stop"
        elif px <= stop:
            rec["read"] = "price_at_or_below_stop"
        else:
            rec["level_source"] = "t1" if level == t1 else "target_price"
            rec["udr"] = round((level - px) / (px - stop), 2)
            rec["read"] = "ok"
    except Exception as e:
        rec["read"] = f"error: {type(e).__name__}"
    return rec


def _held_udr_record(ticker: str, parsed: dict | None, situation_brief: str | None = None) -> dict:
    """Record only, after the model call, on a held name's verdict: the UDR
    the model stated when the position was bought next to the UDR it states
    now. Nothing reads it back; the model never sees it.

    The entry UDR comes from this env's open trade_outcomes lots of the
    ticker (oldest entry first) and each lot's approval:
    analyst_json.upside_downside_ratio (the verdict that made the
    approval), with risk_json.udr_at_sizing's code-computed udr beside it
    when that was recorded. "first" is the oldest open lot (the position's
    opening buy), "last" the newest when there is more than one (the latest
    add). udr_now is this verdict's own upside_downside_ratio; the changes
    are udr_now minus each entry UDR, rounded to 2 places.

    Audit 2256 #6: the UDR's components, expected_return_pct and
    expected_downside_pct, at entry (each lot's approval) and now (this
    reply, components_now), and code_udr_now (_code_udr_now: the active
    plan's t1 or target and the placed stop against this verdict's brief
    price), with the plan's id and revision as plan_id / plan_revision.
    All reads are _held_udr_inputs' (one transaction, 3 s statement
    timeout).

    status: ok (both UDRs known), no_open_lot (the name has no open lot
    row), no_entry_udr (the first lot has no approval, e.g. a held_seed, or
    its approval has no stated UDR), no_udr_now (this reply has no usable
    UDR), or error with the exception name (the lot or approval read
    raised). code_udr_now has its own read. Never raises."""
    rec = {"status": None, "udr_now": None, "first": None, "last": None,
           "change_since_first": None, "change_since_last": None, "open_lots": None,
           "components_now": None, "code_udr_now": None, "plan_id": None, "plan_revision": None}
    try:
        rec["udr_now"] = _udr_num((parsed or {}).get("upside_downside_ratio"))
        rec["components_now"] = {
            "expected_return_pct": _udr_num((parsed or {}).get("expected_return_pct")),
            "expected_downside_pct": _udr_num((parsed or {}).get("expected_downside_pct"))}
        inp = _held_udr_inputs(ticker)
        try:
            from agents.plans import brief_price
            px = brief_price(situation_brief or "")
        except Exception:
            px = None
        code = _code_udr_now(px, inp.get("stop_price"), inp.get("plan"))
        if inp.get("plan_error") or inp.get("stop_error"):
            code["read"] = f"error: {inp.get('plan_error') or inp.get('stop_error')}"
            code["udr"] = None
        rec["code_udr_now"] = code
        rec["plan_id"], rec["plan_revision"] = code["plan_id"], code["plan_revision"]
        lots = inp.get("lots") or []
        rec["open_lots"] = len(lots)
        if not lots:
            rec["status"] = "no_open_lot"
            return rec

        def entry(lot: dict) -> dict:
            out = {"approval_id": lot.get("approval_id"), "action": lot.get("action"),
                   "entry_date": str(lot.get("entry_date")) if lot.get("entry_date") else None,
                   "udr": None, "udr_at_sizing": None,
                   "expected_return_pct": None, "expected_downside_pct": None}
            if not lot.get("approval_id"):
                return out
            a = (inp.get("approvals") or {}).get(int(lot["approval_id"])) or {}
            aj = a.get("analyst_json") if isinstance(a.get("analyst_json"), dict) else {}
            rj = a.get("risk_json") if isinstance(a.get("risk_json"), dict) else {}
            out["udr"] = _udr_num(aj.get("upside_downside_ratio"))
            uas = rj.get("udr_at_sizing")
            out["udr_at_sizing"] = _udr_num(uas.get("udr")) if isinstance(uas, dict) else None
            out["expected_return_pct"] = _udr_num(aj.get("expected_return_pct"))
            out["expected_downside_pct"] = _udr_num(aj.get("expected_downside_pct"))
            return out

        rec["first"] = entry(lots[0])
        if len(lots) > 1:
            rec["last"] = entry(lots[-1])
        now = rec["udr_now"]
        if now is not None and rec["first"]["udr"] is not None:
            rec["change_since_first"] = round(now - rec["first"]["udr"], 2)
        if now is not None and rec["last"] and rec["last"]["udr"] is not None:
            rec["change_since_last"] = round(now - rec["last"]["udr"], 2)
        rec["status"] = ("no_entry_udr" if rec["first"]["udr"] is None else
                         "no_udr_now" if now is None else "ok")
    except Exception as e:
        rec["status"] = "error"
        rec["error"] = type(e).__name__
    return rec


def _addon_instructions(trigger: dict | None) -> tuple[str, dict]:
    """Extra output fields appended after the main prompt when their flags
    are on (Luke, 2026-11-08): scenarios on every verdict
    (ANALYST_SCENARIOS_ENABLED) and an earnings event_plan on a held name's
    pre-print earnings review (ANALYST_EVENT_PLAN_ENABLED). Returns the text
    to append ("" when nothing applies, so the prompt is unchanged) and a
    record of what was asked. Hashed on its own as addon_template_sha (not
    part of prompt_template_full_sha, so that series is unchanged)."""
    import config
    t = trigger or {}
    pre_print = t.get("path") == "earnings_review" and t.get("earnings_phase") == "pre"
    rec = {"scenarios_requested": bool(config.ANALYST_SCENARIOS_ENABLED),
           "event_plan_requested": bool(config.ANALYST_EVENT_PLAN_ENABLED and pre_print)}
    parts = []
    if rec["scenarios_requested"]:
        parts.append("""=== ADDITIONAL REQUIRED FIELD: scenarios ===
Add a "scenarios" array to the same JSON object: up to 3 concrete things that could happen next for this stock, and what you would do in each. At least one must be a downside scenario. Shape:
"scenarios": [
  {"if": "<a specific, checkable event or price condition, e.g. 'US adds new China export limits on its data-center chips' or 'closes below the $X support in the brief'>",
   "probability": "<low|medium|high>",
   "then_action": "<OPEN|ADD|HOLD|TRIM|EXIT>",
   "at_price": <the price where you would act, or null if it is not a price condition>,
   "why": "<one sentence citing the brief>"}
]
Keep every other field exactly as specified above.""")
    if rec["event_plan_requested"]:
        parts.append("""=== ADDITIONAL REQUIRED FIELD: event_plan (earnings) ===
This position reports earnings soon. Add an "event_plan" object to the same JSON object:
"event_plan": {
  "pre_print": "<hold_through|trim_before|exit_before>",
  "expected_move_pct": <float: the size of the post-earnings move you expect, either direction, e.g. 8.0>,
  "breaks_thesis_if": "<the specific result that would mean the thesis is wrong, e.g. a revenue line below a figure, or a guidance cut>",
  "if_beat": "<HOLD|ADD|TRIM> and why, in one line",
  "if_miss": "<HOLD|TRIM|EXIT> and why, in one line",
  "stop_fits_gap": <true|false: would the current stop survive a gap of expected_move_pct?>
}
Your "action" field is the decision now: if pre_print is trim_before set action to TRIM, if exit_before set it to EXIT.""")
    if not parts:
        return "", rec
    return "\n\n".join(parts) + "\n- Output ONLY the JSON object, nothing else\n", rec


_SCENARIO_ACTIONS = ("OPEN", "ADD", "HOLD", "TRIM", "EXIT")
_PRE_PRINT_ACTIONS = {"hold_through": ("HOLD", "ADD"), "trim_before": ("TRIM",), "exit_before": ("EXIT",)}


def _addon_parse_record(parsed: dict, rec: dict) -> dict:
    """Log-only: whether the model filled the add-on fields it was asked
    for. Nothing reads them to decide. Never raises."""
    out = {}
    try:
        if rec.get("scenarios_requested"):
            sc = parsed.get("scenarios")
            items = sc if isinstance(sc, list) else []
            ok = [x for x in items if isinstance(x, dict) and str(x.get("if") or "").strip()
                  and str(x.get("then_action") or "").upper() in _SCENARIO_ACTIONS]
            out.update(scenarios_present=isinstance(sc, list), scenarios_n=len(items),
                       scenarios_valid=len(ok),
                       scenarios_actions=sorted({str(x["then_action"]).upper() for x in ok}))
        if rec.get("event_plan_requested"):
            ep = parsed.get("event_plan")
            ep = ep if isinstance(ep, dict) else None
            pre = str((ep or {}).get("pre_print") or "").lower()
            move = (ep or {}).get("expected_move_pct")
            out.update(event_plan_present=ep is not None,
                       event_plan_valid=bool(ep and pre in _PRE_PRINT_ACTIONS
                                             and isinstance(move, (int, float)) and not isinstance(move, bool)
                                             and str(ep.get("breaks_thesis_if") or "").strip()),
                       pre_print=pre or None,
                       action_matches_pre_print=(str(parsed.get("action") or "").upper()
                                                 in _PRE_PRINT_ACTIONS[pre]) if pre in _PRE_PRINT_ACTIONS else None)
    except Exception as e:
        out["error"] = type(e).__name__
    return out


def _build_prompt(
    candidate: dict,
    situation_brief: str,
    thesis_text: str,
    regime_packet: dict,
    philosophy_text: str,
    num_ctx: int = _NUM_CTX,
) -> str:
    ticker = candidate.get("ticker", "UNKNOWN")
    role   = candidate.get("role",   "Accelerator")
    tier   = candidate.get("tier",   "Watch")
    sector = candidate.get("sector", "")

    regime    = regime_packet.get("regime",   "Neutral")
    reg_score = regime_packet.get("score",    50)

    _markov = regime_packet.get("signals", {}).get("markov", {})
    markov_line = ""
    if _markov.get("state") is not None and _markov.get("stickiness") is not None and _markov.get("signal") is not None:
        markov_line = (
            f"\nSPY Markov state: {_markov['state']} "
            f"(stickiness {_markov['stickiness']:.0%}, directional signal {_markov['signal']:+.2f})"
        )

    # Generous caps — num_ctx was raised from 8192, and the budget loop below
    # trims further if the assembled prompt still doesn't fit.
    thesis_excerpt      = thesis_text[:6000]
    philosophy_excerpt  = philosophy_text[:4500]
    # Was a silent 8,000-char cut that dropped the brief's later sections
    # (fundamentals, memory) before the token guard below ever ran (limitations
    # audit 2026-10-27, finding 12). The guard trims by priority and logs it.
    if situation_brief and len(situation_brief) > _BRIEF_MAX_CHARS:
        log.warning(f"[{ticker}] Situation brief {len(situation_brief):,} chars, cut to {_BRIEF_MAX_CHARS:,}")
    brief_text          = situation_brief[:_BRIEF_MAX_CHARS] if situation_brief else "No additional context available."
    log.info(f"[{ticker}] Situation brief: {len(situation_brief or ''):,} chars")
    track_record        = _build_track_record_text()

    def _render() -> str:
        track_record_section = f"\n=== YOUR TRACK RECORD ===\n{track_record}\n" if track_record else ""
        return f"""You are a disciplined investment analyst evaluating whether to open, add, hold, trim, exit, or pass on a stock position.

=== PORTFOLIO PHILOSOPHY (excerpt) ===
{philosophy_excerpt}

=== SECTOR THESIS ===
{thesis_excerpt}

=== MARKET REGIME ===
Current Regime: {regime} (score: {reg_score}/100){markov_line}
{regime_packet.get("reasoning", "")[:500]}
{track_record_section}
=== CANDIDATE DETAILS ===
Ticker: {ticker}
Portfolio Role: {role}
Conviction Tier: {tier}
Sector: {sector}
Scanner composite score: {candidate.get("composite_score", 0)}/100

=== SITUATION BRIEF ===
{brief_text}

=== YOUR TASK ===
Evaluate {ticker} and produce a structured investment recommendation.

Answer these questions in order:
1. Which sector thesis does this fit? Is the thesis intact or has it weakened?
2. What does the current price IMPLY the market expects? What is MORE LIKELY to happen?
3. What is the specific catalyst? When? What happens if it disappoints?
4. Is the upside/downside ratio at least 2:1?
5. What are the top 2-3 risks?

Valuation grounding: if the situation brief includes a FUNDAMENTALS section
with real numbers, derive "current_multiple", "peer_range", and the
upside/downside estimates FROM THOSE FIGURES — do not invent a multiple.
If the FUNDAMENTALS section says data isn't cached yet, say so explicitly
in your reasoning and cap conviction at 6 for OPEN/ADD, since the valuation
call would otherwise be an unsupported guess.

Every dollar figure you write — bull_case_target, downside_scenario, any
price mentioned in reasoning or thesis_summary — MUST be computed relative
to the "Current Price" stated at the top of the situation brief, never an
assumed or remembered price. If Current Price is marked UNKNOWN, do not
write a dollar figure anywhere in your output; describe valuation only in
relative terms (e.g. "trades below peer multiples") instead of a price.

Conviction scale — each number below is a distinct bar, not a paired range.
Count the citable, independent pieces of evidence in the brief that support
an edge (a specific mispricing, an under-appreciated catalyst) — do not
assign a score by how confident the narrative sounds:
  1: Thesis is directly contradicted by evidence in the brief. Do not hold.
  2: Thesis mostly broken — only a remote chance the story still plays out.
  3: Speculative — a plausible story but zero concrete supporting evidence in the brief yet.
  4: Speculative, but with exactly one concrete supporting data point; still mostly narrative.
  5: Solid, thesis intact, fairly priced — no identifiable edge over consensus. The default for "good company, no edge."
  6: Same as 5, plus one minor edge that doesn't yet rise to a full mispricing case (e.g. a catalyst that isn't confirmed yet, or a small valuation discount with no clear reason it closes).
  7: Exactly ONE clear, citable mispricing or edge, backed by a single hard piece of evidence from the brief, with a dated catalyst.
  8: TWO OR MORE independent, citable pieces of evidence supporting the same mispricing, a dated catalyst, and a quantified upside/downside.
  9: Overwhelming evidence — three or more independent confirmations, asymmetric payoff, near-term dated catalyst, no meaningful counter-evidence in the brief.
  10: Everything in 9, plus a specific, explainable reason the market hasn't already corrected this (a structural or temporary reason, not "it just hasn't happened yet").
Do not default to 7 as a safe middle score, and do not aim for any particular
number to "qualify" for a decision — score honestly per the table above and
let downstream position-sizing logic decide what's actionable. If you find
yourself about to write 7 out of habit, recount the actual evidence first.

In addition to the overall conviction, rate these four components separately,
each 1-5 — conviction should be a defensible synthesis of these, not an
independent gut feel. Keep each scale coarse (1-5, not finer): the point is
that each dimension can be individually tracked against real outcomes later,
which needs an honest, differentiated rating on each axis rather than
four copies of the same overall confidence.
  thesis_strength (1-5): 1 = generic story anyone could tell about this sector; 5 = a specific, differentiated insight that isn't obviously already priced in.
  catalyst_quality (1-5): 1 = no concrete catalyst, or timing is vague/ongoing; 5 = a specific, dated event with a clear outcome that will confirm or break the thesis.
  valuation_risk_reward (1-5): 1 = poor risk/reward even if the thesis plays out exactly; 5 = exceptional asymmetry. Should track your upside_downside_ratio, not contradict it.
  data_completeness (1-5): 1 = little concrete evidence in the brief or fundamentals, mostly inference; 5 = comprehensive, fresh, well-sourced data backing the call.

Then output ONLY valid JSON in exactly this format (no markdown, no explanation outside the JSON).
Fill the fields in the order shown: the evidence, scenarios, valuation, risks and
reasoning come first, and your scores and action come last, decided from what you
wrote above them:

{{
  "sources": [
    {{"type": "news or edgar_filing or options_flow or insider_trade or congressional_trade or analyst_rating or fundamentals_data or price_action or arxiv_paper or other", "detail": "The specific fact this source contributes -- not a repeat of the catalyst description"}}
  ],
  "expectation_gap": {{
    "bull_case": "What needs to happen for upside",
    "current_price_implies": "What growth/outcome is already priced in",
    "upside_exists_if": "Condition under which upside materializes",
    "primary_risk": "Single most likely thing that makes this wrong"
  }},
  "catalyst": {{
    "event": "Description of catalyst",
    "date": "The MOST PRECISE date you actually know: YYYY-MM-DD if a specific day is confirmed (e.g. a scheduled earnings date, or 'the next session' after a report you're reading right now), YYYY-MM if only the month is known, or 'ongoing' if there's no defined timing at all. Use day-level precision whenever the brief supports it -- 'YYYY-MM' for something you actually know happens tomorrow understates how soon it is.",
    "expected_upside_if_positive": "+X to +Y%",
    "expected_downside_if_negative": "-X to -Y%",
    "is_priced_in": false
  }},
  "valuation": {{
    "current_multiple": "Xx NTM earnings or revenue",
    "peer_range": "Range for comparable peers",
    "bull_case_target": "$X (12 months)",
    "downside_scenario": "$X"
  }},
  "expected_return_pct": <float -- your single-number bull-case % upside from the Current Price to bull_case_target, e.g. 25.0 for +25%. Same figure as catalyst.expected_upside_if_positive / valuation.bull_case_target, just as one clean number instead of a range string, so it can be tracked against the actual outcome later.>,
  "expected_downside_pct": <float -- same idea for the downside_scenario, as a negative number, e.g. -15.0>,
  "upside_downside_ratio": <your computed ratio: bull-case upside percent divided by downside percent>,
  "key_risks": ["Risk 1", "Risk 2", "Risk 3"],
  "reasoning": "2-3 sentence narrative explaining the recommendation, citing specific numbers and their source per the rule below.",
  "thesis_bucket": "Compounder or Accelerator or Moonshot",
  "thesis_summary": "One sentence why this position exists.",
  "thesis_strength": <integer 1-5>,
  "catalyst_quality": <integer 1-5>,
  "valuation_risk_reward": <integer 1-5>,
  "data_completeness": <integer 1-5>,
  "conviction": <integer 1-10 per the scale above>,
  "action": "OPEN or ADD or HOLD or TRIM or EXIT or WATCH or PASS",
  "options_opportunity": false,
  "options_notes": "Brief note or null",
  "pass_to_risk": true
}}

Rules:
- For OPEN or ADD, set pass_to_risk to true ONLY if conviction >= 5 AND upside_downside_ratio >= 2.0. For TRIM or EXIT, conviction is your conviction in the thesis (a low number means it is weakening or broken). At conviction 5 or above, set pass_to_risk to true on a TRIM or EXIT when you want the sale made now even though the thesis may still hold: for example the price reached your target, an event ahead carries more risk than the position should hold through, or a red flag (a late filing, an internal-controls problem, a restatement, an auditor change) adds risk the position should not carry; otherwise leave it false. The system decides pass_to_risk for low-conviction sells (conviction 4 or below) itself
- For Moonshot tickers: conviction >= 7 required to recommend OPEN; never exceed 2% position
- Score conviction on the evidence alone, regardless of regime — regime-based selectivity is applied downstream by position sizing, not by inflating or suppressing your stated score
{'- Your stated conviction has a track record above — calibrate against it, not against how confident you feel' if track_record else ''}
- reasoning and thesis_summary must be concrete, not persuasive prose: cite actual figures from the SITUATION BRIEF or FUNDAMENTALS section (a growth rate, a multiple, a dollar figure, a date) and name where each came from (e.g. "per Q2 fundamentals", "per the [source] article in the brief"). A sentence with no number and no named source is not acceptable reasoning — if the brief genuinely has no hard data to cite, say that explicitly instead of writing confident-sounding prose to fill the gap.
- List every genuinely distinct piece of evidence you actually relied on in "sources" — not a single article's opinion restated in your own words as if it were confirmation. Two sources of the same type (e.g. two separate news articles independently reporting the same event) DO count as two if they are actually distinct reports, not the same fact cited twice. List real items only — never pad this list to clear the threshold below; an empty or short list is correct and expected when the brief genuinely only supports one piece of evidence, and OPEN/ADD will be downgraded to WATCH in that case rather than the call being forced through.
- Output ONLY the JSON object, nothing else
"""

    prompt = _render()

    # Token-budget guard: if the assembled prompt won't fit num_ctx minus the
    # output reserve, trim the lowest-priority sections first — the situation
    # brief's tail (context_engine builds it with the most important sections
    # first, so its tail is the least critical), then the thesis excerpt,
    # then the philosophy excerpt. Every trim is logged; nothing is silently
    # truncated by Ollama without us knowing.
    budget = num_ctx - _OUTPUT_TOKEN_RESERVE
    est = _estimate_tokens(prompt)
    if est > budget:
        original_est = est
        for _ in range(20):
            if est <= budget:
                break
            if len(brief_text) > 500:
                brief_text = brief_text[: int(len(brief_text) * 0.75)]
            elif len(thesis_excerpt) > 500:
                thesis_excerpt = thesis_excerpt[: int(len(thesis_excerpt) * 0.75)]
            elif len(philosophy_excerpt) > 300:
                philosophy_excerpt = philosophy_excerpt[: int(len(philosophy_excerpt) * 0.75)]
            else:
                break
            prompt = _render()
            est = _estimate_tokens(prompt)
        log.warning(
            f"[{ticker}] Prompt trimmed to fit context budget: "
            f"~{original_est} -> ~{est} tokens (budget {budget})"
        )

    return prompt


# ---------------------------------------------------------------------------
# Ollama call
# ---------------------------------------------------------------------------

_OLLAMA_PS_TIMEOUT = (1, 2)         # (connect, read) seconds


def _ollama_ps_state() -> dict | None:
    """How the server holds the analyst model right after a call, from
    /api/ps: total and GPU-resident bytes, their ratio, and the loaded
    context length. The digest alone doesn't say how the model ran: the
    GPU/CPU split moved 79/81, 64/81, 78/81 and 77/81 layers under one
    digest, with a 2.6x speed change (audit 2026-11-07 09:07 #3). None when
    the read fails or the model isn't listed. Log-only; never raises."""
    try:
        models = requests.get(f"{OLLAMA_HOST}/api/ps", timeout=_OLLAMA_PS_TIMEOUT).json().get("models") or []
        names = {ANALYST_MODEL, ANALYST_MODEL if ":" in ANALYST_MODEL.split("/")[-1]
                 else f"{ANALYST_MODEL}:latest"}
        m = next((m for m in models if names & {m.get("name"), m.get("model")}), None)
        if m is None:
            return None
        size, vram = m.get("size"), m.get("size_vram")
        share = (round(vram / size, 4) if isinstance(size, (int, float)) and size > 0
                 and isinstance(vram, (int, float)) else None)
        return {"size": size, "size_vram": vram, "vram_share": share,
                "context_length": m.get("context_length"),
                "digest": (m.get("digest") or "")[:12] or None}
    except Exception:
        return None


def _conviction_distribution(tokens) -> dict | None:
    """The model's probability over the conviction digit it wrote, from the
    same call's top-5 token logprobs: an expected value and P(>=7) instead of
    one integer that clusters at 5 and 7 (SEF research R5, after G-Eval).
    Log-only. None when the field or logprobs are missing."""
    import math
    if not tokens:
        return None
    text = ""
    for i, tok in enumerate(tokens):
        if re.search(r'"conviction"\s*:\s*$', text) and (tok.get("token") or "").strip():
            probs = {}
            for alt in tok.get("top_logprobs") or [tok]:
                t = (alt.get("token") or "").strip()
                if t.isdigit() and 1 <= int(t) <= 9:
                    probs[int(t)] = probs.get(int(t), 0.0) + math.exp(alt.get("logprob", -99))
            total = sum(probs.values())
            if not total:
                return None
            nxt = tokens[i + 1].get("token", "") if i + 1 < len(tokens) else ""
            return {
                "chosen": (tok.get("token") or "").strip() + ("0" if nxt.startswith("0") else ""),
                "expected": round(sum(v * p for v, p in probs.items()) / total, 3),
                "p_ge7": round(sum(p for v, p in probs.items() if v >= 7) / total, 3),
                "probs": {str(v): round(p / total, 3) for v, p in sorted(probs.items())},
                "mass": round(total, 3),     # share of probability on 1-9 digits
                # A 10 is two tokens; its "1" counts as 1 above (review 5 #3).
                "first_digit_only": nxt.startswith("0"),
            }
        text += tok.get("token") or ""
    return None


def _ollama_options(num_ctx: int = _NUM_CTX) -> dict:
    """The sampling options sent with every analyst call. Anything not here
    (top_p, top_k, seed, ...) is left to the model's own defaults, which
    _ollama_identity records as model_parameters. No seed is sent."""
    return {
        "temperature":    0.2,
        "num_predict":    _NUM_PREDICT,
        "num_ctx":        num_ctx,
        "repeat_penalty": 1.1,
    }


def _call_ollama(prompt: str, num_ctx: int = _NUM_CTX) -> str | None:
    _LAST_CALL_STATS.clear()  # a failed call must not inherit the last one's counts
    payload = {
        "model":   ANALYST_MODEL,
        "prompt":  prompt,
        "stream":  False,
        "options": _ollama_options(num_ctx),
        # Token probabilities, for the log-only conviction distribution
        # (SEF research R5, 10-29). Doesn't change sampling.
        "logprobs":     True,
        "top_logprobs": 5,
    }
    # What was sent, for provenance (M7): kept apart from _LAST_CALL_STATS,
    # which holds only what a successful call returned.
    _LAST_CALL_SENT.clear()
    _LAST_CALL_SENT.update({"options": dict(payload["options"]),
                            "seed": payload["options"].get("seed"),
                            "top_logprobs": payload["top_logprobs"]})
    try:
        # Real 72B completions on this hardware routinely land at 182-195s
        # (CPU-offloaded portion of the model, ~47GB not fitting in VRAM) —
        # the old 180s timeout was cutting off almost every call right at
        # the finish line, silently falling back to a stub recommendation
        # (conviction=1, pass_to_risk=False) on ~100% of calls for days
        # (found 2026-07-17 investigating an unrelated chat feature — grep
        # helios logs for "Stub recommendation" going back to 07-15).
        # 400s gives real headroom above the observed ~195s ceiling.
        resp = requests.post(
            f"{OLLAMA_HOST}/api/generate",
            json=payload,
            timeout=400,
        )
        resp.raise_for_status()
        _LAST_CALL_FAILURE["kind"] = None
        body = resp.json()
        # What Ollama actually did with the prompt (professor C26): if
        # prompt_eval_count reaches num_ctx, the head of the prompt (the
        # instructions and schema) was silently dropped.
        _LAST_CALL_STATS.update({k: body.get(k) for k in (
            "prompt_eval_count", "eval_count", "done_reason", "total_duration")})
        _LAST_CALL_STATS["num_ctx"] = num_ctx
        try:   # log-only: must never fail a finished call (review 5 #3)
            _LAST_CALL_STATS["conviction_logprobs"] = _conviction_distribution(body.get("logprobs"))
        except Exception as e:
            _LAST_CALL_STATS["conviction_logprobs"] = None
            log.debug(f"conviction logprobs unreadable: {e}")
        if body.get("done_reason") == "length":
            log.warning(f"Ollama reply hit num_predict ({_NUM_PREDICT}); the JSON may be cut off")
        return body.get("response", "")
    except requests.exceptions.Timeout:
        # Was reported as "unreachable" (limitations audit 12:53, #8).
        _LAST_CALL_FAILURE["kind"] = "timeout"
        log.warning(f"Ollama call timed out after 400 s at {OLLAMA_HOST}")
        return None
    except requests.exceptions.ConnectionError:
        _LAST_CALL_FAILURE["kind"] = "unreachable"
        log.warning(f"Ollama not reachable at {OLLAMA_HOST}")
        return None
    except Exception as e:
        _LAST_CALL_FAILURE["kind"] = "error"
        log.warning(f"Ollama call failed: {e}")
        return None


# Why the last _call_ollama returned None, for the stub's reason text.
_LAST_CALL_FAILURE: dict = {"kind": None}
# Token counts from the last successful call, recorded in provenance (C26).
_LAST_CALL_STATS: dict = {}
# The options the last call sent (M7), set before the request goes out.
_LAST_CALL_SENT: dict = {}
_STUB_REASONS = {"timeout": "Ollama timed out", "unreachable": "Ollama unreachable",
                 "error": "Ollama call failed"}


def count_distinct_sources(sources: list) -> int:
    """Pure helper for the multi-source corroboration gate (2026-08-30,
    user request) -- deduplicates the model's "sources" list on
    (type, detail-prefix) so it can't clear the >=2 threshold in analyze()
    by listing the same fact twice under different wording. Extracted as
    its own function (same pattern as agents/chase_risk.py and
    agents/price_action.py) so the counting logic is unit-testable without
    mocking the Ollama call."""
    return len({
        (s.get("type"), (s.get("detail") or "")[:80])
        for s in (sources or []) if isinstance(s, dict) and s.get("type")
    })



def _source_mix_record(sources) -> dict:
    """Record only (agents/source_mix.py): the cited sources split into
    external, brief-section and other, on the gate's own dedupe, and whether
    _MIN_DISTINCT_SOURCES would be met by the external ones alone. Nothing
    reads it to decide. Never raises."""
    try:
        from agents.source_mix import source_mix
        return source_mix(sources, _MIN_DISTINCT_SOURCES)
    except Exception as e:
        return {"error": type(e).__name__}


def _news_timeline_enqueue(ticker: str, signal_id, trigger, prompt, prompt_at=None) -> None:
    """Record only (agents/news_timeline.py, config NEWS_TIMELINE_RECORD_ENABLED):
    after the verdict row is written, queue the ticker's last-7-days news
    timeline for this verdict on the news-timeline thread. No I/O here: the
    reads and the row happen on that thread, off the verdict path. Only
    verdicts on config.NEWS_TIMELINE_PATHS whose row was written (an int
    signal_id). Nothing reads it to decide. Never raises."""
    try:
        import config
        if not getattr(config, "NEWS_TIMELINE_RECORD_ENABLED", False):
            return
        path = trigger.get("path") if isinstance(trigger, dict) else None
        if path not in tuple(getattr(config, "NEWS_TIMELINE_PATHS", ())):
            return
        if not isinstance(signal_id, int) or isinstance(signal_id, bool):
            return
        from agents.news_timeline import enqueue
        enqueue({"ticker": ticker, "signal_id": signal_id, "env": config.TRADING_ENV,
                 "path": path, "verdict_at": datetime.now(timezone.utc), "prompt": prompt,
                 "prompt_at": prompt_at,
                 "trigger": {"url": trigger.get("url"), "title": trigger.get("title")}})
    except Exception as e:
        log.debug(f"[{ticker}] news timeline not queued: {e}")


def _commit_log_enqueue(candidate, trigger, prompt, result, status="verdict") -> None:
    """Record only (agents/commit_log.py, config HASH_COMMIT_LOG_ENABLED, off by
    default): queue this verdict for the salted hash-commitment log. No I/O
    here; the thread does the writes. Never raises, never touches the result."""
    try:
        from agents.commit_log import enqueue
        enqueue(candidate, trigger, prompt, result, status)
    except Exception as e:
        log.debug(f"commit log not queued: {e}")


# Held-review trigger paths whose verdicts also get prior_verdicts_72h (audit
# 2026-11-26-1053 #1), the same names as crew._HELD_REVIEW_PATHS. A held name
# in the daily scan (path daily_scan) is not a review and is left out.
_PRIOR_VERDICTS_REVIEW_PATHS = ("scheduled_review", "earnings_review", "plan_level_review",
                                "red_flag_review")


def _prior_verdicts_due(action, trigger) -> bool:
    """Whether this verdict records prior_verdicts_72h: an OPEN or ADD, or any
    verdict on a held-review path (_PRIOR_VERDICTS_REVIEW_PATHS). Record only."""
    if action in ("OPEN", "ADD"):
        return True
    return isinstance(trigger, dict) and trigger.get("path") in _PRIOR_VERDICTS_REVIEW_PATHS


def _prior_verdicts(ticker: str) -> list | None:
    """Shadow record for buy verdicts (limitations audit 2026-10-28 14:53,
    #1b) and held reviews (audit 2026-11-26-1053 #1): the ticker's verdicts
    in the previous 72 h, so whether a buy agreed with recent passes, or what
    record a review was weighed against, can be measured later. Logged only;
    nothing gates on it. Read before this verdict is written, so it excludes
    itself."""
    try:
        import db
        return [{"t": str(v["timestamp"])[:16], "signal": v["signal"],
                 "c": v["conviction"], "udr": v["udr"]} for v in db.get_recent_verdicts(ticker)]
    except Exception:
        return None


# A figure glued to a letter or digit ("Q4") is not a move (SEF 138b).
_UPSIDE_RANGE = re.compile(r"(?<![A-Za-z\d.])([-+]?\d+(?:\.\d+)?)\s*%?\s*(?:to|–|—|-)\s*([-+]?\d+(?:\.\d+)?)\s*%")
_UPSIDE_ONE = re.compile(r"(?<![A-Za-z\d.])([-+]?\d+(?:\.\d+)?)\s*%")


def _upside_range(text) -> tuple[float | None, float | None]:
    """(low, high) percent from catalyst.expected_upside_if_positive, e.g.
    "+8 to +15%" -> (8.0, 15.0), "+10%" -> (10.0, 10.0); (None, None) when
    there is no percent figure ("Unknown"). Log-only."""
    s = str(text or "")
    # Whichever figure comes first: a later range ("falls 3-4% if miss")
    # mustn't beat an earlier single upside (professor 59i).
    r, one = _UPSIDE_RANGE.search(s), _UPSIDE_ONE.search(s)
    # A range starting at a year is not a move ("Q3 2026 to +12%", SEF 138):
    # fall back to the single percent figure. A real >100% range stays
    # ("+100 to +150%", professor 59j).
    if r and re.fullmatch(r"(19|20)\d\d", r[1]) and s[r.end(1):r.end(1) + 1] != "%":
        r = None
    if r and (not one or r.start() <= one.start()):
        a, b = float(r[1]), float(r[2])
        return min(a, b), max(a, b)
    return (float(one[1]), float(one[1])) if one else (None, None)


def _catalyst_check(ticker: str, parsed: dict) -> dict:
    """Shadow record of how the model's catalyst date relates to the calendar
    (limitations audit 2026-10-28 14:53, #5). Logged only; the rate gate
    is unchanged. past_or_today: the date is on or before today's ET date
    (it floors to 1 day in compute_weeks_to_catalyst, the most favourable
    rate). month_only: "YYYY-MM",
    read as the 15th. days_to_catalyst_raw: ET days to that date, not
    floored (negative when past). catalyst_upside_low/high_pct: the
    catalyst's own stated move (expected_upside_if_positive), beside the
    12-month expected_return_pct the rate gate divides (audit 11-06 09:31
    #4, packet G31); which one a rate should use is Luke's."""
    cat = parsed.get("catalyst") or {}
    raw = str(cat.get("date") or "").strip()
    out = {"model_date": raw or None, "past_or_today": None,
           "month_only": bool(re.fullmatch(r"\d{4}-\d{2}", raw)),
           "calendar_next_earnings": None, "days_model_vs_calendar": None,
           "weeks_to_catalyst_utc": None, "weeks_to_catalyst_et": None,
           "days_to_catalyst_raw": None, "catalyst_upside_low_pct": None,
           "catalyst_upside_high_pct": None}
    try:
        out["catalyst_upside_low_pct"], out["catalyst_upside_high_pct"] = _upside_range(
            cat.get("expected_upside_if_positive"))
    except Exception:
        pass
    try:
        # The gate's UTC-midnight distance and an ET-midnight shadow, same
        # clock reading (log-only; agents/catalyst_time.py).
        from agents.catalyst_time import weeks_to_catalyst_et
        now = datetime.now(timezone.utc)
        out["weeks_to_catalyst_utc"] = compute_weeks_to_catalyst(raw or None, as_of=now)
        out["weeks_to_catalyst_et"] = weeks_to_catalyst_et(raw or None, as_of=now)
        from agents.catalyst_time import parse_catalyst_date
        d = parse_catalyst_date(raw)
        from agents.catalyst_time import today_et
        today = today_et(now)   # the ET calendar day; log-only
        if d is not None:
            out["past_or_today"] = d <= today
            out["days_to_catalyst_raw"] = (d - today).days
        import db
        nxt = db.get_next_earnings(ticker)
        if nxt is not None:
            out["calendar_next_earnings"] = str(nxt)
            if d is not None:
                out["days_model_vs_calendar"] = (d - nxt).days
    except Exception as e:
        out["error"] = str(e)[:120]
    return out


def compute_weeks_to_catalyst(catalyst_date: str | None, as_of: datetime | None = None,
                              month_midpoint: bool | None = None) -> float | None:
    """Pure helper for the minimum-expected-return-rate gate (2026-08-30,
    user request). Parses the model's catalyst.date field, trying the
    most precise format first:
      - "YYYY-MM-DD": exact date.
      - "YYYY-MM": month known, day unknown -- read as the 1st (strptime's
        default), or the 15th when month_midpoint (default:
        CATALYST_MONTH_MIDPOINT_ENABLED, off) is set (audit A1031-0253-1).
      - "ongoing", empty, or anything unparseable: no defined timeframe
        at all -- returns None. Callers must treat None as "can't compute
        a rate," not as passing or failing the gate on its own; analyze()
        chooses to fail closed (see its own comment) since "ongoing" is
        also literally what catalyst_quality's own 1/5 rubric calls a
        weak catalyst.
    A catalyst dated today or in the past is floored to 1 day (1/7 week)
    rather than returning zero or a negative number -- "reading an
    earnings report and expecting a move the next session" is meant to
    describe an imminent, not-yet-priced-in catalyst, not a broken one;
    the floor keeps the resulting rate large and finite instead of
    infinite or negative."""
    if not catalyst_date:
        return None
    text = catalyst_date.strip().lower()
    if text == "ongoing":
        return None
    now = as_of or datetime.now(timezone.utc)

    parsed = None
    for fmt in ("%Y-%m-%d", "%Y-%m"):
        try:
            parsed = datetime.strptime(catalyst_date.strip(), fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        return None
    if month_midpoint is None:
        try:
            from config import CATALYST_MONTH_MIDPOINT_ENABLED as month_midpoint
        except ImportError:
            month_midpoint = False
    if month_midpoint and re.fullmatch(r"\d{4}-\d{1,2}", catalyst_date.strip()):
        parsed = parsed.replace(day=15)

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    days = (parsed - now).total_seconds() / 86400
    return max(days, 1.0) / 7.0


def expected_return_per_week(expected_return_pct: float | None, weeks_to_catalyst: float | None) -> float | None:
    """Pure helper: the rate the minimum-expected-return-rate gate
    actually checks. Returns None (not a default of 0 or an exception)
    if either input is missing -- callers decide how to treat that,
    same "None means can't compute, don't guess" posture as
    compute_weeks_to_catalyst above."""
    if expected_return_pct is None or weeks_to_catalyst is None or weeks_to_catalyst <= 0:
        return None
    return expected_return_pct / weeks_to_catalyst


# A code constant, not a config.py setting: env_sha does not cover it.
# provenance.config (malformed_catalyst_policy) and code_sha do.
MALFORMED_CATALYST_POLICY = "watch_rate_scoped"
_DATED_CHECK_AS_OF = datetime(2000, 1, 1, tzinfo=timezone.utc)   # dated-ness doesn't depend on it


def _malformed_catalyst_fields(parsed: dict) -> list[str]:
    """Which catalyst fields of the model's reply are malformed (before
    _normalise_catalyst): "catalyst" when it is neither an object nor null,
    "catalyst.date" when it is set and not a string, and
    "expected_return_pct" when it is null or not a finite number (a bool
    counts as not a number) while the catalyst carries a date
    compute_weeks_to_catalyst can read. _analyze_inner acts on
    "expected_return_pct" only at the rate gate. The replay gate chain
    lifts this."""
    fields: list[str] = []
    cat = parsed.get("catalyst")
    if not isinstance(cat, (dict, type(None))):
        fields.append("catalyst")
        cat = None
    date = (cat or {}).get("date")
    if date is not None and not isinstance(date, str):
        fields.append("catalyst.date")
    elif isinstance(date, str) and compute_weeks_to_catalyst(
            date, as_of=_DATED_CHECK_AS_OF, month_midpoint=False) is not None:
        erp = parsed.get("expected_return_pct")
        try:
            ok = (erp is not None and not isinstance(erp, bool)
                  and math.isfinite(float(erp)))
        except (TypeError, ValueError, OverflowError):
            ok = False
        if not ok:
            fields.append("expected_return_pct")
    return fields


def _normalise_catalyst(parsed: dict) -> None:
    """In place: a catalyst that is neither an object nor null becomes {},
    and a non-string catalyst.date becomes its text when it is an int or
    float (not a bool), else None. The replay gate chain
    lifts this."""
    if not isinstance(parsed.get("catalyst", {}), (dict, type(None))):
        parsed["catalyst"] = {}
    cat = parsed.get("catalyst")
    if isinstance(cat, dict) and cat.get("date") is not None and not isinstance(cat["date"], str):
        raw = cat["date"]
        cat["date"] = (str(raw) if isinstance(raw, (int, float))
                       and not isinstance(raw, bool) else None)


def _malformed_catalyst_watch(ticker: str, parsed: dict, gates: list, fields: list[str],
                              action: str) -> str:
    """The malformed-catalyst downgrade: one WARNING, the gate, pass_to_risk
    False and the reasoning note. Returns the new action (WATCH)."""
    names = ", ".join(fields)
    log.warning(f"[{ticker}] Malformed {names} in the model's reply: {action} -> WATCH, not routed")
    gates.append(f"malformed catalyst ({names}): {action} -> WATCH")
    parsed["pass_to_risk"] = False
    parsed["reasoning"] = str(parsed.get("reasoning") or "") + f" [Downgraded: malformed {names}]"
    return "WATCH"


def _alert_held_sell_as_watch(ticker: str, model_action: str, fields: list[str]) -> str:
    """A held position's TRIM/EXIT lowered to WATCH by the malformed-catalyst
    rule: one Telegram per ticker and action per 24 h (system_state
    malformed_sell_alert_at_<TICKER>_<ACTION>, written only after a send
    that went out), so the model's wish to sell is not left in a log line.
    A failed state read skips the alert this time. Never raises. Returns
    the outcome for decision.malformed_sell_alert: "sent", "throttled",
    "skipped_state_error", "send_failed" (alerts._send returned None or
    raised) or "error" (anything else raised)."""
    status = "error"
    try:
        import db
        from datetime import datetime as _dt, timezone as _tz
        key = f"malformed_sell_alert_at_{ticker}_{model_action}"
        try:
            last = db.get_state_strict(key)
        except Exception as e:
            log.warning(f"[{ticker}] malformed-catalyst sell alert skipped: state read failed: {e}")
            return "skipped_state_error"
        now = _dt.now(_tz.utc)
        if last:
            try:
                sent = _dt.fromisoformat(last)
                if sent.tzinfo is None:
                    sent = sent.replace(tzinfo=_tz.utc)
                if (now - sent).total_seconds() < 24 * 3600:
                    return "throttled"
            except (ValueError, TypeError):
                pass    # unreadable: send, and the write below replaces it
        import alerts
        text = (f"⚠️ <b>{ticker}: model said {model_action} on a held position</b>\n"
                f"The verdict was held as WATCH because of malformed field(s): "
                f"{', '.join(fields)}. The stop is unchanged.")
        status = "send_failed"
        if alerts._send(text) is not None:
            status = "sent"
            db.set_state(key, now.isoformat())
    except Exception as e:
        log.warning(f"[{ticker}] malformed-catalyst sell alert failed: {e}")
    return status


# ---------------------------------------------------------------------------
# JSON extraction (robust to 3B model quirks)
# ---------------------------------------------------------------------------

def _extract_json(raw: str) -> dict | None:
    if not raw:
        return None

    cleaned = re.sub(r"```(?:json)?", "", raw).strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass

    # Last resort: pull individual fields from malformed output
    log.warning("JSON parse failed — attempting field extraction")
    extracted: dict = {}
    for field, pattern in [
        ("action",        r'"action"\s*:\s*"(\w+)"'),
        ("conviction",    r'"conviction"\s*:\s*(\d+)'),
        ("thesis_strength", r'"thesis_strength"\s*:\s*(\d+)'),
        ("catalyst_quality", r'"catalyst_quality"\s*:\s*(\d+)'),
        ("valuation_risk_reward", r'"valuation_risk_reward"\s*:\s*(\d+)'),
        ("data_completeness", r'"data_completeness"\s*:\s*(\d+)'),
        ("thesis_bucket", r'"thesis_bucket"\s*:\s*"([^"]+)"'),
        ("reasoning",     r'"reasoning"\s*:\s*"([^"]+)"'),
        ("pass_to_risk",  r'"pass_to_risk"\s*:\s*(true|false)'),
        ("upside_downside_ratio", r'"upside_downside_ratio"\s*:\s*([0-9.]+)'),
        ("expected_return_pct", r'"expected_return_pct"\s*:\s*(-?[0-9.]+)'),
        ("expected_downside_pct", r'"expected_downside_pct"\s*:\s*(-?[0-9.]+)'),
    ]:
        m = re.search(pattern, cleaned, re.IGNORECASE)
        if m:
            val = m.group(1)
            if field in ("conviction", "thesis_strength", "catalyst_quality",
                         "valuation_risk_reward", "data_completeness"):
                extracted[field] = int(val)
            elif field == "pass_to_risk":
                extracted[field] = val.lower() == "true"
            elif field in ("upside_downside_ratio", "expected_return_pct", "expected_downside_pct"):
                extracted[field] = float(val)
            else:
                extracted[field] = val

    if extracted:
        extracted["_salvaged"] = True  # see analyze(): never routes an action
    return extracted if extracted else None


def _reply_parse_mode(raw: str, parsed: dict) -> str:
    """Which _extract_json path read raw into parsed: "json" (the whole reply,
    fences removed), "json_substring" (the outermost {...} in it) or
    "salvaged" (fields regex-pulled from broken JSON). Log-only. Kept out of
    _extract_json, whose source the prompt-order A/B tool_sha hashes."""
    if parsed.get("_salvaged"):
        return "salvaged"
    try:
        json.loads(re.sub(r"```(?:json)?", "", raw).strip())
        return "json"
    except ValueError:
        return "json_substring"


# ---------------------------------------------------------------------------
# Stub for unavailable model
# ---------------------------------------------------------------------------

LOW_CONVICTION_SELL_MAX = 4   # TRIM passes at or below this, if confirmed
EXIT_CONVICTION_MAX = 2       # EXIT (sell everything) only at or below this
LOW_CONVICTION_CONFIRM_MAX_AGE_DAYS = 7  # confirming verdict must be this recent


def _signal_age_days(signal: dict) -> float:
    from datetime import datetime, timezone
    ts = signal.get("timestamp")
    if not isinstance(ts, datetime):
        return 0.0  # unknown age: don't block on it
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds() / 86400


def _review_session() -> str | None:
    """market_data.market_session() now, or None if it fails. Never raises."""
    try:
        from market_data import market_session
        return market_session()
    except Exception as e:
        log.debug(f"review session label failed: {e}")
        return None


def _sell_confirm_record(ticker: str, prev: dict | None, trigger: dict | None) -> dict:
    """Record-only (audit 11-06 23:24 #4): how independent the confirming
    verdict is. The rule itself has no spacing, trigger or position test;
    these let one be set from data. None where unknown."""
    from datetime import datetime, timezone
    rec = {"prev_signal_id": None, "prev_at": None, "confirm_gap_s": None,
           "prev_trigger_path": None, "confirm_same_item": None, "confirm_before_open": None}
    if not prev:
        return rec
    ts = prev.get("timestamp")
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        rec["prev_at"] = ts.isoformat()
        rec["confirm_gap_s"] = round((datetime.now(timezone.utc) - ts).total_seconds(), 1)
    rec["prev_signal_id"] = prev.get("id")
    pt = prev.get("trigger") if isinstance(prev.get("trigger"), dict) else None
    if pt is not None:
        rec["prev_trigger_path"] = pt.get("path")
        cur = trigger or {}
        pairs = [(pt.get(k), cur.get(k)) for k in ("url", "title") if pt.get(k) and cur.get(k)]
        if pairs:
            rec["confirm_same_item"] = any(x == y for x, y in pairs)
    try:
        import db
        opened = (db.get_position_stop(ticker, strict=True) or {}).get("opened_at")
        if isinstance(opened, datetime) and isinstance(ts, datetime):
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=timezone.utc)
            rec["confirm_before_open"] = ts < opened
    except Exception:
        pass
    return rec


def _buy_confirm_record(ticker: str, trigger: dict | None) -> dict:
    """Record-only: the verdict before this OPEN/ADD on the ticker, so a
    rule that needs two agreeing buy verdicts can be counted from data
    before anyone sets one. prev_action and prev_conviction are that
    verdict's final action and conviction; the rest is _sell_confirm_record's
    (confirm_gap_s, confirm_same_item, ...). Read before this verdict is
    logged, so it excludes itself. No agreement or gap rule is applied.
    prev_read: ok, none (no earlier verdict) or "error: <class>". Never
    raises."""
    rec = {"prev_read": None, "prev_action": None, "prev_conviction": None}
    try:
        import db
        prev = db.get_latest_signal_for(ticker, with_trigger=True, strict=True)
    except Exception as e:
        rec["prev_read"] = f"error: {type(e).__name__}"
        return rec
    try:
        rec["prev_read"] = "ok" if prev else "none"
        if prev:
            rec["prev_action"] = prev.get("signal")
            conf = prev.get("confidence")
            rec["prev_conviction"] = round(float(conf) * 10) if conf is not None else None
        rec.update(_sell_confirm_record(ticker, prev, trigger))
    except Exception as e:
        rec["error"] = type(e).__name__
    return rec


_ENTRY_RULE_REGIMES = ("Neutral", "Risk-Off", "Strong Risk-Off")   # the c>=7 OPEN rule below


def _regime_entry_record(ticker: str, regime_str: str, model_action: str | None,
                         rule_fired: bool) -> dict:
    """Record-only (audit 11-07 01:08 #5): which regime entry rule this
    buy-side verdict met, and the ticker's own sector regime, which
    REGIME_OVERALL_ONLY leaves out of entries. The event path's only regime
    rule is c>=7 for an OPEN in Neutral/Risk-Off/Strong Risk-Off; Strong
    Risk-Off's entry block exists only on the scan path. Never raises."""
    rec = {"regime": regime_str, "model_action": model_action,
           # The rule gates OPENs only, so an ADD reads none (SEF 147o).
           "rule": ("open_min_c7" if model_action == "OPEN" and regime_str in _ENTRY_RULE_REGIMES
                    else "none"),
           "rule_fired": rule_fired, "sector_etf": None, "sector_regime": None}
    try:
        from ingestion.sp500_universe import SECTOR_ETF_MAP, get_sp500_constituents
        sector = (get_sp500_constituents().get(ticker) or {}).get("gics_sector")
        etf = SECTOR_ETF_MAP.get(sector) if sector else None
        rec["sector_etf"] = etf
        if etf:
            import db
            rec["sector_regime"] = db.get_latest_sector_regime(etf)
    except Exception as e:
        rec["sector_regime"] = {"error": type(e).__name__}
    return rec


def _last_exit_record(ticker: str, now=None) -> dict:
    """Record-only (audit 2026-11-10 10:53 #7): the ticker's last closed
    position on a buy-side verdict, so a re-entry soon after an exit (NVDA
    11-05: stopped out 09:45, bought back 11:08) can be counted. The brief
    does not show it. {"exited": False} when none, {"error": <type>} on a
    read error. Never raises."""
    from datetime import datetime, timezone
    try:
        import db
        row = db.last_closed_outcome(ticker)
    except Exception as e:
        return {"error": type(e).__name__}
    if not row:
        return {"exited": False}
    try:
        now = now or datetime.now(timezone.utc)
        exit_at = row["exit_at"]
        hours = None
        if isinstance(exit_at, datetime):
            if exit_at.tzinfo is None:
                exit_at = exit_at.replace(tzinfo=timezone.utc)
            hours = round((now - exit_at).total_seconds() / 3600, 2)
        return {"exited": True, "outcome_id": row["id"],
                "exit_at": exit_at.isoformat() if hasattr(exit_at, "isoformat") else exit_at,
                "hours_since_exit": hours, "outcome_pct": row["outcome_pct"],
                "exit_source": row["exit_source"]}
    except Exception as e:
        return {"error": type(e).__name__}


_SCAN_REASON_KEYS = ("scan_type", "priority", "composite_score", "technical_score", "momentum_score",
                     "catalyst_score", "thesis_alignment_score", "catalyst_detail",
                     "technical_notes", "momentum_notes", "thesis_notes")

_BY_POSITION_TTL_S = 600
_BY_POSITION_CACHE: dict = {}


def _track_record_by_position() -> dict:
    """Record-only (audit 11-06 23:24 #8): the track record per position
    (db.get_conviction_calibration_by_position) beside the per-tranche block
    the prompt shows, cached 10 min per process so each verdict doesn't add
    a pooled read. {"rows": [...], "computed_at": ISO} or {"error": <type>};
    errors are not cached (m607). Never raises."""
    import time
    from datetime import datetime, timezone
    hit = _BY_POSITION_CACHE.get("v")
    if hit and time.monotonic() - hit[0] < _BY_POSITION_TTL_S:
        return hit[1]
    try:
        import db
        out = {"rows": db.get_conviction_calibration_by_position(),
               "computed_at": datetime.now(timezone.utc).isoformat()}
    except Exception as e:
        return {"error": type(e).__name__}
    _BY_POSITION_CACHE["v"] = (time.monotonic(), out)
    return out


def _low_conviction_sell(ticker: str, action: str, conviction: int, trigger: dict | None = None,
                         record: dict | None = None) -> tuple[str, bool, str]:
    """Decide a TRIM/EXIT at conviction <= 4. Returns (action, pass_to_risk, note).
    Needs the previous analyst verdict on this ticker to be <= 4 too, so one
    noisy reading can't sell; db.get_latest_signal_for skips routing rows and
    runs before this analysis is logged. `record`, when given, is filled
    with _sell_confirm_record's fields (record-only)."""
    try:
        import db
        prev = db.get_latest_signal_for(ticker, with_trigger=True)
    except Exception as e:
        log.warning(f"[{ticker}] low-conviction sell: previous verdict lookup failed: {e}")
        prev = None
    if record is not None:
        try:
            record.update(_sell_confirm_record(ticker, prev, trigger))
        except Exception as e:
            record["error"] = type(e).__name__
    if prev and _signal_age_days(prev) > LOW_CONVICTION_CONFIRM_MAX_AGE_DAYS:
        return action, False, (f"Low-conviction {action} held for confirmation: previous "
                               f"verdict is older than {LOW_CONVICTION_CONFIRM_MAX_AGE_DAYS} days")
    prev_conv = round(prev["confidence"] * 10) if prev else None
    if prev_conv is None or prev_conv > LOW_CONVICTION_SELL_MAX:
        return action, False, (f"Low-conviction {action} held for confirmation: previous "
                               f"verdict conviction {prev_conv}, needs <= {LOW_CONVICTION_SELL_MAX}")
    if action == "EXIT" and conviction > EXIT_CONVICTION_MAX:
        return "TRIM", True, (f"EXIT at conviction {conviction} reduced to TRIM "
                              f"(EXIT needs <= {EXIT_CONVICTION_MAX}); previous verdict {prev_conv}")
    return action, True, f"Low-conviction {action} confirmed: previous verdict conviction {prev_conv}"


def _stub_recommendation(candidate: dict, reason: str) -> dict:
    ticker = candidate.get("ticker", "UNKNOWN")
    log.warning(f"[{ticker}] Stub recommendation — {reason}")
    try:
        from feed import emit
        emit("analyst", ticker, f"No verdict ({reason}) — skipping", "neutral")
    except Exception:
        pass
    # This used to be a WARNING-level log line and nothing else — a real
    # multi-day outage (every single analysis silently falling back to a
    # stub from 2026-07-15 through 2026-07-17, ~137 calls, because the old
    # 180s timeout was too tight) went completely unnoticed because nobody
    # was grepping logs for it. Throttled to once/hour so a genuinely
    # unhealthy model gets surfaced fast without spamming on every call.
    try:
        import db
        from datetime import datetime as _dt, timezone as _tz
        last = db.get_state("stub_recommendation_alert_at")
        now = _dt.now(_tz.utc)
        due = True
        if last:
            try:
                due = (now - _dt.fromisoformat(last)).total_seconds() >= 3600
            except ValueError:
                pass
        if due:
            db.set_state("stub_recommendation_alert_at", now.isoformat())
            import alerts
            alerts._send(
                f"⚠️ <b>Analyst falling back to stub</b> — {ticker}: {reason}\n"
                f"The 72B model didn't return a usable response, so this and any "
                f"other recent analyses defaulted to WATCH/no-action instead of a "
                f"real recommendation. Check Ollama health if this keeps happening."
            )
    except Exception as e:
        log.warning(f"stub_recommendation alert failed: {e}")

    # Auto-recovery driven by REAL production failures, not a synthetic probe
    # — found 2026-07-21: the periodic check_ollama_gpu_health task kept
    # reporting healthy (its own probe always finished under 300s) while
    # real analyst calls kept timing out at 400s all day, because that
    # probe itself was adding load to the 72B server's single concurrency
    # slot. This reacts to what's actually failing: 2+ stub fallbacks
    # within a 20-minute window means something is genuinely wrong right
    # now, independent of what any synthetic health check believes.
    try:
        import db
        from datetime import datetime as _dt, timezone as _tz
        now = _dt.now(_tz.utc)
        streak_start_raw = db.get_state("stub_streak_start")
        streak_start = None
        if streak_start_raw:
            try:
                streak_start = _dt.fromisoformat(streak_start_raw)
            except ValueError:
                pass
        if streak_start is None or (now - streak_start).total_seconds() > 1200:
            streak_start = now
            streak_count = 1
        else:
            streak_count = int(db.get_state("stub_streak_count") or "0") + 1
        db.set_state("stub_streak_start", streak_start.isoformat())
        db.set_state("stub_streak_count", str(streak_count))

        if streak_count >= 2:
            db.set_state("stub_streak_count", "0")  # avoid re-triggering every call while throttled
            from tasks import restart_ollama_and_alert
            restart_ollama_and_alert(
                f"{streak_count} stub fallbacks in the last 20 minutes (latest: {ticker}, {reason})"
            )
    except Exception as e:
        log.warning(f"stub streak auto-recovery check failed: {e}")

    # Still real (deterministic, not model-derived), unlike everything else
    # in this stub -- no reason to throw away a genuine price-based signal
    # just because Ollama is down.
    try:
        from agents.chase_risk import compute_chase_risk
        chase = compute_chase_risk(ticker)
    except Exception:
        chase = None
    try:
        from agents.price_action import compute_price_action
        price_action = compute_price_action(ticker)
    except Exception:
        price_action = None

    return {
        "ticker":         ticker,
        "action":         "WATCH",
        "conviction":     1,
        "thesis_strength": 1,
        "catalyst_quality": 1,
        "valuation_risk_reward": 1,
        "data_completeness": 1,
        "chase_risk": chase["score"] if chase else None,
        "chase_risk_pct_from_kijun": chase["pct_from_kijun"] if chase else None,
        "price_action": price_action["score"] if price_action else None,
        "price_action_structure": price_action["structure"] if price_action else None,
        "thesis_bucket":  candidate.get("role", "Accelerator"),
        "thesis_summary": f"{ticker} on watchlist — model unavailable.",
        "expectation_gap": {
            "bull_case": "Unknown", "current_price_implies": "Unknown",
            "upside_exists_if": "Unknown", "primary_risk": "Unknown",
        },
        "catalyst": {
            "event": "Unknown", "date": "Unknown",
            "expected_upside_if_positive": "Unknown",
            "expected_downside_if_negative": "Unknown",
            "is_priced_in": False,
        },
        "valuation": {
            "current_multiple": "Unknown", "peer_range": "Unknown",
            "bull_case_target": "Unknown", "downside_scenario": "Unknown",
        },
        "upside_downside_ratio": 0.0,
        "key_risks":       [f"No verdict: {reason}"],
        "sources": [],
        "source_count": 0,
        "expected_return_pct": None,
        "expected_downside_pct": None,
        "weeks_to_catalyst": None,
        "expected_return_per_week": None,
        "trend_template": {"status": "not_run"},
        "options_opportunity": False,
        "options_notes":   None,
        "pass_to_risk":    False,
        "reasoning":       f"Stub: {reason}. Model ({ANALYST_MODEL}) not available.",
        "model_used":      f"stub",
        "timestamp":       datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# Main analyst function
# ---------------------------------------------------------------------------

def _log_failed_analysis(candidate: dict, kind: str, reason: str, prompt: str | None = None,
                         trigger: dict | None = None, raw: str | None = None,
                         error: Exception | None = None, called: bool = True) -> None:
    """A signals row (signal ANALYST_FAILED) for an analysis that produced no
    verdict: an Ollama timeout, an unreachable server or error, an empty or
    unparseable reply, a salvaged reply that isn't routed, or an exception
    (M166). Without it the verdict table held only the successful draws.

    Log-only. model is NULL (the attempted model is in provenance.model), so
    filters on the model column don't count it as a verdict, and the prompt
    text isn't stored (only its hash), so prompt replays don't sample it.
    ANALYST_FAILED is in db._NON_ANALYST_SIGNALS. Never raises."""
    ticker = candidate.get("ticker", "UNKNOWN")
    try:
        import hashlib
        import db
        try:
            provenance = _provenance(prompt or "")
        except Exception as e:
            provenance = {"code_sha": _CODE_SHA.get("code_sha"), "head_sha": _CODE_SHA.get("head_sha"),
                          "model": ANALYST_MODEL, "provenance_error": type(e).__name__}
        if not prompt:
            provenance["prompt_sha"] = None
        provenance["trigger"] = trigger
        # Only when this analysis reached the model: otherwise the module
        # state belongs to an earlier call.
        provenance["llm_call"] = ({**_LAST_CALL_STATS,
                                   "prompt_tokens_est": _estimate_tokens(prompt) if prompt else None,
                                   "options": _LAST_CALL_SENT.get("options"),
                                   "seed": _LAST_CALL_SENT.get("seed")} if called else None)
        failure = {"kind": kind, "reason": reason[:300],
                   "ollama_failure": _LAST_CALL_FAILURE.get("kind") if called else None,
                   "error_type": type(error).__name__ if error is not None else None,
                   "error": str(error)[:300] if error is not None else None}
        if raw:
            failure.update(raw_reply_sha=hashlib.sha256(raw.encode()).hexdigest()[:12],
                           raw_reply_len=len(raw),
                           raw_reply_head=redact_account_figures(raw[:2000]))
        failed_sid = db.log_signal(ticker, "ANALYST_FAILED", None, f"No verdict ({kind}): {reason}"[:500],
                      model=None, provenance=provenance,
                      decision={"failure": failure, "downgraded_reason": None, "malformed_fields": None,
                                "return_malformed": None, "malformed_sell_alert": None,
                                "held_review": candidate.get("held_review") is True})
        # Record only (agents/commit_log.py): the failure is committed too, so
        # the log is not limited to verdicts. Join key: the ANALYST_FAILED row id.
        provenance["signal_id"] = (failed_sid if isinstance(failed_sid, int)
                                   and not isinstance(failed_sid, bool) else None)
        _commit_log_enqueue(candidate, trigger, prompt or "",
                            {"ticker": ticker, "action": "ANALYST_FAILED", "failure": failure,
                             "provenance": provenance, "model_used": ANALYST_MODEL}, "failed")
    except Exception as e:
        log.warning(f"[{ticker}] failed-analysis record not written: {e}")


_EVENT_TIME_KEYS = ("timestamp", "published_at", "event_time", "filing_date", "date")


def trigger_record(path: str, event: dict | None = None) -> dict:
    """What started this analysis, for the verdict's provenance (audit 16:53,
    A1653-2). Log-only: never passed to the prompt."""
    e = event or {}
    rec = {"path": path, "source": e.get("source"), "type": e.get("type"),
           "title": (e.get("title") or "")[:200] or None, "url": e.get("url"),
           "published_at": str(e.get("timestamp") or e.get("published_at") or "") or None,
           # EDGAR only: the filing's own form (a 425 arrives with source
           # sec_form4 and type "Form 4"); None off EDGAR. Log-only.
           "actual_form": e.get("actual_form")}
    # The trigger headline's tone from the screener's keyword lists (not a
    # model), so a buy on a negative headline can be counted (audit 11-05
    # 17:32 #3). Tag only; the gate ignores it.
    # None means no title; "error" means the tagger raised (professor m583).
    rec["title_tone"], rec["title_tone_sha"] = None, None
    if e.get("title"):
        try:
            from agents.screener import TONE_SHA, title_tone
            rec["title_tone"], rec["title_tone_sha"] = title_tone(e["title"]), TONE_SHA
        except Exception:
            rec["title_tone"] = "error"
    # The item's own time, from the first structured key the source carries
    # (M266): EDGAR/arXiv timestamp, news published_at, a rating's
    # event_time, a Form 4 filing_date, a congressional trade date.
    rec["event_time"], rec["event_time_source"] = None, None
    for key in _EVENT_TIME_KEYS:
        if e.get(key):
            rec["event_time"], rec["event_time_source"] = str(e[key]), key
            break
    if e.get("earnings_phase"):
        rec["earnings_phase"] = e["earnings_phase"]   # pre / day / post (event_plan add-on)
    if isinstance(e.get("earnings_timing"), dict):
        # BMO/AMC and the source's own time for an earnings review (audit
        # 2026-11-08 13:18 #3/#6; crew._earnings_timing). Log-only.
        rec["earnings_timing"] = e["earnings_timing"]
    if isinstance(e.get("rating"), dict):
        # pt_only: a maintained or reiterated rating whose news is a price
        # target raise or cut (audit 2026-11-05-0725 #2; G59). "Maintains"
        # (target unchanged) and "Announces" (a first target) are recorded
        # but not tagged (professor m544). Tag only.
        r = e["rating"]
        action = str(r.get("action") or "").lower()
        pt = str(r.get("pt_action") or "").lower()
        rec["rating"] = {"action": r.get("action"), "grade_changed": r.get("grade_changed"),
                         "pt_action": r.get("pt_action"),
                         "pt_only": action in ("main", "reit") and not r.get("grade_changed")
                         and pt in ("raises", "lowers")}
    # LLM queue timing (audit 2026-11-07 05:07 #5), set by tasks.screen_event
    # and tasks.deep_analyze_event; absent on paths that skip the queue.
    if e.get("_llm_enqueued_at") or e.get("_llm_started_at"):
        rec["llm_enqueued_at"] = e.get("_llm_enqueued_at")
        rec["llm_started_at"] = e.get("_llm_started_at")
        # 0 for the first attempt; a retry's wait includes the failed attempt.
        rec["llm_attempt"] = e.get("_llm_attempt")
        rec["llm_queue_wait_s"] = None
        try:
            if rec["llm_enqueued_at"] and rec["llm_started_at"]:
                rec["llm_queue_wait_s"] = round(
                    (datetime.fromisoformat(rec["llm_started_at"])
                     - datetime.fromisoformat(rec["llm_enqueued_at"])).total_seconds(), 1)
        except (TypeError, ValueError):
            pass
    if isinstance(e.get("text"), str) and e["text"]:
        # The brief shows only the first EVENT_TEXT_CAP characters (SEF data QA).
        rec["text_len"] = len(e["text"])
        try:
            from context_engine import EVENT_TEXT_CAP
            rec["text_truncated"] = len(e["text"]) > EVENT_TEXT_CAP
        except Exception:
            pass
    return rec


def _latency_on() -> bool:
    """config.LATENCY_RECORD_ENABLED (record only); False when unreadable."""
    try:
        import config
        return bool(getattr(config, "LATENCY_RECORD_ENABLED", False))
    except Exception:
        return False


def _call_latency_record(started_at, t_start: float, t_call: float, t_reply: float) -> dict:
    """Record only (config LATENCY_RECORD_ENABLED; off, {}): the keys merged
    into _LAST_CALL_STATS after the model call, and so into provenance.llm_call
    on the verdict row and on an ANALYST_FAILED row that reached the model.
    analyze_started_at: _analyze_inner's start (UTC ISO), so brief_built_at to
    it is the caller's share. pre_call_ms: that start to the request (the
    knowledge load and prompt build). call_ms: the request's wall time; Ollama's
    total_duration is the model's part of it. Monotonic clock, ms, 1 dp. Called
    here, not inside _call_ollama, whose source is part of
    prompt_template_full_sha. Never raises."""
    try:
        if not _latency_on():
            return {}
        return {"analyze_started_at": started_at.isoformat() if started_at else None,
                "pre_call_ms": round((t_call - t_start) * 1000.0, 1),
                "call_ms": round((t_reply - t_call) * 1000.0, 1)}
    except Exception as e:
        return {"latency_error": type(e).__name__}


def _with_post_reply_ms(provenance: dict, t_reply: float | None) -> dict:
    """Record only (config LATENCY_RECORD_ENABLED): sets
    provenance.llm_call.post_reply_ms, the monotonic ms (1 dp) from the model
    reply's return to now. It is the verdict log_signal call's last argument,
    so it counts every record read the row carries (the decision dict's
    included), but not log_signal's own write. Returns provenance, changed in
    place. Never raises."""
    try:
        llm = provenance.get("llm_call") if isinstance(provenance, dict) else None
        if t_reply is not None and isinstance(llm, dict) and _latency_on():
            llm["post_reply_ms"] = round((_time.monotonic() - t_reply) * 1000.0, 1)
    except Exception as e:
        log.debug(f"post_reply_ms unavailable: {e}")
    return provenance


def analyze(
    candidate: dict,
    situation_brief: str = "",
    regime_packet: dict | None = None,
    trigger: dict | None = None,
) -> dict:
    """
    Evaluate a scanner candidate and produce an investment recommendation.

    Args:
        candidate:       Scanner candidate dict (must have 'ticker', 'role', 'tier').
        situation_brief: Assembled context string from context_engine.
        regime_packet:   Market regime output packet.

    Returns:
        Full analyst recommendation dict matching analyst_agent.md spec.

    An exception is re-raised unchanged after an ANALYST_FAILED row is
    written for it (M166); callers handle it as before.
    """
    ctx: dict = {}
    try:
        return _analyze_inner(candidate, situation_brief, regime_packet, trigger, ctx)
    except Exception as e:
        if ctx.get("failure_logged"):
            # A stub path already wrote this analysis's ANALYST_FAILED row
            # and then _stub_recommendation raised: no second row.
            raise
        # After the verdict row was written, the row is kept and this one
        # says the analysis still ended in an exception.
        kind = "exception_after_verdict" if ctx.get("verdict_logged") else "exception"
        _log_failed_analysis(candidate, kind, f"{type(e).__name__}: {e}",
                             prompt=ctx.get("prompt"), trigger=trigger, raw=ctx.get("raw"),
                             error=e, called=ctx.get("called", False))
        raise


def _analyze_inner(candidate: dict, situation_brief: str, regime_packet: dict | None,
                   trigger: dict | None, ctx: dict) -> dict:
    """analyze()'s body. ctx collects the prompt and the raw reply for the
    failure record if this raises."""
    ticker = candidate.get("ticker", "UNKNOWN")
    # Latency ledger (record only, _call_latency_record): clock reads, no I/O.
    lat_t0, lat_started = _time.monotonic(), datetime.now(timezone.utc)
    log.info(f"[{ticker}] Analyzing with {ANALYST_MODEL}...")

    try:
        from feed import emit
        emit("analyst", ticker, f"Starting deep analysis with {ANALYST_MODEL}…", "neutral")
    except Exception:
        pass

    if regime_packet is None:
        try:
            from agents.market_regime import get_cached_regime
            regime_packet = get_cached_regime()
        except Exception:
            regime_packet = {"regime": "Neutral", "score": 50, "reasoning": ""}

    try:
        from knowledge_loader import load_thesis, load_philosophy
        thesis_text     = load_thesis(ticker)
        philosophy_text = load_philosophy()
    except Exception as e:
        log.warning(f"[{ticker}] Knowledge load failed: {e}")
        thesis_text     = ""
        philosophy_text = ""

    prompt = _build_prompt(candidate, situation_brief, thesis_text, regime_packet,
                           _philosophy_sections(philosophy_text, candidate.get("role", "Accelerator")))
    # Default-off add-on fields (config.ANALYST_SCENARIOS_ENABLED /
    # ANALYST_EVENT_PLAN_ENABLED); with both off nothing is appended.
    addon_text, addon_rec = _addon_instructions(trigger)
    if addon_text:
        prompt = prompt + "\n" + addon_text

    ctx["prompt"], ctx["prompt_at"] = prompt, datetime.now(timezone.utc)

    lat_call = _time.monotonic()
    raw_response = _call_ollama(prompt)
    lat_reply = _time.monotonic()
    # Read here, not in _call_ollama, whose source is part of the prompt
    # template sha. Also after a failed call: a model pushed onto the CPU
    # shows first as timeouts.
    _LAST_CALL_STATS["ollama_ps"] = _ollama_ps_state()
    _LAST_CALL_STATS.update(_call_latency_record(lat_started, lat_t0, lat_call, lat_reply))
    ctx["called"], ctx["raw"] = True, raw_response
    if not raw_response:
        reason = _STUB_REASONS.get(_LAST_CALL_FAILURE["kind"], "Ollama returned nothing")
        _log_failed_analysis(candidate, _LAST_CALL_FAILURE["kind"] or "empty_reply", reason,
                             prompt=prompt, trigger=trigger, raw=raw_response)
        ctx["failure_logged"] = True
        return _stub_recommendation(candidate, reason)

    parsed = _extract_json(raw_response)
    if not parsed:
        log.warning(f"[{ticker}] Could not parse model response")
        _log_failed_analysis(candidate, "parse_failed", "JSON parse failed",
                             prompt=prompt, trigger=trigger, raw=raw_response)
        ctx["failure_logged"] = True
        return _stub_recommendation(candidate, "JSON parse failed")
    parse_mode = _reply_parse_mode(raw_response, parsed)   # log-only, before the pop below
    if parsed.pop("_salvaged", False) and str(parsed.get("action", "")).upper() in (
            "OPEN", "ADD", "TRIM", "EXIT"):
        # Fields regex-pulled from broken JSON carry no reasoning, sources or
        # risks; a sell gate that ignores pass_to_risk could still act on
        # them (audit 14:53, A1453-6). Never route one.
        log.warning(f"[{ticker}] Salvaged {parsed.get('action')} from malformed JSON; not routed")
        _log_failed_analysis(candidate, "salvaged_not_routed",
                             "JSON parse failed (fields salvaged, not routed)",
                             prompt=prompt, trigger=trigger, raw=raw_response)
        ctx["failure_logged"] = True
        return _stub_recommendation(candidate, "JSON parse failed (fields salvaged, not routed)")

    action     = str(parsed.get("action", "WATCH")).upper()
    conviction = max(1, min(10, int(parsed.get("conviction", 1) or 1)))
    # Log-only (m429): scores the model left out and a default filled in
    # (conviction 1, a sub-score 3), so they aren't read as its own.
    imputed_fields: list[str] = ["conviction"] if parsed.get("conviction") is None else []
    # Log-only (professor m618): the model's conviction as written when the
    # line above changed it (7.5 -> 7, 0 -> 1, 11 -> 10, "7" -> 7); None when
    # it was already an integer 1-10, or missing (then imputed_fields says so).
    _conv_given = parsed.get("conviction")
    conviction_coerced = (None if _conv_given is None or (
        type(_conv_given) is int and 1 <= _conv_given <= 10) else str(_conv_given)[:20])
    udr        = float(parsed.get("upside_downside_ratio", 0) or 0)
    # Decision record (roadmap 0e #8): the model's own verdict and full
    # output before any gate, plus each gate that changed it. signals kept
    # only the final action and 500 chars of reasoning, so a WATCH couldn't
    # be told apart from an OPEN that a gate downgraded.
    model_output = json.loads(json.dumps(parsed, default=str))
    model_pass = bool(parsed.get("pass_to_risk", False))
    model_action, model_conviction = action, conviction
    gates: list[str] = []
    # A malformed catalyst (not an object) or catalyst.date (not a string):
    # the verdict is WATCH, not routed, and its row is written as usual
    # (MALFORMED_CATALYST_POLICY). An expected_return_pct that is null,
    # non-numeric, NaN/+-inf or a bool on a dated catalyst does the same,
    # but only where the rate gate reads it (Accelerator/Moonshot OPEN/ADD,
    # below; an Accelerator/Moonshot HOLD stays HOLD, flagged
    # catalyst_stale); NaN/+-inf used to pass the rate check and a bool was
    # read as 1.0. return_malformed records the flag in the decision
    # (log-only) whether or not that gate fired. The catalyst is then
    # normalised (a non-object -> {}, a non-string date -> its text for a
    # number, else None) so nothing below raises on it; model_output keeps
    # the raw value.
    malformed_fields = _malformed_catalyst_fields(parsed)
    return_malformed = "expected_return_pct" in malformed_fields
    malformed_sell_alert = None     # the alert's outcome; None when none was due
    malformed_fields = [f for f in malformed_fields if f != "expected_return_pct"]
    _normalise_catalyst(parsed)
    if malformed_fields:
        action = _malformed_catalyst_watch(ticker, parsed, gates, malformed_fields, action)
        # held_review: a held-position review (crew._analyze_held_position)
        # or a held name in the scan (analyze_batch), whose candidate carries
        # no "held" so the held flag recorded for the gates stays as it was.
        if (candidate.get("held") is True or candidate.get("held_review") is True) \
                and model_action in ("TRIM", "EXIT"):
            malformed_sell_alert = _alert_held_sell_as_watch(ticker, model_action, malformed_fields)

    # The model doesn't reliably know what's held (ADD/HOLD on unheld MSFT
    # and AMZN, 10-15 and 10-26). An ADD on nothing is an OPEN and must pass
    # the OPEN-only gates below; a HOLD on nothing is a WATCH. 2026-10-27.
    if candidate.get("held") is False and action in ("ADD", "HOLD"):
        coerced = "OPEN" if action == "ADD" else "WATCH"
        log.info(f"[{ticker}] {action} on a ticker not held -> {coerced}")
        parsed["reasoning"] = parsed.get("reasoning", "") + f" [{action} on an unheld ticker treated as {coerced}]"
        gates.append(f"unheld {action} -> {coerced}")
        action = coerced

    # Sub-scores (1-5 each) — decompose overall conviction into components
    # that can be individually calibrated against real outcomes later (see
    # db.get_subscore_calibration / _build_track_record_text), instead of
    # only ever knowing "conviction-8 calls win X% of the time" without
    # knowing whether it's the catalyst calls or the valuation calls dragging
    # that number down. `... or 3` here would silently turn a genuine 0 (bad
    # output, should floor to 1) into the neutral default 3 instead — missing
    # key and "explicitly 0" need different handling, not the same fallback.
    # With config.SUBSCORE_TEXT_IMPUTE_ENABLED (default off), a sub-score the
    # model wrote as text ("4/5", "high") is imputed like a missing one, with
    # its raw text kept in unparsed_scores, instead of raising and failing the
    # whole verdict (audit 2026-11-07 09:07 #9). Off, int() raises as before.
    # Sub-scores gate nothing, but they are copied into trade_outcomes and
    # shown by sub-score in the prompt's track record, so an imputed 3 is
    # listed in imputed_fields (also on trade_outcomes) to tell it apart.
    unparsed_scores: dict[str, str] = {}

    def _sub_score(field: str) -> int:
        value = parsed.get(field)
        if value is None:
            value = 3
            imputed_fields.append(field)
        try:
            return max(1, min(5, int(value)))
        except (TypeError, ValueError, OverflowError):
            import config
            if not getattr(config, "SUBSCORE_TEXT_IMPUTE_ENABLED", False):
                raise
        try:
            return max(1, min(5, int(float(value))))
        except (TypeError, ValueError, OverflowError):
            unparsed_scores[field] = str(value)[:40]
            imputed_fields.append(field)
            return 3

    def _optional_float(field: str) -> float | None:
        value = parsed.get(field)
        if value is None:
            return None
        # A bool is not a number here (float(True) is 1.0): stored as null,
        # as the malformed-catalyst check treats it.
        if isinstance(value, bool):
            log.debug(f"[{ticker}] Boolean {field}: {value!r}")
            return None
        try:
            out = float(value)
        except (TypeError, ValueError, OverflowError):
            log.debug(f"[{ticker}] Non-numeric {field}: {value!r}")
            return None
        # json.loads reads NaN/Infinity: such a value passes no comparison
        # honestly and Postgres jsonb rejects it, so it is read as missing.
        if not math.isfinite(out):
            log.debug(f"[{ticker}] Non-finite {field}: {value!r}")
            return None
        return out

    thesis_strength        = _sub_score("thesis_strength")
    catalyst_quality       = _sub_score("catalyst_quality")
    valuation_risk_reward  = _sub_score("valuation_risk_reward")
    data_completeness      = _sub_score("data_completeness")

    # Chase risk — deterministic, not LLM-estimated (see agents/chase_risk.py
    # docstring for why). Informational only for now: doesn't affect action,
    # conviction, or sizing, just surfaces "good thesis, bad entry price" as
    # its own visible number in trade_outcomes and Telegram alerts.
    try:
        from agents.chase_risk import compute_chase_risk, KIJUN_PERIOD
        chase = compute_chase_risk(ticker)
    except Exception as e:
        log.debug(f"[{ticker}] chase_risk computation failed: {e}")
        chase = None
        KIJUN_PERIOD = 26
    chase_risk_score = chase["score"] if chase else None
    if chase:
        parsed["reasoning"] = (
            parsed.get("reasoning", "") +
            f" [Chase risk {chase['score']}/5 — price is {chase['pct_from_kijun']:+.1f}% "
            f"from its {KIJUN_PERIOD}-day equilibrium (Kijun-sen).]"
        )

    # Price action / volume — deterministic (agents/price_action.py),
    # already wired into the scanner's composite_score (swing structure +
    # 200DMA slope + OBV volume confirmation). Surfaced here too so the
    # analyst's own reasoning can reference the same real signal instead of
    # restating "50DMA above 200DMA" as if that were the whole picture.
    try:
        from agents.price_action import compute_price_action
        price_action = compute_price_action(ticker)
    except Exception as e:
        log.debug(f"[{ticker}] price_action computation failed: {e}")
        price_action = None
    price_action_score = price_action["score"] if price_action else None
    if price_action:
        parsed["reasoning"] = (
            parsed.get("reasoning", "") +
            f" [Price action {price_action['score']}/5 — {price_action['summary']}]"
        )

    # Bucket is watchlist-authoritative, not an LLM call — strategy ("strategy
    # is data, not code") lives in knowledge/watchlist.md, not in whatever a
    # given inference happens to output. A DDOG recommendation was sized as
    # Compounder (wider caps, wider ATR stop) purely because the model said so
    # in its JSON, despite being told the watchlist role was Accelerator —
    # silently accepting that let a weak/misconfigured model quietly loosen
    # risk limits. The LLM's suggestion is kept for audit but never used for
    # sizing; update the watchlist by hand if a reclassification is deliberate.
    #
    # Swing-trading cutover, Phase 4/5 (2026-10-11): when SETUP_GATES_ENABLED,
    # agents.setup_gates.classify_setup(ticker)'s LIVE classification (Breakout/
    # Catalyst/Continuation, or None if nothing currently matches) becomes the
    # sizing/stop authority for this ticker INSTEAD OF the static watchlist
    # role, per the design: the three setup categories are dynamic per-moment
    # classifications, not a static per-ticker label the way the old buckets
    # were. knowledge/watchlist.md's "role" column is untouched and used as
    # the fallback when nothing currently qualifies (e.g. a legacy position
    # the gates haven't classified, or a genuinely quiet period — the gates
    # ran at ~0% qualification across the watchlist for multiple consecutive
    # days in choppy shadow-mode conditions, which is expected). When the
    # flag is False, none of this runs and behavior is unchanged.
    watchlist_role = candidate.get("role", "Accelerator")
    llm_bucket     = parsed.get("thesis_bucket", watchlist_role)
    live_setup_best = None
    live_setup_gates = {}
    if SETUP_GATES_ENABLED:
        try:
            from agents.setup_gates import classify_setup
            live_setup_best, live_setup_gates = classify_setup(ticker)
        except Exception as e:
            log.warning(f"[{ticker}] classify_setup failed ({e}) — falling back to watchlist role")
        bucket = live_setup_best["category"] if live_setup_best else watchlist_role
        bucket_mismatch = llm_bucket != bucket
        if bucket_mismatch:
            log.info(
                f"[{ticker}] Analyst suggested bucket '{llm_bucket}'; live setup "
                f"classification is '{bucket}' — using the live classification for sizing."
            )
    else:
        bucket_mismatch = llm_bucket != watchlist_role
        if bucket_mismatch:
            log.warning(
                f"[{ticker}] Analyst suggested bucket '{llm_bucket}' but watchlist role "
                f"is '{watchlist_role}' — using the watchlist role for sizing. Update "
                f"knowledge/watchlist.md if this reclassification should stick."
            )
        bucket = watchlist_role

    # Enforce minimum UDR for actionable recommendations
    if udr < 2.0 and action in ("OPEN", "ADD"):
        log.info(f"[{ticker}] UDR {udr:.1f} < 2.0 — downgrading to WATCH")
        gates.append(f"udr {udr:.1f} < 2.0: {action} -> WATCH")
        action = "WATCH"
        parsed["pass_to_risk"] = False
        parsed["reasoning"] = (parsed.get("reasoning", "") +
                               f" [Downgraded: UDR {udr:.1f} < 2.0 minimum]")

    # Multi-source corroboration gate (2026-08-30, user request): a thesis
    # resting on a single piece of evidence -- one article's opinion, one
    # filing, one options-flow blip -- isn't validated, it's a guess with
    # conviction attached. The prompt asks the model to list every distinct
    # piece of evidence it actually relied on in "sources"; this is the
    # deterministic enforcement, same pattern as the UDR gate above -- a
    # prompt instruction alone isn't reliable enough on its own (the
    # fundamentals-missing conviction cap exists for the identical reason).
    # Distinctness is checked on (type, detail) pairs, not raw list length,
    # so the model can't clear the bar by listing the same fact twice under
    # different wording.
    sources = parsed.get("sources") or []
    source_count = count_distinct_sources(sources)
    if source_count < _MIN_DISTINCT_SOURCES and action in ("OPEN", "ADD"):
        log.info(f"[{ticker}] Only {source_count} distinct source(s) cited — downgrading to WATCH")
        gates.append(f"sources {source_count} < {_MIN_DISTINCT_SOURCES}: {action} -> WATCH")
        action = "WATCH"
        parsed["pass_to_risk"] = False
        parsed["reasoning"] = (parsed.get("reasoning", "") +
                               f" [Downgraded: {source_count} distinct source(s) cited, need >={_MIN_DISTINCT_SOURCES}]")

    # Minimum expected-return RATE gate (2026-08-30, user request) --
    # scoped to Accelerator/Moonshot only, see config.py's
    # MIN_EXPECTED_RETURN_PCT_PER_WEEK docstring for the full rationale
    # and worked examples. A catalyst with no defined timeframe at all
    # ("ongoing") can't have a rate computed -- fails CLOSED (downgrades)
    # rather than passing by default, consistent with catalyst_quality's
    # own rubric already treating vague/ongoing timing as weak (1/5).
    weeks_to_catalyst = None
    per_week = None
    # None (not computed) on a verdict the malformed-catalyst rule lowered.
    catalyst_stale = None if malformed_fields else False
    if bucket in ("Accelerator", "Moonshot") and action in ("OPEN", "ADD") and return_malformed:
        malformed_fields = ["expected_return_pct"]
        action = _malformed_catalyst_watch(ticker, parsed, gates, malformed_fields, action)
        catalyst_stale = None
    elif bucket in ("Accelerator", "Moonshot") and action in ("OPEN", "ADD"):
        catalyst_date = (parsed.get("catalyst") or {}).get("date")
        weeks_to_catalyst = compute_weeks_to_catalyst(catalyst_date)
        per_week = expected_return_per_week(_optional_float("expected_return_pct"), weeks_to_catalyst)
        if per_week is None or per_week < MIN_EXPECTED_RETURN_PCT_PER_WEEK:
            reason = ("no computable catalyst timeframe" if weeks_to_catalyst is None
                      else "no expected_return_pct" if per_week is None
                      else f"{per_week:.2f}%/week < {MIN_EXPECTED_RETURN_PCT_PER_WEEK}%/week minimum")
            log.info(f"[{ticker}] Expected-return rate check failed ({reason}) — downgrading to WATCH")
            gates.append(f"return rate ({reason}): {action} -> WATCH")
            action = "WATCH"
            parsed["pass_to_risk"] = False
            parsed["reasoning"] = parsed.get("reasoning", "") + f" [Downgraded: {reason}]"
    elif bucket in ("Accelerator", "Moonshot") and action == "HOLD":
        # 2026-09-15, user request: found reviewing 4 real held positions
        # that this whole discipline silently stopped applying the day
        # after entry -- a HOLD review never recomputed it, so a position
        # could coast indefinitely on a catalyst that had gone stale
        # ("ongoing" milestones, no date) without the same 1%/week bar a
        # fresh entry has to clear ever being re-checked. Deliberately
        # informational only here, NOT a downgrade -- WATCH/EXIT has no
        # meaning for an already-held position the way it does for a
        # fresh candidate, and auto-converting a HOLD into a TRIM that
        # could auto-execute is a live-order behavior change, not a
        # visibility fix. catalyst_stale is surfaced in the result for
        # thesis-drift tracking (db.compute_thesis_drift) and reporting
        # to actually force human attention instead. A malformed expected
        # return (return_malformed) counts as none:
        # the HOLD stays HOLD, flagged stale, with no malformed gate.
        catalyst_date = (parsed.get("catalyst") or {}).get("date")
        weeks_to_catalyst = compute_weeks_to_catalyst(catalyst_date)
        per_week = expected_return_per_week(
            None if return_malformed else _optional_float("expected_return_pct"), weeks_to_catalyst)
        if per_week is None or per_week < MIN_EXPECTED_RETURN_PCT_PER_WEEK:
            catalyst_stale = True
            reason = ("no computable catalyst timeframe" if weeks_to_catalyst is None
                      else "no expected_return_pct" if per_week is None
                      else f"{per_week:.2f}%/week < {MIN_EXPECTED_RETURN_PCT_PER_WEEK}%/week minimum")
            log.info(f"[{ticker}] HOLD carries a stale catalyst ({reason}) — flagged, not auto-downgraded")
            parsed["reasoning"] = parsed.get("reasoning", "") + f" [STALE CATALYST ON HOLD: {reason}]"

    # Trend Template gate (2026-09-11, user request) -- Mark Minervini's
    # 8-point Stage-2-uptrend criteria, see agents/price_action.py's
    # compute_trend_template() docstring for the full rule set and the
    # documented RS-percentile proxy. Scoped to Accelerator only:
    # Minervini's methodology targets established momentum leaders, which
    # is Accelerator's role here, not Moonshot's (pre-uptrend speculative
    # plays would almost never pass this by design) or Compounder's
    # (long-term thesis, not a momentum-timing entry). Same "prompt
    # instruction alone isn't reliable enough" reasoning as the other
    # deterministic gates above -- the LLM's own price/trend commentary
    # isn't a substitute for computing the actual 8 criteria.
    # Swing-trading cutover, Phase 4/5 (2026-10-11): this gate is scoped to
    # `bucket == "Accelerator"` below, which already means it's naturally
    # SKIPPED whenever SETUP_GATES_ENABLED gave this ticker a live Breakout/
    # Catalyst/Continuation match -- `bucket` is literally that category
    # name in that case (set above), not "Accelerator". No extra condition
    # needed: agents.setup_gates already ran compute_trend_template
    # internally (via agents.trade_ladder's nightly trend_stage field) for
    # any Breakout/Continuation match, so recomputing it here would be
    # redundant. The fallback case (live_setup_best is None -> bucket falls
    # back to the watchlist role) means the gates DIDN'T classify this
    # ticker, so this inline check is still the only place Trend Template
    # runs for it.
    trend_template = None
    # Log-only record of the check (M270): the result, or why there is none.
    # The gate below still reads trend_template, so None still passes.
    trend_template_record = {"status": "not_run"}
    trend_bypass_record = None   # agents/trend_bypass.py, when the check fails
    if bucket == "Accelerator" and action in ("OPEN", "ADD"):
        tt_status: dict = {}
        try:
            from agents.price_action import compute_trend_template
            trend_template = compute_trend_template(ticker, status=tt_status)
        except Exception as e:
            log.warning(f"[{ticker}] Trend Template check failed: {e}")
            tt_status["status"] = "read_error"
        trend_template_record = (trend_template if trend_template is not None
                                 else {"status": tt_status.get("status") or "insufficient_history"})
        if trend_template is not None and not trend_template["pass"]:
            # The business test may let the buy past this check
            # (TREND_BYPASS_MODE "enforce"); None when it is off.
            from agents import trend_bypass
            trend_bypass_record = trend_bypass.evaluate(ticker, conviction, "trend_template")
            trend_bypass.log_row(ticker, action, conviction, trend_bypass_record)
        if (trend_bypass_record or {}).get("applied"):
            log.info(f"[{ticker}] Trend Template failed ({trend_template['reasoning']}); "
                     f"{trend_bypass.summary(trend_bypass_record)}")
        elif trend_template is not None and not trend_template["pass"]:
            log.info(f"[{ticker}] Trend Template failed ({trend_template['reasoning']}) — downgrading to WATCH")
            gates.append(f"trend template: {action} -> WATCH")
            action = "WATCH"
            parsed["pass_to_risk"] = False
            parsed["reasoning"] = parsed.get("reasoning", "") + f" [Downgraded: Trend Template — {trend_template['reasoning']}]"
        # trend_template is None (insufficient history) passes through
        # un-gated rather than failing closed -- unlike the expected-
        # return-rate gate, a genuinely new listing without 252 days of
        # history isn't a red flag the way "no catalyst timeframe" is; it's
        # just data the gate can't evaluate yet, and Accelerator names are
        # by definition established enough that this should be rare.

    # The verdict as it reaches the two conviction-7 bars below, for the c6
    # bar shadow (agents/c6_shadow.py). Read only.
    pre_c7 = (action, bool(parsed.get("pass_to_risk")), len(gates))   # action, pass, gate count

    # Moonshots need conviction >= 7 for OPEN
    if bucket == "Moonshot" and action == "OPEN" and conviction < 7:
        log.info(f"[{ticker}] Moonshot conviction {conviction} < 7 — downgrading to WATCH")
        gates.append(f"moonshot conviction {conviction} < 7: OPEN -> WATCH")
        action = "WATCH"
        parsed["pass_to_risk"] = False

    # Regime-based selectivity for new positions — enforced here instead of
    # asked of the model. The prompt used to say "raise threshold to
    # conviction 7+" for cautious regimes, which measurably caused the model
    # to anchor on exactly 7 as the passing score rather than reasoning
    # independently (2026-07-25 finding: 69% of every actionable decision
    # ever made was conviction=7, with none ever below 5 or above 8). The
    # model now scores conviction on evidence alone; this applies the actual
    # selectivity policy deterministically instead of via prompt anchoring.
    regime_str = regime_packet.get("regime", "Neutral")
    regime_rule_fired = (action == "OPEN" and regime_str in _ENTRY_RULE_REGIMES and conviction < 7)
    if regime_rule_fired:   # one condition for the gate and its record (63n)
        log.info(f"[{ticker}] {regime_str} regime — conviction {conviction} < 7 for new position — downgrading to WATCH")
        gates.append(f"{regime_str} regime conviction {conviction} < 7: OPEN -> WATCH")
        action = "WATCH"
        parsed["pass_to_risk"] = False
    c7_fired = gates[pre_c7[2]:]

    # Deterministic guardrail for ungrounded valuation: the prompt instructs
    # the model to cap its own conviction at 6 when fundamentals aren't
    # cached, but a prompt instruction isn't reliable enough on its own —
    # enforce it here too so an OPEN/ADD can't ride on an invented multiple.
    # A failed read caps the same way as absent data, but is labelled apart
    # from it in the gates and provenance (fundamentals_read).
    fund_read = "ok"
    try:
        import db
        fund = db.get_fundamentals(ticker)
        fundamentals_missing = not fund or fund.get("market_cap") is None
        if fundamentals_missing:
            fund_read = "missing"
    except Exception as e:
        fundamentals_missing = True
        fund_read = f"read error: {type(e).__name__}"
        log.warning(f"[{ticker}] Fundamentals read failed, treated as missing: {e}")
    fund_label = "no fundamentals" if fund_read == "missing" else f"fundamentals {fund_read}"
    conviction_raw = conviction
    is_etf = False
    if fundamentals_missing and action in ("OPEN", "ADD") and conviction > 6:
        try:
            from knowledge_loader import get_etf_tickers
            is_etf = ticker in get_etf_tickers()
        except Exception:
            pass
    if fundamentals_missing and action in ("OPEN", "ADD") and conviction > 6:
        from config import ETF_FUNDAMENTALS_CAP_EXEMPT
        if is_etf and ETF_FUNDAMENTALS_CAP_EXEMPT:
            gates.append(f"{fund_label}: ETF, cap not applied (conviction {conviction})")
        else:
            log.info(f"[{ticker}] {fund_label} — capping conviction {conviction} -> 6")
            gates.append(f"{fund_label}: conviction {conviction} -> 6"
                         + (" (ETF; exemption off)" if is_etf else ""))
            conviction = 6
            from config import TREND_BYPASS_MIN_CONVICTION
            if (trend_bypass_record or {}).get("applied") and conviction < TREND_BYPASS_MIN_CONVICTION:
                # The bypass was judged on the conviction before this cap.
                trend_bypass_record = {**trend_bypass_record, "applied": False, "allowed": False,
                                       "failed": ["conviction"], "revoked": "conviction capped"}
                gates.append(f"trend template: {action} -> WATCH (bypass revoked, conviction capped)")
                action = "WATCH"
                parsed["pass_to_risk"] = False

    # Validate pass_to_risk
    actionable = action in ("OPEN", "ADD", "TRIM", "EXIT")
    if parsed.get("pass_to_risk") and not (actionable and conviction >= 5):
        gates.append(f"pass_to_risk dropped ({action} c{conviction})")
        parsed["pass_to_risk"] = False

    # Low-conviction sells (2026-10-27). The conviction >= 5 rule above meant
    # a TRIM/EXIT with a weakening or broken thesis (conviction 1-4) could
    # never pass: from Aug 13 to Oct 27 all 6 TRIMs were dropped (QBTS at
    # c3-c4 five times, then it hit its stop). Sells now pass on a confirmed
    # low reading, conservatively: the previous analyst verdict on the ticker
    # must also be <= 4, EXIT needs <= 2, and an EXIT at 3-4 becomes a TRIM.
    # UDR doesn't apply to sells.
    sell_confirm = None
    if action in ("TRIM", "EXIT") and conviction <= LOW_CONVICTION_SELL_MAX:
        sell_from = action
        sell_confirm = {}
        action, sell_passes, sell_note = _low_conviction_sell(ticker, action, conviction,
                                                              trigger, sell_confirm)
        gates.append(f"low-conviction sell {sell_from} c{conviction} -> {action}, "
                     f"pass={sell_passes}" + (f" ({sell_note})" if sell_note else ""))
        parsed["pass_to_risk"] = sell_passes
        if sell_note:
            parsed["reasoning"] = parsed.get("reasoning", "") + f" [{sell_note}]"

    provenance = _provenance(prompt)
    try:
        provenance["knowledge_coverage"] = _knowledge_coverage(ticker, thesis_text, philosophy_text,
                                                               prompt)
    except Exception as e:
        log.debug(f"[{ticker}] knowledge coverage record failed: {e}")
    provenance.update(_decision_inputs_record(ticker, regime_packet))
    provenance["fundamentals_read"] = fund_read
    try:
        from agents.c6_shadow import analyst_record as _c6_record
        c6 = _c6_record(model_action, model_conviction, pre_c7[0], pre_c7[1], c7_fired, action,
                        conviction, bool(parsed.get("pass_to_risk")))
        if c6 is not None:
            from agents.plans import brief_price
            c6["ref_price"] = brief_price(situation_brief)   # the verdict's quote, raw
            provenance["c6_bar"] = c6
    except Exception as e:
        log.warning(f"[{ticker}] c6 bar shadow record failed: {e}")
    try:
        provenance["brief_exposure"] = _brief_exposure(ticker, prompt)
        # The track record's window and whether the block was shown (C35).
        provenance["track_record"] = {"since": _track_record_since(),
                                      "shown": "=== YOUR TRACK RECORD ===" in (prompt or ""),
                                      "text_sha": _track_record_text_sha(prompt),
                                      "by_position": _track_record_by_position()}
        # The held flag the gates used (crew sets it from broker positions
        # before the call); the other held fields are read after it (M138).
        provenance["brief_exposure"].update(_held_at_gate(candidate))
        provenance["brief_exposure"]["downside_vs_stop_shown_frac"] = _downside_vs_stop_shown(
            parsed, provenance["brief_exposure"].get("stop_shown"))
    except Exception as e:
        # Kept as an error, not dropped: a missing key read as "not
        # applicable" (m239).
        log.warning(f"[{ticker}] brief exposure record failed: {e}")
        if isinstance(provenance.get("brief_exposure"), dict):   # the held fields failed
            provenance["brief_exposure"]["error"] = type(e).__name__
        else:
            provenance["brief_exposure"] = {"error": type(e).__name__}
    be = provenance.get("brief_exposure") if isinstance(provenance.get("brief_exposure"), dict) else {}
    basis = [k for k, on in (("held", (candidate or {}).get("held")),
                             ("context_shown", be.get("position_context_shown")),
                             ("stop_row", be.get("has_stop_row"))) if on]
    if basis:
        # Held reviews too: the buy-side shadow (crew._route_to_approval)
        # only sees sized OPEN/ADD verdicts (audit 11-06 13:30 #6). Keyed on
        # the stop row and the brief as well, since some held verdicts carry
        # no candidate.held (SEF 141b). Never raises.
        try:
            from agents.crew import _tighten_sizing_shadow
            provenance["tighten_sizing_shadow"] = _tighten_sizing_shadow(ticker)
        except Exception as e:
            provenance["tighten_sizing_shadow"] = {"n": None, "error": type(e).__name__}
        provenance["tighten_sizing_shadow"]["basis"] = basis   # which test made it held (m599)
        # Record only: entry UDR vs the UDR now (audit 2026-11-25 08:56 #8).
        provenance["held_udr"] = _held_udr_record(ticker, parsed, situation_brief)
        provenance["held_udr"]["basis"] = basis
    try:
        provenance["gate_flags"] = _gate_flags(ticker, action, conviction, source_count,
                                               bool(parsed.get("pass_to_risk")),
                                               model_action, model_conviction)
    except Exception as e:
        log.warning(f"[{ticker}] gate flags record failed: {e}")
        provenance["gate_flags"] = {"error": type(e).__name__}
    provenance["trigger"] = trigger
    provenance["analyst_addons"] = {**addon_rec, **_addon_parse_record(parsed, addon_rec)}
    # Which prompt variant was sent (audit 2026-11-08 21:30 #7): "base", or
    # base plus the add-on blocks; group by this with addon_template_sha.
    provenance["prompt_variant"] = "+".join(
        ["base"] + [k for k, on in (("scenarios", addon_rec.get("scenarios_requested")),
                                    ("event_plan", addon_rec.get("event_plan_requested"))) if on])
    if model_action in ("OPEN", "ADD"):
        provenance["regime_entry"] = _regime_entry_record(ticker, regime_str, model_action,
                                                          regime_rule_fired)
        provenance["last_exit"] = _last_exit_record(ticker)
    if (trigger or {}).get("path") == "daily_scan":
        # Why the scanner picked it; the prompt shows only the composite
        # (audit 11-07 01:08 #3). Record-only.
        provenance["scan_reasons"] = {k: candidate.get(k) for k in _SCAN_REASON_KEYS}
    if sell_confirm is not None:
        provenance["sell_confirm"] = sell_confirm   # audit 11-06 23:24 #4, record-only
    if model_action in ("OPEN", "ADD") or action in ("OPEN", "ADD"):
        provenance["buy_confirm"] = _buy_confirm_record(ticker, trigger)   # record-only
    est = _estimate_tokens(prompt)
    llm = {**_LAST_CALL_STATS, "prompt_tokens_est": est,
           # The options actually sent, and the seed (None: none is sent) (M7).
           "options": _LAST_CALL_SENT.get("options"), "seed": _LAST_CALL_SENT.get("seed")}
    # Ollama may cut the prompt's head below num_ctx to keep room for the
    # reply, so compare what it read with our crude estimate: a flag, not
    # proof (professor C26 residual).
    if llm.get("prompt_eval_count") and est:
        llm["truncation_suspect"] = llm["prompt_eval_count"] / est < 0.8
        if llm["truncation_suspect"]:
            log.warning(f"[{ticker}] Ollama read {llm['prompt_eval_count']} prompt tokens vs "
                        f"~{est} estimated; the prompt's start may have been cut")
    llm["reply_cut"] = llm.get("done_reason") == "length"
    provenance["llm_call"] = llm
    # Shadow trade plan (roadmap 1): log-only, nothing reads it back.
    plan_seen: dict = {}   # the plan judged against, for adverse_vs_plan below
    try:
        from agents.plans import observe as _plan_observe
        provenance["plan"] = _plan_observe(ticker, parsed, action, conviction, situation_brief,
                                           seen=plan_seen)
    except Exception as e:
        log.warning(f"[{ticker}] plan shadow unavailable: {e}")
    # The plan's horizon comes from the model's thesis_bucket; sizing uses
    # this one (audit 11-06 07:38 #13). Log-only, so the two can be compared.
    if isinstance(provenance.get("plan"), dict):
        provenance["plan"]["sizing_bucket"] = bucket
    pending_entry = _pending_entry_shadow(ticker, action, conviction, model_action, parsed,
                                          situation_brief)
    # Record only: the reply's valuation numbers against the prompt's own
    # FUNDAMENTALS block and its own peer range (agents/valuation_check.py).
    # Computed after the reply; nothing in the prompt, gates or routing reads it.
    try:
        from agents.valuation_check import valuation_check
        valuation_fields = valuation_check(parsed, prompt, ticker)
    except Exception as e:
        valuation_fields = {"valuation_check_error": type(e).__name__}
    # Record only: does a catalyst that names earnings have a date any
    # earnings source knows, and is it a sector earnings-cluster week
    # (earnings_claim.py)? Merged into catalyst_check; read by nothing.
    try:
        from earnings_claim import earnings_claim_check
        earnings_claim_fields = earnings_claim_check(ticker, parsed)
    except Exception as e:
        earnings_claim_fields = {"earnings_claim": {"error": type(e).__name__}}
    # Record only (agents/adverse_vs_plan.py; audit 2026-11-26 16:53 #1): a
    # held event verdict beside the judged plan's primary_risk, with its
    # catalyst and an engineering flag for a "resolution" catalyst. After the
    # reply, no read; on provenance.plan; nothing reads it back.
    try:
        from agents.adverse_vs_plan import adverse_vs_plan_record
        if isinstance(provenance.get("plan"), dict):
            avp = adverse_vs_plan_record(trigger, parsed, provenance["plan"], plan_seen.get("plan"),
                                         earnings_claim_fields.get("catalyst_kind"))
            if avp is not None:
                provenance["plan"]["adverse_vs_plan"] = avp
    except Exception as e:
        if isinstance(provenance.get("plan"), dict):
            provenance["plan"]["adverse_vs_plan"] = {"error": type(e).__name__}
    try:   # Record only (agents/target_anchor.py): bull target vs the brief's targets.
        from agents.target_anchor import target_anchor_record
        target_anchor = target_anchor_record(parsed, prompt, ticker)
    except Exception as e:
        target_anchor = {"error": type(e).__name__}
    try:   # Record only (agents/downside_anchor.py): the downside vs the brief's levels.
        from agents.downside_anchor import downside_anchor_record
        downside_anchor = downside_anchor_record(model_output, parsed, prompt)
    except Exception as e:
        downside_anchor = {"error": type(e).__name__}
    # Record only (crew._gate_route_record; roadmap 04ee): would the live
    # buy-side gates block an OPEN/ADD of this name now, whatever the action?
    # After the reply, so nothing is read in front of the 72B call; on the
    # verdict row only (decision.gate_route); nothing reads it back.
    try:
        from agents.crew import _gate_route_record
        gate_route = _gate_route_record(ticker, action, bool(basis), basis)
    except Exception as e:
        gate_route = {"error": type(e).__name__}
    # Record only (agents/stale_catalyst.py; roadmap 04eh): a held name's
    # run of consecutive stale-catalyst verdicts. After the reply; one
    # bounded read, only when this verdict is flagged; nothing reads it back.
    try:
        from agents.stale_catalyst import stale_catalyst_streak_record
        stale_catalyst_streak = stale_catalyst_streak_record(ticker, action, catalyst_stale,
                                                             bool(basis))
    except Exception as e:
        stale_catalyst_streak = {"error": type(e).__name__}
    try:
        import db
        signal_id = db.log_signal(
            symbol=ticker,
            signal=action,
            confidence=conviction / 10.0,
            reasoning=parsed.get("reasoning", "")[:500],
            model=ANALYST_MODEL,
            decision={
                "model_action": model_action, "model_conviction": model_conviction,
                "model_pass_to_risk": model_pass,
                "final_action": action, "final_conviction": conviction,
                "final_pass_to_risk": bool(parsed.get("pass_to_risk", False)),
                "gates": gates, "model_output": model_output,
                "catalyst_check": {**_catalyst_check(ticker, parsed), **earnings_claim_fields},
                "source_mix": _source_mix_record(parsed.get("sources")),   # record only
                "prior_verdicts_72h": (_prior_verdicts(ticker) if _prior_verdicts_due(action, trigger)
                                       else None),
                "rule_shadows": _rule_shadows(ticker, action, situation_brief),
                "trim_shadow": _trim_shadow(ticker, action, parsed, situation_brief),
                "hold_fails_entry_rule": _hold_fails_entry_rule(action, udr, parsed, candidate,
                                                                conviction=conviction,
                                                                source_count=source_count),
                "pending_entry": pending_entry,
                "udr_check": _udr_check(parsed, situation_brief),
                **valuation_fields,
                "target_anchor": target_anchor,
                "downside_anchor": downside_anchor,
                "udr_structural": _udr_structural(ticker, parsed, udr, situation_brief),
                "event_burst": _event_burst(ticker, trigger, gates),
                "downgraded_reason": "malformed_catalyst" if malformed_fields else None,
                "malformed_fields": malformed_fields or None,
                "return_malformed": return_malformed,
                "malformed_sell_alert": malformed_sell_alert,
                # A held-position review or a held scan name (log-only); a
                # scan with no broker positions reads False.
                "held_review": candidate.get("held_review") is True,
                # When a held review ran, so a boot catch-up after the close
                # or at a weekend can be told from the 10:15 run (audit
                # 2026-11-07 05:07 #2). Log-only.
                "review_session": _review_session() if candidate.get("held_review") is True else None,
                "imputed_fields": imputed_fields,
                "unparsed_scores": unparsed_scores,
                "conviction_coerced": conviction_coerced,
                # How the reply was parsed (_reply_parse_mode); the replay
                # harness treats "salvaged" as not replayable.
                "parse_mode": parse_mode,
                # The Trend Template check (M273): its result, or why there
                # is none; the replay harness reads it.
                "trend_template": trend_template_record,
                # The business test on a failed check (agents/trend_bypass.py);
                # None when the check passed, did not run or the test is off.
                "trend_bypass": trend_bypass_record,
                # Record only: would the live buy gates block an OPEN/ADD now
                # (crew._gate_route_record).
                "gate_route": gate_route,
                # Record only: this verdict's catalyst_stale and, when set,
                # the position's run of stale verdicts (agents/stale_catalyst.py).
                "stale_catalyst_streak": stale_catalyst_streak,
            },
            prompt=redact_account_figures(prompt),
            # Last, so post_reply_ms counts the decision dict's reads above.
            provenance=_with_post_reply_ms(provenance, lat_reply),
        )
        ctx["verdict_logged"] = True
        # The verdict's row id, carried in the result (and so in
        # pending_approvals.analyst_json and .signal_id) after the row is
        # written: the stored row doesn't contain it (M174). None if the
        # full row wasn't written.
        provenance["signal_id"] = (signal_id if isinstance(signal_id, int)
                                   and not isinstance(signal_id, bool) else None)
    except Exception as e:
        log.warning(f"[{ticker}] Signal log failed: {e}")
        signal_id = None
    _store_pending_entry(ticker, pending_entry, signal_id, action=action)   # log-only shadow
    _news_timeline_enqueue(ticker, signal_id, trigger, prompt, ctx.get("prompt_at"))   # record only

    result = {
        "ticker":    ticker,
        "action":    action,
        "conviction": conviction,
        # Pre-guardrail conviction as the model stated it — kept for audit and
        # calibration so a fundamentals-cache outage capping 7s to 6 doesn't
        # poison the conviction→outcome track record with manufactured 6s.
        "conviction_raw": conviction_raw,
        "imputed_fields": imputed_fields,
        "unparsed_scores": unparsed_scores,
        "conviction_coerced": conviction_coerced,
        "thesis_strength": thesis_strength,
        "catalyst_quality": catalyst_quality,
        "valuation_risk_reward": valuation_risk_reward,
        "data_completeness": data_completeness,
        "chase_risk": chase_risk_score,
        "chase_risk_pct_from_kijun": chase["pct_from_kijun"] if chase else None,
        "price_action": price_action_score,
        "price_action_structure": price_action["structure"] if price_action else None,
        "thesis_bucket": bucket,
        "llm_suggested_bucket": llm_bucket if bucket_mismatch else None,
        "thesis_summary": parsed.get("thesis_summary", ""),
        "expectation_gap": parsed.get("expectation_gap", {}),
        "catalyst":  parsed.get("catalyst", {}),
        "valuation": parsed.get("valuation", {}),
        "expected_return_pct": _optional_float("expected_return_pct"),
        "expected_downside_pct": _optional_float("expected_downside_pct"),
        "weeks_to_catalyst": weeks_to_catalyst,
        "expected_return_per_week": per_week,
        "catalyst_stale": catalyst_stale,
        "trend_template": trend_template_record,
        "upside_downside_ratio": udr,
        "key_risks": parsed.get("key_risks", []),
        "sources": sources,
        "source_count": source_count,
        "options_opportunity": bool(parsed.get("options_opportunity", False)),
        "options_notes": parsed.get("options_notes"),
        "pass_to_risk": bool(parsed.get("pass_to_risk", False)),
        "reasoning": parsed.get("reasoning", ""),
        "model_used": ANALYST_MODEL,
        "provenance": provenance,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    log.info(
        f"[{ticker}] → {action} | conviction={conviction}/10 | "
        f"UDR={udr:.1f} | pass_to_risk={result['pass_to_risk']}"
    )

    try:
        from feed import emit
        reasoning_snip = result.get("reasoning", "")[:140]
        if action in ("OPEN", "ADD"):
            sentiment = "bullish"
        elif action in ("TRIM", "EXIT"):
            sentiment = "bearish"
        else:
            sentiment = "neutral"
        pass_flag = " — sending to Risk Manager" if result["pass_to_risk"] else ""
        emit("analyst", ticker,
             f"{action} | conviction {conviction}/10 | UDR {udr:.1f}x{pass_flag} — {reasoning_snip}",
             sentiment)
    except Exception:
        pass

    _commit_log_enqueue(candidate, trigger, prompt, result)   # record only
    return result


def analyze_batch(
    candidates: list[dict],
    regime_packet: dict | None = None,
    max_candidates: int = 10,
    positions: dict[str, dict] | None = None,
    trading_client=None,
    held_as_of: str | None = None,
    path: str = "daily_scan",
) -> list[dict]:
    """
    Analyze a batch of scanner candidates. path is stored as
    provenance.trigger.path ("daily_scan" or "universe_sweep").
    Limits to max_candidates to control inference time on smaller models.

    Each candidate gets a full situation brief (context_engine.build_scan_brief)
    — macro, technicals, options flow, fundamentals, and vector-memory
    retrieval — the same context quality the rare event-triggered path gets.
    Previously this called analyze() with no brief at all, so the daily scan
    (the main decision flow) ran on scanner scores alone.
    """
    top = sorted(
        candidates[:max_candidates],
        key=lambda c: (c.get("priority") == "HIGH", c.get("composite_score", 0)),
        reverse=True,
    )

    results = []
    for candidate in top:
        ticker = candidate.get("ticker")
        brief = ""
        try:
            from context_engine import build_scan_brief
            from agents.crew import _get_price
            price = _get_price(ticker, trading_client)
            brief = build_scan_brief(ticker, positions, trading_client, current_price=price)
        except Exception as e:
            log.warning(f"[{ticker}] Scan brief build failed, analyzing without it: {e}")

        # A held name in the scan: held_review (read only by the
        # malformed-catalyst sell alert) on a copy, from the positions the
        # caller already read.
        if positions and ticker in positions:
            candidate = {**candidate, "held_review": True}
        # "held" from that same read, only when the caller says it succeeded
        # (held_as_of set): the unheld ADD/HOLD -> OPEN/WATCH rule then
        # applies on the scan path as on the event path (audit 2026-12-11
        # 19:20 #3: an unheld PANW ADD skipped the OPEN-only gates). An
        # unreadable book leaves "held" unset, as before. Not in the prompt.
        if held_as_of is not None and isinstance(positions, dict) and "held" not in candidate:
            candidate = {**candidate, "held": ticker in positions, "held_as_of": held_as_of}
        try:
            result = analyze(candidate, situation_brief=brief, regime_packet=regime_packet,
                             trigger=trigger_record(
                                 path, {"source": "scanner" if path == "daily_scan" else path}))
            results.append(result)
        except Exception as e:
            log.error(f"[{ticker}] Analyze failed: {e}")
            # analyze() already wrote this candidate's ANALYST_FAILED row. If
            # the stub itself raised here, analyze_batch would raise mid-batch
            # and the crew would log a NO_VERDICT for every candidate, a
            # second row for each one already recorded. A bare stub keeps it
            # at one row per lost candidate.
            try:
                stub = _stub_recommendation(candidate, f"Exception: {e}")
            except Exception as stub_error:
                log.error(f"[{ticker}] Stub recommendation failed too: {stub_error}")
                stub = {
                    "ticker": ticker, "action": "WATCH", "conviction": 1,
                    "thesis_bucket": candidate.get("role", "Accelerator"),
                    "pass_to_risk": False, "model_used": "stub",
                    "key_risks": [f"No verdict: Exception: {e}"],
                    "reasoning": f"Stub: Exception: {e}; stub construction failed: {stub_error}",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            results.append(stub)

    return results


# At import, after every function above is defined (M187).
_TEMPLATE_SHAS.update(_template_shas())
