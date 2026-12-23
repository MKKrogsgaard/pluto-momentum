# pluto-momentum

Live implementation of **strategy B** from the November 2026 backtest report: each month, hold
the 10 stocks (out of a fixed list of 100 US large caps) with the best 12-month return,
skipping the latest month, equally weighted. Hold cash instead when the S&P 500's 12-month
total return (SPY) is negative. Trades go through the owner's Pluto account as proposals that
the owner accepts in the Pluto app.

## How it stays faithful to the strategy

| Piece | Where | Why it can't drift |
| --- | --- | --- |
| The rule | `strategy/signal_b.py` | Pure function. `tests/` prove it reproduces the backtest's holdings for all 321 months (Feb 2000 - Oct 2026). |
| Orders | `strategy/orders.py` | Pure function of signal, positions, cash and month-end prices. |
| Universe and Pluto IDs | `strategy/universe.json` | Pinned. Every order's asset is re-checked against Pluto before proposing. |
| Price data | `tools/fetch_prices.js`, run in the cloud by `tools/fetch_prices_node.mjs` | Both pinned. The runner executes the original script unchanged under Node (only a User-Agent header is added), writes its output to disk itself, and the output carries a SHA-256 that `run.py` verifies. |
| The procedure | `RUNBOOK.md` | Pinned. Every step is a `run.py` command. |
| All of the above | `python run.py fingerprint` | The scheduled task refuses to run if this hash differs from the approved one. |
| Every run | `runs/YYYY-MM/`, `state/ledger.json` | Inputs, plan, proposal and responses are committed, so anyone can rerun `run.py` and get the same orders. |

Nothing trades without the owner: Pluto only lets the runner *propose* orders, and the owner
confirms each order in the app.

Nothing is proposed twice: before calling Pluto, a run pushes a `PROPOSING_*` marker to this
repository, and proposes only if that push succeeded. A later run that finds a marker without a
recorded result stops and asks the owner (`run.py resolve`) instead of proposing again.

## Month timeline

1. Last NYSE trading day, after the close (the run fires in the cloud at 22:47 Copenhagen time on days
   28-31): compute the signal. If any holding must be sold or trimmed, propose the sells.
   If not, propose the buys straight away.
2. Days 1-6 of the next month: once the sells have filled, propose the buys from the cash
   actually available. If the sells are still not accepted by day 6, the month is skipped.

A run that misses the month-end (Yahoo unreachable, data stale) catches up on days 1-6 using the
month-end close.

## Run the tests

```
python -m pytest -q tests
```

## Changing the strategy

Any change (parameters, universe, procedure) is a code change: edit, run the tests, commit,
and update the fingerprint in the scheduled task. Runs never edit these files.
