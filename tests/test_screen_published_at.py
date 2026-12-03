"""SCREENED_IN / SCREENED_OUT rows record the item's feed published_at as
given, with a status (record only; crew.published_at_fields). Nothing reads
it, and the screener's input, the provenance and event_item_fields are
unchanged."""
import os
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from agents import crew

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Boom(dict):
    def get(self, *a, **k):
        raise RuntimeError("bad event")


@pytest.mark.parametrize("event, want", [
    ({"published_at": "2026-11-27T14:03:00+00:00"},
     {"published_at": "2026-11-27T14:03:00+00:00", "published_at_status": "present"}),
    ({"published_at": "not a date at all"},          # kept as given: never parsed
     {"published_at": "not a date at all", "published_at_status": "present"}),
    ({"published_at": None}, {"published_at": None, "published_at_status": "none"}),
    ({"published_at": ""}, {"published_at": None, "published_at_status": "none"}),
    ({"filing_date": "2026-11-27"}, {"published_at": None, "published_at_status": "absent"}),
    ({"published_at": datetime(2026, 11, 27, tzinfo=timezone.utc)},
     {"published_at": None, "published_at_status": "not_string"}),
    ({"published_at": 1764252180}, {"published_at": None, "published_at_status": "not_string"}),
    (None, {"published_at": None, "published_at_status": "absent"}),
    ("a string event", {"published_at": None, "published_at_status": "absent"}),
    (_Boom(published_at="x"), {"published_at": None, "published_at_status": "error"}),
])
def test_published_at_fields(event, want):
    assert crew.published_at_fields(event) == want


def test_a_long_value_is_capped():
    out = crew.published_at_fields({"published_at": "2" * 500})
    assert out == {"published_at": "2" * crew.PUBLISHED_AT_CAP, "published_at_status": "present"}


def _screen(relevant, event):
    prov = {"code_sha": "abc", "model": "qwen2.5:7b"}
    reply = {"relevant": relevant, "reason": "r", "urgency": "eod", "new_fact": True,
             "provenance": prov}
    with patch("vector_store.store"), \
         patch("agents.screener.screen", return_value=reply) as screen, \
         patch("agents.material_event.deal_state_note"), \
         patch("db.log_signal") as log_signal:
        crew.screen_event_only(event)
    return log_signal.call_args, screen.call_args, prov


@pytest.mark.parametrize("relevant, signal", [(False, "SCREENED_OUT"), (True, "SCREENED_IN")])
def test_both_screen_rows_carry_it_beside_the_item_fields(relevant, signal):
    event = {"ticker": "NVDA", "source": "news", "title": "t", "text": "x",
             "url": "https://example.com/a", "published_at": "2026-11-27T14:03:00+00:00"}
    before = dict(event)
    call, screen_call, prov = _screen(relevant, event)
    assert call.args[1] == signal
    dec = call.kwargs["decision"]
    assert dec["published_at"] == "2026-11-27T14:03:00+00:00"
    assert dec["published_at_status"] == "present"
    assert {k: dec[k] for k in crew.event_item_fields(event)} == crew.event_item_fields(event)
    assert dec["urgency"] == "eod" and dec["new_fact"] is True and "text" not in dec
    # The screener saw the same event, the event is not changed, and the
    # provenance has no published_at key.
    assert screen_call.args[0] is event and event == before
    assert "published_at" not in call.kwargs["provenance"]
    assert "published_at_status" not in call.kwargs["provenance"]


def test_a_source_without_the_key_reads_absent():
    call, _, _ = _screen(False, {"ticker": "NVDA", "source": "edgar", "title": "8-K", "text": ""})
    assert call.kwargs["decision"]["published_at_status"] == "absent"
    assert call.kwargs["decision"]["published_at"] is None


def test_event_item_fields_is_unchanged():
    """Its other users (tasks.py's lost-task rows, the read-through dedup
    key from item_id) see the same keys as before."""
    out = crew.event_item_fields({"source": "news", "title": "t", "url": "u",
                                  "published_at": "2026-11-27T14:03:00+00:00"})
    assert set(out) == {"source", "title", "url", "item_id", "form"}


def test_nothing_reads_the_new_keys():
    hits = []
    for base, dirs, files in os.walk(ROOT):
        rel = os.path.relpath(base, ROOT)
        dirs[:] = [d for d in dirs if not (rel == "." and d in (
            "tests", ".claude", "venv", ".git", "node_modules", ".chromadb", "logs"))]
        for f in files:
            if not f.endswith(".py"):
                continue
            path = os.path.join(base, f)
            try:
                src = open(path, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                continue
            if "published_at_status" in src or "published_at_fields" in src:
                hits.append(os.path.relpath(path, ROOT))
    assert sorted(hits) == ["agents/crew.py", "scripts/shadow_registry_check.py"]
    news_timeline = open(os.path.join(ROOT, "agents", "news_timeline.py")).read()
    assert "decision->>'published_at'" not in news_timeline


def test_the_registry_stage():
    import scripts.shadow_registry_check as reg
    st = {s["stage"]: s for s in reg.STAGES}["screen_published_at"]
    assert st["expect_rows"] == "always" and st["switch"] is None
    assert st["writer"] == ("agents/crew.py", '"published_at_status"')
    assert st["sources"] == ((reg._SIG, "decision ? 'published_at_status'"),)
    assert reg.writer_present(ROOT, st["writer"])
