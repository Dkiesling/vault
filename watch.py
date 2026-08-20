#!/usr/bin/env python3
"""Live monitor. Marks every open position and fires exits automatically.

Polls every POLL seconds. When a take-profit, stop, trailing stop or
liquidation level is touched, the position closes and the proceeds go back to
cash. Rewrites live.html each cycle.

Reads public price feeds only — nothing is signed or sent.
"""
from __future__ import annotations
import json, os, time, urllib.request
import paper, feed

# One source of truth for where the book lives — paper.py honours $DATA_DIR,
# and a watcher writing to a different file than the server is a silent split.
STATE=paper.STATE; LOG=os.path.join(paper.DATA_DIR,"watch.log"); HTML="live.html"; POLL=30
HL="https://api.hyperliquid.xyz/info"; DEX="https://api.dexscreener.com/latest/dex"

def log(m):
    l="%s  %s"%(time.strftime("%Y-%m-%d %H:%M:%SZ",time.gmtime()),m)
    print(l,flush=True); os.makedirs(paper.DATA_DIR,exist_ok=True)
    open(LOG,"a").write(l+"\n")

load=paper.load
save=paper.save

def hl_mids():
    try:
        r=urllib.request.Request(HL,method="POST",
          headers={"Content-Type":"application/json","User-Agent":"curl/8.4.0"},
          data=json.dumps({"type":"allMids"}).encode())
        return {k:float(v) for k,v in json.load(urllib.request.urlopen(r,timeout=15)).items()}
    except Exception: return {}

def dex(a):
    try:
        r=urllib.request.Request("%s/tokens/%s"%(DEX,a),headers={"User-Agent":"curl/8.4.0"})
        d=json.load(urllib.request.urlopen(r,timeout=15)); pr=d.get("pairs") or []
        if not pr: return None
        pr.sort(key=lambda p:-(p.get("volume",{}).get("h24") or 0)); p=pr[0]
        return {"price":float(p["priceUsd"]),
                "mcap":p.get("marketCap") or p.get("fdv") or 0,
                "liq":p.get("liquidity",{}).get("usd") or 0,
                "vol":p.get("volume",{}).get("h24") or 0}
    except Exception: return None

def mark(p,mids):
    """Mark in the SAME unit the position is denominated in.

    Positions store entry/tp/sl as market cap. Marking them against price
    compares 0.000002 to a stop of 2,024 — the bug that made take profits
    unreachable and stop losses fire instantly. feed.live_mcap is what the
    server quotes, so both sides now agree on what a level means.
    """
    if p["src"]=="hyperliquid":
        px=mids.get(p["addr"])
        if px and p["addr"].startswith("k"): px/=1000.0
        return {"price":px} if px else None
    if p.get("unit")=="mcap":
        mc,_=feed.live_mcap(p["addr"],p.get("supply"))
        if not mc: return None
        d=dex(p["addr"]) or {}
        return {"price":mc,"mcap":mc,"liq":d.get("liq"),"vol":d.get("vol")}
    return dex(p["addr"])

def exit_reason(p,px):
    side=p["side"]; e=p["entry"]; lev=p.get("lev",1.0)
    r=(px/e-1)*(1 if side=="long" else -1)
    if lev>1 and r<=-1.0/lev: return "LIQUIDATED"
    if p.get("sl") and ((px<=p["sl"]) if side=="long" else (px>=p["sl"])): return "STOP LOSS"
    if p.get("trail"):
        pk=p.get("peak") or e
        gain=(pk/e-1)*(1 if side=="long" else -1)
        give=(1-px/pk) if side=="long" else (px/pk-1)
        if gain>0 and give>=p["trail"]: return "TRAILING STOP"
    if p.get("tp") and ((px>=p["tp"]) if side=="long" else (px<=p["tp"])): return "TAKE PROFIT"
    return None

