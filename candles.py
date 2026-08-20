#!/usr/bin/env python3
"""OHLCV for anything the account can hold.

Hyperliquid coins come from Hyperliquid. Everything else routes through
GeckoTerminal, which serves real candles for DEX pools including pump.fun --
DexScreener has prices but no OHLC array, so it cannot draw a chart.

Returns oldest-first lists of {t,o,h,l,c,v} with t in unix seconds.
"""
from __future__ import annotations
import calendar, json, time, urllib.error, urllib.request

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
      "Accept": "application/json"}
GT = "https://api.geckoterminal.com/api/v2"
_pool_cache: dict = {}
_candle_cache: dict = {}          # (addr,chain,minutes) -> (fetched_at, bars)
_last_call = [0.0]

# GeckoTerminal's free tier is ~30 requests/minute. A chart that refreshes every
# 30s across several positions blows through that instantly, and the API answers
# 429 rather than degrading -- so calls are spaced and results cached.
MIN_GAP = 2.5
CACHE_TTL = 25.0


def _get(u):
    gap = MIN_GAP - (time.time() - _last_call[0])
    if gap > 0:
        time.sleep(gap)
    _last_call[0] = time.time()
    try:
        return json.load(urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=20))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            time.sleep(3.0)
            _last_call[0] = time.time()
        raise


def _chain(c):
    return {"solana": "solana", "base": "base", "ethereum": "eth", "eth": "eth",
            "bsc": "bsc", "arbitrum": "arbitrum", "polygon": "polygon_pos",
            "robinhood": "robinhood"}.get((c or "").lower(), (c or "").lower())


def pool_for(addr, chain):
    k = (addr, chain)
    if k in _pool_cache: return _pool_cache[k]
    try:
        d = _get("%s/networks/%s/tokens/%s/pools?page=1" % (GT, _chain(chain), addr))
        pools = d.get("data") or []
        if not pools: return None
        # deepest pool wins -- that is the one whose prints represent the market
        pools.sort(key=lambda p: -float(p["attributes"].get("reserve_in_usd") or 0))
        pid = pools[0]["attributes"]["address"]
        _pool_cache[k] = pid
        return pid
    except Exception:
        return None


