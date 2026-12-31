"""agents/screen_text.py: the text a screen read is saved, and changes nothing."""
import hashlib
import json
import os
import stat
from unittest.mock import patch

import pytest

from agents import screen_text, screener

REPLY = '{"relevant": false, "urgency": "eod", "reason": "noise", "new_fact": false}'
EVENT = {"ticker": "NVDA", "source": "news", "title": 'He said "buy" {now}', "url": "https://x/1",
         "published_at": "2026-12-30T16:10:00+00:00", "text": "Ünïcode {braces}\r\nline two " + "x" * 700}


def _screen(event=EVENT, reply=REPLY):
    with patch("agents.screener._call_ollama", return_value=reply), patch("feed.emit"):
        return screener.screen(dict(event))


@pytest.fixture
def root(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "SCREEN_TEXT_DIR", str(tmp_path / "st"))
    return tmp_path / "st"


def _rows(root):
    return [json.loads(l) for p in sorted(root.glob("*.jsonl")) for l in p.read_text().splitlines()]


@pytest.mark.switches(SCREEN_TEXT_RECORD_ENABLED=True)
def test_saved_line_rebuilds_the_exact_prompt(root):
    result = _screen()
    (row,) = _rows(root)
    prompt = screen_text.rebuild(row, screener._SCREENER_PROMPT)
    sha = hashlib.sha256(prompt.encode()).hexdigest()
    assert sha == row["prompt_sha256"] and sha[:12] == result["provenance"]["prompt_sha"]
    assert row["template_sha"] == result["provenance"]["prompt_template_sha"]
    assert row["content"] == EVENT["text"][:screener.SCREENER_CONTENT_CAP]
    assert row["reply"] == REPLY and row["relevant"] is False and row["url"] == EVENT["url"]
    assert row["model_used"] == screener.SCREENER_MODEL


@pytest.mark.switches(SCREEN_TEXT_RECORD_ENABLED=True)
def test_private_modes_and_one_symbols_file(root):
    _screen(); _screen({**EVENT, "ticker": "AMD"})
    assert [r["ticker"] for r in _rows(root)] == ["NVDA", "AMD"]
    files = [p for p in root.rglob("*") if p.is_file()]
    assert len(files) == 2   # the day's file and one symbols file
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files)
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in (root, root / "symbols"))


@pytest.mark.switches(SCREEN_TEXT_RECORD_ENABLED=True)
def test_keyword_fallback_is_saved_with_no_reply(root):
    result = _screen(reply=None)
    (row,) = _rows(root)
    assert row["reply"] is None and row["model_used"] == result["model_used"] != screener.SCREENER_MODEL


@pytest.mark.switches(SCREEN_TEXT_RECORD_ENABLED=False)
def test_off_writes_nothing(root):
    _screen()
    assert not root.exists()


@pytest.mark.parametrize("on", [True, False])
def test_result_is_the_same_on_or_off_and_when_the_write_fails(root, monkeypatch, on):
    import config
    monkeypatch.setattr(config, "SCREEN_TEXT_RECORD_ENABLED", False)
    before = _screen()
    monkeypatch.setattr(config, "SCREEN_TEXT_RECORD_ENABLED", True)
    if not on:
        root.write_text("a file where the folder should be")
    after = _screen()
    for r in (before, after):   # the only fields that can move between two calls
        r["provenance"].pop("title_xticker", None)
    assert after == before


@pytest.mark.switches(SCREEN_TEXT_RECORD_ENABLED=True)
def test_a_failed_write_warns_once(root, monkeypatch, caplog):
    monkeypatch.setattr(screen_text, "_warned", False)
    root.write_text("not a folder")
    _screen(); _screen()
    assert sum("screen text not saved" in r.message for r in caplog.records) == 1


def test_a_test_run_never_reaches_the_real_folder(monkeypatch):
    import config
    monkeypatch.setattr(config, "SCREEN_TEXT_DIR", screen_text.DEFAULT_DIR)
    assert os.path.realpath(screen_text._root()) != os.path.realpath(os.path.expanduser(screen_text.DEFAULT_DIR))