def cycle():
    s=load()
    if not s["positions"]: return s,[]
    mids=hl_mids(); ev=[]; keep=[]
    for p in list(s["positions"]):        # exit_fill mutates the live list
        info=mark(p,mids)
        if not info or not info.get("price"): keep.append(p); continue
        px=info["price"]; p["last"]=px; p["last_ts"]=time.time()
        for k in ("mcap","liq","vol"):
            if info.get(k) is not None: p[k]=info[k]
        pk=p.get("peak") or p["entry"]
        p["peak"]=max(pk,px) if p["side"]=="long" else min(pk,px)
        # scale-out rungs
        lad=p.get("ladder")
        if lad:
            for rung in lad:
                if rung.get("done"): continue
                hit = (px>=rung["at"]) if p["side"]=="long" else (px<=rung["at"])
                if not hit: continue
                rung["done"]=True
                share=round((rung.get("share") or rung["frac"])*100)
                rec=paper.exit_fill(s,p,px,rung["frac"],"scaled %d%%"%share)
                ev.append("#%s %s scaled %d%% @ %.6g  %+.2f  fee %.2f  cash $%.2f"%(
                    p["id"],p["token"],share,px,rec["pnl"],rec["fees"],s["cash"]))
        if p.get("size",1)<=0.005:
            continue                      # fully scaled out, drop it

        why=exit_reason(p,px)
        if why:
            sgn=1 if p["side"]=="long" else -1
            r=(px/p["entry"]-1)*sgn*p.get("lev",1.0)
            # same fee path as a manual sell -- an automatic exit is still a
            # real transaction and still pays Axiom, the pool and the validator
            c=paper.exit_fill(s,p,px,1.0,why,liquidated=(why=="LIQUIDATED"))
            ev.append("#%s %s %s @ $%.8g  %+.2f%%  P&L %+.2f  fee %.2f  cash $%.2f"%(
                p["id"],p["token"],why,px,r*100,c["pnl"],c["fees"],s["cash"]))
        else: keep.append(p)
    s["positions"]=[p for p in keep if p.get("size",0)>0.005]
    save(s); return s,ev

