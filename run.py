#!/usr/bin/env python3
"""
run.py - the only entry point a monthly run uses. Every decision is made here, in code.
The runner (Claude) only fetches inputs, saves them where this script expects them,
passes this script's outputs to Pluto unchanged, and relays its messages.

Exit codes: 0 = done, 2 = STOP (an input failed a check; propose nothing), 3 = WAIT.

Proposals are write-ahead: `proposing` marks the month PROPOSING_<phase> in the ledger, and the
runner must commit and push that marker *before* calling Pluto's propose_orders. A clone that
finds a PROPOSING_* month therefore knows a proposal may exist that was never recorded, and
`status` returns UNRECORDED instead of planning again. Only the owner clears it, with `resolve`.

Commands (see RUNBOOK.md for the full procedure):
  fingerprint                       hash of all code + config (pinned in the scheduled task)
  status   --now ISO8601            what to do now: PLAN / LATE_PLAN / BUYS / RESUME / EXPIRE /
                                    UNRECORDED / NONE
  plan     --month M --expected-date D [--late]
  check-assets    --month M --phase A|B
  proposing       --month M --phase A|B      write-ahead marker; commit and push it before proposing
  record-proposal --month M --phase A|B --intent-id ID
  resolve  --month M --phase A|B --outcome proposed|not-sent|skip --note TEXT   (owner only)
  buys     --month M
  stop     --month M --reason TEXT
  expire   --month M
  summary  --month M
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from strategy import nyse_calendar as cal                    # noqa: E402
from strategy.signal_b import compute_signal                 # noqa: E402
from strategy.orders import plan_phase_a, plan_phase_b, proposal_args  # noqa: E402
from strategy import inputs as I                             # noqa: E402

CODE_FILES = ["run.py", "RUNBOOK.md", "strategy/__init__.py", "strategy/config.json", "strategy/universe.json",
              "strategy/nyse_calendar.py", "strategy/signal_b.py", "strategy/orders.py", "strategy/inputs.py",
              "tools/fetch_prices.js", "tools/fetch_prices_node.mjs"]
LEDGER = os.path.join(ROOT, "state", "ledger.json")
DONE_STATES = {"SELLS_PROPOSED", "BUYS_PROPOSED", "DONE_NO_TRADES", "EXPIRED", "SKIPPED"}
RESUME_STATES = {"PLANNED_A": "A", "BUYS_PLANNED": "B"}
PLANNED_STATE = {"A": "PLANNED_A", "B": "BUYS_PLANNED"}
PROPOSING_STATE = {"A": "PROPOSING_A", "B": "PROPOSING_B"}
PROPOSED_STATE = {"A": "SELLS_PROPOSED", "B": "BUYS_PROPOSED"}


# ----------------------------------------------------------------------------- helpers
def jload(p):
    with open(p) as f:
        return json.load(f)


def jsave(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.write("\n")


def cfg():
    return jload(os.path.join(ROOT, "strategy", "config.json"))


def universe():
    return jload(os.path.join(ROOT, "strategy", "universe.json"))


def mdir(month, *parts):
    return os.path.join(ROOT, "runs", month, *parts)


def ledger():
    return jload(LEDGER) if os.path.exists(LEDGER) else {"months": {}}


def set_status(month, status, **extra):
    L = ledger()
    e = L["months"].get(month, {})
    e.update(extra)
    e["status"] = status
    e["updated_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    L["months"][month] = e
    jsave(LEDGER, L)


def month_add(m, k):
    y, mo = map(int, m.split("-"))
    t = y * 12 + mo - 1 + k
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


def stop(msg):
    print("STOP: " + msg)
    sys.exit(2)


def fingerprint():
    h = hashlib.sha256()
    for f in CODE_FILES:
        h.update(f.encode() + b"\0")
        with open(os.path.join(ROOT, f), "rb") as fh:
            h.update(fh.read())
        h.update(b"\0")
    return h.hexdigest()


def canonical_hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ----------------------------------------------------------------------------- status
def decide(now_ny, L, c):
    d = now_ny.date()
    cur = f"{d.year:04d}-{d.month:02d}"
    prev = month_add(cur, -1)
    st = lambda m: L["months"].get(m, {}).get("status")            # noqa: E731
    follow = c["last_day_of_month_for_followups"]
    # a proposal marker that was pushed but never followed by a recorded result blocks everything,
    # in any month, until the owner resolves it: the proposal may be waiting in the Pluto app
    for m in sorted(L["months"]):
        for ph, s in PROPOSING_STATE.items():
            if st(m) == s:
                return {"action": "UNRECORDED", "month": m, "phase": ph, "message": (
                    f"Strategy B run stopped: an earlier run marked month {m} as proposing "
                    f"{'sells' if ph == 'A' else 'buys'} (phase {ph}) but never recorded the result. "
                    "A proposal may be waiting in the Pluto app, so nothing new will be proposed. "
                    "Check Pluto, then record what happened in a chat with "
                    f"`python run.py resolve --month {m} --phase {ph} --outcome proposed|not-sent|skip`.")}
    for m in (prev, cur):
        if st(m) in RESUME_STATES and not (m == prev and d.day > follow):
            # a previous run stopped between planning and proposing: finish that step
            return {"action": "RESUME", "month": m, "phase": RESUME_STATES[st(m)]}
        if st(m) == "SELLS_PROPOSED":
            if m == prev and d.day > follow:
                return {"action": "EXPIRE", "month": m}
            return {"action": "BUYS", "month": m}
    start = c["start_month"]
    if cur >= start and st(cur) not in DONE_STATES:
        ltd = cal.last_trading_day(d.year, d.month)
        if d == ltd and (now_ny.hour, now_ny.minute) >= (16, 30):
            return {"action": "PLAN", "month": cur, "expected_date": ltd.isoformat(), "late": False}
        if d > ltd:
            return {"action": "LATE_PLAN", "month": cur, "expected_date": ltd.isoformat(), "late": True}
    if prev >= start and st(prev) not in DONE_STATES and d.day <= follow:
        y, mo = map(int, prev.split("-"))
        return {"action": "LATE_PLAN", "month": prev,
                "expected_date": cal.last_trading_day(y, mo).isoformat(), "late": True}
    return {"action": "NONE"}


def cmd_status(a):
    now = dt.datetime.fromisoformat(a.now).astimezone(ZoneInfo("America/New_York"))
    out = decide(now, ledger(), cfg())
    out["now_new_york"] = now.strftime("%Y-%m-%d %H:%M")
    print(json.dumps(out))


# ----------------------------------------------------------------------------- plan (phase A)
def cmd_plan(a):
    c, U = cfg(), universe()
    M = a.month
    A = mdir(M, "A")
    try:
        p = I.load_prices(os.path.join(A, "prices.json"), os.path.join(A, "prices.sha256"), U, M)
        rows, spy, closes, dates = I.price_rows(p, U)
        stale = I.check_freshness(dates, a.expected_date)
        holdings = I.load_holdings(os.path.join(A, "positions.json"), os.path.join(A, "positions.txt"), U)
        cash_total, cash_avail = I.parse_usd_cash(open(os.path.join(A, "accounts.txt")).read())
        allowance_left = I.parse_allowance_left_dkk(open(os.path.join(A, "allowance.txt")).read())
    except (I.InputError, OSError, KeyError, ValueError) as e:
        stop(str(e))
    # a stock whose last price is not from the month-end session is not ranked this month
    for t in stale:
        rows[t] = (None, None, None)
    sig = compute_signal(rows, spy, n=c["n_holdings"])
    try:
        A_plan = plan_phase_a(sig, holdings, closes, cash_avail, c)
    except ValueError as e:
        stop(str(e))
    plan = {
        "month": M, "late": bool(a.late), "month_end_date": a.expected_date,
        "spy_12m_return": round(sig["spy_12m"], 6), "invested": sig["invested"],
        "picks": sig["picks"],
        "ranking_top15": [[t, round(s, 6)] for t, s in sig["ranking"][:15]],
        "not_ranked_stale_price": stale,
        "closes_used": {t: closes[t] for t in sorted(set(sig["picks"]) | set(holdings))},
        "holdings_before": holdings, "usd_cash_available": cash_avail,
        "allowance_left_dkk": allowance_left,
        "nav_usd": A_plan["nav_usd"], "targets_usd": A_plan["targets_usd"], "sells": A_plan["sells"],
        "prices_sha256": open(os.path.join(A, "prices.sha256")).read().strip(),
        "code_fingerprint": fingerprint(),
    }
    ubt = {s["yahoo"]: s for s in U["stocks"]}
    if A_plan["sells"]:
        plan["next_step"] = "propose phase A (sells); buys follow once the sells have filled"
        jsave(mdir(M, "proposal_A.json"), proposal_args(A_plan["sells"], ubt, c))
        status = "PLANNED_A"
    else:
        B = plan_phase_b(A_plan["targets_usd"], holdings, closes, cash_avail, c)
        plan["buys"] = B
        if B["buys"]:
            plan["next_step"] = "no sells needed: propose phase B (buys) now"
            jsave(mdir(M, "proposal_B.json"), proposal_args(B["buys"], ubt, c))
            status = "BUYS_PLANNED"
        else:
            plan["next_step"] = "nothing to trade"
            status = "DONE_NO_TRADES"
    plan["plan_sha256"] = canonical_hash({k: v for k, v in plan.items() if k != "plan_sha256"})
    jsave(mdir(M, "plan.json"), plan)
    set_status(M, status, plan_sha256=plan["plan_sha256"])
    print(json.dumps({"status": status, "plan_sha256": plan["plan_sha256"], "invested": sig["invested"],
                      "picks": sig["picks"], "next_step": plan["next_step"]}))


# ----------------------------------------------------------------------------- phase B
def cmd_buys(a):
    c, U = cfg(), universe()
    M = a.month
    plan = jload(mdir(M, "plan.json"))
    B = mdir(M, "B")
    try:
        after = I.load_holdings(os.path.join(B, "positions.json"), os.path.join(B, "positions.txt"), U)
        cash_total, cash_avail = I.parse_usd_cash(open(os.path.join(B, "accounts.txt")).read())
    except (I.InputError, OSError, KeyError, ValueError) as e:
        stop(str(e))
    pending = []
    for s in plan["sells"]:
        before = float(plan["holdings_before"].get(s["ticker"], "0"))
        now = float(after.get(s["ticker"], "0"))
        if now > before - float(s["shares"]) + 1e-6:
            pending.append(s["ticker"])
    if pending:
        print(json.dumps({"status": "WAIT", "sells_not_filled": pending}))
        sys.exit(3)
    closes = plan["closes_used"]
    Bp = plan_phase_b(plan["targets_usd"], after, closes, cash_avail, c)
    plan["buys"] = Bp
    plan["holdings_after_sells"] = after
    plan["usd_cash_after_sells"] = cash_avail
    ubt = {s["yahoo"]: s for s in U["stocks"]}
    if Bp["buys"]:
        jsave(mdir(M, "proposal_B.json"), proposal_args(Bp["buys"], ubt, c))
        status = "BUYS_PLANNED"
    else:
        status = "DONE_NO_TRADES"
    jsave(mdir(M, "plan.json"), plan)
    set_status(M, status)
    print(json.dumps({"status": status, "buys": Bp["buys"], "scale": Bp["scale"]}))


# ----------------------------------------------------------------------------- checks around proposing
def cmd_check_assets(a):
    c, U = cfg(), universe()
    M, ph = a.month, a.phase
    plan = jload(mdir(M, "plan.json"))
    prop = jload(mdir(M, f"proposal_{ph}.json"))
    by_id = {s["asset_id"]: s for s in U["stocks"]}
    tol = c["price_check_tolerance_late"] if (plan["late"] or ph == "B") else c["price_check_tolerance_same_day"]
    checked, warnings = {}, []
    try:
        for o in prop["orders"]:
            s = by_id[o["assetId"]]
            path = mdir(M, "assets", s["pluto_ticker"] + ".txt")
            if not os.path.exists(path):
                raise I.InputError(f"missing get_asset output {path}")
            ref = plan["closes_used"].get(s["yahoo"])
            price, warn = I.check_asset(open(path).read(), s, ref, tol)
            checked[s["pluto_ticker"]] = price
            warnings += warn
    except (I.InputError, KeyError) as e:
        stop(str(e))
    jsave(mdir(M, f"assets_{ph}_ok.json"), {"pluto_prices": checked, "warnings": warnings,
                                             "proposal_sha256": canonical_hash(prop)})
    print(json.dumps({"status": "OK", "checked": sorted(checked), "warnings": warnings}))


def _checked_proposal(M, ph):
    try:
        prop = jload(mdir(M, f"proposal_{ph}.json"))
        ok = jload(mdir(M, f"assets_{ph}_ok.json"))
    except OSError as e:
        stop(f"missing file: {e}")
    if ok["proposal_sha256"] != canonical_hash(prop):
        stop("proposal file changed after the asset check")
    return prop


def cmd_proposing(a):
    M, ph = a.month, a.phase
    st = ledger()["months"].get(M, {}).get("status")
    if st != PLANNED_STATE[ph]:
        stop(f"month {M} is {st}, not {PLANNED_STATE[ph]}: phase {ph} cannot be proposed now")
    if os.path.exists(mdir(M, f"proposal_{ph}_response.txt")):
        stop(f"proposal_{ph}_response.txt already exists: phase {ph} was already proposed")
    prop = _checked_proposal(M, ph)
    set_status(M, PROPOSING_STATE[ph], **{f"proposing_{ph}_sha256": canonical_hash(prop)})
    print(json.dumps({"status": PROPOSING_STATE[ph],
                      "next_step": "commit and push this marker; propose only if the push succeeded"}))


def cmd_record_proposal(a):
    M, ph = a.month, a.phase
    st = ledger()["months"].get(M, {}).get("status")
    if st != PROPOSING_STATE[ph]:
        stop(f"month {M} is {st}, not {PROPOSING_STATE[ph]}: the proposing marker was not set")
    prop = _checked_proposal(M, ph)
    resp_path = mdir(M, f"proposal_{ph}_response.txt")
    resp = open(resp_path).read()
    if a.intent_id not in resp:
        stop("the intent id is not in the saved propose_orders response")
    problem = I.proposal_problem(resp)
    if problem:
        stop("propose_orders reported a problem (" + problem + "): see " + resp_path)
    status = PROPOSED_STATE[ph]
    set_status(M, status, **{f"intent_{ph}": a.intent_id})
    print(json.dumps({"status": status}))


def cmd_resolve(a):
    """Owner only, from a chat: record what happened to a proposal whose result was never recorded."""
    M, ph = a.month, a.phase
    st = ledger()["months"].get(M, {}).get("status")
    if st not in (PROPOSING_STATE[ph], PLANNED_STATE[ph]):
        stop(f"month {M} is {st}: only {PROPOSING_STATE[ph]} or {PLANNED_STATE[ph]} can be resolved")
    status = {"proposed": PROPOSED_STATE[ph], "not-sent": PLANNED_STATE[ph], "skip": "SKIPPED"}[a.outcome]
    extra = {f"resolved_{ph}": a.outcome, f"resolved_{ph}_note": a.note}
    if a.intent_id:
        extra[f"intent_{ph}"] = a.intent_id
    set_status(M, status, **extra)
    print(json.dumps({"status": status}))


def cmd_stop(a):
    st = ledger()["months"].get(a.month, {}).get("status")
    if st in PROPOSING_STATE.values():
        # the proposal may have reached Pluto: keep the marker so no later run proposes again
        set_status(a.month, st, stop_reason=a.reason)
        print(json.dumps({"status": st, "note": "proposing marker kept; the owner must resolve it"}))
        return
    set_status(a.month, "STOPPED", reason=a.reason)
    print(json.dumps({"status": "STOPPED"}))


def cmd_expire(a):
    set_status(a.month, "EXPIRED", reason="sells were not executed by the follow-up deadline")
    print(json.dumps({"status": "EXPIRED"}))


# ----------------------------------------------------------------------------- message for the owner
def cmd_summary(a):
    M = a.month
    U = universe()
    pt = {s["yahoo"]: s["pluto_ticker"] for s in U["stocks"]}
    plan = jload(mdir(M, "plan.json"))
    st = ledger()["months"].get(M, {}).get("status")
    lines = [f"Strategy B, {M} (month-end close {plan['month_end_date']}{', late run' if plan['late'] else ''})",
             f"S&P 500 (SPY) 12-month return: {plan['spy_12m_return']:+.1%} -> "
             f"{'INVESTED' if plan['invested'] else 'CASH'}"]
    if plan["invested"]:
        lines.append("Top 10: " + ", ".join(pt[t] for t in plan["picks"]))
    lines.append(f"Account value at the close: ${plan['nav_usd']:,.2f}")
    for ph in ("A", "B"):
        p = mdir(M, f"proposal_{ph}.json")
        if os.path.exists(p) and st in ({"SELLS_PROPOSED"} if ph == "A" else {"BUYS_PROPOSED"}):
            prop = jload(p)
            by_id = {s["asset_id"]: s["pluto_ticker"] for s in U["stocks"]}
            lines.append(f"\nProposed in Pluto ({'sells' if ph == 'A' else 'buys'}), "
                         f"{len(prop['orders'])} orders, plan {plan['plan_sha256'][:10]}:")
            for o in prop["orders"]:
                q = f"{o['shares']} shares" if o["side"] == "SELL" else f"${o['amount']}"
                lines.append(f"  {o['side']:4s} {by_id[o['assetId']]:6s} {q}")
            okp = mdir(M, f"assets_{ph}_ok.json")
            for w in (jload(okp).get("warnings", []) if os.path.exists(okp) else []):
                lines.append("Note: " + w)
            lines.append("Accept only if the Pluto app shows exactly these orders.")
            if ph == "A":
                lines.append("The buys follow after these sells have filled.")
    if st == "DONE_NO_TRADES":
        lines.append("\nNo trades this month: " + plan.get("next_step", ""))
        b = plan.get("buys")
        if b and not b["buys"] and plan["invested"]:
            lines.append(f"(USD cash available ${plan.get('usd_cash_available', 0):,.2f} is too small for "
                         f"${cfg()['min_trade_usd']:.0f} minimum orders.)")
    print("\n".join(lines))


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("fingerprint")
    s = sp.add_parser("status"); s.add_argument("--now", required=True)
    s = sp.add_parser("plan"); s.add_argument("--month", required=True); s.add_argument("--expected-date", required=True)
    s.add_argument("--late", action="store_true")
    s = sp.add_parser("buys"); s.add_argument("--month", required=True)
    s = sp.add_parser("check-assets"); s.add_argument("--month", required=True); s.add_argument("--phase", choices=["A", "B"], required=True)
    s = sp.add_parser("proposing"); s.add_argument("--month", required=True); s.add_argument("--phase", choices=["A", "B"], required=True)
    s = sp.add_parser("resolve"); s.add_argument("--month", required=True); s.add_argument("--phase", choices=["A", "B"], required=True)
    s.add_argument("--outcome", choices=["proposed", "not-sent", "skip"], required=True)
    s.add_argument("--note", required=True); s.add_argument("--intent-id")
    s = sp.add_parser("record-proposal"); s.add_argument("--month", required=True)
    s.add_argument("--phase", choices=["A", "B"], required=True); s.add_argument("--intent-id", required=True)
    s = sp.add_parser("stop"); s.add_argument("--month", required=True); s.add_argument("--reason", required=True)
    s = sp.add_parser("expire"); s.add_argument("--month", required=True)
    s = sp.add_parser("summary"); s.add_argument("--month", required=True)
    a = ap.parse_args()
    if a.cmd == "fingerprint":
        print(fingerprint())
        return
    {"status": cmd_status, "plan": cmd_plan, "buys": cmd_buys, "check-assets": cmd_check_assets,
     "proposing": cmd_proposing, "record-proposal": cmd_record_proposal, "resolve": cmd_resolve, "stop": cmd_stop, "expire": cmd_expire,
     "summary": cmd_summary}[a.cmd](a)


if __name__ == "__main__":
    main()
