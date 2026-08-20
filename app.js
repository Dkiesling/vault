const $=id=>document.getElementById(id);
let ACC=null, POSNS=[], HIST=[], TOKEN=null, FEES=null, quoteSeq=0, busy=false;

/* ---------- formatting ---------- */
const money=v=>(v<0?'-':'')+'$'+Math.abs(v).toLocaleString(undefined,
  {minimumFractionDigits:2,maximumFractionDigits:2});
function big(v){ if(v==null||!isFinite(v))return '—';
  if(v>=1e9)return '$'+(v/1e9).toFixed(2)+'B'; if(v>=1e6)return '$'+(v/1e6).toFixed(2)+'M';
  if(v>=1e3)return '$'+(v/1e3).toFixed(1)+'K'; return '$'+v.toFixed(2); }
// positions are denominated in market cap; a token worth $0.000017 is
// unreadable, $18.5K is not
function px(v){ if(v==null||!isFinite(v))return '—';
  if(v>=1e9)return '$'+(v/1e9).toFixed(2)+'B';
  if(v>=1e6)return '$'+(v/1e6).toFixed(2)+'M';
  if(v>=1e3)return '$'+(v/1e3).toFixed(2)+'K';
  if(v>=1)return '$'+v.toFixed(2);
  if(v>=0.001)return '$'+v.toFixed(6);
  return '$'+v.toExponential(3); }
function units(v){ if(!v)return '—'; if(v>=1e9)return (v/1e9).toFixed(2)+'B';
  if(v>=1e6)return (v/1e6).toFixed(2)+'M'; if(v>=1e3)return (v/1e3).toFixed(1)+'K';
  return v.toFixed(0); }
const ago=t=>{const s=Date.now()/1000-t;
  if(s<60)return Math.floor(s)+'s ago'; if(s<3600)return Math.floor(s/60)+'m ago';
  if(s<86400)return Math.floor(s/3600)+'h ago'; return Math.floor(s/86400)+'d ago';};

/* count-up so the headline number moves rather than jumps */
function animateTo(el,to){
  const from=parseFloat(el.dataset.v||'0');
  if(Math.abs(to-from)<0.005){el.textContent=money(to);el.dataset.v=to;return;}
  const t0=performance.now(), dur=380;
  (function step(t){
    const k=Math.min(1,(t-t0)/dur), e=1-Math.pow(1-k,3);
    el.textContent=money(from+(to-from)*e);
    if(k<1)requestAnimationFrame(step); else el.dataset.v=to;
  })(t0);
}

/* ---------- toasts ---------- */
function toast(msg,ok){
  const d=document.createElement('div');
  d.className='toast '+(ok?'ok':'err'); d.textContent=msg;
  $('toasts').appendChild(d);
  setTimeout(()=>{d.classList.add('out');setTimeout(()=>d.remove(),340);},5200);
}

