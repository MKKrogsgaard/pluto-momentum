"""Loading and checking every input of a run. Each check either passes or raises
InputError with a plain-language reason; run.py then stops without proposing anything."""
import hashlib
import json
import re


class InputError(Exception):
    pass


# ----------------------------------------------------------------------------- prices
def load_prices(payload_path, sha_path, universe, plan_month):
    raw = open(payload_path, "rb").read()
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    want = open(sha_path).read().strip().lower().replace("sha256:", "")
    got = hashlib.sha256(raw).hexdigest()
    if got != want:
        raise InputError(f"prices.json does not match the hash the browser computed ({got[:12]} vs {want[:12]}): "
                         "the data was altered or mis-copied")
    p = json.loads(raw)
    if p.get("v") != 1 or p.get("asof") != plan_month:
        raise InputError(f"prices.json is for {p.get('asof')}, expected {plan_month}")
    need = [s["yahoo"] for s in universe["stocks"]] + ["SPY"]
    missing = [t for t in need if t not in p["rows"]]
    if missing:
        raise InputError(f"prices.json lacks tickers: {missing}")
    return p


def price_rows(p, universe):
    """-> rows {ticker: (adjM, adjM1, adjM12)}, spy (adjM, adjM12), closes {ticker: close}, dates {ticker: d}"""
    rows, closes, dates = {}, {}, {}
    for s in universe["stocks"]:
        t = s["yahoo"]
        r = p["rows"][t]
        if r is None:
            rows[t] = (None, None, None)
            continue
        a = r["a"]
        rows[t] = (a[0], a[1], a[2])
        if r.get("c") is not None:
            closes[t] = r["c"]
        dates[t] = r.get("d")
    s = p["rows"]["SPY"]
    if s is None:
        raise InputError("no SPY data")
    spy = (s["a"][0], s["a"][2])
    dates["SPY"] = s.get("d")
    return rows, spy, closes, dates


def check_freshness(dates, expected_date, min_coverage=0.95):
    """Month-end bars must be from the expected session. A stock that has not traded
    (halt) is allowed only up to 5% of the universe; SPY must match exactly."""
    if dates.get("SPY") != expected_date:
        raise InputError(f"SPY's last price in the month is from {dates.get('SPY')}, expected {expected_date}: "
                         "data is stale or the market closed unexpectedly")
    stocks = [t for t in dates if t != "SPY"]
    fresh = [t for t in stocks if dates[t] == expected_date]
    if len(fresh) < min_coverage * len(stocks):
        raise InputError(f"only {len(fresh)} of {len(stocks)} stocks have a price for {expected_date}")
    return [t for t in stocks if dates[t] != expected_date]


# ----------------------------------------------------------------------------- Pluto texts
_num = r"([0-9][0-9,]*\.?[0-9]*)"


def _f(s):
    return float(s.replace(",", ""))


def parse_usd_cash(text):
    m = re.search(r"USD:\s*" + _num + r"\s*USD cash,\s*" + _num + r"\s*USD available", text)
    if not m:
        raise InputError("could not find the USD cash line in get_accounts output")
    return _f(m.group(1)), _f(m.group(2))


def parse_allowance_left_dkk(text):
    m = re.search(r"Stocks and ETFs:\s*" + _num + r"\s*DKK of\s*" + _num + r"\s*DKK commission-free left", text)
    if not m:
        raise InputError("could not find the stocks allowance line in get_trading_allowance output")
    return _f(m.group(1))


def load_holdings(json_path, raw_text_path, universe):
    """positions.json is transcribed from get_positions by the runner. Every ticker and
    every quantity in it must appear verbatim in the saved raw output, every ticker must be
    in the strategy universe, and every ticker written as '(TICKER' in the raw output must
    be in positions.json. Returns {yahoo_ticker: shares_string}."""
    raw = open(raw_text_path).read()
    j = json.load(open(json_path))
    by_pluto = {s["pluto_ticker"]: s["yahoo"] for s in universe["stocks"]}
    if "holds no positions" in raw:
        if j.get("holdings"):
            raise InputError("positions.json lists holdings but Pluto says the portfolio holds none")
        return {}
    out = {}
    for h in j.get("holdings", []):
        tk, q = h["ticker"], str(h["shares"])
        if tk not in by_pluto:
            raise InputError(f"holding {tk} is not part of the strategy: stop and ask the owner")
        if not re.search(r"(?<![A-Z.])" + re.escape(tk) + r"(?![A-Z])", raw):
            raise InputError(f"ticker {tk} does not appear in the raw get_positions output")
        if q not in raw:
            raise InputError(f"quantity {q} for {tk} does not appear in the raw get_positions output")
        if float(q) < 0:
            raise InputError(f"negative quantity for {tk}")
        out[by_pluto[tk]] = q
    in_raw = set(re.findall(r"\(([A-Z][A-Z.]*)[,)\s]", raw)) - {"USD", "DKK", "EUR"}
    listed = {h["ticker"] for h in j.get("holdings", [])}
    unknown = sorted(in_raw - listed)
    if unknown:
        raise InputError(f"raw get_positions output mentions {unknown}, which positions.json does not list")
    return out


def check_asset(text, expect, ref_price, tolerance):
    """Check one get_asset output against the pinned universe entry and the Yahoo price."""
    m = re.search(r"\(([A-Z][A-Z.]*)\) on ([A-Z]+)", text)
    if not m or m.group(1) != expect["pluto_ticker"] or m.group(2) != expect["exchange"]:
        raise InputError(f"asset {expect['asset_id']} is not {expect['pluto_ticker']} on {expect['exchange']}")
    if not re.search(r"Fractional shares: yes to buy, yes to sell", text):
        raise InputError(f"{expect['pluto_ticker']} no longer trades in fractions")
    pm = re.search(r"Latest price " + _num + r" USD", text)
    if not pm:
        raise InputError(f"no USD price for {expect['pluto_ticker']}")
    price = _f(pm.group(1))
    if ref_price and abs(price / ref_price - 1) > tolerance:
        raise InputError(f"{expect['pluto_ticker']}: Pluto price {price} vs Yahoo month-end close {ref_price} "
                         f"differ by more than {tolerance:.0%}")
    return price
