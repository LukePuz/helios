"""NT 10-Q / NT 10-K notices, record only (audit 2026-12-04 11:23 #1, roadmap 04hb)."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from ingestion import edgar


def _data(rows):
    now = datetime.now(timezone.utc)
    return {"filings": {"recent": {
        "form": [f for f, _ in rows],
        "accessionNumber": [f"0001-{i}" for i in range(len(rows))],
        "acceptanceDateTime": [(now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S.000Z") for _, h in rows],
        "filingDate": [""] * len(rows), "primaryDocument": [""] * len(rows),
        "primaryDocDescription": [""] * len(rows)}}}


def test_the_prefix_list_never_caught_nt_forms():
    assert edgar._wanted_form("NT 10-Q") is None
    assert edgar._wanted_form("NT 10-Q", edgar.LATE_FILING_FORMS) == "NT 10-Q"


def test_a_recent_nt_filing_is_recorded_once():
    rows, seen_keys = [], set()

    def seen(a):
        hit = a in seen_keys
        seen_keys.add(a)
        return hit
    data = _data([("NT 10-Q", 2), ("10-Q", 1), ("8-K", 3)])
    with patch("db.get_position_stop", return_value={"stop_price": 1.0}):
        out = edgar._late_filing_notices("NVDA", data, write=lambda *a, **k: rows.append((a, k)), seen=seen)
        again = edgar._late_filing_notices("NVDA", data, write=lambda *a, **k: rows.append((a, k)), seen=seen)
    assert [r["form"] for r in out] == ["NT 10-Q"] and out[0]["held"] is True
    assert again == [] and len(rows) == 1
    assert rows[0][0][0] == "late_filing_notice" and rows[0][0][1] == "NVDA"


def test_old_notices_and_failures_never_raise():
    assert edgar._late_filing_notices("X", _data([("NT 10-K", 24 * 30)]), write=lambda *a, **k: None,
                                      seen=lambda a: False) == []

    def bad(*a, **k):
        raise RuntimeError("db")
    assert edgar._late_filing_notices("X", _data([("NT 10-K", 1)]), write=bad, seen=lambda a: False) == []
    assert edgar._late_filing_notices("X", None) == []


def test_the_poll_calls_it_and_its_filings_are_unchanged():
    data = _data([("NT 10-Q", 2)])
    with patch("ingestion.edgar._fetch_submissions", return_value=(data, timezone.utc)), \
         patch("ingestion.edgar._late_filing_notices") as rec:
        out = edgar._get_recent_filings("NVDA", "0001045810")
    rec.assert_called_once()
    assert out == []
