
// ===================== BOSS BROWSER ENGINE (public GitHub Pages build) =====================
// PAPER ONLY. Read-only public data, no API keys, no accounts, never places an order.
// Port of THE-BOX boss/engine.py ("current" A-F model), confirm.py (move confirm) and crosswarn.py (strike-cross
// warning) to in-browser JavaScript, so the dashboard keeps working without the BOSS box.
// Data: Kalshi public API on the DEMO host (demo-api.kalshi.co), which allows browser (CORS) access and mirrors the
// production KXBTC15M tickers, strikes, settlement results and the official live_data series (CF Benchmarks BRTI
// 60 s average) exactly; its order book is a separate demo book that tracks production quotes within a few cents.
// The production host blocks browser pages (no CORS), so paper fills here use the demo book quotes.
// Raw spot + trade flow: public exchange WebSockets (Coinbase, Kraken, Bitstamp, Binance, Bybit, OKX where reachable).
const BE=(()=>{
"use strict";
const KAPI="https://demo-api.kalshi.co/trade-api/v2", SERIES="KXBTC15M";
const CFG={call_min_prob:60,cross_lock:0.45,exit_side_below:52,exit_cross:0.6,exit_fade_pts:10,momentum_cap_pts:10,regime_cap_pts:5,
  flow_max_pts:6,reversal_max_pts:6,momentum_persistence:0.25,cross_damp:0.15,sigma_floor_bps_1m:1.5,rev_sigma:1.0,rev_frac:0.35,
  rev_min_usd:8,stale_after_s:15,late_window_s:180,late_residual_frac:0.25,late_residual_max_pts:3,raw_est_err_usd:1.0,
  vol_window_s:60,vol_halflife_s:15,vol_floor_frac:0.5,edge_buffer_cents:1.0,veto_debounce_s:3,contracts:1,
  smart_exit:true,smart_ps_below:35,smart_cw_level:2,addon:true,addon_cap:3,addon_gap_s:60,addon_ps:70,addon_edge_extra:3.0,addon_pc_max:0.30,addon_min_secs:60,
  reentry:true,reentry_cooldown_s:5,flip_enabled:true,flip_max_per_direction:1,flip_cw_level:2,flip_min_secs:20,ev_entry:true,
  cf_horizon_s:90,cf_thr_min_usd:5,cf_thr_k:0.5,cf_min_venues:2,cf_px_stale_s:30,cf_vol_norm_s:900,cf_vol_lo:0.75,cf_vol_hi:2.0,
  cf_vol_floor:0.25,cf_flow_s:30,cf_burst_btc:20,cf_burst_s:10,
  cw_db_usd:5,cw_lag_s:2,cw_vel_s:15,cw_lam:0,cw_ka:0,cw_kc:0,cw_drift_cap_s:30,cw_vcap:0.6,cw_sig_k:0.7,cw_e0:2.0,cw_b_warn:0,cw_b_conf:0,
  cw_watch_p60:0.55,cw_watch_p30:0.03,cw_warn_p30:0.2,cw_warn_p60:0.95,cw_exit_frac:0.5,cw_hold_s:12,cw_cross_eta_s:4,cw_zone_usd:150};
const FEE={multiplier:1,coef:0.07};
const clamp=(x,a,b)=>Math.max(a,Math.min(b,x));
function erf(x){const s=x<0?-1:1;x=Math.abs(x);const t=1/(1+0.3275911*x);
  const y=1-(((((1.061405429*t-1.453152027)*t)+1.421413741)*t-0.284496736)*t+0.254829592)*t*Math.exp(-x*x);return s*y;}
const ncdf=x=>0.5*(1+erf(x/Math.SQRT2));
const erfc=x=>1-erf(x);
function ninv(p){p=clamp(p,1e-9,1-1e-9);let lo=-12,hi=12;for(let i=0;i<70;i++){const m=(lo+hi)/2;if(ncdf(m)<p)lo=m;else hi=m;}return (lo+hi)/2;}
const median=v=>{v=[...v].sort((a,b)=>a-b);const n=v.length;if(!n)return null;return n%2?v[n>>1]:(v[n/2-1]+v[n/2])/2;};
const smooth=x=>{x=clamp(x,0,1);return x*x*(3-2*x);};
function kfee(p){if(!p||p<=0||p>=1)return 0;const raw=FEE.multiplier*FEE.coef*p*(1-p);return Math.ceil(Math.round(raw*1e10)/1e6)/1e4;}
function requiredEdge(ask,bid){if(!ask||ask<=0||ask>=1)return null;if(bid==null||bid<=0)return null;return kfee(ask)*100+Math.max(0,(ask-bid)*50)+CFG.edge_buffer_cents;}
const LSK={tr:"boss_pub_trades_v1",ev:"boss_pub_events_v1",sc:"boss_pub_score_v1",rib:"boss_pub_ribbon_v1"};
const load=(k,d)=>{try{const v=JSON.parse(localStorage.getItem(k));return v==null?d:v;}catch(e){return d;}};
const save=(k,v)=>{try{localStorage.setItem(k,JSON.stringify(v));}catch(e){}};
// ---------- clock (exchange time) ----------
let SK=0;const now=()=>Date.now()/1000+SK;
async function syncClock(){try{const t0=Date.now();const r=await fetch("https://api.exchange.coinbase.com/time",{cache:"no-store"});const j=await r.json();const t1=Date.now();
  if(j&&j.epoch)SK=j.epoch-(t0+t1)/2000;}catch(e){}}
// ---------- state ----------
const S={hist:[],bt:0,market:null,marketT:0,marketErr:null,rs:{},rawLast:null,rawRecv:0,basis:null,basisSec:null,
  regime:{score:0,detail:"regime loading"},volRef:null,sigCache:null,vol:{},actCache:null,ldT:0,ldErr:null,last5:[],settled:{}};
const VN=["coinbase","binance","kraken","bitstamp","bybit","okx"];
const VS={};const VSTAT={};VN.forEach(n=>{VS[n]={};VSTAT[n]={ok:false,last:0,n:0};});
let TR=load(LSK.tr,[]);let EVS=load(LSK.ev,{});let SC=load(LSK.sc,{pts:{},win:{}});let RIB={};
const W={ticker:null,call:null,lastVetoKey:null,vetoPend:null,lastP:50};
// ---------- Kalshi (demo host, CORS-enabled mirror) ----------
let kBack=0;
async function kget(path){if(Date.now()<kBack)throw new Error("backoff");const r=await fetch(KAPI+path,{cache:"no-store"});
  if(r.status===429){kBack=Date.now()+5000;throw new Error("429");}if(!r.ok)throw new Error("HTTP "+r.status);return r.json();}
const fnum=v=>{const x=parseFloat(v);return isFinite(x)?x:null;};
function parseMk(m){const o=Date.parse(m.open_time)/1000,c=Date.parse(m.close_time)/1000;
  return {ticker:m.ticker,event_ticker:m.event_ticker,strike:fnum(m.floor_strike),open:o,close:c,
    yes_bid:fnum(m.yes_bid_dollars),yes_ask:fnum(m.yes_ask_dollars),no_bid:fnum(m.no_bid_dollars),no_ask:fnum(m.no_ask_dollars),
    yes_above:(m.strike_type||"greater_or_equal")!=="less",result:m.result||"",expiration_value:fnum(m.expiration_value)};}
async function marketsOnce(){try{const j=await kget("/markets?series_ticker="+SERIES+"&status=open&limit=20");const t=now();
    const ms=(j.markets||[]).map(parseMk).filter(m=>m.ticker.startsWith(SERIES+"-")&&m.strike&&m.open<=t+1&&t<m.close&&m.close-m.open<=905);
    ms.sort((a,b)=>a.close-b.close);const m=ms[0]||null;
    if(m){if(!S.market||S.market.ticker!==m.ticker)startWindow(m);S.market=m;S.marketT=t;S.marketErr=null;}
    else if(S.market&&t>=S.market.close){S.market=null;}
  }catch(e){S.marketErr=String(e.message||e);}}
async function liveDataOnce(){const m=S.market;if(!m)return;try{const j=await kget("/live_data/events/"+m.event_ticker);
    const ts=(((j.live_data||{}).details||{}).timeseries)||[];const last=S.hist.length?S.hist[S.hist.length-1][0]:0;let n=0;
    for(const p of ts){const t=p.t/1000;if(t>last&&p.v){S.hist.push([t,p.v]);n++;}}
    if(S.hist.length>3800)S.hist.splice(0,S.hist.length-3700);
    if(S.hist.length){S.bt=S.hist[S.hist.length-1][0];}S.ldT=now();S.ldErr=null;}catch(e){S.ldErr=String(e.message||e);}}
async function last5Once(){try{const j=await kget("/markets?series_ticker="+SERIES+"&status=settled&limit=8");
    const ms=(j.markets||[]).map(parseMk).filter(m=>m.ticker.startsWith(SERIES+"-")&&m.result).sort((a,b)=>b.close-a.close).slice(0,5);
    S.last5=ms.map(m=>{const trs=winTrades(m.ticker).filter(t=>t.pnl!=null);const tr=trs.length?{pnl:trs.reduce((a,t)=>a+t.pnl,0)}:null;const ev=(EVS[m.ticker]||[]).filter(e=>e.kind==="CALL"||e.kind==="EXIT");const lc=ev.length?ev[ev.length-1]:null;
      return {ticker:m.ticker,close_ts:m.close,result:m.result.toUpperCase(),settle_price:m.expiration_value,last_call:lc?(lc.kind==="CALL"?"LEAN "+lc.side:"EXIT"):null,
        trade_pnl:tr&&tr.pnl!=null?Math.round(tr.pnl*100)/100:null,close_phx:new Date(m.close*1000).toLocaleTimeString("en-US",{timeZone:"America/Phoenix",hour:"numeric",minute:"2-digit"})};});
    ms.forEach(m=>{S.settled[m.ticker]=m;});settleTrades();}catch(e){}}
async function settleOnce(){const t=now();const need=new Set();TR.forEach(x=>{if(!x.result&&x.close&&t>x.close+5)need.add(x.ticker);});
  Object.keys(SC.pts).forEach(k=>{if(!SC.win[k]){const c=+(SC.pts[k].close||0);if(c&&t>c+5)need.add(k);}});
  for(const tk of [...need].slice(0,3)){if(S.settled[tk])continue;try{const j=await kget("/markets/"+tk);const m=parseMk(j.market||{});if(m.result)S.settled[tk]=m;}catch(e){}}
  settleTrades();}
function settleTrades(){let ch=false;
  TR.forEach(x=>{const m=S.settled[x.ticker];if(!m||x.result)return;const res=m.result.toUpperCase();x.result=res;x.settle_price=m.expiration_value;
    if(x.status==="open"){x.pnl=(((res===x.side)?1:0)-x.entry_price-x.entry_fee)*(x.qty||1);x.status="settled";x.closed_ts=m.close;}ch=true;});
  if(ch)save(LSK.tr,TR);
  let sch=false;Object.keys(SC.pts).forEach(k=>{const m=S.settled[k];if(!m||SC.win[k])return;const o=m.result==="yes"?1:0;const pts=SC.pts[k].p||[];
    if(!pts.length){SC.win[k]={n:0};sch=true;return;}const bm=pts.reduce((a,p)=>a+(p[0]/100-o)**2,0)/pts.length;
    const wm=pts.filter(p=>p[1]!=null);const bk=wm.length?wm.reduce((a,p)=>a+(p[1]-o)**2,0)/wm.length:null;
    const bmm=wm.length?wm.reduce((a,p)=>a+(p[0]/100-o)**2,0)/wm.length:null;
    SC.win[k]={n:pts.length,o,bm,bk,bmm,nm:wm.length,cal:pts.map(p=>[p[0]/100,p[1]])};sch=true;});
  if(sch){const ks=Object.keys(SC.win).sort();if(ks.length>400){ks.slice(0,ks.length-400).forEach(k=>{delete SC.win[k];delete SC.pts[k];});}save(LSK.sc,SC);}}
// ---------- exchanges ----------
function vsAdd(name,ts,px,q,buy){if(!px||!q)return;const t=Math.min(ts||now(),now());const sec=Math.floor(t);const st=VS[name];let a=st[sec];
  if(!a)st[sec]=a=[px,0,0,0];a[0]=px;if(buy)a[1]+=q;else a[2]+=q;a[3]+=q;const v=VSTAT[name];v.n++;v.last=now();v.ok=true;}
function addRaw(t,v){if(!t||!v)return;const rl=S.rawLast;if(rl&&t<=rl[0])return;S.rawLast=[t,v];S.rs[Math.floor(t)]=v;S.rawRecv=now();}
const pts_=s=>{const x=Date.parse(s);return isFinite(x)?x/1000:null;};
const WSDEF={
  coinbase:["wss://ws-feed.exchange.coinbase.com",{type:"subscribe",product_ids:["BTC-USD"],channels:["ticker","matches"]}],
  binance:["wss://data-stream.binance.vision/ws/btcusdt@aggTrade",null],
  kraken:["wss://ws.kraken.com/v2",{method:"subscribe",params:{channel:"trade",symbol:["BTC/USD"],snapshot:false}}],
  bitstamp:["wss://ws.bitstamp.net",{event:"bts:subscribe",data:{channel:"live_trades_btcusd"}}],
  bybit:["wss://stream.bybit.com/v5/public/spot",{op:"subscribe",args:["publicTrade.BTCUSDT"]}],
  okx:["wss://ws.okx.com/ws/v5/public",{op:"subscribe",args:[{channel:"trades",instId:"BTC-USDT"}]}]};
function parseV(name,d){const out=[];
  if(name==="coinbase"){if(d.type==="match"||d.type==="last_match")out.push([pts_(d.time),fnum(d.price),fnum(d.size),d.side==="sell"]);
    else if(d.type==="ticker"){const b=fnum(d.best_bid),a=fnum(d.best_ask);if(a&&b)addRaw(Math.min(pts_(d.time)||now(),now()),(a+b)/2);}}
  else if(name==="binance"){if(d.e==="aggTrade")out.push([(d.T||0)/1000,fnum(d.p),fnum(d.q),!d.m]);}
  else if(name==="kraken"){if(d.channel==="trade"&&d.type==="update")(d.data||[]).forEach(x=>out.push([pts_(x.timestamp),fnum(x.price),fnum(x.qty),x.side==="buy"]));}
  else if(name==="bitstamp"){if(d.event==="trade"){const x=d.data||{};out.push([(fnum(x.microtimestamp)||0)/1e6,fnum(x.price),fnum(x.amount),x.type===0]);}}
  else if(name==="bybit"){if(String(d.topic||"").startsWith("publicTrade"))(d.data||[]).forEach(x=>out.push([(x.T||0)/1000,fnum(x.p),fnum(x.v),x.S==="Buy"]));}
  else if(name==="okx"){if((d.arg||{}).channel==="trades")(d.data||[]).forEach(x=>out.push([(fnum(x.ts)||0)/1000,fnum(x.px),fnum(x.sz),x.side==="buy"]));}
  return out;}
function openWS(name,back){back=back||1;const [url,sub]=WSDEF[name];let ws,ping;
  try{ws=new WebSocket(url);}catch(e){setTimeout(()=>openWS(name,Math.min(60,back*2)),back*1000);return;}
  ws.onopen=()=>{back=1;if(sub)ws.send(JSON.stringify(sub));if(name==="bybit"||name==="okx")ping=setInterval(()=>{try{ws.send(name==="bybit"?'{"op":"ping"}':"ping");}catch(e){}},20000);};
  ws.onmessage=ev=>{if(typeof ev.data!=="string"||ev.data==="pong")return;let d;try{d=JSON.parse(ev.data);}catch(e){return;}if(!d||typeof d!=="object")return;
    for(const [ts,px,q,buy] of parseV(name,d))vsAdd(name,ts,px,q,buy);};
  ws.onclose=()=>{clearInterval(ping);VSTAT[name].ok=false;setTimeout(()=>openWS(name,Math.min(60,back*2)),back*1000);};
  ws.onerror=()=>{try{ws.close();}catch(e){}};}
async function cbRestFallback(){if(now()-S.rawRecv<=3)return;try{const r=await fetch("https://api.exchange.coinbase.com/products/BTC-USD/ticker",{cache:"no-store"});const d=await r.json();
  const b=fnum(d.bid),a=fnum(d.ask);if(a&&b)addRaw(Math.min(pts_(d.time)||now(),now()),(a+b)/2);}catch(e){}}
function pruneVS(){const lim=Math.floor(now())-1500;VN.forEach(n=>{const st=VS[n];for(const k in st)if(+k<lim)delete st[k];});
  for(const k in S.rs)if(+k<lim)delete S.rs[k];}
// ---------- regime (E) + slow vol reference: Coinbase public candles ----------
const ema=(v,n)=>{const k=2/(n+1);const o=[v[0]];for(let i=1;i<v.length;i++)o.push(v[i]*k+o[i-1]*(1-k));return o;};
async function regimeOnce(){try{const g=async gr=>{const r=await fetch("https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity="+gr,{cache:"no-store"});
      const a=await r.json();return a.map(x=>[x[0],x[3],x[2],x[1],x[4],x[5]]).sort((p,q)=>p[0]-q[0]);};
    const [h1,k5]=await Promise.all([g(3600),g(300)]);
    const b4={};h1.forEach(r=>{const k=Math.floor(r[0]/14400);const o=b4[k];if(!o)b4[k]=[k*14400,r[1],r[2],r[3],r[4],r[5]];else{o[2]=Math.max(o[2],r[2]);o[3]=Math.min(o[3],r[3]);o[4]=r[4];o[5]+=r[5];}});
    const k4=Object.values(b4).sort((p,q)=>p[0]-q[0]);const price=k5[k5.length-1][4];const e=ema(k4.map(r=>r[4]),20);
    const rising=e[e.length-1]>e[e.length-2];const trend=(price>e[e.length-1]&&rising)?1:((price<e[e.length-1]&&!rising)?-1:0);
    const d0=new Date();d0.setUTCHours(0,0,0,0);const day0=d0.getTime()/1000;let rows=k5.filter(r=>r[0]>=day0);if(!rows.length)rows=k5.slice(-12);
    const vv=rows.reduce((a,r)=>a+r[5],0);const vwap=vv?rows.reduce((a,r)=>a+(r[2]+r[3]+r[4])/3*r[5],0)/vv:price;const vpos=clamp((price-vwap)/(0.0015*price),-1,1);
    const t=now();const l30=k5.filter(r=>r[0]>=t-1800);const hi=Math.max(price,...l30.map(r=>r[2])),lo=Math.min(price,...l30.map(r=>r[3]));const rng=hi-lo;
    const s60=slope(histSince(t-60));let pull=0,tag="no pullback / zone tap";
    if(rng>0){const pos=(price-lo)/rng;if(trend>=0&&pos<=0.25&&s60>0){pull=1;tag="demand-zone tap (bouncing off 30m low)";}else if(trend>0&&pos<=0.6&&s60>0){pull=0.6;tag="30m pullback being bought";}
      else if(trend<=0&&pos>=0.75&&s60<0){pull=-1;tag="supply tap (rejecting 30m high)";}else if(trend<0&&pos>=0.4&&s60<0){pull=-0.6;tag="30m bounce being sold";}}
    const score=0.5*trend+0.3*vpos+0.2*pull;const rets=[];for(let i=1;i<k5.length;i++)if(k5[i-1][4]>0)rets.push(Math.log(k5[i][4]/k5[i-1][4]));
    const sd=v=>{if(v.length<6)return null;const m=v.reduce((a,b)=>a+b,0)/v.length;return Math.sqrt(v.reduce((a,z)=>a+(z-m)**2,0)/(v.length-1));};
    const vs=[sd(rets.slice(-288)),sd(rets.slice(-12))].filter(v=>v);if(vs.length)S.volRef=Math.sqrt(vs.reduce((a,v)=>a+v*v,0)/vs.length)/Math.sqrt(5);
    const tt={1:"4H UP (above rising 20EMA)","-1":"4H DOWN (below falling 20EMA)",0:"4H mixed"}[trend];
    S.regime={score,detail:tt+"; "+(price>=vwap?"above":"below")+" VWAP; "+tag};}catch(e){}}
// ---------- history helpers ----------
function histSince(t0){const h=S.hist,o=[];for(let i=h.length-1;i>=0;i--){if(h[i][0]<t0)break;o.push(h[i]);}return o.reverse();}
function slope(p){const n=p.length;if(n<3)return 0;const t0=p[0][0];let mx=0,my=0;p.forEach(q=>{mx+=q[0]-t0;my+=q[1];});mx/=n;my/=n;let sxx=0,sxy=0;
  p.forEach(q=>{const a=q[0]-t0-mx;sxx+=a*a;sxy+=a*(q[1]-my);});return sxx>0?sxy/sxx:0;}
function perSec(rs,s0,s1){let cur=null;for(let k=s0-1;k>=s0-180;k--){if(rs[k]!=null){cur=rs[k];break;}}const o={};for(let s=s0;s<=s1;s++){if(rs[s]!=null)cur=rs[s];if(cur!=null)o[s]=cur;}return o;}
function rawState(){const rl=S.rawLast,h=S.hist.length?S.hist[S.hist.length-1]:null;if(!rl||!h)return null;const tl=Math.floor(h[0]);
  if(S.basisSec!==tl){const ps=perSec(S.rs,tl-59,tl);const v=Object.values(ps);if(v.length>=40){const b=h[1]-v.reduce((a,x)=>a+x,0)/v.length;S.basisN=(S.basisN||0)+1;const al=Math.max(0.015,1/S.basisN);S.basis=S.basis==null?b:(1-al)*S.basis+al*b;S.basisSec=tl;}}
  if(S.basis==null)return null;return {raw:rl[1]+S.basis,basis:S.basis,t:rl[0]};}
// ---------- volatility ----------
function sigmaSlow(t){const mc={};S.hist.forEach(p=>{mc[Math.floor(p[0]/60)]=p[1];});const cur=Math.floor(t/60);
  const ks=Object.keys(mc).map(Number).filter(k=>k>=cur-75&&k<cur).sort((a,b)=>a-b);const r=[];for(let i=1;i<ks.length;i++)if(ks[i]-ks[i-1]===1&&mc[ks[i-1]]>0)r.push(Math.log(mc[ks[i]]/mc[ks[i-1]]));
  const sd=v=>{if(v.length<5)return null;const m=v.reduce((a,b)=>a+b,0)/v.length;return Math.sqrt(v.reduce((a,z)=>a+(z-m)**2,0)/(v.length-1));};
  const vals=[sd(r.slice(-60)),sd(r.slice(-15))].filter(v=>v);const s1m=vals.length?Math.sqrt(vals.reduce((a,v)=>a+v*v,0)/vals.length):0.0004;
  return Math.max(s1m,CFG.sigma_floor_bps_1m/1e4,S.volRef||0);}
function volFast(t){const ks=Object.keys(S.rs);if(!ks.length)return [null,0];const s1=Math.floor(t)-1;let mx=-1;for(const k of ks)if(+k>mx)mx=+k;if(s1-mx>5)return [null,0];
  const w=CFG.vol_window_s;const ps=perSec(S.rs,s1-w,s1);const lam=Math.pow(0.5,1/Math.max(1,CFG.vol_halflife_s));let num=0,den=0,n=0;
  for(let b=s1-w+1;b<=s1;b++){const a=b-1;if(ps[a]!=null&&ps[b]!=null&&ps[a]>0){const r=Math.log(ps[b]/ps[a]);const wt=Math.pow(lam,s1-b);num+=wt*r*r;den+=wt;n++;}}
  if(n<20||den<=0)return [null,n];return [Math.sqrt(num/den*60),n];}
function sigma(t,price){const sec=Math.floor(t);let s1m;if(S.sigCache&&S.sigCache[0]===sec)s1m=S.sigCache[1];else{const slow=sigmaSlow(t);const [fast,n]=volFast(t);
    const floor=Math.max(CFG.sigma_floor_bps_1m/1e4,CFG.vol_floor_frac*slow);s1m=fast!=null?Math.max(fast,floor):slow;
    S.vol={fast_bps_1m:fast!=null?+(fast*1e4).toFixed(2):null,slow_bps_1m:+(slow*1e4).toFixed(2),floor_bps_1m:+(floor*1e4).toFixed(2),used_bps_1m:+(s1m*1e4).toFixed(2),n_returns:n,floored:fast!=null&&fast<floor};
    S.sigCache=[sec,s1m];}
  return [s1m,s1m*price/Math.sqrt(60)];}
function activity(t){if(S.actCache&&S.actCache[0]===Math.floor(t))return S.actCache[1];const h=histSince(t-1800);let r=1;
  if(h.length>=300){const dif=[];for(let i=1;i<h.length;i++)dif.push(Math.abs(h[i][1]-h[i-1][1]));const rec=dif.slice(-60);const ma=dif.reduce((a,b)=>a+b,0)/dif.length;if(ma>0)r=(rec.reduce((a,b)=>a+b,0)/rec.length)/ma;}
  S.actCache=[Math.floor(t),r];return r;}
// ---------- settlement lock (A) ----------
function settleLock(t,mk,braw,sig){const K=mk.strike,C=mk.close,W0=Math.floor(C)-60;const hl=S.hist.length?S.hist[S.hist.length-1]:null;const err2=CFG.raw_est_err_usd**2;
  const tl=hl?Math.floor(hl[0]):Math.floor(t);
  if(tl<W0||!hl){const tau=Math.max(0,W0-t);const sd=Math.sqrt(sig*sig*tau+sig*sig*20.5+err2);return {phase:"PROJECTING",locked_pct:0,k:0,r:60,obs_avg:null,req_avg:K,p_lock:1-ncdf((K-braw)/sd),mean:braw,sd,starts_in:Math.max(0,W0-t)};}
  const k=Math.min(60,tl-W0+1),r=60-k,SL=hl[1];const rs=rawState();const pre=[];
  for(let s=tl-59;s<W0;s++)pre.push(s);let preV=[];if(pre.length){if(rs){const ps=perSec(S.rs,pre[0],pre[pre.length-1]);preV=pre.map(s=>(ps[s]!=null?ps[s]:rs.raw-rs.basis)+rs.basis);}else preV=pre.map(()=>SL);}
  const obs=60*SL-preV.reduce((a,b)=>a+b,0);const oa=obs/k;
  if(r<=0)return {phase:"LOCKED",locked_pct:100,k:60,r:0,obs_avg:SL,req_avg:null,p_lock:SL>=K?1:0,mean:SL,sd:0,starts_in:0};
  const req=(60*K-obs)/r;const sdr=Math.sqrt(sig*sig*r/3+err2*0.25);
  return {phase:"AVERAGING",locked_pct:100*k/60,k,r,obs_avg:oa,req_avg:req,p_lock:1-ncdf((req-braw)/sdr),mean:(obs+r*braw)/60,sd:sdr*r/60,starts_in:0};}
// ---------- move confirm (confirm.py) ----------
function pxAt(st,sec,stale){for(let s=sec;s>=sec-stale;s--){const a=st[s];if(a)return [a[0],sec-s];}return [null,null];}
function sideSum(st,s0,s1,j){let t=0;for(let s=s0+1;s<=s1;s++){const a=st[s];if(a&&a[j]!=null)t+=a[j];}return t;}
function hasTaker(st,s0,s1){for(let s=s1;s>s0;s--){const a=st[s];if(a)return a[1]!=null;}return false;}
function normV(st,t,H,j){const Wn=CFG.cf_vol_norm_s,base=t-Wn-H;const pre=[0];for(let s=base+1;s<=t;s++){const a=st[s];pre.push(pre[pre.length-1]+(a&&a[j]!=null?a[j]:0));}
  const v=[];for(let e=t-Wn;e<=t;e+=10){const i1=e-base,i0=e-H-base;if(i0>=0)v.push(pre[i1]-pre[i0]);}return median(v)||0;}
function baseSigma(st,t,H,Wn){Wn=Wn||900;let last=null;for(let s=t-Wn-H-30;s<=t-Wn-H;s++){const a=st[s];if(a)last=a[0];}let n=0,ss=0;
  for(let s=t-Wn-H+1;s<=t-H;s++){const a=st[s];const p=a?a[0]:last;if(p!=null&&last!=null){const d=p-last;ss+=d*d;n++;}last=p;}return n>=120?Math.sqrt(ss/n):null;}
function confirm(t,sigS){const H=CFG.cf_horizon_s,stale=CFG.cf_px_stale_s;const ref=VS.coinbase;const bsig=baseSigma(ref,t,H);const su=bsig!=null?bsig:Math.max(sigS||0,0);
  const thr=Math.max(CFG.cf_thr_min_usd,CFG.cf_thr_k*su*Math.sqrt(H));const ven={};
  VN.forEach(n=>{const st=VS[n];if(!Object.keys(st).length)return;const [p1,a1]=pxAt(st,t,stale),[p0]=pxAt(st,t-H,stale);
    if(p1==null||p0==null){ven[n]={move:null,dir:null,age_s:a1};return;}const m=p1-p0;ven[n]={move:Math.round(m*100)/100,dir:m>=thr?1:(m<=-thr?-1:0),age_s:a1,px:p1};});
  const moves=Object.values(ven).filter(v=>v.move!=null).map(v=>v.move);const avail=moves.length;const up=Object.values(ven).filter(v=>v.dir===1).length,dn=Object.values(ven).filter(v=>v.dir===-1).length;
  let cons=0,agree=Math.max(up,dn);if(up>=CFG.cf_min_venues&&up>dn){cons=1;agree=up;}else if(dn>=CFG.cf_min_venues&&dn>up){cons=-1;agree=dn;}
  const conf=cons&&avail?agree/avail:0;const move=cons?median(Object.values(ven).filter(v=>v.dir===cons).map(v=>v.move)):(moves.length?median(moves):0);
  const j=(cons>0||(cons===0&&(move||0)>=0))?1:2;let vsum=0,nsum=0;const warm=[],vp={};
  VN.forEach(n=>{const st=VS[n];if(!ven[n]||ven[n].move==null||!hasTaker(st,t-60,t))return;let any=false;for(let s=t-CFG.cf_vol_norm_s-H;s<t-CFG.cf_vol_norm_s+60;s++)if(st[s]){any=true;break;}
    if(!any){warm.push(n);return;}const v=sideSum(st,t-H,t,j),nr=normV(st,t,H,j);vp[n]=[v,nr];vsum+=v;nsum+=nr;});
  const ratio=nsum>0?vsum/nsum:((warm.length&&!Object.keys(vp).length)?1:(vsum>0?1:0));
  const vf=CFG.cf_vol_floor+(1-CFG.cf_vol_floor)*smooth((ratio-CFG.cf_vol_lo)/Math.max(1e-9,CFG.cf_vol_hi-CFG.cf_vol_lo));
  const label=!cons?"UNCONFIRMED":vf>=0.75?"CONFIRMED STRONG":"CONFIRMED LIGHT";const fs=CFG.cf_flow_s;let B=0,Sx=0,N=0;
  VN.forEach(n=>{const st=VS[n];if(!hasTaker(st,t-60,t))return;B+=sideSum(st,t-fs,t,1);Sx+=sideSum(st,t-fs,t,2);if(!warm.includes(n))N+=normV(st,t,fs,3);});
  const imb=B+Sx>0?(B-Sx)/(B+Sx):0,inten=N>0?(B+Sx)/N:(B+Sx>0?1:0);
  return {H,thr_usd:+thr.toFixed(2),base_sig_usd_s:+su.toFixed(3),venues:ven,avail,agree,up,down:dn,dir:cons,conf:+conf.toFixed(3),move_usd:+(move||0).toFixed(2),
    vol_ratio:+ratio.toFixed(3),vol_factor:+vf.toFixed(3),vol_warming:warm,label,strength:+(conf*vf).toFixed(3),flow_imb:+imb.toFixed(3),flow_intensity:+inten.toFixed(3),flow_buy:+B.toFixed(3),flow_sell:+Sx.toFixed(3)};}
// ---------- strike-cross warning (crosswarn.py) ----------
class Cons{constructor(){this.cons={};this.diff={};this.dsum={};this.dn={};VN.forEach(v=>{this.diff[v]={};this.dsum[v]=0;this.dn[v]=0;});this.last=null;}
  step(sec){const cb=Object.keys(VS.coinbase).length?pxAt(VS.coinbase,sec,30)[0]:null;const vals={};
    VN.forEach(v=>{const st=VS[v];const p=pxAt(st,sec,30)[0];if(p==null)return;vals[v]=p;if(cb!=null&&v!=="coinbase"){const d=this.diff[v];d[sec]=p-cb;this.dsum[v]+=p-cb;this.dn[v]++;
      const old=d[sec-600];if(old!==undefined){delete d[sec-600];this.dsum[v]-=old;this.dn[v]--;}}});
    const adj=Object.entries(vals).map(([v,p])=>p-((v!=="coinbase"&&this.dn[v]>20)?this.dsum[v]/this.dn[v]:0));
    if(adj.length){this.last=median(adj);}else if(this.last==null)return null;this.cons[sec]=this.last;
    const ks=Object.keys(this.cons);if(ks.length>400)ks.forEach(k=>{if(+k<sec-300)delete this.cons[k];});return this.last;}}
const slope1=xs=>{const n=xs.length;if(n<3)return 0;const mx=(n-1)/2,my=xs.reduce((a,b)=>a+b,0)/n;let sxx=0,sxy=0;xs.forEach((v,i)=>{sxx+=(i-mx)**2;sxy+=(i-mx)*(v-my);});return sxx?sxy/sxx:0;};
const newMem=()=>({side:0,level:0,low_since:null,last_same:null,crossed_t:null,crossed_dir:0});
function trackSide(t,x,m){const db=CFG.cw_db_usd;let side=m.side,fl=false;
  if(side===0){if(Math.abs(x)>=db){side=m.side=x>0?1:-1;m.last_same=t;}}
  else{if(side*x>0)m.last_same=t;if(side*x<=-db){m.crossed_t=(m.last_same||t)+1;m.crossed_dir=-side;side=m.side=-side;m.last_same=t;m.level=0;m.low_since=null;fl=true;}}
  return [side,fl];}
function cwCore(t,K,aOff,ta,sp,sigS,cf,side){const lag=CFG.cw_lag_s,n0=t-130;const arr=[];for(let s=n0;s<=t;s++){if(sp[s]==null)return null;arr.push(sp[s]);}
  const pre=[0];arr.forEach(v=>pre.push(pre[pre.length-1]+v));const ix=s=>s-n0;const s0=arr[arr.length-1];const V=CFG.cw_vel_s;
  const v15=slope1(arr.slice(-V)),vOld=slope1(arr.slice(-2*V,-V)),acc=v15-vOld;let veff=CFG.cw_lam*(v15+CFG.cw_ka*acc);
  if(cf&&cf.dir)veff+=CFG.cw_kc*cf.dir*(cf.strength||0)*Math.abs(cf.move_usd||0)/Math.max(1,cf.H||90);const vcap=CFG.cw_vcap*sigS;veff=clamp(veff,-vcap,vcap);
  const cap=CFG.cw_drift_cap_s;const ea=Math.min(ta-lag,t);if(ea-59<n0)return null;const corr=aOff-(pre[ix(ea)+1]-pre[ix(ea-59)])/60;
  const sk=CFG.cw_sig_k*sigS,e0=CFG.cw_e0**2;let eta=null,ek=null,p30=0,p60=0,A30=null,A60=null,Fm=0;
  for(let tau=1;tau<=60;tau++){const e=t+tau-lag;let m;if(e<=t)m=(pre[ix(e)+1]-pre[ix(e-59)])/60;else{const mf=e-t;Fm+=Math.min(mf,cap);const known=pre[ix(t)+1]-pre[ix(e-59)];m=(known+mf*s0+veff*Fm)/60;}
    const aexp=m+corr,d=side*(aexp-K),te=tau>lag?tau-lag:0;const sd=Math.sqrt(e0+sk*sk*te**3/3/3600);let p=d>0?erfc(d/(sd*1.41421356)):1;if(p>1)p=1;
    if(tau===30)A30=aexp;if(tau===60)A60=aexp;if(d<=0&&eta==null){eta=tau;ek="path";}if(eta==null&&p>=0.5){eta=tau;ek="prob";}if(tau<=30&&p>p30)p30=p;if(p>p60)p60=p;}
  if(p60<p30)p60=p30;return {p30,p60,eta,eta_kind:ek,spot:s0,corr,v15,acc,v_eff:veff,a30:A30,a60:A60,spot_minus_avg:s0+corr-aOff,spot_across:side*(s0+corr-K)<=0};}
function updLevel(t,x,side,c,m){const p30=c?c.p30:0,p60=c?c.p60:0,eta=c?c.eta:null,ek=c?c.eta_kind:null;
  const lvl=f=>{if(side*x<=0||(ek==="path"&&eta!=null&&eta<=CFG.cw_cross_eta_s))return 3;if(p30>=CFG.cw_warn_p30*f||p60>=CFG.cw_warn_p60*f)return 2;if(p30>=CFG.cw_watch_p30*f||p60>=CFG.cw_watch_p60*f)return 1;return 0;};
  const cand=lvl(1);let cur=m.level;if(cand>=cur){cur=cand;m.low_since=null;}else{if(lvl(CFG.cw_exit_frac)>=cur)m.low_since=null;else if(m.low_since==null)m.low_since=t;else if(t-m.low_since>=CFG.cw_hold_s){cur=Math.max(cand,cur-1);m.low_since=t;}}
  m.level=cur;return cur;}
const LV=["NONE","WATCH","WARNING","CROSSING"];
function assess(t,K,aOff,ta,sp,sigS,cf,m){const x=aOff-K;const [side,fl]=trackSide(t,x,m);
  const out={t,K,side,a_off:+aOff.toFixed(2),avg_minus_K:+x.toFixed(2),level:0,name:"NONE",flipped:fl,p30:0,p60:0,eta_s:null,eta_kind:null,dir:0,crossed_ago_s:m.crossed_t?t-m.crossed_t:null,crossed_dir:m.crossed_dir||0};
  if(side===0||Math.abs(x)>CFG.cw_zone_usd){m.level=0;m.low_since=null;return out;}out.dir=-side;const c=cwCore(t,K,aOff,ta,sp,sigS,cf,side);const lv=updLevel(t,x,side,c,m);
  out.level=lv;out.name=LV[lv];if(c)Object.assign(out,{p30:+c.p30.toFixed(4),p60:+c.p60.toFixed(4),eta_s:c.eta,eta_kind:c.eta_kind,spot:+c.spot.toFixed(2),spot_minus_avg:+c.spot_minus_avg.toFixed(2),
    v15:+c.v15.toFixed(3),corr:+c.corr.toFixed(2),spot_across:c.spot_across});return out;}
const CW={cons:null,mem:newMem(),tk:null,last:null,res:null,resSec:null};
function crossCompute(t,mk,P,bt,sig,cf){const sec=Math.floor(t);if(CW.resSec===sec&&CW.tk===mk.ticker&&CW.res)return CW.res;
  try{if(CW.tk!==mk.ticker){CW.tk=mk.ticker;CW.mem=newMem();CW.res=null;}if(!CW.cons)CW.cons=new Cons();const s0=(CW.last==null||sec-CW.last>120)?sec-135:CW.last+1;
    for(let s=s0;s<=sec;s++)CW.cons.step(s);CW.last=sec;const res=assess(sec,mk.strike,P,Math.min(Math.floor(bt),sec),CW.cons.cons,sig,cf,CW.mem);
    res.strike=mk.strike;res.spot_adj=res.spot!=null?+(res.spot+res.corr).toFixed(2):null;res.spot_k=res.spot_adj!=null?+(res.spot_adj-mk.strike).toFixed(2):null;
    res.stale=(t-bt)>CFG.stale_after_s;res.warm=res.spot==null&&res.side!==0&&Math.abs(res.avg_minus_K)<=CFG.cw_zone_usd;const sg=[];
    if(cf&&cf.dir)sg.push("confirmed "+(cf.dir>0?"up":"down")+" "+(cf.label==="CONFIRMED STRONG"?"STRONG":"LIGHT")+" move ("+cf.agree+"/"+cf.avail+" venues, "+(cf.move_usd>=0?"+":"")+Math.round(cf.move_usd)+" USD/"+cf.H+"s)");
    if(res.spot_across)sg.push("spot already across the strike");res.signals=sg;CW.res=res;CW.resSec=sec;return res;}catch(e){console.warn("crosswarn",e);return null;}}
// ---------- model (engine.py compute(), "current" A-F) ----------
function compute(t,mk){const P=S.hist.length?S.hist[S.hist.length-1][1]:null,bt=S.bt;if(P==null)return null;const K=mk.strike,C=mk.close,T=Math.max(0,C-t);
  const [s1m,sig]=sigma(t,P);const rs=rawState();const braw=rs?rs.raw:P;const LK=settleLock(t,mk,braw,sig);const pA=clamp(LK.p_lock,1e-6,1-1e-6);
  const mean=LK.mean,sd=Math.max(LK.sd,0.01);const A=(pA-0.5)*100,unc=4*pA*(1-pA),d=braw-K;
  let pc;if(T<=0)pc=0;else if(LK.phase==="PROJECTING")pc=Math.min(1,2*ncdf(-Math.abs(d)/(sig*Math.sqrt(T))));else pc=sd>0.01?Math.min(1,2*ncdf(-Math.abs(mean-K)/sd)):0;
  let B=-A*CFG.cross_damp*pc;const cf=confirm(Math.floor(t),sig/Math.sqrt(1));
  const fe=clamp((cf.flow_imb||0)*Math.min(1,cf.flow_intensity||0),-1,1);const flow={edge:fe,side:fe>0.05?"BUYERS":fe<-0.05?"SELLERS":"BALANCED",strength:Math.round(100*Math.min(1,Math.abs(fe)/0.5))};
  const cRaw=clamp(CFG.flow_max_pts*fe/0.5,-CFG.flow_max_pts,CFG.flow_max_pts);let Cc=cRaw*unc;
  const p5=histSince(t-300);const sl=p5.length>=20?slope(p5):0;const per=CFG.momentum_persistence;const shift=LK.phase==="PROJECTING"?sl*Math.min(T,300)*per:sl*per*(LK.r/2)*(LK.r/60);
  const dRaw=clamp((ncdf((mean+shift-K)/sd)-pA)*100,-CFG.momentum_cap_pts,CFG.momentum_cap_pts);const m1=sig*Math.sqrt(60);const sDist=m1>0?clamp(Math.abs(d)/m1,0,1):1;
  const act=activity(t),sAct=clamp(act,0,1);let D=clamp(dRaw*sDist*sAct,-CFG.momentum_cap_pts,CFG.momentum_cap_pts);
  const eRaw=clamp(CFG.regime_cap_pts*(S.regime.score||0),-CFG.regime_cap_pts,CFG.regime_cap_pts);let E=eRaw*unc;
  let rev=false,revD="",fRaw=0;const win=histSince(t-90);const s60=sig*Math.sqrt(60);const dS=P-K;
  if(win.length>=10&&T>0){const side=dS>=0?1:-1;const ds=win.map(p=>p[1]-K);const same=ds.map(z=>z*side).filter(z=>z>0);const peak=same.length?Math.max(...same):0;const snap=peak-Math.abs(dS);
    const crossed=ds.slice(-20).some(z=>(z>=0)!==(dS>=0));
    if(peak>0&&snap>=Math.max(CFG.rev_sigma*s60/4,CFG.rev_frac*peak)&&snap>=CFG.rev_min_usd){rev=true;revD="60s-avg snapped back "+snap.toFixed(0)+" USD toward strike in 90s (was "+peak.toFixed(0)+" away)";fRaw=-side*Math.min(CFG.reversal_max_pts,8*snap/Math.max(s60,1e-9));}
    else if(crossed){rev=true;revD="60s-avg crossed the strike in the last ~20s";fRaw=-side*2;}}
  let F=fRaw*Math.max(unc,0.3);const near=Math.abs(d)<=m1;const base=pA*100+B+Cc+E+F;if(near)D=clamp(D,Math.min(0,40-base),Math.max(0,60-base));
  const late=T<=CFG.late_window_s;let mode="FULL MODEL (A-F)";
  if(late){const w=T<=60?0:CFG.late_residual_frac*(T-60)/(CFG.late_window_s-60);const tot=(B+Cc+D+E+F)*w;const capd=clamp(tot,-CFG.late_residual_max_pts,CFG.late_residual_max_pts);const k=tot?capd/tot:0;
    [B,Cc,D,E,F]=[B,Cc,D,E,F].map(v=>tot?v*w*k:0);mode="LATE-WINDOW: settlement lock drives P (residual "+Math.round(w*100)+"% of B-F, cap "+CFG.late_residual_max_pts+" pts)";}
  const pUp=clamp(pA*100+B+Cc+D+E+F,1,99);const pYes=mk.yes_above?pUp:100-pUp;const pLockYes=mk.yes_above?pA*100:100-pA*100;
  const pAt=h=>{if(h>=T)return pYes;const sdh=sig*Math.sqrt(h);const dr=sl*Math.min(h,300)*per*sDist*sAct;const b_=ncdf((braw+dr-K)/Math.max(sdh,0.01));const u=4*b_*(1-b_);const v=clamp(b_*100+(cRaw+eRaw+fRaw)*u,1,99);return mk.yes_above?v:100-v;};
  const p1=pAt(60),p2=pAt(120),p5_=pAt(300),p10=pAt(600);const mid=K+sd*ninv(pUp/100);
  const rng={lo:mid-1.645*sd,mid,hi:mid+1.645*sd,lo50:mid-0.674*sd,hi50:mid+0.674*sd};
  const fresh=(t-bt)<=CFG.stale_after_s&&(t-S.marketT)<=30&&(t-S.rawRecv)<=10;const margin=Math.abs(pYes-50);let conf,why;
  if(!fresh){conf="LOW";why="data stale - BRTI, spot or Kalshi feed is late";}
  else if(rev){conf="LOW";why="reversal warning: "+revD;}
  else if(margin>=30&&pc<=0.25){conf="HIGH";why="BRTI "+Math.abs(d).toLocaleString("en-US",{maximumFractionDigits:0})+" USD "+(d>=0?"above":"below")+" strike with "+Math.floor(T/60)+"m"+String(Math.floor(T%60)).padStart(2,"0")+"s left; cross risk "+Math.round(pc*100)+"%";}
  else if(margin>=15&&pc<=CFG.cross_lock){conf="MEDIUM";why=Math.abs(d).toFixed(0)+" USD cushion, cross risk "+Math.round(pc*100)+"% - not locked in yet";}
  else{conf="LOW";why="too close to call: "+Math.abs(d).toFixed(0)+" USD from strike, cross risk "+Math.round(pc*100)+"%";}
  const cone=[];if(T>0){const n=36;for(let i=0;i<=n;i++){const tau=T*i/n;let sdt;if(T>60&&tau<=T-60)sdt=sig*Math.sqrt(tau);else if(T>60){const a=sig*Math.sqrt(T-60);sdt=a+(sd-a)*(tau-(T-60))/60;}else sdt=sd*Math.pow(tau/T,1.5);
    const mt=P+(mid-P)*(tau/T);cone.push({t:t+tau,mid:mt,lo50:mt-0.674*sdt,hi50:mt+0.674*sdt,lo90:mt-1.645*sdt,hi90:mt+1.645*sdt});}}
  const pts=[];[["+1m",60,p1],["+2m",120,p2],["+5m",300,p5_],["+10m",600,p10],["SETTLE",T,pYes]].forEach(([lab,h,pv])=>{if(h<T||lab==="SETTLE"){const hh=Math.min(h,T);pts.push({label:lab,t:t+hh,price:P+(mid-P)*(T>0?hh/T:1),p:Math.round(pv)});}});
  const CX=crossCompute(t,mk,P,bt,sig,cf);const projSide=pUp>=50?1:-1;const cs=cf.dir?(cf.dir===projSide?1:-1)*cf.strength:0;
  const ya=mk.yes_ask,na=mk.no_ask;
  return {ts:t,P,bt,K,T,s1m,sig,d,braw,basis:rs?rs.basis:null,LK:{...LK,p_lock_yes:pLockYes},inputs:{A,B,C:Cc,D,E,F},mode,late,
    input_detail:{A:LK.phase.toLowerCase()+": settle est "+mean.toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2})+", sd "+sd.toFixed(1)+" -> P(UP) "+(pA*100).toFixed(1)+"%",
      B:"P(cross) "+Math.round(pc*100)+"% damps core by "+Math.abs(B).toFixed(1)+" pts",C:flow.side+" exchange taker flow "+(fe>=0?"+":"")+fe.toFixed(2)+" (30s, "+cf.avail+" venues)",
      D:"5m slope "+(sl*60>=0?"+":"")+(sl*60).toFixed(1)+"/min x dist "+sDist.toFixed(2)+" x act "+sAct.toFixed(2)+(near?" [near-strike 60/40 guard]":""),E:S.regime.detail||"",F:revD||"no snap-back toward strike"},
    p_up:pUp,p_yes:pYes,p_1m:p1,p_2m:p2,p_5m:p5_,p_10m:p10,p_cross:pc,range:rng,confidence:conf,conf_reason:why,reversal:rev,rev_detail:revD,fresh,cone,points:pts,flow,
    edge_yes:ya?pYes-ya*100:null,edge_no:na?(100-pYes)-na*100:null,confirm:cf,cone_strength:+cs.toFixed(3),cross:CX,activity:act};}
