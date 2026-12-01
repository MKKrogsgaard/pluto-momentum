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


def _json_docs(text):
    """Pluto tools return either readable text or JSON, depending on the client that calls
    them. Returns the list of JSON documents in `text` (several when pages were saved one
    after another), or None when the text is not JSON."""
    t = text.strip()
    if not t.startswith("{") and not t.startswith("["):
        return None
    dec, docs, i = json.JSONDecoder(), [], 0
    try:
        while i < len(t):
            obj, j = dec.raw_decode(t, i)
            docs.append(obj)
            i = j
            while i < len(t) and t[i] in " \t\r\n,":
                i += 1
    except json.JSONDecodeError as e:
        raise InputError(f"Pluto output looks like JSON but does not parse: {e}")
    return docs


def _walk(obj, path=()):
    """Yield (path, key, value) for every leaf of a JSON document."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, path + (str(k),))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, path + (str(i),))
    else:
        yield path, (path[-1] if path else ""), obj


def parse_usd_cash(text):
    """-> (USD cash, USD available for buying)."""
    docs = _json_docs(text)
    if docs is not None:
        for d in docs:
            for a in (d.get("accounts") or []) if isinstance(d, dict) else []:
                if a.get("currency") == "USD":
                    cash = _f(str(a["cash"]))
                    reserved = _f(str(a.get("reservedForOrders") or "0"))
                    return cash, round(cash - reserved, 2)
        raise InputError("no USD account in the get_accounts JSON")
    m = re.search(r"USD:\s*" + _num + r"\s*USD cash,\s*" + _num + r"\s*USD available", text)
    if not m:
        raise InputError("could not find the USD cash line in get_accounts output")
    return _f(m.group(1)), _f(m.group(2))


def parse_allowance_left_dkk(text):
    docs = _json_docs(text)
    if docs is not None:
        for d in docs:
            for c in (d.get("categories") or []) if isinstance(d, dict) else []:
                if c.get("category") == "STOCKS_AND_ETFS":
                    if c.get("currency", "DKK") != "DKK" or c.get("freeRemaining") is None:
                        raise InputError("unexpected stocks allowance in get_trading_allowance JSON")
                    return _f(str(c["freeRemaining"]))
        raise InputError("no STOCKS_AND_ETFS category in the get_trading_allowance JSON")
    m = re.search(r"Stocks and ETFs:\s*" + _num + r"\s*DKK of\s*" + _num + r"\s*DKK commission-free left", text)
    if not m:
        raise InputError("could not find the stocks allowance line in get_trading_allowance output")
    return _f(m.group(1))


def load_holdings(json_path, raw_text_path, universe):
    """positions.json is transcribed from get_positions by the runner. Every ticker and
    every quantity in it must appear verbatim in the saved raw output and every ticker must
    be in the strategy universe. The raw output's own count of holdings (JSON: totalCount and
    the positions list; text: tickers written as '(TICKER') must match positions.json.
    Returns {yahoo_ticker: shares_string}."""
    raw = open(raw_text_path).read()
    j = json.load(open(json_path))
    by_pluto = {s["pluto_ticker"]: s["yahoo"] for s in universe["stocks"]}
    listed = j.get("holdings", [])
    docs = _json_docs(raw)
    if docs is not None:
        pos = [p for d in docs for p in (d.get("positions") or [])]
        cols = [c for d in docs for c in (d.get("collections") or [])]
        if docs[-1].get("nextToken"):
            raise InputError("get_positions has more pages than were saved")
        if cols:
            raise InputError("the portfolio holds collections, which strategy B does not use: stop and ask the owner")
        total = docs[0].get("totalCount")
        if total is not None and total != len(pos):
            raise InputError(f"get_positions says {total} rows but {len(pos)} were saved")
        if len(pos) != len(listed):
            raise InputError(f"get_positions has {len(pos)} holdings but positions.json lists {len(listed)}")
    elif "holds no positions" in raw:
        if listed:
            raise InputError("positions.json lists holdings but Pluto says the portfolio holds none")
        return {}
    out = {}
    for h in listed:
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
    if docs is None:
        in_raw = set(re.findall(r"\(([A-Z][A-Z.]*)[,)\s]", raw)) - {"USD", "DKK", "EUR"}
        unknown = sorted(in_raw - {h["ticker"] for h in listed})
        if unknown:
            raise InputError(f"raw get_positions output mentions {unknown}, which positions.json does not list")
    return out


def check_asset(text, expect, ref_price, tolerance):
    """Check one get_asset output against the pinned universe entry and the Yahoo price.
    Returns (Pluto price or None, [warnings]). Identity problems stop the run; for the JSON
    form, a fractional flag or price that cannot be located is a warning (Pluto itself
    refuses an amount order on a whole-share asset), a located one must pass."""
    docs = _json_docs(text)
    if docs is None:
        m = re.search(r"\(([A-Z][A-Z.]*)\) on ([A-Z]+)", text)
        if not m or m.group(1) != expect["pluto_ticker"] or m.group(2) != expect["exchange"]:
            raise InputError(f"asset {expect['asset_id']} is not {expect['pluto_ticker']} on {expect['exchange']}")
        if not re.search(r"Fractional shares: yes to buy, yes to sell", text):
            raise InputError(f"{expect['pluto_ticker']} no longer trades in fractions")
        pm = re.search(r"Latest price " + _num + r" USD", text)
        if not pm:
            raise InputError(f"no USD price for {expect['pluto_ticker']}")
        price, warnings = _f(pm.group(1)), []
    else:
        leaves = [(tuple(p.lower() for p in path), k.lower(), v) for d in docs for path, k, v in _walk(d)]
        tk = expect["pluto_ticker"]
        if not any(v == expect["asset_id"] for _, _, v in leaves):
            raise InputError(f"get_asset output does not contain asset id {expect['asset_id']}")
        tick_vals = [v for _, k, v in leaves if ("ticker" in k or "symbol" in k) and isinstance(v, str)]
        if tk not in tick_vals:
            raise InputError(f"asset {expect['asset_id']} is not {tk} (ticker fields: {tick_vals[:3]})")
        exch_vals = [v for _, k, v in leaves if ("exchange" in k or k == "mic" or k == "market") and isinstance(v, str)]
        if exch_vals and expect["exchange"] not in exch_vals:
            raise InputError(f"{tk} is listed on {exch_vals[:3]}, expected {expect['exchange']}")
        warnings = []
        frac = [v for path, _, v in leaves if any("fraction" in p for p in path)]
        if any(v is False or (isinstance(v, str) and v.lower() in ("no", "false")) for v in frac):
            raise InputError(f"{tk} no longer trades in fractions")
        if not frac:
            warnings.append(f"{tk}: fractional-share flag not found in get_asset JSON")
        nums = []
        for path, k, v in leaves:
            joined = "/".join(path)
            if "price" in joined and not any(w in joined for w in ("change", "percent", "stop", "limit")):
                try:
                    nums.append((0 if ("latest" in joined or "last" in joined) else 1, float(v)))
                except (TypeError, ValueError):
                    pass
        price = sorted(nums)[0][1] if nums else None
        if price is None:
            warnings.append(f"{tk}: latest price not found in get_asset JSON; price cross-check skipped")
    if price is not None and ref_price and abs(price / ref_price - 1) > tolerance:
        raise InputError(f"{expect['pluto_ticker']}: Pluto price {price} vs Yahoo month-end close {ref_price} "
                         f"differ by more than {tolerance:.0%}")
    return price, warnings


def proposal_problem(text):
    """None if a propose_orders response shows no problem, else a reason."""
    docs = _json_docs(text)
    if docs is None:
        low = text.lower()
        bad = [w for w in ("error", "rejected", "failed", "invalid") if w in low]
        return f"response mentions {bad}" if bad else None
    for d in docs:
        for path, k, v in _walk(d):
            kl = k.lower()
            if any(p.lower() in ("error", "errors", "errormessage") for p in path) \
                    and v not in (None, "", [], {}, False):
                return f"response field {'/'.join(path)} = {v!r}"
            if kl == "status" and isinstance(v, str) and re.search(r"reject|fail|error|invalid", v, re.I):
                return f"response status {v!r}"
    return None
