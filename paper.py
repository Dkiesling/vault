#!/usr/bin/env python3
"""Paper trading account. Paste a contract address, a size, a TP and an SL.

    python3 paper.py find mochi                          # which token is it?
    python3 paper.py buy <CA> 5 --tp 100% --sl 30%       # open
    python3 paper.py sell 3                              # close manually
    python3 paper.py status                              # book + balance
    python3 paper.py reset 20                            # new account

Real account mechanics: buying moves cash out, closing moves proceeds back in,
and you cannot spend money you do not have. Equity = cash + open positions.

Prices: Hyperliquid where the coin is listed there, DexScreener otherwise.
Symbol lookup is not automatic for DEX tokens -- searching "FARTCOIN" returns an
impostor priced at $0.0000166 against a real $0.1416, carrying $415k of daily
volume so no liquidity filter rejects it. Use `find`, then pass the address.
"""
from __future__ import annotations
import json, os, sys, time, urllib.request

import fees as fees_mod

# On a host the working directory is not writable across restarts; DATA_DIR
# points at a mounted disk there and at ./data on this machine.
DATA_DIR = os.environ.get("DATA_DIR", "data")
STATE = os.path.join(DATA_DIR, "account.json")
HL    = "https://api.hyperliquid.xyz/info"
DEX   = "https://api.dexscreener.com/latest/dex"
START = 20.0


def _get(u):
    r = urllib.request.Request(u, headers={"User-Agent": "curl/8.4.0"})
    return json.load(urllib.request.urlopen(r, timeout=20))

def _post(b):
    r = urllib.request.Request(HL, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "curl/8.4.0"},
        data=json.dumps(b).encode())
    return json.load(urllib.request.urlopen(r, timeout=20))

def load():
    if os.path.exists(STATE):
        try: return json.load(open(STATE))
        except ValueError: pass
    return {"cash": START, "start": START, "next_id": 1,
            "positions": [], "closed": []}

def save(s):
    os.makedirs(DATA_DIR, exist_ok=True)
    t = STATE + ".tmp"; json.dump(s, open(t, "w"), indent=1); os.replace(t, STATE)

def hl_mids():
    try: return {k: float(v) for k, v in _post({"type": "allMids"}).items()}
    except Exception: return {}

def dex_by_address(a):
    try:
        d = _get("%s/tokens/%s" % (DEX, a))
        pairs = d.get("pairs") or []
        if not pairs: return None
        pairs.sort(key=lambda p: -(p.get("volume", {}).get("h24") or 0))
        p = pairs[0]
        return {"price": float(p["priceUsd"]), "symbol": p["baseToken"]["symbol"],
                "chain": p.get("chainId"), "addr": a, "src": "dexscreener",
                "vol24": p.get("volume", {}).get("h24") or 0,
                "liq": p.get("liquidity", {}).get("usd") or 0,
                "mcap": p.get("marketCap") or p.get("fdv") or 0,
                "created": p.get("pairCreatedAt")}
    except Exception:
        return None

def resolve(tok):
    mids = hl_mids()
    for k in (tok, tok.upper(), "k" + tok.upper()):
        if k in mids:
            px = mids[k] / (1000.0 if k.startswith("k") else 1.0)
            return {"price": px, "symbol": k, "chain": "hyperliquid", "addr": k,
                    "src": "hyperliquid", "vol24": None, "liq": None,
                    "mcap": None, "created": None}
    return dex_by_address(tok)

def level(v, e, is_tp, side):
    if v is None: return None
    v = str(v).strip().replace("$", "").replace(",", "")
    if v[-1:].upper() in ("K", "M", "B") and v[:-1].replace(".", "").isdigit():
        return float(v[:-1]) * {"K": 1e3, "M": 1e6, "B": 1e9}[v[-1].upper()]
    if v.endswith("%"):
        p = float(v[:-1]) / 100.0
        up = (side == "long") == is_tp
        return e * (1 + p) if up else e * (1 - p)
    return float(v)

def equity(s, quiet=True):
    mids = hl_mids(); tot = s["cash"]; marks = {}
    for p in s["positions"]:
        if p["src"] == "hyperliquid":
            px = mids.get(p["addr"])
            if px and p["addr"].startswith("k"): px /= 1000.0
        else:
            d = dex_by_address(p["addr"]); px = d["price"] if d else None
        px = px or p.get("last") or p["entry"]
        marks[p["id"]] = px
        sgn = 1 if p["side"] == "long" else -1
        tot += p["size"] * (1 + (px / p["entry"] - 1) * sgn * p.get("lev", 1.0))
    return tot, marks


def fee_mcap(p, px):
    """The market cap to price the pump.fun fee tier off."""
    if p.get("unit") == "mcap":
        return px
    return p.get("mcap") or 0


