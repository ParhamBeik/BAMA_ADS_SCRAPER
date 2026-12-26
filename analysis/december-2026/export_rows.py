import json,gzip,base64,hashlib,sys
from django.db import connection
connection.cursor().execute("SET default_transaction_read_only=on")
from apps.ml import train as T, features as F
rows=T._rows(T._population(),extra_fields=("removed_at","status"))
pl={c:p for c,t in T._population().order_by().values_list("code","description").iterator() if (p:=T.plate_class(t))}
for r in rows: r["plate"]=pl.get(r["code"],"")
B=T.live_peer_bands(rows)
h=lambda v: hashlib.sha1(str(v).encode()).hexdigest()[:12] if v else ""
from apps.core.quality import condition_band
out=[]
for r in rows:
    b=B.get(r["code"]); bad=bool(b and T.implausible_price(r["current_price"],b[1]))
    band=condition_band(r.get("body_status") or "")
    out.append([h(r["code"]),h(r.get("listing_fingerprint")),h(r.get("reposted_from_id")),r["publish_at"].timestamp(),r["removed_at"].timestamp() if r.get("removed_at") else None,str(r.get("status")),float(r["current_price"]),list(map(float,b)) if b and not bad else None,
      [r.get("mileage"),r.get("year_jalali"),F.CONDITION_ORDINAL.get(band),r.get("image_count"),r.get("description_length"),None if r.get("seller_authenticated") is None else int(r["seller_authenticated"]),1 if r.get("dealer_id") else 0],[str(r.get(c)) for c in F.CATEGORICAL_COLUMNS]])
print("DATA"+base64.b64encode(gzip.compress(json.dumps(out).encode())).decode())
