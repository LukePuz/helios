"""Whole-position risk cap (option (c), 2026-12-01): an ADD is sized
so the held shares' risk to their stop plus the add's stays within
RISK_PCT_PER_TRADE, charged worst case and failing closed. Switch
config.POSITION_RISK_CAP_ENABLED, shipped off: then the check is recorded in
position_risk_cap and sizing is unchanged."""
import itertools
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

import config
import risk_manager

_NO = object()


def _size(held, on, stop, price=100.0, conviction=9, pv=100_000.0, prior=_NO,
          prior_exc=None, qty=None, qty_exc=None, held_strict=None, cap=True,
          resting=_NO, resting_exc=None):
    client = MagicMock()
    client.get_account.return_value = MagicMock(portfolio_value=pv, cash=pv)
    client.get_all_positions.return_value = []
    if qty_exc:
        client.get_open_position.side_effect = qty_exc
    else:
        client.get_open_position.return_value = MagicMock(
            qty=qty if qty is not None else (held / price if price else 0))
    if prior is _NO:            # default: a record below the new stop
        prior = {"stop_price": stop - 10} if held else None
    kw = {"side_effect": prior_exc} if prior_exc else {"return_value": prior}
    if resting is _NO:          # default: one stop covering every held share at the record
        n = qty if qty is not None else (held / price if price else 0)
        resting = [{"qty": n, "stop_price": (prior or {}).get("stop_price")}] if held else []
    rkw = {"side_effect": resting_exc} if resting_exc else {"return_value": resting}
    patches = [patch.object(risk_manager, "_reread_resting_stops", **rkw),patch.object(risk_manager.RiskManager, "calculate_stop", return_value=(stop, "mocked")),
               patch.object(risk_manager.RiskManager, "current_position_value", return_value=held),
               patch.object(risk_manager.RiskManager, "is_halted", return_value=False),
               patch("risk_manager.TRADING_ENV", "paper"),
               patch.object(config, "POSITION_RISK_CAP_ENABLED", on),
               patch("db.get_position_stop", **kw),
               patch("db.get_state", side_effect=lambda k, d=None: {
                   "trading_halted_paper": "false", "high_water_mark_paper": str(pv)}.get(k, d)),
               patch("db.set_state")]
    if held_strict is not None:
        hs = {"side_effect": held_strict} if isinstance(held_strict, Exception) \
            else {"return_value": held_strict}
        patches.append(patch.object(risk_manager.RiskManager, "_held_value_strict", **hs))
    if not cap:
        patches.append(patch.object(risk_manager.RiskManager, "_position_risk_cap", return_value=None))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        return risk_manager.RiskManager(client).size_position(
            "NVDA", conviction=conviction, bucket="Compounder", regime="Risk-On", price=price)


def _strip(d):
    d = dict(d)
    d.pop("position_risk_cap", None)
    d.pop("heat_shadow", None)
    return d


def test_shipped_default_is_off():
    assert config.POSITION_RISK_CAP_ENABLED is False


def test_min_lot_add_over_the_cap_gets_zero_shares_when_on():
    """The NVDA case: 1 held share risks 1.8% to its stop; the 1-share min lot
    alone passes the per-trade cap (1.8%) but the position would risk 3.6%."""
    kw = dict(stop=144.0, price=180.0, conviction=7, pv=2_000.0, prior={"stop_price": 144.0})
    off = _size(180.0, False, **kw)
    assert off["shares_initial"] == 1                      # today's behaviour
    assert off["position_risk_cap"]["would_shares"] == 0
    assert off["position_risk_cap"]["enforced"] is False
    on = _size(180.0, True, **kw)
    assert on["shares_initial"] == 0 and on["cash_blocked"] is False
    assert on["position_risk_cap"]["existing_risk_pct"] == pytest.approx(0.018)
    assert any("Whole-position risk" in f and "no room" in f for f in on["flags"])
    assert "floor_rule" in on


def test_the_add_is_cut_to_the_room_left():
    # 60 held shares x $30 to the stop = 1.8%; $200 of room / $30 = 6 shares.
    kw = dict(stop=70.0, prior={"stop_price": 70.0})
    assert _size(6_000.0, True, **kw)["shares_initial"] == 6
    assert _size(6_000.0, False, **kw)["shares_initial"] == 22