/* ---------- state ---------- */
async function loadState(){
  try{
    const d=await(await fetch('/api/state')).json();
    ACC=d.account; POSNS=d.positions; HIST=d.closed; FEES=d.fees||FEES;
    paint();
  }catch(e){}
}
function ladderBar(p){
  if(!p.ladder||!p.ladder.length)return '';
  const done=p.ladder.filter(r=>r.done).length;
  return '<div class=lad><div class=ladk>Scale-out '+done+'/'+p.ladder.length+'</div>'+
    '<div class=ladrow>'+p.ladder.map(r=>
      '<span class="rung'+(r.done?' hit':'')+'" title="'+Math.round((r.share||0.25)*100)+'% at '+px(r.at)+'"></span>').join('')+
    '</div></div>';
}
function paint(){
  if(!ACC)return;
  const inTrades=ACC.equity-ACC.cash;
  const total=ACC.equity+ACC.banked;
  animateTo($('bal'),total);
  const net=total-ACC.start, pc=ACC.start?net/ACC.start*100:0;
  const cls=net>=0?'up':'dn';
  $('delta').innerHTML='<span class="'+cls+'">'+(net>=0?'+':'\u2212')+money(net).replace('-','')+
    '</span><span class="chip '+cls+'">'+(net>=0?'+':'')+pc.toFixed(2)+'%</span>'+
    '<span style="color:var(--faint);font-size:12.5px">from '+money(ACC.start)+'</span>';
  $('sCash').textContent=money(ACC.cash);
  $('sOpen').textContent=money(inTrades);
  $('sBank').textContent=money(ACC.banked);
  $('sTrades').textContent=ACC.trades;
  $('sWin').textContent=ACC.trades?Math.round(ACC.wins/ACC.trades*100)+'%':'—';
  $('sFees').textContent=money(ACC.fees_paid||0);

  // remember what each P&L read before the repaint so we can flash the delta
  const prev={};
  document.querySelectorAll('.pnl[data-pnl]').forEach(el=>{
    const card=el.closest('.pos'); if(card) prev[card.id]=parseFloat(el.dataset.pnl); });

  const L=$('posList');
  if(!POSNS.length){
    L.innerHTML='<section class="card empty">No open positions. Paste a contract address above to enter one.</section>';
  }else{
    L.innerHTML=POSNS.map((p,i)=>{
      const c=p.pnl>=0?'up':'dn', val=p.size*(1+p.ret/100);
      return '<section class="card pos" id="pos'+p.id+'" style="animation-delay:'+(i*55)+'ms">'+
        '<div><div class=pName>'+p.token+'</div><div class=pSub>'+p.side+
          (p.lev>1?' · '+p.lev+'x':'')+' · '+ago(p.opened||Date.now()/1000)+'</div></div>'+
        '<div class=pCol><div class=k>Entry MC</div><div class=v>'+px(p.entry)+'</div>'+
          (p.breakeven?'<div class=beMark>b/e '+px(p.breakeven)+'</div>':'')+'</div>'+
        '<div class=pCol><div class=k>Now MC</div><div class=v>'+px(p.last)+'</div></div>'+
        '<div class=pCol><div class=k>Value</div><div class=v>'+money(val)+'</div></div>'+
        '<div class=pCol><div class=k>Exits</div><div class=v style="font-size:11.5px">'+
          (p.tp?'TP ':'')+(p.sl?'SL ':'')+(p.trail?'trail':'')+((!p.tp&&!p.sl&&!p.trail)?'none':'')+
          '</div></div>'+
        '<div class="pnl '+c+'" data-pnl="'+p.pnl.toFixed(4)+'">'+
          (p.pnl>=0?'+':'\u2212')+money(p.pnl).replace('-','')+
          '<span class=pc>'+(p.ret>=0?'+':'')+p.ret.toFixed(2)+'%</span></div>'+
        '<div class=exits>'+
          '<button class=eb onclick="sellPart('+p.id+',.25)">25%</button>'+
          '<button class=eb onclick="sellPart('+p.id+',.5)">50%</button>'+
          '<button class="eb all" onclick="sellPart('+p.id+',1)">All</button>'+
        '</div>'+ladderBar(p)+'</section>';
    }).join('');
  }

  POSNS.forEach(p=>{
    const el=document.querySelector('#pos'+p.id+' .pnl');
    if(!el)return;
    const was=prev['pos'+p.id];
    if(was!==undefined && Math.abs(was-p.pnl)>0.0005){
      el.classList.add(p.pnl>was?'flashUp':'flashDn');
      setTimeout(()=>el.classList.remove('flashUp','flashDn'),620);
    }
  });

  const H=$('histBox');
  if(!HIST.length){ H.innerHTML='<div class=empty>Nothing closed yet.</div>'; }
  else{
    H.innerHTML=HIST.slice().reverse().slice(0,25).map(c=>{
      const k=c.pnl>=0?'up':'dn';
      return '<div class=hrow><b>'+c.token+'</b>'+
        '<span style="color:var(--faint);font-size:12px">'+c.side+'</span>'+
        '<span style="color:var(--faint);font-size:12px">'+c.reason+'</span>'+
        '<span style="color:var(--faint);font-size:12px">'+ago(c.closed_at)+'</span>'+
        '<span style="color:var(--faint);font-size:11.5px">fee '+money(c.fees||0)+'</span>'+
        '<span class="n '+k+'">'+(c.pnl>=0?'+':'\u2212')+money(c.pnl).replace('-','')+'</span></div>';
    }).join('');
  }
}


/* ---------- what this fill actually costs ---------- */
function paintFee(f){
  const box=$('feeBox');
  if(!f){ box.classList.remove('show'); box.innerHTML=''; return; }
  const rt=f.round_trip_pct;
  const bad = rt>=8 ? 'dn' : (rt>=4 ? 'gold' : '');
  box.className='fee show';
  box.innerHTML=
    row('Into the coin', money(f['in']), 'up')+
    row('Fee to buy', money(f.entry_fee))+
    row('Fee to sell', money(f.exit_fee))+
    '<div class="feeRow tot"><span class=l>Round trip</span>'+
      '<span class="r '+bad+'">'+money(f.round_trip)+'  ·  '+rt.toFixed(1)+'%</span></div>'+
    '<div class=feeSrc>You need <b class="'+bad+'">+'+rt.toFixed(1)+'%</b> just to get back to even. '+
      'Axiom '+f.axiom.toFixed(3)+'% + '+f.venue+' '+f.dex.toFixed(2)+'% on each side, '+
      'plus '+money(f.fixed)+' of priority fee and tip per transaction — '+
      'that part is flat, so it hurts most on small orders.</div>';
}
function row(l,r,cls){
  return '<div class=feeRow><span class=l>'+l+'</span><span class="r '+(cls||'')+'">'+r+'</span></div>';
}