// ---------- events, paper trades, calls (engine.py decide()) ----------
function addEvent(t,tk,kind,side,price,p,reason){const a=EVS[tk]||(EVS[tk]=[]);a.push({ts:t,kind,side,price,p_yes:p,reason});
  const ks=Object.keys(EVS).sort();if(ks.length>8)ks.slice(0,ks.length-8).forEach(k=>delete EVS[k]);save(LSK.ev,EVS);}
// multi-trade (Dec 14, 2026): a window can hold several paper trades; openTrade = the OPEN one, else the latest (closed) one.
const winTrades=tk=>TR.filter(x=>x.ticker===tk);
const openTrade=tk=>{const a=winTrades(tk);const o=a.filter(x=>x.status==="open");return o.length?o[o.length-1]:(a.length?a[a.length-1]:null);};
function paperEntry(t,mk,side,pSide,ask,edge,M,flip){if(TR.some(x=>x.ticker===mk.ticker&&x.status==="open"))return false;const fee=kfee(ask);const prev=winTrades(mk.ticker);
  TR.push({id:TR.length+1,ticker:mk.ticker,side,qty:1,entry_ts:t,entry_price:ask,entry_fee:fee,p_entry:pSide,edge,exit_ts:null,exit_price:null,exit_fee:null,exit_reason:null,result:null,settle_price:null,pnl:null,closed_ts:null,status:"open",close:mk.close});
  if(TR.length>2000)TR.splice(0,TR.length-2000);save(LSK.tr,TR);const bid=side==="YES"?mk.yes_bid:mk.no_bid;
  addEvent(t,mk.ticker,"ENTRY",side,M.P,W.lastP,"PAPER buy 1 "+side+" @ "+Math.round(ask*100)+"c (fee "+(fee*100).toFixed(2)+"c), edge "+(edge>=0?"+":"")+edge.toFixed(1)+" pts > required "+(requiredEdge(ask,bid)||0).toFixed(1)+" (demo-book quote)"+(flip?" [FLIP "+flip+"]":(prev.length?" [re-entry #"+(prev.length+1)+" this window: "+(prev[prev.length-1].side!==side?"flip from":"same side as")+" "+prev[prev.length-1].side+"]":"")));
  W.last_add_ts=null;return true;}
