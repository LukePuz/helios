"""scripts/batch_verify.py's first-exercise register (audit 2026-11-26-0056
#1; the 1135 member from audit 2026-11-26-0256 #1): batch loads from the
clone's git, per-member log and DB signals since each load, the statuses,
the readout text, and that it only reads."""
import importlib.util
import inspect
import os
import re
import sys
from datetime import datetime, timezone

import pytest

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "scripts", "batch_verify.py")
_spec = importlib.util.spec_from_file_location("batch_verify_register", _PATH)
bv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bv)

NY = bv.NY
L1126 = datetime(2026, 11, 26, 5, 0, tzinfo=NY)
L1127 = datetime(2026, 11, 27, 5, 0, tzinfo=NY)
L1135 = datetime(2026, 11, 30, 5, 0, tzinfo=NY)


def _ts(dt):
    return str(int(dt.timestamp()))


# ------------------------------------------------------------ loads from git

def _fake_git(merges, contains, tag_times):
    def git(root, *args):
        if args[:2] == ("log", "--merges"):
            return [f"{sha} {_ts(t)} {subj}" for sha, t, subj in merges]
        if args[:2] == ("tag", "-l"):
            return contains.get(args[-1], [])
        if args[:3] == ("log", "-1", "--format=%ct"):
            return [_ts(tag_times[args[-1]])]
        raise AssertionError(args)
    return git


def test_loads_from_the_merge_and_the_earliest_deploy_tag():
    merges = [   # newest first, as git log prints them
        ("m28", datetime(2026, 11, 27, 19, 10, tzinfo=NY), "Merge batch-1128: trim fresh check"),
        ("m27b", datetime(2026, 11, 27, 11, 50, tzinfo=NY), "Merge batch-1127: a second merge"),
        ("m27", datetime(2026, 11, 26, 19, 20, tzinfo=NY), "Merge batch-1127: permId, fill time"),
        ("x", datetime(2026, 11, 26, 1, 0, tzinfo=NY), "Merge commit '74e6e85' into HEAD"),
        ("m26", datetime(2026, 11, 25, 19, 5, tzinfo=NY), "Merge batch-1126: re-protect"),
        ("m25", datetime(2026, 11, 24, 19, 9, tzinfo=NY), "Merge batch-1125: not in the register"),
    ]
    contains = {"m26": ["deploy-2026-11-27", "deploy-2026-11-26", "other-tag"],
                "m27": ["deploy-2026-11-27b"], "m28": []}
    tag_times = {"deploy-2026-11-26": datetime(2026, 11, 25, 19, 5, tzinfo=NY),
                 "deploy-2026-11-27b": datetime(2026, 11, 27, 12, 0, tzinfo=NY)}
    loads = bv.register_loads("/clone", _fake_git(merges, contains, tag_times))
    assert set(loads) == {"1126", "1127", "1128"}
    assert loads["1126"] == {"at": L1126, "tag": "deploy-2026-11-26",
                             "basis": "deploy tag deploy-2026-11-26"}
    # an intraday deploy: the tagged commit is later than 05:00 on the tag's date
    assert loads["1127"]["at"] == datetime(2026, 11, 27, 12, 0, tzinfo=NY)
    assert loads["1128"] == {"at": datetime(2026, 11, 27, 19, 10, tzinfo=NY), "tag": None,
                             "basis": "merge commit time (no deploy tag)"}


def test_a_git_failure_is_an_error_and_nothing_is_loaded():
    def broken(root, *args):
        raise OSError("no git")
    assert bv.register_loads("/clone", broken) == {"error": "OSError"}
    reg = bv.run_register("/clone", "/logs", "live", git=broken,
                          log_reader=lambda *a: pytest.fail("read logs"),
                          db_reader=lambda *a: pytest.fail("read db"))
    assert {r["status"] for r in reg["rows"]} == {"NOT LOADED"}
    assert "Loads not read (git: OSError)" in bv.register_text(reg, "/clone")


# ------------------------------------------------------------ the register table

