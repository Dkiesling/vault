#!/usr/bin/env python3
"""Paper Desk — TradingView-style chart + order entry over the paper account.

    python3 server.py     ->  http://localhost:8787

Serves ui.html / app.js and a small JSON API. Prices and candles come from
Hyperliquid (its listed coins) or GeckoTerminal + DexScreener (any DEX token,
including pump.fun). Nothing is signed or sent; this reads public feeds and
writes data/account.json, which the background watcher also manages.
"""
from __future__ import annotations
import json, os, threading, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac, secrets
import paper, candles, fees

# Hosting: the platform picks the port and hands it over in $PORT, and the
# process has to bind every interface rather than loopback to be reachable.
PORT = int(os.environ.get("PORT", "8787"))
HOST = os.environ.get("HOST", "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")

# A public URL means anyone who guesses it can POST to /api/buy or /api/reset.
# Set VAULT_KEY and the whole app sits behind a passphrase; leave it unset and
# it stays open, which is only sane on localhost.
KEY = os.environ.get("VAULT_KEY", "")

# The watcher runs inside this process when hosted, so one service both serves
# the page and fires take-profits — there is no second machine to run it on.
WATCH = os.environ.get("WATCH", "1" if os.environ.get("PORT") else "0") == "1"

HERE = os.path.dirname(os.path.abspath(__file__))
_mkt_cache = {}          # sym -> (t, info)

# A background ticker keeps live prices warm so a browser refresh is a dict
# lookup rather than a round trip to DexScreener per position. Without it every
# poll pays the network cost again and the UI can only refresh every few seconds.
PX = {}                  # addr -> (t, price)
PX_LOCK = threading.Lock()
_rev = [0]               # bumps whenever anything the UI renders changes

# DexScreener allows roughly 300 token requests a minute. Spend that budget on
# whatever is actually open: one position gets refreshed about every second,
# and with more open the interval stretches so we never trip a 429 -- a rate
# limit would make the UI slower, not faster.
MIN_INTERVAL = 0.55      # jupiter batches, so a full sweep is one request


LOGIN = """<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Vault</title>
<style>
*{box-sizing:border-box;margin:0}
body{min-height:100vh;display:grid;place-items:center;background:#07080c;color:#eef1f7;
  font:400 15px/1.5 ui-sans-serif,-apple-system,'SF Pro Text',Inter,system-ui;padding:24px}
.b{position:fixed;border-radius:50%;filter:blur(90px);opacity:.5;pointer-events:none}
.b1{width:52vw;height:52vw;background:#4c3fb8;top:-14vw;left:-10vw}
.b2{width:46vw;height:46vw;background:#0f6e63;bottom:-16vw;right:-8vw}
.c{position:relative;width:100%;max-width:340px;padding:34px 30px;border-radius:22px;
  background:rgba(255,255,255,.045);border:1px solid rgba(255,255,255,.1);
  backdrop-filter:blur(26px);box-shadow:0 30px 80px rgba(0,0,0,.55);text-align:center}
h1{font-size:12px;letter-spacing:.28em;text-transform:uppercase;color:#8b93a7;font-weight:500}
p{font-size:13px;color:#5a6175;margin:10px 0 22px}
input{width:100%;padding:14px 16px;border-radius:12px;font-size:15px;color:#eef1f7;
  background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.12);outline:none;
  text-align:center;letter-spacing:.08em}
input:focus{border-color:rgba(124,108,255,.6)}
button{width:100%;margin-top:12px;padding:14px;border:0;border-radius:12px;cursor:pointer;
  font-size:14px;font-weight:600;color:#06210f;
  background:linear-gradient(100deg,#34e5a0,#22d3c5)}
.e{margin-top:14px;font-size:12.5px;color:#ff6b7d;min-height:16px}
</style>
<div class="b b1"></div><div class="b b2"></div>
<form class=c onsubmit="go(event)">
  <h1>Vault</h1>
  <p>Paper trading desk</p>
  <input id=k type=password placeholder="passphrase" autocomplete="current-password" autofocus>
  <button>Unlock</button>
  <div class=e id=e></div>
</form>
<script>
async function go(ev){
  ev.preventDefault();
  const r=await fetch('/api/login',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({key:document.getElementById('k').value})});
  if(r.ok) location.reload();
  else document.getElementById('e').textContent='Wrong passphrase.';
}
</script>"""



