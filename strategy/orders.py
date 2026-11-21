"""Turn a signal plus the real account into orders. Pure functions, no I/O.

Month-end rebalance, in two phases so buys never depend on unsettled sale money:
  Phase A (month-end night): SELL every holding that left the top 10, and trim any
           holding above its target by more than min_trade_usd.
  Phase B (after the sells have filled; immediately if there were no sells):
           BUY each pick up to its target, scaled down pro rata if cash is short.
Targets are fixed in phase A: NAV at the month-end close / n per pick.
All money amounts are USD. Holdings are valued at the month-end close used for the signal.
"""
import math


def _floor(x, decimals):
    f = 10 ** decimals
    return math.floor(x * f + 1e-9) / f


def _fmt(x, decimals):
    return f"{x:.{decimals}f}"


def plan_phase_a(signal, holdings, closes, cash_usd, cfg):
    """
    holdings: {ticker: shares_string}  exactly as Pluto reports the quantity
    closes:   {ticker: month-end close in USD}
    cash_usd: USD cash available
    Returns dict with nav, targets, sells (list of {ticker, shares}), and the buy needs.
    """
    n = cfg["n_holdings"]
    min_trade = cfg["min_trade_usd"]
    dec = cfg["trim_share_decimals"]
    for t in holdings:
        if t not in closes:
            raise ValueError(f"no month-end price for holding {t}")
    values = {t: float(s) * closes[t] for t, s in holdings.items()}
    nav = cash_usd + sum(values.values())
    targets = {t: nav / n for t in signal["picks"]}

    sells = []
    for t in sorted(holdings):
        shares = float(holdings[t])
        if t not in targets:
            sells.append({"ticker": t, "shares": holdings[t], "reason": "left top 10" if signal["invested"] else "market filter: cash"})
        else:
            excess = values[t] - targets[t]
            if excess > min_trade:
                q = _floor(excess / closes[t], dec)
                if q > 0:
                    sells.append({"ticker": t, "shares": _fmt(q, dec), "reason": "trim to target"})
    return {"nav_usd": round(nav, 2), "targets_usd": {t: round(v, 2) for t, v in targets.items()},
            "sells": sells}


def plan_phase_b(targets, holdings_after, closes, cash_available_usd, cfg):
    """
    targets: {ticker: target USD} from phase A
    holdings_after: {ticker: shares_string} after the sells filled
    Returns {"buys": [{ticker, amount}], "scale": f, "budget": b}
    """
    min_trade = cfg["min_trade_usd"]
    needs = {}
    for t in sorted(targets):
        have = float(holdings_after.get(t, "0")) * closes[t]
        need = targets[t] - have
        if need > min_trade:
            needs[t] = need
    budget = max(0.0, cash_available_usd - cfg["cash_buffer_usd"])
    total = sum(needs.values())
    scale = 1.0 if total <= budget else (budget / total if total > 0 else 0.0)
    buys = []
    for t, need in needs.items():
        amt = _floor(need * scale, 2)
        if amt >= min_trade:
            buys.append({"ticker": t, "amount": _fmt(amt, 2)})
    return {"buys": buys, "scale": round(scale, 6), "budget_usd": round(budget, 2)}


def proposal_args(orders, universe_by_ticker, cfg):
    """Exact arguments for Pluto's propose_orders tool. Sells first, then buys."""
    out = []
    for o in orders:
        aid = universe_by_ticker[o["ticker"]]["asset_id"]
        if "shares" in o:
            out.append({"assetId": aid, "side": "SELL", "shares": o["shares"], "currency": cfg["currency"]})
        else:
            out.append({"assetId": aid, "side": "BUY", "amount": o["amount"], "currency": cfg["currency"]})
    if len(out) > 20:
        raise ValueError("more than 20 orders in one proposal")
    return {"portfolioId": cfg["portfolio_id"], "orders": out}
