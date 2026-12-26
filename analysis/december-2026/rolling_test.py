# Rolling-origin test of the corrected price method: weekly cut-offs, trained only on earlier ads, scored on the next 7 days.
import gzip,json,sys,math,numpy as np,lightgbm as lgb
from datetime import datetime,timezone,timedelta
D=json.load(gzip.open(sys.argv[1]));D=[r for r in D if r[3]];D.sort(key=lambda r:r[3])
Q=(.1,.5,.9)
def vocab(R): return [{v:i for i,v in enumerate(sorted({r[9][k] for r in R}))} for k in range(7)]
def X(R,V):
    o=[]
    for r in R:
        m,y,c,im,dl,sa,de=r[8];n=float('nan');f=lambda v:n if v is None else float(v)
        o.append([f(m),math.log1p(m) if m is not None and m>=0 else n,f(y),f(None if y is None else 1405-y),f(c),f(im),f(dl),f(sa),f(de)]+[V[k].get(r[9][k],-1) for k in range(7)])
    return np.array(o,float)
cat=list(range(9,16));P=[r for r in D if r[7]]
def pin(ly,q,a): e=ly-q; return np.maximum(a*e,(a-1)*e)
def psi(a,b):
    a=np.array([x for x in a if x is not None],float);b=np.array([x for x in b if x is not None],float)
    e=np.unique(np.quantile(a,np.linspace(0,1,11)));e[0]=-np.inf;e[-1]=np.inf
    if len(e)<3:return 0.
    p=np.histogram(a,e)[0]/len(a)+1e-4;q=np.histogram(b,e)[0]/len(b)+1e-4;return float(((q-p)*np.log(q/p)).sum())
res=[];pool=[];t0=datetime(2026,9,12,tzinfo=timezone.utc)
while t0<=datetime(2026,12,19,tzinfo=timezone.utc):
    c=t0.timestamp();e=c+7*86400
    tr=[r for r in P if r[3]<c];seen={r[0] for r in D if r[3]<c}|{r[1] for r in D if r[3]<c and r[1]}
    te=[r for r in P if c<=r[3]<e and r[1] not in seen and r[2] not in seen]
    k=tr[int(len(tr)*.8)][3];fit=[r for r in tr if r[3]<k];va=[r for r in tr if r[3]>=k]
    V=vocab(fit);y=lambda R:np.log([r[6]/r[7][1] for r in R]);xf,xv,xt=X(fit,V),X(va,V),X(te,V);yf,yv,yt=y(fit),y(va),y(te);pr={};pv={}
    for a in Q:
        m=lgb.LGBMRegressor(objective='quantile',alpha=a,n_estimators=1200,learning_rate=.03,num_leaves=31,min_child_samples=40,subsample=.9,subsample_freq=1,colsample_bytree=.8,reg_lambda=1.,verbose=-1,n_jobs=4,random_state=1)
        m.fit(xf,yf,categorical_feature=cat,eval_set=[(xv,yv)],eval_metric='quantile',callbacks=[lgb.early_stopping(40,verbose=False)]);pr[a]=m.predict(xt);pv[a]=m.predict(xv)
    s=np.sort(np.maximum(pv[.1]-yv,yv-pv[.9]));d=s[min(len(s)-1,math.ceil((len(s)+1)*.8)-1)];pr[.1]-=d;pr[.9]+=d
    b=np.log(np.array([r[7] for r in te]))-np.log([[r[7][1]] for r in te])
    bv=np.log(np.array([r[7] for r in va]))-np.log([[r[7][1]] for r in va]);sb=np.sort(np.maximum(bv[:,0]-yv,yv-bv[:,2]));db=sb[min(len(sb)-1,math.ceil((len(sb)+1)*.8)-1)]
    bc=b.copy();bc[:,0]-=db;bc[:,2]+=db;pc=np.mean([pin(yt,bc[:,i],a) for i,a in enumerate(Q)],0);cc=(yt>=bc[:,0])&(yt<=bc[:,2])
    wM,wP,wC=[(np.exp(h)-np.exp(l))*100 for l,h in ((pr[.1],pr[.9]),(b[:,0],b[:,2]),(bc[:,0],bc[:,2]))]
    ape=lambda q:np.abs(np.exp(q-yt)-1)*100
    pm=np.mean([pin(yt,pr[a],a) for a in Q],0);pb=np.mean([pin(yt,b[:,i],a) for i,a in enumerate(Q)],0)
    am,ab=ape(pr[.5]),ape(b[:,1]);days=np.array([int(r[3]//86400) for r in te])
    act=[r for r in D if r[3]<c and (r[4] is None and r[5]=='active' or (r[4] or 0)>c)][-4000:];ref=[r for r in D if r[3]<c][-4000:]
    ps={n:psi([r[8][i] for r in tr],[r[8][i] for r in act]) for i,n in((0,'mileage'),(1,'year'),(3,'photos'),(4,'desc'))}
    row=dict(cut=t0.date().isoformat(),train=len(tr),n=len(te),mM=np.median(am),mP=np.median(ab),bias=np.median(np.exp(pr[.5]-yt)-1)*100,cM=((yt>=pr[.1])&(yt<=pr[.9])).mean()*100,cP=((yt>=b[:,0])&(yt<=b[:,2])).mean()*100,gain=(1-pm.mean()/pb.mean())*100,psi=max(ps.values()),psif=max(ps,key=ps.get),cC=cc.mean()*100,gainC=(1-pm.mean()/pc.mean())*100,wM=np.median(wM),wP=np.median(wP),wC=np.median(wC))
    print({k:(round(float(v),2) if not isinstance(v,(str,int)) else v) for k,v in row.items()},flush=True);res.append(row);pool.append((am,ab,pm,pb,days,((yt>=pr[.1])&(yt<=pr[.9])),((yt>=b[:,0])&(yt<=b[:,2])),pc,cc,wM,wP,wC))
    t0+=timedelta(days=7)
A=[np.concatenate([p[i] for p in pool]) for i in range(12)];u=np.unique(A[4]);ix=[np.where(A[4]==d)[0] for d in u];g=np.random.default_rng(1);z=[]
for _ in range(2000):
    i=np.concatenate([ix[k] for k in g.integers(0,len(u),len(u))]);z.append((np.median(A[1][i])-np.median(A[0][i]),(1-A[2][i].mean()/A[3][i].mean())*100,(1-A[2][i].mean()/A[7][i].mean())*100))
z=np.array(z);print('POOLED n',len(A[0]),'days',len(u),'med model %.2f peers %.2f cov %.1f %.1f gain pinball %.2f%%'%(np.median(A[0]),np.median(A[1]),A[5].mean()*100,A[6].mean()*100,(1-A[2].mean()/A[3].mean())*100),'CI med',np.percentile(z[:,0],[2.5,97.5]).round(2),'CI pin',np.percentile(z[:,1],[2.5,97.5]).round(2),'pinball',A[2].mean(),A[3].mean())
print('SAME ADJUSTMENT cov %.1f gain pinball %.2f%%'%(A[8].mean()*100,(1-A[2].mean()/A[7].mean())*100),'CI',np.percentile(z[:,2],[2.5,97.5]).round(2),'pinball',A[7].mean(),'median width model/peers/adjusted',[round(float(np.median(A[i])),2) for i in (9,10,11)],'weeks lower pinball',sum(x['gainC']>0 for x in res),'mean |cov-80| m/p/c',[round(float(np.mean([abs(x[k]-80) for x in res])),2) for k in ('cM','cP','cC')])
json.dump(res,open(sys.argv[2],'w'),default=float)
