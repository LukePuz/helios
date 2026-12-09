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


# Held-name notice -> red-flag late_filing review (audit 2026-12-08 15:23 #2a),
# behind RED_FLAG_EDGAR_NOTICE_ENABLED (off).
import pytest  # noqa: E402


class _R:
    """Enough of Redis for the notice and red-flag keys."""
    def __init__(self):
        self.k = {}

    def get(self, k):
        return self.k.get(k)

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.k:
            return None
        self.k[k] = v
        return True


def _notice(held, rows, form="NT 10-Q", seen=lambda a: False, redis=None):
    stop = (lambda t, strict=False: {"stop_price": 1.0}) if held is True else \
           (lambda t, strict=False: None) if held is False else held
    with patch("db.get_position_stop", side_effect=stop), \
         patch("stop_lock._redis", return_value=redis or _R()):
        return edgar._late_filing_notices("NVDA", _data([(form, 2)]),
                                          write=lambda *a, **k: rows.append(k["extra"]), seen=seen)


def _ok(*a, **k):
    return {"classes": ["late_filing"], "queued": "late_filing", "classes_sha": "x"}


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=False)
def test_off_queues_nothing_and_the_record_is_unchanged():
    rows, calls = [], []
    with patch("agents.red_flag.maybe_queue") as mq, \
         patch("db.get_position_stop", side_effect=lambda *a, **k: calls.append((a, k)) or {"stop_price": 1.0}):
        out = edgar._late_filing_notices("NVDA", _data([("NT 10-Q", 2)]),
                                         write=lambda *a, **k: rows.append((a, k)), seen=lambda a: False)
    mq.assert_not_called()
    assert calls == [(("NVDA",), {})]                     # the same non-strict read as before
    (args, kw), = rows
    assert args == ("late_filing_notice", "NVDA", "NT 10-Q filed (held)", "negative")
    assert kw == {"extra": {"form": "NT 10-Q", "accession": "0001-0",
                            "accepted_at": out[0]["accepted_at"], "held": True}}


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=False)
def test_off_an_already_seen_notice_does_nothing():
    with patch("agents.red_flag.maybe_queue") as mq, patch("db.get_position_stop") as st:
        assert edgar._late_filing_notices("NVDA", _data([("NT 10-Q", 2)]), write=lambda *a, **k: None,
                                          seen=lambda a: True) == []
    mq.assert_not_called(); st.assert_not_called()


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=True)
def test_on_a_held_notice_queues_the_late_filing_review_and_marks_it():
    rows, r = [], _R()
    with patch("agents.red_flag.maybe_queue", side_effect=_ok) as mq:
        out = _notice(True, rows, redis=r)
    args, kw = mq.call_args
    assert args[0] == "NVDA" and "NT 10-Q" in args[1] and "0001-0" in args[1]
    assert kw["held"] is True and kw["names_ticker"] is True
    assert out[0]["red_flag"]["queued"] == "late_filing" and rows[0]["red_flag"]["queued"] == "late_filing"
    assert r.get("helios:late_filing_review:0001-0") == "1"


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=True)
def test_on_a_not_held_notice_queues_nothing():
    rows = []
    with patch("agents.red_flag.maybe_queue") as mq:
        out = _notice(False, rows)
    mq.assert_not_called()
    assert "red_flag" not in out[0] and out[0]["held"] is False


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=True)
def test_on_a_held_read_error_is_unknown_and_retried_at_the_next_poll():
    def boom(t, strict=False):
        assert strict is True
        raise RuntimeError("db")
    rows, r, seen = [], _R(), set()

    def seen_fn(a):
        hit = a in seen
        seen.add(a)
        return hit
    with patch("agents.red_flag.maybe_queue", side_effect=_ok) as mq:
        out = _notice(boom, rows, seen=seen_fn, redis=r)
        assert out[0]["held"] is None and "red_flag" not in out[0]
        mq.assert_not_called()
        again = _notice(True, rows, seen=seen_fn, redis=r)      # next poll: read works
    assert again == [] and len(rows) == 1                       # no second row
    mq.assert_called_once()
    assert r.get("helios:late_filing_review:0001-0") == "1"


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=True)
@pytest.mark.parametrize("result", [
    {"classes": ["late_filing"], "queued": None, "classes_sha": "x", "skipped": "enqueue_failed"},
    {"classes": ["late_filing"], "queued": None, "classes_sha": "x", "skipped": "redis_unavailable"},
    None,
])
def test_on_a_failed_queue_is_not_marked_and_is_retried(result):
    rows, r, seen = [], _R(), set()

    def seen_fn(a):
        hit = a in seen
        seen.add(a)
        return hit
    with patch("agents.red_flag.maybe_queue", return_value=result):
        _notice(True, rows, seen=seen_fn, redis=r)
    assert r.get("helios:late_filing_review:0001-0") is None
    with patch("agents.red_flag.maybe_queue", side_effect=_ok) as mq:
        _notice(True, rows, seen=seen_fn, redis=r)
        _notice(True, rows, seen=seen_fn, redis=r)               # marked: no third attempt
    mq.assert_called_once()
    assert len(rows) == 1


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=True)
def test_on_a_queue_exception_still_records_the_notice():
    rows = []
    with patch("agents.red_flag.maybe_queue", side_effect=RuntimeError("redis")):
        out = _notice(True, rows)
    assert out[0]["red_flag"] == {"queued": None, "skipped": "error RuntimeError"} and len(rows) == 1


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=True)
@pytest.mark.parametrize("form", ["NT 10-K/A", "NT 10-Q/A", "NT 10-KT"])
def test_on_amendments_and_transition_forms_record_but_do_not_queue(form):
    rows = []
    with patch("agents.red_flag.maybe_queue") as mq:
        out = _notice(True, rows, form=form)
    mq.assert_not_called()
    assert out[0]["form"] == form and out[0]["red_flag"]["skipped"] == "amendment_or_transition_form"