function paperExit(t,mk,reason,M){const x=openTrade(mk.ticker);if(!x||x.status!=="open")return;const bid=(x.side==="YES"?mk.yes_bid:mk.no_bid)||0;const xf=kfee(bid);const pnl=(bid-x.entry_price-x.entry_fee-xf)*x.qty;
  Object.assign(x,{exit_ts:t,exit_price:bid,exit_fee:xf,exit_reason:reason,pnl,closed_ts:t,status:"exited"});save(LSK.tr,TR);
  W.last_exit_ts=t;
  addEvent(t,mk.ticker,"PAPER_EXIT",x.side,M.P,W.lastP,"PAPER sell "+(x.qty||1)+" "+x.side+" @ "+Math.round(bid*100)+"c, P&L "+(pnl>=0?"+":"")+pnl.toFixed(2)+" USD ("+reason+")");}
function startWindow(mk){const tk=mk.ticker;W.ticker=tk;W.call=null;W.lastVetoKey=null;W.vetoPend=null;
  const adds=(EVS[tk]||[]).filter(e=>e.kind==="ADD");W.last_add_ts=adds.length?adds[adds.length-1].ts:null;W.smart_hold_key=null;W.smart_hold_t=0;
  const ev=(EVS[tk]||[]).filter(e=>e.kind==="CALL"||e.kind==="EXIT");if(ev.length&&ev[ev.length-1].kind==="CALL"){const e=ev[ev.length-1];W.call={side:e.side,p_entry:e.side==="YES"?e.p_yes:100-e.p_yes,t:e.ts};}
  const wt=winTrades(tk);const lt=wt.length?wt[wt.length-1]:null;if(lt&&W.last_add_ts!=null&&W.last_add_ts<lt.entry_ts)W.last_add_ts=null;
  const lx=wt.filter(x=>x.exit_ts).map(x=>x.exit_ts);W.last_exit_ts=lx.length?Math.max(...lx):null;W.flips={};
  (EVS[tk]||[]).filter(e=>e.kind==="FLIP"&&/bought/.test(e.reason||"")).forEach(e=>{const d=String(e.reason).split(" ")[1].replace(":","");W.flips[d]=(W.flips[d]||0)+1;});
  RIB[tk]=(load(LSK.rib,{})[tk])||[];CW.tk=null;if(!SC.pts[tk])SC.pts[tk]={close:mk.close,p:[]};}
