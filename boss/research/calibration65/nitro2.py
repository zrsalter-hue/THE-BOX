from load import *
import json
T,X,U=load()
B=sorted([t for t in X if t['orig_px']>=0.65-1e-9],key=lambda t:(t['entry_ts'],t['id']))
# 3 chronological folds
n=len(B); F=[B[:n//3],B[n//3:2*n//3],B[2*n//3:]]
for i,f in enumerate(F): print('fold',i+1,len(f),datetime.datetime.fromtimestamp(f[0]['entry_ts'],P).strftime('%m-%d %H:%M'),'->',datetime.datetime.fromtimestamp(f[-1]['entry_ts'],P).strftime('%m-%d %H:%M'),'days %.2f'%((f[-1]['entry_ts']-f[0]['entry_ts'])/86400), 'pnl %+.2f'%sum(t['pnl'] for t in f), 'edge med %.1f'%sorted(t['edge'] for t in f)[len(f)//2])
span=(B[-1]['entry_ts']-B[0]['entry_ts'])/86400
k=int(round(0.6*n)); TR,TE=B[:k],B[k:]
span_tr=(TR[-1]['entry_ts']-TR[0]['entry_ts'])/86400; span_te=(B[-1]['entry_ts']-TR[-1]['entry_ts'])/86400
def mins(t): return t['secs']/60
C={
 'A strict: NO, 65-85c, <=10 min left, edge>=8': lambda t:t['side']=='NO' and 0.65<=t['orig_px']<0.85 and mins(t)<10 and t['edge']>=8,
 'B medium: NO, 65-85c, 5-15 min left': lambda t:t['side']=='NO' and 0.65<=t['orig_px']<0.85 and mins(t)>=5,
 'C loose: NO, 65c+ (any price/time/edge)': lambda t:t['side']=='NO',
 'D: any side, 65-80c, <=10 min, edge>=8': lambda t:0.65<=t['orig_px']<0.80 and mins(t)<10 and t['edge']>=8,
 'E: NO, 65-75c, any time, edge>=5': lambda t:t['side']=='NO' and 0.65<=t['orig_px']<0.75 and t['edge']>=5,
 'F: NO, 65-75c, 10-15 min left': lambda t:t['side']=='NO' and 0.65<=t['orig_px']<0.75 and mins(t)>=10,
 'G: any side, 65c+, edge>=5': lambda t:t['edge']>=5,
 'H: any side, 65c+, <=5 min left': lambda t:mins(t)<5,
 'baseline: all orig>=65': lambda t:True,
}
def st(R,days):
    m=len(R)
    if not m: return 'n=0'
    p=sum(t['pnl'] for t in R); h=sum(t['hold_pnl'] for t in R)
    return 'n=%3d win%%=%5.1f sWin%%=%5.1f pnl=%+6.2f avg=%+.3f held=%+6.2f /day=%4.1f'%(m,100*sum(t['pnl']>0 for t in R)/m,100*sum(t['y'] for t in R)/m,p,p/m,h,m/days)
out={}
for nm,f in C.items():
    print('\n##',nm)
    for lab,S,d in (('TRAIN(60%)',TR,span_tr),('TEST(40%)',TE,span_te),('FULL',B,span)):
        print('   %-10s %s'%(lab,st([t for t in S if f(t)],d)))
    for i,Fo in enumerate(F):
        dd=(Fo[-1]['entry_ts']-Fo[0]['entry_ts'])/86400
        print('   fold %d     %s'%(i+1,st([t for t in Fo if f(t)],dd)))
    # per calendar day (MST)
    days={}
    for t in B:
        if f(t):
            d=datetime.datetime.fromtimestamp(t['entry_ts'],P).strftime('%m-%d'); days.setdefault(d,[0,0.0]); days[d][0]+=1; days[d][1]+=t['pnl']
    print('   by MST day:',{d:(v[0],round(v[1],2)) for d,v in sorted(days.items())})