# The feed is shared with watch.py — see the note at the top of feed.py for why
# these must never be two implementations.
from feed import (JUP, PF, PF_UA, SRC, SRC_LOCK, _budget,
                  pumpfun, jup_prices, live_mcap, live_price)


def px_of(pos):
    if pos.get("src") == "hyperliquid":
        return None      # hyperliquid mids come in one cheap batched call
    with PX_LOCK:
        hit = PX.get(pos["addr"])
    return hit[1] if hit else None


def ticker():
    """Refresh prices for whatever is currently open, forever."""
    while True:
        try:
            s = paper.load()
            addrs = [(p["addr"], p.get("src")) for p in s.get("positions", [])]
            seen = set()
            addrs = [a for a in addrs if not (a in seen or seen.add(a))]
            dex = [a for a, src in addrs if src != "hyperliquid"]
            if not dex:
                time.sleep(0.6)
                continue
            cycle = time.time()

            supply = {p["addr"]: p.get("supply") for p in s.get("positions", [])}
            fresh = {}
            for addr in dex:
                _budget()
                m, _src = live_mcap(addr, supply.get(addr))
                if m:
                    fresh[addr] = m

            for addr, price in fresh.items():
                with PX_LOCK:
                    prev = PX.get(addr)
                    PX[addr] = (time.time(), price)
                if not prev or abs(prev[1] - price) > 1e-18:
                    _rev[0] += 1
            # hold each token to MIN_INTERVAL, but no artificial wait beyond it
            rest = MIN_INTERVAL - (time.time() - cycle)
            if rest > 0:
                time.sleep(rest)
        except Exception:
            time.sleep(1.0)


def market(sym):
    """Resolve a symbol or contract address to a live quote, cached briefly."""
    hit = _mkt_cache.get(sym)
    if hit and time.time() - hit[0] < 8:
        return hit[1]
    info = paper.resolve(sym)
    if info:
        _mkt_cache[sym] = (time.time(), info)
    return info


