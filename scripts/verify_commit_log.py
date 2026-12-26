"""Check the hash-commitment log (agents/commit_log.py). Standard library
only, and nothing is imported from the bot, so anyone holding the files can
run it and read exactly what is checked. Prints counts, never contents.

  python3 scripts/verify_commit_log.py [ROOT]          default ~/helios-private/commitlog
  python3 scripts/verify_commit_log.py --public FILE   only the public log
  ... --db                                             also compare with the bot's database
                                                       (needs the bot's environment, SUPABASE_PORT=6543)

Public log (public/log.jsonl), one JSON line per verdict:
  chain     "h" of each line is the SHA-256 of the previous line's exact bytes,
            its newline included; the first line's is 64 zeros. Changing or
            removing any earlier line breaks every check after it.
  sequence  "seq" starts at 1 and rises by exactly 1 over the lines that parse.
  time      "t" never goes backwards by more than MAX_BACKSTEP_S seconds.
Private records (records/*.jsonl):
  opening   SHA-256("helios-commit-v1\\n" + salt + canonical_json) equals the
            "commitment", which is the public line's "p"; the inputs manifest
            inside it hashes to that line's "i".
  pairing   every public line has its private record. A private record with no
            public line is a write cut short by a crash (reported, not a failure).
Archive (raw/): every file's name is the SHA-256 of its bytes, and every
  input segment a record names is there.
Database (--db): every logged verdict's row still holds the action, conviction
  and prompt hash that were committed; rows of the same period with no record
  are counted.

What a pass shows: these lines were written in this order and not edited
since. It does not by itself show when: that takes a copy of the latest line
held by someone else at the time. Exit 0 pass, 1 failure, 2 nothing to check.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_ROOT = "~/helios-private/commitlog"
DOMAIN = b"helios-commit-v1\n"
MAX_BACKSTEP_S = 5
VERDICTS = ("OPEN", "ADD", "HOLD", "WATCH", "PASS", "TRIM", "EXIT")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def check_public(data: bytes) -> tuple[dict, dict[int, dict]]:
    """(result, {seq: line}). result["bad"]: [(line number, what)]."""
    bad, lines, prev, last_seq, last_t = [], {}, None, 0, None
    physical = data.split(b"\n")
    if physical[-1]:
        bad.append((len(physical), "the last line has no newline"))
    n = 0
    for n, body in enumerate(physical[:-1], 1):
        try:
            x = json.loads(body)
            seq, h, t = int(x["seq"]), x["h"], datetime.strptime(x["t"], "%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, KeyError, TypeError):
            bad.append((n, "does not parse"))
            prev = body + b"\n"
            continue
        if h != (sha(prev) if prev is not None else "0" * 64):
            bad.append((n, "chain broken"))
        if seq != last_seq + 1:
            bad.append((n, f"seq {seq} after {last_seq}"))
        if last_t is not None and (last_t - t).total_seconds() > MAX_BACKSTEP_S:
            bad.append((n, "time goes backwards"))
        lines[seq], last_seq, last_t, prev = x, seq, t, body + b"\n"
    return {"lines": n, "first": lines[min(lines)]["t"] if lines else None,
            "last": lines[max(lines)]["t"] if lines else None,
            "head": sha(prev) if prev else None, "bad": bad}, lines


def manifest_bytes(canonical: str) -> bytes:
    """The inputs manifest exactly as written inside the record: the first
    "inputs_manifest" (keys are sorted, and only hashes and a time come before it)."""
    key = '"inputs_manifest":'
    start = canonical.index(key) + len(key)
    _, end = json.JSONDecoder().raw_decode(canonical, start)
    return canonical[start:end].encode("utf-8")


def check_records(files, public: dict[int, dict]) -> tuple[dict, list[dict]]:
    """(result, the opened records that match a public line)."""
    by_p = {x["p"]: x for x in public.values()}
    bad, seen, orphans, opened, n = [], set(), 0, [], 0
    for f in files:
        for i, text in enumerate(Path(f).read_text(encoding="utf-8").splitlines(), 1):
            n += 1
            where = f"{Path(f).name}:{i}"
            try:
                r = json.loads(text)
                body = r["canonical_json"].encode("utf-8")
                rec = json.loads(body)
                if sha(DOMAIN + bytes.fromhex(r["salt"]) + body) != r["commitment"]:
                    bad.append((where, "commitment does not open"))
                    continue
            except (ValueError, KeyError, TypeError):
                bad.append((where, "does not parse"))
                continue
            line = by_p.get(r["commitment"])
            if line is None:
                orphans += 1
                continue
            if sha(manifest_bytes(r["canonical_json"])) != line["i"]:
                bad.append((where, "inputs manifest differs"))
            seen.add(r["commitment"])
            opened.append(rec)
    missing = [x["seq"] for p, x in by_p.items() if p not in seen]
    bad += [(f"seq {s}", "no private record") for s in sorted(missing)]
    return {"records": n, "orphans": orphans, "bad": bad}, opened


def check_raw(raw: Path, opened: list[dict]) -> dict:
    files = [p for p in raw.rglob("*") if p.is_file()] if raw.is_dir() else []
    bad = [(p.name[:12], "content does not match its name") for p in files if sha(p.read_bytes()) != p.name]
    have = {p.name for p in files}
    want = {e["raw_sha256"] for r in opened for e in r["inputs_manifest"] if e.get("raw_sha256")}
    bad += [(s[:12], "input segment missing") for s in sorted(want - have)]
    return {"files": len(files), "bad": bad}


def check_rows(opened: list[dict], rows) -> dict:
    """rows: [(id, signal, conviction 0-10 or None, prompt_sha)]."""
    by_id = {r[0]: r for r in rows}
    bad, compared, linked = [], 0, set()
    for rec in opened:
        j, v = rec.get("join") or {}, rec.get("verdict") or {}
        sid = j.get("signal_id")
        if sid is None or j.get("status") != "verdict":
            continue
        linked.add(sid)
        row = by_id.get(sid)
        if row is None:
            bad.append((f"signal {sid}", "row gone"))
            continue
        compared += 1
        conviction = float(v["conviction"]) if v.get("conviction") is not None else None
        if v.get("action") != row[1]:
            bad.append((f"signal {sid}", "action differs"))
        if conviction is not None and row[2] is not None and abs(conviction - row[2]) > 0.05:
            bad.append((f"signal {sid}", "conviction differs"))
        if j.get("prompt_sha") != row[3]:
            bad.append((f"signal {sid}", "prompt hash differs"))
    return {"compared": compared, "rows_without_record": sum(1 for r in rows if r[0] not in linked), "bad": bad}


def _fetch_rows(first: str):
    if os.getenv("SUPABASE_PORT") != "6543":
        sys.exit("--db needs SUPABASE_PORT=6543 (the transaction pooler)")
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from dotenv import load_dotenv
    load_dotenv(os.path.join(sys.path[0], ".env"))
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 20000")
            cur.execute("SELECT id, signal, confidence * 10, provenance->>'prompt_sha' FROM signals "
                        "WHERE timestamp >= %s::timestamptz - interval '1 minute' AND signal IN %s "
                        "AND prompt IS NOT NULL ORDER BY id", (first, VERDICTS))
            rows = [(i, s, float(c) if c is not None else None, p) for i, s, c, p in cur.fetchall()]
        conn.rollback()
        return rows
    finally:
        db._put_conn(conn)


def _show(name: str, res: dict, facts: str) -> bool:
    print(f"{name:<9} {'OK  ' if not res['bad'] else 'FAIL'} {facts}")
    for where, what in res["bad"][:10]:
        print(f"            {where}: {what}")
    if len(res["bad"]) > 10:
        print(f"            and {len(res['bad']) - 10} more")
    return not res["bad"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("root", nargs="?", default=DEFAULT_ROOT)
    ap.add_argument("--public", help="check only this public log file")
    ap.add_argument("--db", action="store_true")
    a = ap.parse_args(argv)
    root = Path(os.path.expanduser(a.root))
    path = Path(a.public) if a.public else root / "public" / "log.jsonl"
    if not path.is_file() or not path.stat().st_size:
        print(f"no log at {path}")
        return 2
    pub, lines = check_public(path.read_bytes())
    ok = _show("public", pub, f"{pub['lines']} lines, {pub['first']} to {pub['last']}")
    print(f"          head {pub['head']}")
    if not a.public:
        rec, opened = check_records(sorted((root / "records").glob("*.jsonl")), lines)
        ok &= _show("records", rec, f"{rec['records']} records, {rec['orphans']} without a public line")
        raw = check_raw(root / "raw", opened)
        ok &= _show("archive", raw, f"{raw['files']} files")
        if a.db:
            rows = check_rows(opened, _fetch_rows(pub["first"]))
            ok &= _show("database", rows, f"{rows['compared']} verdicts compared, "
                                          f"{rows['rows_without_record']} rows without a record")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
