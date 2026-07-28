"""Latency as a real user sees it: cache already warmed by warm_edns_cache."""
import os, sys, time
sys.path.insert(0, "/doctor-performance")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django; django.setup()
from django.conf import settings; settings.ALLOWED_HOSTS.append("testserver")
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
c = APIClient(); c.force_authenticate(user=get_user_model().objects.filter(is_superuser=True).first())
EPS = [("GET","/api/v1/bootstrap",None),("GET","/api/v1/command-bar/stats",None),
 ("GET","/api/v1/control-centre/summary",None),("GET","/api/v1/objectives/kpis",None),
 ("GET","/api/v1/objectives/cascade",None),("GET","/api/v1/kpis/library",None),
 ("GET","/api/v1/kpis/credit_realisation--m2",None),("GET","/api/v1/kpis/dso--m2",None),
 ("GET","/api/v1/module1/executive-summary",None),("GET","/api/v1/module1/specialties",None),
 ("GET","/api/v1/module1/specialties/kpis",None),("GET","/api/v1/module1/doctors?page=1&pageSize=25",None),
 ("GET","/api/v1/module1/doctors/kpis",None),("GET","/api/v1/module1/slots",None),
 ("GET","/api/v1/module1/heatmap?metric=fill",None),("GET","/api/v1/module1/heatmap?metric=noshow",None),
 ("GET","/api/v1/module1/rooms",None),("GET","/api/v1/module1/payout",None),
 ("GET","/api/v1/module2/kpis",None),("GET","/api/v1/module2/executive",None),
 ("GET","/api/v1/module2/ageing",None),("GET","/api/v1/module2/funnel",None),
 ("GET","/api/v1/module2/funnel/paid/accounts?page=1&pageSize=25",None),
 ("GET","/api/v1/module2/denials",None),("GET","/api/v1/module2/collection",None),
 ("GET","/api/v1/drill/specialty",None),("GET","/api/v1/drill/specialty?lens=slot",None),
 ("GET","/api/v1/drill/payortype",None),("GET","/api/v1/process-capability",None),
 ("GET","/api/v1/process-flow?scope=module",None),("GET","/api/v1/quality/summary",None),
 ("GET","/api/v1/ask/answers/risk",None),
 ("POST","/api/v1/ask/query",{"question":"Why is generic realisation low?"})]
print(f"{'ms':>7}  st  ENDPOINT")
slow=[]; tot=0
for m,p,b in EPS:
    t=time.time()
    r=c.post(p,data=b or {},format="json") if m=="POST" else c.get(p)
    ms=int((time.time()-t)*1000); tot+=ms
    if ms>1500: slow.append((ms,p))
    print(f"{ms:>7}  {r.status_code}  {m} {p}")
print(f"\nTOTAL {tot}ms across {len(EPS)} warm calls | >1.5s: {len(slow)}")
for ms,p in slow: print("   SLOW",ms,p)
