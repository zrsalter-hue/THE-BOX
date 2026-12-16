import sqlite3, math, bisect, datetime
from zoneinfo import ZoneInfo
P=ZoneInfo('America/Phoenix')
def kfee(p): return math.ceil(round(0.07*p*(1-p)*100, 9))/100
def load():
    c=sqlite3.connect('file:/workspace/boss/data/boss.sqlite?mode=ro',uri=True); c.row_factory=sqlite3.Row
    T=[dict(r) for r in c.execute("select t.*, w.result wres, w.close_ts from trades t left join windows w on w.ticker=t.ticker where t.status in ('exited','settled') order by t.entry_ts, t.id")]
    ev={}
    for r in c.execute("select ts,ticker,side,reason from events where kind='ENTRY' order by ts"):
        ev.setdefault((r['ticker'],r['side']),[]).append(r['ts'])
    ticks={}
    for r in c.execute("select ts,ticker,yes_bid,yes_ask,no_bid,no_ask from ticks order by ts"):
        ticks.setdefault(r['ticker'],[]).append((r['ts'],r['yes_bid'],r['yes_ask'],r['no_bid'],r['no_ask']))
    unknown=[]; X=[]
    for t in T:
        res=t['result'] or t['wres']
        if not res: unknown.append(t); continue
        t['res']=res
        t['y']=1 if res==t['side'] else 0
        t['p']=t['p_entry']/100
        t['orig_px']=round((t['p_entry']-t['edge'])/100,4)
        t['secs']=t['close_ts']-t['entry_ts']
        t['hold_pnl']=((1.0 if t['y'] else 0.0)-t['entry_price']-t['entry_fee'])*t['qty']
        # original 1-contract entry held to settlement (excludes add-ons)
        t['hold1']=(1.0 if t['y'] else 0.0)-t['orig_px']-kfee(t['orig_px'])
        # mid at entry from ticks
        tk=ticks.get(t['ticker'],[]); ts=[x[0] for x in tk]
        i=bisect.bisect_right(ts,t['entry_ts']+0.5)-1
        mid=None
        if i>=0 and t['entry_ts']-tk[i][0]<=10:
            b,a=(tk[i][1],tk[i][2]) if t['side']=='YES' else (tk[i][3],tk[i][4])
            if b and a: mid=(a+b)/2
        t['mid']=mid
        X.append(t)
    return T,X,unknown