def breakeven(s, p):
    """Market cap this position must reach just to get your money back.

    You are down the entry fee the instant you buy, and the exit fee is still
    ahead of you, so break-even is never the entry price. On a $5 pump.fun
    position it sits roughly 10% above it — worth seeing before you set a 5% TP.
    """
    import fees as _fees
    spent = p.get("spent") or p["size"]
    n = p["size"]
    if n <= 0:
        return None
    q = _fees.quote(n, fee_mcap(p, p["entry"]), _fees.cfg(s),
                    src=p.get("src", "dexscreener"), addr=p.get("addr", ""),
                    chain=p.get("chain"))
    need = (spent + q["fixed"]) / (n * (1 - q["pct"]))
    r = (need - 1) / p.get("lev", 1.0)
    return p["entry"] * (1 + r) if p["side"] == "long" else p["entry"] * (1 - r)


def entry_fill(s, spend, info, mcap):
    """Turn dollars spent into a position notional, charging real Axiom costs.

    Returns (notional, fees_paid, quote). The caller still debits the FULL
    `spend` from cash — the difference is money that went to the platform, the
    pool and the validator, not into the coin.
    """
    import fees as _fees
    return _fees.on_buy(spend, mcap, _fees.cfg(s), src=info.get("src", "dexscreener"),
                        addr=info.get("addr", ""), chain=info.get("chain"))


def exit_fill(s, p, px, frac=1.0, reason="closed", liquidated=False):
    """Book one outgoing fill: credit cash, log history, charge fees.

    Fees land the way Axiom charges them — a percentage of the notional plus a
    flat SOL cost per transaction — so four 25% exits pay that flat cost four
    times over. On a partial the entry is left alone, which keeps the remaining
    position's P&L percentage honest.
    """
    import fees as _fees
    frac = max(0.0, min(1.0, frac))
    part = p["size"] * frac
    sgn = 1 if p["side"] == "long" else -1
    r = (px / p["entry"] - 1) * sgn * p.get("lev", 1.0)

    if liquidated:
        proceeds, paid, q = 0.0, part, None
    else:
        gross = max(0.0, part * (1 + r))
        proceeds, paid, q = _fees.on_sell(
            gross, fee_mcap(p, px), _fees.cfg(s), src=p.get("src", "dexscreener"),
            addr=p.get("addr", ""), chain=p.get("chain"))

    s["cash"] += proceeds
    s["fees_paid"] = s.get("fees_paid", 0.0) + paid
    p["fees"] = p.get("fees", 0.0) + paid

    rec = dict(p)
    rec.update({"exit": px, "size": part, "pnl": proceeds - part,
                "fees": paid, "reason": reason, "closed_at": time.time()})
    s["closed"].append(rec)

    p["size"] -= part
    if p["size"] <= 0.005:
        p["size"] = 0.0
        if p in s["positions"]:
            s["positions"].remove(p)
    return rec


def cmd_find(q):
    d = _get("%s/search?q=%s" % (DEX, q))
    seen = {}
    for p in (d.get("pairs") or []):
        if (p.get("volume", {}).get("h24") or 0) < 300: continue
        a = p["baseToken"]["address"]
        if a not in seen or (p.get("volume", {}).get("h24") or 0) > (seen[a].get("volume", {}).get("h24") or 0):
            seen[a] = p
    out = sorted(seen.values(), key=lambda p: -(p.get("volume", {}).get("h24") or 0))[:8]
    if not out: print("nothing found for %r" % q); return
    print("Candidates for %r — the same ticker is often several different tokens." % q)
    print("%-9s %-10s %14s %12s %12s  %s" % ("chain","symbol","price","vol 24h","liquidity","address"))
    print("-" * 104)
    for p in out:
        print("%-9s %-10s %14s %12s %12s  %s" % (
            p.get("chainId"), p["baseToken"]["symbol"][:10], "$"+str(p.get("priceUsd"))[:12],
            "{:,.0f}".format(p.get("volume",{}).get("h24") or 0),
            "{:,.0f}".format(p.get("liquidity",{}).get("usd") or 0),
            p["baseToken"]["address"]))


