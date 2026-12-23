"""Tests for strategy B's live code. Run: python -m pytest -q tests"""
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys

import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from strategy.signal_b import compute_signal          # noqa: E402
from strategy.orders import plan_phase_a, plan_phase_b, proposal_args  # noqa: E402
from strategy import nyse_calendar as cal              # noqa: E402
from strategy import inputs as I                        # noqa: E402
import run                                              # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures")
CFG = json.load(open(os.path.join(ROOT, "strategy", "config.json")))
U = json.load(open(os.path.join(ROOT, "strategy", "universe.json")))
INDEX = {"SPY", "^GSPC", "^SP500TR", "^IRX", "DKK=X", "RSP"}


# ------------------------------------------------------------------ 1. reproduces the backtest
def _signal_from_panel(adj, t_idx):
    t, t1, t12 = adj.index[t_idx], adj.index[t_idx - 1], adj.index[t_idx - 12]
    rows = {c: (adj.at[t, c], adj.at[t1, c], adj.at[t12, c]) for c in adj.columns if c not in INDEX}
    rows = {c: tuple(None if pd.isna(x) else float(x) for x in v) for c, v in rows.items()}
    return compute_signal(rows, (float(adj.at[t, "SPY"]), float(adj.at[t12, "SPY"])), n=10)


def test_reproduces_backtest_every_month():
    adj = pd.read_csv(os.path.join(FIX, "backtest_monthly_adj.csv"), index_col=0)
    w = pd.read_csv(os.path.join(FIX, "backtest_weights_B.csv"), index_col=0)
    assert len(w) == 321
    pos = {m: i for i, m in enumerate(adj.index)}
    for m, row in w.iterrows():
        expected = sorted(row[row > 0].index)
        got = sorted(_signal_from_panel(adj, pos[m])["picks"])
        assert got == expected, f"{m}: live {got} != backtest {expected}"


def test_universe_matches_backtest():
    adj = pd.read_csv(os.path.join(FIX, "backtest_monthly_adj.csv"), index_col=0, nrows=1)
    stocks = sorted(c for c in adj.columns if c not in INDEX)
    assert sorted(s["yahoo"] for s in U["stocks"]) == stocks
    ids = [s["asset_id"] for s in U["stocks"]]
    assert len(set(ids)) == 100 and all(len(i) == 36 for i in ids)


# ------------------------------------------------------------------ 2. determinism
def test_signal_is_deterministic_and_order_independent():
    rows = {"AAA": (10, 12, 10), "BBB": (10, 12, 10), "CCC": (10, 11, 10), "DDD": (None, 12, 10)}
    a = compute_signal(rows, (110, 100), n=2)
    b = compute_signal(dict(reversed(list(rows.items()))), (110, 100), n=2)
    assert a == b
    assert a["picks"] == ["AAA", "BBB"]          # tie broken alphabetically, DDD not eligible
    assert compute_signal(rows, (99, 100), n=2)["picks"] == []   # filter -> cash