def test_the_register_lists_the_audit_members_with_valid_signals():
    assert bv.REGISTER_BATCHES == ("1126", "1127", "1128", "1131", "1132", "1133", "1134", "1135")
    assert len(bv.REGISTER) == 15
    for batch, member, what, signals, note in bv.REGISTER:
        assert signals and what, member
        for sig in signals:
            if sig[0] == "log":
                re.compile(sig[2])
            else:
                assert sig[0] in ("db", "watch") and sig[2] in bv.REGISTER_SQL, sig


@pytest.mark.parametrize("member,line", [
    ("re-protect plan", "[AMD] reconcile: queued re-protect: the stops cover the remaining shares"),
    ("part-filled cancel", "[AMD] reconcile: queued re-protect: 1 old stop(s) FILLED during the cancel"),
    ("permId match", "[AMD] Late fill found for order 123: 5 @ 1.0"),
    ("permId match", "[AMD] reconcile: flat after a part-filled EXIT whose remainder was cancelled"),
    ("fill-record wait", "fill records still short of the filled count after 2s: 1 of 2 (orderId=1)"),
    ("fill-time stamp", "column fill_time_complete is missing (migration pending); skipped"),
    ("fill-time stamp", "fill_time_complete stamp for order row 77 failed: timeout"),
    ("add-stale-guard", "[AMD] ADD check: reads show 5 after a 5-share fill, but the old stop is working"),
    ("reconcile-trim-fresh-check shadow", "[AMD] trim fresh shadow check failed: boom"),
    ("stop-record-strict", "[AMD] entry: stop 9 is placed at the broker but the record write failed"),
    ("stop-writer-connect-retry",
     "upsert_position_stop: transient connect error, retrying in 0.5s: could not translate host name"),
    ("publish_bounded in execute_approved's finally (row 4)",
     "[AMD] stale sizing Yahoo shadow not queued: timeout"),
    ("live stale-quote publish (row 4)", "[AMD] quote fallback shadow not queued: refused"),
    ("deferred fill stamp (rows 1-2)", "deferred fill stamp skipped: filled_qty moved (order row 77)"),
])
def test_each_log_pattern_matches_the_code_line(member, line):
    sigs = [s for m in bv.REGISTER if m[1] == member for s in m[3] if s[0] == "log"]
    assert any(re.search(s[2], line) for s in sigs), (member, line)


def test_a_retry_line_from_another_writer_is_not_the_stop_writers():
    sig = [s for m in bv.REGISTER if m[1] == "stop-writer-connect-retry" for s in m[3]
           if s[0] == "log"][0]
    assert not re.search(sig[2], "log_signal: transient connect error, retrying in 0.5s: x")
    assert not re.search(sig[2], "claim_and_log_trade: transient connect error, retrying in 1.5s: x")


# ------------------------------------------------------------ log hits

def _line(ts, msg):
    return f"[{ts},123: WARNING/ForkPoolWorker-1] {msg}\n"


def test_log_hits_count_lines_since_each_load(tmp_path):
    rx = r"reconcile: (?:late|queued) re-protect: "
    (tmp_path / "celery_worker.log").write_text(
        _line("2026-11-26 04:59:59", "[A] reconcile: late re-protect: before the load")
        + _line("2026-11-26 09:31:00", "[A] reconcile: late re-protect: done")
        + "Traceback: reconcile: late re-protect: no timestamp\n"
        + _line("2026-11-27 10:00:00", "[B] reconcile: queued re-protect: placed")
        + _line("2026-11-27 10:01:00", "unrelated line"))
    hits = bv.register_log_hits(str(tmp_path), {(rx, L1126), (rx, L1127)})
    assert hits[(rx, L1126)] == {"n": 2, "first": datetime(2026, 11, 26, 9, 31, tzinfo=NY)}
    assert hits[(rx, L1127)] == {"n": 1, "first": datetime(2026, 11, 27, 10, 0, tzinfo=NY)}