def test_held_shares_are_charged_to_the_lower_existing_stop():
    # record 60, new stop 70: held 60 sh x $40 = 2.4% -> nothing left.
    on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 60.0})
    rec = on["position_risk_cap"]
    assert rec["stop_used_held"] == 60.0 and rec["stop_used_add"] == 70.0
    assert rec["existing_risk_pct"] == pytest.approx(0.024)
    assert on["shares_initial"] == 0


def test_a_gap_below_the_old_stop_charges_the_held_shares_to_the_new_stop():
    # The old stop resting above the price is no protection level: blocked.
    on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 105.0})
    assert on["position_risk_cap"]["read"] == "held shares not fully covered by resting stops"
    assert on["shares_initial"] == 0
    # With a working stop below the price, the held shares go to the new stop.
    on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 105.0},
               resting=[{"qty": 60, "stop_price": 75.0}])
    assert on["position_risk_cap"]["stop_used_held"] == 70.0
    assert on["shares_initial"] == 6


def test_qty_comes_from_the_broker_not_value_over_price():
    # broker mark lags: value 6000 at the sizing price is 60 sh, broker says 66.
    rec = _size(6_000.0, False, stop=70.0, qty=66, prior={"stop_price": 70.0})["position_risk_cap"]
    assert rec["held_shares"] == 66
    assert rec["existing_risk_pct"] == pytest.approx(66 * 30 / 100_000)


@pytest.mark.parametrize("kw,why", [
    (dict(prior=None), "held with no stop record"),
    (dict(prior_exc=RuntimeError("db down")), "stop record unreadable: RuntimeError"),
    (dict(qty_exc=RuntimeError("no position")), "qty unreadable: RuntimeError"),
])
def test_unknowns_fail_closed_when_on_and_are_recorded_when_off(kw, why):
    on = _size(3_000.0, True, stop=80.0, **kw)
    assert on["shares_initial"] == 0
    assert on["position_risk_cap"]["read"] == why
    assert any("could not run" in f for f in on["flags"])
    off = _size(3_000.0, False, stop=80.0, **kw)
    assert off["shares_initial"] == 38
    assert off["position_risk_cap"]["would_shares"] == 0


def test_a_broker_error_read_as_zero_held_fails_closed_when_on():
    on = _size(0.0, True, stop=80.0, held_strict=RuntimeError("broker down"))
    assert on["shares_initial"] == 0
    assert on["position_risk_cap"]["read"] == "held unreadable: RuntimeError"


def test_a_normal_open_is_unchanged():
    on = _size(0.0, True, stop=80.0, held_strict=0.0)
    off = _size(0.0, False, stop=80.0)
    assert on["shares_initial"] == off["shares_initial"] == 55
    assert on["position_risk_cap"] is None and off["position_risk_cap"] is None
    assert _strip(on) == _strip(off)


def test_off_mode_leaves_every_other_key_unchanged():
    for held, stop, prior in ((3_000.0, 80.0, {"stop_price": 75.0}), (6_000.0, 70.0, None),
                              (9_000.0, 70.0, {"stop_price": 60.0})):
        with_cap = _size(held, False, stop=stop, prior=prior)
        without = _size(held, False, stop=stop, prior=prior, cap=False)
        assert _strip(with_cap) == _strip(without)


def test_on_never_sizes_above_off():
    grid = itertools.product((1_000.0, 6_000.0, 9_000.0), (60.0, 80.0, 95.0),
                             (None, {"stop_price": 50.0}, {"stop_price": 90.0}, {"stop_price": 110.0}))
    for held, stop, prior in grid:
        on = _size(held, True, stop=stop, prior=prior)["shares_initial"]
        off = _size(held, False, stop=stop, prior=prior)["shares_initial"]
        assert on <= off, (held, stop, prior, on, off)


def test_a_simulation_with_the_switch_off_makes_no_read():
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = True
    with patch.object(config, "POSITION_RISK_CAP_ENABLED", False), \
         patch("db.get_position_stop") as gs:
        assert rm._position_risk_cap("NVDA", 6_000.0, 100.0, 70.0, 100_000.0, 22) is None
    gs.assert_not_called()