def test_plan_is_byte_identical_twice(tmp_path):
    outs = [subprocess.run([sys.executable, "-c", (
        "import json,sys; sys.path.insert(0, %r)\n"
        "from strategy.signal_b import compute_signal\n"
        "from strategy.orders import plan_phase_a, plan_phase_b\n"
        "c=json.load(open(%r))\n"
        "rows={'A%%d'%%i:(10+i,10+i,10) for i in range(30)}\n"
        "s=compute_signal(rows,(5,4),n=10)\n"
        "pa=plan_phase_a(s,{'A3':'2.5','A29':'1.0'},{'A%%d'%%i:10.0+i for i in range(30)},1400.0,c)\n"
        "pb=plan_phase_b(pa['targets_usd'],{'A29':'1.0'},{'A%%d'%%i:10.0+i for i in range(30)},1400.0,c)\n"
        "print(json.dumps([s,pa,pb],sort_keys=True))") % (ROOT, os.path.join(ROOT, "strategy", "config.json"))],
        capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": str(seed)}).stdout for seed in (1, 2)]
    assert outs[0] == outs[1] and len(outs[0]) > 100


# ------------------------------------------------------------------ 3. order logic
def _sig(picks, invested=True):
    return {"invested": invested, "spy_12m": 0.1 if invested else -0.1, "ranking": [], "picks": picks}


def test_first_month_buys_only():
    picks = [f"S{i}" for i in range(10)]
    closes = {t: 100.0 for t in picks}
    a = plan_phase_a(_sig(picks), {}, closes, 1468.0, CFG)
    assert a["sells"] == [] and a["nav_usd"] == 1468.0
    b = plan_phase_b(a["targets_usd"], {}, closes, 1468.0, CFG)
    assert len(b["buys"]) == 10
    assert sum(float(x["amount"]) for x in b["buys"]) <= 1468.0 - CFG["cash_buffer_usd"]


def test_filter_off_sells_everything_exactly():
    a = plan_phase_a(_sig([], invested=False), {"X": "1.234567", "Y": "0.5"}, {"X": 100.0, "Y": 50.0}, 3.0, CFG)
    assert [(s["ticker"], s["shares"]) for s in a["sells"]] == [("X", "1.234567"), ("Y", "0.5")]


def test_rotation_and_trim():
    picks = [f"S{i}" for i in range(10)]
    closes = {t: 10.0 for t in picks} | {"OLD": 20.0}
    holdings = {"OLD": "5", "S0": "30"}                      # S0 worth $300, OLD worth $100
    a = plan_phase_a(_sig(picks), holdings, closes, 600.0, CFG)  # NAV 1000 -> target 100 each
    sells = {s["ticker"]: s["shares"] for s in a["sells"]}
    assert sells["OLD"] == "5" and sells["S0"] == "20.0000"
    after = {"S0": "10"}
    b = plan_phase_b(a["targets_usd"], after, closes, 901.0, CFG)   # 900 needed + $1 buffer
    buys = {x["ticker"]: float(x["amount"]) for x in b["buys"]}
    assert "S0" not in buys and len(buys) == 9 and all(v == 100.0 for v in buys.values())


def test_small_trades_skipped_and_scaling():
    picks = [f"S{i}" for i in range(10)]
    closes = {t: 10.0 for t in picks}
    b = plan_phase_b({t: 100.0 for t in picks}, {}, closes, 501.0, CFG)  # budget 500 for 1000 of needs
    assert b["scale"] == 0.5 and all(x["amount"] == "50.00" for x in b["buys"])
    b2 = plan_phase_b({t: 100.0 for t in picks}, {t: "9.5" for t in picks}, closes, 500.0, CFG)
    assert b2["buys"] == []                                  # $5 gaps are below the $10 minimum


def test_proposal_args_shape():
    ubt = {s["yahoo"]: s for s in U["stocks"]}
    p = proposal_args([{"ticker": "AMD", "shares": "1.5"}, {"ticker": "BRK-B", "amount": "100.00"}], ubt, CFG)
    assert p["portfolioId"] == CFG["portfolio_id"]
    assert p["orders"][0] == {"assetId": ubt["AMD"]["asset_id"], "side": "SELL", "shares": "1.5", "currency": "USD"}
    assert p["orders"][1]["side"] == "BUY" and p["orders"][1]["amount"] == "100.00"


# ------------------------------------------------------------------ 4. calendar and scheduling
def test_last_trading_days():
    assert cal.last_trading_day(2026, 11) == dt.date(2026, 11, 30)
    assert cal.last_trading_day(2026, 12) == dt.date(2026, 12, 31)
    assert cal.last_trading_day(2027, 4) == dt.date(2027, 4, 30)
    assert cal.last_trading_day(2027, 5) == dt.date(2027, 5, 28)   # 31st is Memorial Day
    assert cal.last_trading_day(2027, 7) == dt.date(2027, 7, 30)
    assert cal.last_trading_day(2028, 3) == dt.date(2028, 3, 31)
    assert cal.last_trading_day(2029, 3) == dt.date(2029, 3, 29)   # Mar 30 2029 is Good Friday
    assert not cal.is_trading_day(dt.date(2026, 11, 26))           # Thanksgiving
    assert not cal.is_trading_day(dt.date(2027, 12, 24))           # Christmas observed (Sat 25th)


def _now(s):
    return dt.datetime.fromisoformat(s).astimezone(run.ZoneInfo("America/New_York"))


def test_status_decisions():
    L = {"months": {}}
    assert run.decide(_now("2026-11-30T23:17:00+01:00"), L, CFG)["action"] == "PLAN"
    assert run.decide(_now("2026-11-30T21:00:00+01:00"), L, CFG)["action"] == "NONE"   # before the close
    assert run.decide(_now("2026-11-28T23:17:00+01:00"), L, CFG)["action"] == "NONE"
    late = run.decide(_now("2026-12-02T23:17:00+01:00"), L, CFG)
    assert late["action"] == "LATE_PLAN" and late["month"] == "2026-11" and late["expected_date"] == "2026-11-30"
    assert run.decide(_now("2026-12-08T23:17:00+01:00"), L, CFG)["action"] == "NONE"
    L = {"months": {"2026-11": {"status": "SELLS_PROPOSED"}}}
    assert run.decide(_now("2026-12-01T23:17:00+01:00"), L, CFG) == {"action": "BUYS", "month": "2026-11"}
    assert run.decide(_now("2026-12-07T23:17:00+01:00"), L, CFG)["action"] == "EXPIRE"
    L = {"months": {"2026-11": {"status": "BUYS_PROPOSED"}}}
    assert run.decide(_now("2026-12-01T23:17:00+01:00"), L, CFG)["action"] == "NONE"
    assert run.decide(_now("2026-12-31T23:17:00+01:00"), L, CFG)["action"] == "PLAN"
    L = {"months": {"2026-11": {"status": "BUYS_PLANNED"}}}
    assert run.decide(_now("2026-12-01T23:17:00+01:00"), L, CFG)["action"] == "RESUME"
    assert run.decide(_now("2026-10-30T23:17:00+01:00"), {"months": {}}, CFG)["action"] == "NONE"  # before start


# ------------------------------------------------------------------ 5. input checks
def test_price_hash_check(tmp_path):
    payload = json.dumps({"v": 1, "asof": "2026-11", "months": [], "rows": {}})
    (tmp_path / "p.json").write_text(payload)
    (tmp_path / "p.sha").write_text("SHA256:" + hashlib.sha256(payload.encode()).hexdigest())
    with pytest.raises(I.InputError, match="lacks tickers"):
        I.load_prices(tmp_path / "p.json", tmp_path / "p.sha", U, "2026-11")
    (tmp_path / "p.json").write_text(payload.replace("2026-11", "2026-12"))
    with pytest.raises(I.InputError, match="does not match"):
        I.load_prices(tmp_path / "p.json", tmp_path / "p.sha", U, "2026-11")


def test_holdings_must_match_raw_text(tmp_path):
    raw = "1 row(s):\n- Advanced Micro Devices (AMD): 1.234567 shares, value 300.00 USD\n"
    (tmp_path / "r.txt").write_text(raw)
    (tmp_path / "h.json").write_text(json.dumps({"holdings": [{"ticker": "AMD", "shares": "1.234567"}]}))
    assert I.load_holdings(tmp_path / "h.json", tmp_path / "r.txt", U) == {"AMD": "1.234567"}
    (tmp_path / "h.json").write_text(json.dumps({"holdings": [{"ticker": "AMD", "shares": "1.234568"}]}))
    with pytest.raises(I.InputError, match="does not appear"):
        I.load_holdings(tmp_path / "h.json", tmp_path / "r.txt", U)
    (tmp_path / "h.json").write_text(json.dumps({"holdings": []}))
    with pytest.raises(I.InputError, match="does not list"):
        I.load_holdings(tmp_path / "h.json", tmp_path / "r.txt", U)
    (tmp_path / "r.txt").write_text("This portfolio holds no positions.")
    assert I.load_holdings(tmp_path / "h.json", tmp_path / "r.txt", U) == {}


def test_pluto_text_parsers():
    assert I.parse_usd_cash("- DKK: 0.00 DKK cash\n- USD: 1,473.21 USD cash, 1,470.00 USD available") == (1473.21, 1470.0)
    t = "- Stocks and ETFs: 20,000.00 DKK of 20,000.00 DKK commission-free left, then 0.03% commission."
    assert I.parse_allowance_left_dkk(t) == 20000.0
    asset = ("Advanced Micro Devices, Inc. Common Stock (AMD) on NASDAQ\nLatest price 210.50 USD (+1.00% today)\n"
             "Fractional shares: yes to buy, yes to sell\n")
    amd = [s for s in U["stocks"] if s["yahoo"] == "AMD"][0]
    assert I.check_asset(asset, amd, 205.0, 0.03) == (210.5, [])
    with pytest.raises(I.InputError, match="differ"):
        I.check_asset(asset, amd, 180.0, 0.03)


def test_fetch_script_lists_exactly_the_universe():
    js = open(os.path.join(ROOT, "tools", "fetch_prices.js")).read()
    lst = js.split("const TICKERS = [", 1)[1].split("]", 1)[0]
    got = [x.strip().strip("'") for x in lst.split(",")]
    assert got == [s["yahoo"] for s in U["stocks"]] + ["SPY", "DKK=X"]


# ------------------------------------------------------------------ 6. browser fetch script (run under node with a fake Yahoo)
@pytest.mark.skipif(subprocess.run(["which", "node"], capture_output=True).returncode != 0, reason="node not installed")
def test_fetch_script_month_ends_and_hash(tmp_path):
    harness = r"""
globalThis.window = globalThis;
const days = [];
for (let t = Date.UTC(2024, 10, 1); t <= Date.UTC(2026, 10, 30); t += 86400000) {
  const d = new Date(t); if (d.getUTCDay() === 0 || d.getUTCDay() === 6) continue;
  days.push(t / 1000 + 14.5 * 3600);           // 09:30 New York
}
globalThis.fetch = async (url) => {
  const sym = decodeURIComponent(url.split('/chart/')[1].split('?')[0]);
  if (sym === 'MISSING') return { ok: false };
  const adj = days.map((_, i) => 100 + i), close = days.map((_, i) => 2 * (100 + i));
  if (sym === 'AAPL') adj[adj.length - 1] = null;  // a missing last bar
  return { ok: true, json: async () => ({ chart: { result: [{ meta: { gmtoffset: -18000 }, timestamp: days,
           indicators: { adjclose: [{ adjclose: adj }], quote: [{ close }] } }] } }) };
};
globalThis.setTimeout = (f) => f();
const src = require('fs').readFileSync(process.argv[2], 'utf8');
eval(src);
window.fetchB('2026-11').then(s => process.stdout.write(s));
"""
    (tmp_path / "h.js").write_text(harness)
    out = subprocess.run(["node", str(tmp_path / "h.js"), os.path.join(ROOT, "tools", "fetch_prices.js")],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    head, payload = out.stdout.split("\n", 1)
    assert head == "SHA256:" + hashlib.sha256(payload.encode()).hexdigest()
    p = json.loads(payload)
    assert p["months"] == ["2026-11", "2026-10", "2025-11"]
    msft = p["rows"]["MSFT"]
    assert msft["d"] == "2026-11-30"
    # index of a date in the synthetic weekday series -> adj = 100 + index
    days = [d for d in pd.date_range("2024-11-01", "2026-11-30") if d.weekday() < 5]
    ix = {d.strftime("%Y-%m-%d"): i for i, d in enumerate(days)}
    assert msft["a"] == [100 + ix["2026-11-30"], 100 + ix["2026-10-30"], 100 + ix["2025-11-28"]]
    assert msft["c"] == 2 * (100 + ix["2026-11-30"])
    assert p["rows"]["AAPL"]["d"] == "2026-11-27"     # missing last bar -> stale, caught by check_freshness



@pytest.mark.skipif(subprocess.run(["which", "node"], capture_output=True).returncode != 0, reason="node not installed")
def test_cloud_runner_writes_exactly_what_fetch_script_returns(tmp_path):
    """tools/fetch_prices_node.mjs (cloud runs) must run fetch_prices.js unchanged: same payload and
    hash as the browser path under the same fake Yahoo, written where run.py reads it, and only the
    User-Agent header added to the requests."""
    import shutil
    shutil.copytree(os.path.join(ROOT, "tools"), tmp_path / "tools")
    fake = r"""
const days = [];
for (let t = Date.UTC(2024, 10, 1); t <= Date.UTC(2026, 10, 30); t += 86400000) {
  const d = new Date(t); if (d.getUTCDay() === 0 || d.getUTCDay() === 6) continue;
  days.push(t / 1000 + 14.5 * 3600);
}
globalThis.__uas = [];
globalThis.fetch = async (url, opts) => {
  globalThis.__uas.push((opts && opts.headers && opts.headers['User-Agent']) || null);
  const adj = days.map((_, i) => 100 + i / 7), close = days.map((_, i) => 2 * (100 + i / 7));
  return { ok: true, json: async () => ({ chart: { result: [{ meta: { gmtoffset: -18000 }, timestamp: days,
           indicators: { adjclose: [{ adjclose: adj }], quote: [{ close }] } }] } }) };
};
globalThis.setTimeout = (f) => f();
"""
    ua_check = "process.on('exit', () => { if (globalThis.__uas.some(u => u !== 'Mozilla/5.0')) process.exitCode = 9; });\n"
    (tmp_path / "fake.mjs").write_text(fake + ua_check)
    run = subprocess.run(["node", "--import", str(tmp_path / "fake.mjs"), str(tmp_path / "tools" / "fetch_prices_node.mjs"),
                          "2026-11"], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    A = tmp_path / "runs" / "2026-11" / "A"
    p = I.load_prices(str(A / "prices.json"), str(A / "prices.sha256"), U, "2026-11")   # hash check passes
    assert p["rows"]["MSFT"]["d"] == "2026-11-30" and len(p["rows"]) == 102
    # the same fake data through the plain browser path gives the same payload apart from fetched_utc
    harness = fake + r"""
globalThis.window = globalThis;
eval(require('fs').readFileSync(process.argv[2], 'utf8'));
window.fetchB('2026-11').then(s => process.stdout.write(s));
"""
    (tmp_path / "h.cjs").write_text(harness)
    out = subprocess.run(["node", str(tmp_path / "h.cjs"), os.path.join(ROOT, "tools", "fetch_prices.js")],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    browser = json.loads(out.stdout.split("\n", 1)[1])
    browser.pop("fetched_utc"); p.pop("fetched_utc")
    assert p == browser
    assert subprocess.run(["node", str(tmp_path / "tools" / "fetch_prices_node.mjs"), "2026-13"],
                          capture_output=True, timeout=60).returncode == 1


def test_cloud_runner_is_pinned():
    import run
    assert "tools/fetch_prices_node.mjs" in run.CODE_FILES and "tools/fetch_prices.js" in run.CODE_FILES


# ------------------------------------------------------------------ 7. Pluto JSON form (scheduled runs receive JSON)
PJ = os.path.join(FIX, "pluto_json")


def test_json_accounts_and_allowance_from_real_run():
    # files saved verbatim by the 30 Nov 2026 scheduled run
    assert I.parse_usd_cash(open(os.path.join(PJ, "accounts.json.txt")).read()) == (1478.34, 1478.34)
    assert I.parse_allowance_left_dkk(open(os.path.join(PJ, "allowance.json.txt")).read()) == 20000.0
    reserved = '{"accounts":[{"currency":"USD","cash":"1000.00","withdrawalPower":"900","reservedForOrders":"150.5"}]}'
    assert I.parse_usd_cash(reserved) == (1000.0, 849.5)
    with pytest.raises(I.InputError, match="no USD account"):
        I.parse_usd_cash('{"accounts":[{"currency":"DKK","cash":"5"}]}')


def test_json_positions(tmp_path):
    raw_empty = open(os.path.join(PJ, "positions_empty.json.txt")).read()
    (tmp_path / "r.txt").write_text(raw_empty)
    (tmp_path / "h.json").write_text('{"holdings": []}')
    assert I.load_holdings(tmp_path / "h.json", tmp_path / "r.txt", U) == {}
    raw = json.dumps({"positions": [{"asset": {"ticker": "AMD", "name": "Advanced Micro Devices"},
                                     "quantity": "0.345123", "value": "150.00"}],
                      "collections": [], "totalCount": 1, "nextToken": None})
    (tmp_path / "r.txt").write_text(raw)
    (tmp_path / "h.json").write_text('{"holdings": [{"ticker": "AMD", "shares": "0.345123"}]}')
    assert I.load_holdings(tmp_path / "h.json", tmp_path / "r.txt", U) == {"AMD": "0.345123"}
    (tmp_path / "h.json").write_text('{"holdings": []}')
    with pytest.raises(I.InputError, match="1 holdings but positions.json lists 0"):
        I.load_holdings(tmp_path / "h.json", tmp_path / "r.txt", U)
    (tmp_path / "r.txt").write_text(raw.replace('"nextToken": null', '"nextToken": "abc"'))
    with pytest.raises(I.InputError, match="more pages"):
        I.load_holdings(tmp_path / "h.json", tmp_path / "r.txt", U)


@pytest.mark.parametrize("doc", [
    {"id": "47793abc-25a9-44fc-9d02-cc5ee64c4d77", "name": "Advanced Micro Devices", "ticker": "AMD",
     "exchange": "NASDAQ", "latestPrice": {"amount": "430.05", "currency": "USD"}, "changeTodayPercent": "1.3",
     "fractional": {"buy": True, "sell": True}},
    {"asset": {"id": "47793abc-25a9-44fc-9d02-cc5ee64c4d77", "symbol": "AMD", "exchangeCode": "NASDAQ"},
     "price": 430.05, "fractionalSharesBuy": True, "fractionalSharesSell": True},
])
def test_json_get_asset(doc):
    amd = [s for s in U["stocks"] if s["yahoo"] == "AMD"][0]
    price, warn = I.check_asset(json.dumps(doc), amd, 424.0, 0.10)
    assert price == 430.05 and warn == []
    with pytest.raises(I.InputError, match="differ"):
        I.check_asset(json.dumps(doc), amd, 300.0, 0.10)
    wrong = json.dumps(doc).replace('"AMD"', '"AMDX"')
    with pytest.raises(I.InputError, match="is not AMD"):
        I.check_asset(wrong, amd, 424.0, 0.10)
    whole = json.dumps(doc).replace("true", "false")
    with pytest.raises(I.InputError, match="fractions"):
        I.check_asset(whole, amd, 424.0, 0.10)
    bare = json.dumps({"id": amd["asset_id"], "ticker": "AMD"})
    assert I.check_asset(bare, amd, 424.0, 0.10)[1]          # unknown fields -> warnings, not a stop


def test_proposal_problem():
    assert I.proposal_problem('{"orderIntentId": "abc", "status": "WAITING", "errors": []}') is None
    assert I.proposal_problem('{"orderIntentId": "abc", "status": "REJECTED"}')
    assert I.proposal_problem('{"orderIntentId": "abc", "errors": [{"code": "X"}]}')
    assert I.proposal_problem("Proposed 10 orders. Order intent abc is waiting for acceptance.") is None
    assert I.proposal_problem("Error: insufficient buying power")


def test_replay_30_nov_run_now_plans(tmp_path):
    """The 30 Nov 2026 run stopped on the JSON accounts file. Replaying its saved inputs
    must now produce a plan (no holdings, invested, buys only)."""
    import shutil
    work = tmp_path / "repo"
    shutil.copytree(ROOT, work, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"))
    (work / "state" / "ledger.json").write_text('{"months": {}}')
    src = os.path.join(ROOT, "runs", "2026-11", "A")
    if not os.path.exists(os.path.join(src, "prices.json")):
        pytest.skip("run inputs not present")
    out = subprocess.run([sys.executable, str(work / "run.py"), "plan", "--month", "2026-11",
                          "--expected-date", "2026-11-30"], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    res = json.loads(out.stdout)
    assert res["status"] == "BUYS_PLANNED" and len(res["picks"]) == 10


# ------------------------------------------------------------------ write-ahead proposal marker
def _repo_with_plan(tmp_path):
    """Copy of the repo with an empty ledger and November planned from the saved 30 Nov inputs."""
    import shutil
    work = tmp_path / "repo"
    shutil.copytree(ROOT, work, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"))
    if not (work / "runs" / "2026-11" / "A" / "prices.json").exists():
        pytest.skip("run inputs not present")
    (work / "state" / "ledger.json").write_text('{"months": {}}')
    for f in ("plan.json", "proposal_A.json", "proposal_B.json", "assets_B_ok.json",
              "proposal_B_response.txt"):
        p = work / "runs" / "2026-11" / f
        if p.exists():
            p.unlink()
    r = _cli(work, "plan", "--month", "2026-11", "--expected-date", "2026-11-30", "--late")
    assert r.returncode == 0 and json.loads(r.stdout)["status"] == "BUYS_PLANNED", r.stdout + r.stderr
    return work


def _cli(work, *args):
    return subprocess.run([sys.executable, str(work / "run.py"), *args], capture_output=True, text=True)


def _status(work, now):
    return json.loads(_cli(work, "status", "--now", now).stdout)


def _mark_assets_checked(work, phase="B"):
    sys.path.insert(0, str(work))
    prop = json.load(open(work / "runs" / "2026-11" / f"proposal_{phase}.json"))
    (work / "runs" / "2026-11" / f"assets_{phase}_ok.json").write_text(
        json.dumps({"pluto_prices": {}, "warnings": [], "proposal_sha256": run.canonical_hash(prop)}))


def _ledger_status(work, month="2026-11"):
    return json.load(open(work / "state" / "ledger.json"))["months"][month]["status"]


def test_decide_blocks_on_unrecorded_proposal():
    L = {"months": {"2026-11": {"status": "PROPOSING_B"}}}
    from zoneinfo import ZoneInfo
    for now in ("2026-12-01T22:47:00+01:00", "2026-12-31T22:47:00+01:00", "2027-01-04T22:47:00+01:00"):
        t = dt.datetime.fromisoformat(now).astimezone(ZoneInfo("America/New_York"))
        out = run.decide(t, L, CFG)
        assert out["action"] == "UNRECORDED" and out["month"] == "2026-11" and out["phase"] == "B"
        assert "Pluto" in out["message"]


def test_proposing_requires_the_asset_check_and_comes_before_recording(tmp_path):
    work = _repo_with_plan(tmp_path)
    resp = work / "runs" / "2026-11" / "proposal_B_response.txt"
    resp.write_text('{"orderIntentId": "intent-123", "status": "WAITING"}')
    _mark_assets_checked(work)
    # recording without the marker is refused: the marker must have been pushed first
    assert _cli(work, "record-proposal", "--month", "2026-11", "--phase", "B",
                "--intent-id", "intent-123").returncode == 2
    resp.unlink()
    (work / "runs" / "2026-11" / "assets_B_ok.json").unlink()
    assert _cli(work, "proposing", "--month", "2026-11", "--phase", "B").returncode == 2   # no asset check
    _mark_assets_checked(work)
    assert _cli(work, "proposing", "--month", "2026-11", "--phase", "A").returncode == 2   # wrong phase
    r = _cli(work, "proposing", "--month", "2026-11", "--phase", "B")
    assert r.returncode == 0, r.stdout
    assert _ledger_status(work) == "PROPOSING_B"
    # a fresh clone that sees only the marker must not propose again
    assert _status(work, "2026-12-01T22:47:00+01:00")["action"] == "UNRECORDED"
    assert _cli(work, "proposing", "--month", "2026-11", "--phase", "B").returncode == 2   # not twice
    resp.write_text('{"orderIntentId": "intent-123", "status": "WAITING"}')
    r = _cli(work, "record-proposal", "--month", "2026-11", "--phase", "B", "--intent-id", "intent-123")
    assert r.returncode == 0, r.stdout
    assert _ledger_status(work) == "BUYS_PROPOSED"
    assert _status(work, "2026-12-01T22:47:00+01:00")["action"] == "NONE"


@pytest.mark.parametrize("outcome,status,action", [
    ("proposed", "BUYS_PROPOSED", "NONE"),
    ("not-sent", "BUYS_PLANNED", "RESUME"),
    ("skip", "SKIPPED", "NONE"),
])
def test_resolve_unrecorded_proposal(tmp_path, outcome, status, action):
    work = _repo_with_plan(tmp_path)
    _mark_assets_checked(work)
    assert _cli(work, "proposing", "--month", "2026-11", "--phase", "B").returncode == 0
    r = _cli(work, "resolve", "--month", "2026-11", "--phase", "B", "--outcome", outcome,
             "--note", "checked in the Pluto app")
    assert r.returncode == 0, r.stdout
    assert _ledger_status(work) == status
    assert _status(work, "2026-12-01T22:47:00+01:00")["action"] == action


def test_resolve_refuses_other_states(tmp_path):
    work = _repo_with_plan(tmp_path)
    _cli(work, "stop", "--month", "2026-11", "--reason", "test")
    assert _cli(work, "resolve", "--month", "2026-11", "--phase", "B", "--outcome", "proposed",
                "--note", "x").returncode == 2


def test_stop_keeps_the_proposing_marker(tmp_path):
    """A Pluto error during propose_orders leads to `stop`; the proposal may still exist, so the
    marker must survive and the next run must report UNRECORDED rather than plan again."""
    work = _repo_with_plan(tmp_path)
    _mark_assets_checked(work)
    assert _cli(work, "proposing", "--month", "2026-11", "--phase", "B").returncode == 0
    assert _cli(work, "stop", "--month", "2026-11", "--reason", "Pluto tool error").returncode == 0
    assert _ledger_status(work) == "PROPOSING_B"
    assert _status(work, "2026-12-01T22:47:00+01:00")["action"] == "UNRECORDED"