def test_log_hits_read_a_rotated_file_only_when_written_after_the_load(tmp_path, monkeypatch):
    rx = "FILLED during the cancel"
    (tmp_path / "celery_worker.log").write_text("")
    new = tmp_path / "celery_worker.log.1"
    new.write_text(_line("2026-11-26 10:00:00", rx))
    os.utime(new, (L1126.timestamp() + 3600, L1126.timestamp() + 3600))
    (tmp_path / "celery_orders_worker.log").write_text("")
    old = tmp_path / "celery_orders_worker.log.1"
    old.write_text(_line("2026-11-26 10:00:00", rx))
    os.utime(old, (L1126.timestamp() - 3600, L1126.timestamp() - 3600))
    for name in ("db_write_spill.jsonl", "telegram_outbox.jsonl", "helios_other.log"):
        (tmp_path / name).write_text(_line("2026-11-26 10:00:00", rx))
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: opened.append(str(p)) or real_open(p, *a, **k))
    hits = bv.register_log_hits(str(tmp_path), {(rx, L1126)})
    assert hits[(rx, L1126)]["n"] == 1
    names = sorted(os.path.basename(p) for p in opened)
    assert names == ["celery_orders_worker.log", "celery_worker.log", "celery_worker.log.1"]


def test_log_hits_with_nothing_wanted_open_nothing(tmp_path):
    assert bv.register_log_hits(str(tmp_path / "missing"), set()) == {}


# ------------------------------------------------------------ DB counts

class _Cur:
    def __init__(self, fail_kinds=()):
        self.sql, self.fail = [], fail_kinds

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        if any(sql == bv.REGISTER_SQL[k] for k in self.fail):
            raise RuntimeError("UndefinedColumn")

    def fetchone(self):
        return (3, datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc))


class _Conn:
    def __init__(self, cur):
        self.cur, self.rolled = cur, 0

    def cursor(self):
        return self.cur

    def rollback(self):
        self.rolled += 1


def test_db_counts_are_bounded_read_only_and_isolated(monkeypatch):
    import db
    cur = _Cur(fail_kinds=("orders_stamp",))
    conn = _Conn(cur)
    put = []
    monkeypatch.setattr(db, "_get_conn", lambda: conn)
    monkeypatch.setattr(db, "_put_conn", lambda c: put.append(c))
    wanted = {("orders_stamp", None, L1127), ("stage", "stale_sizing_drift", L1127),
              ("stage_key", ("add_stale_record", "old_stop_state"), L1127)}
    out = bv.register_db_hits(wanted, "live")
    assert cur.sql[0][0] == "SET TRANSACTION READ ONLY"
    assert cur.sql[1] == ("SET LOCAL statement_timeout = %s", (5000,))
    assert out[("orders_stamp", None, L1127)] == {"error": "RuntimeError"}
    first = datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)
    assert out[("stage", "stale_sizing_drift", L1127)] == {"n": 3, "first": first}
    assert out[("stage_key", ("add_stale_record", "old_stop_state"), L1127)]["n"] == 3
    stmts = [s for s, _ in cur.sql]
    assert stmts.count("SAVEPOINT register_count") == 3
    assert stmts.count("ROLLBACK TO SAVEPOINT register_count") == 1
    assert stmts.count("RELEASE SAVEPOINT register_count") == 2
    key_params = [p for s, p in cur.sql if s == bv.REGISTER_SQL["stage_key"]][0]
    assert (key_params["stage"], key_params["key"], key_params["env"]) == \
        ("add_stale_record", "old_stop_state", "live")
    assert conn.rolled == 1 and put == [conn]


def test_db_counts_roll_back_and_return_the_conn_when_the_setup_fails(monkeypatch):
    import db

    class _Bad(_Cur):
        def execute(self, sql, params=None):
            raise RuntimeError("down")
    conn = _Conn(_Bad())
    put = []
    monkeypatch.setattr(db, "_get_conn", lambda: conn)
    monkeypatch.setattr(db, "_put_conn", lambda c: put.append(c))
    with pytest.raises(RuntimeError):
        bv.register_db_hits({("stop_rows", None, L1127)}, "live")
    assert conn.rolled == 1 and put == [conn]


