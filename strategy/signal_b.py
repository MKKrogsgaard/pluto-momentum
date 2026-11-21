"""Strategy B signal: a pure function. Same inputs -> same output, always.

Score  = adjusted close at end of month M-1 / adjusted close at end of month M-12 - 1
         ("12-1" momentum: the most recent month is skipped).
Eligible = stocks with an adjusted close at the end of M, M-1 and M-12.
Picks  = the n highest scores; ties broken alphabetically by ticker.
Filter = invested only if SPY's adjusted close at end of M / end of M-12 - 1 > 0.

This is the same rule as the backtest (quant/scripts/strategies.py: momentum(n=10,
lookback=12, skip=1, filt='spy12m')); tests/test_regression.py proves it reproduces the
backtest's holdings for every month from Jan 2000 to Oct 2026.
"""
import math


def _ok(x):
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x) and x > 0


def compute_signal(rows, spy, n=10):
    """
    rows: {ticker: (adj_M, adj_M1, adj_M12)}   month-end adjusted closes, None if missing
    spy:  (adj_M, adj_M12)
    Returns {"invested": bool, "spy_12m": float, "ranking": [(ticker, score), ...], "picks": [...]}
    """
    if not (_ok(spy[0]) and _ok(spy[1])):
        raise ValueError("SPY prices missing: cannot evaluate the market filter")
    spy_12m = spy[0] / spy[1] - 1.0
    scores = []
    for t, (a_m, a_m1, a_m12) in rows.items():
        if _ok(a_m) and _ok(a_m1) and _ok(a_m12):
            scores.append((t, a_m1 / a_m12 - 1.0))
    ranking = sorted(scores, key=lambda x: (-x[1], x[0]))
    invested = spy_12m > 0
    picks = [t for t, _ in ranking[:n]] if invested else []
    return {"invested": invested, "spy_12m": spy_12m, "ranking": ranking, "picks": picks}
