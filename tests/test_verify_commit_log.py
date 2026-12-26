"""scripts/verify_commit_log.py against logs written by agents/commit_log.py
itself, then tampered with."""
import importlib.util
import json
import os

import pytest

from agents import commit_log as cl

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(cl.__file__))),
                    "scripts", "verify_commit_log.py")
spec = importlib.util.spec_from_file_location("_verify_commit_log", PATH)
v = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)

PROMPT = "Rules.\n=== EVENT CONTENT ===\nA \"quoted\"\ttitle \u00e9 {n}\n=== CURRENT PORTFOLIO ===\nNVDA 15%\n"


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "log"
    for n in range(4):
        prov = {"signal_id": 100 + n, "prompt_sha": f"{n:012x}", "prompt_template_full_sha": "abc"}
        assert cl.run_job({"result": {"ticker": "NVDA", "action": "HOLD", "conviction": 7, "provenance": prov},
                           "trigger": {"title": 'tab\there "x"', "source": "news"}, "prompt": PROMPT.replace("{n}", str(n)),
                           "status": "verdict", "queued_at": "2026-12-28T15:00:00Z"}, str(r))
    return r


def _lines(root):
    return (root / "public" / "log.jsonl").read_bytes().split(b"\n")[:-1]


def _write(root, lines):
    (root / "public" / "log.jsonl").write_bytes(b"".join(x + b"\n" for x in lines))


def test_the_checker_imports_nothing_from_the_bot():
    top = [ln for ln in open(PATH).read().splitlines() if ln.startswith(("import ", "from "))]
    assert top and not any(m in ln for ln in top for m in ("agents", "db", "config", "dotenv"))


def test_a_real_log_passes(root, capsys):
    assert v.main([str(root)]) == 0
    out = capsys.readouterr().out
    assert "4 lines" in out and out.strip().endswith("PASS") and "NVDA" not in out
    assert v.main(["--public", str(root / "public" / "log.jsonl")]) == 0


def test_an_edited_removed_or_reordered_line_breaks_the_chain(root):
    good = _lines(root)
    x = json.loads(good[1])
    x["p"] = "0" * 64
    edited = json.dumps(x, sort_keys=True, separators=(",", ":")).encode()
    for lines in ([good[0], edited, *good[2:]], [good[0], *good[2:]], [good[0], good[2], good[1], good[3]]):
        _write(root, lines)
        res, _ = v.check_public((root / "public" / "log.jsonl").read_bytes())
        assert (3 in [n for n, what in res["bad"] if what == "chain broken"]
                or 2 in [n for n, what in res["bad"] if what == "chain broken"])
        assert v.main([str(root)]) == 1


def test_a_cut_off_tail_is_seen_only_through_the_private_records(root):
    _write(root, _lines(root)[:3])
    assert v.main(["--public", str(root / "public" / "log.jsonl")]) == 0      # the documented limit
    res, _ = v.check_records(sorted((root / "records").glob("*.jsonl")),
                             v.check_public((root / "public" / "log.jsonl").read_bytes())[1])
    assert res["orphans"] == 1 and res["bad"] == []


def test_a_changed_private_record_does_not_open(root):
    f = next((root / "records").glob("*.jsonl"))
    f.write_text(f.read_text().replace('\\"conviction\\":7', '\\"conviction\\":8', 1))
    _, public = v.check_public((root / "public" / "log.jsonl").read_bytes())
    res, opened = v.check_records([f], public)
    assert [w for _, w in res["bad"]] == ["commitment does not open", "no private record"] and len(opened) == 3


def test_archive_files_must_match_and_be_there(root):
    files = [p for p in (root / "raw").rglob("*") if p.is_file()]
    files[0].write_bytes(b"changed")
    assert v.main([str(root)]) == 1
    os.remove(files[0])
    assert v.main([str(root)]) == 1


def test_a_torn_last_line_is_reported(root):
    with open(root / "public" / "log.jsonl", "ab") as f:
        f.write(b'{"v":1,"seq"')
    res, _ = v.check_public((root / "public" / "log.jsonl").read_bytes())
    assert [w for _, w in res["bad"]] == ["the last line has no newline"]


def test_database_rows_are_compared_with_what_was_committed(root):
    _, public = v.check_public((root / "public" / "log.jsonl").read_bytes())
    _, opened = v.check_records(sorted((root / "records").glob("*.jsonl")), public)
    rows = [(100 + n, "HOLD", 7.0, f"{n:012x}") for n in range(4)]
    assert v.check_rows(opened, rows + [(200, "OPEN", 7.0, "x")]) == {
        "compared": 4, "rows_without_record": 1, "bad": []}
    rows[0], rows[1], rows[2] = (100, "ADD", 7.0, f"{0:012x}"), (101, "HOLD", 6.0, f"{1:012x}"), (102, "HOLD", 7.0, "z")
    assert [w for _, w in v.check_rows(opened, rows[:3])["bad"]] == [
        "action differs", "conviction differs", "prompt hash differs", "row gone"]


def test_no_log_is_not_a_pass(tmp_path):
    assert v.main([str(tmp_path)]) == 2
