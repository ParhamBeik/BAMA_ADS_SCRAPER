import json,numpy as np
from datetime import timedelta
from django.db import connection
connection.cursor().execute("SET default_transaction_read_only=on")
from apps.ml import train as T, registry, features
from apps.ml.models import MLModel
rows=T._rows(T._population(),extra_fields=("removed_at","status"))
pl={c:p for c,t in T._population().order_by().values_list("code","description").iterator() if (p:=T.plate_class(t))}
for r in rows: r["plate"]=pl.get(r["code"],"")
B=T.live_peer_bands(rows)
rows=[r for r in rows if r["code"] in B and not T.implausible_price(r["current_price"],B[r["code"]][1])]
r0=MLModel.objects.get(name='price',version=65);P=registry.load(r0);out=[]
sp=features.FeatureSpec.from_json(P["spec"]);d=float(P.get("conformal_delta",0));t=r0.trained_at
while t<__import__('datetime').datetime(2026,11,28,21,8,tzinfo=t.tzinfo):
    e=min(t+timedelta(days=7),__import__('datetime').datetime(2026,11,28,21,8,tzinfo=t.tzinfo))
    w=[r for r in rows if t<r["publish_at"]<=e];x,_=features.build(w,sp);i=[k for k,c in enumerate(features.NUMERIC_COLUMNS) if 'days' in str(c)]
    x=x.copy()
    if hasattr(x,'iloc'): x.iloc[:,i[0]]=0.0
    else: x[:,i[0]]=0.0
    b=np.array([B[r["code"]][1] for r in w]);y=np.array([float(r["current_price"]) for r in w])
    p=[b*np.exp(P["boosters"][str(a)].predict(x)+(d if a==.9 else -d if a==.1 else 0)) for a in T.QUANTILES]
    out.append((str(t)[:10],len(w),round(float(np.median(p[1]/y-1)*100),1),round(float(np.median(abs(p[1]/y-1))*100),1),round(float(((y>=p[0])&(y<=p[2])).mean()*100),1)));t=e
print('OUT',json.dumps(out))
print('ST',list(MLModel.objects.filter(name='price',version__in=[61,65,66,70,75,76]).values_list('version','status','trained_at')))
