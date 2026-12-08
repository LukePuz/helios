"""Held-name open issues readout (audit 2026-12-07 09:23 #1, ours): per
ticker and ET day, what Helios saw and decided about a name, side by side,
so a developing story (a probe, a target cut, a missed filing) can be read
as one thing. Read-only engineering readout; it applies no rule and no
threshold, and nothing live reads it. No price, share count, dollar value
or account id is printed.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        /home/luke-puzenski/trading_bot/scripts/held_open_issues_readout.py \\
        --tickers NVDA,ANET,IONQ [--day 2026-12-07] [--notice-days 7] [--json]

Per ticker:
  verdicts   signals rows that are analyst verdicts (a decision with
             model_output, signal not in db._NON_ANALYST_SIGNALS or
             SCREENED_IN) on the day: count, by action (the
             signal column), conviction range (round(confidence * 10)),
             stated UDR range (decision.model_output.upside_downside_ratio)
             and the largest UDR move between consecutive verdicts, then
             each verdict's time, action, conviction, UDR and trigger title
             (provenance.trigger.title, cut to 90 characters).
  screens    SCREENED_IN / SCREENED_OUT rows on the day: counts, keyword-
             fallback screens (provenance.model = keyword_fallback), held-
             override skips for the cooldown
             (provenance.would_pass_held_negative.override_skipped), and
             the dated mentions ahead (provenance.dated_event, from 12-08
             once deployed): date, matched text, event words.
  notices    activity_feed late_filing_notice rows for the ticker in the
             --notice-days days to the end of the day: form and accepted_at.
  red flags  red-flag held reviews (trigger title "Red flag on a held
             position ...") in the same window, and the day's OPEN/ADD/BUY
             verdicts made after the first of them (audit 2026-12-07 11:23
             #1: an ADD reached the entry gate during an open late-filing
             flag). Helios records no "resolved" state for a flag.
  stop       the day's last activity_feed options_shadow row for the ticker
             (tasks.poll_implied_moves, held names, from 09:45 ET):
             stop_distance_pct (price to the stop record, % of price),
             implied_move_over_stop (nearest straddle / that distance) and
             event_move_over_stop (event-spanning straddle / that distance).
             Inputs a stop-tighten rule would read (audit 2026-12-07 11:23
             #2); no rule is applied here (Luke's, #585). The rows have
             no env column or key (only the live stack writes them); a
             row whose extra names another env is dropped.
  legal      headlines with a material_event "legal" term (lawsuit,
             class action, subpoena, investigation ...; agents/
             material_event.py, loaded from this repo by path): the day's
             verdict trigger titles, and SCREENED_OUT rows whose provenance
             already has the legal group. A legal item screened in but
             dropped before a verdict (cooldown, lost task) is not counted.
             Record only (audit 2026-12-07 17:23 #1, option b): how often a
             lawsuit class would fire.
  drift      the day's stated UDR sequence: first, last, steps down and
             the longest run of consecutive drops (option c). Descriptive;
             what counts as a drift worth acting on is Luke's.
One READ ONLY transaction, rolled back; port 6543 only.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

READ_PORT = "6543"
ET = ZoneInfo("America/New_York")
TITLE_MAX = 90
# The trigger title of a red-flag held review (agents/crew.review_red_flag).
RED_FLAG_TITLE = "Red flag on a held position"
BUY_ACTIONS = ("OPEN", "ADD", "BUY")


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _et(ts) -> str:
    if isinstance(ts, datetime):
        ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(ET).strftime("%H:%M")
    return "?"


_ME = None


def _material_event():
    """agents/material_event.py from this file's repo, by path (pure; no
    import from the live clone's agents package)."""
    global _ME
    if _ME is None:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "agents", "material_event.py")
        spec = importlib.util.spec_from_file_location("helios_material_event_readout", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _ME = mod
    return _ME


def summarise_legal(verdict_rows, legal_screen_rows) -> list[dict]:
    """verdict_rows: the day's (ts, action, confidence, udr, title);
    legal_screen_rows: (ts, terms) SCREENED_OUT rows with the legal group.
    One entry per hit in time order: {at, source, terms}. Never raises."""
    out = []
    try:
        me = _material_event()
        legal_terms = {name for name, g, _ in me._TERM_RES if g == "legal"}
        for ts, act, _c, _u, title in verdict_rows:
            terms = [t for t in (me.material_event_terms(title) or []) if t in legal_terms]
            if terms:
                out.append((ts, {"at": _et(ts), "source": f"verdict {act}", "terms": terms}))
        for ts, terms in legal_screen_rows:
            terms = [t for t in (terms or []) if t in legal_terms] if isinstance(terms, list) else []
            out.append((ts, {"at": _et(ts), "source": "screened out", "terms": terms}))
        def key(x):
            ts = x[0]
            if not isinstance(ts, datetime):
                return datetime.min.replace(tzinfo=timezone.utc)
            return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        return [d for _, d in sorted(out, key=key)]
    except Exception:
        return [d for _, d in out]


def summarise_drift(verdict_rows) -> dict | None:
    """The day's stated UDR sequence (verdicts in time order, missing UDRs
    skipped): {n, first, last, steps_down, longest_down_run}; None with
    fewer than two."""
    seq = [_num(u) for _ts, _a, _c, u, _t in verdict_rows]
    seq = [u for u in seq if u is not None]
    if len(seq) < 2:
        return None
    downs = [b < a for a, b in zip(seq, seq[1:])]
    run = best = 0
    for d in downs:
        run = run + 1 if d else 0
        best = max(best, run)
    return {"n": len(seq), "first": seq[0], "last": seq[-1], "steps_down": sum(downs),
            "longest_down_run": best}


def summarise_verdicts(rows) -> dict:
    """rows: (ts, action, confidence, udr, title) in time order."""
    acts = Counter(str(a) for _, a, _, _, _ in rows)
    convs = [round(c * 10) for _, _, c, _, _ in rows if _num(c) is not None]
    udrs = [_num(u) for _, _, _, u, _ in rows]
    seq = [u for u in udrs if u is not None]
    jump = max((abs(b - a) for a, b in zip(seq, seq[1:])), default=None)
    items = [{"at": _et(ts), "action": str(a),
              "conviction": round(c * 10) if _num(c) is not None else None,
              "udr": _num(u), "title": (str(t)[:TITLE_MAX] if t else None)}
             for ts, a, c, u, t in rows]
    return {"count": len(rows), "by_action": dict(sorted(acts.items())),
            "conviction_range": [min(convs), max(convs)] if convs else None,
            "udr_range": [min(seq), max(seq)] if seq else None,
            "udr_max_step": jump, "items": items}


def summarise_screens(rows) -> dict:
    """rows: (ts, signal, model, override_skipped, dated_event)."""
    out = {"screened_in": 0, "screened_out": 0, "keyword_fallback": 0, "override_cooldown": 0,
           "dated_ahead": []}
    seen = set()
    for ts, sig, model, skipped, de in rows:
        out["screened_in" if sig == "SCREENED_IN" else "screened_out"] += 1
        out["keyword_fallback"] += model == "keyword_fallback"
        out["override_cooldown"] += skipped == "cooldown"
        if isinstance(de, dict):
            terms = de.get("event_terms") or []
            for d in de.get("dates") or []:
                if isinstance(d, dict) and d.get("is_future"):
                    key = (d.get("date"), d.get("text"))
                    if key not in seen:
                        seen.add(key)
                        out["dated_ahead"].append({"date": d.get("date"), "text": d.get("text"),
                                                   "terms": terms, "seen_at": _et(ts)})
    out["dated_ahead"].sort(key=lambda d: (str(d["date"]), d["seen_at"]))
    return out


def summarise_red_flags(flag_rows, verdict_rows) -> dict:
    """flag_rows: (ts, action, title) of red-flag reviews in the notice
    window; verdict_rows: the day's (ts, action, confidence, udr, title).
    reviews: each review's time (MM-DD HH:MM ET), action and class text;
    buys_after_first: the day's OPEN/ADD/BUY verdicts after the first
    review in the window (record only: Helios has no notion of a flag
    being resolved)."""
    reviews, first = [], None
    for ts, act, title in flag_rows:
        if isinstance(ts, datetime):
            ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            first = ts if first is None or ts < first else first
        cls = str(title or "").split("—", 1)[-1].split(":", 1)[-1].strip()[:60]
        reviews.append({"at": ts.astimezone(ET).strftime("%m-%d %H:%M") if isinstance(ts, datetime)
                        else "?", "action": str(act), "what": cls or None})
    buys = []
    if first is not None:
        for ts, act, _c, u, title in verdict_rows:
            t = ts if not isinstance(ts, datetime) or ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            if str(act).upper() in BUY_ACTIONS and isinstance(t, datetime) and t > first:
                buys.append({"at": _et(t), "action": str(act), "udr": _num(u),
                             "title": (str(title)[:TITLE_MAX] if title else None)})
    return {"reviews": reviews, "buys_after_first": buys}


def summarise_stop(rows) -> dict | None:
    """rows: (ts, extra_json) options_shadow rows of the day. The last one
    with a stop_distance_pct, as {at, stop_distance_pct,
    implied_move_over_stop, event_move_over_stop}; None when no row has
    it (not held, or the poll didn't run)."""
    best = None
    for ts, x in rows:
        x = x if isinstance(x, dict) else {}
        if _num(x.get("stop_distance_pct")) is None or not isinstance(ts, datetime):
            continue
        ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        if best is None or ts > best[0]:
            best = (ts, x)
    if best is None:
        return None
    ts, x = best
    return {"at": _et(ts), "stop_distance_pct": _num(x.get("stop_distance_pct")),
            "implied_move_over_stop": _num(x.get("implied_move_over_stop")),
            "event_move_over_stop": _num(x.get("event_move_over_stop"))}


def summarise_notices(rows) -> list[dict]:
    """rows: (ts, extra_json)."""
    out = []
    for ts, x in rows:
        x = x if isinstance(x, dict) else {}
        out.append({"logged": ts.astimezone(ET).strftime("%m-%d %H:%M") if isinstance(ts, datetime)
                    else "?", "form": x.get("form"), "accepted_at": x.get("accepted_at")})
    return out


def _fmt_range(r, nd=1):
    return "-" if not r else f"{r[0]:.{nd}f} to {r[1]:.{nd}f}" if nd else f"{r[0]} to {r[1]}"


def readout(day: date, per: dict) -> str:
    lines = [f"# Held-name open issues, {day.isoformat()} (ET)", ""]
    for tk, s in per.items():
        v, sc, n = s["verdicts"], s["screens"], s["notices"]
        acts = ", ".join(f"{k} {c}" for k, c in v["by_action"].items()) or "none"
        lines += [f"## {tk}", "",
                  f"- verdicts: {v['count']} ({acts}); conviction "
                  f"{_fmt_range(v['conviction_range'], 0)}; stated UDR {_fmt_range(v['udr_range'])}"
                  + (f"; largest step {v['udr_max_step']:.1f}" if v["udr_max_step"] is not None else ""),
                  f"- screens: {sc['screened_in']} in, {sc['screened_out']} out; keyword fallback "
                  f"{sc['keyword_fallback']}; held-override cooldown skips {sc['override_cooldown']}",
                  f"- late filing notices: "
                  + ("; ".join(f"{x['form']} accepted {x['accepted_at']} (logged {x['logged']})"
                               for x in n) if n else "none")]
        rf = s.get("red_flags") or {"reviews": [], "buys_after_first": []}
        lines.append("- red-flag reviews: " + ("; ".join(
            f"{r['at']} {r['action']} ({r['what'] or '?'})" for r in rf["reviews"]) or "none"))
        lg = s.get("legal") or []
        lines.append("- legal headlines: " + ("; ".join(
            f"{x['at']} {x['source']} ({', '.join(x['terms']) or '?'})" for x in lg) or "none"))
        dr = s.get("drift")
        if dr:
            lines.append(f"- UDR drift: {dr['first']:.1f} -> {dr['last']:.1f} over {dr['n']} verdicts; "
                         f"{dr['steps_down']} steps down; longest run of drops {dr['longest_down_run']}")
        st = s.get("stop")
        f2 = lambda v, suf="": "-" if v is None else f"{v:.2f}{suf}"
        lines.append("- stop exposure: " + ("not recorded" if not st else
                     f"distance {f2(st['stop_distance_pct'], '%')} of price; nearest straddle / "
                     f"distance {f2(st['implied_move_over_stop'])}; event straddle / distance "
                     f"{f2(st['event_move_over_stop'])} (options_shadow {st['at']})"))
        if rf["buys_after_first"]:
            lines.append("- buy verdicts after the first red-flag review: " + "; ".join(
                f"{b['at']} {b['action']} UDR {'-' if b['udr'] is None else f'{b["udr"]:.1f}'}"
                for b in rf["buys_after_first"]))
        if sc["dated_ahead"]:
            lines.append("- dated mentions ahead: " + "; ".join(
                f"{d['date']} ('{d['text']}'"
                + (f", {', '.join(d['terms'])}" if d["terms"] else "") + f", seen {d['seen_at']})"
                for d in sc["dated_ahead"]))
        if v["items"]:
            lines += ["", "| time | action | conviction | UDR | trigger title |", "|---|---|---|---|---|"]
            for it in v["items"]:
                conv = "-" if it["conviction"] is None else str(it["conviction"])
                udr = "-" if it["udr"] is None else f"{it['udr']:.1f}"
                title = (it["title"] or "-").replace("|", "/")
                lines.append(f"| {it['at']} | {it['action']} | {conv} | {udr} | {title} |")
        lines.append("")
    lines.append("Facts only. Which items make a story, and any action on it, are research and "
                 "trading choices (Luke).")
    return "\n".join(lines)


def _fetch(day: date, tickers: list[str], env: str, notice_days: int):
    # db from the working directory (the live clone, run with env -C), as
    # scripts/nonfinite_bars_daily.py does: this file may live only in dev.
    cwd = os.path.abspath(os.getcwd())
    sys.path[:] = [cwd] + [p for p in sys.path if os.path.abspath(p or ".") != cwd]
    import db
    start = datetime.combine(day, time(0), ET)
    end = start + timedelta(days=1)
    non_analyst = list(getattr(db, "_NON_ANALYST_SIGNALS", ()))
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 30000")
            cur.execute(
                "SELECT symbol, timestamp, signal, confidence, "
                "decision->'model_output'->>'upside_downside_ratio', provenance->'trigger'->>'title' "
                "FROM signals WHERE trading_env = %s AND symbol = ANY(%s) AND timestamp >= %s "
                "AND timestamp < %s AND decision ? 'model_output' AND NOT (signal = ANY(%s)) "
                "ORDER BY timestamp, id",
                (env, tickers, start, end, non_analyst + ["SCREENED_IN"]))
            verdicts = cur.fetchall()
            cur.execute(
                "SELECT symbol, timestamp, signal, provenance->>'model', "
                "provenance->'would_pass_held_negative'->>'override_skipped', provenance->'dated_event' "
                "FROM signals WHERE trading_env = %s AND symbol = ANY(%s) AND timestamp >= %s "
                "AND timestamp < %s AND signal IN ('SCREENED_IN', 'SCREENED_OUT') ORDER BY timestamp, id",
                (env, tickers, start, end))
            screens = cur.fetchall()
            cur.execute(
                "SELECT ticker, ts, extra_json FROM activity_feed WHERE stage = 'late_filing_notice' "
                "AND ticker = ANY(%s) AND ts >= %s AND ts < %s ORDER BY ts",
                (tickers, end - timedelta(days=notice_days), end))
            notices = cur.fetchall()
            cur.execute(
                "SELECT symbol, timestamp, signal, provenance->'trigger'->>'title' FROM signals "
                "WHERE trading_env = %s AND symbol = ANY(%s) AND timestamp >= %s AND timestamp < %s "
                "AND provenance->'trigger'->>'title' LIKE %s ORDER BY timestamp, id",
                (env, tickers, end - timedelta(days=notice_days), end, RED_FLAG_TITLE + "%"))
            flags = cur.fetchall()
            cur.execute(
                "SELECT ticker, ts, extra_json FROM activity_feed WHERE stage = 'options_shadow' "
                "AND ticker = ANY(%s) AND ts >= %s AND ts < %s ORDER BY ts",
                (tickers, start, end))
            # options_shadow rows carry no env column and, today, no env key
            # (only the live stack writes them); a row naming another env
            # is dropped (audit 2026-12-07 15:23 #6).
            stops = [r for r in cur.fetchall()
                     if not isinstance(r[2], dict) or r[2].get("env") in (None, env)]
            cur.execute(
                "SELECT symbol, timestamp, provenance->'material_event_terms' FROM signals "
                "WHERE trading_env = %s AND symbol = ANY(%s) AND timestamp >= %s AND timestamp < %s "
                "AND signal = 'SCREENED_OUT' AND provenance->'material_event_groups' ? 'legal' "
                "ORDER BY timestamp, id", (env, tickers, start, end))
            legal = cur.fetchall()
            return verdicts, screens, notices, flags, stops, legal
    finally:
        conn.rollback()
        db._put_conn(conn)


def build(tickers, verdicts, screens, notices, flags=(), stops=(), legal=()) -> dict:
    per = {}
    for tk in tickers:
        vrows = [r[1:] for r in verdicts if r[0] == tk]
        per[tk] = {
            "verdicts": summarise_verdicts(vrows),
            "screens": summarise_screens([r[1:] for r in screens if r[0] == tk]),
            "notices": summarise_notices([r[1:] for r in notices if r[0] == tk]),
            "red_flags": summarise_red_flags([r[1:] for r in flags if r[0] == tk], vrows),
            "stop": summarise_stop([r[1:] for r in stops if r[0] == tk]),
            "legal": summarise_legal(vrows, [r[1:] for r in legal if r[0] == tk]),
            "drift": summarise_drift(vrows),
        }
    return per


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--tickers", required=True, help="comma-separated, e.g. NVDA,ANET,IONQ")
    ap.add_argument("--day", type=date.fromisoformat, default=datetime.now(ET).date())
    ap.add_argument("--notice-days", type=int, default=7)
    ap.add_argument("--env", default="live")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != READ_PORT:
        print(f"run with SUPABASE_PORT={READ_PORT} (the transaction pooler)", file=sys.stderr)
        return 2
    tickers = [t.strip().upper() for t in a.tickers.split(",") if t.strip()]
    if not tickers:
        print("no tickers", file=sys.stderr)
        return 2
    per = build(tickers, *_fetch(a.day, tickers, a.env, a.notice_days))
    print(json.dumps(per, default=str, indent=1) if a.json else readout(a.day, per))
    return 0


if __name__ == "__main__":
    sys.exit(main())
