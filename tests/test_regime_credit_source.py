"""signals.credit.source / .as_of (batch-1135 row 20, eng-candidates
2026-11-26 #7): which yield-curve input _score_credit used, recorded beside
its score and notes. Record only: with and without the two keys, the
analyst prompt, the regime's reasoning / drivers / risks / missing_inputs,
the helios3d macro slice and its rendered role prompt are byte-identical, and
the six template shas and the env_sha are unchanged. Synthetic inputs only."""
import json
import sys
import types
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from agents import analyst
from agents import market_regime as mr
from helios3d.features.store import FeatureResult
from helios3d.panel import roles

T10Y2Y_OK = {"FEDFUNDS": {"value": 4.1, "date": "2026-11-01"},
             "T10Y2Y": {"value": 0.55, "date": "2026-11-24"},
             "DGS10": {"value": 4.2, "date": "2026-11-24"}, "DGS2": {"value": 3.6, "date": "2026-11-23"},
             "VIXCLS": {"value": 17.0, "date": "2026-11-24"}}
FALLBACK = {**T10Y2Y_OK, "T10Y2Y": {"label": "x", "value": None, "date": None}}
NEITHER = {**FALLBACK, "DGS2": {"label": "x", "value": None, "date": None}}
SIX = {"addon_template_sha": "ea7b89255103", "brief_template_full_sha": "a994de527dcd",
       "brief_template_sha": "2d7efec589d0", "prompt_db_queries_sha": "1ce9c6ccff32",
       "prompt_template_full_sha": "9ff2d21497b2", "prompt_template_sha": "20741dbf0d97"}
NEW = ("source", "as_of")
AS_OF = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)


# ── the record ──────────────────────────────────────────────────────────────

def test_credit_source_branches():
    assert mr._credit_source(T10Y2Y_OK) == {"source": "t10y2y", "as_of": "2026-11-24"}
    # the spread is as fresh as its older input
    assert mr._credit_source(FALLBACK) == {"source": "dgs10_minus_dgs2", "as_of": "2026-11-23"}
    assert mr._credit_source(NEITHER) == {"source": "unavailable", "as_of": None}
    assert mr._credit_source({}) == {"source": "unavailable", "as_of": None}
    assert mr._credit_source(None) == {"source": "unavailable", "as_of": None}
    undated = {**FALLBACK, "DGS10": {"value": 4.2, "date": None}}
    assert mr._credit_source(undated) == {"source": "dgs10_minus_dgs2", "as_of": None}
    assert mr._credit_source({"T10Y2Y": {"value": 0.1, "date": None}}) == {
        "source": "t10y2y", "as_of": None}
    assert mr._credit_source({"T10Y2Y": None}) == {"source": None, "as_of": None}   # never raises
    assert mr.CREDIT_SOURCES == ("t10y2y", "dgs10_minus_dgs2", "unavailable")


@pytest.mark.parametrize("macro", [T10Y2Y_OK, FALLBACK, NEITHER, {}])
def test_source_names_the_branch_score_credit_took(macro):
    score, notes = mr._score_credit(macro)
    src = mr._credit_source(macro)["source"]
    assert src in mr.CREDIT_SOURCES
    if src == "unavailable":
        assert notes == "Credit spread data unavailable"
    elif src == "t10y2y":
        assert f"{macro['T10Y2Y']['value']:.2f}" in notes
    else:
        spread = round(macro["DGS10"]["value"] - macro["DGS2"]["value"], 3)
        assert f"{spread:.2f}" in notes


# ── the packet, with and without the keys ───────────────────────────────────

def _spy_bars(n=220):
    out, d = [], date(2026, 1, 2)
    for i in range(n):
        c = 500 + i * 0.5 + (i % 7) - 3
        out.append({"date": str(d + timedelta(days=i)), "open": c, "high": c + 2, "low": c - 2,
                    "close": c, "volume": 1_000_000 + i})
    return out


def _packet(macro, with_keys=True):
    fake_macro = types.SimpleNamespace(get_macro_snapshot=lambda: macro)
    fake_markov = types.SimpleNamespace(get_markov_packet=lambda: {
        "available": True, "state": "bull", "stickiness": 0.9, "signal": 0.2, "row_samples": 50,
        "notes": "bull"})
    fake_flow = types.SimpleNamespace(get_etf_flows=lambda: (_ for _ in ()).throw(RuntimeError()))
    patches = [patch.object(mr, "_fetch_spy_bars", lambda days=220: _spy_bars()),
               patch.object(mr, "_fetch_watchlist_bars_for_breadth", lambda *a, **k: []),
               patch.object(mr, "completed_bars", lambda b, now=None: b),
               patch.dict(sys.modules, {"ingestion.macro": fake_macro,
                                        "agents.markov_regime": fake_markov,
                                        "ingestion.options_flow": fake_flow}),
               patch("db.log_regime", lambda *a, **k: None)]
    if not with_keys:
        patches.append(patch.object(mr, "_credit_source", lambda m: {}))
    saved = (mr._regime_cache, mr._cache_ts)
    for p in patches:
        p.start()
    try:
        return mr.assess_regime(record_shadow=False)
    finally:
        for p in reversed(patches):
            p.stop()
        mr._regime_cache, mr._cache_ts = saved


def _stored(packet):
    """signals as market_regime_log.signals_json gives them back (JSONB)."""
    return json.loads(json.dumps(packet["signals"], default=str))