def test_a_stale_stop_record_blocks_an_open_with_an_alert_when_on():
    with patch.object(risk_manager.RiskManager, "_alert_stop_record_no_broker") as al:
        on = _size(0.0, True, stop=80.0, held_strict=risk_manager._StopRecordNoBroker("x"))
    assert on["shares_initial"] == 0
    assert on["position_risk_cap"]["read"] == "stop record but no broker position"
    assert any("buy blocked" in f for f in on["flags"])
    al.assert_called_once_with("NVDA")


def test_a_deferred_resize_keeps_the_buy_when_the_cap_could_not_read():
    import tasks
    sizing = {"shares_initial": 0, "position_risk_cap": {"enforced": True,
                                                          "read": "stop record unreadable: RuntimeError"}}
    rm = MagicMock()
    rm.size_position.return_value = sizing
    with patch("risk_manager.RiskManager", return_value=rm), patch("ibkr.get_client"), \
         patch("agents.market_regime.get_cached_regime", return_value={"regime": "Neutral"}):
        out = tasks._deferred_buy_shares_now({"action": "ADD", "ticker": "NVDA", "conviction": 7,
                                              "risk_json": {"price_at_sizing": 180.0}})
    assert out == tasks._RESIZE_UNREADABLE
    rm.shares_after_concentration.assert_not_called()
    sizing["position_risk_cap"]["read"] = "ok"
    rm.shares_after_concentration.return_value = 0
    with patch("risk_manager.RiskManager", return_value=rm), patch("ibkr.get_client"), \
         patch("agents.market_regime.get_cached_regime", return_value={"regime": "Neutral"}):
        out = tasks._deferred_buy_shares_now({"action": "ADD", "ticker": "NVDA", "conviction": 7,
                                              "risk_json": {"price_at_sizing": 180.0}})
    assert out == 0


def _bare(simulation=False, qty=60.0, qty_exc=None):
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = simulation
    rm._client = MagicMock()
    if qty_exc:
        rm._client.get_open_position.side_effect = qty_exc
    else:
        rm._client.get_open_position.return_value = MagicMock(qty=qty)
    return rm


@pytest.mark.parametrize("args,why", [
    ((6_000.0, 100.0, 100.0, 100_000.0, 22), "no stop below the price"),     # stop at the price
    ((6_000.0, 100.0, None, 100_000.0, 22), "no stop below the price"),
    ((6_000.0, 100.0, 70.0, 0.0, 22), "no portfolio value"),
])
def test_more_closed_branches(args, why):
    with patch.object(config, "POSITION_RISK_CAP_ENABLED", True), \
         patch("db.get_position_stop", return_value={"stop_price": 70.0}):
        rec = _bare()._position_risk_cap("NVDA", *args)
    assert rec["read"] == why and rec["allowed_shares"] == 0 and rec["would_shares"] == 0


@pytest.mark.parametrize("qty", [0, -0.0, float("nan")])
def test_an_unusable_qty_fails_closed(qty):
    with patch.object(config, "POSITION_RISK_CAP_ENABLED", True), \
         patch("db.get_position_stop", return_value={"stop_price": 70.0}):
        rec = _bare(qty=qty)._position_risk_cap("NVDA", 6_000.0, 100.0, 70.0, 100_000.0, 22)
    assert rec["read"].startswith("qty unreadable") and rec["allowed_shares"] == 0


def test_an_unexpected_error_fails_closed():
    with patch.object(config, "POSITION_RISK_CAP_ENABLED", True), \
         patch("db.get_position_stop", return_value={"stop_price": "x"}):
        rec = _bare()._position_risk_cap("NVDA", 6_000.0, 100.0, 70.0, 100_000.0, 22)
    assert rec["read"] == "error: ValueError" and rec["allowed_shares"] == 0


