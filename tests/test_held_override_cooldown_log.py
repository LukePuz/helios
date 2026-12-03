"""Log-only WARNING when the held-negative override is skipped for its 4 h
cooldown (roadmap 04f9): ticker, kind and slot age. The skip used to show
only as provenance override_skipped; the routing is unchanged."""
import logging
from unittest.mock import patch

import stop_lock
from agents import screener

_NO = '{"relevant": false, "urgency": "eod", "reason": "no new fact"}'


def _screen(title, source="news", ticker="ANET"):
    with patch("agents.screener._call_ollama", return_value=_NO), patch("feed.emit"), \
         patch("db.get_position_stop", return_value={"entry_price": 1.0}):
        return screener.screen({"ticker": ticker, "source": source, "title": title, "text": "x"})


def _with_ttl(monkeypatch):
    """The conftest fake Redis, plus ttl read from its own test clock."""
    base = type(stop_lock._redis())

    class _TTLRedis(base):
        def ttl(self, key):
            base._expire()
            if key not in base.store:
                return -2
            at = base.expires.get(key)
            return -1 if at is None else int(at - base.clock)

    monkeypatch.setattr(stop_lock, "_redis", lambda: _TTLRedis())
    return base


def _skips(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "held override skipped for the cooldown" in r.getMessage()]


def test_a_cooldown_skip_logs_one_warning_with_kind_and_slot_age(monkeypatch, caplog):
    base = _with_ttl(monkeypatch)
    caplog.set_level(logging.INFO, logger=screener.log.name)
    first = _screen("Arista Networks Stock Falls 2.5% on Nov 25")
    assert first["relevant"] and first["override"] == "held_negative_or_rating"
    assert _skips(caplog) == []
    base.clock += 3900                                          # 1 h 05 min later
    second = _screen("Arista slides with chip peers")
    assert not second["relevant"] and second["override_skipped"] == "cooldown"
    (rec,) = _skips(caplog)
    msg = rec.getMessage()
    assert msg.startswith("[ANET] held override skipped for the cooldown: headline, slot age 1h05m")
    assert "news" in msg and "tone=neg" in msg


def test_rating_slots_log_their_own_kind(monkeypatch, caplog):
    _with_ttl(monkeypatch)
    caplog.set_level(logging.INFO, logger=screener.log.name)
    _screen("Firm down ANET: Buy -> Hold", source="analyst_ratings")
    _screen("Firm2 down ANET: Hold -> Sell", source="analyst_ratings")
    (rec,) = _skips(caplog)
    assert ": rating, slot age 0h00m, analyst_ratings" in rec.getMessage()


def test_no_warning_when_the_override_does_not_apply(caplog):
    caplog.set_level(logging.INFO, logger=screener.log.name)
    _screen("Arista to present at a conference")              # neutral: no override
    _screen("Arista Stock Falls 2.5%")                          # override fires
    assert _skips(caplog) == []


def test_slot_age_is_unknown_when_the_ttl_cannot_be_read(caplog):
    # The conftest fake has no ttl: the warning still logs, and the skip stands.
    caplog.set_level(logging.INFO, logger=screener.log.name)
    _screen("Arista Stock Falls 2.5%")
    r = _screen("Arista slides with chip peers")
    assert r["override_skipped"] == "cooldown" and not r["relevant"]
    (rec,) = _skips(caplog)
    assert "slot age unknown" in rec.getMessage()


def test_slot_age_formats_and_never_raises():
    class _R:
        def __init__(self, ttl):
            self.v = ttl

        def ttl(self, key):
            if isinstance(self.v, Exception):
                raise self.v
            return self.v

    full = screener._HELD_OVERRIDE_COOLDOWN_S
    assert screener._cooldown_slot_age(_R(full), "k") == "0h00m"
    assert screener._cooldown_slot_age(_R(full - 7260), "k") == "2h01m"
    assert screener._cooldown_slot_age(_R(-1), "k") == "unknown"
    assert screener._cooldown_slot_age(_R(None), "k") == "unknown"
    assert screener._cooldown_slot_age(_R(RuntimeError("down")), "k") == "unknown"


def test_the_skip_routes_exactly_as_before(monkeypatch):
    _screen("Arista Stock Falls 2.5%")
    with_log = _screen("Arista slides with chip peers")
    monkeypatch.setattr(screener.log, "warning", lambda *a, **k: None)
    without_log = _screen("Arista slides again with chip peers")
    for k in ("relevant", "urgency", "override", "override_skipped", "model_used"):
        assert with_log.get(k) == without_log.get(k), k
