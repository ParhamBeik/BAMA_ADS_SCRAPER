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
out=[]
for r0 in MLModel.objects.filter(name='price',status__in=['retired','active']).order_by('version'):
    try: P=registry.load(r0)
    except Exception: P=None
    if not P: out.append((r0.version,None));continue
    try:
        w=[r for r in rows if r0.trained_at<r["publish_at"]<=r0.trained_at+timedelta(days=3)]
        sp=features.FeatureSpec.from_json(P["spec"]);d=float(P.get("conformal_delta",0));x,_=features.build(w,sp)
        i=[k for k,c in enumerate(features.NUMERIC_COLUMNS) if 'days' in str(c)]
        if i and hasattr(x,'iloc'): x=x.copy(); x.iloc[:,i[0]]=0.0
        elif i: x=x.copy(); x[:,i[0]]=0.0
        if not out or out[-1][1] is None: print('days col',i)
        b=np.array([B[r["code"]][1] for r in w]);y=np.array([float(r["current_price"]) for r in w])
        p=[b*np.exp(P["boosters"][str(a)].predict(x)+(d if a==.9 else -d if a==.1 else 0)) for a in T.QUANTILES]
        out.append((r0.version,r0.trained_at.isoformat()[:16],P.get("target"),len(w),round(float(np.median(p[1]/y-1)*100),1),round(float(np.median(abs(p[1]/y-1))*100),1),round(float(((y>=p[0])&(y<=p[2])).mean()*100),1),r0.metrics.get("median_ape"),r0.metrics.get("interval_coverage_pct"),round(float(np.median(b/y-1)*100),1)))
    except Exception as e: out.append((r0.version,repr(e)[:90]))
print('OUT',json.dumps(out))

from django.apps import apps as A
MI=[m for m in A.get_models() if m._meta.db_table=='analytics_marketindex'][0]

sc=sorted(set(MI.objects.order_by().values_list('scope',flat=True)));print('SC',sc)
g=[x for x in sc if x in('market','all','overall','global','total')]
print('IDX',json.dumps([(str(d),round(float(v),1)) for d,v in MI.objects.filter(scope__in=g,date__gte='2026-08-30').order_by('date').values_list('date','index_value')][::4]))
