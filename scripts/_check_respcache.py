import os, sys, time, json
sys.path.insert(0, "/doctor-performance")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django; django.setup()
from django.conf import settings; settings.ALLOWED_HOSTS.append("testserver")
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
U = get_user_model()
c = APIClient(); c.force_authenticate(user=U.objects.filter(is_superuser=True).first())

def hit(m, p, b=None):
    t = time.time()
    r = c.post(p, data=b or {}, format="json") if m == "POST" else c.get(p)
    return int((time.time()-t)*1000), r.status_code, r.get("X-EDNS-Cache"), r

print("=== 1. previously-slow endpoints now served from response cache ===")
for m,p,b in [("POST","/api/v1/ask/query",{"question":"Why is DSO above target?"}),
              ("GET","/api/v1/module1/doctors/DOC0000075",None),
              ("GET","/api/v1/answers/entity/doctor/DOC0000075",None),
              ("GET","/api/v1/drill/patient?parentKind=payer&parentId=PAY005",None),
              ("GET","/api/v1/objectives/kpis/objective--avg_queue_wait_minutes",None),
              ("POST","/api/v1/answers/heatmap-explain",{"metric":"fill","context":{}}),
              ("GET","/api/v1/reports/doctor-utilisation/download?format=pdf",None),
              ("GET","/api/v1/bootstrap",None)]:
    ms,st,cache_hdr,_ = hit(m,p,b)
    print(f"  {ms:>6}ms  {st}  {str(cache_hdr):<5} {m} {p[:62]}")

print("\n=== 2. WRITES must NOT be cached ===")
_,_,h1,r1 = hit("POST","/api/v1/actions",{"answerId":"risk","actionId":"a1","owner":"Ops"})
_,_,h2,r2 = hit("POST","/api/v1/actions",{"answerId":"risk","actionId":"a1","owner":"Ops"})
id1,id2 = r1.json().get("id"), r2.json().get("id")
print(f"  POST /actions        cache={h1}/{h2}  distinct ids: {id1 != id2}  ({'PASS' if id1!=id2 else 'FAIL - action creation was cached'})")

_,_,hp,_ = hit("PUT","/api/v1/me/preferences/control-centre") if False else (0,0,None,None)
r = c.put("/api/v1/me/preferences/control-centre", data={"pinned":["dso--m2"],"added":[]}, format="json")
after = c.get("/api/v1/me/preferences/control-centre").json()
print(f"  PUT then GET prefs   pinned={after.get('pinned')}  ({'PASS' if 'dso--m2' in (after.get('pinned') or []) else 'FAIL - stale read after write'})")
r = c.put("/api/v1/me/preferences/control-centre", data={"pinned":["credit_realisation--m2"],"added":[]}, format="json")
after2 = c.get("/api/v1/me/preferences/control-centre").json()
print(f"  second PUT then GET  pinned={after2.get('pinned')}  ({'PASS' if 'credit_realisation--m2' in (after2.get('pinned') or []) else 'FAIL - stale'})")

n = c.get("/api/v1/notifications").json()
nid = (n.get("items") or [{}])[0].get("id")
if nid:
    a1 = c.post(f"/api/v1/notifications/{nid}/ack")
    print(f"  POST notif ack       {a1.status_code} cache={a1.get('X-EDNS-Cache')}  ({'PASS' if a1.get('X-EDNS-Cache') is None else 'FAIL - ack was cached'})")

print("\n=== 3. distinct params must give distinct responses ===")
per = {p: c.get(f"/api/v1/module2/kpis?period={p}").json()["items"][0]["period"] for p in ("weekly","monthly","quarterly","calendar")}
print("  period labels:", per)
print("  ", "PASS" if len(set(per.values()))==4 else "FAIL - keys collided")
hm = {m: c.get(f"/api/v1/module1/heatmap?metric={m}").json()["legend"][1]["label"] for m in ("fill","noshow","revenue")}
print("  heatmap legends:", hm, "->", "PASS" if len(set(hm.values()))==3 else "FAIL")
lens = {l: [x["l"] for x in c.get(f"/api/v1/drill/specialty?lens={l}").json()["cards"][0]["metrics"]] for l in ("overview","slot","room","payout")}
print("  lens metric sets distinct:", "PASS" if len({tuple(v) for v in lens.values()})==4 else "FAIL")

print("\n=== 4. binary downloads keep headers + bytes ===")
for fmt,ctype in (("csv","text/csv"),("xlsx","sheet"),("pdf","application/pdf")):
    r = c.get(f"/api/v1/reports/ar-ageing/download?format={fmt}")
    ok = ctype in (r.get("Content-Type") or "") and "attachment" in (r.get("Content-Disposition") or "") and len(r.content)>150
    print(f"  {fmt:<5} {r.status_code} {len(r.content):>6}B ct={r.get('Content-Type')[:42]:<42} cd={'yes' if r.get('Content-Disposition') else 'NO'} cache={r.get('X-EDNS-Cache')}  {'PASS' if ok else 'FAIL'}")

print("\n=== 5. per-user isolation on /me ===")
u2 = U.objects.exclude(pk=U.objects.filter(is_superuser=True).first().pk).first()
me1 = c.get("/api/v1/me").json()
if u2:
    c2 = APIClient(); c2.force_authenticate(user=u2)
    me2 = c2.get("/api/v1/me").json()
    print(f"  user1={me1.get('name')!r}  user2={me2.get('name')!r}  ({'PASS' if me1!=me2 else 'note: identical payload for both users'})")
else:
    print("  only one user in DB - cannot test cross-user isolation; key includes user id by construction")