function maybeAdd(t,mk,call,M,tr){
  // ADD-ON (paper): add 1 contract to the OPEN same-side position when it is winning and P(side)/edge have strengthened.
  // One row per ticker: qty, entry_price (weighted avg) and entry_fee (weighted avg per contract) are updated in place; exit/settlement P&L multiply by qty.
  if(!CFG.addon||tr.status!=="open"||call.side!==tr.side||(tr.qty||1)>=CFG.addon_cap)return;
  if(t-(W.last_add_ts!=null?W.last_add_ts:tr.entry_ts)<CFG.addon_gap_s)return;
  if(Math.floor(M.T)<CFG.addon_min_secs||M.p_cross>CFG.addon_pc_max||M.reversal||!M.fresh)return;
  const ask=tr.side==="YES"?mk.yes_ask:mk.no_ask,bid=tr.side==="YES"?mk.yes_bid:mk.no_bid;const req=requiredEdge(ask,bid);
  if(req==null||!ask||!(ask>0&&ask<1))return;
  const ps=tr.side==="YES"?M.p_yes:100-M.p_yes,edge=ps-ask*100;
  if(ps<CFG.addon_ps||edge<=req+CFG.addon_edge_extra||bid==null||bid<tr.entry_price-1e-9)return;
  const q=tr.qty||1,fee=kfee(ask);const newPx=(tr.entry_price*q+ask)/(q+1),newFee=(tr.entry_fee*q+fee)/(q+1);
  tr.qty=q+1;tr.entry_price=newPx;tr.entry_fee=newFee;save(LSK.tr,TR);W.last_add_ts=t;
  const sg=v=>(v>=0?"+":"")+v.toFixed(1);
  addEvent(t,mk.ticker,"ADD",tr.side,M.P,M.p_yes,"PAPER add 1 "+tr.side+" @ "+Math.round(ask*100)+"c (fee "+(fee*100).toFixed(2)+"c) -> "+(q+1)+" contracts, avg "+(newPx*100).toFixed(1)+"c; P("+tr.side+") "+ps.toFixed(0)+"%, edge "+sg(edge)+" > required "+req.toFixed(1)+" + "+CFG.addon_edge_extra);}
