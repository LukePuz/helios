"""Fama-French daily factors and the factor regression.

Data: Kenneth R. French Data Library, daily 5-factor (2x3) file and the daily
momentum file. Values in the files are percents; they are converted to
decimals here. The library revises history, so every load records the sha256
of the zip it came from.

Regression: OLS of a daily return series on the factors with Newey-West (HAC,
Bartlett kernel) standard errors. numpy and scipy only (statsmodels is not
installed for the bot's Python). The readout reports each estimate, its
t-statistic and p-value; deciding what counts as success is not done here.
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import math
import os
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import date

log = logging.getLogger(__name__)

FF_BASE_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/"
FF5_DAILY_ZIP = "F-F_Research_Data_5_Factors_2x3_daily_CSV.zip"
MOM_DAILY_ZIP = "F-F_Momentum_Factor_daily_CSV.zip"
FF5_COLUMNS = ("mkt_rf", "smb", "hml", "rmw", "cma")
CACHE_DIR = os.path.expanduser("~/.cache/helios/ff_factors")
_USER_AGENT = "Mozilla/5.0 (research data client)"


def _download(name: str, timeout: float = 40.0) -> bytes:
    req = urllib.request.Request(FF_BASE_URL + name, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_zip(name: str, cache_dir: str = CACHE_DIR, refresh: bool = False) -> tuple[bytes, str]:
    """The zip's bytes and sha256. A cached copy is used unless refresh is
    set; a failed download falls back to the cache when there is one."""
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, name)
    data = None
    if refresh or not os.path.exists(path):
        try:
            data = _download(name)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except Exception as e:
            if not os.path.exists(path):
                raise
            log.warning(f"factor download failed ({e}); using cached {name}")
    if data is None:
        with open(path, "rb") as f:
            data = f.read()
    return data, hashlib.sha256(data).hexdigest()


def parse_daily_csv(text: str) -> dict[date, dict[str, float]]:
    """Rows of a French-library daily CSV: {date: {column: decimal}}.
    Header and footer prose are skipped; only YYYYMMDD rows are read (the
    daily files have no annual block). Columns are lower-cased with '-'
    removed ('Mkt-RF' -> 'mkt_rf', 'Mom' -> 'mom')."""
    out: dict[date, dict[str, float]] = {}
    header = None
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        first = row[0].strip()
        if header is None:
            if first == "" and len(row) > 1:
                header = [c.strip().lower().replace("-", "_") for c in row[1:]]
            continue
        if len(first) != 8 or not first.isdigit():
            if out:      # a later table or the copyright line ends the block
                break
            continue
        d = date(int(first[:4]), int(first[4:6]), int(first[6:]))
        vals = {}
        for name, v in zip(header, row[1:]):
            v = v.strip()
            if v in ("", "-99.99", "-999"):
                continue
            vals[name] = float(v) / 100.0
        out[d] = vals
    return out


def _zip_text(data: bytes) -> str:
    z = zipfile.ZipFile(io.BytesIO(data))
    return z.read(z.namelist()[0]).decode("latin-1")


@dataclass
class FactorSet:
    rows: dict[date, dict[str, float]]
    shas: dict[str, str] = field(default_factory=dict)

    @property
    def last_date(self) -> date | None:
        return max(self.rows) if self.rows else None


def load_factors(include_momentum: bool = True, refresh: bool = False,
                 cache_dir: str = CACHE_DIR) -> FactorSet:
    data, sha = fetch_zip(FF5_DAILY_ZIP, cache_dir, refresh)
    rows = parse_daily_csv(_zip_text(data))
    shas = {FF5_DAILY_ZIP: sha}
    if include_momentum:
        mdata, msha = fetch_zip(MOM_DAILY_ZIP, cache_dir, refresh)
        mom = parse_daily_csv(_zip_text(mdata))
        for d, v in mom.items():
            if d in rows and "mom" in v:
                rows[d]["mom"] = v["mom"]
        shas[MOM_DAILY_ZIP] = msha
    return FactorSet(rows, shas)


# ---------------------------------------------------------------- regression

def newey_west_lag_rule(n: int) -> int:
    """floor(4 * (n/100)^(2/9)), the Newey-West (1994) plug-in."""
    return int(math.floor(4 * (n / 100.0) ** (2.0 / 9.0))) if n > 0 else 0


@dataclass
class RegressionResult:
    names: list[str]
    coef: list[float]
    se: list[float]
    t: list[float]
    p: list[float]
    n: int
    lag: int
    r2: float
    resid_sd: float
    start: date | None = None
    end: date | None = None

    def row(self, name: str) -> dict:
        i = self.names.index(name)
        return {"coef": self.coef[i], "se": self.se[i], "t": self.t[i], "p": self.p[i]}


def ols_hac(y, X, names: list[str], lag: int | None = None) -> RegressionResult:
    """OLS of y on X (X without a constant; one is added first, named
    'alpha') with Newey-West HAC standard errors (Bartlett weights, lag
    `lag`; the plug-in rule when None; lag 0 = White). Two-sided p-values
    from Student t with n-k degrees of freedom."""
    import numpy as np
    from scipy import stats

    y = np.asarray(y, dtype=float)
    X = np.asarray(X, dtype=float)
    if X.ndim == 1:
        X = X[:, None]
    n = len(y)
    Xc = np.column_stack([np.ones(n), X])
    k = Xc.shape[1]
    if n <= k:
        raise ValueError(f"need more than {k} observations, got {n}")
    if lag is None:
        lag = newey_west_lag_rule(n)
    XtX_inv = np.linalg.inv(Xc.T @ Xc)
    beta = XtX_inv @ Xc.T @ y
    e = y - Xc @ beta
    Xe = Xc * e[:, None]
    S = Xe.T @ Xe
    for L in range(1, lag + 1):
        w = 1.0 - L / (lag + 1.0)
        G = Xe[L:].T @ Xe[:-L]
        S += w * (G + G.T)
    S *= n / (n - k)            # small-sample scaling
    V = XtX_inv @ S @ XtX_inv
    se = np.sqrt(np.clip(np.diag(V), 0, None))
    with np.errstate(divide="ignore", invalid="ignore"):
        t = np.where(se > 0, beta / se, np.nan)
    p = 2 * stats.t.sf(np.abs(t), df=n - k)
    ss_res = float(e @ e)
    ss_tot = float(((y - y.mean()) ** 2).sum())
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else float("nan")
    return RegressionResult(["alpha"] + list(names), beta.tolist(), se.tolist(), t.tolist(),
                            p.tolist(), n, lag, r2, math.sqrt(ss_res / (n - k)))


def factor_regression(returns: dict[date, float], factors: FactorSet,
                      columns: tuple[str, ...] = FF5_COLUMNS, excess: bool = True,
                      lag: int | None = None) -> RegressionResult:
    """Regress a daily return series on the factors over the dates both
    have. excess=True subtracts the factor file's RF from the series first
    (the usual setup for a long-only book; a self-financing long-short book
    is often run on its raw return: a research choice, so it is a switch)."""
    dates = sorted(d for d in returns if d in factors.rows
                   and all(c in factors.rows[d] for c in columns) and "rf" in factors.rows[d])
    y = [returns[d] - (factors.rows[d]["rf"] if excess else 0.0) for d in dates]
    X = [[factors.rows[d][c] for c in columns] for d in dates]
    res = ols_hac(y, X, list(columns), lag=lag)
    if dates:
        res.start, res.end = dates[0], dates[-1]
    return res


def min_detectable_alpha(resid_sd: float, n: int, alpha_level: float = 0.05,
                         power: float = 0.8) -> float:
    """Smallest daily alpha a two-sided test at alpha_level detects with the
    given power, treating residuals as iid (HAC widens it further). A fact
    about the test's reach, printed so the sample needed is visible."""
    from scipy import stats
    if n <= 1:
        return float("inf")
    z = stats.norm.ppf(1 - alpha_level / 2) + stats.norm.ppf(power)
    return z * resid_sd / math.sqrt(n)
