"""Story-cluster readout: per ticker and ET day, the event verdicts in each
story cluster and how their actions split (agents/story_dedup.py
story_cluster; roadmap 04e9). Evidence for the consensus / vote decision:
how many verdicts one story drew and whether they disagreed.

Engineering readout, not a study analysis. Facts only, no thresholds: per
cluster the verdict count, the model actions, the share that were OPEN or
ADD, the share HOLD or WATCH, the share of anything else, and whether both
an OPEN/ADD and a HOLD/WATCH occurred. Titles are not printed.

Clusters come from the verdicts' recorded story_cluster by default (verdicts
recorded before it existed are shown as "unrecorded"). --cosine X instead
re-clusters every verdict in the span offline with the same rule
(story_dedup.story_cluster) at cosine X, from the stored titles (the window
before --since is read too, as earlier verdicts, and not shown), embedding
them with the CPU MiniLM model (never the GPU or the .chromadb store); that
also covers verdicts from before the record. --cosine accepts several
values, comma-separated, to compare them.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        scripts/story_cluster_readout.py [--since 2026-11-24] [--until 2026-11-25] \
        [--ticker NVDA] [--env live] [--cosine 0.5,0.6,0.7] [--min-size 2] [--out FILE]

Read-only: one transaction opened READ ONLY with a short statement timeout,
then rolled back.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

NY = ZoneInfo("America/New_York")
STATEMENT_TIMEOUT_MS = 30000
BUY = ("OPEN", "ADD")
HOLD = ("HOLD", "WATCH")


def _share(n: int, d: int) -> str:
    return f"{100.0 * n / d:.0f}%" if d else "none"


def summarise(rows: list[dict]) -> list[dict]:
    """One dict per (ticker, ET day, cluster_id) from verdict rows
    ({ticker, timestamp, action, cluster_id}), sorted by ticker, day, first
    verdict. Pure."""
    groups: dict = {}
    for r in rows:
        day = r["timestamp"].astimezone(NY).date().isoformat()
        groups.setdefault((r["ticker"], day, r.get("cluster_id") or "unrecorded"), []).append(r)
    out = []
    for (ticker, day, cid), rs in groups.items():
        rs.sort(key=lambda r: r["timestamp"])
        actions: dict = {}
        for r in rs:
            a = (r.get("action") or "none").upper()
            actions[a] = actions.get(a, 0) + 1
        n = len(rs)
        n_buy = sum(actions.get(a, 0) for a in BUY)
        n_hold = sum(actions.get(a, 0) for a in HOLD)
        out.append({"ticker": ticker, "day": day, "cluster_id": cid, "verdicts": n,
                    "actions": dict(sorted(actions.items())), "n_buy": n_buy, "n_hold": n_hold,
                    "n_other": n - n_buy - n_hold, "both": n_buy > 0 and n_hold > 0,
                    "first": rs[0]["timestamp"].astimezone(NY).strftime("%H:%M"),
                    "last": rs[-1]["timestamp"].astimezone(NY).strftime("%H:%M")})
    out.sort(key=lambda g: (g["ticker"], g["day"], g["first"], g["cluster_id"]))
    return out


def render(groups: list[dict], title: str, min_size: int) -> str:
    lines = [f"## {title}", ""]
    if not groups:
        return "\n".join(lines + ["No event verdicts in the span.", ""])
    multi = [g for g in groups if g["verdicts"] >= 2]
    both = [g for g in multi if g["both"]]
    lines += [f"Ticker-days: {len({(g['ticker'], g['day']) for g in groups})}. "
              f"Clusters: {len(groups)} ({sum(g['verdicts'] for g in groups)} verdicts). "
              f"With 2+ verdicts: {len(multi)} ({sum(g['verdicts'] for g in multi)} verdicts). "
              f"Of those, with both an OPEN/ADD and a HOLD/WATCH: {len(both)} "
              f"({sum(g['verdicts'] for g in both)} verdicts).", ""]
    shown = [g for g in groups if g["verdicts"] >= min_size]
    if not shown:
        return "\n".join(lines + [f"No cluster with {min_size}+ verdicts.", ""])
    lines += ["| ticker | ET day | cluster | verdicts | first-last ET | actions | OPEN/ADD | "
              "HOLD/WATCH | other | both |", "|" + "---|" * 10]
    for g in shown:
        acts = ", ".join(f"{a} {n}" for a, n in g["actions"].items())
        lines.append(f"| {g['ticker']} | {g['day']} | {g['cluster_id']} | {g['verdicts']} | "
                     f"{g['first']}-{g['last']} | {acts} | {_share(g['n_buy'], g['verdicts'])} | "
                     f"{_share(g['n_hold'], g['verdicts'])} | {_share(g['n_other'], g['verdicts'])} | "
                     f"{'yes' if g['both'] else 'no'} |")
    return "\n".join(lines + [""])


def recluster(rows: list[dict], cosine: float, window_hours: float, embed,
              max_prior: int = 200) -> list[dict]:
    """rows (oldest first, with title and url) re-clustered per ticker with
    story_dedup.story_cluster at this cosine, each verdict seeing the
    earlier ones as the live record would (same window, its duplicate_of by
    URL or story key). Returns copies with cluster_id set. Pure apart from
    embed."""
    from agents import story_dedup as sd
    out, by_ticker, cache = [], {}, {}
    for r in sorted(rows, key=lambda r: r["timestamp"]):
        prior = list(reversed(by_ticker.get(r["ticker"], [])))   # newest first, as the live read
        dup = sd.classify({"title": r.get("title"), "url": r.get("url"), "source": r.get("source")},
                          prior, r["timestamp"], window_hours, 1e9)["duplicate_of"]
        rec = sd.story_cluster(r["ticker"], {"title": r.get("title"), "url": r.get("url")}, prior,
                               r["timestamp"], window_hours, cosine, dup, embed=embed,
                               max_prior=max_prior, cache=cache)
        new = dict(r, cluster_id=rec["cluster_id"])
        by_ticker.setdefault(r["ticker"], []).append(
            {"timestamp": r["timestamp"], "title": r.get("title"), "url": r.get("url"),
             "source": r.get("source"), "model_action": r.get("action"),
             "signal_id": r.get("signal_id"), "story_cluster": {"cluster_id": rec["cluster_id"],
                                                                "first_seen": rec["first_seen"]}})
        out.append(new)
    return out


def _fetch(since: date, until: date, env: str, ticker: str | None,
           lookback_hours: float = 0.0) -> list[dict]:
    """Event verdict rows from since (ET midnight) minus lookback_hours to
    until (exclusive), oldest first."""
    import db
    start = datetime.combine(since, time(0), tzinfo=NY) - timedelta(hours=lookback_hours)
    end = datetime.combine(until, time(0), tzinfo=NY)
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")   # this transaction only, not the pooled conn
            cur.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            sql = ("SELECT id, symbol, timestamp, decision->>'model_action', "
                   "provenance->'trigger'->>'title', provenance->'trigger'->>'url', "
                   "provenance->'trigger'->>'source', "
                   "provenance->'trigger'->'story_dedup'->'story_cluster'->>'cluster_id' "
                   "FROM signals WHERE trading_env=%s AND provenance->'trigger'->>'path' = 'event' "
                   "AND signal NOT IN %s AND timestamp >= %s AND timestamp < %s")
            args = [env, db._NON_ANALYST_SIGNALS, start, end]
            if ticker:
                sql += " AND symbol = %s"
                args.append(ticker)
            cur.execute(sql + " ORDER BY timestamp", args)
            rows = [{"signal_id": i, "ticker": s, "timestamp": ts, "action": a, "title": t,
                     "url": u, "source": src, "cluster_id": c}
                    for i, s, ts, a, t, u, src, c in cur.fetchall()]
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db._put_conn(conn)
    return rows


def _git_head() -> str:
    try:
        out = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    today = datetime.now(NY).date()
    ap.add_argument("--since", default=today.isoformat())
    ap.add_argument("--until", help="ET date, exclusive (default: tomorrow)")
    ap.add_argument("--ticker")
    ap.add_argument("--env", default="live")
    ap.add_argument("--cosine", help="re-cluster offline at these cosine values (comma-separated)")
    ap.add_argument("--min-size", type=int, default=2, help="list clusters with at least this many verdicts")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    since = date.fromisoformat(a.since)
    until = date.fromisoformat(a.until) if a.until else today + timedelta(days=1)
    import config
    window = float(config.STORY_DEDUP_WINDOW_HOURS)
    rows = _fetch(since, until, a.env, a.ticker.upper() if a.ticker else None,
                  lookback_hours=window if a.cosine else 0.0)
    start = datetime.combine(since, time(0), tzinfo=NY)
    in_span = [r for r in rows if r["timestamp"] >= start]
    head = [f"# Story clusters ({a.env}) {since} to {until} (exclusive)"
            + (f", {a.ticker.upper()}" if a.ticker else ""), "",
            f"Code {_git_head()}. Event verdicts: {len(in_span)}. Facts only, no thresholds; "
            "titles not printed. OPEN/ADD and HOLD/WATCH are the model actions.", ""]
    parts = []
    if a.cosine:
        from agents import story_dedup as sd
        for x in [float(v) for v in a.cosine.split(",") if v.strip()]:
            # The window's earlier verdicts (before --since) are clustered
            # too, as the live record would see them, but only the span is shown.
            done = recluster(rows, x, window, sd._embed_titles, int(config.STORY_CLUSTER_MAX_PRIOR))
            parts.append(render(summarise([r for r in done if r["timestamp"] >= start]),
                                f"Re-clustered offline at cosine {x:g} "
                                f"({window:g} h window, {sd.STORY_CLUSTER_METHOD})", a.min_size))
    else:
        parts.append(render(summarise(in_span), "Recorded clusters (story_cluster.cluster_id)", a.min_size))
    text = "\n".join(head + parts)
    if a.out:
        with open(a.out, "w") as fh:
            fh.write(text)
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
