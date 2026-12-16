from load import *
import json, numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.isotonic import IsotonicRegression
T,X,U=load()
for t in X:
    t['mk']=t['mid'] if t['mid'] is not None else t['orig_px']
X=sorted(X,key=lambda t:(t['entry_ts'],t['id']))
k=int(round(0.6*len(X)))
TR,TE=X[:k],X[k:]
print('all closed',len(X),'train',len(TR),datetime.datetime.fromtimestamp(TR[-1]['entry_ts'],P),'| test',len(TE),datetime.datetime.fromtimestamp(TE[0]['entry_ts'],P))
def lg(p): p=min(max(p,0.01),0.99); return math.log(p/(1-p))
def feats(t,kind):
    if kind=='p': return [lg(t['p'])]
    if kind=='mkt': return [lg(t['mk'])]
    if kind=='p+mkt': return [lg(t['p']),lg(t['mk'])]
    if kind=='p+mkt+time+side': return [lg(t['p']),lg(t['mk']),t['secs']/900,1.0 if t['side']=='NO' else 0.0]
    if kind=='mkt+time+side': return [lg(t['mk']),t['secs']/900,1.0 if t['side']=='NO' else 0.0]
models={}
for kind in ('p','mkt','p+mkt','p+mkt+time+side','mkt+time+side'):
    m=LogisticRegression(C=1.0,max_iter=1000).fit([feats(t,kind) for t in TR],[t['y'] for t in TR])
    models[kind]=m
    print('logit %-18s coef'%kind,[round(c,3) for c in m.coef_[0]],'intercept',round(m.intercept_[0],3))
iso=IsotonicRegression(out_of_bounds='clip',y_min=0.01,y_max=0.99).fit([t['p'] for t in TR],[t['y'] for t in TR])
def pred(t,kind):
    if kind=='raw model': return t['p']
    if kind=='market mid': return t['mk']
    if kind=='orig ask': return t['orig_px']
    if kind=='isotonic(p)': return float(iso.predict([t['p']])[0])
    return float(models[kind].predict_proba([feats(t,kind)])[0][1])
K=['raw model','market mid','orig ask','isotonic(p)','p','mkt','p+mkt','p+mkt+time+side','mkt+time+side']
res={}
for nm,S in (('TEST all',TE),('TEST orig>=65',[t for t in TE if t['orig_px']>=0.65-1e-9]),('TEST orig>=65 YES',[t for t in TE if t['orig_px']>=0.65-1e-9 and t['side']=='YES']),('TEST orig>=65 NO',[t for t in TE if t['orig_px']>=0.65-1e-9 and t['side']=='NO']),
             ('TRAIN orig>=65',[t for t in TR if t['orig_px']>=0.65-1e-9])):
    print('\n==',nm,'n',len(S),'actual %.3f'%(sum(t['y'] for t in S)/len(S)))
    for kind in K:
        b=sum((pred(t,kind)-t['y'])**2 for t in S)/len(S)
        mp=sum(pred(t,kind) for t in S)/len(S)
        res[(nm,kind)]=(round(b,4),round(mp,3))
        print('   %-18s brier %.4f  mean pred %.3f'%(kind,b,mp))
# walk-forward expanding: fit on earlier, predict each later trade (for stability)
json.dump({str(k):v for k,v in res.items()},open('recal_results.json','w'),indent=1)
import pickle