const projectedSide=pY=>pY>50?"YES":(pY<50?"NO":null);
function flipSignal(M,mk,side){const CX=M.cross||{};const sk=CX.spot_k;if(sk==null||CX.stale)return null;
  const wa=(side==="YES")===!!mk.yes_above;const spotAgainst=wa?sk<0:sk>0;const lvl=CX.level||0;
  const cwAgainst=lvl>=CFG.flip_cw_level&&(CX.dir||0)===(wa?-1:1);return spotAgainst&&cwAgainst?{spot_k:sk,level:lvl}:null;}
function decide(M,mk,t){const pY=M.p_yes,pc=M.p_cross,rev=M.reversal,cmin=CFG.call_min_prob;W.lastP=pY;const cand=pY>=cmin?"YES":(pY<=100-cmin?"NO":null);const sp=s=>s==="YES"?pY:100-pY;
  const proj=projectedSide(pY);
  const blocker=(s,entry)=>{if(!M.fresh)return "stale data";const relaxed=entry&&CFG.ev_entry&&proj===s;
    if(pc>CFG.cross_lock&&!relaxed)return "cross risk "+Math.round(pc*100)+"% > "+Math.round(CFG.cross_lock*100)+"% - calls locked";if(rev&&!relaxed)return "reversal warning ("+M.rev_detail+")";return null;};
  let call=W.call,veto=null,exited=false,exitedThisTick=false,flipDone=false;const prevSide=call?call.side:null;
  const warm=now()-T0<60||S.basis==null;
  const tOpenF=openTrade(mk.ticker);
  if(CFG.flip_enabled&&tOpenF&&tOpenF.status==="open"&&M.fresh){
    const held=tOpenF.side,opp=held==="YES"?"NO":"YES",kd=held+">"+opp;const fs=flipSignal(M,mk,held);W.flips=W.flips||{};
    if(fs&&(W.flips[kd]||0)<CFG.flip_max_per_direction){
      const why="FLIP "+kd+": spot "+(fs.spot_k>=0?"+":"")+fs.spot_k.toFixed(1)+" USD through the strike against "+held+", cross warning L"+fs.level+" against it";
      addEvent(t,mk.ticker,"EXIT",held,M.P,pY,why);exited=true;exitedThisTick=true;paperExit(t,mk,why,M);W.call=call=null;
      let bought=false,note="";const ask=opp==="YES"?mk.yes_ask:mk.no_ask,bid=opp==="YES"?mk.yes_bid:mk.no_bid;const req=requiredEdge(ask,bid);
      if(Math.floor(M.T)<CFG.flip_min_secs)note="not bought: "+Math.floor(M.T)+"s left < "+CFG.flip_min_secs+"s";
      else if(!ask||ask<=0||ask>=1||req==null)note="not bought: bad contract pricing";
      else{const edge=sp(opp)-ask*100;
        if(edge<=req)note="not bought: EV not positive (edge "+(edge>=0?"+":"")+edge.toFixed(1)+" <= required "+req.toFixed(1)+" at "+opp+" ask "+Math.round(ask*100)+"c)";
        else if(warm)note="not bought: warming up";
        else{bought=paperEntry(t,mk,opp,sp(opp),ask,edge,M,kd)===true;
          if(bought){W.flips[kd]=(W.flips[kd]||0)+1;W.call=call={side:opp,p_entry:sp(opp),t};addEvent(t,mk.ticker,"CALL",opp,M.P,pY,"LEAN "+opp+" (flip): P("+opp+") "+Math.round(sp(opp))+"%, cross "+Math.round(pc*100)+"%, conf "+M.confidence);}}}
      addEvent(t,mk.ticker,"FLIP",opp,M.P,pY,"FLIP "+kd+": sold "+held+"; "+(bought?"bought "+opp:note));flipDone=true;}}
  if(call&&!flipDone){const ps=sp(call.side);let why=null;if(rev)why="reversal warning: "+M.rev_detail;else if(ps<CFG.exit_side_below)why="P("+call.side+") "+Math.round(ps)+"% < "+CFG.exit_side_below+"%";
    else if(pc>=CFG.exit_cross&&ps<=call.p_entry-CFG.exit_fade_pts)why="P(cross) "+Math.round(pc*100)+"% >= 60% and P("+call.side+") faded "+Math.round(call.p_entry-ps)+" pts from entry";
    else if(cand&&cand!==call.side&&blocker(cand)==null)why="opposite flip to LEAN "+cand;
    const tOpen=openTrade(mk.ticker);
    if(why&&CFG.smart_exit&&tOpen&&tOpen.status==="open"){
      // SMART EXIT: an exit trigger fired - sell only if a real strike cross against the position is projected, otherwise HOLD.
      const CX=M.cross||{};const wa=(call.side==="YES")===!!mk.yes_above;const cwLvl=CX.level||0;
      const cwAgainst=cwLvl>=CFG.smart_cw_level&&(CX.dir||0)===(wa?-1:1);
      if(ps<CFG.smart_ps_below)why+=" | SMART: cross projected (P("+call.side+") "+ps.toFixed(0)+"% < "+CFG.smart_ps_below+"%)";
      else if(cwAgainst)why+=" | SMART: strike-cross warning level "+cwLvl+" against the position";
      else{const hk=why.split(" ")[0];
        if(W.smart_hold_key!==hk||t-(W.smart_hold_t||0)>=30){W.smart_hold_key=hk;W.smart_hold_t=t;
          addEvent(t,mk.ticker,"HOLD",call.side,M.P,pY,"SMART HOLD (no strike cross projected, P("+call.side+") "+ps.toFixed(0)+"% >= "+CFG.smart_ps_below+"%, cross warning L"+cwLvl+"): trigger was "+why);}
        why=null;}}
    if(why){addEvent(t,mk.ticker,"EXIT",call.side,M.P,pY,why);exited=true;exitedThisTick=true;paperExit(t,mk,why,M);W.call=call=null;}}
  if(!call&&!flipDone){if(cand){const b=blocker(cand,true);if(b)veto=b;else{W.call=call={side:cand,p_entry:sp(cand),t};addEvent(t,mk.ticker,"CALL",cand,M.P,pY,"LEAN "+cand+": P("+cand+") "+Math.round(sp(cand))+"%, cross "+Math.round(pc*100)+"%, conf "+M.confidence);}}
    else if(CFG.ev_entry&&proj&&M.fresh&&!(openTrade(mk.ticker)&&openTrade(mk.ticker).status==="open")){
      const ask_=proj==="YES"?mk.yes_ask:mk.no_ask,bid_=proj==="YES"?mk.yes_bid:mk.no_bid;const req_=requiredEdge(ask_,bid_);
      if(ask_&&ask_>0&&ask_<1&&req_!=null&&sp(proj)-ask_*100>req_){W.call=call={side:proj,p_entry:sp(proj),t,ev:true};
        addEvent(t,mk.ticker,"CALL",proj,M.P,pY,"EV "+proj+": projected settlement "+proj+", P("+proj+") "+sp(proj).toFixed(0)+"%, edge "+(sp(proj)-ask_*100>=0?"+":"")+(sp(proj)-ask_*100).toFixed(1)+" > required "+req_.toFixed(1)+" at ask "+Math.round(ask_*100)+"c");}
      else veto="insufficient evidence (P(YES) "+Math.round(pY)+"%, need >= "+cmin+" or <= "+(100-cmin)+")";}
    else veto="insufficient evidence (P(YES) "+Math.round(pY)+"%, need >= "+cmin+" or <= "+(100-cmin)+")";}
  if(call&&!flipDone){const tr=openTrade(mk.ticker);
    if(tr&&tr.status==="open")maybeAdd(t,mk,call,M,tr);
    else if(tr&&!CFG.reentry)veto="one position per market (already traded this window)";
    else if(exitedThisTick)veto="re-entry waits: exit happened on this update (no entry in the same tick as an exit)";
    else if(W.last_exit_ts&&t-W.last_exit_ts<CFG.reentry_cooldown_s)veto="re-entry cooldown ("+(t-W.last_exit_ts).toFixed(1)+"s of "+CFG.reentry_cooldown_s+"s after the last exit)";
    else{const ask=call.side==="YES"?mk.yes_ask:mk.no_ask,bid=call.side==="YES"?mk.yes_bid:mk.no_bid;const req=requiredEdge(ask,bid);
      if(!ask||ask<=0||ask>=1)veto="bad contract pricing (no ask on Kalshi)";else if(req==null)veto="bad contract pricing (no "+call.side+" bid - spread unknown)";
      else{const edge=sp(call.side)-ask*100;if(edge<=req)veto="bad contract pricing (edge "+(edge>=0?"+":"")+edge.toFixed(1)+" <= required "+req.toFixed(1)+" pts at "+call.side+" ask "+Math.round(ask*100)+"c)";
        else if(!M.fresh)veto="stale data";else if(now()-T0<60||S.basis==null)veto="warming up (page needs ~60s of live data before paper trading)";else paperEntry(t,mk,call.side,sp(call.side),ask,edge,M);}}}
  M.veto=veto;M.call=call?"LEAN "+call.side:"NO CALL";const key=veto?veto.split("(")[0].replace(/[-+0-9.]+/g,"#").trim():null;const cc=(call?call.side:null)!==prevSide;
  if(key!==W.lastVetoKey){if(!W.vetoPend||W.vetoPend[0]!==key)W.vetoPend=[key,t];if(cc||exited||t-W.vetoPend[1]>=CFG.veto_debounce_s){if(veto)addEvent(t,mk.ticker,"VETO",cand,M.P,pY,veto);W.lastVetoKey=key;W.vetoPend=null;}}else W.vetoPend=null;}
