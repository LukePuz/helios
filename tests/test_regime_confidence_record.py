"""regime and regime_confidence on the sizing record (audit 2026-11-26-2253
#10), record only: crew._route_to_approval copies the regime packet it already
holds beside the multiplier size_position applied. Sizing never reads it; no
DB read, no size_position or risk_manager change. No broker, DB or LLM."""
import inspect
import pathlib
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from agents import crew


def _sizing(shares=4, price=100.0):
    pv = 2_000.0
    return {"shares_initial": shares, "initial_dollar": shares * price, "position_size_pct": 0.25,
            "order_pct": round(shares * price / pv, 4), "initial_entry_pct": 0.55,
            "flags": [], "stop_loss_price": price * 0.9, "regime_multiplier": 0.6}


def _route(regime, sizings=None, swap=False, price=100.0):
    """tests/test_book_heat.py's route harness; with swap, test_crew_routing's
    cash-blocked swap path (the second size_position call)."""
    result = {"ticker": "ANET", "action": "OPEN", "conviction": 7,
              "thesis_bucket": "Compounder", "reasoning": "r"}
    with ExitStack() as st:
        st.enter_context(patch("config.MICRO_TIER_NAME_CAP_ENABLED", False))
        st.enter_context(patch("db.has_active_approval", return_value=False))
        st.enter_context(patch("db.get_last_executed_approval", return_value=None))
        st.enter_context(patch("db.is_near_earnings", return_value=False))
        st.enter_context(patch("catalyst_service.gates.catalyst_gate_check",
                               return_value={"approved": True}))
        st.enter_context(patch("agents.crew._get_price", return_value=price))
        rm_cls = st.enter_context(patch("risk_manager.RiskManager"))
        lpa = st.enter_context(patch("db.log_pending_approval", return_value=-1))
        st.enter_context(patch("db.log_signal"))
        sell = st.enter_context(patch("execution.execute_manual", return_value={"success": True}))
        st.enter_context(patch("market_data.is_market_hours", return_value=True))
        st.enter_context(patch("alerts._send"))
        rm = rm_cls.return_value
        rm.size_position.side_effect = sizings or [_sizing()]
        rm.check_concentration.return_value = {"passed": True, "flags": [],
                                               "ai_infrastructure_total": 0,
                                               "ai_infra_size_cap_pct": None}
        rm.check_correlation.return_value = {"reduce_by": 0}
        rm.micro_name_cap.return_value = None
        if swap:
            rm.would_size_after_swap.return_value = 1
            rm.find_swap_candidate.return_value = {"ticker": "SNOW", "conviction": 4, "qty": 10.0,
                                                   "market_value": 1000.0, "unrealized_pl": 150.0}
        crew._route_to_approval(result, regime, MagicMock())
    return lpa, rm, sell


def _rest(kw):
    """The approval call without the two new keys and the wall-clock
    arrival.sizing_at (an existing shadow stamps the time of each call)."""
    risk = {k: v for k, v in kw["risk_json"].items() if k not in ("regime", "regime_confidence")}
    if isinstance(risk.get("arrival"), dict):
        risk["arrival"] = {k: v for k, v in risk["arrival"].items() if k != "sizing_at"}
    return {**kw, "risk_json": risk}


PACKET = {"regime": "Risk-Off", "score": 38.0, "confidence": 24.0, "trade_style": "x"}


def test_the_record_carries_the_packets_regime_and_confidence():
    lpa, rm, _ = _route(dict(PACKET))
    risk = lpa.call_args.kwargs["risk_json"]
    assert risk["regime"] == "Risk-Off" and risk["regime_confidence"] == 24.0
    assert risk["regime_multiplier"] == 0.6                     # beside it, as size_position set it


def test_size_position_still_gets_only_the_regime_label():
    _, rm, _ = _route(dict(PACKET))
    assert rm.size_position.call_args.args == ("ANET", 7, "Compounder", "Risk-Off", 100.0)
    assert rm.size_position.call_args.kwargs == {}


