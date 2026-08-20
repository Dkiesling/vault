#!/usr/bin/env python3
"""Real Axiom + pump.fun trading costs.

Three things come out of your pocket on every fill, and the third is the one
that quietly kills small accounts:

    Axiom platform fee   1% gross, rebated by rank down to 0.75% net
    pump.fun swap fee    market-cap tiered, 1.25% on the bonding curve
                         falling to 0.30% above $20M
    priority + Jito tip  0.002 SOL by default, FLAT — it costs the same on a
                         $5 buy as on a $5,000 one

At ~$200/SOL that flat 0.002 SOL is $0.40 a fill. On a $5 position that is 8%
each way before a single percentage-based fee is charged. This is why laddering
out of a tiny position in four 25% chunks is not free.

Sources:
    pump.fun tiers      pump-fun/pump-public-docs docs/fees.png (the on-chain
                        FeeConfig tier table, effective Sept 1)
    Axiom tiers         Axiom's published 1% gross / cashback-by-rank schedule
    priority + tip      Axiom's own defaults, 0.001 SOL each
"""
from __future__ import annotations
import json, threading, time, urllib.request

SOL_MINT = "So11111111111111111111111111111111111111112"
JUP = "https://lite-api.jup.ag/price/v3?ids="

# (market cap floor in USD, total swap fee) — creator + protocol + LP combined.
# Below $85k covers both the bonding curve and a freshly graduated pool; they
# charge the same 1.25%.
PUMP_TIERS = [
    (0, .0125), (85e3, .0120), (300e3, .0115), (500e3, .0110), (700e3, .0105),
    (900e3, .0100), (2e6, .0095), (3e6, .0090), (4e6, .0085), (5e6, .0080),
    (6e6, .0075), (7e6, .0070), (8e6, .0065), (9e6, .0060), (10e6, .0055),
    (11e6, .0053), (12e6, .0050), (13e6, .0048), (14e6, .0045), (15e6, .0043),
    (16e6, .0040), (17e6, .0038), (18e6, .0035), (19e6, .0033), (20e6, .0030),
]

# Axiom net fee after the SOL cashback for each rank. Gross is always 1%.
AXIOM_TIERS = [
    ("wood", .0095), ("bronze", .0090), ("silver", .00875), ("gold", .0085),
    ("platinum", .00825), ("diamond", .0080), ("champion", .0075),
]
AXIOM = dict(AXIOM_TIERS)

# A non-pump Solana pool (Raydium, Meteora, Orca) charges its own LP fee
# instead of the pump.fun tier.
AMM_FEE = .0025
SOL_BASE_FEE = 0.000005          # signature fee, real but rounding error

DEFAULTS = {
    "tier": "wood",              # Axiom rank
    "referral": False,           # signed up under a referral link: 10% off
    "priority_sol": 0.001,       # Axiom default
    "tip_sol": 0.001,            # Axiom default (Jito bundle)
    "slippage_pct": 0.0,         # what you actually give up to the pool, if any
}

_sol = [0.0, 0.0]                # (fetched_at, price)
_lock = threading.Lock()


def sol_usd(max_age=60.0):
    """SOL in dollars — the flat fees are quoted in SOL, so this sets their bite."""
    with _lock:
        t, px = _sol
        if px and time.time() - t < max_age:
            return px
    try:
        r = urllib.request.Request(JUP + SOL_MINT,
                                   headers={"User-Agent": "curl/8.4.0"})
        d = json.load(urllib.request.urlopen(r, timeout=6))
        px = float(d[SOL_MINT]["usdPrice"])
    except Exception:
        px = _sol[1] or 200.0    # last good, else a plausible stand-in
    with _lock:
        _sol[0], _sol[1] = time.time(), px
    return px


def cfg(state):
    """Fee settings out of the account file, with defaults filled in."""
    c = dict(DEFAULTS)
    c.update(state.get("fees") or {})
    return c


def pump_fee(mcap):
    """Total pump.fun swap fee at this market cap. Highest matching tier wins."""
    if not mcap or mcap <= 0:
        return PUMP_TIERS[0][1]
    fee = PUMP_TIERS[0][1]
    for floor, f in PUMP_TIERS:
        if mcap >= floor:
            fee = f
    return fee


