#!/usr/bin/env python3
import sys
P = "/workspace/boss/web/index.html"
src = open(P).read()
def rep(old, new, count=1):
    global src
    n = src.count(old)
    if n != count:
        sys.exit(f"anchor count {n} != {count}: {old[:90]!r}")
    src = src.replace(old, new)

rep('#call{font-size:clamp(22px,2.2vw,34px);font-weight:900;letter-spacing:.06em;white-space:nowrap;transition:color .4s,text-shadow .4s}',
    '#call{font-size:clamp(22px,2.2vw,34px);font-weight:900;letter-spacing:.06em;white-space:nowrap}\n'
    '@keyframes callflash{0%{transform:scale(1.22);filter:brightness(2.4)}35%{transform:scale(1.05);filter:brightness(1.6)}100%{transform:scale(1);filter:none}}\n'
    '#call.flash{animation:callflash .9s ease-out}\n'
    '@keyframes pflash{0%{box-shadow:inset 0 0 60px rgba(255,210,63,.55),0 0 0 2px #ffd23f,0 0 34px rgba(255,210,63,.8)}100%{box-shadow:inset 0 0 30px rgba(34,230,255,.05),0 8px 30px rgba(0,0,0,.45)}}\n'
    '.panel.flash{animation:pflash 1s ease-out}\n'
    '#latT{font-size:12px;font-weight:800;margin-left:4px}\n'
    '.latl{font-size:10px;line-height:1.3;color:var(--dim);white-space:nowrap}')
# footer: tighter lines so the 4-line source cell fits (fixes clipped "...NEVER REAL ORDERS")
rep('footer{display:flex;align-items:center;gap:0;padding:6px 6px;min-height:56px}',
    'footer{display:flex;align-items:center;gap:0;padding:5px 6px;min-height:60px}\nfooter .lab{line-height:1.25}')
rep('''  <div class="hc"><div class="lab">Data</div><div class="val" style="font-size:13px"><span class="dot" id="fdot"></span><span id="ftxt">—</span></div><div class="lab" id="fage" style="margin-top:3px">BRTI age —</div></div>''',
    '''  <div class="hc" id="latCell"><div class="lab">Data · latency</div><div class="val" style="font-size:13px"><span class="dot" id="fdot"></span><span id="ftxt">—</span><span class="mono" id="latT">—</span></div><div class="mono latl" id="lat1">data — · calc —</div><div class="mono latl" id="lat2">browser —</div></div>''')
rep('''<div class="panel"><div class="ptitle">P(YES settles)</div><canvas id="gauge"></canvas></div>''',
    '''<div class="panel" id="gaugeP"><div class="ptitle">P(YES settles)</div><canvas id="gauge"></canvas></div>''')
rep('''<div class="fc" style="min-width:0;max-width:30vw"><div class="lab">Updated · source</div><div class="mono" id="upd" style="font-size:12px">—</div><div class="lab" id="fsrc" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">—</div><div class="lab" style="color:var(--mag)">paper / simulated · never real orders</div></div>''',
    '''<div class="fc" style="min-width:0;max-width:30vw"><div class="lab">Updated · source</div><div class="mono" id="upd" style="font-size:11.5px;line-height:1.2">—</div><div class="lab" id="fsrc" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">—</div><div class="lab" style="color:var(--mag);overflow:visible">paper / simulated · never real orders</div></div>''')

rep('''async function poll(){
  try{const r=await fetch("/api/dash",{cache:"no-store"});const j=await r.json();
    offset=j.server_now*1000-Date.now();D=j;lastOk=Date.now();dom();}catch(e){}
  setTimeout(poll,1000);
}''', '''// ---- live push (Server-Sent Events); auto-reconnect + /api/dash fallback if the stream goes quiet
let es=null,lastMsg=0,pend=null,lastLat=null;const LS={wire:[],render:[],e2e:[]};window.__lat=[];
function onData(j,recv,recvEpoch){offset=j.server_now*1000-Date.now();D=j;lastOk=Date.now();lastMsg=lastOk;dom();
  if(j.lat)pend={recv,recvEpoch,pub:j.lat.pub_ts,da:j.lat.data_age_ms,cm:j.lat.compute_ms};}
function connect(){try{if(es)es.close();}catch(e){}
  es=new EventSource("/api/stream");
  es.onmessage=ev=>{const r=performance.now(),re=Date.now();let j;try{j=JSON.parse(ev.data);}catch(e){return;}onData(j,r,re);};}
async function pollOnce(){try{const r=await fetch("/api/dash",{cache:"no-store"});const j=await r.json();onData(j,performance.now(),Date.now());}catch(e){}}
setInterval(()=>{if(Date.now()-lastMsg>4000){pollOnce();connect();}},2000);
setInterval(()=>{const n=Math.min(LS.e2e.length,LS.wire.length,LS.render.length);if(!n)return;
  const qs=new URLSearchParams({wire:LS.wire.map(v=>v.toFixed(1)).join(","),render:LS.render.map(v=>v.toFixed(1)).join(","),e2e:LS.e2e.map(v=>v.toFixed(1)).join(",")});
  LS.wire.length=0;LS.render.length=0;LS.e2e.length=0;fetch("/api/clientlat?"+qs,{cache:"no-store"}).catch(()=>{});},10000);
function flash(el){if(!el)return;el.classList.remove("flash");void el.offsetWidth;el.classList.add("flash");}
function showLat(){const l=D&&D.lat;if(!l)return;const da=l.data_age_ms,cm=l.compute_ms,br=lastLat?lastLat.browser:null;
  const tot=(da||0)+(cm||0)+(br||0),red=tot>1000;
  setTxt("latT"," "+Math.round(tot)+" ms",red?C.red:C.green);
  setTxt("lat1","data "+(da==null?"—":Math.round(da))+" · calc "+(cm==null?"—":cm.toFixed(1))+" ms",red?C.red:C.dim);
  setTxt("lat2",br==null?"browser —":"browser +"+Math.round(br)+" ms",red?C.red:C.dim);
  $("latCell").style.boxShadow=red?"inset 0 0 0 1px "+C.red+",inset 0 0 14px rgba(255,59,92,.35)":"none";
  $("latCell").title="Total = data age (ms since the newest source price: "+(l.src||"?")+") + server compute ("+cm+" ms) + browser (wire + render). Red above 1000 ms. BRTI 1s point age "+(l.brti_age_ms==null?"?":Math.round(l.brti_age_ms))+" ms.";}''')
