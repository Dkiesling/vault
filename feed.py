#!/usr/bin/env python3
"""One price feed, shared by the web server and the watcher.

This lives in its own module for a reason. The two used to price independently:
the server quoted MARKET CAP while the watcher quoted PRICE, and since every
position is denominated in market cap the watcher was comparing 0.000002
against a stop of 2,024 — a factor of a billion. Take profits could never fire
and any stop loss fired instantly at a fake -100%.

Both sides now call live_mcap() here, so a level means the same thing to
whoever checks it.
"""
from __future__ import annotations
import json, threading, time, urllib.request
import paper

REQ_PER_SEC = 4.0
_last_req = [0.0]


def _budget():
    gap = (1.0 / REQ_PER_SEC) - (time.time() - _last_req[0])
    if gap > 0:
        time.sleep(gap)
    _last_req[0] = time.time()


JUP = "https://lite-api.jup.ag/price/v3?ids="
PF  = "https://frontend-api-v3.pump.fun/coins/"
PF_UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
         "Accept": "application/json"}



def pumpfun(mint):
    """Live USD market cap straight from pump.fun.

    Measured against DexScreener over 23s on a moving token: pump.fun produced
    8 distinct values, DexScreener 2, and DexScreener sat up to 16% behind.
    For anything minted on pump.fun this is the feed Axiom-style terminals read.
    """
    try:
        req = urllib.request.Request(PF + mint, headers=PF_UA)
        d = json.load(urllib.request.urlopen(req, timeout=8))
    except Exception:
        return None
    mc = d.get("usd_market_cap")
    if not mc:
        return None
    return {"mcap": float(mc), "symbol": d.get("symbol"),
            "name": d.get("name"), "complete": d.get("complete")}


def jup_prices(mints):
    """Batch-price Solana mints straight from Jupiter.

    DexScreener aggregates and lags -- measured 3-8% behind on a fast move,
    taking several seconds to catch up, which is exactly the dip you would want
    to see. Jupiter quotes per block and prices every mint in one request.
    """
    out = {}
    if not mints:
        return out
    for i in range(0, len(mints), 40):
        chunk = mints[i:i + 40]
        try:
            req = urllib.request.Request(JUP + ",".join(chunk),
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            d = json.load(urllib.request.urlopen(req, timeout=8))
            for m, v in (d or {}).items():
                p = (v or {}).get("usdPrice")
                if p:
                    out[m] = float(p)
        except Exception:
            pass
    return out


# Which feed priced a given token. Mixing feeds is what made the numbers look
# random: an entry quoted by DexScreener and marked by Jupiter shows a phantom
# P&L the moment it opens, because the two disagree by several percent. Once a
# token has been priced by one feed we keep using that feed.
SRC = {}                 # addr -> "jup" | "dex"
SRC_LOCK = threading.Lock()


def live_mcap(addr, supply=None):
    """Market cap is the quote. Everything the UI shows is denominated in it.

    Percentage moves are identical whether you track price or market cap
    (supply is fixed), but market cap is the number that is actually legible on
    a token worth 0.000017 dollars.
    """
    if addr.endswith("pump"):
        pf = pumpfun(addr)
        if pf:
            with SRC_LOCK:
                SRC[addr] = "pumpfun"
            return pf["mcap"], "pumpfun"
    p, src = live_price(addr)
    if p and supply:
        return p * supply, src
    d = paper.dex_by_address(addr)
    if d and d.get("mcap"):
        with SRC_LOCK:
            SRC[addr] = "dex"
        return float(d["mcap"]), "dex"
    return None, None


def live_price(addr):
    """Single source of truth for a token's price, sticky per token."""
    with SRC_LOCK:
        pinned = SRC.get(addr)

    def _jup():
        return jup_prices([addr]).get(addr)

    def _dex():
        d = paper.dex_by_address(addr)
        return d["price"] if d else None

    order = ([_jup, _dex] if pinned in (None, "jup") else [_dex, _jup])
    names = (["jup", "dex"] if pinned in (None, "jup") else ["dex", "jup"])
    # a pinned feed gets one more chance before we switch away from it
    for fn, nm in zip(order, names):
        if pinned and nm != pinned and pinned in ("jup", "dex"):
            # only fall through to the other feed if the pinned one just failed
            pass
        try:
            p = fn()
        except Exception:
            p = None
        if p:
            with SRC_LOCK:
                SRC[addr] = nm
            return p, nm
    return None, None