def test_the_register_only_reads():
    src = inspect.getsource(bv.register_db_hits) + "".join(bv.REGISTER_SQL.values())
    assert "SET TRANSACTION READ ONLY" in src and "conn.rollback()" in src
    assert "commit" not in src.lower()
    for word in ("INSERT", "UPDATE ", "DELETE", "TRUNCATE", "ALTER", "DROP"):
        assert word not in src.upper(), word
    for sql in bv.REGISTER_SQL.values():
        assert sql.startswith("SELECT count(*), min(")


# ------------------------------------------------------------ statuses and text

def _loads(*batches):
    at = {"1126": L1126, "1127": L1127, "1135": L1135}
    return {b: {"at": at[b], "tag": f"deploy-{b}", "basis": f"deploy tag deploy-{b}"} for b in batches}


def test_statuses_fired_unexercised_unread_and_not_loaded():
    loads = _loads("1126", "1127")
    t1, t2 = datetime(2026, 11, 27, 10, 0, tzinfo=NY), datetime(2026, 11, 27, 9, 40, tzinfo=NY)
    log_hits = {(r"reconcile: (?:late|queued) re-protect: ", L1126): {"n": 2, "first": t1},
                (r"FILLED during the cancel|shares FILLED before it", L1126): {"n": 0, "first": None}}
    db_hits = {("orders_stamp", None, L1127): {"n": 1, "first": t2},
               ("exit_stamp", None, L1127): {"error": "UndefinedColumn"},
               ("stage_key", ("stale_record_at_entry", "entry_record_basis"), L1127):
                   {"error": "QueryCanceled"}}
    rows = {r["member"]: r for r in bv.register_rows(loads, log_hits, db_hits)}
    assert rows["re-protect plan"]["status"] == "FIRED" and rows["re-protect plan"]["first"] == t1
    assert rows["part-filled cancel"]["status"] == "UNEXERCISED"
    stamp = rows["fill-time stamp"]
    assert stamp["status"] == "FIRED" and stamp["first"] == t2
    assert [s.get("error") for s in stamp["signals"]] == [None, "UndefinedColumn", "not read"]
    assert rows["stale-record-basis broker reads"]["status"] == "UNREAD"
    assert rows["stop-record-strict"]["status"] == "NOT LOADED"


def test_nothing_merged_reads_nothing():
    reg = bv.run_register("/clone", "/logs", "live", git=lambda *a: [],
                          log_reader=lambda *a: pytest.fail("read logs"),
                          db_reader=lambda *a: pytest.fail("read db"))
    assert reg["loads"] == {} and {r["status"] for r in reg["rows"]} == {"NOT LOADED"}


def test_run_register_reads_only_loaded_batches_from_their_own_load(monkeypatch):
    monkeypatch.setattr(bv, "register_loads", lambda root, git: _loads("1126", "1127"))
    seen = {}

    def logs(log_dir, wanted):
        seen["logs"] = wanted
        return {k: {"n": 0, "first": None} for k in wanted}

    def dbs(wanted, env):
        seen["db"], seen["env"] = wanted, env
        return {k: {"n": 1 if k[0] == "market_fills" else 0, "first": None} for k in wanted}
    reg = bv.run_register("/clone", "/logs", "live", log_reader=logs, db_reader=dbs)
    assert {s for _, s in seen["logs"]} == {L1126, L1127}
    assert all(since == L1127 for kind, _a, since in seen["db"] if kind != "market_fills")
    assert {("market_fills", None, L1126), ("market_fills", None, L1127)} <= seen["db"]
    assert seen["env"] == "live"
    assert reg["fills"] == {"1126": {"n": 1, "first": None}, "1127": {"n": 1, "first": None}}
    statuses = {r["batch"]: r["status"] for r in reg["rows"]}
    assert statuses["1126"] == "UNEXERCISED" and statuses["1128"] == "NOT LOADED"
    prelog = [r for r in reg["rows"] if r["member"] == "prelog-no-wait"][0]
    assert prelog["status"] == "NOT LOADED"