def render(s):
    rows=[]; openval=0.0
    for p in s["positions"]:
        px=p.get("last") or p["entry"]
        sgn=1 if p["side"]=="long" else -1
        r=(px/p["entry"]-1)*sgn*p.get("lev",1.0)
        val=p["size"]*(1+r); openval+=val
        cls="up" if r>=0 else "dn"
        ex=[]
        if p.get("tp"): ex.append("TP %.8g"%p["tp"])
        if p.get("sl"): ex.append("SL %.8g"%p["sl"])
        if p.get("trail"): ex.append("trail %.0f%%"%(p["trail"]*100))
        rows.append("<tr><td>%s</td><td class=sym>%s</td><td>%s</td><td class=n>%.2f</td>"
          "<td class=n>%.8g</td><td class=n>%.8g</td><td class='n %s'>%+.2f%%</td>"
          "<td class='n %s'>%.2f</td><td class=sm>%s</td><td class=n>%s</td></tr>"%(
          p["id"],p["token"][:12],p["side"],p["size"],p["entry"],px,cls,r*100,cls,val,
          " · ".join(ex) or "—",
          ("$"+"{:,.0f}".format(p["mcap"])) if p.get("mcap") else "—"))
    cl=[]
    for c in s["closed"][-30:][::-1]:
        k="up" if c["pnl"]>=0 else "dn"
        cl.append("<tr><td>%s</td><td class=sym>%s</td><td class=n>%.8g</td>"
          "<td class=n>%.8g</td><td class='n %s'>%+.2f</td><td>%s</td><td class=sm>%s</td></tr>"%(
          c["id"],c["token"][:12],c["entry"],c["exit"],k,c["pnl"],c["reason"],
          time.strftime("%m-%d %H:%M",time.gmtime(c["closed_at"]))))
    eq=s["cash"]+openval; pnl=eq-s["start"]; pc="up" if pnl>=0 else "dn"
    wins=sum(1 for c in s["closed"] if c["pnl"]>0)
    wr=("%.0f%%"%(100*wins/len(s["closed"]))) if s["closed"] else "—"
    html="""<title>Paper Desk</title>
<div class=wrap>
<header><div class=brand><span class=dot></span>PAPER DESK</div>
<div class=stamp>%s · every %ds</div></header>
<section class=hero>
<div><span class=lbl>Equity</span><div class="big %s">$%.2f</div>
<div class="sub %s">%+.2f (%+.1f%%) from $%.2f</div></div>
<div><span class=lbl>Cash</span><b>$%.2f</b></div>
<div><span class=lbl>In trades</span><b>$%.2f</b></div>
<div><span class=lbl>Open</span><b>%d</b></div>
<div><span class=lbl>Closed</span><b>%d</b></div>
<div><span class=lbl>Win rate</span><b>%s</b></div>
</section>
<h2>Open positions</h2><div class=scroll><table>
<thead><tr><th>id</th><th>token</th><th>side</th><th class=n>size</th><th class=n>entry</th>
<th class=n>now</th><th class=n>move</th><th class=n>value</th><th>exits</th><th class=n>mcap</th>
</tr></thead><tbody>%s</tbody></table></div>
<h2>History</h2><div class=scroll><table>
<thead><tr><th>id</th><th>token</th><th class=n>entry</th><th class=n>exit</th>
<th class=n>P&amp;L</th><th>reason</th><th>when</th></tr></thead><tbody>%s</tbody></table></div>
<footer>paper money · live prices · nothing is signed or sent</footer></div>
<style>
:root{--bg:#0d1117;--ln:#232c37;--tx:#d9e2ec;--d:#7d8fa1;--up:#3fb984;--dn:#e0625a;--ac:#4cc2d4}
@media(prefers-color-scheme:light){:root{--bg:#f5f7f8;--ln:#dde3e7;--tx:#151b23;--d:#66788a;--up:#1d8a5f;--dn:#c0392f;--ac:#0e7d90}}
body{background:var(--bg);color:var(--tx);font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;margin:0}
.wrap{max-width:1150px;margin:0 auto;padding:22px 16px 60px}
header{display:flex;justify-content:space-between;align-items:center;padding-bottom:12px;border-bottom:1px solid var(--ln);flex-wrap:wrap;gap:8px}
.brand{letter-spacing:.15em;font-size:12px;color:var(--d);display:flex;align-items:center;gap:8px}
.dot{width:7px;height:7px;border-radius:50%%;background:var(--up);box-shadow:0 0 0 3px rgba(63,185,132,.18)}
.stamp{font-size:11px;color:var(--d)}
.hero{display:flex;gap:36px;flex-wrap:wrap;padding:22px 0;border-bottom:1px solid var(--ln)}
.lbl{font-size:10px;letter-spacing:.13em;color:var(--d);text-transform:uppercase;display:block}
.big{font-size:40px;font-weight:600;letter-spacing:-.02em;margin-top:4px}
.sub{font-size:12px;margin-top:2px}
.hero b{font-size:19px;display:block;margin-top:6px}
h2{font-size:11px;letter-spacing:.15em;color:var(--d);text-transform:uppercase;margin:30px 0 8px;font-weight:500}
.scroll{overflow-x:auto}
table{width:100%%;border-collapse:collapse;font-size:12.5px}
th{text-align:left;font-size:9.5px;letter-spacing:.11em;color:var(--d);text-transform:uppercase;padding:0 10px 7px 0;font-weight:500;white-space:nowrap}
td{padding:7px 10px 7px 0;border-top:1px solid var(--ln);white-space:nowrap}
.n{text-align:right;font-variant-numeric:tabular-nums}th.n{text-align:right}
.sym{font-weight:700;color:var(--ac)}
.sm{font-size:10.5px;color:var(--d)}
.up{color:var(--up)}.dn{color:var(--dn)}
footer{margin-top:34px;padding-top:14px;border-top:1px solid var(--ln);font-size:10.5px;color:var(--d)}
</style>"""%(time.strftime("%d %b %H:%M:%SZ",time.gmtime()),POLL,pc,eq,pc,pnl,
   (pnl/s["start"]*100) if s["start"] else 0,s["start"],s["cash"],openval,
   len(s["positions"]),len(s["closed"]),wr,
   "".join(rows) or "<tr><td colspan=10 class=sm>none — paste a contract address to open one</td></tr>",
   "".join(cl) or "<tr><td colspan=7 class=sm>no closed trades yet</td></tr>")
    open(HTML,"w").write(html)

if __name__=="__main__":
    log("watcher up, polling every %ds"%POLL); n=0
    while True:
        try:
            s,ev=cycle()
            for e in ev: log("EXIT  "+e)
            render(s); n+=1
            if n%20==0: log("alive · %d open · $%.2f cash"%(len(s["positions"]),s["cash"]))
        except Exception as x:
            log("cycle error: %s"%str(x)[:160])
        time.sleep(POLL)
