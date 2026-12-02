"""scripts/batch_verify.py's source_staleness line (roadmap 04bd / 04e9):
WARN-only, from ingestion/source_health.py's live Redis hashes; a source
stale past its per-source threshold (engineering default) is a WARN, a
blocked source a note."""
import importlib.util
import inspect
import os
from datetime import datetime, timedelta, timezone

from ingestion import source_health as sh

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "scripts", "batch_verify.py")
_spec = importlib.util.spec_from_file_location("batch_verify_staleness", _PATH)
bv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bv)

NY = bv.NY
SINCE = datetime(2026, 11, 24, 5, 0, tzinfo=NY)
NOW = datetime(2026, 11, 24, 12, 10, tzinfo=NY)


def _src(stale=False, failing=None, stale_for=None, after=86400.0, outcome="empty",
         lower=False, errors=0, empties=0):
    return {"stale": stale, "failing_for_s": failing, "stale_for_s": stale_for,
            "stale_after_s": after, "stale_for_s_lower_bound": lower, "last_outcome": outcome,
            "consec_error": errors, "consec_empty": empties, "consec_not_ok": errors + empties}


def test_a_source_stale_past_its_threshold_is_a_warn_naming_it():
    rep = {"read": "ok", "sources": {
        "analyst_ratings": _src(True, 12 * 86400, 12 * 86400, 3 * 86400, empties=576),
        "edgar": _src(outcome="ok")}}
    chk = bv.check_source_staleness(rep)
    assert chk["status"] == "WARN" and chk["rows"] == 2
    assert "analyst_ratings (failing 12.0 d >= 3.0 d, stale 12.0 d, 0 error / 576 empty" \
        in chk["why"]
    assert "edgar" not in chk["why"]


def test_none_stale_is_ok():
    rep = {"read": "ok", "sources": {"edgar": _src(outcome="ok"),
                                     "options": _src(False, 3600, 3600, errors=12)}}
    chk = bv.check_source_staleness(rep)
    assert chk["status"] == "OK" and "2 source(s), none stale" in chk["why"]


def test_a_blocked_source_is_a_note_not_a_warn():
    rep = {"read": "ok", "sources": {
        "polygon_snapshot": _src(False, None, 7 * 3600, outcome="blocked", lower=True)}}
    chk = bv.check_source_staleness(rep)
    assert chk["status"] == "OK"
    assert chk["notes"] == ["blocked by the vendor plan (not judged): polygon_snapshot (stale >=7.0 h)"]


def test_unreadable_or_empty_is_a_warn_never_a_fail():
    for rep, why in (({"read": "error: ConnectionError", "sources": {}}, "not read"),
                     (None, "not read"), ({"read": "ok", "sources": {}}, "no source noted yet")):
        chk = bv.check_source_staleness(rep)
        assert chk["status"] == "WARN" and why in chk["why"]


def test_off_is_ok():
    chk = bv.check_source_staleness({"read": "off", "sources": {}})
    assert chk["status"] == "OK" and "off" in chk["why"]


def test_from_the_real_report(monkeypatch):
    """stale_report() into the check, on source_health's own definitions."""
    hashes = {"helios:source_health:live:fred:DGS10": {}}

    class _R:
        def scan_iter(self, match, count=None):
            return [k for k in hashes if k.startswith(match.rstrip("*"))]

        def hgetall(self, key):
            return dict(hashes[key])

    t = datetime(2026, 11, 24, 17, 10, tzinfo=timezone.utc)
    first = (t - timedelta(days=2)).isoformat()
    hashes["helios:source_health:live:fred:DGS10"] = {
        "last_outcome": "empty", "consec_not_ok": "48", "consec_empty": "48",
        "first_poll_at": first, "not_ok_since": first}
    monkeypatch.setattr(sh, "_redis", lambda: _R())
    monkeypatch.setattr("config.SOURCE_HEALTH_RECORD_ENABLED", True)
    monkeypatch.setattr("config.TRADING_ENV", "live")
    chk = bv.check_source_staleness(bv.source_staleness_report(t))
    assert chk["status"] == "WARN"
    assert "fred:DGS10 (failing 2.0 d >= 1.0 d, stale >=2.0 d, 0 error / 48 empty" in chk["why"]


def test_run_checks_adds_the_line_only_when_given_and_main_reads_it():
    names = [c["name"] for c in bv.run_checks([], [], [], [], [], [], {}, SINCE, NOW, "live")[0]]
    assert "source_staleness" not in names
    checks, _ = bv.run_checks([], [], [], [], [], [], {}, SINCE, NOW, "live",
                              source_staleness={"read": "off", "sources": {}})
    assert [c["name"] for c in checks][-1] == "source_staleness"
    assert "source_staleness=source_staleness_report(now)" in inspect.getsource(bv.main)
    text = bv.readout(checks, SINCE, "live", "abc on main (x)", NOW, [])
    assert "| OK | source_staleness |" in text


def test_the_report_only_reads_redis():
    src = inspect.getsource(sh.stale_report) + inspect.getsource(sh._read_hashes)
    for write in ("hset", "hdel", "hincrby", "expire", ".set(", "delete", "pipeline"):
        assert write not in src
