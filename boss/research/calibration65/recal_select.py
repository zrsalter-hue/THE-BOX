from load import *
import numpy as np
from sklearn.linear_model import LogisticRegression
T,X,U=load()
for t in X:
    t['mk']=t['mid'] if t['mid'] is not None else t['orig_px']
X=sorted(X,key=lambda t:(t['entry_ts'],t['id']))
k=int(round(0.6*len(X))); TR,TE=X[:k],X[k:]
def lg(p): p=min(max(p,0.01),0.99); return math.log(p/(1-p))
F={'p+mkt':lambda t:[lg(t['p']),lg(t['mk'])],'p+mkt+time+side':lambda t:[lg(t['p']),lg(t['mk']),t['secs']/900,1.0 if t['side']=='NO' else 0.0]}
M={n:LogisticRegression(C=1.0,max_iter=1000).fit([f(t) for t in TR],[t['y'] for t in TR]) for n,f in F.items()}
def pc(t,n): return float(M[n].predict_proba([F[n](t)])[0][1])
def st(R,key):
    R=sorted(R,key=lambda t:(t['closed_ts'],t['id']))
    if not R: return 'n=0'
    p=sum(key(t) for t in R)
    return 'n=%3d win%%=%5.1f settleWin%%=%5.1f pnl=%+6.2f avg=%+.3f'%(len(R),100*sum(key(t)>0 for t in R)/len(R),100*sum(t['y'] for t in R)/len(R),p,p/len(R))
for part,S0 in (('TRAIN',TR),('TEST',TE)):
    S=[t for t in S0 if t['orig_px']>=0.65-1e-9]
    print('\n=====',part,'orig>=65 n',len(S))
    print(' all: actual',st(S,lambda t:t['pnl']),'| held1',st(S,lambda t:t['hold1']))
    for n in F:
        for th in (0,2,5,8):
            R=[t for t in S if pc(t,n)*100 - t['orig_px']*100 - kfee(t['orig_px'])*100 >= th]
            print(' recal[%s] edge-after-fee>=%d: actual %s | held1 %s'%(n,th,st(R,lambda t:t['pnl']),st(R,lambda t:t['hold1'])))
    for th in (5,):
        R=[t for t in S if t['edge']>=th]
        print(' raw edge>=5: actual',st(R,lambda t:t['pnl']),'| held1',st(R,lambda t:t['hold1']))
    # market-only baseline: buy when ask is cheap? skip