// ---------- dashboard payload (same shape as engine.py api_dash) ----------
const phxT=(ts,o)=>new Date(ts*1000).toLocaleTimeString("en-US",Object.assign({timeZone:"America/Phoenix"},o||{}));
const phxDay=ts=>new Date(ts*1000).toLocaleDateString("en-CA",{timeZone:"America/Phoenix"});
function pnlStats(t){const today=phxDay(t);let pt=0,pa=0,w=0,l=0,n=0;const open=[];
  TR.forEach(x=>{if(x.status==="open"){open.push(x);return;}if(x.pnl==null)return;n++;pa+=x.pnl;if(phxDay(x.closed_ts||x.entry_ts)===today)pt+=x.pnl;if(x.pnl>0)w++;else l++;});
  return {pnl_today:Math.round(pt*100)/100,pnl_all:Math.round(pa*100)/100,wins:w,losses:l,n_trades:n,open};}
function scorecard(){const ws=Object.values(SC.win).filter(w=>w.n>0);if(!ws.length)return {windows_scored:0,reweight_needs:300,attribution:{},shadow:{}};
  const all=ws.flatMap(w=>w.cal.map(c=>[c[0],c[1],w.o]));const bm=all.reduce((a,c)=>a+(c[0]-c[2])**2,0)/all.length;const wm=all.filter(c=>c[1]!=null);
  const bk=wm.length?wm.reduce((a,c)=>a+(c[1]-c[2])**2,0)/wm.length:null;const bmm=wm.length?wm.reduce((a,c)=>a+(c[0]-c[2])**2,0)/wm.length:null;
  const wwm=ws.filter(w=>w.bk!=null);const wins=wwm.filter(w=>w.bmm<w.bk).length;
  const cal=k=>{const b=[...Array(10)].map(()=>({s:0,h:0,n:0}));all.forEach(c=>{const p=k===0?c[0]:c[1];if(p==null)return;const i=Math.min(9,Math.floor(p*10));b[i].s+=p;b[i].h+=c[2];b[i].n++;});return b.map(z=>({avg_p:z.n?z.s/z.n:0,hit:z.n?z.h/z.n:0,n:z.n}));};
  return {windows_scored:ws.length,points:all.length,brier_model:bm,brier_model_matched:bmm,brier_market:bk,windows_with_market:wwm.length,model_wins_windows:wins,
    leader:bk==null?null:(bmm<bk?"MODEL":"MARKET"),calibration_model:cal(0),calibration_market:cal(1),reweight_needs:300,attribution:{},shadow:{}};}