def test_readers_that_raise_leave_members_unread_and_never_raise(monkeypatch):
    monkeypatch.setattr(bv, "register_loads", lambda root, git: _loads("1126", "1127"))

    def boom(*a):
        raise RuntimeError("x")
    reg = bv.run_register("/clone", "/logs", "live", log_reader=boom, db_reader=boom)
    loaded = [r for r in reg["rows"] if r["status"] != "NOT LOADED"]
    assert loaded and {r["status"] for r in loaded} == {"UNREAD"}
    assert reg["fills"]["1126"] == {"error": "RuntimeError"}
    text = bv.register_text(reg, "/clone")
    assert "| 1126 | 11-26 05:00 | deploy tag deploy-1126 | not read (RuntimeError) |" in text


def test_the_text_counts_and_marks_a_load_not_reached(monkeypatch):
    monkeypatch.setattr(bv, "register_loads", lambda root, git: _loads("1126", "1127"))
    t = datetime(2026, 11, 27, 10, 0, tzinfo=NY)

    def logs(log_dir, wanted):
        return {k: {"n": 3 if "re-protect" in k[0] else 0, "first": t if "re-protect" in k[0] else None}
                for k in wanted}

    def dbs(wanted, env):
        return {k: {"n": 0, "first": None} for k in wanted}
    reg = bv.run_register("/clone", "/logs", "live", log_reader=logs, db_reader=dbs)
    text = bv.register_text(reg, "/clone", now=datetime(2026, 11, 26, 6, 0, tzinfo=NY))
    assert "| 1126 | 11-26 05:00 | deploy tag deploy-1126 | 0 (first -) |" in text
    assert "| 1127 | 11-27 05:00 (not reached yet) |" in text
    assert "| 1126 | re-protect plan | FIRED | 11-27 10:00 | re-protect decision: 3 lines |" in text
    assert "| 1128 | reconcile-trim-fresh-check shadow | NOT LOADED | - | - |" in text
    assert "Loaded members fired: 1 of 7 (14%); unexercised 6; unread 0; not loaded 8." in text
    assert "Every loaded member has fired once" not in text
    assert "$" not in text


def test_every_loaded_member_fired_is_said(monkeypatch):
    monkeypatch.setattr(bv, "register_loads", lambda root, git: _loads("1126"))
    t = datetime(2026, 11, 27, 10, 0, tzinfo=NY)
    reg = bv.run_register("/clone", "/logs", "live",
                          log_reader=lambda d, w: {k: {"n": 1, "first": t} for k in w},
                          db_reader=lambda w, e: {k: {"n": 0, "first": None} for k in w})
    assert "Loaded members fired: 2 of 2 (100%)" in bv.register_text(reg, "/clone")
    assert "Every loaded member has fired once." in bv.register_text(reg, "/clone")


# ------------------------------------------------------------ main

def test_register_only_prints_the_register_and_exits_0(monkeypatch, tmp_path, capsys):
    calls = {}

    def fake_run(clone, log_dir, env):
        calls.update(clone=clone, log_dir=log_dir, env=env)
        return {"loads": {}, "rows": bv.register_rows({}, {}, {}), "fills": {}}
    monkeypatch.setattr(bv, "run_register", fake_run)
    monkeypatch.setattr(bv, "_fetch", lambda *a: pytest.fail("the full check ran"))
    monkeypatch.setattr(sys, "argv", ["batch_verify.py", "--register-only", "--clone", str(tmp_path)])
    before = list(sys.path)
    try:
        with pytest.raises(SystemExit) as ex:
            bv.main()
    finally:
        sys.path[:] = before
    assert ex.value.code == 0
    assert calls["clone"] == str(tmp_path) and calls["log_dir"] == str(tmp_path / "logs")
    out = capsys.readouterr().out
    assert out.startswith("# First-exercise register")
    assert "| 1134 | live stale-quote publish (row 4) | NOT LOADED |" in out


def test_main_appends_the_register_and_keeps_the_exit_rule():
    src = inspect.getsource(bv.main)
    assert "_git_head(clone), now, unmatched) + register" in src
    assert 'sys.exit(1 if any(c["status"] == "FAIL" for c in checks) else 0)' in src
    assert "_log_lines(log_dir)" in src