@pytest.mark.parametrize("macro", [T10Y2Y_OK, FALLBACK, NEITHER])
def test_keys_are_on_the_credit_signal_only(macro):
    p = _packet(macro)
    assert p["signals"]["credit"] == {**dict(zip(("score", "notes"), mr._score_credit(macro))),
                                      **mr._credit_source(macro)}
    for name, sig in p["signals"].items():
        if name != "credit" and isinstance(sig, dict):
            assert not set(NEW) & set(sig), name
    for text in (p["reasoning"], *p["key_drivers"], *p["key_risks"]):
        assert "t10y2y" not in text and "dgs10_minus_dgs2" not in text and "as_of" not in text


@pytest.mark.parametrize("macro", [T10Y2Y_OK, FALLBACK, NEITHER])
def test_regime_text_and_analyst_prompt_unchanged(macro):
    a, b = _packet(macro), _packet(macro, with_keys=False)
    assert set(NEW) <= set(a["signals"]["credit"]) and not set(NEW) & set(b["signals"]["credit"])
    for k in ("regime", "score", "confidence", "reasoning", "key_drivers", "key_risks",
              "missing_inputs", "trade_style", "portfolio_impact"):
        assert a[k] == b[k], k
    sa = _stored(a)
    for k in NEW:
        sa["credit"].pop(k)
    assert sa == _stored(b)
    cand = {"ticker": "NVDA", "role": "Accelerator", "tier": "Core", "sector": "Semis"}
    with patch.object(analyst, "_build_track_record_text", return_value="TRACK RECORD"):
        pa = analyst._build_prompt(cand, "BRIEF", "THESIS", a, "PHILO")
        pb = analyst._build_prompt(cand, "BRIEF", "THESIS", b, "PHILO")
        # the DB-fallback packet (get_cached_regime) carries the stored signals
        pc = analyst._build_prompt(cand, "BRIEF", "THESIS", {**a, "signals": _stored(a)}, "PHILO")
    assert pa == pb == pc
    assert "SPY Markov state: bull" in pa and a["reasoning"][:200] in pa


# ── helios3d macro_regime: slice and rendered role prompt ───────────────────

class _Features:
    def __init__(self, signals):
        self.signals = signals

    def __call__(self, source, ticker, as_of, **kw):
        rows, safe = [], True
        if source == "regime":
            rows = [{"id": 1, "timestamp": as_of - timedelta(hours=5), "regime": "Neutral",
                     "score": 50, "confidence": 0.2, "signals_json": self.signals,
                     "reasoning": "Regime: Neutral | Score: 50/100"}]
        elif source in ("price_bars_asof", "price_bars"):
            rows, safe = [], source == "price_bars_asof"
        return FeatureResult(source, ticker, as_of, rows, "col", safe, "reason")


@pytest.mark.parametrize("macro", [T10Y2Y_OK, FALLBACK, NEITHER])
def test_helios3d_macro_slice_and_prompt_unchanged(macro):
    a, b = _stored(_packet(macro)), _stored(_packet(macro, with_keys=False))
    assert roles.flatten_signals(a) == roles.flatten_signals(b)
    assert "credit.score" in roles.flatten_signals(a)
    trig = roles.trigger_text("event", {"trigger": {"title": "NVDA beats"}})
    sa = roles.build_slice("macro_regime", "NVDA", AS_OF, get=_Features(a))
    sb = roles.build_slice("macro_regime", "NVDA", AS_OF, get=_Features(b))
    assert sa == sb
    pa, pb = (roles.render_analyst("macro_regime", "NVDA", AS_OF, trig, s) for s in (sa, sb))
    assert pa == pb and roles.prompt_sha(pa) == roles.prompt_sha(pb)
    for word in ("t10y2y", "dgs10_minus_dgs2", "credit.source", "credit.as_of"):
        assert word not in pa


def test_helios3d_skip_at_the_key_cap_and_only_those_paths():
    full = {f"k{i:02d}": i for i in range(roles.SIGNALS_MAX_KEYS - 2)}
    full["credit"] = {"score": 0, "notes": "x"}
    flat = roles.flatten_signals(full)
    assert len(flat) == roles.SIGNALS_MAX_KEYS and "_truncated" not in flat
    full["credit"].update(source="t10y2y", as_of="2026-11-24")
    assert roles.flatten_signals(full) == flat                 # nothing pushed out
    assert {"credit.source", "credit.as_of", "trend.shadow_200"} <= roles.SIGNALS_SKIP
    # the same names elsewhere are ordinary data
    assert roles.flatten_signals({"liquidity": {"source": "x", "as_of": "y"}}) == {
        "liquidity.as_of": "y", "liquidity.source": "x"}


# ── shas ────────────────────────────────────────────────────────────────────

def test_six_template_shas_unchanged():
    assert analyst._template_shas() == SIX


def test_env_sha_unchanged():
    """config.py is not touched. Computed directly (not the per-process cache).
    Under pytest the conftest's env gives 861eac643026 with n 56 (55 before
    RED_FLAG_REVIEW_ENABLED and the TRIM_EXIT_LIVE default change, sell-route)."""
    import config_env
    rec = config_env.env_record(analyst._config_env_names(), analyst._CONFIG_ENV_EXCLUDED)
    assert rec["n"] == 56 and rec["env_sha"] == "861eac643026"