rep('''  if(lastCall!==null&&call!==lastCall)pulseT=performance.now();lastCall=call;''',
    '''  if(lastCall!==null&&call!==lastCall){pulseT=performance.now();flash(ce);flash($("gaugeP"));}lastCall=call;''')
rep('''  setTxt("ftxt",fresh?"LIVE":"STALE",fresh?C.green:C.red);setTxt("fage","BRTI age "+(s.brti_age_s??"?")+"s");''',
    '''  setTxt("ftxt",fresh?"LIVE":"STALE",fresh?C.green:C.red);showLat();''')
rep('''const target=D&&D.model&&D.model.p_yes!=null?D.model.p_yes:50;A.p=lerp(A.p,target,0.07);''',
    '''const target=D&&D.model&&D.model.p_yes!=null?D.model.p_yes:50;A.p=lerp(A.p,target,0.3);''')
rep('''x.fillText(Math.round(A.p)+"%",cx,cy-R*0.28);x.restore();
  x.font="11px Inter";x.fillStyle=C.dim;x.fillText("P(YES)  ·  P(NO) "+(100-Math.round(A.p))+"%",cx,cy+18);''',
    '''x.fillText(Math.round(target)+"%",cx,cy-R*0.28);x.restore();
  x.font="11px Inter";x.fillStyle=C.dim;x.fillText("P(YES)  ·  P(NO) "+(100-Math.round(target))+"%",cx,cy+18);''')
rep('''  const m=D&&D.model;if(m&&m.p_5m!=null){x.font="11px Inter";x.fillStyle="rgba(226,234,255,.8)";x.fillText("+5m "+Math.round(m.p_5m)+"%  ·  +10m "+Math.round(m.p_10m)+"%  ·  settle "+Math.round(m.p_yes)+"%",cx,cy+34);}''',
    '''  const m=D&&D.model;if(m&&m.p_5m!=null){const r_=v=>v==null?"—":Math.round(v)+"%";let s_="+1m "+r_(m.p_1m)+" · +2m "+r_(m.p_2m)+" · +5m "+r_(m.p_5m)+" · +10m "+r_(m.p_10m)+" · settle "+r_(m.p_yes);
    let fs=11;x.font=fs+"px Inter";while(fs>8&&x.measureText(s_).width>w-12){fs-=0.5;x.font=fs+"px Inter";}x.fillStyle="rgba(226,234,255,.85)";x.fillText(s_,cx,cy+34);}''')
rep('''A.inputs[k]=lerp(A.inputs[k]||0,inp[k]||0,0.1);''', '''A.inputs[k]=lerp(A.inputs[k]||0,inp[k]||0,0.35);''')
rep('''A.pc=lerp(A.pc,pc,0.08);''', '''A.pc=lerp(A.pc,pc,0.3);''')
rep('''"   (σ1m "+(M.sigma_1m_bps??"?")+" bps)"''', '''"   (σ1m "+(M.sigma_1m_bps??"?")+" bps"+(M.vol&&M.vol.fast_bps_1m!=null?" · 60s EWMA"+(M.vol.floored?" (floored)":""):"")+")"''')
rep('''function frame(t){try{drawHero(t);drawRibbon();drawGauge(t);drawRings(t);drawBars();drawCalib();}catch(e){console.error(e);}requestAnimationFrame(frame);}''',
    '''function frame(t){try{drawHero(t);drawRibbon();drawGauge(t);drawRings(t);drawBars();drawCalib();
  if(pend){const render=performance.now()-pend.recv,wire=Math.max(0,pend.recvEpoch-pend.pub*1000),browser=wire+render,e2e=(pend.da||0)+(pend.cm||0)+browser;
    lastLat={browser,wire,render};LS.wire.push(wire);LS.render.push(render);LS.e2e.push(e2e);
    if(window.__lat.length<20000)window.__lat.push([Date.now(),pend.da,pend.cm,wire,render,e2e]);pend=null;showLat();}
  }catch(e){console.error(e);}requestAnimationFrame(frame);}''')
rep('''poll();requestAnimationFrame(frame);''', '''connect();pollOnce();requestAnimationFrame(frame);''')
open(P, "w").write(src)
print("index patched", len(src))
