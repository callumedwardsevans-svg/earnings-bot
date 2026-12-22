"""Setup H signal: short-term residual reversal (docs/research/SETUP_H.md). Untested experiment.

Everything uses bars up to and including ``asof`` only.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from earnings_bot.config import SETUP_H, SetupHParams

FACTOR_ETFS = ("SPY", "IWM", "IWD", "IWF")


def liquid_universe(px: dict[str, pd.DataFrame], symbols, asof, p: SetupHParams = SETUP_H) -> list[str]:
    """The ``universe_size`` most traded names with a bar at ``asof`` and enough history."""
    asof, adv = pd.Timestamp(asof), {}
    for s in symbols:
        df = px.get(s)
        if df is None or asof not in df.index:
            continue
        df = df.loc[:asof]
        if len(df) < p.estimation_days + p.signal_days + 1 or df.close.iloc[-1] < p.min_price:
            continue
        adv[s] = float((df.close * df.volume).iloc[-p.dollar_volume_days:].median())
    return sorted(adv, key=lambda s: (-adv[s], s))[: p.universe_size]


def factor_returns(px: dict[str, pd.DataFrame], asof) -> pd.DataFrame:
    """Daily market, size and value factor stand-ins from ETFs."""
    missing = [s for s in FACTOR_ETFS if s not in px or pd.Timestamp(asof) not in px[s].index]
    if missing:
        raise RuntimeError(f"factor ETF bars missing for {pd.Timestamp(asof).date()}: {', '.join(missing)}")
    r = pd.DataFrame({s: px[s].close for s in FACTOR_ETFS}).loc[:asof].dropna().pct_change().dropna()
    return pd.DataFrame({"mkt": r.SPY, "size": r.IWM - r.SPY, "value": r.IWD - r.IWF})


def residual_scores(px: dict[str, pd.DataFrame], names: list[str], asof, p: SetupHParams = SETUP_H) -> pd.DataFrame:
    """Per stock: unexplained return over the signal window and its score (in normal 5-day moves).

    The regression uses only the days before the signal window, so the move being measured can't
    change its own benchmark.
    """
    f = factor_returns(px, asof).iloc[-(p.estimation_days + p.signal_days):]
    if len(f) < p.estimation_days + p.signal_days:
        raise RuntimeError("not enough factor history")
    # returns between the factor's own sessions; a stock with any gap is dropped, not filled
    rets = pd.DataFrame({s: px[s].close.pct_change(fill_method=None).reindex(f.index) for s in names})
    rets = rets.dropna(axis=1)
    X = np.column_stack([np.ones(len(f)), f.to_numpy()])
    n = p.estimation_days
    beta, *_ = np.linalg.lstsq(X[:n], rets.to_numpy()[:n], rcond=None)
    resid = rets.to_numpy() - X @ beta
    vol = resid[:n].std(axis=0, ddof=X.shape[1])
    move = resid[n:].sum(axis=0)
    out = pd.DataFrame({"raw_return": (1 + rets.iloc[n:]).prod().to_numpy() - 1, "residual_return": move,
                        "score": move / (vol * np.sqrt(p.signal_days))}, index=rets.columns)
    return out[np.isfinite(out.score)].sort_values("score")