/* ---------- token quote ---------- */
async function quote(){
  const v=$('ca').value.trim();
  const box=$('tok');
  if(!v){ box.classList.remove('show'); TOKEN=null; $('buyBtn').disabled=true; return; }
  const seq=++quoteSeq;
  box.classList.add('show');
  box.innerHTML='<div style="color:var(--dim);font-size:13px"><span class=spin></span>  finding token…</div>';
  try{
    const amt=parseFloat($('amt').value)||0;
    const d=await(await fetch('/api/quote?sym='+encodeURIComponent(v)+'&size='+amt)).json();
    if(seq!==quoteSeq)return;                       // a newer paste already won
    if(!d.ok){ TOKEN=null; $('buyBtn').disabled=true; paintFee(null);
      box.innerHTML='<div style="color:var(--dn);font-size:13px">'+d.message+'</div>'; return; }
    TOKEN=d.token; $('buyBtn').disabled=false;
    const t=d.token;
    box.innerHTML=
      '<div class=tokTop><div><span class=tokName>'+t.symbol+'</span></div>'+
      '<span class=tokChain>'+(t.chain||'')+'</span></div>'+
      '<div class=tokGrid>'+
        '<div><div class=k>Market cap</div><div class=v style="font-size:16px">'+big(t.mcap)+'</div></div>'+
        '<div><div class=k>Price</div><div class=v>'+
          (t.price>=0.001?'$'+t.price.toFixed(6):'$'+(t.price||0).toExponential(3))+'</div></div>'+
        '<div><div class=k>Liquidity</div><div class=v>'+(t.bonding&&!t.liq?'bonding curve':big(t.liq))+'</div></div>'+
        '<div><div class=k>24h volume</div><div class=v>'+big(t.vol24)+'</div></div>'+
        '<div><div class=k>Supply</div><div class=v>'+units(t.supply)+'</div></div>'+
      '</div>'+(t.warn?'<div class=warn>'+t.warn+'</div>':'');
    $('buyBtn').textContent='Buy '+t.symbol;
    paintFee(d.fee);
  }catch(e){ if(seq===quoteSeq){ box.innerHTML=
      '<div style="color:var(--dn);font-size:13px">Lookup failed.</div>'; } }
}
let qt=null;
$('ca').addEventListener('input',()=>{clearTimeout(qt);qt=setTimeout(quote,420);});
$('ca').addEventListener('paste',()=>setTimeout(quote,90));

$('scaleSw').onclick=()=>{
  const on=$('scaleSw').classList.toggle('on');
  $('scaleNote').textContent = on
    ? 'Sells 25% at four evenly spaced levels on the way to your take profit.'
    : 'Take profit closes the whole position at once.';
};
document.querySelectorAll('.qc').forEach(b=>b.onclick=()=>{
  if(!ACC)return; const p=parseFloat(b.dataset.p);
  $('amt').value=(Math.floor(ACC.cash*p*100)/100).toFixed(2); quote();});
let at=null;
$('amt').addEventListener('input',()=>{clearTimeout(at);at=setTimeout(quote,320);});

/* ---------- buy ---------- */
$('buyBtn').onclick=async()=>{
  if(busy||!TOKEN)return;
  const amt=parseFloat($('amt').value);
  if(!amt||amt<=0)return toast('Enter an amount first.',false);
  if(ACC&&amt>ACC.cash)return toast('You only have '+money(ACC.cash)+' available.',false);
  busy=true; const b=$('buyBtn'); const label=b.textContent;
  b.disabled=true; b.innerHTML='<span class=spin></span>  entering…';
  try{
    const r=await fetch('/api/buy',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({ca:TOKEN.addr,size:amt,side:'long',lev:1,
        tp:$('tp').value,sl:$('sl').value,trail:$('tr').value,
        scale:$('scaleSw').classList.contains('on')?1:0})});
    const d=await r.json();
    toast(d.message,d.ok);
    if(d.ok){ ['ca','amt','tp','sl','tr'].forEach(i=>$(i).value='');
      $('tok').classList.remove('show'); TOKEN=null; }
    await loadState();
  }catch(e){ toast('Could not place that order.',false); }
  b.disabled=!TOKEN; b.textContent=TOKEN?label:'Enter position'; busy=false;
};

