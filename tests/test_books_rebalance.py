"""books/rebalance.py: whole-share orders from what is held to a new target,
and the day-to-day replay that counts them."""
import pytest

from books import rebalance as rb


def _t(ticker, shares, pct):
    return {"ticker": ticker, "shares": shares, "target_pct": pct}


P = {"A": 10.0, "B": 20.0, "C": 50.0}


def test_from_cash_buys_by_target_weight_while_cash_lasts():
    got = rb.orders({}, 100.0, [_t("A", 4, 40), _t("C", 1, 50), _t("B", 2, 10)], P)
    assert [(o["ticker"], o["side"], o["shares"]) for o in got] == [("C", "BUY", 1), ("A", "BUY", 4)]


def test_a_name_that_left_is_sold_first_and_funds_the_buy():
    got = rb.orders({"C": 2}, 0.0, [_t("A", 9, 90)], P)
    assert [(o["ticker"], o["side"], o["shares"], o["why"]) for o in got] == [
        ("C", "SELL", 2, "left_target"), ("A", "BUY", 9, "new_name")]


@pytest.mark.parametrize("band_rel,band_abs,n", [(0, 0, 1), (0.25, 0, 0), (0, 6, 0), (0.1, 1, 1)])
def test_the_band_decides_small_changes(band_rel, band_abs, n):
    # A is 45% of 100 at 4.5 -> held 4 = 40%, target 45%: 5 points, 11% of target
    got = rb.orders({"A": 4}, 60.0, [_t("A", 5, 45)], P, band_rel, band_abs)
    assert len(got) == n


def test_over_target_is_trimmed_and_rounding_against_the_drift_is_not_traded():
    assert rb.orders({"A": 6}, 40.0, [_t("A", 4, 40)], P)[0]["side"] == "SELL"
    assert rb.orders({"A": 4}, 60.0, [_t("A", 3, 45)], P) == []      # under target, rounded lower
    assert rb.orders({"A": 4}, 60.0, [_t("A", 4, 45)], P) == []


def test_no_price_no_order_and_no_value_no_order():
    assert rb.orders({}, 100.0, [_t("Z", 1, 50), _t("A", 1, 10)], P)[0]["ticker"] == "A"
    assert rb.orders({}, 0.0, [_t("A", 1, 10)], P) == []


S = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"]


def _px(**kw):
    return {s: {t: v[i] for t, v in kw.items() if v[i] is not None} for i, s in enumerate(S)}


def test_orders_fill_at_the_next_open_never_the_same_day():
    r = rb.simulate({S[0]: [_t("A", 5, 50)]}, S, _px(A=[1, 12, 9, 9]), _px(A=[10, 11, 10, 10]), 100.0)
    assert r["days"][0]["filled"] == [] and r["days"][0]["value"] == 100.0
    assert r["days"][1]["filled"][0]["shares"] == 5
    assert r["cash"] == 40.0 and r["days"][1]["value"] == 95.0       # 5 x 12 paid, marked at 11
    assert r["orders"] == 1 and r["unfilled"] == 0


def test_a_gap_up_cannot_overspend():
    r = rb.simulate({S[0]: [_t("A", 10, 100)]}, S, _px(A=[10, 30, 30, 30]), _px(A=[10, 30, 30, 30]), 100.0)
    assert r["shares"] == {"A": 3} and r["cash"] == 10.0


def test_a_missing_open_cancels_and_a_missing_close_keeps_the_last():
    r = rb.simulate({S[0]: [_t("A", 5, 50)]}, S, _px(A=[10, None, 10, 10]), _px(A=[10, 10, 10, 10]), 100.0)
    assert r["orders"] == 0 and r["unfilled"] == 1
    r = rb.simulate({S[0]: [_t("A", 5, 50)]}, S, _px(A=[10, 10, 10, 10]), _px(A=[10, 12, None, 12]), 100.0)
    assert r["days"][2]["value"] == 110.0


def test_turnover_and_the_rebalance_interval():
    flip = {S[0]: [_t("A", 5, 50)], S[1]: [_t("B", 2, 40)], S[2]: [_t("A", 5, 50)]}
    px = _px(A=[10] * 4, B=[20] * 4)
    daily = rb.simulate(flip, S, px, px, 100.0)
    assert daily["orders"] == 5 and daily["turnover_pct"] == 50 + 90 + 90
    assert rb.simulate(flip, S, px, px, 100.0, every=5)["orders"] == 1
    assert rb.simulate({}, S, px, px, 100.0)["orders"] == 0


def _readout():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(rb.__file__))),
                        "scripts", "book_rebalance_readout.py")
    spec = importlib.util.spec_from_file_location("_book_rebalance_readout", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_readout_never_uses_a_later_verdict():
    from datetime import datetime, timedelta
    ro = _readout()
    at = datetime(2026, 12, 22, 17, 10, tzinfo=ro.NY)

    def v(ticker, when, conviction):
        return {"ticker": ticker, "timestamp": when, "conviction": conviction, "model_output": {}}
    rows = [v("A", at - timedelta(days=15), 9), v("B", at - timedelta(days=3), 6),
            v("B", at - timedelta(minutes=1), 7), v("B", at + timedelta(minutes=1), 2),
            v("C", at + timedelta(hours=1), 9)]
    got = ro.verdicts_as_of(rows, at, 14)
    assert {t: x["conviction"] for t, x in got.items()} == {"B": 7}
    plan = ro.targets(rows, ["2026-12-22", "2026-12-23"], {"2026-12-22": {"B": 10.0}, "2026-12-23": {"B": 10.0, "C": 10.0}},
                      {}, "conviction", 1000.0, set())
    assert [t["ticker"] for t in plan["2026-12-22"]] == ["B"]
    assert {t["ticker"] for t in plan["2026-12-23"]} == {"B", "C"}


def test_the_readout_line_has_counts_and_no_values():
    r = rb.simulate({S[0]: [_t("A", 5, 50)]}, S, _px(A=[10] * 4), _px(A=[10, 10, 10, 20]), 100.0)
    text = _readout().line(r)
    assert text.strip().startswith("1 orders (1 to start, then 0.0 a session), fees 0.000% of the account")
    assert "$" not in text and "150" not in text and "return" not in text


def test_the_fee_is_a_dollar_capped_at_one_percent_of_the_order():
    flip = {S[0]: [_t("A", 5, 50)], S[1]: [_t("A", 5, 50), _t("B", 1, 2)], S[2]: [_t("A", 5, 50), _t("B", 1, 2)]}
    px = _px(A=[100] * 4, B=[20] * 4)
    text = _readout().line(rb.simulate(flip, S, px, px, 1000.0))
    # after the start: one 20 USD order in two sessions, fee 0.20 on 1000, so 0.01% a session
    assert "then 0.5 a session), fees 0.010% of the account a session (3% a year" in text
