
import sys, itertools, collections
sys.argv=['x']
sys.path.insert(0,'/workspace/boss/research/confirm')
import backtest as B
wins=B.load_points()
for w in wins:
    for p in w['pts']: B.prep(p)
pts=[p for w in wins for p in w['pts']]
for H in (60,90,180):
    labs=collections.Counter(); vfs=[]; rat=[]
    for p in pts:
        c=B.cf_at(p,H,0.5); labs[c['label']]+=1; rat.append(c['vol_ratio'])
    rat.sort(); n=len(rat)
    print(H, dict(labs), 'vol_ratio p10/50/90', rat[n//10], rat[n//2], rat[9*n//10])
cut=18; train,test=wins[:cut],wins[cut:]
base=dict(cf_thr_k=0.5,cf_vol_floor=0.25,cf_flow_w_ex=0.0,cf_flow_w_old=0.5)
print('H persist | train confirmed | test confirmed   (noE_F train %.4f test %.4f)'%(B.score(train,base|{'cf_horizon_s':60,'cf_persist':0},'noE_F')['brier'],B.score(test,base|{'cf_horizon_s':60,'cf_persist':0},'noE_F')['brier']))
for H in (30,60,90,120,180,300):
    row=[]
    for ps in (0.0,0.1,0.25,0.5,1.0):
        prm=base|{'cf_horizon_s':H,'cf_persist':ps}
        row.append('%.4f/%.4f'%(B.score(train,prm,'confirmed')['brier'],B.score(test,prm,'confirmed')['brier']))
    print(H,row)
# C' weights
for we in (0.0,0.5,1.0):
  for wo in (0.0,0.5,1.0):
    prm=base|{'cf_horizon_s':90,'cf_persist':0.0,'cf_flow_w_ex':we,'cf_flow_w_old':wo}
    print('C w_ex',we,'w_old',wo,'%.4f/%.4f'%(B.score(train,prm,'confirmed')['brier'],B.score(test,prm,'confirmed')['brier']))
