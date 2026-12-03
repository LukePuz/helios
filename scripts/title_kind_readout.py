"""Title-kind readout (roadmap 04eh): per ET day, how often the screener
passed rating-action and "why it's moving" titles, by kind and direction,
and its pass rate by title_tone. Facts only; engineering readout,
read-only; one trading_env (default live).

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/title_kind_readout.py [--since 2026-11-17] [--env live] [--all-items]

Rows: SCREENED_IN and SCREENED_OUT signal rows on an ET date from --since.
A row whose provenance carries title_kind uses that record ("recorded"; a
null record is a title of neither kind). A row without the key (before the
record shipped, or with it switched off) is classified from its stored
title (decision.title) with agents/title_kind.py, loaded from this
checkout's file ("derived").

"Passed" is the screener's own pass: SCREENED_IN without the held-negative
override (provenance.override), which sends a held name's screened-out item
on regardless. Overrides are counted apart. new_fact is the screen's
(the 7B's; null on a keyword-fallback screen).

By default only own-ticker items count in the kind table (provenance
title_names_ticker true: the title names the item's ticker or its
company); --all-items counts every item. The tone table counts every
screened item. One READ ONLY transaction, rolled back; port 6543 only."""
import argparse
import importlib.util
import os
import sys
from collections import defaultdict
from datetime import date

READ_PORT = 6543
_HERE = os.path.dirname(os.path.abspath(__file__))


def _load_title_kind():
    """agents/title_kind.py from this checkout, by path, so the readout runs
    before the module is on the live clone's path."""
    path = os.path.join(os.path.dirname(_HERE), "agents", "title_kind.py")
    spec = importlib.util.spec_from_file_location("title_kind_readout_tk", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _row_kind(has_key, rec, title, classify):
    """(record or None, how) for one row."""
    if has_key:
        return (rec if isinstance(rec, dict) and rec.get("title_kind") else None), "recorded"
    return classify(title), "derived"


def tally(rows, classify, all_items: bool = False) -> tuple[dict, dict]:
    """rows: (et_date, signal, override, new_fact, title_tone, names_ticker,
    has_key, record, title). Returns ({(date, kind, direction): counts},
    {(date, tone): counts})."""
    kinds: dict = defaultdict(lambda: defaultdict(int))
    tones: dict = defaultdict(lambda: defaultdict(int))
    for d, signal, override, new_fact, tone, names, has_key, rec, title in rows:
        overridden = override == "held_negative_or_rating"
        passed = signal == "SCREENED_IN" and not overridden
        t = tones[(d, tone or "unknown")]
        t["screens"] += 1
        t["passed"] += passed
        t["overridden"] += overridden
        tk, how = _row_kind(has_key, rec, title, classify)
        if tk is None:
            continue
        own = tk.get("names_ticker") if how == "recorded" else names
        if not all_items and own is not True:
            continue
        if how == "recorded":
            new_fact = tk.get("new_fact")
        c = kinds[(d, tk["title_kind"], tk.get("direction") or "-")]
        c["screens"] += 1
        c[how] += 1
        c["passed"] += passed
        c["overridden"] += overridden
        c["passed_new_fact"] += passed and new_fact is True
    return kinds, tones


def _pct(a, b):
    return f"{100 * a / b:.0f}%" if b else "-"


def readout(kinds: dict, tones: dict, all_items: bool = False) -> str:
    scope = "every item" if all_items else "own-ticker items (title names the ticker or company)"
    lines = [f"Kinds, {scope}:", "",
             "| ET date | kind | direction | screens | passed | pass rate | passed with new_fact "
             "| overridden | recorded | derived |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for (d, k, dr) in sorted(kinds):
        c = kinds[(d, k, dr)]
        lines.append(f"| {d} | {k} | {dr} | {c['screens']} | {c['passed']} "
                     f"| {_pct(c['passed'], c['screens'])} | {c['passed_new_fact']} "
                     f"| {c['overridden']} | {c['recorded']} | {c['derived']} |")
    lines += ["", "title_tone, every screened item:", "",
              "| ET date | title_tone | screens | passed | pass rate | overridden |",
              "|---|---|---|---|---|---|"]
    for (d, tone) in sorted(tones):
        c = tones[(d, tone)]
        lines.append(f"| {d} | {tone} | {c['screens']} | {c['passed']} "
                     f"| {_pct(c['passed'], c['screens'])} | {c['overridden']} |")
    lines += ["", "Passed: the screener's own pass (SCREENED_IN without the held-negative "
                  "override). Record only; a keyword backstop on these kinds is Luke's."]
    return "\n".join(lines)


def _fetch(since: date, env: str):
    sys.path.append(os.path.dirname(_HERE))   # after PYTHONPATH
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 30000")
            cur.execute(
                "SELECT (timestamp AT TIME ZONE 'America/New_York')::date, signal, "
                "provenance->>'override', provenance->'new_fact', provenance->>'title_tone', "
                "provenance->'title_names_ticker', provenance ? 'title_kind', "
                "provenance->'title_kind', decision->>'title' FROM signals "
                "WHERE trading_env = %s AND (timestamp AT TIME ZONE 'America/New_York')::date >= %s "
                "AND signal IN ('SCREENED_IN', 'SCREENED_OUT') ORDER BY timestamp",
                (env, since.isoformat()))
            return [(str(d), s, o, nf, t, nt, bool(k), r, ti)
                    for d, s, o, nf, t, nt, k, r, ti in cur.fetchall()]
    finally:
        conn.rollback()
        db._put_conn(conn)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--since", default="2026-11-17", type=date.fromisoformat)
    ap.add_argument("--env", default="live")
    ap.add_argument("--all-items", action="store_true")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != str(READ_PORT):
        print(f"run with SUPABASE_PORT={READ_PORT} (the transaction pooler)", file=sys.stderr)
        return 2
    rows = _fetch(a.since, a.env)
    tk = _load_title_kind()
    print(f"Title-kind readout, {a.env}, ET dates from {a.since}\n")
    print(readout(*tally(rows, tk.classify, a.all_items), all_items=a.all_items))
    return 0


if __name__ == "__main__":
    sys.exit(main())