def account_view():
    s = paper.load()
    mids = {}
    if any(p.get("src") == "hyperliquid" for p in s["positions"]):
        try:
            mids = paper.hl_mids()
        except Exception:
            mids = {}
    eq = s["cash"]
    marks = {}
    for p in s["positions"]:
        if p.get("src") == "hyperliquid":
            q = mids.get(p["addr"])
            if q and p["addr"].startswith("k"):
                q /= 1000.0
        else:
            q = px_of(p)
        q = q or p.get("last") or p["entry"]
        marks[p["id"]] = q
        sgn = 1 if p["side"] == "long" else -1
        eq += p["size"] * (1 + (q / p["entry"] - 1) * sgn * p.get("lev", 1.0))
    ps = []
    for p in s["positions"]:
        px = marks.get(p["id"], p.get("last") or p["entry"])
        sgn = 1 if p["side"] == "long" else -1
        r = (px / p["entry"] - 1) * sgn * p.get("lev", 1.0)
        ps.append({"id": p["id"], "token": p["token"], "addr": p["addr"],
                   "side": p["side"], "lev": p.get("lev", 1.0), "size": p["size"],
                   "entry": p["entry"], "last": px, "ret": r * 100,
                   "pnl": p["size"] * r, "tp": p.get("tp"), "sl": p.get("sl"),
                   "trail": p.get("trail"), "ladder": p.get("ladder"),
                   "spent": p.get("spent", p["size"]), "fees": p.get("fees", 0.0),
                   "breakeven": paper.breakeven(s, p)})
    cl = [{"id": c["id"], "token": c["token"], "side": c["side"], "entry": c["entry"],
           "exit": c["exit"], "pnl": c["pnl"], "reason": c["reason"],
           "fees": c.get("fees", 0.0), "size": c.get("size"),
           "closed_at": c["closed_at"]} for c in s["closed"]]
    with PX_LOCK:
        newest = max([t for t, _ in PX.values()], default=0)
    banked = s.get("banked", 0.0)
    wins = sum(1 for c in s["closed"] if c["pnl"] > 0)
    return {"account": {"cash": s["cash"], "start": s["start"], "equity": eq,
                        "banked": banked, "net": eq + banked - s["start"],
                        "trades": len(s["closed"]), "wins": wins,
                        "fees_paid": s.get("fees_paid", 0.0),
                        "tick": newest},
            "fees": fees.summary(fees.cfg(s)),
            "positions": ps, "closed": cl}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def handle_one_request(self):
        # browsers drop SSE sockets constantly; that is not an error worth a stack trace
        try:
            BaseHTTPRequestHandler.handle_one_request(self)
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    def _send(self, body, ctype="application/json", code=200):
        if isinstance(body, str): body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, name, ctype):
        p = os.path.join(HERE, name)
        if not os.path.exists(p):
            return self._send(b"not found", "text/plain", 404)
        self._send(open(p, "rb").read(), ctype)

    # ---------------- access ----------------
    def _authed(self):
        """No key configured means no gate — the local default is unchanged."""
        if not KEY:
            return True
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "vault" and hmac.compare_digest(v, KEY):
                return True
        return False

    def _gate(self):
        """True if the request was handled here because it is not allowed through."""
        if self._authed():
            return False
        if self.path.startswith("/api/"):
            self._send(json.dumps({"ok": False, "message": "Locked."}), code=401)
        else:
            self._send(LOGIN, "text/html; charset=utf-8", 401)
        return True

    # ---------------- GET ----------------
    def do_GET(self):
        if self.path == "/healthz":
            # the platform's health check has no cookie, so it must skip the gate
            return self._send(b"ok", "text/plain")
        if self._gate():
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)

        if u.path in ("/", "/index.html"):
            return self._file("ui.html", "text/html; charset=utf-8")
        if u.path == "/app.js":
            return self._file("app.js", "application/javascript; charset=utf-8")

        if u.path == "/api/state":
            return self._send(json.dumps(account_view()))

        if u.path == "/api/export":
            # Free hosting tiers wipe the filesystem on restart. This is the
            # escape hatch: the whole book as one file you keep.
            self.send_response(200)
            body = json.dumps(paper.load(), indent=1).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Disposition",
                             'attachment; filename="vault-backup.json"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)

        if u.path == "/api/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last = None
            beat = time.time()
            try:
                while True:
                    payload = json.dumps(account_view())
                    if payload != last:
                        self.wfile.write(b"data: " + payload.encode() + b"\n\n")
                        self.wfile.flush()
                        last = payload
                        beat = time.time()
                    elif time.time() - beat > 6:
                        # a quiet token produces no changes; without a heartbeat
                        # the socket looks dead to proxies and to the client
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        beat = time.time()
                    time.sleep(0.2)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        if u.path == "/api/quote":
            sym = (q.get("sym", [""])[0] or "").strip()
            info = market(sym)
            if not info:
                return self._send(json.dumps({"ok": False,
                    "message": "Could not find that token."}))
            if info["src"] != "hyperliquid":
                sup = (info.get("mcap") / info["price"]) if (info.get("mcap") and info.get("price")) else None
                m, msrc = live_mcap(info["addr"], sup)
                if m:
                    info = dict(info); info["mcap"] = m; info["msrc"] = msrc
                    if sup:
                        info["price"] = m / sup
            mc, px = info.get("mcap"), info.get("price")
            liq = info.get("liq")
            bond = str(info["addr"]).endswith("pump") and (info.get("vol24") or 0) > 1000
            warn = None
            if liq is not None and liq < 1000 and not bond:
                warn = "Liquidity is $%.0f — there is nothing to sell into." % liq
            elif liq is not None and liq < 25000 and not bond:
                warn = "Thin pool ($%s) — your exit will move this price." % (
                    "{:,.0f}".format(liq))
            try:
                spend = float(q.get("size", ["0"])[0] or 0)
            except ValueError:
                spend = 0.0
            fq = None
            if spend > 0:
                st = paper.load()
                notional, paid, fee = paper.entry_fill(st, spend, info, mc)
                back, paid2, _ = paper.fees_mod.on_sell(
                    notional, mc, paper.fees_mod.cfg(st), src=info["src"],
                    addr=info["addr"], chain=info.get("chain"))
                fq = {"in": notional, "entry_fee": paid, "exit_fee": paid2,
                      "round_trip": paid + paid2,
                      "round_trip_pct": (1 - back / spend) * 100 if spend else 0,
                      "pct": fee["pct"] * 100, "axiom": fee["axiom"] * 100,
                      "dex": fee["dex"] * 100, "fixed": fee["fixed"],
                      "venue": fee["venue"]}
            return self._send(json.dumps({"ok": True, "fee": fq, "token": {
                "symbol": info["symbol"], "addr": info["addr"],
                "chain": info.get("chain"), "price": px, "mcap": mc,
                "liq": liq, "vol24": info.get("vol24"),
                "supply": (mc / px) if (mc and px) else None,
                "bonding": bond, "warn": warn}}))

        if u.path == "/api/chart":
            sym = (q.get("sym", [""])[0] or "").strip()
            tf = int(q.get("tf", ["60"])[0])
            info = market(sym)
            if not info:
                return self._send(json.dumps(
                    {"error": "could not resolve  " + sym[:44]}))
            pos = {"src": info["src"], "addr": info["addr"], "chain": info.get("chain")}
            try:
                bars = candles.candles(pos, tf, 400)
            except Exception:
                bars = []
            stats = None
            if info["src"] != "hyperliquid":
                try:
                    stats = candles.trade_stats(info["addr"], info.get("chain"))
                except Exception:
                    stats = None
            mc, px = info.get("mcap"), info.get("price")
            supply = (mc / px) if (mc and px) else None
            ath = max((b["h"] for b in bars), default=None)
            return self._send(json.dumps({
                "market": {"symbol": info["symbol"], "addr": info["addr"],
                           "chain": info.get("chain"), "price": info["price"],
                           "src": info["src"], "mcap": info.get("mcap"),
                           "liq": info.get("liq"), "vol24": info.get("vol24"),
                           "supply": supply, "ath": ath},
                "stats": stats, "bars": bars}))
        self._send(b"not found", "text/plain", 404)

    # ---------------- POST ----------------
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        if self.path == "/api/login":
            try:
                given = str(json.loads(self.rfile.read(n) or b"{}").get("key") or "")
            except ValueError:
                given = ""
            if KEY and hmac.compare_digest(given, KEY):
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                # Session cookie: HttpOnly so page script cannot read it back,
                # SameSite=Lax so a foreign page cannot POST trades as you.
                self.send_header("Set-Cookie",
                    "vault=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000%s"
                    % (KEY, "; Secure" if os.environ.get("PORT") else ""))
                self.end_headers()
                return self.wfile.write(body)
            time.sleep(0.5)                       # slow down guessing
            return self._send(json.dumps({"ok": False, "message": "Wrong passphrase."}),
                              code=401)
        if self._gate():
            return
        try:
            f = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(json.dumps({"ok": False, "message": "bad request"}))

        if self.path == "/api/withdraw":
            s = paper.load()
            try:
                amt = float(f.get("amount") or 0)
            except ValueError:
                amt = 0
            if amt <= 0:
                return self._send(json.dumps({"ok": False, "message": "Enter an amount."}))
            if amt > s["cash"] + 1e-9:
                return self._send(json.dumps({"ok": False,
                    "message": "You only have $%.2f available." % s["cash"]}))
            s["cash"] -= amt
            s["banked"] = s.get("banked", 0.0) + amt
            paper.save(s)
            return self._send(json.dumps({"ok": True,
                "message": "Moved $%.2f to your bank." % amt}))

        if self.path == "/api/deposit":
            s = paper.load()
            try:
                amt = float(f.get("amount") or 0)
            except ValueError:
                amt = 0
            bank = s.get("banked", 0.0)
            if amt <= 0 or amt > bank + 1e-9:
                return self._send(json.dumps({"ok": False,
                    "message": "Bank holds $%.2f." % bank}))
            s["banked"] = bank - amt
            s["cash"] += amt
            paper.save(s)
            return self._send(json.dumps({"ok": True,
                "message": "Returned $%.2f to trading." % amt}))

        if self.path == "/api/reset":
            amt = 20.0
            try:
                amt = float(f.get("amount") or 20)
            except ValueError:
                pass
            keep = (paper.load().get("fees") or {})   # fee settings survive a reset
            paper.save({"cash": amt, "start": amt, "banked": 0.0, "fees_paid": 0.0,
                        "next_id": 1, "positions": [], "closed": [], "fees": keep})
            return self._send(json.dumps({"ok": True,
                "message": "Account reset to $%.2f." % amt}))

        if self.path == "/api/import":
            book = f.get("book")
            if not isinstance(book, dict) or "cash" not in book:
                return self._send(json.dumps({"ok": False,
                    "message": "That is not a Vault backup."}))
            paper.save(book)
            return self._send(json.dumps({"ok": True,
                "message": "Restored — $%.2f cash, %d open." % (
                    book.get("cash", 0), len(book.get("positions") or []))}))

        if self.path == "/api/fees":
            s = paper.load()
            c = fees.cfg(s)
            for k, cast in (("tier", str), ("referral", bool),
                            ("priority_sol", float), ("tip_sol", float),
                            ("slippage_pct", float)):
                if k in f:
                    try:
                        c[k] = cast(f[k])
                    except (TypeError, ValueError):
                        pass
            if c["tier"] not in fees.AXIOM:
                c["tier"] = "wood"
            s["fees"] = c
            paper.save(s)
            return self._send(json.dumps({"ok": True, "fees": fees.summary(c),
                "message": "Fees set to Axiom %s%s." % (
                    c["tier"], " + referral" if c["referral"] else "")}))

        if self.path == "/api/sell":
            s = paper.load()
            try:
                frac = float(f.get("fraction") or 1.0)
            except ValueError:
                frac = 1.0
            frac = max(0.01, min(1.0, frac))
            for p in list(s["positions"]):
                if str(p["id"]) != str(f.get("id")):
                    continue
                q = px_of(p) or p.get("last") or p["entry"]
                rec = paper.exit_fill(s, p, q, frac,
                                      "closed" if frac >= 0.999
                                      else "sold %d%%" % round(frac * 100))
                paper.save(s)
                return self._send(json.dumps({"ok": True,
                    "message": "%s %s  ·  %+.2f  ·  fees $%.2f  ·  cash $%.2f" % (
                        rec["reason"].capitalize(), p["token"],
                        rec["pnl"], rec["fees"], s["cash"])}))
            return self._send(json.dumps({"ok": False, "message": "position not found"}))

        # ---- buy ----
        ca = (f.get("ca") or "").strip()
        try:
            size = float(f.get("size") or 0)
        except ValueError:
            size = 0
        if size <= 0:
            return self._send(json.dumps({"ok": False, "message": "Enter an amount."}))
        s = paper.load()
        if size > s["cash"] + 1e-9:
            return self._send(json.dumps({"ok": False,
                "message": "Not enough cash — you have $%.2f." % s["cash"]}))
        info = market(ca)
        if not info:
            return self._send(json.dumps({"ok": False,
                "message": "Could not price that address."}))
        supply = None
        if info["src"] != "hyperliquid":
            supply = (info.get("mcap") / info["price"]) if (info.get("mcap") and info.get("price")) else None
            m, _ = live_mcap(info["addr"], supply)
            if m:
                info = dict(info); info["mcap"] = m
                if supply:
                    info["price"] = m / supply

        side = f.get("side") or "long"
        try:
            lev = float(f.get("lev") or 1) or 1.0
        except ValueError:
            lev = 1.0
        e = info.get("mcap") or info["price"]
        # Axiom + pump.fun + the flat SOL cost come off the top; only what is
        # left actually buys coin, so the position starts underwater by the
        # round-trip fee and the UI should never pretend otherwise.
        notional, fee_paid, fq = paper.entry_fill(s, size, info, e)
        if notional <= 0.01:
            return self._send(json.dumps({"ok": False,
                "message": "Fees ($%.2f) eat that whole order — size it bigger."
                           % fee_paid}))
        tp = paper.level(f.get("tp") or None, e, True, side)
        sl = paper.level(f.get("sl") or None, e, False, side)
        ladder = None
        if tp and f.get("scale"):
            # four exits evenly spaced between entry and the target, 25% each,
            # so a runner banks progress instead of being all-or-nothing
            # Each rung sells a quarter of the ORIGINAL position, but a sell is
            # priced against whatever is still open — so the fractions have to
            # escalate (1/4, 1/3, 1/2, all) or the fourth rung leaves 32% behind.
            ladder = [{"at": e + (tp - e) * (k / 4.0), "frac": f,
                       "share": 0.25, "done": False}
                      for k, f in zip((1, 2, 3, 4), (0.25, 1 / 3.0, 0.5, 1.0))]
        tr = f.get("trail")
        trail = float(str(tr).rstrip("%")) / 100.0 if tr else None

        p = {"id": s["next_id"], "token": info["symbol"], "addr": info["addr"],
             "chain": info.get("chain"), "src": info["src"], "side": side, "lev": lev,
             "size": notional, "spent": size, "fees": fee_paid,
             "entry": info.get("mcap") or e, "tp": tp, "sl": sl,
             "trail": trail, "peak": info.get("mcap") or e,
             "last": info.get("mcap") or e, "mcap": info.get("mcap"),
             "supply": supply, "liq": info.get("liq"), "unit": "mcap",
             "ladder": ladder,
             "price_at_entry": e, "opened": time.time()}
        s["positions"].append(p); s["next_id"] += 1; s["cash"] -= size
        s["fees_paid"] = s.get("fees_paid", 0.0) + fee_paid
        paper.save(s)

        msg = "%s %s  $%.2f @ %.8g\nfees $%.2f — $%.2f in the coin" % (
            side.upper(), info["symbol"], size, e, fee_paid, notional)
        if lev > 1:
            msg += "   %gx, liq %.8g" % (lev, e * (1 - 1 / lev) if side == "long"
                                         else e * (1 + 1 / lev))
        liq = info.get("liq")
        if liq is not None:
            # pump.fun tokens still on the bonding curve report $0 with no AMM pool;
            # that is not the same as a drained pool, so do not cry wolf.
            bond = str(info["addr"]).endswith("pump") and (info.get("vol24") or 0) > 1000
            if liq < 1000 and not bond:
                msg += "\n⚠ $%.0f liquidity — nothing to sell into." % liq
            elif liq < 25000 and not bond:
                msg += "\n⚠ thin pool ($%s) — your exit will move this price." % (
                    "{:,.0f}".format(liq))
        return self._send(json.dumps({"ok": True, "message": msg}))


def watcher():
    """Fire take-profits, stops and scale-out rungs from inside the web process."""
    import watch
    while True:
        try:
            s, ev = watch.cycle()
            for e in ev:
                print("EXIT  " + e, flush=True)
            if ev:
                _rev[0] += 1
        except Exception as x:
            print("watch error: %s" % str(x)[:160], flush=True)
        time.sleep(30)


if __name__ == "__main__":
    threading.Thread(target=ticker, daemon=True).start()
    if WATCH:
        threading.Thread(target=watcher, daemon=True).start()
    print("Vault on %s:%d  (gate %s, watcher %s)" % (
        HOST, PORT, "on" if KEY else "OFF", "on" if WATCH else "off"), flush=True)
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