def test_a_simulation_size_position_with_the_switch_off_reads_nothing_new():
    client = MagicMock()
    client.get_account.return_value = MagicMock(portfolio_value=100_000.0, cash=100_000.0)
    client.get_all_positions.return_value = []
    with patch.object(risk_manager.RiskManager, "calculate_stop", return_value=(70.0, "mocked")), \
         patch.object(risk_manager.RiskManager, "current_position_value", return_value=6_000.0), \
         patch.object(risk_manager.RiskManager, "is_halted", return_value=False), \
         patch.object(config, "POSITION_RISK_CAP_ENABLED", False), \
         patch("db.get_position_stop") as gs, \
         patch("db.get_state", side_effect=lambda k, d=None: d), patch("db.set_state"):
        rm = risk_manager.RiskManager(client, simulation=True)
        out = rm.size_position("NVDA", conviction=9, bucket="Compounder", regime="Risk-On", price=100.0)
    assert out["position_risk_cap"] is None
    gs.assert_not_called()
    client.get_open_position.assert_not_called()


def test_on_mode_total_risk_stays_within_the_cap():
    pv, price = 100_000.0, 100.0
    for held, stop, prior, qty in itertools.product((1_000.0, 6_000.0, 9_000.0), (60.0, 80.0, 95.0),
                                                    (50.0, 75.0, 90.0, 110.0), (None, 70.0)):
        out = _size(held, True, stop=stop, prior={"stop_price": prior}, qty=qty)
        rec = out["position_risk_cap"]
        if not rec or rec.get("existing_risk_pct") is None:
            continue
        held_stop = prior if prior < price else stop
        total = rec["held_shares"] * (price - held_stop) + out["shares_initial"] * (price - stop)
        if out["shares_initial"]:
            assert total <= pv * risk_manager.RISK_PCT_PER_TRADE + 1e-6, (held, stop, prior, qty)


def test_the_setup_gates_path_applies_the_cap_when_on():
    sg = {"shares_initial": 22, "stop_loss_price": 70.0, "initial_dollar": 2200.0,
          "dollar_amount": 5000.0, "flags": [], "cash_blocked": False}
    with patch.object(risk_manager, "SETUP_GATES_ENABLED", True), \
         patch.object(risk_manager.RiskManager, "_size_position_setup_gates", side_effect=lambda *a: dict(sg)):
        on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 70.0})
        off = _size(6_000.0, False, stop=70.0, prior={"stop_price": 70.0})
    assert on["shares_initial"] == 6 and on["initial_dollar"] == 600.0
    assert on["dollar_amount"] == 600.0
    assert off["shares_initial"] == 22 and off["position_risk_cap"]["would_shares"] == 6


def test_a_resting_stop_below_the_record_is_charged_when_on():
    # record 70, resting stop 60: held 60 sh x $40 = 2.4% -> blocked.
    on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 70.0},
               resting=[{"qty": 60, "stop_price": 60.0}])
    assert on["position_risk_cap"]["stop_used_held"] == 60.0
    assert on["shares_initial"] == 0


def test_held_shares_not_covered_by_stops_block_when_on():
    on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 70.0},
               resting=[{"qty": 40, "stop_price": 70.0}])
    assert on["position_risk_cap"]["read"] == "held shares not fully covered by resting stops"
    assert on["shares_initial"] == 0


def test_unreadable_resting_stops_block_when_on_and_are_not_read_when_off():
    on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 70.0},
               resting_exc=ConnectionError("no session"))
    assert on["position_risk_cap"]["read"] == "resting stops unreadable: ConnectionError"
    off = _size(6_000.0, False, stop=70.0, prior={"stop_price": 70.0},
                resting_exc=AssertionError("read in off mode"))
    assert off["position_risk_cap"]["read"] == "ok"
    assert off["position_risk_cap"]["would_shares"] == 6


@pytest.mark.parametrize("resting,why", [
    ([{"qty": 60, "stop_price": None}], "resting stop level unreadable"),
    ([{"qty": 60, "stop_price": 101.0}], "held shares not fully covered by resting stops"),
    ([{"qty": 30, "stop_price": 70.0}, {"qty": 30, "stop_price": 100.0}],
     "held shares not fully covered by resting stops"),
])
def test_stops_without_a_known_level_below_the_price_do_not_cover(resting, why):
    on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 85.0}, resting=resting)
    assert on["position_risk_cap"]["read"] == why and on["shares_initial"] == 0