let lastSample=0,lastRibSave=0,lastCalc=0;
function build(){const t0=performance.now();const t=now();const mk=S.market;const P=S.hist.length?S.hist[S.hist.length-1][1]:null;
  const venues={};VN.forEach(n=>{const v=VSTAT[n];venues[n]={ok:v.ok&&t-v.last<60,age:v.last?+(t-v.last).toFixed(1):null};});
  const src="official Kalshi live_data (CF Benchmarks BRTI 60s avg) via Kalshi public API (demo host mirror) · spot: exchange WebSockets · quotes: Kalshi demo book";
  const pnl=pnlStats(t);const base={server_now:Date.now()/1000+SK,pnl,last5:S.last5,venues,events:[],ribbon:[],series:[],swing30:null};
  if(!mk||P==null){return Object.assign(base,{state:{status:"NO MARKET",note:!mk?(S.marketErr?"Kalshi market list unavailable ("+S.marketErr+") - retrying":"Waiting for Kalshi to list the next window"):"Loading the official BRTI series…",
      updated_at_phoenix:new Date().toLocaleString("en-US",{timeZone:"America/Phoenix",month:"short",day:"numeric",hour:"numeric",minute:"2-digit",second:"2-digit"})+" MST",data_source:src,scorecard:scorecard()},market:null,model:{}});}
  const M=compute(t,mk);if(!M)return null;decide(M,mk,t);const tk=mk.ticker;
  const rib=RIB[tk]||(RIB[tk]=[]);if(!rib.length||t-rib[rib.length-1][0]>=1){rib.push([Math.round(t),Math.round(M.p_yes*10)/10]);if(rib.length>1000)rib.splice(0,rib.length-1000);}
  if(t-lastRibSave>10){lastRibSave=t;const all=load(LSK.rib,{});all[tk]=rib;const ks=Object.keys(all).sort();if(ks.length>3)ks.slice(0,ks.length-3).forEach(k=>delete all[k]);save(LSK.rib,all);}
  if(t-lastSample>=15&&M.fresh){lastSample=t;const mid=(mk.yes_bid!=null&&mk.yes_ask!=null)?(mk.yes_bid+mk.yes_ask)/2:null;const sp=SC.pts[tk]||(SC.pts[tk]={close:mk.close,p:[]});sp.p.push([Math.round(M.p_yes*10)/10,mid]);save(LSK.sc,SC);}
  const h30=histSince(t-1800);let sw=null;if(h30.length){let hi=-1e18,lo=1e18,ht=0,lt=0;h30.forEach(p=>{if(p[1]>hi){hi=p[1];ht=p[0];}if(p[1]<lo){lo=p[1];lt=p[0];}});sw={hi,lo,hi_t:ht,lo_t:lt};}
  const ser=S.hist.filter(p=>p[0]>=mk.open-5);const st=Math.max(1,Math.floor(ser.length/700));const series=ser.filter((_,i)=>i%st===0);if(ser.length&&series[series.length-1]!==ser[ser.length-1])series.push(ser[ser.length-1]);
  const T=M.T,L=M.LK;const fy=kfee(mk.yes_ask),fn=kfee(mk.no_ask);const ot=openTrade(tk);
  const state={paper_only:true,status:"LIVE",note:null,updated_at_phoenix:new Date().toLocaleString("en-US",{timeZone:"America/Phoenix",month:"short",day:"numeric",hour:"numeric",minute:"2-digit",second:"2-digit"})+" MST",
    ticker:tk,strike:mk.strike,strike_source:"Kalshi floor_strike",close_time_phoenix:phxT(mk.close,{hour:"2-digit",minute:"2-digit"})+" MST",brti:M.P,brti_age_s:+(t-M.bt).toFixed(1),
    distance_to_strike:+(M.P-mk.strike).toFixed(2),seconds_left:Math.floor(T),time_left:Math.floor(T/60)+":"+String(Math.floor(T%60)).padStart(2,"0"),
    p_yes:Math.round(M.p_yes),p_no:100-Math.round(M.p_yes),p_cross:Math.round(M.p_cross*100),call:M.call,confidence:M.confidence,confidence_reason:M.conf_reason,veto:M.veto,reversal_warning:M.reversal,
    kalshi:{yes_bid:mk.yes_bid,yes_ask:mk.yes_ask,no_bid:mk.no_bid,no_ask:mk.no_ask},edge_yes_pts:M.edge_yes!=null?+M.edge_yes.toFixed(1):null,edge_no_pts:M.edge_no!=null?+M.edge_no.toFixed(1):null,
    required_edge_yes_pts:requiredEdge(mk.yes_ask,mk.yes_bid),required_edge_no_pts:requiredEdge(mk.no_ask,mk.no_bid),
    fees:{fee_yes_cents:+(fy*100).toFixed(2),fee_no_cents:+(fn*100).toFixed(2),formula:"fee = round up(0.07 x C x P x (1-P)) to a centicent",detail:"Kalshi taker fee (quadratic, coef 0.07)"},
    edge_rule:"paper-buy only if edge > fee(ask) + half bid/ask spread + 1c buffer (quotes: Kalshi demo book, tracks live within a few cents)",
    data_fresh:M.fresh,data_source:src,raw_brti_est:M.braw,model_mode:M.mode,open_paper_position:ot&&ot.status==="open"?ot:null,
    settlement_lock:{phase:L.phase,locked_pct:L.locked_pct,observed_partial_avg:L.obs_avg,required_avg_remaining:L.req_avg,seconds_observed:L.k,seconds_remaining:L.r,p_yes_late_window:+L.p_lock_yes.toFixed(1),
      projected_settle:L.mean,settle_sd:L.sd,window_starts_in_s:Math.floor(L.starts_in)},scorecard:scorecard(),reweight_proposal_ready:false};
  const model={p_yes:M.p_yes,p_cross:M.p_cross,p_1m:M.p_1m,p_2m:M.p_2m,p_5m:M.p_5m,p_10m:M.p_10m,range:M.range,cone:M.cone,points:M.points,inputs:M.inputs,vol:S.vol,input_detail:M.input_detail,
    reversal:M.reversal,rev_detail:M.rev_detail,confidence:M.confidence,conf_reason:M.conf_reason,call:M.call,veto:M.veto,edge_yes:M.edge_yes,edge_no:M.edge_no,flow:M.flow,
    sigma_1m_bps:+(M.s1m*1e4).toFixed(2),ts:t,model_version:"current",warnings:[],cone_strength:M.cone_strength,confirm:M.confirm};
  const raw=S.rawLast;lastCalc=performance.now()-t0;
  return Object.assign(base,{state,market:{ticker:tk,strike:mk.strike,open:mk.open,close:mk.close,yes_bid:mk.yes_bid,yes_ask:mk.yes_ask,no_bid:mk.no_bid,no_ask:mk.no_ask,yes_above:mk.yes_above},
    swing30:sw,series,model,cross:M.cross,events:(EVS[tk]||[]).filter(e=>e.ts>=mk.open-5),ribbon:rib,
    lat:{pub_ts:Date.now()/1000,data_age_ms:raw?Math.max(0,(t-raw[0])*1000):null,compute_ms:lastCalc,src:"exchange WebSocket spot",brti_age_ms:(t-M.bt)*1000}});}
// ---------- schedule ----------
let started=false,sink=null,T0=Infinity;
function every(fn,msVis,msHid){let tm=null;const run=async()=>{try{await fn();}catch(e){}tm=setTimeout(run,document.hidden?msHid:msVis);};run();}
function start(cb){if(started)return;started=true;sink=cb;syncClock().then(()=>{T0=now();
  VN.forEach(n=>openWS(n));every(marketsOnce,2000,15000);every(liveDataOnce,4000,30000);every(last5Once,30000,120000);every(settleOnce,10000,60000);
  every(regimeOnce,60000,300000);every(cbRestFallback,2000,15000);setInterval(pruneVS,30000);setInterval(syncClock,600000);
  const tick=()=>{try{const d=build();if(d)sink(d);}catch(e){console.error(e);}};setInterval(tick,500);tick();});}
return {start,_S:S,_VS:VS,_TR:()=>TR,_EV:()=>EVS};
})();
