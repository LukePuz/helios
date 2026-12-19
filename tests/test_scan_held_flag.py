"""Scan path: analyze_batch sets "held" from the caller's positions read only
when that read succeeded (held_as_of given), so the unheld ADD/HOLD ->
OPEN/WATCH rule applies as on the event path. Audit 2026-12-11 19:20 #3."""
from unittest.mock import MagicMock, patch

from agents import analyst, crew

_AS_OF = "2026-12-11T14:37:00+00:00"


def _batch(cands, positions, held_as_of):
    seen = []

    def fake_analyze(candidate, **kw):
        seen.append(dict(candidate))
        return {"ticker": candidate["ticker"]}

    with patch("context_engine.build_scan_brief", return_value=""), \
         patch("agents.crew._get_price", return_value=None), \
         patch.object(analyst, "analyze", side_effect=fake_analyze):
        analyst.analyze_batch(cands, regime_packet={"regime": "Neutral"},
                              positions=positions, held_as_of=held_as_of)
    return {c["ticker"]: c for c in seen}


def test_good_read_sets_held_both_ways():
    seen = _batch([{"ticker": "PANW"}, {"ticker": "NVDA"}], {"NVDA": {}}, _AS_OF)
    assert seen["PANW"]["held"] is False and seen["PANW"]["held_as_of"] == _AS_OF
    assert seen["NVDA"]["held"] is True and seen["NVDA"]["held_review"] is True


def test_empty_book_from_a_good_read_is_unheld():
    seen = _batch([{"ticker": "PANW"}], {}, _AS_OF)
    assert seen["PANW"]["held"] is False


def test_no_as_of_leaves_held_unset():
    seen = _batch([{"ticker": "PANW"}, {"ticker": "NVDA"}], {"NVDA": {}}, None)
    assert "held" not in seen["PANW"] and "held" not in seen["NVDA"]
    assert seen["NVDA"]["held_review"] is True


def test_caller_held_value_is_kept_and_input_not_mutated():
    cand = {"ticker": "PANW", "held": True}
    seen = _batch([cand], {}, _AS_OF)
    assert seen["PANW"]["held"] is True
    plain = {"ticker": "AMD"}
    _batch([plain], {}, _AS_OF)
    assert plain == {"ticker": "AMD"}


def _process(positions, client_patch):
    batch = MagicMock(return_value=[])
    with patch("agents.market_regime.get_cached_regime", return_value={"regime": "Neutral"}), \
         patch("agents.analyst.analyze_batch", batch), client_patch, \
         patch.object(crew, "_get_positions", MagicMock(return_value=positions)), \
         patch("agents.scan_guard.log_lost_candidates", MagicMock()):
        crew.process_candidates([{"ticker": "PANW", "priority": "HIGH"}])
    return batch.call_args.kwargs


def test_process_candidates_passes_as_of_only_on_a_good_read():
    kw = _process({"NVDA": {}}, patch("ibkr.IBKRClient", MagicMock()))
    assert isinstance(kw["held_as_of"], str)
    kw = _process(None, patch("ibkr.IBKRClient", MagicMock()))          # unreadable book
    assert kw["held_as_of"] is None and kw["positions"] == {}
    kw = _process({}, patch("ibkr.IBKRClient", side_effect=ConnectionError("down")))
    assert kw["held_as_of"] is None



def test_positions_none_with_as_of_leaves_held_unset():
    seen = _batch([{"ticker": "PANW"}], None, _AS_OF)
    assert "held" not in seen["PANW"]


def test_held_fields_do_not_reach_the_prompt():
    regime = {"regime": "Neutral", "score": 50}
    base = {"ticker": "PANW", "role": "Accelerator", "tier": "Watch", "sector": "Software"}
    p0 = analyst._build_prompt(base, "BRIEF", "THESIS", regime, "PHILO")
    for held in (True, False):
        p1 = analyst._build_prompt({**base, "held": held, "held_as_of": _AS_OF},
                                   "BRIEF", "THESIS", regime, "PHILO")
        assert p1 == p0