def test_several_stops_together_cover_and_the_lowest_is_charged():
    on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 75.0},
               resting=[{"qty": 30, "stop_price": 75.0}, {"qty": 30, "stop_price": 72.0}])
    rec = on["position_risk_cap"]
    assert rec["read"] == "ok" and rec["resting_covered_qty"] == 60
    assert rec["stop_used_held"] == 72.0


def test_total_risk_with_a_resting_stop_below_the_record():
    pv, price = 100_000.0, 100.0
    for rest in (60.0, 65.0, 72.0):
        out = _size(3_000.0, True, stop=80.0, prior={"stop_price": 78.0},
                    resting=[{"qty": 30, "stop_price": rest}])
        rec = out["position_risk_cap"]
        assert rec["stop_used_held"] == min(78.0, rest)
        total = 30 * (price - rec["stop_used_held"]) + out["shares_initial"] * (price - 80.0)
        assert total <= pv * risk_manager.RISK_PCT_PER_TRADE + 1e-6


def _sg_dict():
    return {"shares_initial": 22, "stop_loss_price": 70.0, "initial_dollar": 2200.0,
            "dollar_amount": 5000.0, "position_size_pct": 0.05, "order_pct": 0.022,
            "max_loss_if_stopped": 660.0, "flags": [], "cash_blocked": True}


def test_the_setup_gates_cut_rewrites_the_size_fields():
    with patch.object(risk_manager, "SETUP_GATES_ENABLED", True), \
         patch.object(risk_manager.RiskManager, "_size_position_setup_gates", side_effect=lambda *a: _sg_dict()):
        on = _size(6_000.0, True, stop=70.0, prior={"stop_price": 70.0})
        blocked = _size(9_000.0, True, stop=70.0, prior={"stop_price": 70.0})
    assert on["shares_initial"] == 6 and on["order_pct"] == 0.006
    assert on["position_size_pct"] == 0.006 and on["dollar_amount"] == 600.0
    assert on["max_loss_if_stopped"] == 180.0
    assert blocked["shares_initial"] == 0 and blocked["cash_blocked"] is False
    assert any("Whole-position risk: 0 shares" in f for f in blocked["flags"])


def test_the_setup_gates_path_in_an_off_mode_simulation_reads_nothing():
    client = MagicMock()
    client.get_account.return_value = MagicMock(portfolio_value=100_000.0, cash=100_000.0)
    with patch.object(risk_manager, "SETUP_GATES_ENABLED", True), \
         patch.object(risk_manager.RiskManager, "_size_position_setup_gates", side_effect=lambda *a: _sg_dict()), \
         patch.object(risk_manager.RiskManager, "current_position_value") as cpv, \
         patch.object(risk_manager.RiskManager, "is_halted", return_value=False), \
         patch.object(config, "POSITION_RISK_CAP_ENABLED", False), \
         patch("db.get_state", side_effect=lambda k, d=None: d), patch("db.set_state"):
        out = risk_manager.RiskManager(client, simulation=True).size_position(
            "NVDA", conviction=9, bucket="Compounder", regime="Risk-On", price=100.0)
    cpv.assert_not_called()
    assert out["position_risk_cap"] is None
    assert {k: v for k, v in out.items() if k != "position_risk_cap"} == _sg_dict()


@pytest.mark.parametrize("read", ["held shares not fully covered by resting stops",
                                  "resting stops unreadable: ConnectionError",
                                  "resting stop level unreadable"])
def test_a_deferred_resize_retries_on_coverage_reads(read):
    import tasks
    rm = MagicMock()
    rm.size_position.return_value = {"shares_initial": 0,
                                     "position_risk_cap": {"enforced": True, "read": read}}
    with patch("risk_manager.RiskManager", return_value=rm), patch("ibkr.get_client"), \
         patch("agents.market_regime.get_cached_regime", return_value={"regime": "Neutral"}):
        out = tasks._deferred_buy_shares_now({"action": "ADD", "ticker": "NVDA", "conviction": 7,
                                              "risk_json": {"price_at_sizing": 180.0}})
    assert out == tasks._RESIZE_UNREADABLE