def axiom_fee(c):
    """Net Axiom platform fee. Referral takes 10% off what you'd otherwise pay."""
    f = AXIOM.get(c.get("tier", "wood"), AXIOM["wood"])
    return f * 0.9 if c.get("referral") else f


def quote(usd, mcap, c, src="dexscreener", addr="", chain="solana"):
    """What one fill of `usd` dollars actually costs.

    `pct` is charged on the notional; `fixed` is charged per transaction no
    matter the size. Returns dollars for both so the UI can show the split —
    on a small account the fixed half is usually the bigger number.
    """
    if src == "hyperliquid":
        # Perps route through Hyperliquid: Axiom takes 0.01%, HL takes taker.
        pct = 0.0001 + 0.00045
        return {"pct": pct, "axiom": 0.0001, "dex": 0.00045, "slip": 0.0,
                "pct_usd": usd * pct, "fixed": 0.0, "priority": 0.0, "tip": 0.0,
                "network": 0.0, "sol": sol_usd(), "total": usd * pct,
                "venue": "hyperliquid"}

    ax = axiom_fee(c)
    is_pump = str(addr).endswith("pump")
    dex = pump_fee(mcap) if is_pump else AMM_FEE
    slip = max(0.0, float(c.get("slippage_pct") or 0.0)) / 100.0
    pct = ax + dex + slip

    sol = sol_usd()
    prio = float(c.get("priority_sol") or 0.0) * sol
    tip = float(c.get("tip_sol") or 0.0) * sol
    net = SOL_BASE_FEE * sol
    fixed = prio + tip + net

    return {"pct": pct, "axiom": ax, "dex": dex, "slip": slip,
            "pct_usd": usd * pct, "fixed": fixed, "priority": prio, "tip": tip,
            "network": net, "sol": sol, "total": usd * pct + fixed,
            "venue": "pump.fun" if is_pump else "amm"}


def on_buy(spend, mcap, c, **kw):
    """Split what you spend into tokens bought and money burned.

    Order matches a real Axiom buy: the flat SOL costs leave your wallet, then
    the platform and swap fees come out of the SOL going into the pool, and
    whatever survives is what you own.
    """
    q = quote(spend, mcap, c, **kw)
    after_fixed = max(0.0, spend - q["fixed"])
    notional = after_fixed * (1 - q["pct"])
    paid = spend - notional
    return notional, paid, q


def on_sell(gross, mcap, c, **kw):
    """Fees off the way out too, and the flat SOL cost lands again."""
    q = quote(gross, mcap, c, **kw)
    proceeds = max(0.0, gross * (1 - q["pct"]) - q["fixed"])
    return proceeds, gross - proceeds, q


def summary(c):
    """A plain-language line for the UI."""
    ax = axiom_fee(c)
    sol = sol_usd()
    flat = (float(c.get("priority_sol") or 0) + float(c.get("tip_sol") or 0)) * sol
    return {"axiom": ax, "sol": sol, "flat": flat,
            "tier": c.get("tier", "wood"), "referral": bool(c.get("referral")),
            "priority_sol": c.get("priority_sol"), "tip_sol": c.get("tip_sol"),
            "slippage_pct": c.get("slippage_pct"),
            "tiers": [t for t, _ in AXIOM_TIERS]}


if __name__ == "__main__":
    c = dict(DEFAULTS)
    sol = sol_usd()
    print("SOL ${:,.2f}   flat cost per fill ${:.3f}\n".format(
        sol, (c["priority_sol"] + c["tip_sol"]) * sol))
    print("{:>10} {:>9} {:>9} {:>9} {:>10} {:>10} {:>9}".format(
        "buy", "mcap", "axiom", "pump.fun", "% cost", "flat", "round trip"))
    print("-" * 72)
    for spend in (5.0, 20.0, 100.0, 1000.0):
        for mc in (30e3, 500e3, 5e6, 50e6):
            notional, paid, q = on_buy(spend, mc, c, addr="xpump")
            back, paid2, _ = on_sell(notional, mc, c, addr="xpump")
            print("{:>10} {:>9} {:>8.2f}% {:>8.2f}% {:>10} {:>10} {:>8.1f}%".format(
                "${:,.0f}".format(spend), "${:,.0f}".format(mc),
                q["axiom"] * 100, q["dex"] * 100,
                "${:.3f}".format(q["pct_usd"]), "${:.3f}".format(q["fixed"]),
                (1 - back / spend) * 100))
        print()
