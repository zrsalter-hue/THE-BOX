
p="/workspace/boss/web/index.html"
s=open(p).read()
assert "crossPanel" not in s
def rep(old,new):
    global s
    assert s.count(old)==1, old[:60]
    s=s.replace(old,new)
rep("#right{display:grid;grid-template-rows:minmax(0,1.25fr) minmax(0,.95fr) minmax(0,1.2fr);gap:9px;min-height:0}",
    "#right{display:grid;grid-template-rows:minmax(0,1.62fr) minmax(0,.82fr) minmax(0,1.05fr);gap:9px;min-height:0}")
css = """
#gaugeP{display:flex;flex-direction:column;padding-top:23px}
#gaugeP canvas{flex:1 1 auto;min-height:0;height:auto}
#xw{flex:0 0 auto;margin:1px 8px 0;padding:3px 8px 4px;border-radius:10px;border:1px solid rgba(127,141,181,.35);background:rgba(10,16,40,.7);text-align:center;position:relative;z-index:3;transition:background .3s}
#xw .h{font-size:14px;font-weight:900;letter-spacing:.05em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:17px}
#xw .s{font-size:9.5px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:1px;line-height:12px}
@keyframes xwp{0%,100%{box-shadow:0 0 0 rgba(255,106,43,0)}50%{box-shadow:0 0 20px rgba(255,106,43,.9),inset 0 0 14px rgba(255,106,43,.35)}}
@keyframes xwc{0%,100%{box-shadow:0 0 6px rgba(255,59,92,.6)}50%{box-shadow:0 0 30px rgba(255,59,92,1),inset 0 0 22px rgba(255,59,92,.55)}}
#xw.l0{border-color:rgba(31,242,140,.35)}
#xw.l1{border-color:var(--amber);background:rgba(255,171,46,.1)}
#xw.l2{border-color:#ff6a2b;background:rgba(255,106,43,.16);animation:xwp 1.1s infinite}
#xw.l3{border-color:var(--red);background:rgba(255,59,92,.24);animation:xwc .5s infinite}
#xw.lx{border-color:rgba(255,59,92,.5)}
#gaugeP.xw2{border-color:#ff6a2b}#gaugeP.xw3{border-color:var(--red)}
"""
rep(".ptitle{position:absolute;", css+".ptitle{position:absolute;")
rep('<div class="panel" id="gaugeP"><div class="ptitle">P(YES settles)</div><canvas id="gauge"></canvas></div>',
    '<div class="panel" id="gaugeP"><div class="ptitle">P(YES settles)</div><div id="xw" class="l0" title="STRIKE-CROSS WARNING: will the 60 s average (the settlement stat) cross the strike?"><div class="h">STRIKE CROSS · —</div><div class="s">—</div></div><canvas id="gauge"></canvas></div>')
rep("panels(s);confirmPanel();", "panels(s);confirmPanel();crossPanel();")
js = """
function crossPanel(){
  const x=D&&D.cross,el=$("xw"),gp=$("gaugeP"),h=el.firstChild,sl=el.lastChild;
  const fm=v=>v==null?"—":(v>=0?"+":"−")+Math.abs(v).toFixed(1),fp=v=>v==null?"—":v.toFixed(2).replace(/\\B(?=(\\d{3})+(?!\\d))/g,",");
  let cls="l0",ht="STRIKE CROSS · —",hc=C.dim,st="",tt="";
  const s=(D&&D.state)||{};
  if(x){
    const K=x.strike,lv=x.level||0,dn=x.dir<0,ar=dn?"▼":"▲",eta=x.eta_s!=null?(x.eta_kind==="path"?"ETA ~":"ETA ≈")+x.eta_s+"s":"ETA —";
    const pct=Math.round(100*((x.eta_s!=null&&x.eta_s<=30)?x.p30:x.p60));
    const ya=D.market?!!D.market.yes_above:true,cl=s.call==="LEAN YES"?"YES":s.call==="LEAN NO"?"NO":null;
    const win=cl?((cl==="YES")===ya?1:-1):0,risk=cl&&lv>=1&&x.side===win;
    if(x.side===0){ht="STRIKE · avg on the strike (no side yet)";hc=C.dim;}
    else if(x.warm){ht="STRIKE CROSS · warming up";hc=C.dim;}
    else if(lv>=3){cls="l3";ht=ar+" AVG CROSSING STRIKE · NOW";hc=C.red;}
    else if(lv===2){cls="l2";ht=ar+" CROSS WARNING · "+eta+" · "+pct+"%";hc="#ff8a4b";}
    else if(lv===1){cls="l1";ht=ar+" CROSS WATCH · "+(x.eta_s!=null?eta+" · ":"")+Math.round(100*x.p60)+"%/60s";hc=C.amber;}
    else if(x.crossed_ago_s!=null&&x.crossed_ago_s<=45){cls="lx";ht=(x.crossed_dir<0?"▼":"▲")+" CROSSED "+x.crossed_ago_s+"s ago · avg "+fm(x.avg_minus_K);hc="#ff8a8a";}
    else{ht="STRIKE SAFE · no cross expected";hc=C.green;}
    st="K "+fp(K)+" · AVG "+fp(x.a_off)+" ("+fm(x.avg_minus_K)+") · SPOT "+(x.spot_adj!=null?fp(x.spot_adj)+" ("+fm(x.spot_k)+")":"—")+(x.p60!=null&&lv<2&&x.side&&!x.warm?" · P30 "+Math.round(x.p30*100)+"% P60 "+Math.round(x.p60*100)+"%":"")+(risk?" · ⚠ vs LEAN "+cl:"");
    tt="Strike "+K+" | official 60s avg "+x.a_off+" ("+fm(x.avg_minus_K)+" vs strike) | raw multi-exchange spot "+(x.spot_adj!=null?x.spot_adj+" ("+fm(x.spot_k)+")":"n/a")+" | P(avg crosses in 30s) "+Math.round(x.p30*100)+"%, 60s "+Math.round(x.p60*100)+"% | "+eta+" | spot velocity "+(x.v15!=null?x.v15+" USD/s":"n/a")+" | signals: "+((x.signals||[]).join("; ")||"none")+(risk?" | AGAINST the active "+s.call:"");
    gp.classList.toggle("xw2",lv===2&&!x.warm);gp.classList.toggle("xw3",lv>=3);
  }else{gp.classList.remove("xw2","xw3");}
  if(el.className!==cls)el.className=cls;
  if(h.textContent!==ht)h.textContent=ht;h.style.color=hc;
  if(sl.textContent!==st)sl.textContent=st;
  el.title=tt||"STRIKE-CROSS WARNING";
}
"""
rep("const VN={coinbase:", js+"const VN={coinbase:")
open(p,"w").write(s)
print("ok")
