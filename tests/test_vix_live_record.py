"""Verdict provenance puts live ^VIX next to the regime row's VIX (audit
2026-11-07 17:17 #2), read from the Redis value tasks.cache_live_vix keeps
fresh (no Yahoo call or thread on the verdict path; roadmap 04e). Log-only."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from agents import analyst
import tasks


def _cached(vix, age_s=30, error=None):
    at = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()
    return lambda: {"vix": vix, "at": at, "error": error}


def test_gap_between_live_and_regime_vix(monkeypatch):
    monkeypatch.setattr(analyst, "_vix_cache_get", _cached(25.4))
    rec = analyst._vix_live_record(16.61)
    assert rec["vix_regime"] == 16.61 and rec["vix_live"] == 25.4 and rec["vix_gap"] == 8.79
    assert rec["vix_live_at"] and rec["vix_live_status"] == "ok"


def test_stale_missing_failed_and_read_errors(monkeypatch):
    monkeypatch.setattr(analyst, "_vix_cache_get", _cached(25.4, age_s=400))
    rec = analyst._vix_live_record(16.0)
    assert rec["vix_live"] is None and rec["vix_live_status"] == "stale" and rec["vix_live_at"]
    monkeypatch.setattr(analyst, "_vix_cache_get", _cached(None, error="RuntimeError"))
    assert analyst._vix_live_record(16.0)["vix_live_status"] == "RuntimeError"
    monkeypatch.setattr(analyst, "_vix_cache_get", lambda: (_ for _ in ()).throw(ConnectionError()))
    assert analyst._vix_live_record(16.0)["vix_live_status"] == "read_error:ConnectionError"


def test_no_cache_is_countable():
    rec = analyst._vix_live_record(16.0)          # conftest: no Redis value
    assert rec["vix_live_status"] == "no_cache" and "error" not in rec and rec["vix_regime"] == 16.0


def test_decision_inputs_carry_it(monkeypatch):
    monkeypatch.setattr(analyst, "_vix_cache_get", _cached(28.18))
    rp = {"regime": "Neutral", "score": 43, "signals": {"volatility": {"vix": 16.61}}}
    with patch("db.get_trade_ladder", return_value={}):
        rec = analyst._decision_inputs_record("NVDA", rp)
    assert rec["regime_used"]["vix_gap"] == 11.57 and rec["regime_used"]["label"] == "Neutral"


def test_the_task_writes_the_cache():
    client = MagicMock()
    with patch("redis.Redis.from_url", return_value=client), \
         patch("agents.market_regime.get_intraday_vix", return_value=float("nan")):
        rec = tasks.cache_live_vix()
    assert rec["vix"] is None and rec["error"] == "non_finite"
    key, raw = client.set.call_args.args
    assert key == analyst.VIX_LIVE_KEY and json.loads(raw)["error"] == "non_finite"
    assert client.set.call_args.kwargs["ex"] == 900
    with patch("redis.Redis.from_url", return_value=client), \
         patch("agents.market_regime.get_intraday_vix", return_value=24.1):
        assert tasks.cache_live_vix()["vix"] == 24.1
    with patch("redis.Redis.from_url", side_effect=ConnectionError()):
        assert tasks.cache_live_vix() is None


def test_beat_entry():
    e = tasks.app.conf.beat_schedule["cache-live-vix"]
    assert e["task"] == "tasks.cache_live_vix" and e["options"]["queue"] == tasks.INGESTION_QUEUE


# ── a failed fetch keeps the last good value (roadmap 04em #5) ──────────────

class _Redis:
    def __init__(self, rec=None):
        self.v = None if rec is None else json.dumps(rec)
        self.sets = []

    def get(self, key):
        assert key == analyst.VIX_LIVE_KEY
        return self.v

    def set(self, key, raw, ex=None):
        assert key == analyst.VIX_LIVE_KEY
        self.v = raw
        self.sets.append((json.loads(raw), ex))


def _run(client, vix):
    fetch = {"side_effect": vix} if isinstance(vix, Exception) else {"return_value": vix}
    with patch("redis.Redis.from_url", return_value=client), \
         patch("agents.market_regime.get_intraday_vix", **fetch):
        return tasks.cache_live_vix()


def _ago(s):
    return (datetime.now(timezone.utc) - timedelta(seconds=s)).isoformat()


def test_a_failure_after_a_good_value_keeps_it_with_its_own_time():
    at = _ago(120)
    client = _Redis({"vix": 21.5, "at": at, "error": None})
    rec = _run(client, None)
    assert rec["vix"] == 21.5 and rec["at"] == at and rec["error"] == "none"
    assert rec["fetch_failed_at"] > at
    assert client.sets == [(rec, 900)]
    rec2 = _run(client, RuntimeError("possibly delisted"))       # a second failure
    assert rec2["vix"] == 21.5 and rec2["at"] == at and rec2["error"] == "RuntimeError"
    assert rec2["fetch_failed_at"] >= rec["fetch_failed_at"]
    rec3 = _run(client, float("nan"))
    assert rec3["vix"] == 21.5 and rec3["at"] == at and rec3["error"] == "non_finite"


def test_a_failure_with_no_good_value_writes_the_failed_record():
    for prev in (None, {"vix": None, "at": _ago(60), "error": "none"},
                 {"vix": 21.5, "at": _ago(900), "error": None},          # too old to keep
                 "not json"):
        client = _Redis(prev) if not isinstance(prev, str) else _Redis()
        if isinstance(prev, str):
            client.v = prev
        rec = _run(client, None)
        assert rec["vix"] is None and rec["error"] == "none" and "fetch_failed_at" not in rec
        assert client.sets[-1] == (rec, 900)


def test_the_next_good_fetch_writes_a_clean_record():
    client = _Redis({"vix": 21.5, "at": _ago(120), "error": "none", "fetch_failed_at": _ago(10)})
    rec = _run(client, 22.75)
    assert rec["vix"] == 22.75 and rec["error"] is None and "fetch_failed_at" not in rec
    assert client.sets[-1][0] == rec


def test_a_good_fetch_does_not_read_the_previous_value():
    client = MagicMock()
    _run(client, 19.0)
    client.get.assert_not_called()


def test_a_failed_read_of_the_previous_value_still_writes():
    client = _Redis({"vix": 21.5, "at": _ago(60), "error": None})
    client.get = MagicMock(side_effect=ConnectionError())
    rec = _run(client, None)
    assert rec["vix"] is None and client.sets[-1] == (rec, 900)


def test_the_reader_gives_ok_and_the_failure_time_within_300_s_and_stale_after(monkeypatch):
    failed = _ago(5)
    monkeypatch.setattr(analyst, "_vix_cache_get",
                        lambda: {"vix": 21.5, "at": _ago(200), "error": "none",
                                 "fetch_failed_at": failed})
    rec = analyst._vix_live_record(16.0)
    assert rec["vix_live_status"] == "ok" and rec["vix_live"] == 21.5 and rec["vix_gap"] == 5.5
    assert rec["vix_live_fetch_failed_at"] == failed
    monkeypatch.setattr(analyst, "_vix_cache_get",
                        lambda: {"vix": 21.5, "at": _ago(400), "error": "none",
                                 "fetch_failed_at": failed})
    rec = analyst._vix_live_record(16.0)
    assert rec["vix_live_status"] == "stale" and rec["vix_live"] is None
    assert rec["vix_live_fetch_failed_at"] == failed


def test_the_reader_omits_the_key_without_a_failure(monkeypatch):
    monkeypatch.setattr(analyst, "_vix_cache_get", _cached(25.4))
    assert "vix_live_fetch_failed_at" not in analyst._vix_live_record(16.0)
    monkeypatch.setattr(analyst, "_vix_cache_get", _cached(None, error="none"))
    rec = analyst._vix_live_record(16.0)
    assert rec["vix_live_status"] == "none" and "vix_live_fetch_failed_at" not in rec