/* ---------- close ---------- */
window.sellPart=async(id,frac)=>{
  const el=$('pos'+id);
  if(frac>=1&&el)el.classList.add('closing');
  else if(el){el.style.transition='.25s';el.style.opacity='.45';}
  try{
    const d=await(await fetch('/api/sell',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({id,fraction:frac})})).json();
    toast(d.message,d.ok);
  }catch(e){ toast('Sell failed.',false); }
  setTimeout(()=>{ if(el)el.style.opacity=''; loadState(); },300);
};
window.closePos=async id=>{
  const el=$('pos'+id); if(el)el.classList.add('closing');
  try{
    const d=await(await fetch('/api/sell',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({id})})).json();
    toast(d.message,d.ok);
  }catch(e){ toast('Close failed.',false); }
  setTimeout(loadState,330);
};

/* ---------- modal ---------- */
function modal(html){ $('modal').innerHTML=html; $('mask').classList.add('show'); }
function hide(){ $('mask').classList.remove('show'); }
$('mask').onclick=e=>{ if(e.target===$('mask'))hide(); };

$('cashBtn').onclick=()=>{
  if(!ACC)return;
  modal('<h3>Cash out</h3><p>Move money out of trading. Banked funds cannot be traded '+
    'and cannot be lost.</p>'+
    '<input class=inp id=wAmt type=number step=any placeholder="'+ACC.cash.toFixed(2)+'">'+
    '<div class=chips style="margin-top:9px">'+
      '<button class=qc onclick="setW(.25)">25%</button>'+
      '<button class=qc onclick="setW(.5)">50%</button>'+
      '<button class=qc onclick="setW(1)">All</button></div>'+
    '<div class=mrow><button onclick="hideM()">Cancel</button>'+
    '<button class=prim onclick="doWithdraw()">Cash out</button></div>');
};
$('backBtn').onclick=()=>{
  if(!ACC)return;
  modal('<h3>Return to trading</h3><p>Move banked money back so it can be used for '+
    'positions. You have '+money(ACC.banked)+' banked.</p>'+
    '<input class=inp id=wAmt type=number step=any placeholder="'+ACC.banked.toFixed(2)+'">'+
    '<div class=mrow><button onclick="hideM()">Cancel</button>'+
    '<button class=prim onclick="doDeposit()">Return</button></div>');
};
window.hideM=hide;
window.setW=p=>{ $('wAmt').value=(Math.floor(ACC.cash*p*100)/100).toFixed(2); };
window.doWithdraw=async()=>{
  const a=parseFloat($('wAmt').value)||ACC.cash;
  const d=await(await fetch('/api/withdraw',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({amount:a})})).json();
  toast(d.message,d.ok); hide(); loadState();
};
window.doDeposit=async()=>{
  const a=parseFloat($('wAmt').value)||ACC.banked;
  const d=await(await fetch('/api/deposit',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({amount:a})})).json();
  toast(d.message,d.ok); hide(); loadState();
};
$('feeBtn').onclick=()=>{
  const f=FEES||{tier:'wood',referral:false,priority_sol:0.001,tip_sol:0.001,
                 slippage_pct:0,sol:0,tiers:['wood']};
  modal('<h3>Trading fees</h3>'+
    '<p>These are the real numbers Axiom charges. Set them to whatever your own '+
    'account shows and every fill will price the same way.</p>'+
    '<label class=k style="display:block;margin-top:4px">Axiom rank</label>'+
    '<div class=tierRow>'+f.tiers.map(x=>
      '<button class="tchip'+(x===f.tier?' on':'')+'" data-t="'+x+'" '+
      'onclick="pickTier(this)">'+x+'</button>').join('')+'</div>'+
    '<div class=tierRow style="margin-top:11px">'+
      '<button class="tchip'+(f.referral?' on':'')+'" id=refChip onclick="this.classList.toggle(\'on\')">'+
      'referral link (\u221210%)</button></div>'+
    '<div class=fset>'+
      '<div class=field><label>Priority fee (SOL)</label>'+
        '<input class=inp id=fPrio type=number step=any value="'+(f.priority_sol||0)+'"></div>'+
      '<div class=field><label>Jito tip (SOL)</label>'+
        '<input class=inp id=fTip type=number step=any value="'+(f.tip_sol||0)+'"></div>'+
      '<div class=field><label>Slippage %</label>'+
        '<input class=inp id=fSlip type=number step=any value="'+(f.slippage_pct||0)+'"></div>'+
    '</div>'+
    '<table class=ftable>'+
      '<tr><td>SOL right now</td><td>'+money(f.sol)+'</td></tr>'+
      '<tr><td>Flat cost per transaction</td><td>'+money(f.flat)+'</td></tr>'+
      '<tr><td>pump.fun swap fee</td><td>1.25% under $85K \u2192 0.30% over $20M</td></tr>'+
    '</table>'+
    '<div class=feeSrc>Axiom is 1% gross, rebated by rank down to 0.75% net. '+
      'pump.fun charges by market cap on-chain, so the fee falls as a coin grows. '+
      'Priority and tip are flat per transaction, which is why four small exits '+
      'cost four times as much as one.</div>'+
    '<div class=mrow><button onclick="hideM()">Cancel</button>'+
    '<button class=prim onclick="saveFees()">Save</button></div>');
};
window.pickTier=el=>{
  document.querySelectorAll('.tchip[data-t]').forEach(x=>x.classList.remove('on'));
  el.classList.add('on');
};
window.saveFees=async()=>{
  const sel=document.querySelector('.tchip[data-t].on');
  const body={tier:sel?sel.dataset.t:'wood',
              referral:$('refChip').classList.contains('on'),
              priority_sol:parseFloat($('fPrio').value)||0,
              tip_sol:parseFloat($('fTip').value)||0,
              slippage_pct:parseFloat($('fSlip').value)||0};
  const d=await(await fetch('/api/fees',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  if(d.fees)FEES=d.fees;
  toast(d.message,d.ok); hide(); loadState(); quote();
};

$('saveBtn').onclick=()=>{
  modal('<h3>Backup</h3><p>Your book lives on the server. Download a copy and you '+
    'can restore it anywhere \u2014 after a redeploy, on another host, or back onto '+
    'your own machine.</p>'+
    '<div class=mrow style="margin-bottom:12px">'+
      '<button class=prim onclick="window.location=\'/api/export\'">Download book</button></div>'+
    '<label class=k style="display:block;margin-bottom:7px">Restore from a file</label>'+
    '<input class=inp id=impFile type=file accept="application/json">'+
    '<div class=mrow><button onclick="hideM()">Close</button>'+
    '<button class=prim onclick="doImport()">Restore</button></div>');
};
window.doImport=async()=>{
  const f=$('impFile').files[0];
  if(!f){ toast('Pick a backup file first.',false); return; }
  try{
    const book=JSON.parse(await f.text());
    const d=await(await fetch('/api/import',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({book})})).json();
    toast(d.message,d.ok); hide(); loadState();
  }catch(e){ toast('That file is not valid JSON.',false); }
};

$('resetBtn').onclick=()=>{
  modal('<h3>Reset account</h3><p>Clears every position and starts again with a fresh balance.</p>'+
    '<input class=inp id=wAmt type=number step=any value="20">'+
    '<div class=mrow><button onclick="hideM()">Cancel</button>'+
    '<button class=prim onclick="doReset()">Reset</button></div>');
};
window.doReset=async()=>{
  const a=parseFloat($('wAmt').value)||20;
  const d=await(await fetch('/api/reset',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({amount:a})})).json();
  toast(d.message,d.ok); hide();
  $('bal').dataset.v='0'; loadState();
};

/* live: server pushes on change, poll only as a fallback if the stream drops */
let es=null, fallback=null;
function connect(){
  try{
    es=new EventSource('/api/stream');
    es.onmessage=e=>{
      try{ const d=JSON.parse(e.data);
        ACC=d.account; POSNS=d.positions; HIST=d.closed; FEES=d.fees||FEES; paint();
        document.querySelector('.pulse').style.background='var(--up)';
        const b=$('beat'); if(b){ b.classList.remove('tick'); void b.offsetWidth;
          b.classList.add('tick'); }
      }catch(err){}
    };
    es.onerror=()=>{
      document.querySelector('.pulse').style.background='var(--dn)';
      es.close(); es=null;
      if(!fallback) fallback=setInterval(loadState,4000);
      setTimeout(()=>{ if(!es){ if(fallback){clearInterval(fallback);fallback=null;} connect(); } },3000);
    };
  }catch(e){ fallback=setInterval(loadState,4000); }
}
loadState(); connect();