def test_a_register_failure_is_one_line(monkeypatch, capsys):
    monkeypatch.setattr(bv, "run_register", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(sys, "argv", ["batch_verify.py", "--register-only"])
    with pytest.raises(SystemExit) as ex:
        bv.main()
    assert ex.value.code == 0
    assert capsys.readouterr().out == "# First-exercise register\n\nNot run: RuntimeError.\n"


# ------------------------------------------------------------ 1135 row 1: the deferred stamp

def test_the_unstamped_query_counts_market_buy_fills_with_no_stamp():
    sql = bv.REGISTER_SQL["unstamped_market_fills"]
    for part in ("FROM orders", "trading_env = %(env)s", "COALESCE(filled_at, created_at) >= %(since)s",
                 "order_type = 'MARKET'", "side = 'BUY'", "status IN ('filled', 'partial')",
                 "fill_time_complete IS NULL"):
        assert part in sql, part


def test_the_log_pattern_matches_the_db_line():
    """The guarded-skip pattern matches the line db.write_deferred_fill_stamp writes."""
    import db
    src = inspect.getsource(db.write_deferred_fill_stamp)
    line = re.search(r'logging\.info\(f"([^"]+)"\)', src).group(1).replace("{order_id}", "77")
    sig = [s for m in bv.REGISTER if m[0] == "1135" for s in m[3] if s[0] == "log"][0]
    assert re.search(sig[2], line)


def _row_1135(db_hits, log_n=0):
    loads = _loads("1135")
    log_hits = {(s[2], L1135): {"n": log_n, "first": None}
                for m in bv.REGISTER if m[0] == "1135" for s in m[3] if s[0] == "log"}
    return [r for r in bv.register_rows(loads, log_hits, db_hits) if r["batch"] == "1135"][0]


def test_unstamped_fills_are_shown_but_are_not_a_firing():
    t = datetime(2026, 11, 30, 9, 45, tzinfo=NY)
    row = _row_1135({("orders_stamp", None, L1135): {"n": 0, "first": None},
                     ("unstamped_market_fills", None, L1135): {"n": 2, "first": t}})
    assert row["status"] == "UNEXERCISED" and row["first"] is None
    assert [(s["kind"], s["n"]) for s in row["signals"]] == [("db", 0), ("log", 0), ("watch", 2)]
    row = _row_1135({("orders_stamp", None, L1135): {"n": 3, "first": t},
                     ("unstamped_market_fills", None, L1135): {"n": 1, "first": None}})
    assert row["status"] == "FIRED" and row["first"] == t


def test_a_watch_read_alone_leaves_the_member_unread():
    row = _row_1135({("orders_stamp", None, L1135): {"error": "QueryCanceled"},
                     ("unstamped_market_fills", None, L1135): {"n": 0, "first": None}})
    row_log = [s for s in row["signals"] if s["kind"] == "log"][0]
    assert row_log["n"] == 0                     # the log read: UNEXERCISED, not UNREAD
    assert row["status"] == "UNEXERCISED"
    loads = _loads("1135")
    rows = bv.register_rows(loads, {}, {("unstamped_market_fills", None, L1135): {"n": 4, "first": None}})
    assert [r for r in rows if r["batch"] == "1135"][0]["status"] == "UNREAD"


def test_run_register_reads_the_watch_count_from_the_load(monkeypatch):
    monkeypatch.setattr(bv, "register_loads", lambda root, git: _loads("1135"))
    seen = {}

    def dbs(wanted, env):
        seen["db"] = wanted
        return {k: {"n": 2 if k[0] == "unstamped_market_fills" else 0, "first": None} for k in wanted}
    reg = bv.run_register("/clone", "/logs", "live",
                          log_reader=lambda d, w: {k: {"n": 0, "first": None} for k in w},
                          db_reader=dbs)
    assert ("unstamped_market_fills", None, L1135) in seen["db"]
    text = bv.register_text(reg, "/clone")
    assert ("| 1135 | deferred fill stamp (rows 1-2) | UNEXERCISED | - | orders stamped: 0 rows; "
            "guarded skip: 0 lines; market BUY fills with no stamp (watch): 2 rows |") in text
    assert "batches 1126-1135" in text
