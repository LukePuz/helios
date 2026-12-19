"""Record-only regime shadow: what the score and label would be on the cached
live VIX when FRED VIXCLS is missing (audit 2026-12-11 19:20 #2)."""
from datetime import datetime, timedelta, timezone

from agents import market_regime as mr
from helios3d.panel import roles

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
RAWS = {"trend": -1, "volatility": 0, "liquidity": 0, "credit": 0, "breadth": -1,
        "volume": 0, "markov": 0}


def _rec(cache):
    return mr._vix_live_fallback_record(RAWS, -1, -1, 40.0, "Neutral", now=NOW,
                                        cache_get=lambda: cache)


def test_fresh_live_vix_rescored():
    r = _rec({"vix": 26.0, "at": (NOW - timedelta(seconds=60)).isoformat(), "error": None})
    vol, _ = mr._score_volatility(26.0, -1, -1)
    w = sum(v * mr._WEIGHTS[k] for k, v in RAWS.items() if k != "volatility") + vol * mr._WEIGHTS["volatility"]
    assert r["status"] == "ok" and r["vix_live"] == 26.0 and r["volatility_score"] == vol
    assert r["score"] == mr._normalize(w) and r["regime"] == mr._regime_from_score(r["score"])
    assert (r["live_score"], r["live_regime"]) == (40.0, "Neutral")


def test_stale_missing_and_errors_not_scored():
    assert _rec(None)["status"] == "no_cache"
    old = _rec({"vix": 26.0, "at": (NOW - timedelta(seconds=600)).isoformat()})
    assert old["status"] == "stale" and old["score"] is None
    assert _rec({"vix": None, "at": NOW.isoformat(), "error": "non_finite"})["status"] == "non_finite"

    def boom():
        raise ConnectionError("down")
    r = mr._vix_live_fallback_record(RAWS, -1, -1, 40.0, "Neutral", now=NOW, cache_get=boom)
    assert r["status"] == "read_error:ConnectionError" and r["score"] is None


def test_malformed_cache_never_raises():
    r = _rec({"vix": "x", "at": NOW.isoformat()})
    assert r["score"] is None and r.get("error")


def test_panel_skips_the_shadow():
    assert "volatility.vix_live_fallback" in roles.SIGNALS_SKIP
    flat = roles.flatten_signals({"volatility": {"score": 0, "vix": None,
                                                 "vix_live_fallback": {"status": "ok", "score": 33}}})
    assert not any(k.startswith("volatility.vix_live_fallback") for k in flat)
    assert "volatility.score" in flat
