from load import *
import json
T,X,U=load()
SETS={'orig>=65':[t for t in X if t['orig_px']>=0.65-1e-9],
      'avg>=65':[t for t in X if t['entry_price']>=0.65]}
TH=[0,3,5,8,10,12,15]
def stats(rows,key):
    rows=sorted(rows,key=lambda t:(t['closed_ts'],t['id']))
    n=len(rows)
    if not n: return dict(n=0)
    pnl=sum(key(t) for t in rows); cum=peak=dd=0.0
    for t in rows:
        cum+=key(t); peak=max(peak,cum); dd=max(dd,peak-cum)
    return dict(n=n,win=round(100*sum(key(t)>0 for t in rows)/n,1),settle_win=round(100*sum(t['y'] for t in rows)/n,1),
                pnl=round(pnl,2),avg=round(pnl/n,3),mdd=round(dd,2),windows=len({t['ticker'] for t in rows}))
act=lambda t:t['pnl']; hold=lambda t:t['hold_pnl']; hold1=lambda t:t['hold1']
out={}
def line(tag,s):
    if not s['n']: print('  %-22s n=0'%tag); return
    print('  %-22s n=%3d win%%=%5.1f settleWin%%=%5.1f pnl=%+7.2f avg=%+.3f maxDD=%5.2f'%(tag,s['n'],s['win'],s['settle_win'],s['pnl'],s['avg'],s['mdd']))
for sn,S in SETS.items():
    print('\n########',sn,'n',len(S),'edge range %.1f..%.1f'%(min(t['edge'] for t in S),max(t['edge'] for t in S)))
    print('edge quantiles', [round(sorted(t['edge'] for t in S)[int(q*(len(S)-1))],1) for q in (0,.1,.25,.5,.75,.9,1)])
    for kn,key in (('ACTUAL as traded',act),('HELD to settlement (whole position)',hold),('HELD, original 1 contract only',hold1)):
        print(' --',kn)
        for th in TH:
            s=stats([t for t in S if t['edge']>=th-1e-9],key); out[(sn,kn,th)]=s
            line('edge>=%d'%th,s)
    # time left
    print(' -- by minutes left at entry (actual | held)')
    for lo,hi in ((0,2),(2,5),(5,10),(10,15.1)):
        R=[t for t in S if lo*60<=t['secs']<hi*60]
        a=stats(R,act); h=stats(R,hold)
        print('  %2d-%2d min: actual '%(lo,hi),end=''); line('',a) if a['n'] else print('n=0')
        if h['n']: print('           held   ',end=''); line('',h)
        for th in (5,8,10):
            R2=[t for t in R if t['edge']>=th]
            if R2: print('           edge>=%d actual'%th,end=''); line('',stats(R2,act)); print('           edge>=%d held  '%th,end=''); line('',stats(R2,hold))
    # edge buckets (not cumulative)
    print(' -- edge buckets (actual | held)')
    for lo,hi in ((0,3),(3,5),(5,8),(8,10),(10,15),(15,99)):
        R=[t for t in S if lo<=t['edge']<hi]
        if R: print('  edge %2d-%2d actual'%(lo,hi),end=''); line('',stats(R,act)); print('            held  ',end=''); line('',stats(R,hold))
    # side split
    for sd in ('YES','NO'):
        print(' -- side',sd)
        for th in TH:
            R=[t for t in S if t['side']==sd and t['edge']>=th-1e-9]
            print('   edge>=%d actual'%th,end=''); line('',stats(R,act)); print('   edge>=%d held  '%th,end=''); line('',stats(R,hold))
    # time split 60/40 by entry time
    S2=sorted(S,key=lambda t:(t['entry_ts'],t['id'])); k=int(round(0.6*len(S2)))
    TR,TE=S2[:k],S2[k:]
    print(' -- time split: train %d trades %s -> %s | test %d trades %s -> %s'%(len(TR),datetime.datetime.fromtimestamp(TR[0]['entry_ts'],P).strftime('%m-%d %H:%M'),datetime.datetime.fromtimestamp(TR[-1]['entry_ts'],P).strftime('%m-%d %H:%M'),len(TE),datetime.datetime.fromtimestamp(TE[0]['entry_ts'],P).strftime('%m-%d %H:%M'),datetime.datetime.fromtimestamp(TE[-1]['entry_ts'],P).strftime('%m-%d %H:%M')))
    for kn,key in (('actual',act),('held',hold)):
        tr={th:stats([t for t in TR if t['edge']>=th-1e-9],key) for th in TH}
        te={th:stats([t for t in TE if t['edge']>=th-1e-9],key) for th in TH}
        best=max(TH,key=lambda th: tr[th].get('pnl',-1e9))
        print('  [%s] threshold: train n/pnl/avg | test n/pnl/avg'%(kn))
        for th in TH:
            f=lambda s: 'n=%3d %+7.2f (%+.3f)'%(s['n'],s['pnl'],s['avg']) if s['n'] else 'n=0'
            print('    >=%2d  train %s | test %s'%(th,f(tr[th]),f(te[th])))
        print('   best on train by total P&L: >=%d ; test at that threshold: %s'%(best,te[best]))
        bestavg=max([th for th in TH if tr[th]['n']>=15],key=lambda th: tr[th]['avg'])
        print('   best on train by avg/trade (n>=15): >=%d ; test: %s'%(bestavg,te[bestavg]))
        out[(sn,'split',kn)]=dict(train={th:tr[th] for th in TH},test={th:te[th] for th in TH},best_train=best)
json.dump({str(k):v for k,v in out.items()},open('edge_results.json','w'),indent=1)