@pytest.mark.parametrize("form", ["NT 10-Q", "NT 10-K"])
def test_the_notice_title_matches_the_late_filing_class(form):
    from agents import red_flag
    assert red_flag.classes(f"NVDA filed {form} (Form 12b-25, notice of late filing; "
                            f"SEC accession 0001045810-26-000123)") == ["late_filing"]


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=True, RED_FLAG_REVIEW_ENABLED=True)
def test_on_the_notice_and_a_headline_share_one_review_key():
    from agents import red_flag
    r, queued = _R(), []
    with patch("agents.red_flag._session_day", return_value="2026-12-09"), \
         patch("agents.red_flag._enqueue", side_effect=lambda *a: queued.append(a)):
        out = _notice(True, [], redis=r)
        again = red_flag.maybe_queue("NVDA", "Nvidia files NT 10-Q", held=True, names_ticker=True, redis=r)
    assert out[0]["red_flag"]["queued"] == "late_filing" and again["skipped"] == "already_reviewed_today"
    assert len(queued) == 1


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=True, RED_FLAG_REVIEW_ENABLED=True)
def test_on_a_headline_first_marks_the_notice_done():
    from agents import red_flag
    r, queued = _R(), []
    with patch("agents.red_flag._session_day", return_value="2026-12-09"), \
         patch("agents.red_flag._enqueue", side_effect=lambda *a: queued.append(a)):
        red_flag.maybe_queue("NVDA", "Nvidia files NT 10-Q", held=True, names_ticker=True, redis=r)
        out = _notice(True, [], redis=r)
    assert out[0]["red_flag"]["skipped"] == "already_reviewed_today" and len(queued) == 1
    assert r.get("helios:late_filing_review:0001-0") == "1"


@pytest.mark.switches(RED_FLAG_EDGAR_NOTICE_ENABLED=True, RED_FLAG_REVIEW_ENABLED=False)
def test_on_with_red_flag_reviews_off_queues_nothing_and_is_not_marked():
    r = _R()
    out = _notice(True, [], redis=r)
    assert out[0]["red_flag"] == {"queued": None, "skipped": "no_match_or_off"}
    assert r.get("helios:late_filing_review:0001-0") is None
