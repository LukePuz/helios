"""books.plans, books.scoring, books.neutral: pure planning logic."""

from datetime import datetime, timedelta, timezone

import pytest

from books import neutral, plans, scoring


# ---------------------------------------------------------------- scoring

def _verdict(conv=6, subs=(4, 5, 3, 5), up=20.0, down=-10.0, age_days=1):
    mo = {"conviction": conv, "expected_return_pct": up, "expected_downside_pct": down,
          "action": "HOLD"}
    mo.update(dict(zip(scoring.SUBSCORES, subs)))
    return {"conviction": conv, "model_output": mo, "signal": "WATCH",
            "timestamp": datetime.now(timezone.utc) - timedelta(days=age_days)}


def test_scorers():
    f = scoring.features(_verdict())
    assert scoring.score(f, "conviction") == 6
    assert scoring.score(f, "conviction_subscores") == pytest.approx(6 + 1.7)
    assert scoring.score(f, "conviction_udr") == pytest.approx(6 * 2.0)


def test_scorer_missing_inputs_give_none():
    f = scoring.features(_verdict(subs=(4, None, 3, 5), down=None))
    assert scoring.score(f, "conviction_subscores") is None
    assert scoring.score(f, "conviction_udr") is None
    assert scoring.score(scoring.features({"model_output": {}}), "conviction") is None


def test_udr_capped_and_positive_downside_ignored():
    assert scoring.score(scoring.features(_verdict(up=100, down=-1)), "conviction_udr") == 30
    assert scoring.features(_verdict(down=5.0))["udr"] is None


def test_fresh():
    assert scoring.fresh(_verdict(age_days=1), 3)
    assert not scoring.fresh(_verdict(age_days=5), 3)
    assert not scoring.fresh({"timestamp": None}, 3)


# ---------------------------------------------------------------- neutral

def _bars(rets, start=100.0):
    out, p = [], start
    out.append({"date": "d000", "close": p})
    for i, r in enumerate(rets, 1):
        p *= 1 + r
        out.append({"date": f"d{i:03d}", "close": p})
    return out


def test_beta_recovers_slope():
    import random
    rnd = random.Random(3)
    b = [rnd.gauss(0, 0.01) for _ in range(150)]
    s = [1.5 * x + rnd.gauss(0, 0.002) for x in b]
    assert neutral.beta(_bars(s), _bars(b)) == pytest.approx(1.5, abs=0.08)
    assert neutral.beta(_bars(s[:10]), _bars(b[:10])) is None
    assert neutral.beta(_bars(s), _bars(b), shrink=1.0) == pytest.approx(1.0)


def test_daily_returns_breaks_on_bad_close():
    bars = [{"date": "a", "close": 10}, {"date": "b", "close": float("nan")},
            {"date": "c", "close": 11}, {"date": "d", "close": 12.1}]
    r = neutral.daily_returns(bars)
    assert set(r) == {"d"} and r["d"] == pytest.approx(0.1)


# ---------------------------------------------------------------- portfolio

def test_portfolio_low_score_still_gets_weight():
    scores = {"A": 7, "B": 6, "C": 5}
    prices = {"A": 10.0, "B": 10.0, "C": 10.0}
    p = plans.plan_portfolio(scores, prices, 10000, floor_pct=0, cap_pct=100, cash_buffer_pct=0)
    w = {h.ticker: h.weight_pct for h in p.holdings}
    assert w["A"] > w["B"] > w["C"] > 0
    assert sum(w.values()) == pytest.approx(100, abs=0.2)


def test_portfolio_top_n_and_drops():
    scores = {t: s for t, s in zip("ABCDEFGH", [8, 7, 7, 6, 6, 5, 5, 4])}
    prices = {t: 20.0 for t in scores}
    p = plans.plan_portfolio(scores, prices, 10000, n_target=5)
    assert len(p.holdings) == 5
    assert {d["ticker"] for d in p.dropped if d["reason"] == "below_top_n"} == {"F", "G", "H"}
    assert p.holdings[0].ticker == "A"


def test_portfolio_one_share_rule_and_expensive_drop():
    # nav 1800: cap 15% = 270. B's target rounds to 0 shares, but one share (200)
    # is within the cap -> 1 share. C costs 900 (50% of nav) -> dropped first.
    scores = {"A": 7, "B": 5, "C": 6, **{t: 7 for t in "DEF"}}
    prices = {"A": 20.0, "B": 200.0, "C": 900.0, **{t: 20.0 for t in "DEF"}}
    p = plans.plan_portfolio(scores, prices, 1800, floor_pct=3, cap_pct=15)
    got = {h.ticker: h.shares for h in p.holdings}
    assert got.get("B") == 1
    assert all(h.weight_pct <= 15 + 1e-9 for h in p.holdings)
    assert "C" not in got
    assert any(d["ticker"] == "C" and d["reason"] == "one_share_above_cap" for d in p.dropped)


def test_portfolio_never_overspends_budget():
    scores = {t: 5 for t in "ABCDEFGHIJ"}
    prices = {t: 170.0 for t in scores}
    nav = 1800
    p = plans.plan_portfolio(scores, prices, nav, cash_buffer_pct=5)
    spend = sum(h.shares * prices[h.ticker] for h in p.holdings)
    assert spend <= 0.95 * nav + 1e-6
    assert all(h.shares >= 1 for h in p.holdings)


