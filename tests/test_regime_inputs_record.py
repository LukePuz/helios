"""regime_used carries the regime packet's missing inputs and why vix_gap is
or isn't set (record-only; analyst._regime_inputs_record; audit 2026-11-27
16:53 #1). Nothing reads either key, the other regime_used keys are
unchanged, and the template shas don't cover the functions."""
import inspect
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from agents import analyst

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _cached(vix, age_s=30, error=None):
    at = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()
    return lambda: {"vix": vix, "at": at, "error": error}


def _packet(vix=16.61, missing=(), with_key=True):
    sig = {"volatility": {"vix": vix}, "last_bar_date": "2026-11-27"}
    if with_key:
        sig["missing_inputs"] = list(missing)
    return {"regime": "Neutral", "score": 42.0, "timestamp": "2026-11-27T22:01:00+00:00",
            "signals": sig}


def _record(monkeypatch, rp, live=28.18, **kw):
    monkeypatch.setattr(analyst, "_vix_cache_get", _cached(live, **kw))
    with patch("db.get_trade_ladder", return_value={}):
        return analyst._decision_inputs_record("NVDA", rp)["regime_used"]


@pytest.mark.parametrize("vix, live, want", [
    (16.61, 28.18, "ok"),
    (None, 28.18, "regime_vix_missing"),      # the 17:01 FRED outage shape
    (16.61, None, "live_vix_missing"),
    (None, None, "both_missing"),
])
def test_vix_gap_reason(monkeypatch, vix, live, want):
    ru = _record(monkeypatch, _packet(vix, ["volatility"] if vix is None else []), live=live)
    assert ru["vix_gap_reason"] == want
    assert (ru["vix_gap"] is not None) is (want == "ok")


def test_a_stale_live_vix_reads_live_missing(monkeypatch):
    ru = _record(monkeypatch, _packet(), live=25.0, age_s=400)
    assert ru["vix_live_status"] == "stale" and ru["vix_gap_reason"] == "live_vix_missing"


def test_no_cache_reads_live_missing():
    with patch("db.get_trade_ladder", return_value={}):
        ru = analyst._decision_inputs_record("NVDA", _packet())["regime_used"]   # conftest: no Redis value
    assert ru["vix_live_status"] == "no_cache" and ru["vix_gap_reason"] == "live_vix_missing"


@pytest.mark.parametrize("rp", [None, {}])
def test_no_regime(monkeypatch, rp):
    ru = _record(monkeypatch, rp)
    assert ru["vix_gap_reason"] == "no_regime" and ru["regime_missing_inputs"] is None
    assert ru["label"] is None and ru["vix_regime"] is None


def test_the_missing_inputs_are_copied_as_given(monkeypatch):
    rp = _packet(None, ["volatility", "liquidity"])
    ru = _record(monkeypatch, rp)
    assert ru["regime_missing_inputs"] == ["volatility", "liquidity"]
    assert ru["regime_missing_inputs"] is not rp["signals"]["missing_inputs"]   # a copy
    assert _record(monkeypatch, _packet())["regime_missing_inputs"] == []


def test_a_packet_without_the_key_reads_absent(monkeypatch):
    """Sector regime rows' signals carry no missing_inputs."""
    ru = _record(monkeypatch, _packet(with_key=False))
    assert ru["regime_missing_inputs"] == "absent" and ru["vix_gap_reason"] == "ok"
    rp = {"regime": "Risk-Off", "score": 36.0, "regime_source": "gics_sector:XLK"}
    assert _record(monkeypatch, rp)["regime_missing_inputs"] == "absent"


def test_a_non_list_value_is_none(monkeypatch):
    rp = _packet()
    rp["signals"]["missing_inputs"] = "volatility"
    ru = _record(monkeypatch, rp)
    assert ru["regime_missing_inputs"] is None and ru["vix_gap_reason"] == "ok"


def test_it_never_raises():
    class Bad(dict):
        def get(self, *a, **k):
            raise RuntimeError("bad packet")
    assert analyst._regime_inputs_record(Bad(regime="x"), {}) == {
        "regime_missing_inputs": None, "vix_gap_reason": None}
    assert analyst._regime_inputs_record(_packet(), None)["vix_gap_reason"] is None


def test_the_other_keys_and_the_packet_are_unchanged(monkeypatch):
    rp = _packet(None, ["volatility"])
    before = repr(rp)
    ru = _record(monkeypatch, rp)
    assert repr(rp) == before
    assert list(ru) == ["label", "score", "source", "timestamp", "last_bar_date", "vix_regime",
                        "vix_live", "vix_live_at", "vix_gap", "vix_live_status",
                        "regime_missing_inputs", "vix_gap_reason"]
    assert (ru["label"], ru["score"], ru["vix_regime"], ru["vix_live"], ru["vix_gap"]) == \
        ("Neutral", 42.0, None, 28.18, None)


def test_the_reasons_are_the_listed_five():
    assert analyst.VIX_GAP_REASONS == ("ok", "regime_vix_missing", "live_vix_missing",
                                       "both_missing", "no_regime")
    src = inspect.getsource(analyst._regime_inputs_record)
    for r in analyst.VIX_GAP_REASONS:
        assert f'"{r}"' in src


def test_the_market_regime_key_is_the_packets():
    src = open(os.path.join(ROOT, "agents", "market_regime.py")).read()
    assert '"missing_inputs": missing_inputs,' in src
    assert src.count('"missing_inputs": missing_inputs,') == 2     # top level and signals


def test_the_template_shas_do_not_cover_it():
    text = analyst._prompt_template_full_text()
    assert "_regime_inputs_record" not in text and "vix_gap_reason" not in text
    assert "agents.analyst" not in analyst._BRIEF_MODULES
    assert "_regime_inputs_record" not in inspect.getsource(analyst._addon_instructions)


def test_nothing_reads_the_new_keys():
    hits = []
    for base, dirs, files in os.walk(ROOT):
        rel = os.path.relpath(base, ROOT)
        dirs[:] = [d for d in dirs if not (rel == "." and d in (
            "tests", ".claude", "venv", ".git", "node_modules", ".chromadb", "logs"))]
        for f in files:
            if f.endswith(".py"):
                try:
                    src = open(os.path.join(base, f), encoding="utf-8").read()
                except (OSError, UnicodeDecodeError):
                    continue
                if "vix_gap_reason" in src or "regime_missing_inputs" in src:
                    hits.append(os.path.relpath(os.path.join(base, f), ROOT))
    assert sorted(hits) == ["agents/analyst.py", "scripts/shadow_registry_check.py"]


def test_the_registry_stage():
    import scripts.shadow_registry_check as reg
    st = {s["stage"]: s for s in reg.STAGES}["regime_inputs"]
    assert st["expect_rows"] == "conditional" and st["switch"] is None
    assert st["trigger"] == (reg._SIG, "provenance ? 'regime_used'")
    assert st["sources"] == ((reg._SIG, "provenance->'regime_used' ? 'vix_gap_reason'"),)
    assert reg.writer_present(ROOT, st["writer"])
