"""Weekly forward readouts (engineering diagnostics, not study analyses).

tasks.weekly_readouts runs this on Fridays after the nightly price refresh. It
writes ONE markdown file, logs/readouts/weekly-YYYY-MM-DD.md (the ET run
date), with these sections, each over the last READOUT_WEEKS weeks:
  - gate:        scripts/forward_readout.py --by gate (ENTRY_GATE_BLOCKED by
                 the gate that fired, OPEN, ADD);
  - conviction:  scripts/forward_readout.py --by conviction (OPEN, ADD);
  - shadows:     forward_readout on STOPOUT_REENTRY_SHADOW,
                 ENTRY_QUALITY_SHADOW and TRIM_EXIT_RULE, the last split by
                 decision.held_below_both_sma (true / false / unknown);
  - vol_shadow:  scripts/vol_shadow_readout.py --env all, buy fills in the
                 window (the position ledger still reads all trades);
  - fill_lag:    scripts/fill_lag_readout.py;
  - plan_levels: scripts/plan_level_readout.py (compiled plan level
                 crossings, per plan and in force at the open, and the
                 forward return after a crossing);
  - entry_funnel: scripts/entry_funnel.py over the last 5 sessions (not the
                 8 weeks): OPEN/ADD verdicts -> stops by gate -> approvals
                 -> orders -> fills, per session;
  - shadow_outcomes: scripts/shadow_outcomes.py (held-exit fires per rule,
                 story de-dup per trigger source, book heat at each buy,
                 recheck / add-to-loser would_block, the above-market stop
                 guard by path, setup-gate qualifiers, the drop watch by
                 would_review), with forward_readout's windows;
  - compile_plan: scripts/compile_plan_readout.py (closed lots with entry
                 in the window: the compile_plan record's structural stop
                 vs the placed stop, and which level the lot reached first);
  - verdict_flips: scripts/verdict_flip_readout.py --no-detail --by-path
                 (consecutive analyst verdicts of one ticker on one New
                 York day whose signal differs, per day, per ticker-day and
                 per trigger path), New York days from the window's start
                 through the run date;
  - plan_forward: scripts/plan_forward_readout.py with its default
                 arguments (every trade_plans row since
                 PLAN_FORWARD_SINCE, not the 8 weeks: which level each
                 plan's price reached first within its horizon).
The scripts' own functions run in-process (no subprocess). Each section has
its own try: a failing one writes "section failed: <class>" and the rest
still run. Every read is the scripts' own: one transaction opened READ ONLY,
then rolled back. Their output is percentages, ratios, times and counts only.

Nothing is sent (no Telegram, no e-mail). It writes the file, keeps the newest
KEEP_FILES weekly files, and writes one activity row (stage weekly_readouts:
the path and each section's status). Which number decides anything is a
separate choice, not this module's. Never raises.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import re
import subprocess
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(ROOT, "logs", "readouts")
NY = ZoneInfo("America/New_York")
READOUT_WEEKS = 8
KEEP_FILES = 12
# plan_forward_readout's own --since default (its section runs with default args).
PLAN_FORWARD_SINCE = date(2026, 10, 28)
SHADOW_KINDS = ("STOPOUT_REENTRY_SHADOW", "ENTRY_QUALITY_SHADOW", "TRIM_EXIT_RULE")
_FILE_RE = re.compile(r"^weekly-\d{4}-\d{2}-\d{2}\.md$")

_MODULES: dict = {}


def _load(name: str):
    """scripts/<name>.py as a module, loaded once per process (scripts/ is
    not a package)."""
    mod = _MODULES.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(f"helios_readout_{name}",
                                                      os.path.join(ROOT, "scripts", f"{name}.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MODULES[name] = mod
    return mod


def _git_head() -> str:
    try:
        out = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def shadow_label(kind: str, decision) -> str:
    """TRIM_EXIT_RULE by held_below_both_sma; the other kinds as is."""
    if kind != "TRIM_EXIT_RULE":
        return kind
    v = decision.get("held_below_both_sma") if isinstance(decision, dict) else None
    return f"TRIM_EXIT_RULE (held_below_both_sma {'true' if v is True else 'false' if v is False else 'unknown'})"


# ---------------------------------------------------------------- sections

def _gate(since: date, env: str, head: str) -> str:
    fr = _load("forward_readout")
    rows, bars = fr._fetch(list(fr.DEFAULT_KINDS), since, env)
    return fr.readout(fr.collect(rows, bars), since, env, head)


def _conviction(since: date, env: str, head: str) -> str:
    fr = _load("forward_readout")
    rows, bars = fr._fetch(list(fr.CONVICTION_KINDS), since, env, by_conviction=True)
    return fr.conviction_readout(rows, bars, since, env, head)


def _shadows(since: date, env: str, head: str) -> str:
    fr = _load("forward_readout")
    rows, bars = fr._fetch(list(SHADOW_KINDS), since, env)
    return fr.readout(fr.collect(rows, bars, label_fn=shadow_label), since, env, head)


def _vol_shadow(since: date, env: str, head: str) -> str:
    vs = _load("vol_shadow_readout")
    fills, bars, snapshots, approvals = vs._fetch("all")
    start = datetime.combine(since, datetime.min.time(), tzinfo=NY)
    fills = [f for f in fills if f["ts"] is not None
             and (f["ts"] if f["ts"].tzinfo else f["ts"].replace(tzinfo=timezone.utc)) >= start]
    return (f"Buy fills since {since}.\n\n"
            + vs.readout(vs.fill_rows(fills, bars, snapshots, approvals), "all", head))


def _fill_lag(since: date, env: str, head: str) -> str:
    fl = _load("fill_lag_readout")
    outcomes, trades, seen, signals, approvals = fl._fetch(since, env)
    return fl.readout(fl.attach(fl.exits(outcomes), trades, seen, signals, approvals),
                      since, env, head)


def _plan_levels(since: date, env: str, head: str) -> str:
    pl = _load("plan_level_readout")
    plans, outcomes, bars = pl._fetch(since, env)
    return pl.build(plans, outcomes, bars, since, env, head, datetime.now(timezone.utc))


def _entry_funnel(since: date, env: str, head: str) -> str:
    ef = _load("entry_funnel")
    sessions = ef.sessions_until(ef.default_until(datetime.now(timezone.utc)),
                                 ef.DEFAULT_SESSIONS)
    return ef.readout(ef.build_funnel(sessions, *ef._fetch(sessions, env)), sessions, env, head)


def _shadow_outcomes(since: date, env: str, head: str) -> str:
    so = _load("shadow_outcomes")
    return so.build(so._fetch(since, env), since, env, head)


def _compile_plan(since: date, env: str, head: str) -> str:
    cp = _load("compile_plan_readout")
    return cp.build(*cp._fetch(since, env), since, env, head, datetime.now(timezone.utc))


def _verdict_flips(since: date, env: str, head: str) -> str:
    vf = _load("verdict_flip_readout")
    until = since + timedelta(weeks=READOUT_WEEKS)                       # the run's ET date
    return vf.readout(vf._fetch(since, until, env, None), since, until, env, head,
                      datetime.now(timezone.utc), detail=False, by_path_section=True)


def _plan_forward(since: date, env: str, head: str) -> str:
    pf = _load("plan_forward_readout")
    return pf.build(*pf._fetch(PLAN_FORWARD_SINCE, env), PLAN_FORWARD_SINCE, env, head,
                    datetime.now(timezone.utc))


def _held_verdicts(since: date, env: str, head: str) -> str:
    """Forward returns of held-name HOLD vs TRIM vs EXIT verdicts at c5+
    (audit 2026-12-06 09:23 #1b). Record only."""
    fr = _load("forward_readout")
    rows, bars = fr._fetch_held(since, env)
    out = fr.readout(fr.held_groups(rows, bars), since, env, head)
    # Held HOLDs split by the stated UDR against the buy bar (audit
    # 2026-12-07 19:23 #1). The bar is config's; record only.
    try:
        from config import MIN_UPSIDE_DOWNSIDE_RATIO as bar
        bar = float(bar)
    except Exception:
        return out + "\n\nHeld HOLDs by UDR against the buy bar: bar not readable.\n"
    return (out + f"\n\n#### Held HOLDs by stated UDR against the buy bar ({bar:g}, "
            "config.MIN_UPSIDE_DOWNSIDE_RATIO)\n\n"
            + fr.readout(fr.held_bar_groups(rows, bars, bar), since, env, head))


def _post_exit(since: date, env: str, head: str) -> str:
    """Closed positions since `since` and what each name did after the
    exit (scripts/post_exit_readout.py). Record only (audit 2026-12-06
    09:23 #1a: model-flag sales route from 12-07)."""
    pe = _load("post_exit_readout")
    eps, raw = pe._fetch(env, since)
    records, _wbars, flags = pe.assemble(eps, raw)
    return pe.render(records, flags, env, since, head, datetime.now(timezone.utc))


def _sale_review(since: date, env: str, head: str) -> str:
    """Sale approvals and guard-skipped sales since `since`, each beside the
    verdict before and after it (scripts/model_flag_sale_review.py). Record
    only (audit 2026-12-06 09:23 #1a)."""
    sr = _load("model_flag_sale_review")
    until = datetime.now(timezone.utc).astimezone(NY).date() + timedelta(days=1)
    start = datetime.combine(since, datetime.min.time(), tzinfo=NY)
    end = datetime.combine(until, datetime.min.time(), tzinfo=NY)
    approvals, guards, raw = sr._fetch(start, end, env)
    recs = sr.build_records(approvals, guards, sr.build_verdicts(raw))
    return sr.render(recs, sr.summarise(recs), since, until, env)


def _deferred_entries(since: date, env: str, head: str) -> str:
    """OPEN/ADD approvals by session (in session or outside) and outcome,
    cumulative from the script's own default start, so the in-session vs
    deferred tally stays comparable week to week (scripts/
    deferred_entry_readout.py). Record only (audit 2026-12-06 11:23 #1)."""
    de = _load("deferred_entry_readout")
    first = date.fromisoformat(de.DEFAULT_SINCE)
    recs = de.build_records(*de._fetch(first, env))
    return de.render(recs, de.summarise(recs), first, env)


def _universe(since: date, env: str, head: str) -> str:
    """Each watchlist name's screens, relevant screens, verdicts and routed
    approvals over the last 8 weeks, and candidate-scan recurrence
    (scripts/universe_attention_readout.py). Record only; universe changes
    are the owner's (audit 2026-12-06 09:23 #4)."""
    ua = _load("universe_attention_readout")
    weeks = ua.DEFAULT_WEEKS
    return ua.render(ua.build(ua.read_watchlist(ROOT), *ua._fetch(weeks, env)), weeks, env)


def _exits_vs_plan(since: date, env: str, head: str) -> str:
    """Every exit (stop, trail, target and model sales) beside the plan
    active at the exit, cumulative from the script's own default start
    (scripts/exit_vs_plan_readout.py). Record only (audit 2026-12-06 15:23
    #1)."""
    ev = _load("exit_vs_plan_readout")
    first = date.fromisoformat(ev.DEFAULT_SINCE)
    recs = ev.build_records(ev._fetch(first, env))
    return ev.render(recs, ev.summarise(recs), first, env)


SECTIONS = (
    ("gate", "Forward returns by entry gate", _gate),
    ("conviction", "Forward returns by conviction", _conviction),
    ("shadows", "Forward returns of the shadow kinds", _shadows),
    ("vol_shadow", "Volatility shadow on past buy fills", _vol_shadow),
    ("fill_lag", "Fill lag on broker exits", _fill_lag),
    ("plan_levels", "Compiled plan levels", _plan_levels),
    ("entry_funnel", "Entry funnel, last 5 sessions", _entry_funnel),
    ("shadow_outcomes", "Shadow outcomes", _shadow_outcomes),
    ("compile_plan", "Compiled plan vs placed stop", _compile_plan),
    ("verdict_flips", "Analyst verdict flips", _verdict_flips),
    ("plan_forward", "Plan forward readout", _plan_forward),
    ("held_verdicts", "Forward returns of held-name HOLD, TRIM and EXIT verdicts (c5+)",
     _held_verdicts),
    ("post_exit", "After the exit: closed positions", _post_exit),
    ("sale_review", "Sales and guard-skipped sales beside their verdicts", _sale_review),
    ("deferred_entries", "Buy approvals by session and outcome", _deferred_entries),
    ("universe", "Attention per watchlist name and candidate recurrence", _universe),
    ("exits_vs_plan", "Exits beside the plan active at the exit", _exits_vs_plan),
)


def _demote(md: str) -> str:
    """A script's markdown under this file's section heading: '#' -> '###'."""
    return "\n".join("##" + line if line.startswith("#") else line for line in md.splitlines())


def build(now: datetime, env: str, head: str, sections=SECTIONS) -> tuple[str, dict]:
    """The file's markdown and {section key: "ok" | "failed: <class>"}."""
    since = now.astimezone(NY).date() - timedelta(weeks=READOUT_WEEKS)
    statuses, parts = {}, []
    for key, title, fn in sections:
        try:
            body = _demote(fn(since, env, head))
            statuses[key] = "ok"
        except Exception as e:
            log.warning(f"weekly readouts: section {key} failed: {type(e).__name__}: {e}")
            body = f"section failed: {type(e).__name__}"
            statuses[key] = f"failed: {type(e).__name__}"
        parts.append(f"## {title}\n\n{body.rstrip()}\n")
    header = (f"# Weekly readouts ({env}), {now.astimezone(NY):%Y-%m-%d}\n\n"
              f"Generated {now.astimezone(NY):%Y-%m-%d %H:%M} ET at code {head}. Rows since "
              f"{since} ({READOUT_WEEKS} weeks). Engineering diagnostics, not study results: "
              "percentages, ratios, times and counts only. Section status: "
              + ", ".join(f"{k} {v}" for k, v in statuses.items()) + ".\n")
    return header + "\n" + "\n".join(parts), statuses


def prune(out_dir: str, keep: int = KEEP_FILES) -> list[str]:
    """Delete all but the newest `keep` weekly-YYYY-MM-DD.md files (by the
    date in the name). Other files are left alone. Returns the removed names."""
    names = sorted(n for n in os.listdir(out_dir) if _FILE_RE.match(n))
    removed = []
    for n in names[:-keep] if keep > 0 else names:
        try:
            os.remove(os.path.join(out_dir, n))
            removed.append(n)
        except OSError as e:
            log.warning(f"weekly readouts: could not remove {n}: {e}")
    return removed


def run(now: datetime | None = None, out_dir: str | None = None) -> dict | None:
    """Write the file, prune, log one activity row. Returns {path, sections,
    removed}, or None when the file could not be written. Never raises."""
    try:
        from config import TRADING_ENV
        import db
        now = now or datetime.now(timezone.utc)
        out_dir = out_dir or OUT_DIR
        text, statuses = build(now, TRADING_ENV, _git_head())
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"weekly-{now.astimezone(NY):%Y-%m-%d}.md")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, path)
        removed = prune(out_dir)
        failed = [k for k, v in statuses.items() if v != "ok"]
        try:
            db.log_activity("weekly_readouts", "",
                            f"weekly readouts written to {os.path.relpath(path, ROOT)}: "
                            f"{len(statuses) - len(failed)} of {len(statuses)} sections ok"
                            + (f" (failed: {', '.join(failed)})" if failed else ""),
                            "alert" if failed else "neutral",
                            extra={"path": os.path.relpath(path, ROOT), "sections": statuses,
                                   "env": TRADING_ENV, "weeks": READOUT_WEEKS,
                                   "removed": removed})
        except Exception as e:
            log.warning(f"weekly readouts: activity row not written: {type(e).__name__}: {e}")
        return {"path": path, "sections": statuses, "removed": removed}
    except Exception as e:
        log.error(f"weekly readouts failed: {type(e).__name__}: {e}")
        return None
