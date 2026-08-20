# CASHCAT paper trader

Simulated trading against **live** Robinhood Chain state. Fills are priced from real
QuoterV2 quotes at the moment of the trade, so fees, price impact and gas are the numbers
the pool would actually have charged — not a modelled guess.

**Paper mode is read-only.** It never signs or broadcasts a transaction and never needs a
private key. Live execution is deliberately not implemented (see `cashcat/execution.py`).

No dependencies. Runs on stock Python 3.9+.

## Quick start

Verify every read path before anything else:

```bash
python3 run.py --check
```

Exercise the execution machinery (the smoke-test strategy has **no edge** — it exists only
to prove quotes, fills, cost accounting and the journal all work):

```bash
python3 run.py --strategy smoke-test --bar-seconds 30 --minutes 10
```

Run your own strategy once it's written into `MyStrategy`:

```bash
python3 run.py --strategy my-strategy --minutes 60
```

## Where things live

| File | Purpose |
|---|---|
| `run.py` | CLI entry point and preflight diagnostics |
| `config.json` | All tunables — sizing, stops, timing |
| `cashcat/strategy.py` | **Your rules go in `MyStrategy`** |
| `cashcat/chain.py` | Read-only RPC: spot price, quotes, routing |
| `cashcat/execution.py` | `PaperExecutor` (real quotes) / `LiveExecutor` (not wired) |
| `cashcat/risk.py` | Sizing, stops, circuit breakers — strategy cannot override |
| `cashcat/engine.py` | Poll → bar → strategy → risk → fill loop |
| `cashcat/journal.py` | SQLite log of every fill and equity sample |
| `VENUE.md` | Measured facts about the chain, pools and costs |

## Design notes

**Costs are itemised, never buried in the fill price.** Every fill records `fee`, `impact`,
`gas` and `latency` separately, so the run summary can answer "did the strategy lose, or did
the fees?" without guesswork.

**Latency is modelled, not assumed away.** On each order the executor waits
`simulated_latency_ms`, then re-reads the pool and fills at the *new* price. Drift during
that window is booked as a `latency` cost. This is the single most common way a paper trader
flatters itself relative to live, so it is on by default (250 ms).

**Execution is routed per order.** Which fee tier is cheaper depends on trade size — the
0.3% pool is ~3x cheaper below ~2.5 WETH, the 1% pool wins above it. `Chain.best_route`
quotes both and takes the better fill rather than committing to one.

**Risk rails run on every tick, not on bar close.** Stop-loss, take-profit, trailing stop and
max-hold live in `config.json` and are enforced by `RiskManager`, independent of the strategy.
Don't reimplement them inside `MyStrategy` — they react faster there.

**Equity is reported two ways.** "Marked" values tokens at mid; "if closed" runs a real exit
quote. The gap between them is the exit cost you have not paid yet.

## Two things the measurements say

Both are in `VENUE.md` with the supporting numbers:

1. **Round-trip cost is ~0.65–0.9%** at ≤0.5 WETH when routed to the 0.3% pool — about 3x
   better than the 1% pool. A strategy's average edge has to clear that to make money.
2. **The pools are quiet: one swap every ~24–34 s.** Roughly 90% of CASHCAT volume is matched
   inside Robinhood off-chain and never reaches Uniswap. Sub-second strategies have nothing
   to react to; `bar_seconds` below ~30 mostly produces empty bars.

## Analysing a run

```bash
sqlite3 data/journal.db "SELECT side, qty, price, fee, impact, gas, latency, reason FROM fills WHERE run_id=(SELECT MAX(run_id) FROM runs);"
```
