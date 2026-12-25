"""agents/commit_log.py: record-only salted hash-commitment log."""
import hashlib
import json
import os
import stat
import sys
import time

import pytest

import config
from agents import commit_log as cl


@pytest.fixture
def on(tmp_path, monkeypatch):
    root = tmp_path / "private" / "commitlog"
    monkeypatch.setattr(config, "HASH_COMMIT_LOG_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "HASH_COMMIT_LOG_DIR", str(root), raising=False)
    return root


PROMPT = ("intro text\n=== SITUATION BRIEF ===\nbrief body\n=== EVENT CONTENT ===\nheadline text\n"
          "=== CURRENT PORTFOLIO ===\nAAPL 100 shares\n"
          "=== RELEVANT HISTORICAL CONTEXT (from memory) ===\n[NEWS | score=0.9 | 2026-01-01]\nx\n"
          "=== CURRENT MACRO ENVIRONMENT ===\nstill memory\n"
          "=== RELATED SYMBOLS IN WATCHLIST ===\nMSFT\ntail\n")
RESULT = {"ticker": "ZZZQ", "action": "OPEN", "conviction": 8, "udr": 2.5,
          "expected_return_pct": 12.34, "reasoning": "R",
          "provenance": {"prompt_template_full_sha": "abcdef012345", "code_sha": "c0de",
                      "signal_id": 77, "prompt_sha": "pp1234567890"}}
TRIGGER = {"path": "event", "source": "sec", "url": "http://x/y", "title": "T",
           "published_at": "2026-12-05T14:00:00Z"}


def _job(result=RESULT):
    return {"result": json.loads(json.dumps(result)), "trigger": TRIGGER, "prompt": PROMPT,
            "queued_at": "2026-12-05T14:31:07Z"}


# ---------------------------------------------------------------- canonical

def test_canonical_vectors():
    assert cl.canonical_json({"b": 1, "a": [True, None, "x"]}) == b'{"a":[true,null,"x"],"b":1}'
    # NFC: e + combining acute -> single code point
    assert cl.canonical_json({"k": "é"}) == '{"k":"é"}'.encode("utf-8")
    # floats become fixed-decimal strings, half-even
    assert cl.canonical_json({"f": 0.62}) == b'{"f":"0.620000"}'
    assert cl.canonical_json({"f": 0.0000125}) == b'{"f":"0.000012"}'
    assert cl.canonical_json({"big": 12345678901234567890}) == b'{"big":12345678901234567890}'
    # raw unicode, DEL and "/" unescaped; controls and quote/backslash escaped
    assert cl.canonical_json("\U0001F600/\x7f") == '"\U0001F600/\x7f"'.encode("utf-8")
    assert cl.canonical_json("a\"b\\c\n\x01") == b'"a\\"b\\\\c\\n\\u0001"'


def test_canonical_key_order_independent():
    a = cl.canonical_json({"x": 1, "y": {"b": 1, "a": 2}})
    b = cl.canonical_json({"y": {"a": 2, "b": 1}, "x": 1})
    assert a == b


def test_canonical_refuses_nan_and_surrogate():
    with pytest.raises(ValueError):
        cl.canonical_json({"a": float("nan")})
    with pytest.raises(ValueError):
        cl.canonical_json({"a": float("inf")})
    with pytest.raises(ValueError):
        cl.canonical_json({"a": "\ud800"})


BRIEF = (
    "=== PORTFOLIO PHILOSOPHY (excerpt) ===\nphil\n\n=== CANDIDATE DETAILS ===\nTicker: AMD\n\n"
    "=== SITUATION BRIEF ===\nTicker: AMD\n\n=== EVENT CONTENT ===\nTitle: x\n"
    "=== ACCOUNT STATE ===\nfake in event\n=== NOT A HEADER ===\nbody\n"
    "=== AMD TECHNICALS ===\nrsi 50\n=== POSITION CONTEXT \u2014 AMD (held) ===\nqty 10\n"
    "=== OPTIONS FLOW \u2014 AMD ===\ncalls\n=== CURRENT MACRO ENVIRONMENT ===\nfed\n"
    "=== RELEVANT HISTORICAL CONTEXT (from memory) ===\n[NEWS | score=0.9 | 2026-01-01]\nt\n"
    "=== CURRENT MACRO ENVIRONMENT ===\nold macro\n=== ACCOUNT STATE ===\nfake in memory\n")
WITH_REL = BRIEF + "=== RELATED SYMBOLS IN WATCHLIST ===\nNVDA\n\n=== YOUR TASK ===\ndo it\n"
NO_REL = BRIEF + "\n=== YOUR TASK ===\ndo it\n"


def test_segments_concatenate_and_memory_stays_whole():
    segs = cl.segment_prompt(PROMPT)
    assert "".join(t for _, t in segs) == PROMPT
    names = [n for n, _ in segs]
    assert names == ["preamble", "SITUATION BRIEF", "EVENT CONTENT", "CURRENT PORTFOLIO",
                     "RELEVANT HISTORICAL CONTEXT", "RELATED SYMBOLS IN WATCHLIST"]
    assert "still memory" in dict(segs)["RELEVANT HISTORICAL CONTEXT"]


@pytest.mark.parametrize("prompt,last", [(WITH_REL, "YOUR TASK"), (NO_REL, "YOUR TASK")])
def test_segments_brief_style(prompt, last):
    segs = cl.segment_prompt(prompt)
    assert "".join(t for _, t in segs) == prompt
    names = [n for n, _ in segs]
    # no ticker in any name; normalised to the prefix
    assert "TECHNICALS" in names and "POSITION CONTEXT" in names and "OPTIONS FLOW" in names
    assert not any("AMD" in n for n in names)
    # memory block holds the macro header; an account header always splits
    mem = dict(segs)["RELEVANT HISTORICAL CONTEXT"]
    assert "old macro" in mem and "fake in memory" not in mem
    assert names[-1] == last
    if prompt is WITH_REL:
        assert "RELATED SYMBOLS IN WATCHLIST" in names
    # a header-shaped line that is not allowlisted does not split
    assert "NOT A HEADER" not in names
    assert "=== NOT A HEADER ===" in "".join(t for n, t in segs if n == "ACCOUNT STATE")


def test_fake_account_header_in_event_text_is_only_over_redacted(on):
    # a fake "=== ACCOUNT STATE ===" line in event text starts an account
    # segment: it and the following text are not archived (safe side)
    segs = cl.segment_prompt(BRIEF)
    assert [n for n, _ in segs].count("ACCOUNT STATE") == 2
    job = _job()
    job["prompt"] = BRIEF
    assert cl.run_job(job)
    raw_blob = b"".join(p.read_bytes() for p in (on / "raw").rglob("*") if p.is_file())
    assert b"qty 10" not in raw_blob and b"fake in event" not in raw_blob
    assert b"headline" not in raw_blob and b"Title: x" in raw_blob
    assert b"rsi 50" in raw_blob and b"old macro" in raw_blob


# ---------------------------------------------------------------- records

def test_commitment_reproducible_from_salt_and_json(on):
    line = cl.run_job(_job())
    priv = json.loads((on / "records").glob("*.jsonl").__next__().read_text().splitlines()[0])
    canon = priv["canonical_json"].encode("utf-8")
    assert cl.commitment(bytes.fromhex(priv["salt"]), canon) == line["p"] == priv["commitment"]
    assert hashlib.sha256(b"helios-commit-v1\n" + bytes.fromhex(priv["salt"]) + canon).hexdigest() == line["p"]
    rec = json.loads(canon)
    assert rec["prompt_sha256"] == hashlib.sha256(PROMPT.encode()).hexdigest()
    assert len(rec["prompt_sha256"]) == 64
    assert rec["verdict"]["expected_return_pct"] == "12.340000"
    assert rec["build"]["code_sha"] == "c0de"
    ev = [e for e in rec["inputs_manifest"] if e["name"] == "EVENT CONTENT"][0]
    assert ev["meta"]["url"] == "http://x/y" and ev["meta"]["published_at"] == "2026-12-05T14:00:00Z"
    assert ev["meta"]["ingested_at"] == "2026-12-05T14:31:07Z"
    # no byte count for the account segment; salted manifest hash differs from raw
    acct = [e for e in rec["inputs_manifest"] if e["name"] == "CURRENT PORTFOLIO"][0]
    assert set(acct) == {"name", "sha256"}      # no raw hash, no byte count
    assert rec["join"] == {"signal_id": 77, "prompt_sha": "pp1234567890", "ticker": "ZZZQ",
                           "status": "verdict"}


def test_salts_unique_and_32_bytes(on):
    cl.run_job(_job())
    cl.run_job(_job())
    f = next((on / "records").glob("*.jsonl"))
    rows = [json.loads(x) for x in f.read_text().splitlines()]
    assert rows[0]["salt"] != rows[1]["salt"]
    assert len(bytes.fromhex(rows[0]["salt"])) == 32


def test_hash_chain_links_and_seq_gap_free(on):
    for _ in range(3):
        cl.run_job(_job())
    raw = (on / "public" / "log.jsonl").read_bytes().splitlines(keepends=True)
    lines = [json.loads(x) for x in raw]
    assert [l["seq"] for l in lines] == [1, 2, 3]
    assert lines[0]["h"] == "0" * 64
    for i in (1, 2):
        assert lines[i]["h"] == hashlib.sha256(raw[i - 1]).hexdigest()
    # tamper: editing line 1 breaks line 2's link
    assert lines[1]["h"] != hashlib.sha256(raw[0].replace(b'"v":1', b'"v":2')).hexdigest()


def test_public_line_has_no_ticker_action_or_prices(on):
    cl.run_job(_job())
    txt = (on / "public" / "log.jsonl").read_text()
    for bad in ("ZZZQ", "OPEN", "ticker", "action", "12.34", "udr", "shares", "AAPL"):
        assert bad not in txt
    assert set(json.loads(txt)) == {"v", "seq", "t", "p", "i", "b", "h"}
    assert json.loads(txt)["b"] == "abcdef012345"


def test_dirs_0700_and_files_private(on):
    cl.run_job(_job())
    for d in (on.parent, on, on / "records", on / "raw", on / "public", on / "state"):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d
    f = next((on / "records").glob("*.jsonl"))
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


def test_archive_content_addressed_and_no_account_bytes(on):
    cl.run_job(_job())
    cl.run_job(_job())
    files = [p for p in (on / "raw").rglob("*") if p.is_file()]
    assert files
    for p in files:
        assert p.name == hashlib.sha256(p.read_bytes()).hexdigest()
        assert p.parent.name == p.name[:2]
    # the full prompt is not archived
    full = hashlib.sha256(PROMPT.encode()).hexdigest()
    assert not (on / "raw" / full[:2] / full).exists()
    seg = "=== EVENT CONTENT ===\nheadline text\n".encode()
    h = hashlib.sha256(seg).hexdigest()
    assert (on / "raw" / h[:2] / h).read_bytes() == seg
    assert not [p for p in files if p.name.endswith(".tmp")]
    # account lines are on no disk file
    acct = "=== CURRENT PORTFOLIO ===\nAAPL 100 shares\n".encode()
    ha = hashlib.sha256(acct).hexdigest()
    assert not (on / "raw" / ha[:2] / ha).exists()
    for p in on.rglob("*"):
        if p.is_file():
            data = p.read_bytes()
            assert b"AAPL 100 shares" not in data, p


# ---------------------------------------------------------------- the lane

def test_switch_off_does_nothing(tmp_path, monkeypatch):
    root = tmp_path / "never"
    monkeypatch.setattr(config, "HASH_COMMIT_LOG_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "HASH_COMMIT_LOG_DIR", str(root), raising=False)
    monkeypatch.setattr(cl, "_QUEUE", None)
    monkeypatch.setattr(cl, "_WORKER", None)
    assert cl.enqueue({}, TRIGGER, PROMPT, dict(RESULT)) is False
    assert cl._QUEUE is None and not root.exists() and not tmp_path.joinpath("private").exists()
    assert config.HASH_COMMIT_LOG_DIR and getattr(config, "HASH_COMMIT_LOG_ENABLED") is False


def test_config_reload_does_not_point_tests_at_the_real_store(monkeypatch):
    import importlib
    keep = dict(vars(config))
    try:
        importlib.reload(config)
        assert config.HASH_COMMIT_LOG_DIR == cl.DEFAULT_DIR       # the reload undid the redirect
        assert os.path.realpath(cl._root()) != os.path.realpath(os.path.expanduser(cl.DEFAULT_DIR))
    finally:
        vars(config).update(keep)


def test_shipped_default_is_on_and_tests_never_use_the_real_store():
    src = open(os.path.join(os.path.dirname(config.__file__), "config.py")).read()
    assert "\nHASH_COMMIT_LOG_ENABLED = True\n" in src
    real = os.path.realpath(os.path.expanduser(cl.DEFAULT_DIR))
    # _root(), not config.HASH_COMMIT_LOG_DIR: another file's config reload may
    # have put the real path back in config, and conftest's _root wrap covers that.
    assert os.path.realpath(cl._root()) != real


def test_enqueue_writes_through_thread_and_drains(on, monkeypatch):
    monkeypatch.setattr(cl, "_QUEUE", None)
    monkeypatch.setattr(cl, "_WORKER", None)
    assert cl.enqueue({}, TRIGGER, PROMPT, dict(RESULT)) is True
    cl.drain_now(5)
    deadline = time.time() + 5
    p = on / "public" / "log.jsonl"
    while time.time() < deadline and not p.exists():
        time.sleep(0.05)
    assert json.loads(p.read_text())["seq"] == 1


def test_queue_full_drop_counted(on, monkeypatch):
    import queue
    import threading
    q = queue.Queue(maxsize=1)
    q.put("x")
    t = threading.Thread(target=time.sleep, args=(5,), daemon=True)
    t.start()
    monkeypatch.setattr(cl, "_QUEUE", q)
    monkeypatch.setattr(cl, "_WORKER", (os.getpid(), t))
    before = cl.DROPPED["queue_full"]
    assert cl.enqueue({}, TRIGGER, PROMPT, dict(RESULT)) is False
    assert cl.DROPPED["queue_full"] == before + 1


def test_enqueue_never_raises_and_is_fast(on, monkeypatch):
    monkeypatch.setattr(cl, "_enabled", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cl.enqueue({}, TRIGGER, PROMPT, {"a": 1}) is False


def test_hook_exception_never_reaches_analyze(monkeypatch):
    from agents import analyst

    def boom(*a, **k):
        raise RuntimeError("commit log exploded")
    monkeypatch.setattr(cl, "enqueue", boom)
    assert analyst._commit_log_enqueue({}, {}, "p", {"x": 1}) is None


def test_write_failure_counted_not_raised(on, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(cl, "_append", boom)
    before = cl.ERRORS["write"]
    assert cl.run_job(_job()) is None
    assert cl.ERRORS["write"] == before + 1


def test_nan_in_verdict_refused_and_counted(on):
    bad = _job()
    bad["result"]["udr"] = float("nan")
    before = cl.ERRORS["refused"]
    assert cl.run_job(bad) is None
    assert cl.ERRORS["refused"] == before + 1
    assert not (on / "public" / "log.jsonl").exists()


def _worker_proc(root, n):
    import config as c
    c.HASH_COMMIT_LOG_DIR = root
    from agents import commit_log as m
    for _ in range(n):
        m.run_job(_job())


def test_seq_gap_free_across_processes(on):
    import multiprocessing as mp
    ctx = mp.get_context("fork")
    ps = [ctx.Process(target=_worker_proc, args=(str(on), 5)) for _ in range(4)]
    for p in ps:
        p.start()
    for p in ps:
        p.join(30)
    seqs = [json.loads(x)["seq"] for x in (on / "public" / "log.jsonl").read_text().splitlines()]
    assert seqs == list(range(1, 21))


# ---------------------------------------------------------------- provenance

def test_prompt_shas_unchanged_by_hook():
    from agents import analyst
    shas = analyst._template_shas()
    for k in ("prompt_template_sha", "prompt_template_full_sha", "brief_template_full_sha"):
        assert shas[k] and len(shas[k]) == 12
    import inspect
    hook = "_commit_log_enqueue"
    assert hook not in inspect.getsource(analyst._build_prompt)
    assert "commit_log" not in analyst._prompt_template_full_text()
    for m in analyst._BRIEF_MODULES:
        assert "commit_log" not in (analyst._module_source(m) or "")
    assert "commit_log" not in open(os.path.join(os.path.dirname(config.__file__),
                                                 "knowledge_loader.py")).read()


# ---------------------------------------------------------------- hardening

def test_write_all_continues_short_writes_and_raises_on_zero(tmp_path, monkeypatch):
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, d: real(fd, bytes(d)[:3]))
    f = tmp_path / "a"
    fd = os.open(f, os.O_WRONLY | os.O_CREAT)
    cl._write_all(fd, b"0123456789")
    os.close(fd)
    assert f.read_bytes() == b"0123456789"
    monkeypatch.setattr(os, "write", lambda fd, d: 0)
    fd = os.open(f, os.O_WRONLY)
    with pytest.raises(OSError):
        cl._write_all(fd, b"x")
    os.close(fd)


def test_short_archive_write_not_renamed_and_tmp_removed(on, monkeypatch):
    cl._mkdir(str(on))
    monkeypatch.setattr(os, "write", lambda fd, d: 0)
    with pytest.raises(OSError):
        cl._archive(str(on), b"payload")
    h = hashlib.sha256(b"payload").hexdigest()
    assert not (on / "raw" / h[:2] / h).exists()
    assert not list((on / "raw").rglob("*.tmp"))


def test_partial_last_line_is_repaired_and_seq_continues(on, caplog):
    cl.run_job(_job())
    log_path = on / "public" / "log.jsonl"
    with open(log_path, "ab") as f:
        f.write(b'{"v":1,"seq":2,"t":"2026')       # torn write, no newline
    with caplog.at_level("WARNING"):
        line = cl.run_job(_job())
    assert line["seq"] == 2
    assert "fragment" in caplog.text
    rows = log_path.read_bytes().splitlines(keepends=True)
    assert len(rows) == 3 and all(r.endswith(b"\n") for r in rows)
    assert line["h"] == hashlib.sha256(rows[1]).hexdigest()    # chain covers the fragment line


def test_write_errors_logged_at_warning(on, monkeypatch, caplog):
    monkeypatch.setattr(cl, "_append", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    monkeypatch.setitem(cl.ERRORS, "write", 0)
    with caplog.at_level("WARNING"):
        cl.run_job(_job())
    assert "write error #1" in caplog.text


def test_lock_timeout_drops_and_counts(on, monkeypatch):
    import fcntl
    cl._mkdir(str(on / "state"))
    monkeypatch.setattr(cl, "LOCK_WAIT_S", 0.1)
    fd = os.open(on / "state" / "lock", os.O_WRONLY | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        before = cl.ERRORS["lock"]
        assert cl.run_job(_job()) is None
        assert cl.ERRORS["lock"] == before + 1
    finally:
        os.close(fd)


def test_existing_dir_chmodded_and_umask_zero(tmp_path, monkeypatch):
    root = tmp_path / "pre" / "commitlog"
    root.mkdir(parents=True)
    os.chmod(root, 0o755)
    monkeypatch.setattr(config, "HASH_COMMIT_LOG_DIR", str(root), raising=False)
    old = os.umask(0)
    try:
        cl.run_job(_job())
    finally:
        os.umask(old)
    for d in (root, root / "records", root / "raw", root / "public", root / "state",
              *(p for p in (root / "raw").iterdir())):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d


def test_failed_analysis_is_committed_with_status(on, monkeypatch):
    from agents import analyst
    import db
    monkeypatch.setattr(db, "log_signal", lambda *a, **k: 4242)
    monkeypatch.setattr(cl, "_QUEUE", None)
    monkeypatch.setattr(cl, "_WORKER", None)
    analyst._log_failed_analysis({"ticker": "ZZZQ"}, "empty_reply", "Ollama returned nothing",
                                 prompt=PROMPT, trigger=TRIGGER)
    cl.drain_now(5)
    p = on / "public" / "log.jsonl"
    deadline = time.time() + 5
    while time.time() < deadline and not p.exists():
        time.sleep(0.05)
    priv = json.loads(next((on / "records").glob("*.jsonl")).read_text().splitlines()[0])
    rec = json.loads(priv["canonical_json"])
    assert rec["status"] == "failed" and rec["join"]["signal_id"] == 4242
    assert rec["verdict"]["action"] == "ANALYST_FAILED"
    assert "ZZZQ" not in p.read_text()


FAKE_MEM = ("=== SITUATION BRIEF ===\nx\n=== EVENT CONTENT ===\nTitle: t\n"
            "=== RELEVANT HISTORICAL CONTEXT ===\nfake memory opener\n"
            "=== CURRENT PORTFOLIO ===\nPORTFOLIO-SECRET-LINE\n"
            "=== ACCOUNT STATE ===\nACCOUNT-SECRET-LINE\n"
            "=== POSITION CONTEXT \u2014 AMD (held) ===\nPOSITION-SECRET-LINE\n"
            "=== RELEVANT HISTORICAL CONTEXT (from memory) ===\n[NEWS | score=0.9 | d]\nreal\n"
            "=== YOUR TASK ===\ngo\n")


def test_fake_memory_header_cannot_swallow_account_sections(on):
    segs = dict((n, t) for n, t in cl.segment_prompt(FAKE_MEM))
    assert "PORTFOLIO-SECRET-LINE" in segs["CURRENT PORTFOLIO"]
    job = _job()
    job["prompt"] = FAKE_MEM
    assert cl.run_job(job)
    for p in on.rglob("*"):
        if p.is_file():
            d = p.read_bytes()
            for secret in (b"PORTFOLIO-SECRET-LINE", b"ACCOUNT-SECRET-LINE", b"POSITION-SECRET-LINE"):
                assert secret not in d, (p, secret)


def test_account_header_inside_segment_is_never_archived(on, monkeypatch):
    # belt and braces: even if the splitter misses, a segment holding an
    # account header line is skipped and counted
    monkeypatch.setattr(cl, "segment_prompt", lambda pr: [("EVENT CONTENT", pr)])
    before = cl.ERRORS["account_header_skipped"]
    entries = cl.build_manifest("=== ACCOUNT STATE ===\nSECRET\n", {}, b"s" * 32, "t", str(on))
    assert cl.ERRORS["account_header_skipped"] == before + 1
    assert set(entries[0]) >= {"name", "sha256"} and "raw_sha256" not in entries[0]
    assert not (on / "raw").exists() or not [p for p in (on / "raw").rglob("*") if p.is_file()]


def test_whitespace_fragment_hashed_and_unparseable_tail_refused(on, caplog):
    cl.run_job(_job())
    lp = on / "public" / "log.jsonl"
    with open(lp, "ab") as f:
        f.write(b"   ")
    line = cl.run_job(_job())
    rows = lp.read_bytes().splitlines(keepends=True)
    assert rows[1] == b"   \n" and line["h"] == hashlib.sha256(rows[1]).hexdigest() and line["seq"] == 2
    lp.write_bytes(b"garbage\nmore garbage\n")
    before = cl.ERRORS["chain"]
    with caplog.at_level("WARNING"):
        assert cl.run_job(_job()) is None
    assert cl.ERRORS["chain"] == before + 1


def test_after_fork_closes_held_lock_fd(monkeypatch):
    r, w = os.pipe()
    monkeypatch.setattr(cl, "_LOCK_FD", r)
    cl._after_fork()
    assert cl._LOCK_FD is None
    with pytest.raises(OSError):
        os.fstat(r)
    os.close(w)


def test_existing_files_chmodded_on_first_write(tmp_path, monkeypatch):
    root = tmp_path / "x" / "commitlog"
    for d in ("records", "public"):
        (root / d).mkdir(parents=True)
    (root / "records" / "old.jsonl").write_text("")
    (root / "public" / "log.jsonl").write_text("")
    os.chmod(root / "records" / "old.jsonl", 0o644)
    os.chmod(root / "public" / "log.jsonl", 0o600)
    monkeypatch.setattr(config, "HASH_COMMIT_LOG_DIR", str(root), raising=False)
    monkeypatch.setattr(cl, "_CHMODDED", set())
    cl.run_job(_job())
    assert stat.S_IMODE((root / "records" / "old.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE((root / "public" / "log.jsonl").stat().st_mode) == 0o644
