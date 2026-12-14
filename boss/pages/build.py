import os,re,sys
HERE=os.path.dirname(os.path.abspath(__file__))
src=open(os.environ.get("BOSS_WEB_INDEX",os.path.join(HERE,"..","web","index.html"))).read()
eng=open(os.path.join(HERE,"engine.js")).read()
out=src
# 1) transport: SSE /api/stream + /api/dash + /api/clientlat  ->  in-browser engine
a=out.index("// ---- live push")
b_marker='fetch("/api/clientlat?"+qs,{cache:"no-store"}).catch(()=>{});},10000);'
b=out.index(b_marker)+len(b_marker)
new_transport='''// ---- in-browser engine (public build): the BE engine computes the same payload engine.py serves and hands it to onData
let lastMsg=0,pend=null,lastLat=null;const LS={wire:[],render:[],e2e:[]};window.__lat=[];
function onData(j,recv,recvEpoch){offset=j.server_now*1000-Date.now();D=j;lastOk=Date.now();lastMsg=lastOk;dom();
  if(j.lat)pend={recv,recvEpoch,pub:j.lat.pub_ts,da:j.lat.data_age_ms,cm:j.lat.compute_ms};}
function connect(){BE.start(j=>onData(j,performance.now(),Date.now()));}
function pollOnce(){}'''
out=out[:a]+new_transport+out[b:]
# 2) auto-reload: same idea, but check this page's own URL (GitHub Pages), every 60 s
a=out.index("// auto-reload:")
b_marker="connect();pollOnce();requestAnimationFrame(frame);"
b=out.index(b_marker)
reload_js='''// auto-reload: every 60 s re-fetch this page (cache-busted) and reload when a new version has been published
(function(){let base=null,busy=false;
  async function sig(){const r=await fetch(location.pathname+"?_v="+Date.now(),{cache:"no-store"});if(!r.ok)return null;
    const t=await r.text();let h=2166136261;for(let i=0;i<t.length;i++){h^=t.charCodeAt(i);h=Math.imul(h,16777619);}return t.length+"|"+(h>>>0);}
  async function chk(){if(busy)return;busy=true;try{const s=await sig();if(s){if(base===null)base=s;else if(s!==base){location.reload();return;}}}catch(e){}busy=false;}
  setInterval(chk,60000);chk();})();
'''
out=out[:a]+reload_js+out[b:]
# 3) engine script before the dashboard script
i=out.index("<script>")
out=out[:i]+"<script>\n"+eng+"\n</script>\n"+out[i:]
out=out.replace('href="/favicon.ico"','href="favicon.ico"')
# 4) labels
out=out.replace("<title>BOSS · KXBTC15M Master Model (PAPER)</title>","<title>BOSS · KXBTC15M (PAPER · public)</title>")
out=out.replace('<div class="paper">PAPER ONLY · KXBTC15M</div>','<div class="paper">PAPER ONLY · KXBTC15M · PUBLIC</div>')
out=out.replace('<div class="lab never">PAPER / SIMULATED · NEVER REAL ORDERS</div>','<div class="lab never" title="Runs entirely in this browser from public data. Paper trades and P&amp;L are stored in this browser only (localStorage). Quotes: Kalshi demo book (tracks live within a few cents).">PAPER · THIS BROWSER · NO REAL ORDERS</div>')
assert "/api/" not in out.replace("/trade-api/","").replace("api.exchange","").replace("/api/v2","").replace("/api/v5","").replace("/api/v3",""), [m.start() for m in re.finditer("/api/",out)][:5]
open(sys.argv[1],"w").write(out); print("built",sys.argv[1],len(out))