def test_portfolio_floor_and_cap():
    scores = {"A": 10, **{t: 1 for t in "BCDEFGHIJ"}}
    prices = {t: 1.0 for t in scores}
    p = plans.plan_portfolio(scores, prices, 100000, floor_pct=3, cap_pct=15, cash_buffer_pct=0)
    tw = {h.ticker: h.target_pct for h in p.holdings}
    assert tw["A"] == pytest.approx(15, abs=1e-6)
    assert min(tw.values()) >= 3 - 1e-9
    assert sum(tw.values()) == pytest.approx(100, abs=1e-6)


def test_portfolio_record_has_no_dollar_keys():
    p = plans.plan_portfolio({"A": 6}, {"A": 10.0}, 1000)
    rec = p.to_record()
    flat = repr(rec)
    assert "nav" not in rec and "price" not in flat and "$" not in flat


# ---------------------------------------------------------------- pairs

GROUPS = {"NVDA": "Semis", "AMD": "Semis", "MU": "Semis", "MSFT": "Soft", "NOW": "Soft",
          "AMZN": "Retail"}


def test_pairs_long_top_short_bottom_per_group():
    scores = {"NVDA": 7, "AMD": 5, "MU": 6, "MSFT": 6, "NOW": 6, "AMZN": 7}
    prices = {t: 100.0 for t in scores}
    p = plans.plan_pairs(scores, prices, GROUPS, {}, 10000)
    planned = [x for x in p.pairs if x["status"] == "planned"]
    assert [(x["long"], x["short"]) for x in planned] == [("NVDA", "AMD")]
    assert any(x["group"] == "Soft" and x["status"] == "spread_too_small" for x in p.pairs)
    sides = {h.ticker: h.side for h in p.holdings}
    assert sides == {"NVDA": "LONG", "AMD": "SHORT"}


def test_pairs_dollar_neutral_and_short_flag():
    scores = {"NVDA": 7, "AMD": 5}
    prices = {"NVDA": 180.0, "AMD": 120.0}
    p = plans.plan_pairs(scores, prices, GROUPS, {}, 1800)
    assert p.short_allowed is False
    pr = [x for x in p.pairs if x["status"] == "planned"][0]
    assert pr["short_shares"] == 7               # floor(900 / 120)
    assert pr["long_shares"] == round(7 * 120 / 180)
    assert abs(pr["net_pct"]) < 100 * 180 / 1800  # within one long share


def test_pairs_beta_hedge_scales_long_leg():
    scores = {"NVDA": 7, "AMD": 5}
    prices = {"NVDA": 100.0, "AMD": 100.0}
    d = plans.plan_pairs(scores, prices, GROUPS, {"NVDA": 2.0, "AMD": 1.0}, 100000, hedge="dollar")
    b = plans.plan_pairs(scores, prices, GROUPS, {"NVDA": 2.0, "AMD": 1.0}, 100000, hedge="beta")
    dl = [h for h in d.holdings if h.side == "LONG"][0].shares
    bl = [h for h in b.holdings if h.side == "LONG"][0].shares
    assert bl == pytest.approx(dl / 2, abs=1)
    assert b.pairs[0]["net_beta_pct"] == pytest.approx(0, abs=0.5)


def test_pairs_unaffordable_short_leg():
    p = plans.plan_pairs({"NVDA": 7, "AMD": 5}, {"NVDA": 100.0, "AMD": 2000.0}, GROUPS, {}, 1800)
    assert p.pairs[0]["status"] == "short_leg_unaffordable"
    assert p.holdings == []


# ---------------------------------------------------------------- rank long-short

def test_rank_ls_industry_demeaned_and_dollar_neutral():
    scores = {"NVDA": 8, "AMD": 4, "MU": 6, "MSFT": 7, "NOW": 5, "AMZN": 9}
    prices = {t: 10.0 for t in scores}
    p = plans.plan_rank_ls(scores, prices, GROUPS, {}, 100000, k=2)
    longs = {h.ticker for h in p.holdings if h.side == "LONG"}
    shorts = {h.ticker for h in p.holdings if h.side == "SHORT"}
    assert longs == {"NVDA", "MSFT"} and shorts == {"AMD", "NOW"}
    assert "AMZN" not in longs | shorts             # alone in its group
    assert p.net_pct() == pytest.approx(0, abs=0.05)
    assert p.gross_pct() == pytest.approx(100, abs=0.05)


def test_rank_ls_beta_hedge():
    scores = {"NVDA": 8, "AMD": 4, "MSFT": 7, "NOW": 5}
    prices = {t: 1.0 for t in scores}
    betas = {"NVDA": 2.0, "AMD": 1.0, "MSFT": 1.0, "NOW": 1.0}
    p = plans.plan_rank_ls(scores, prices, GROUPS, betas, 1_000_000, k=2, hedge="beta")
    exp = sum(h.weight_pct * betas[h.ticker] for h in p.holdings)
    assert exp == pytest.approx(0, abs=0.01)


def test_rank_ls_no_legs():
    p = plans.plan_rank_ls({"AMZN": 5}, {"AMZN": 10.0}, GROUPS, {}, 1000)
    assert p.holdings == [] and "no_long_or_short_leg" in p.notes


def test_portfolio_cap_is_hard_rest_is_cash():
    p = plans.plan_portfolio({"A": 7, "B": 6}, {"A": 1.0, "B": 1.0}, 10000, cap_pct=15)
    assert all(h.target_pct == pytest.approx(15) for h in p.holdings)
    assert p.gross_pct() <= 30 + 1e-9