@pytest.mark.parametrize("conf", [0.0, 24.0, 100.0, None])
def test_the_confidence_changes_nothing_else(conf):
    """The confidence is never read: shares, size, stop and every other key
    (and every other approval field) are the same at any value or none."""
    base, _, _ = _route({k: v for k, v in PACKET.items() if k != "confidence"})
    pkt = dict(PACKET)
    pkt["confidence"] = conf
    other, _, _ = _route(pkt)
    b, o = base.call_args.kwargs, other.call_args.kwargs
    assert b["risk_json"]["regime_confidence"] is None
    assert o["risk_json"]["regime_confidence"] == conf
    assert _rest(o) == _rest(b)
    assert o["risk_json"]["shares_initial"] == b["risk_json"]["shares_initial"] == 4
    assert o["size_pct"] == b["size_pct"] and o["stop_price"] == b["stop_price"]


def test_every_other_sizing_key_is_size_positions_own():
    """Against the sizing dict size_position returned: the route adds the two
    keys and leaves every key it returned as it was."""
    sz = _sizing()
    returned = dict(sz)
    lpa, _, _ = _route(dict(PACKET), sizings=[sz])
    risk = lpa.call_args.kwargs["risk_json"]
    for k, v in returned.items():
        assert risk[k] == v, k


def test_a_packet_without_confidence_gives_none():
    lpa, _, _ = _route({"regime": "Neutral"})
    risk = lpa.call_args.kwargs["risk_json"]
    assert risk["regime"] == "Neutral" and risk["regime_confidence"] is None


def test_the_swap_resize_carries_them_too():
    blocked = {"shares_initial": 0, "flags": ["Allocation too small"], "cash_blocked": True,
               "position_size_pct": 0}
    lpa, rm, sell = _route(dict(PACKET), sizings=[blocked, _sizing(shares=8)], swap=True)
    assert rm.size_position.call_count == 2 and sell.call_args.args[:2] == ("SNOW", "SELL")
    risk = lpa.call_args.kwargs["risk_json"]
    assert risk["shares_initial"] == 8
    assert risk["regime"] == "Risk-Off" and risk["regime_confidence"] == 24.0


def test_the_swap_resize_is_unchanged_by_the_confidence():
    def run(conf):
        blocked = {"shares_initial": 0, "flags": ["Allocation too small"], "cash_blocked": True,
                   "position_size_pct": 0}
        pkt = dict(PACKET)
        pkt["confidence"] = conf
        lpa, rm, _ = _route(pkt, sizings=[blocked, _sizing(shares=8)], swap=True)
        return lpa.call_args.kwargs, rm.size_position.call_args_list
    (a, ca), (b, cb) = run(5.0), run(95.0)
    assert _rest(a) == _rest(b) and ca == cb


# --- the code ----------------------------------------------------------------

def test_the_keys_are_set_only_beside_price_at_sizing():
    src = inspect.getsource(crew._route_to_approval)
    assert src.count('sizing["regime_confidence"] = regime.get("confidence")') == 2
    assert src.count('sizing["regime"] = regime_str') == 2
    assert src.count('regime.get("confidence")') == 2          # no other read of it
    lines = [l.strip() for l in src.splitlines()]
    for i, l in enumerate(lines):
        if l.startswith('sizing["price_at_sizing"] = price'):
            nxt = [x for x in lines[i + 1:i + 6] if x and not x.startswith("#")]
            assert nxt[0].startswith('sizing["regime"] = regime_str')
            assert nxt[1] == 'sizing["regime_confidence"] = regime.get("confidence")'


def test_risk_manager_and_size_position_do_not_mention_it():
    import risk_manager
    root = pathlib.Path(crew.__file__).resolve().parent.parent
    assert "regime_confidence" not in (root / "risk_manager.py").read_text()
    assert "confidence" not in inspect.getsource(risk_manager.RiskManager.size_position)


def test_nothing_reads_the_new_key():
    root = pathlib.Path(crew.__file__).resolve().parent.parent
    hits = []
    for p in list(root.glob("*.py")) + list(root.glob("agents/*.py")) + list(root.glob("scripts/*.py")):
        if "regime_confidence" in p.read_text(errors="ignore"):
            hits.append(p.relative_to(root).as_posix())
    assert hits == ["agents/crew.py"]


def test_crew_is_not_a_template_hash_input():
    from agents import analyst
    assert "agents.crew" not in analyst._BRIEF_MODULES
    assert "_route_to_approval" not in analyst._prompt_template_full_text()


def test_template_shas_unchanged():
    from agents import analyst
    assert analyst._template_shas() == {
        "prompt_template_sha": "6b93fe2037b7", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "c553694b23b4", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}
