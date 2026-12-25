"""signals is append-only (db migration 96), and tasks.record_watchlist_snapshot
records the day's universe once per version of the file."""
import hashlib
import importlib.util
import os
import re
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

import db
import knowledge_loader
import tasks

NOW = datetime(2026, 12, 28, 15, 17, tzinfo=timezone.utc)
ROOT = os.path.dirname(os.path.abspath(db.__file__))


def test_migration_96_covers_update_delete_and_truncate():
    sql = dict(db._MIGRATIONS)[96]
    assert "BEFORE UPDATE OR DELETE ON signals" in sql and "BEFORE TRUNCATE ON signals" in sql
    assert "RAISE EXCEPTION" in sql and "helios.signals_edit" in sql
    assert "%" not in sql                                     # run by cur.execute(sql) with no args
    assert not db._CONCURRENT_INDEX_RE.match(sql)             # takes the plain, one-transaction path
    versions = [v for v, _ in db._MIGRATIONS]
    assert versions == sorted(versions) and len(set(versions)) == len(versions)


def test_only_the_redaction_script_edits_signals():
    edit = re.compile(r"(UPDATE|DELETE\s+FROM|TRUNCATE(\s+TABLE)?)\s+(public\.)?signals\b", re.I)
    found = []
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in ("tests", "venv", ".git", ".claude", "__pycache__", "node_modules")]
        for f in files:
            if f.endswith((".py", ".sql")):
                with open(os.path.join(folder, f), encoding="utf-8", errors="replace") as fh:
                    if edit.search(fh.read()):
                        found.append(os.path.relpath(os.path.join(folder, f), ROOT))
    assert found == [os.path.join("scripts", "redact_stored_prompts.py")]


def test_the_redaction_script_opens_its_own_transaction_first(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "_redact", os.path.join(ROOT, "scripts", "redact_stored_prompts.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [(1, "x")]
    monkeypatch.setattr(mod.db, "_get_conn", lambda: conn)
    monkeypatch.setattr(mod.db, "_put_conn", lambda c: None)
    monkeypatch.setattr(mod, "redact_account_figures", lambda p: "y")
    mod.main(True)
    calls = [c for c in cur.mock_calls if c[0] in ("execute", "executemany")]
    assert calls[1].args[0] == "SET LOCAL helios.signals_edit = 'allow'"
    assert calls[2][0] == "executemany"


def _snap(keys=frozenset(), now=NOW):
    rows = []
    with patch("db.get_activity_shadow_keys", return_value=keys), \
         patch("db.log_activity", side_effect=lambda *a: rows.append(a) or True):
        n = tasks.record_watchlist_snapshot(now)
    return n, rows


@pytest.mark.switches(WATCHLIST_SNAPSHOT_ENABLED=True)
def test_snapshot_holds_the_file_hash_and_every_name():
    n, rows = _snap()
    assert n == 1 and rows[0][0] == "watchlist_snapshot"
    x = rows[0][4]
    with open(os.path.join(ROOT, "knowledge", "watchlist.md"), "rb") as f:
        assert x["file_sha256"] == hashlib.sha256(f.read()).hexdigest()
    names = knowledge_loader.load_watchlist()
    assert x["n"] == len(names) == len(x["tickers"]) and x["tickers"]["NVDA"][0] == names["NVDA"]["role"]
    assert x["snapshot_date"] == "2026-12-28" and x["in_use_matches_file"] is True
    assert x["rows_not_parsed"] == ["INTC", "NLST"]


@pytest.mark.switches(WATCHLIST_SNAPSHOT_ENABLED=True)
def test_one_row_per_day_and_version(monkeypatch):
    _, rows = _snap()
    key = rows[0][4]["shadow_key"]
    assert _snap({key}) == (0, [])
    assert _snap(None) == (0, [])                              # dedup read failed: no row
    text = knowledge_loader._read("watchlist.md") + "\n| ZZZZ | New | Compounder | Core |\n"
    monkeypatch.setattr(knowledge_loader, "_read", lambda name: text)
    n, rows = _snap({key})
    assert n == 1 and "ZZZZ" in rows[0][4]["tickers"]
    assert rows[0][4]["in_use_matches_file"] is False          # workers keep their first read


@pytest.mark.switches(WATCHLIST_SNAPSHOT_ENABLED=True)
def test_a_missing_file_writes_nothing(monkeypatch):
    monkeypatch.setattr(knowledge_loader, "_read", lambda name: "[knowledge file not found: watchlist.md]")
    assert _snap() == (0, [])


@pytest.mark.switches(WATCHLIST_SNAPSHOT_ENABLED=False)
def test_switch_off():
    assert _snap() == (0, [])


def test_schedule():
    e = tasks.app.conf.beat_schedule["watchlist-snapshot"]
    assert e["task"] == "tasks.record_watchlist_snapshot"
    assert e["schedule"].minute == {17} and e["schedule"].hour == set(range(5, 19))
