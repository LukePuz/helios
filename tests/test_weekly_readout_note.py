"""The weekly self-review's Telegram text points at that week's readout file
and names failed sections (audit 2026-12-06 09:23 #1c)."""
from datetime import datetime, timezone

import tasks
import weekly_readouts as wr

FRI_1800 = datetime(2026, 12, 11, 23, 0, tzinfo=timezone.utc)


def _write(tmp_path, status):
    (tmp_path / "weekly-2026-12-11.md").write_text(
        "# Weekly readouts (live), 2026-12-11\n\nGenerated ... Section status: " + status + ".\n\n## x\n")


def test_note_counts_and_names_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(wr, "OUT_DIR", str(tmp_path))
    _write(tmp_path, "gate ok, post_exit failed: KeyError, sale_review ok")
    note = tasks._weekly_readout_note(FRI_1800)
    assert "weekly-2026-12-11.md" in note and "2 of 3 sections ok, failed: post_exit" in note


def test_all_ok_and_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(wr, "OUT_DIR", str(tmp_path))
    assert tasks._weekly_readout_note(FRI_1800) == ""
    _write(tmp_path, "gate ok, held_verdicts ok")
    assert "(2 of 2 sections ok)" in tasks._weekly_readout_note(FRI_1800)


def test_never_raises(monkeypatch):
    monkeypatch.setattr(wr, "OUT_DIR", None)
    assert tasks._weekly_readout_note(FRI_1800) == ""


def test_note_is_only_in_the_telegram_text():
    import inspect
    src = inspect.getsource(tasks.weekly_self_review)
    assert "{summary}{_weekly_readout_note()}" in src
    assert "text=summary," in src          # vector memory gets the summary only
