from load import *
import json
T,X,U=load()
out={}
print('closed trades',len(T),'with settlement outcome',len(X),'excluded (window not settled yet):',[(u['id'],u['ticker']) for u in U])
print('period',datetime.datetime.fromtimestamp(X[0]['entry_ts'],P),'->',datetime.datetime.fromtimestamp(X[-1]['entry_ts'],P),'MST')
print('settlement win = (trades.result or windows.result) == side bought')

edges=[0,.5,.55,.6,.65,.7,.75,.8,.85,.9,.95,1.01]
def calib(rows,label):
    print('\n==',label,'n=%d windows=%d'%(len(rows),len({t['ticker'] for t in rows})))
    print('p_entry bucket   n   pred%  settleWin%  gap(act-pred)  avgOrigPx%  avgMid%  avgPnl  holdPnl')
    res=[]
    for lo,hi in zip(edges[:-1],edges[1:]):
        R=[t for t in rows if lo<=t['p']<hi]
        if not R: continue
        n=len(R); pr=sum(t['p'] for t in R)/n; ac=sum(t['y'] for t in R)/n
        mids=[t['mid'] for t in R if t['mid'] is not None]
        d=dict(bucket='%.2f-%.2f'%(lo,hi),n=n,pred=round(100*pr,1),actual=round(100*ac,1),gap=round(100*(ac-pr),1),
               orig_px=round(100*sum(t['orig_px'] for t in R)/n,1),mid=round(100*sum(mids)/len(mids),1) if mids else None,
               pnl=round(sum(t['pnl'] for t in R),2),hold=round(sum(t['hold_pnl'] for t in R),2))
        res.append(d)
        print('%-14s %4d  %5.1f  %6.1f   %+6.1f       %5.1f     %5s   %+7.2f  %+7.2f'%(d['bucket'],n,d['pred'],d['actual'],d['gap'],d['orig_px'],d['mid'],d['pnl'],d['hold']))
    n=len(rows)
    if n:
        pr=sum(t['p'] for t in rows)/n; ac=sum(t['y'] for t in rows)/n
        print('%-14s %4d  %5.1f  %6.1f   %+6.1f'%('ALL',n,100*pr,100*ac,100*(ac-pr)))
        res.append(dict(bucket='ALL',n=n,pred=round(100*pr,1),actual=round(100*ac,1),gap=round(100*(ac-pr),1)))
    return res
out['all']=calib(X,'ALL closed trades')
A=[t for t in X if t['entry_price']>=0.65]
B=[t for t in X if t['orig_px']>=0.65-1e-9]
for nm,S in (('avg entry_price>=0.65 (matches prior 65-75 NO n=112)',A),('original entry price>=0.65 (floor-era set)',B)):
    out[nm]=calib(S,nm)
    for s in ('YES','NO'): out[nm+' '+s]=calib([t for t in S if t['side']==s],nm+' side '+s)

def brier(rows,f):
    R=[t for t in rows if f(t) is not None]
    return round(sum((f(t)-t['y'])**2 for t in R)/len(R),4), len(R)
def logloss(rows,f):
    R=[t for t in rows if f(t) is not None]
    import math
    return round(-sum(t['y']*math.log(min(max(f(t),.01),.99))+(1-t['y'])*math.log(1-min(max(f(t),.01),.99)) for t in R)/len(R),4)
print('\n== Brier / log-loss (lower is better), settlement outcome')
bl={}
for nm,S in (('all',X),('avg>=65',A),('orig>=65',B),('avg>=65 YES',[t for t in A if t['side']=='YES']),('avg>=65 NO',[t for t in A if t['side']=='NO']),('orig>=65 YES',[t for t in B if t['side']=='YES']),('orig>=65 NO',[t for t in B if t['side']=='NO'])):
    r=dict(n=len(S),model=brier(S,lambda t:t['p'])[0],ask=brier(S,lambda t:t['orig_px'])[0],avg_px=brier(S,lambda t:t['entry_price'])[0],mid=brier(S,lambda t:t['mid']),
           ll_model=logloss(S,lambda t:t['p']),ll_ask=logloss(S,lambda t:t['orig_px']),ll_mid=logloss(S,lambda t:t['mid']),
           actual=round(sum(t['y'] for t in S)/len(S),3),mean_p=round(sum(t['p'] for t in S)/len(S),3),mean_ask=round(sum(t['orig_px'] for t in S)/len(S),3))
    # window-cluster bootstrap CI of brier diff model-ask and model-mid
    import random
    random.seed(1)
    W={}
    for t in S: W.setdefault(t['ticker'],[]).append(t)
    ks=list(W)
    def diffs(sample):
        rr=[t for k in sample for t in W[k]]
        da=sum((t['p']-t['y'])**2-(t['orig_px']-t['y'])**2 for t in rr)/len(rr)
        rm=[t for t in rr if t['mid'] is not None]
        dm=sum((t['p']-t['y'])**2-(t['mid']-t['y'])**2 for t in rm)/len(rm) if rm else 0
        return da,dm
    bs=[diffs([random.choice(ks) for _ in ks]) for _ in range(2000)]
    a=sorted(x[0] for x in bs); m=sorted(x[1] for x in bs)
    r['brier_model_minus_ask']=round(diffs(ks)[0],4); r['ci95_ask']=(round(a[50],4),round(a[1949],4))
    r['brier_model_minus_mid']=round(diffs(ks)[1],4); r['ci95_mid']=(round(m[50],4),round(m[1949],4))
    r['windows']=len(ks)
    bl[nm]=r
    print(nm,r)
out['brier']=bl
# model vs market: how often model disagrees direction with market? correlation of (p - ask) with outcome residual
json.dump(out,open('calib_results.json','w'),indent=1,default=str)
