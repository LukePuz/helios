"""books.factors: French-library CSV parsing and the OLS / Newey-West regression."""

import io
import math
import zipfile
from datetime import date

import numpy as np
import pytest

from books import factors as F

FF5_TEXT = """This file was created by using the 202610 CRSP database.
The Tbill return is the simple daily rate.

,Mkt-RF,SMB,HML,RMW,CMA,RF
20261028,    0.50,   -0.10,    0.20,    0.00,   -0.30,    0.02
20261029,   -1.00,    0.25,   -0.50,    0.10,    0.40,    0.02
20261030,   -1.93,    0.38,    1.35,    2.26,    0.98,    0.02

Copyright 2026 Eugene F. Fama and Kenneth R. French
"""

MOM_TEXT = """This file was created by using the 202610 CRSP database.  It
contains a momentum factor.

,Mom
20261029,   0.40
20261030,  -1.09

Copyright 2026 Eugene F. Fama and Kenneth R. French
"""


def test_parse_ff5_converts_percent_and_names():
    rows = F.parse_daily_csv(FF5_TEXT)
    assert sorted(rows) == [date(2026, 10, 28), date(2026, 10, 29), date(2026, 10, 30)]
    r = rows[date(2026, 10, 30)]
    assert r["mkt_rf"] == pytest.approx(-0.0193)
    assert r["rmw"] == pytest.approx(0.0226)
    assert r["rf"] == pytest.approx(0.0002)
    assert set(r) == {"mkt_rf", "smb", "hml", "rmw", "cma", "rf"}


def test_parse_momentum():
    rows = F.parse_daily_csv(MOM_TEXT)
    assert rows[date(2026, 10, 30)]["mom"] == pytest.approx(-0.0109)


def _zip(name, text):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr(name, text)
    return b.getvalue()


def test_load_factors_merges_momentum_and_records_shas(tmp_path, monkeypatch):
    files = {F.FF5_DAILY_ZIP: _zip("a.csv", FF5_TEXT), F.MOM_DAILY_ZIP: _zip("b.csv", MOM_TEXT)}
    monkeypatch.setattr(F, "_download", lambda name, timeout=40.0: files[name])
    fs = F.load_factors(cache_dir=str(tmp_path))
    assert fs.rows[date(2026, 10, 30)]["mom"] == pytest.approx(-0.0109)
    assert "mom" not in fs.rows[date(2026, 10, 28)]
    assert set(fs.shas) == {F.FF5_DAILY_ZIP, F.MOM_DAILY_ZIP}
    assert fs.last_date == date(2026, 10, 30)


def test_fetch_falls_back_to_cache_on_download_failure(tmp_path, monkeypatch):
    data = _zip("a.csv", FF5_TEXT)
    (tmp_path / F.FF5_DAILY_ZIP).write_bytes(data)

    def boom(name, timeout=40.0):
        raise OSError("offline")
    monkeypatch.setattr(F, "_download", boom)
    got, sha = F.fetch_zip(F.FF5_DAILY_ZIP, str(tmp_path), refresh=True)
    assert got == data and len(sha) == 64


def test_fetch_raises_without_cache(tmp_path, monkeypatch):
    def boom(name, timeout=40.0):
        raise OSError("offline")
    monkeypatch.setattr(F, "_download", boom)
    with pytest.raises(OSError):
        F.fetch_zip(F.FF5_DAILY_ZIP, str(tmp_path))


def _synthetic(n=400, seed=7):
    rng = np.random.default_rng(seed)
    X = rng.normal(0, 0.01, size=(n, 3))
    u = np.zeros(n)
    eps = rng.normal(0, 0.005, n)
    for i in range(n):                       # AR(1) errors
        u[i] = 0.5 * (u[i - 1] if i else 0) + eps[i]
    y = 0.0004 + X @ np.array([1.1, -0.3, 0.2]) + u
    return y, X


def _hac_by_hand(y, X, lag):
    n = len(y)
    Xc = np.column_stack([np.ones(n), X])
    k = Xc.shape[1]
    b = np.linalg.lstsq(Xc, y, rcond=None)[0]
    e = y - Xc @ b
    S = np.zeros((k, k))
    for t in range(n):
        S += e[t] ** 2 * np.outer(Xc[t], Xc[t])
    for L in range(1, lag + 1):
        w = 1 - L / (lag + 1)
        for t in range(L, n):
            S += w * e[t] * e[t - L] * (np.outer(Xc[t], Xc[t - L]) + np.outer(Xc[t - L], Xc[t]))
    S *= n / (n - k)
    B = np.linalg.inv(Xc.T @ Xc)
    return b, np.sqrt(np.diag(B @ S @ B))


@pytest.mark.parametrize("lag", [0, 1, 5])
def test_ols_hac_matches_independent_computation(lag):
    y, X = _synthetic()
    res = F.ols_hac(y, X, ["a", "b", "c"], lag=lag)
    b, se = _hac_by_hand(y, X, lag)
    assert np.allclose(res.coef, b, rtol=0, atol=1e-12)
    assert np.allclose(res.se, se, rtol=1e-10, atol=0)
    assert res.names == ["alpha", "a", "b", "c"]
    assert res.lag == lag and res.n == len(y)


def test_ols_hac_recovers_loadings_and_reports_p():
    y, X = _synthetic(n=2000)
    res = F.ols_hac(y, X, ["a", "b", "c"])
    assert res.row("a")["coef"] == pytest.approx(1.1, abs=0.05)
    assert res.row("b")["coef"] == pytest.approx(-0.3, abs=0.05)
    assert res.row("a")["p"] < 1e-6
    assert 0 <= res.row("alpha")["p"] <= 1
    assert res.lag == F.newey_west_lag_rule(2000)


def test_lag_rule():
    assert F.newey_west_lag_rule(100) == 4
    assert F.newey_west_lag_rule(250) == 4
    assert F.newey_west_lag_rule(1000) == 6


def test_too_few_observations():
    with pytest.raises(ValueError):
        F.ols_hac([0.1, 0.2], [[1, 2], [3, 4]], ["a", "b"])


def test_factor_regression_aligns_dates_and_subtracts_rf():
    rows = {}
    rng = np.random.default_rng(1)
    rets = {}
    for i in range(200):
        d = date(2025, 1, 1).fromordinal(date(2025, 1, 1).toordinal() + i)
        f = {c: float(rng.normal(0, 0.01)) for c in F.FF5_COLUMNS}
        f["rf"] = 0.0001
        rows[d] = f
        rets[d] = 0.0001 + 0.0002 + 0.9 * f["mkt_rf"] + float(rng.normal(0, 0.002))
    rets[date(2030, 1, 1)] = 0.5          # no factor row: dropped
    fs = F.FactorSet(rows)
    res = F.factor_regression(rets, fs)
    assert res.n == 200
    assert res.row("mkt_rf")["coef"] == pytest.approx(0.9, abs=0.05)
    assert res.row("alpha")["coef"] == pytest.approx(0.0002, abs=0.0004)
    raw = F.factor_regression(rets, fs, excess=False)
    assert raw.row("alpha")["coef"] == pytest.approx(res.row("alpha")["coef"] + 0.0001, abs=1e-9)


def test_min_detectable_alpha_shrinks_with_n():
    a = F.min_detectable_alpha(0.01, 60)
    b = F.min_detectable_alpha(0.01, 600)
    assert a > b > 0
    assert a == pytest.approx((1.959964 + 0.841621) * 0.01 / math.sqrt(60), rel=1e-5)