def test_reread_resting_stops_filters_the_ticker_without_reconnecting():
    orders = [{"ticker": "NVDA", "action": "SELL", "order_type": "STP", "qty": 5, "stop_price": 70.0,
               "status": "Submitted"},
              {"ticker": "AMD", "action": "SELL", "order_type": "STP", "qty": 5, "stop_price": 70.0,
               "status": "Submitted"}]
    with patch("ibkr.get_open_orders", return_value=orders) as go:
        out = risk_manager._reread_resting_stops("NVDA")
    assert [o["ticker"] for o in out] == ["NVDA"]
    assert go.call_args.kwargs == {"timeout": risk_manager._GUARD_REREAD_TIMEOUT_S, "reconnect": False}


def test_the_record_carries_its_version():
    rec = _size(6_000.0, False, stop=70.0, prior={"stop_price": 70.0})["position_risk_cap"]
    assert rec["version"] == 3


def test_an_early_exit_has_no_cap_key_so_the_route_row_marks_it_not_computed():
    out = _size(6_000.0, False, stop=-1901.0, prior={"stop_price": 70.0})   # stop too wide
    assert out["shares_initial"] == 0 and "position_risk_cap" not in out
    assert out.get("position_risk_cap", {"computed": False}) == {"computed": False}


def test_the_option_b_record_never_changes_the_size():
    # held 60 at 100, record 70 (1.8% held risk): room 6 shares. Avg cost 90:
    # held risk to 90 = 0.6%, room 1400 / 30 = 46 -> capped at the 22 requested.
    client_qty = 60.0
    with patch.object(risk_manager.RiskManager, "_held_value_strict", return_value=6_000.0):
        out = _size(6_000.0, True, stop=70.0, prior={"stop_price": 70.0}, qty=client_qty)
    rec = out["position_risk_cap"]
    assert out["shares_initial"] == 6 and rec["allowed_shares"] == 6
    # the helper's position has avg_entry_price 1.0 (MagicMock), below the stop: None
    assert rec["would_shares_stop_at_avg_cost"] is None


def test_the_option_b_record_with_an_avg_cost_above_the_stop():
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = False
    rm._client = MagicMock()
    rm._client.get_open_position.return_value = MagicMock(qty=60.0, avg_entry_price=90.0)
    with patch.object(config, "POSITION_RISK_CAP_ENABLED", False), \
         patch("db.get_position_stop", return_value={"stop_price": 70.0}):
        rec = rm._position_risk_cap("NVDA", 6_000.0, 100.0, 70.0, 100_000.0, 22)
    assert rec["would_shares"] == 6
    assert rec["would_shares_stop_at_avg_cost"] == 22
    rm._client.get_open_position.return_value = MagicMock(qty=60.0, avg_entry_price=120.0)   # a loser
    with patch.object(config, "POSITION_RISK_CAP_ENABLED", False), \
         patch("db.get_position_stop", return_value={"stop_price": 70.0}):
        rec = rm._position_risk_cap("NVDA", 6_000.0, 100.0, 70.0, 100_000.0, 22)
    assert rec["would_shares_stop_at_avg_cost"] is None


@pytest.mark.parametrize("avg,want", [(70.0, None), (100.0, None), (None, None), ("x", None),
                                      (float("nan"), None), (99.0, 22), (90.0, 22)])
def test_the_option_b_record_boundaries(avg, want):
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm.simulation = False
    rm._client = MagicMock()
    rm._client.get_open_position.return_value = MagicMock(qty=60.0, avg_entry_price=avg)
    with patch.object(config, "POSITION_RISK_CAP_ENABLED", False), \
         patch("db.get_position_stop", return_value={"stop_price": 70.0}):
        rec = rm._position_risk_cap("NVDA", 6_000.0, 100.0, 70.0, 100_000.0, 22)
    assert rec["would_shares"] == 6
    assert rec["would_shares_stop_at_avg_cost"] == want


def test_the_option_b_record_in_on_mode_uses_the_charged_held_stop():
    out = _size(6_000.0, True, stop=70.0, prior={"stop_price": 80.0},
                resting=[{"qty": 60, "stop_price": 72.0}])
    rec = out["position_risk_cap"]
    assert rec["stop_used_held"] == 72.0
    assert "would_shares_stop_at_avg_cost" in rec
