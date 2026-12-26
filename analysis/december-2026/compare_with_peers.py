import math,numpy as np,django
from django.db import connection
connection.cursor().execute("SET default_transaction_read_only=on")
from apps.ml import train as T, registry, features, metrics
from apps.ml.models import MLModel
act=registry.active('price'); print('active',act.version,act.trained_at)
rec=MLModel.objects.get(name='price',version=232); P=registry.load(rec); print('v232',rec.trained_at,rec.trained_through)
rows=T._rows(T._population(),extra_fields=("removed_at","status"))
pl={c:p for c,t in T._population().order_by().values_list("code","description").iterator() if (p:=T.plate_class(t))}
for r in rows: r["plate"]=pl.get(r["code"],"")
B=T.live_peer_bands(rows)
rows=[r for r in rows if r["code"] in B and not T.implausible_price(r["current_price"],B[r["code"]][1])]
sp=features.FeatureSpec.from_json(P["spec"]);d=float(P["conformal_delta"])
def ev(h,lab):
    if len(h)<50: print(lab,len(h));return
    y=np.array([float(r["current_price"]) for r in h]);b=np.array([B[r["code"]] for r in h],float)
    x,_=features.build(h,sp);o=np.log(b[:,1])
    m=np.stack([np.exp(P["boosters"][str(a)].predict(x)+o+(d if a==.9 else -d if a==.1 else 0)) for a in T.QUANTILES],1)
    print('==',lab,'n',len(h),h[0]["publish_at"],h[-1]["publish_at"])
    for n,q in(('model',m),('peer',b)):
        ape=abs(q[:,1]-y)/y*100;cov=((y>=q[:,0])&(y<=q[:,2])).mean()*100;w=np.median((q[:,2]-q[:,0])/q[:,1])*100
        pin=np.mean([metrics.pinball_loss(list(np.log(y)),list(np.log(np.maximum(q[:,k],1))),a) for k,a in enumerate(T.QUANTILES)])
        print(n,'medAPE %.2f MAPE %.2f cov %.1f width %.1f pinball %.5f below %.1f above %.1f'%(np.median(ape),ape.mean(),cov,w,pin,(y<q[:,0]).mean()*100,(y>q[:,2]).mean()*100))
    days=np.array([r["publish_at"].date().toordinal() for r in h]);u=np.unique(days);ix=[np.where(days==k)[0] for k in u]
    a1=abs(m[:,1]-y)/y*100;a2=abs(b[:,1]-y)/y*100;ly=np.log(y)
    pb=lambda q:np.mean([np.maximum(a*(ly-np.log(q[:,k])),(a-1)*(ly-np.log(q[:,k]))) for k,a in enumerate(T.QUANTILES)],0)
    p1,p2=pb(m),pb(b);g=np.random.default_rng(1);D=[];E=[]
    for _ in range(1000):
        i=np.concatenate([ix[k] for k in g.integers(0,len(u),len(u))]);D.append(np.median(a2[i])-np.median(a1[i]));E.append((1-p1[i].mean()/p2[i].mean())*100)
    print('days',len(u),'day-bootstrap 95%% medAPE gain %s ; pinball gain %% %s'%(np.percentile(D,[2.5,97.5]).round(3),np.percentile(E,[2.5,97.5]).round(2)))
    # peer band widened with one constant to model coverage
    s=np.maximum(np.log(b[:,0])-ly,ly-np.log(b[:,2]));k=np.quantile(s,.8);print('peer band, constant widened to 80%% in-sample: width %.1f'%(np.median((b[:,2]*math.exp(k)-b[:,0]*math.exp(-k))/b[:,1])*100))
    if len(u)>8:
        for c in np.array_split(u,6):
            j=np.isin(days,c);print('  ',np.datetime64(int(c[0])-719163,'D'),'n',j.sum(),'cov model %.1f peer %.1f'%(((y>=m[:,0])&(y<=m[:,2]))[j].mean()*100,((y>=b[:,0])&(y<=b[:,2]))[j].mean()*100))
old=[r for r in rows if r["publish_at"]<=rec.trained_at];tr,ho=T.time_split(old);ev(ho,'holdout v232')
seen={r.get("listing_fingerprint") for r in old if r.get("listing_fingerprint")}
new=[r for r in rows if r["publish_at"]>rec.trained_at and r.get("listing_fingerprint") not in seen and not r.get("reposted_from_id")];ev(new,'after training')
