"""Screen new_fact readout (roadmap 04el): per ET day, the screener's
relevant passes by the 7B's own new_fact, what the passes with new_fact
false went on to produce (the verdict's action), and the cross-ticker title
disagreements. Engineering readout, record only; no thresholds. Requiring
new_fact for relevance is Luke's.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/screen_new_fact_readout.py [--since 2026-11-24] [--until 2026-11-25] [--env live]

Per day:
  passes: SCREENED_IN rows, split by decision.new_fact (true / false / none;
    none is the keyword fallback or a reply without it) and how many of each
    were the held-negative override;
  downstream: for the passes with new_fact false and true, the action of the
    first 72B event verdict on the same ticker and item (the verdict's
    provenance.trigger url, cut to the 300 characters the screener row
    keeps, else its normalised title) within 24 h of the
    screen, or "no verdict" (expired, failed, deduped or not run);
  cross-ticker: screens whose normalised title (story_dedup.normalise_title)
    was screened for another ticker in the TITLE_XTICKER_WINDOW_MIN minutes
    before, and of those the ones whose relevant or new_fact disagree,
    derived from the rows for any day (agents/title_xticker.match_earlier /
    compare, as the record does); "recorded" counts the rows carrying
    provenance.title_xticker and their disagreements.
Then the disagreeing pairs (time, tickers, outcomes, the title's first 70
characters with dollar amounts masked).

One READ ONLY transaction with a statement timeout, rolled back. Refuses to
run unless SUPABASE_PORT is 6543 (the transaction pooler).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agents import title_xticker as tx     # noqa: E402

NY = ZoneInfo("America/New_York")
READ_PORT = 6543
STATEMENT_TIMEOUT_MS = 60000
VERDICT_WINDOW = timedelta(hours=24)
OVERRIDE = "held_negative_or_rating"


def _nf(v) -> str:
    b = tx._bool(v)
    return "none" if b is None else "true" if b else "false"


URL_CAP = 300      # crew.event_item_fields stores this much of a screener row's url


def _item_key(ticker, url, title):
    """The (ticker, item) join key of a screen and a verdict. The screener
    row keeps the first URL_CAP characters of the url and the verdict's
    trigger keeps all of it, so both are cut to URL_CAP (long Google News
    links didn't match before)."""
    return (ticker, str(url)[:URL_CAP]) if url else (ticker, tx.norm_title(title, None))


def summarise(screens: list[dict], verdicts: list[dict], window_min: float,
              since: datetime | None = None) -> dict:
    """screens: {id, ticker, ts, signal, title, url, new_fact, urgency,
    names_ticker, override, rec}; verdicts: {ticker, ts, action, url, title}.
    Screens before since only serve as earlier matches. Pure."""
    by_item = defaultdict(list)
    for v in verdicts:
        by_item[_item_key(v["ticker"], v.get("url"), v.get("title"))].append(v)
    for vs in by_item.values():
        vs.sort(key=lambda v: v["ts"])
    keys = [tx.norm_title(s.get("title"), s.get("url")) for s in screens]
    groups = defaultdict(list)
    for s, k in zip(screens, keys):
        if k:
            groups[k].append(s)
    days: dict = {}
    pairs = []
    for s, key in zip(screens, keys):
        if since is not None and s["ts"] < since:
            continue
        day = s["ts"].astimezone(NY).date().isoformat()
        d = days.setdefault(day, {"screens": 0, "passes": defaultdict(int),
                                  "override": defaultdict(int),
                                  "downstream": {"false": defaultdict(int), "true": defaultdict(int)},
                                  "xt": defaultdict(int)})
        d["screens"] += 1
        relevant = s["signal"] == "SCREENED_IN"
        nf = _nf(s.get("new_fact"))
        if relevant:
            d["passes"][nf] += 1
            if s.get("override") == OVERRIDE:
                d["override"][nf] += 1
            if nf in ("false", "true"):
                cand = [v for v in by_item.get(_item_key(s["ticker"], s.get("url"), s.get("title")), [])
                        if s["ts"] <= v["ts"] <= s["ts"] + VERDICT_WINDOW]
                d["downstream"][nf][cand[0]["action"] if cand else "no verdict"] += 1
        earlier = tx.match_earlier(key, s["ticker"], groups.get(key, []),
                                   s["ts"] - timedelta(microseconds=1), window_min)
        if earlier:
            c = tx.compare(relevant, s.get("new_fact"), earlier)
            d["xt"]["matched"] += 1
            d["xt"]["disagree_relevant"] += c["disagree_relevant"]
            d["xt"]["disagree_new_fact"] += c["disagree_new_fact"]
            d["xt"]["disagree"] += c["disagree"]
            if c["disagree"]:
                pairs.append({"day": day, "ts": s["ts"], "ticker": s["ticker"], "relevant": relevant,
                              "new_fact": nf, "names": tx._bool(s.get("names_ticker")),
                              "earlier": earlier[0], "title": s.get("title")})
        rec = s.get("rec")
        if isinstance(rec, dict) and "version" in rec:
            d["xt"]["recorded"] += 1
            d["xt"]["recorded_disagree"] += rec.get("disagree") is True
    return {"days": days, "pairs": pairs}


_MONEY = re.compile(r"\$\s?[\d.,]+[kKmMbB]?")


def _title(t) -> str:
    return _MONEY.sub("$…", str(t or ""))[:70].replace("|", "/")


def _yn(v) -> str:
    return "?" if v is None else "yes" if v else "no"


def _outcome(relevant, nf) -> str:
    return f"{'in' if relevant else 'out'}, new_fact {nf}"


def render(s: dict) -> str:
    out = ["| ET day | screens | passes | new_fact true | new_fact false | new_fact none "
           "| override (true / false / none) |", "|---|---|---|---|---|---|---|"]
    for day in sorted(s["days"]):
        d = s["days"][day]
        p, o = d["passes"], d["override"]
        out.append(f"| {day} | {d['screens']} | {sum(p.values())} | {p['true']} | {p['false']} "
                   f"| {p['none']} | {o['true']} / {o['false']} / {o['none']} |")
    out += ["", "### Downstream of the passes (first 72B event verdict within 24 h)", "",
            "| ET day | new_fact | verdict | passes |", "|---|---|---|---|"]
    for day in sorted(s["days"]):
        for nf in ("false", "true"):
            for act, n in sorted(s["days"][day]["downstream"][nf].items(), key=lambda kv: str(kv[0])):
                out.append(f"| {day} | {nf} | {act} | {n} |")
    out += ["", "### Cross-ticker titles", "",
            "| ET day | screens with an earlier match | disagree | on relevant | on new_fact "
            "| recorded | recorded disagree |", "|---|---|---|---|---|---|---|"]
    for day in sorted(s["days"]):
        x = s["days"][day]["xt"]
        out.append(f"| {day} | {x['matched']} | {x['disagree']} | {x['disagree_relevant']} "
                   f"| {x['disagree_new_fact']} | {x['recorded']} | {x['recorded_disagree']} |")
    out += ["", "### Disagreeing pairs", "",
            "| ET time | ticker | outcome | names it | earlier ticker | earlier outcome | names it "
            "| seconds before | title |", "|---|---|---|---|---|---|---|---|---|"]
    for p in s["pairs"]:
        e = p["earlier"]
        enf = "none" if e["new_fact"] is None else str(e["new_fact"]).lower()
        out.append(f"| {p['ts'].astimezone(NY).strftime('%Y-%m-%d %H:%M:%S')} | {p['ticker']} "
                   f"| {_outcome(p['relevant'], p['new_fact'])} | {_yn(p.get('names'))} | {e['ticker']} "
                   f"| {_outcome(e['relevant'], enf)} | {_yn(e.get('title_names_ticker'))} "
                   f"| {e['seconds_before']} | {_title(p['title'])} |")
    out += ["", "Record only: the screen, routing and the prompt are unchanged; requiring new_fact "
            "for relevance is Luke's."]
    return "\n".join(out) + "\n"


def _fetch(start: datetime, end: datetime, env: str, window_min: float):
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            cur.execute(
                "SELECT id, symbol, timestamp, signal, decision->>'title', decision->>'url', "
                "decision->>'new_fact', decision->>'urgency', provenance->>'title_names_ticker', "
                "provenance->>'override', provenance->'title_xticker' FROM signals "
                "WHERE trading_env = %s AND signal IN ('SCREENED_IN', 'SCREENED_OUT') "
                "AND timestamp >= %s AND timestamp < %s ORDER BY timestamp",
                (env, start - timedelta(minutes=window_min), end))
            screens = [{"id": i, "ticker": s, "ts": ts, "signal": sig, "title": t, "url": u,
                        "new_fact": nf, "urgency": ur, "names_ticker": nt, "override": ov, "rec": rec}
                       for i, s, ts, sig, t, u, nf, ur, nt, ov, rec in cur.fetchall()]
            cur.execute(
                "SELECT symbol, timestamp, signal, provenance->'trigger'->>'url', "
                "provenance->'trigger'->>'title' FROM signals WHERE trading_env = %s "
                "AND decision ? 'model_output' AND provenance->'trigger'->>'path' = 'event' "
                "AND timestamp >= %s AND timestamp < %s ORDER BY timestamp",
                (env, start, end + VERDICT_WINDOW))
            verdicts = [{"ticker": s, "ts": ts, "action": a, "url": u, "title": t}
                        for s, ts, a, u, t in cur.fetchall()]
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db._put_conn(conn)
    return screens, verdicts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    today = datetime.now(NY).date()
    ap.add_argument("--since", default=today.isoformat())
    ap.add_argument("--until", help="ET date, exclusive (default: tomorrow)")
    ap.add_argument("--env", default="live")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != str(READ_PORT):
        print(f"screen_new_fact_readout: run with SUPABASE_PORT={READ_PORT} (the transaction pooler)",
              file=sys.stderr)
        return 2
    import config
    window = float(getattr(config, "TITLE_XTICKER_WINDOW_MIN", 30))
    since = date.fromisoformat(a.since)
    until = date.fromisoformat(a.until) if a.until else today + timedelta(days=1)
    start = datetime.combine(since, time(0), tzinfo=NY)
    end = datetime.combine(until, time(0), tzinfo=NY)
    screens, verdicts = _fetch(start, end, a.env, window)
    print(f"# Screen new_fact readout ({a.env}) {since} to {until} (exclusive), "
          f"cross-ticker window {window:g} min\n")
    print(render(summarise(screens, verdicts, window, since=start)), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
