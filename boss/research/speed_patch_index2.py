import sys
P="/workspace/boss/web/index.html"; src=open(P).read()
def rep(o,n):
    global src
    assert src.count(o)==1, o[:90]
    src=src.replace(o,n)
rep('''  <div class="hc" id="latCell"><div class="lab">Data · latency</div><div class="val" style="font-size:13px"><span class="dot" id="fdot"></span><span id="ftxt">—</span><span class="mono" id="latT">—</span></div><div class="mono latl" id="lat1">data — · calc —</div><div class="mono latl" id="lat2">browser —</div></div>''',
    '''  <div class="hc" id="latCell"><div class="lab">Latency</div><div class="val" style="font-size:12.5px"><span class="dot" id="fdot" style="margin-right:4px"></span><span id="ftxt">—</span><span class="mono" id="latT">—</span></div><div class="mono latl" id="lat1">data — · calc —</div><div class="mono latl" id="lat2">browser —</div></div>''')
rep('#latT{font-size:12px;font-weight:800;margin-left:4px}', '#latT{font-size:12px;font-weight:800;margin-left:3px}')
rep('.latl{font-size:10px;line-height:1.3;color:var(--dim);white-space:nowrap}', '.latl{font-size:9.5px;line-height:1.3;color:var(--dim);white-space:nowrap}')
rep('''  setTxt("latT"," "+Math.round(tot)+" ms",red?C.red:C.green);
  setTxt("lat1","data "+(da==null?"—":Math.round(da))+" · calc "+(cm==null?"—":cm.toFixed(1))+" ms",red?C.red:C.dim);
  setTxt("lat2",br==null?"browser —":"browser +"+Math.round(br)+" ms",red?C.red:C.dim);''',
    '''  setTxt("latT"," "+Math.round(tot)+"ms",red?C.red:C.green);
  setTxt("lat1","data "+(da==null?"—":Math.round(da))+"·calc "+(cm==null?"—":Math.round(cm)),red?C.red:C.dim);
  setTxt("lat2",br==null?"browser —":"browser +"+Math.round(br),red?C.red:C.dim);''')
rep('''.fc{padding:0 16px;border-right:1px solid rgba(255,255,255,.06);display:flex;flex-direction:column;justify-content:center}
.fc:last-child{border-right:0;margin-left:auto;text-align:right}''',
    '''.fc{padding:0 13px;border-right:1px solid rgba(255,255,255,.06);display:flex;flex-direction:column;justify-content:center;flex:0 0 auto}
.fc:last-child{border-right:0;margin-left:auto;text-align:right}
.fc.chipsCell{flex:0 1 auto;min-width:0;overflow:hidden}
.fc .never{color:var(--mag);font-size:9px;letter-spacing:.09em;white-space:nowrap}''')
rep('''<div class="fc"><div class="lab">Last 5 windows</div><div class="chips" id="chips"></div></div>''',
    '''<div class="fc chipsCell"><div class="lab">Last 5 windows</div><div class="chips" id="chips"></div></div>''')
rep('''<div class="fc" style="min-width:0;max-width:30vw"><div class="lab">Updated · source</div><div class="mono" id="upd" style="font-size:11.5px;line-height:1.2">—</div><div class="lab" id="fsrc" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">—</div><div class="lab" style="color:var(--mag);overflow:visible">paper / simulated · never real orders</div></div>''',
    '''<div class="fc" style="min-width:0;max-width:240px"><div class="lab">Updated · source</div><div class="mono" id="upd" style="font-size:11.5px;line-height:1.2;white-space:nowrap">—</div><div class="lab" id="fsrc" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">—</div><div class="lab never">PAPER / SIMULATED · NEVER REAL ORDERS</div></div>''')
open(P,"w").write(src); print("ok")