def cmd_buy(argv):
    tok = argv[0]; size = float(argv[1])
    tp = sl = trail = None; side = "long"; lev = 1.0
    i = 2
    while i < len(argv):
        a = argv[i]
        if   a == "--tp":    tp = argv[i+1]; i += 2
        elif a == "--sl":    sl = argv[i+1]; i += 2
        elif a == "--trail": trail = float(str(argv[i+1]).rstrip("%"))/100.0; i += 2
        elif a == "--short": side = "short"; i += 1
        elif a == "--lev":   lev = float(argv[i+1]); i += 2
        else: i += 1

    s = load()
    if size > s["cash"] + 1e-9:
        print("Not enough cash. You have $%.2f, tried to spend $%.2f." % (s["cash"], size))
        return
    info = resolve(tok)
    if not info:
        print("Could not price %r.\nTry:  python3 paper.py find %s" % (tok, tok)); return

    e = info["price"]
    tpx, slx = level(tp, e, True, side), level(sl, e, False, side)
    p = {"id": s["next_id"], "token": info["symbol"], "addr": info["addr"],
         "chain": info["chain"], "src": info["src"], "side": side, "lev": lev,
         "size": size, "entry": e, "tp": tpx, "sl": slx, "trail": trail,
         "peak": e, "last": e, "mcap": info.get("mcap"), "liq": info.get("liq"),
         "opened": time.time()}
    s["positions"].append(p); s["next_id"] += 1; s["cash"] -= size; save(s)

    print("OPENED #%d  %s %s  $%.2f @ $%.8g   (%s)" % (
        p["id"], side.upper(), info["symbol"], size, e, info["chain"]))
    if lev != 1.0:
        print("   %gx leverage — liquidation $%.8g" % (
            lev, e*(1-1/lev) if side=="long" else e*(1+1/lev)))
    if tpx:   print("   TP  $%.8g  (%+.1f%%)  ->  $%.2f" % (tpx,(tpx/e-1)*100, size*(1+abs(tpx/e-1)*lev)))
    if slx:   print("   SL  $%.8g  (%+.1f%%)  ->  $%.2f" % (slx,(slx/e-1)*100, size*(1-abs(slx/e-1)*lev)))
    if trail: print("   trailing stop %.0f%% off peak" % (trail*100))
    liq = info.get("liq")
    if liq is not None:
        bond = str(info["addr"]).endswith("pump") and (info.get("vol24") or 0) > 1000
        age = ""
        if info.get("created"):
            m = (time.time()*1000 - info["created"])/60000.0
            age = " | age %s" % ("%.0f min" % m if m < 120 else "%.1f h" % (m/60))
        print("   liquidity $%s | 24h vol $%s%s" % (
            "{:,.0f}".format(liq), "{:,.0f}".format(info.get("vol24") or 0), age))
        if bond and liq < 1000:
            print("   note: $0 liquidity here is a reporting artifact — still on the")
            print("         pump.fun bonding curve, so there is no AMM pool yet.")
        elif liq < 1000:
            print("   !! $%.0f liquidity — nothing to sell into." % liq)
        elif liq < 25000 and not bond:
            print("   !! thin pool ($%s) — your exit will move this price." % "{:,.0f}".format(liq))
    print("   cash left $%.2f" % s["cash"])


def cmd_sell(pid):
    s = load(); tot, marks = equity(s)
    for p in list(s["positions"]):
        if str(p["id"]) != str(pid): continue
        px = marks.get(p["id"], p["entry"])
        sgn = 1 if p["side"] == "long" else -1
        r = (px/p["entry"]-1)*sgn*p.get("lev",1.0)
        proceeds = max(0.0, p["size"]*(1+r))
        pnl = proceeds - p["size"]
        p.update({"exit": px, "pnl": pnl, "reason": "manual", "closed_at": time.time()})
        s["closed"].append(p); s["positions"].remove(p); s["cash"] += proceeds
        save(s)
        print("CLOSED #%s %s @ $%.8g   P&L %+.2f   cash now $%.2f" % (
            pid, p["token"], px, pnl, s["cash"]))
        return
    print("no open position #%s" % pid)


def cmd_status():
    s = load(); tot, marks = equity(s)
    print("=" * 74)
    print("  BALANCE $%.2f   |   EQUITY $%.2f   |   P&L %+.2f (%+.1f%%)" % (
        s["cash"], tot, tot - s["start"], (tot/s["start"]-1)*100))
    print("=" * 74)
    if s["positions"]:
        print("%-4s %-10s %-6s %8s %13s %13s %9s %10s" % (
            "id","token","side","size","entry","now","move","value"))
        print("-" * 74)
        for p in s["positions"]:
            px = marks.get(p["id"], p["entry"])
            sgn = 1 if p["side"]=="long" else -1
            r = (px/p["entry"]-1)*sgn*p.get("lev",1.0)
            print("%-4s %-10s %-6s %8.2f %13.8g %13.8g %+8.2f%% %10.2f" % (
                p["id"], p["token"][:10], p["side"], p["size"], p["entry"], px,
                r*100, p["size"]*(1+r)))
    else:
        print("  no open positions")
    if s["closed"]:
        print("\n  CLOSED")
        for c in s["closed"][-8:]:
            print("   #%-3s %-10s %+8.2f  %s" % (c["id"], c["token"][:10], c["pnl"], c["reason"]))
        w = sum(1 for c in s["closed"] if c["pnl"] > 0)
        print("   %d trades, %d winners (%.0f%%)" % (
            len(s["closed"]), w, 100*w/len(s["closed"])))


def cmd_reset(amt):
    s = {"cash": float(amt), "start": float(amt), "next_id": 1,
         "positions": [], "closed": []}
    save(s); print("account reset — balance $%.2f, no positions" % float(amt))


if __name__ == "__main__":
    if len(sys.argv) < 2: print(__doc__); sys.exit(0)
    c = sys.argv[1]
    if   c == "find":   cmd_find(sys.argv[2])
    elif c == "buy":    cmd_buy(sys.argv[2:])
    elif c in ("sell","close"): cmd_sell(sys.argv[2])
    elif c == "status": cmd_status()
    elif c == "reset":  cmd_reset(sys.argv[2] if len(sys.argv)>2 else 20)
    else: print(__doc__)