def dex_candles(addr, chain, minutes=1, limit=200):
    key = (addr, chain, minutes)
    hit = _candle_cache.get(key)
    if hit and (time.time() - hit[0]) < CACHE_TTL:
        return hit[1]
    pool = pool_for(addr, chain)
    if not pool: return []
    tf, agg = ("minute", minutes) if minutes < 60 else ("hour", minutes // 60)
    try:
        d = _get("%s/networks/%s/pools/%s/ohlcv/%s?aggregate=%s&limit=%d"
                 % (GT, _chain(chain), pool, tf, agg, limit))
        lst = d["data"]["attributes"]["ohlcv_list"]     # newest first
    except Exception:
        return (_candle_cache.get(key) or (0, []))[1]      # serve stale over nothing
    out = []
    for r in reversed(lst):
        try:
            out.append({"t": int(r[0]), "o": float(r[1]), "h": float(r[2]),
                        "l": float(r[3]), "c": float(r[4]), "v": float(r[5])})
        except (TypeError, ValueError):
            continue
    _candle_cache[key] = (time.time(), out)
    return out


def hl_candles(sym, minutes=1, limit=200):
    iv = {1: "1m", 5: "5m", 15: "15m", 60: "1h", 240: "4h"}.get(minutes, "5m")
    now = int(time.time() * 1000)
    body = {"type": "candleSnapshot", "req": {"coin": sym, "interval": iv,
            "startTime": now - limit * minutes * 60000, "endTime": now}}
    try:
        r = urllib.request.Request("https://api.hyperliquid.xyz/info", method="POST",
            headers={"Content-Type": "application/json", "User-Agent": UA["User-Agent"]},
            data=json.dumps(body).encode())
        raw = json.load(urllib.request.urlopen(r, timeout=20)) or []
    except Exception:
        return []
    div = 1000.0 if sym.startswith("k") else 1.0
    return [{"t": int(c["t"] / 1000), "o": float(c["o"]) / div, "h": float(c["h"]) / div,
             "l": float(c["l"]) / div, "c": float(c["c"]) / div, "v": float(c["v"])}
            for c in raw]


def candles(pos, tf_seconds=60, limit=400):
    """OHLCV at any timeframe. Sub-minute buckets are aggregated from raw fills,
    because the OHLCV endpoint floors at 1 minute and a token minutes old would
    otherwise have three bars."""
    if pos.get("src") == "hyperliquid":
        return hl_candles(pos["addr"], max(1, tf_seconds // 60), limit)
    if tf_seconds < 60:
        return trade_candles(pos["addr"], pos.get("chain"), tf_seconds)
    return dex_candles(pos["addr"], pos.get("chain"), tf_seconds // 60, limit)


if __name__ == "__main__":
    import sys
    a = sys.argv[1] if len(sys.argv) > 1 else "2s9fEBesoN79Hu6crBfBu6p8xV6L29ogAgXpRQq2pump"
    ch = sys.argv[2] if len(sys.argv) > 2 else "solana"
    for m in (1, 5):
        c = dex_candles(a, ch, m, 20)
        print("%2dm: %3d bars" % (m, len(c)), end="  ")
        if c:
            print("latest %s  o%.3g h%.3g l%.3g c%.3g" % (
                time.strftime("%H:%M", time.gmtime(c[-1]["t"])),
                c[-1]["o"], c[-1]["h"], c[-1]["l"], c[-1]["c"]))
        else: print()


# ---------------------------------------------------------------- trades ----
# GeckoTerminal's OHLCV floor is 1 minute. A token six minutes old therefore has
# six candles, which is unreadable -- Axiom draws 1s bars for exactly this
# reason. The trades feed gives individual fills, so sub-minute candles can be
# aggregated from them.
_trade_cache: dict = {}
TRADE_TTL = 12.0


def pool_trades(addr, chain):
    key = (addr, chain)
    hit = _trade_cache.get(key)
    if hit and (time.time() - hit[0]) < TRADE_TTL:
        return hit[1]
    pool = pool_for(addr, chain)
    if not pool:
        return []
    try:
        d = _get("%s/networks/%s/pools/%s/trades" % (GT, _chain(chain), pool))
    except Exception:
        return (_trade_cache.get(key) or (0, []))[1]
    out = []
    want = (addr or "").lower()
    for t in (d.get("data") or []):
        a = t.get("attributes") or {}
        # each fill has two sides; take the price of OUR token, not the quote
        # asset, or every candle prints the SOL price instead.
        to_a = (a.get("to_token_address") or "").lower()
        fr_a = (a.get("from_token_address") or "").lower()
        if want and to_a == want:
            px = a.get("price_to_in_usd")
        elif want and fr_a == want:
            px = a.get("price_from_in_usd")
        else:
            px = None
        ts = a.get("block_timestamp")
        if not px or not ts:
            continue
        try:
            epoch = calendar.timegm(time.strptime(ts.replace("Z", ""), "%Y-%m-%dT%H:%M:%S"))
            out.append({"t": epoch, "p": float(px),
                        "v": float(a.get("volume_in_usd") or 0),
                        "buy": (to_a == want) if want else (a.get("kind") == "buy")})
        except (ValueError, TypeError):
            continue
    out.sort(key=lambda x: x["t"])
    _trade_cache[key] = (time.time(), out)
    return out


def trade_candles(addr, chain, seconds=1):
    """Aggregate raw fills into OHLCV buckets of `seconds`."""
    tr = pool_trades(addr, chain)
    if not tr:
        return []
    buckets = {}
    for x in tr:
        b = (x["t"] // seconds) * seconds
        c = buckets.get(b)
        if c is None:
            buckets[b] = {"t": b, "o": x["p"], "h": x["p"], "l": x["p"],
                          "c": x["p"], "v": x["v"], "n": 1}
        else:
            c["h"] = max(c["h"], x["p"]); c["l"] = min(c["l"], x["p"])
            c["c"] = x["p"]; c["v"] += x["v"]; c["n"] += 1
    ks = sorted(buckets)
    out = [buckets[k] for k in ks]
    # carry the close across empty buckets so gaps do not look like holes
    filled, prev = [], None
    for i, k in enumerate(ks):
        if prev is not None:
            gap = (k - prev) // seconds
            if 1 < gap <= 400:
                pc = filled[-1]["c"]
                for j in range(1, int(gap)):
                    filled.append({"t": prev + j * seconds, "o": pc, "h": pc,
                                   "l": pc, "c": pc, "v": 0.0, "n": 0})
        filled.append(buckets[k]); prev = k
    return filled


def trade_stats(addr, chain, window=300):
    """Buys/sells counts and volume over the last `window` seconds."""
    tr = pool_trades(addr, chain)
    if not tr:
        return None
    cut = time.time() - window
    b = s = 0
    bv = sv = 0.0
    for x in tr:
        if x["t"] < cut:
            continue
        if x["buy"]: b += 1; bv += x["v"]
        else: s += 1; sv += x["v"]
    return {"buys": b, "sells": s, "buy_vol": bv, "sell_vol": sv,
            "vol": bv + sv, "window": window}
