"""One-shot script: hits every registered GET endpoint (status-only, no need for full bodies)
to confirm nothing broke across this session's changes (scope-anchoring fix, module2 v3
rewrite, lens, timeline, account-answer, funnel/denials rescoping). Prints one line per
endpoint: STATUS PATH. Not a management command on purpose -- delete after use.
"""
import os
import sys

sys.path.insert(0, "/doctor-performance")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
django.setup()

from django.conf import settings
settings.ALLOWED_HOSTS.append("testserver")

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

User = get_user_model()
user = User.objects.filter(is_superuser=True).first() or User.objects.first()
client = APIClient()
client.force_authenticate(user=user)

results = []


def call(method, path, body=None):
    fn = getattr(client, method.lower())
    try:
        if method in ("POST", "PATCH", "PUT"):
            resp = fn(path, data=body or {}, format="json")
        else:
            resp = fn(path)
        results.append((resp.status_code, method, path))
        print(f"{resp.status_code} {method} {path}", flush=True)
    except Exception as exc:
        results.append(("ERR", method, path))
        print(f"ERR {method} {path} -- {exc}", flush=True)


# discovery
call("GET", "/api/v1/module1/specialties")
call("GET", "/api/v1/module1/doctors")
call("GET", "/api/v1/process-explorer/processes")
call("GET", "/api/v1/kpis/library")

# Part 0
call("GET", "/api/v1/bootstrap")
call("GET", "/api/v1/me")
call("GET", "/api/v1/health/")
call("GET", "/api/v1/architecture/")
call("GET", "/api/v1/platform/status")
call("GET", "/api/v1/command-bar/stats")
call("GET", "/api/v1/notifications")

# Control Centre
call("GET", "/api/v1/control-centre/summary")
call("GET", "/api/v1/control-centre/groups")
call("GET", "/api/v1/control-centre/journey")
call("GET", "/api/v1/objectives/kpis")
call("GET", "/api/v1/objectives/cascade")
call("GET", "/api/v1/me/preferences/control-centre")

# Module 1
call("GET", "/api/v1/module1/meta")
call("GET", "/api/v1/module1/executive-summary")
call("GET", "/api/v1/module1/specialties")
call("GET", "/api/v1/module1/specialties/kpis")
call("GET", "/api/v1/module1/doctors")
call("GET", "/api/v1/module1/doctors/kpis")
call("GET", "/api/v1/module1/heatmap")
call("GET", "/api/v1/module1/slots")
call("GET", "/api/v1/module1/slots/no-show-risk")
call("GET", "/api/v1/module1/slots/recommended-actions")
call("GET", "/api/v1/module1/rooms")
call("GET", "/api/v1/module1/payout")
call("GET", "/api/v1/module1/rca")
call("GET", "/api/v1/process-flow?scope=module")

# Module 2 (the ones just rewritten/fixed this session)
call("GET", "/api/v1/module2/meta")
call("GET", "/api/v1/module2/executive")
call("GET", "/api/v1/module2/kpis")
call("GET", "/api/v1/module2/payers")
call("GET", "/api/v1/module2/ageing")
call("GET", "/api/v1/module2/funnel")
call("GET", "/api/v1/module2/denials")
call("GET", "/api/v1/module2/collection")
call("GET", "/api/v1/kpis/credit_realisation--m2")
call("GET", "/api/v1/kpis/dso--m2")

# Process Explorer / KPI library
call("GET", "/api/v1/process-explorer/groups")
call("GET", "/api/v1/process-explorer/processes")
call("GET", "/api/v1/process-capability")
call("GET", "/api/v1/kpis/library")

# Ask EDNS
call("GET", "/api/v1/ask/suggestions")
call("GET", "/api/v1/ask/answers/risk")

# Drill (incl. new lens param)
call("GET", "/api/v1/drill/specialty")
call("GET", "/api/v1/drill/specialty?lens=slot")
call("GET", "/api/v1/drill/specialty?lens=room")
call("GET", "/api/v1/drill/specialty?lens=payout")
call("GET", "/api/v1/drill/payortype")

# Reports / Quality
call("GET", "/api/v1/reports?module=m1")
call("GET", "/api/v1/reports?module=m2")
call("GET", "/api/v1/reports/templates")
call("GET", "/api/v1/quality/summary")

bad = [r for r in results if r[0] not in (200, 201)]
print()
print(f"TOTAL: {len(results)}  BAD: {len(bad)}")
for r in bad:
    print("  BAD:", r)
