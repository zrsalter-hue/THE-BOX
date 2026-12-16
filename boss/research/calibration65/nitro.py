from load import *
import json, itertools
T,X,U=load()
B=[t for t in X if t['orig_px']>=0.65-1e-9]
B=sorted(B,key=lambda t:(t['entry_ts'],t['id']))
k=int(round(0.6*len(B))); TR,TE=B[:k],B[k:]
span_all=(B[-1]['entry_ts']-B[0]['entry_ts'])/86400
span_tr=(TR[-1]['entry_ts']-TR[0]['entry_ts'])/86400
span_te=(B[-1]['entry_ts']-TR[-1]['entry_ts'])/86400
print('orig>=65 trades',len(B),'train',len(TR),'test',len(TE),'split at',datetime.datetime.fromtimestamp(TE[0]['entry_ts'],P))
print('days spanned: all %.2f train %.2f test %.2f'%(span_all,span_tr,span_te))
print('baseline orig>=65 actual pnl', round(sum(t['pnl'] for t in B),2), 'train',round(sum(t['pnl'] for t in TR),2),'test',round(sum(t['pnl'] for t in TE),2))
sides={'NO':lambda t:t['side']=='NO','YES':lambda t:t['side']=='YES','any':lambda t:True}
bands={'65-75':(0.65,0.75),'65-80':(0.65,0.80),'65-85':(0.65,0.85),'65-100':(0.65,1.0),'70-80':(0.70,0.80),'70-85':(0.70,0.85),'75-85':(0.75,0.85),'75-90':(0.75,0.90),'80-100':(0.80,1.0)}
times={'any':(0,16),'10-15':(10,16),'5-15':(5,16),'5-10':(5,10),'0-5':(0,5),'2-10':(2,10),'0-10':(0,10)}
edges={'any':(0,99),'>=3':(3,99),'>=5':(5,99),'>=8':(8,99),'3-15':(3,15),'5-15':(5,15),'0-3':(0,3),'<5':(0,5)}
def match(t,r):
    lo,hi=bands[r[1]]; tl,th=times[r[2]]; el,eh=edges[r[3]]
    return sides[r[0]](t) and lo-1e-9<=t['orig_px']<hi and tl*60<=t['secs']<th*60 and el-1e-9<=t['edge']<eh
def st(R,days,key=lambda t:t['pnl']):
    n=len(R)
    if not n: return dict(n=0,per_day=0.0)
    p=sum(key(t) for t in R)
    return dict(n=n,win=round(100*sum(key(t)>0 for t in R)/n,1),settle_win=round(100*sum(t['y'] for t in R)/n,1),pnl=round(p,2),avg=round(p/n,3),per_day=round(n/days,1),windows=len({t['ticker'] for t in R}))
rows=[]
for r in itertools.product(sides,bands,times,edges):
    a=[t for t in TR if match(t,r)]; b=[t for t in TE if match(t,r)]
    if len(a)<12: continue
    rows.append(dict(rule=r,train=st(a,span_tr),test=st(b,span_te),full=st(a+b,span_all),
                     train_hold=st(a,span_tr,lambda t:t['hold_pnl']),test_hold=st(b,span_te,lambda t:t['hold_pnl'])))
print('candidate rules with train n>=12:',len(rows))
def fmt(s):
    if not s['n']: return 'n=0'
    return 'n=%3d win%%=%5.1f sWin%%=%5.1f pnl=%+6.2f avg=%+.3f /day=%4.1f'%(s['n'],s['win'],s['settle_win'],s['pnl'],s['avg'],s['per_day'])
print('\n== top 25 by TRAIN avg actual pnl (train n>=15)')
for d in sorted([d for d in rows if d['train']['n']>=15],key=lambda d:-d['train']['avg'])[:25]:
    print('%-28s | TRAIN %s | TEST %s'%(' '.join(d['rule']),fmt(d['train']),fmt(d['test'])))
print('\n== top 25 by TRAIN total actual pnl (train n>=15)')
for d in sorted([d for d in rows if d['train']['n']>=15],key=lambda d:-d['train']['pnl'])[:25]:
    print('%-28s | TRAIN %s | TEST %s'%(' '.join(d['rule']),fmt(d['train']),fmt(d['test'])))
# correlation of train avg vs test avg across rules
import numpy as np
rr=[d for d in rows if d['test']['n']>=5]
print('\nrules with test n>=5:',len(rr),'corr(train avg, test avg) = %.2f'%np.corrcoef([d['train']['avg'] for d in rr],[d['test']['avg'] for d in rr])[0,1])
print('share of those rules with positive test pnl: %.0f%%'%(100*sum(d['test']['pnl']>0 for d in rr)/len(rr)))
json.dump(rows,open('nitro_grid.json','w'),indent=1)
