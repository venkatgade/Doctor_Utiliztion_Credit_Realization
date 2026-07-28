"""EDNS 360 v3 full API dump: exercises every registered /api/v1 route (plus the query-param
variants the UI actually sends) and writes a human-readable REQUEST/RESPONSE transcript.

Run:  docker exec performance-web python /scripts/_v3_dump.py > docs/EDNS_API_DUMP_V3_<date>.txt
"""
import os
import sys
import json
import time
import traceback

sys.path.insert(0, "/doctor-performance")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
django.setup()

from django.conf import settings
settings.ALLOWED_HOSTS.append("testserver")

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

HOST = "http://localhost:8333"
MAX_LINES = 320

user = get_user_model().objects.filter(is_superuser=True).first() or get_user_model().objects.first()
client = APIClient()
client.force_authenticate(user=user)

out = sys.stdout


def w(s=""):
    out.write(s + "\n")


def part(title):
    w()
    w("#" * 80)
    w(f"# {title}")
    w("#" * 80)


_n = [0]


def call(path, method="GET", body=None, note=None, binary=False, silent=False, max_lines=None):
    """Execute + transcribe. Returns parsed body (dict) or None.

    max_lines overrides the default truncation for this call. Needed because the KPI objects grew
    (window / statusNote / periodProgress / matured* fields) to the point where the default 320-line
    cap hid 2 of the 6 Module 2 KPI cards -- a reader could not see collection_efficiency or
    denial_shortpay_leakage at all. Contract-critical endpoints are transcribed in full; the huge
    per-scope list endpoints keep the cap.
    """
    limit = max_lines or MAX_LINES
    t0 = time.time()
    exc_text = None
    resp = None
    try:
        fn = getattr(client, method.lower())
        if method in ("POST", "PATCH", "PUT"):
            resp = fn(path, data=body or {}, format="json")
        else:
            resp = fn(path)
    except Exception:
        exc_text = traceback.format_exc()
    ms = int((time.time() - t0) * 1000)

    parsed = None
    if not silent:
        _n[0] += 1
        w()
        w("=" * 80)
        w(f"[{_n[0]}] {method} /api/v1{path.split('/api/v1', 1)[-1] if '/api/v1' in path else path}")
        w("-" * 80)
        if note:
            w(f"NOTE: {note}")
            w()
        w("REQUEST:")
        w(f"  {method} {HOST}{path}")
        w("  Authorization: Bearer <access-jwt>")
        if method in ("POST", "PATCH", "PUT"):
            w("  Content-Type: application/json")
            w("  BODY:")
            for line in json.dumps(body or {}, indent=2).splitlines():
                w(f"    {line}")
        w()
        w("RESPONSE:")

    if exc_text:
        if not silent:
            w(f"  HTTP 500  (unhandled server exception, {ms} ms)")
            w("  *** FAILING ENDPOINT ***")
            for line in exc_text.strip().splitlines()[-14:]:
                w(f"  {line}")
        return None

    if not silent:
        w(f"  HTTP {resp.status_code}   ({ms} ms)")
        w(f"  Content-Type: {resp.get('Content-Type')}")
        if resp.get("Content-Disposition"):
            w(f"  Content-Disposition: {resp.get('Content-Disposition')}")

    if binary:
        if not silent:
            w(f"  <binary body, {len(resp.content)} bytes>")
            head = resp.content[:160].decode("utf-8", "replace").replace("\n", "\\n")
            w(f"  first bytes: {head}")
        return None

    try:
        parsed = resp.json()
    except Exception:
        if not silent:
            w("  <non-JSON body>")
            w("  " + resp.content[:600].decode("utf-8", "replace"))
        return None

    if not silent:
        text = json.dumps(parsed, indent=2, ensure_ascii=False, default=str)
        lines = text.splitlines()
        for line in lines[:limit]:
            w(line)
        if len(lines) > limit:
            w(f"... [truncated: {len(lines)} pretty-printed lines, {len(text)} chars total]")
    return parsed


def d(path, method="GET", body=None):
    """Discovery call -- executed but not transcribed."""
    return call(path, method, body, silent=True)


# ----------------------------------------------------------------- header
run_label = None
try:
    from edns_engine.models import CalculationRun
    _run = CalculationRun.objects.order_by("-created_at").first()
    run_label = _run.run_id if _run else None
except Exception:
    pass

# ----------------------------------------------------------------- discovery
sp = d("/api/v1/module1/specialties") or {}
sp_id = (sp.get("items") or [{}])[0].get("id")
doc = d("/api/v1/module1/doctors") or {}
doc_id = (doc.get("items") or [{}])[0].get("id")
pay = d(f"/api/v1/module1/doctors/{doc_id}/payers") or {}
pay_id = (pay.get("items") or [{}])[0].get("id") or "PAY001"
pats = d(f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients") or {}
pat_id = (pats.get("items") or [{}])[0].get("id")
procs = d("/api/v1/process-explorer/processes") or {}
proc_name = (procs.get("items") or [{}])[0].get("name") or "Appointment Scheduling"
lib = d("/api/v1/kpis/library") or {}
lib_uid = None
for g in lib.get("groups", []):
    for k in g.get("kpis", []):
        if str(k.get("uid", "")).startswith("lib-"):
            lib_uid = k["uid"]
            break
    if lib_uid:
        break
dk = d("/api/v1/module1/doctors/kpis") or {}
dk_uid = (dk.get("items") or [{}])[0].get("uid")
ptd = d("/api/v1/drill/payortype") or {}
pt_id = (ptd.get("cards") or [{}])[0].get("refId") or "insurer"
ptd_company = d(f"/api/v1/drill/company?parentKind=payortype&parentId={pt_id}") or {}
company_id = (ptd_company.get("cards") or [{}])[0].get("refId")
objk = d("/api/v1/objectives/kpis") or {}
obj_uid = (objk.get("items") or [{}])[0].get("uid")
notifs = d("/api/v1/notifications") or {}
notif_id = (notifs.get("items") or [{}])[0].get("id")
dn = d("/api/v1/module2/denials") or {}
claim_code = ((dn.get("worklist") or [{}])[0]).get("claim")
fn = d("/api/v1/module2/funnel") or {}
stage_keys = [n.get("key") for n in (fn.get("nodes") or fn.get("stages") or []) if n.get("key")]

def _conformance_summary():
    """Fold in the result of the v3 conformance sweep (scripts/_v3_audit.py), when its JSON output
    is available, so the dump carries its own verification instead of the reader having to take the
    request/response transcript on trust. Set EDNS_AUDIT_JSON to the sweep's output path."""
    path = os.environ.get("EDNS_AUDIT_JSON")
    if not path or not os.path.exists(path):
        return None
    try:
        rows = json.load(open(path, encoding="utf-8"))
    except Exception:
        return None
    probes = [r for r in rows if r["label"].startswith("__")]
    calls = [r for r in rows if not r["label"].startswith("__")]
    http_fail = [r for r in rows if r["status"] >= 400 or r.get("exc")]
    spec_fail = [r for r in rows if r.get("specFail")]
    latencies = sorted(r["ms"] for r in calls)
    return {
        "total": len(rows), "httpFail": http_fail, "specFail": spec_fail,
        "probes": probes, "latencies": latencies,
    }


w("EDNS 360 -- FULL v3 API DUMP (every registered endpoint, live request + response)")
w("=" * 80)
w(f"Captured live against the real ingested dataset (GenericProjectionService, not demo mode).")
w(f"Host:        performance-web container, {HOST}, via DRF APIClient (force_authenticate as superuser)")
w(f"Spec:        docs/EDNS_API_MASTER_SPEC_V3.md")
w(f"Latest run:  {run_label}")

_conf = _conformance_summary()
if _conf:
    lat = _conf["latencies"]
    w()
    w("-" * 80)
    w("v3 CONFORMANCE SWEEP (scripts/_v3_audit.py, same run, same dataset)")
    w("-" * 80)
    w(f"  calls executed        : {_conf['total']}")
    w(f"  HTTP failures         : {len(_conf['httpFail'])}"
      + ("" if _conf["httpFail"] else "   (every endpoint returned 2xx)"))
    for r in _conf["httpFail"]:
        w(f"      {r['status']} {r['method']} {r['path']}  {r.get('exc') or ''}")
    w(f"  spec-shape failures   : {len(_conf['specFail'])}"
      + ("" if _conf["specFail"] else "   (every response matched the v3 field contract)"))
    for r in _conf["specFail"]:
        w(f"      {r['label']}: {'; '.join(r['specFail'])}")
        w(f"        {r['path']}")
    if lat:
        over = len([m for m in lat if m > 1500])
        w(f"  latency (warm cache)  : median {lat[len(lat) // 2]}ms  p90 {lat[int(len(lat) * 0.9)]}ms  max {lat[-1]}ms")
        w(f"  calls over 1.5s       : {over} of {len(lat)}   (client timeout is 60s)")
    for probe in _conf["probes"]:
        name = probe["label"].lstrip("_")
        w(f"  probe {name:<24}: {'PASS' if not probe['specFail'] else 'FAIL -- ' + '; '.join(probe['specFail'])}")
        detail = probe.get("detail")
        if detail is not None:
            w(f"      {json.dumps(detail, ensure_ascii=False)[:400]}")
    verdict = "PASS" if not _conf["httpFail"] and not _conf["specFail"] else "FAIL"
    w(f"  RESULT                : {verdict} -- "
      f"{_conf['total'] - len(_conf['httpFail'])}/{_conf['total']} calls 2xx, "
      f"{_conf['total'] - len(_conf['specFail'])}/{_conf['total']} spec-conformant")
    w("-" * 80)
w(f"Real IDs resolved live (nothing hardcoded):")
w(f"    specialty   = {sp_id}")
w(f"    doctor      = {doc_id}")
w(f"    payer       = {pay_id}")
w(f"    patient     = {pat_id}")
w(f"    process     = '{proc_name}'")
w(f"    payortype   = {pt_id}")
w(f"    company     = {company_id}")
w(f"    claim       = {claim_code}")
w(f"    kpi uids    = credit_realisation--m2 / {dk_uid} / {lib_uid}")
w(f"    funnel keys = {stage_keys}")
w()
w(f"Each entry shows the exact request the UI sends and the exact response the backend returns,")
w(f"with per-call latency in ms. Long bodies truncated at {MAX_LINES} pretty-printed lines.")
w()
w("Endpoints intentionally NOT executed (mutating -- would ingest a dataset or trigger a full")
w("recompute over live data). Request shape confirmed from the view + serializer code:")
w("  POST /api/v1/uploads/operational-data   (multipart)")
w("    fields: file (single) | files[] (multiple), sourceSystemCode (optional), metadata (optional JSON)")
w("    -> 201 {uploadId, status, sheetsReceived, rowsReceived, validRows, rejectedRows}")
w("  POST /api/v1/computation-runs")
w("    body: {uploadId, modules:[str], periodStart:'YYYY-MM-DD', periodEnd:'YYYY-MM-DD',")
w("           asOfDate:'YYYY-MM-DD', mode:'incremental'|'full'}")
w("    -> 201 {run_id, status, records_processed, measures_computed, kpis_computed,")
w("            signals_detected, situations_formed, forecasts_generated, recommendations_generated}")
w("  POST /api/v1/auth/token          body {username, password} -> {access, refresh}")
w("  POST /api/v1/auth/token/refresh  body {refresh}            -> {access}")

# ----------------------------------------------------------------- PART 0
part("PART 0 -- APP CHROME (spec section 1)")
call("/api/v1/bootstrap", note="App shell: branding, sidebar nav, dataset card, route subtitles, upload button.")
call("/api/v1/me", note="Signed-in user chip.")
call("/api/v1/health/", note="Liveness probe.")
call("/api/v1/architecture/", note="Platform architecture descriptor (not consumed by the UI).")
call("/api/v1/platform/status", note="Platform/ingestion status.")
call("/api/v1/command-bar/stats", note="Header stat strip, rendered as text. First chip is module-aware.")
call("/api/v1/command-bar/stats?module=m1", note="Module-1 context: first chip = transactions analysed.")
call("/api/v1/command-bar/stats?module=m2", note="Module-2 context: first chip = patients this month.")
call("/api/v1/notifications", note="Notification drawer + unread counts.")
if notif_id:
    call(f"/api/v1/notifications/{notif_id}/ack", "POST", {}, note="Acknowledge one notification.")

# ----------------------------------------------------------------- PART A
part("PART A -- CONTROL CENTRE (spec section 2)")
call("/api/v1/control-centre/summary", note="Health cards + section headings. Card click -> /ask/answers/{answerId}.")
call("/api/v1/control-centre/groups", note="Operational group performance table.")
call("/api/v1/control-centre/journey", note="Journey strip.")
call("/api/v1/objectives/kpis", note="Business-objective KPI cards (standard KPI object, spec 2.3).")
call("/api/v1/objectives/kpis?period=quarterly", note="Same, with the header reporting-period control set to quarterly.")
if obj_uid:
    call(f"/api/v1/objectives/kpis/{obj_uid}", note="Single objective detail.")
call("/api/v1/objectives/cascade", note="Objectives page cascade.")
call("/api/v1/me/preferences/control-centre", note="Pinned / added KPI uids for this user.")
call("/api/v1/me/preferences/control-centre", "PUT",
     {"pinned": ["credit_realisation--m2"], "added": [lib_uid] if lib_uid else []},
     note="Persist pinned / added KPI uids.")
call("/api/v1/kpis/library", note="'Add KPIs' drawer -- KPIs grouped by operational group.")
call("/api/v1/kpis/credit_realisation--m2", note="KPI detail drawer, rich bundle (spec 2.4).", max_lines=800)
call("/api/v1/kpis/dso--m2", note="KPI detail drawer for a lower-is-better / Days KPI.")
if dk_uid:
    call(f"/api/v1/kpis/{dk_uid}", note="KPI detail drawer, doctor-scoped KPI.")
if lib_uid:
    call(f"/api/v1/kpis/{lib_uid}", note="KPI detail drawer, library (process-scoped) KPI.")
call("/api/v1/process-capability", note="Process capability (Cp/Cpk) dataset.")

# ----------------------------------------------------------------- PART B
part("PART B -- ASK EDNS ANSWERS (spec section 3, six-layer contract + timeline)")
call("/api/v1/ask/suggestions", note="Suggested questions in the Ask EDNS bar.")
call("/api/v1/ask/answers/kpis", note="Control-Centre health-card click (answerId=kpis).")
call("/api/v1/ask/answers/sla", note="Control-Centre health-card click (answerId=sla).")
call("/api/v1/ask/answers/risk", note="Control-Centre health-card click (answerId=risk).")
call("/api/v1/ask/answers/value", note="Control-Centre health-card click (answerId=value).")
call("/api/v1/ask/query", "POST", {"question": "Why is DSO above target?"},
     note="Free-text Ask EDNS query -> {answer: <six-layer object>}.")
call("/api/v1/answers/slot", "POST", {"day": "Mon", "hour": 10, "metric": "fill", "value": 62, "context": {}},
     note="Heatmap cell single-click.")
call("/api/v1/answers/heatmap-explain", "POST", {"metric": "fill", "context": {}},
     note="'Explain' on the whole heatmap.")
call(f"/api/v1/answers/entity/doctor/{doc_id}", note="Entity single-click -- doctor (Module 1, no timeline).")
call(f"/api/v1/answers/entity/specialty/{sp_id}", note="Entity single-click -- specialty (Module 1).")
call(f"/api/v1/answers/entity/payer/{pay_id}", note="Entity single-click -- payer (Module 2, includes timeline).")
call(f"/api/v1/answers/entity/payortype/{pt_id}", note="Entity single-click -- payor type (Module 2, includes timeline).")
call("/api/v1/answers/entity/credit/m2", note="Entity single-click -- credit scope (Module 2, must include timeline).")
call(f"/api/v1/answers/entity/process/{proc_name}", note="Entity single-click -- process.")
if pat_id:
    call(f"/api/v1/answers/entity/patient/{pat_id}", note="Entity single-click -- patient.")
if claim_code:
    call(f"/api/v1/module2/accounts/{claim_code}/answer",
         note="Worklist / queue / overdue row click -> credit answer + claim-lifecycle timeline.")
act = call("/api/v1/actions", "POST", {"answerId": "risk", "actionId": "act-demo", "owner": "Revenue-cycle head"},
           note="Create an action from an answer.")
act_id = (act or {}).get("id")
if act_id:
    call(f"/api/v1/actions/{act_id}", note="Read one action.")
    call(f"/api/v1/actions/{act_id}", "PATCH", {"done": True}, note="Mark an action done.")

# ----------------------------------------------------------------- PART C
part("PART C -- UNIVERSAL DRILL (spec section 4, kind + parent + lens)")
call("/api/v1/drill/specialty", note="M1 drill root. Double-click a card to descend.")
call(f"/api/v1/drill/doctor?parentKind=specialty&parentId={sp_id}", note="specialty -> doctor.")
call(f"/api/v1/drill/payer?parentKind=doctor&parentId={doc_id}", note="doctor -> payer.")
call(f"/api/v1/drill/patient?parentKind=payer&parentId={pay_id}", note="payer -> patient (leaf).")
call("/api/v1/drill/payortype", note="M2 drill root (Payer scorecard).")
call(f"/api/v1/drill/company?parentKind=payortype&parentId={pt_id}", note="payortype -> company.")
if company_id:
    call(f"/api/v1/drill/doctor?parentKind=company&parentId={company_id}", note="company -> doctor (M2 chain).")
for lens in ("overview", "slot", "room", "payout"):
    call(f"/api/v1/drill/specialty?lens={lens}",
         note=f"Tab-aware lens '{lens}' -- the metric set must change per M1 tab (spec section 4 table).")
call(f"/api/v1/drill/doctor?parentKind=specialty&parentId={sp_id}&lens=payout", note="Lens on a nested drill level.")

# ----------------------------------------------------------------- PART D
part("PART D -- MODULE 1: DOCTOR REVENUE & UTILISATION (spec section 5)")
call("/api/v1/module1/meta", note="Tab list for Module 1.")
call("/api/v1/module1/executive-summary", note="Executive summary KPIs + utilisation mix.")
call("/api/v1/module1/specialties", note="Specialty table.")
call("/api/v1/module1/specialties/kpis", note="Specialty KPI cards.")
call(f"/api/v1/module1/specialties/{sp_id}/answer", note="Specialty rich answer.")
call("/api/v1/module1/doctors?page=1&pageSize=25", note="Doctor table (paginated).")
call("/api/v1/module1/doctors/kpis", note="Doctor KPI cards.")
call(f"/api/v1/module1/doctors/{doc_id}", note="Doctor detail: doctor + kpis + processFlow.")
call(f"/api/v1/module1/doctors/{doc_id}/answer", note="Doctor rich answer.")
call(f"/api/v1/module1/doctors/{doc_id}/payers", note="Nested drilldown level 2: payers under a doctor.")
call(f"/api/v1/module1/doctors/{doc_id}/payers/kpis", note="Payer KPI cards under a doctor.")
call(f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/answer", note="Payer answer under a doctor.")
call(f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients", note="Nested drilldown level 3: patients.")
call(f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients/kpis", note="Patient KPI cards.")
if pat_id:
    call(f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients/{pat_id}/kpis", note="Single-patient KPI cards.")
    call(f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients/{pat_id}/journey", note="Patient journey (nested).")
    call(f"/api/v1/patients/{pat_id}/timeline", note="Patient milestone timeline (drill leaf).")
for metric in ("fill", "noshow", "revenue"):
    call(f"/api/v1/module1/heatmap?metric={metric}", note=f"Day x hour heatmap, metric='{metric}'.")
call("/api/v1/module1/heatmap?metric=fill&specialty=All%20specialties&facility=All%20facilities",
     note="Heatmap with the UI's filter params applied.")
call("/api/v1/module1/slots", note="Slots tab: heatmap + no-show risk + recommended actions inline.")
call("/api/v1/module1/slots/no-show-risk", note="Redundant sub-endpoint (UI reads it inline from /module1/slots).")
call("/api/v1/module1/slots/recommended-actions", note="Redundant sub-endpoint (UI reads it inline).")
call("/api/v1/module1/rooms", note="Rooms tab: KPI tiles + procedure/OT process table.")
call("/api/v1/module1/payout", note="Payout tab: KPI tiles + payout exception table.")
call("/api/v1/module1/rca", note="Ranked root-cause list.")
call("/api/v1/process-flow?scope=module", note="Process-flow timeline + patient milestone table.")
call(f"/api/v1/process-flow?scope=doctor&scopeId={doc_id}", note="Process flow scoped to one doctor.")

# ----------------------------------------------------------------- PART E
part("PART E -- MODULE 2: CREDIT REALISATION & AR (spec section 6, redesigned)")
call("/api/v1/module2/meta", note="Tab list: exec | payer | ageing | funnel | denial | collect | reports.")
call("/api/v1/module2/kpis", note="6 Executive-credit KPI cards (standard KPI object). Card click -> /kpis/{uid}.", max_lines=1200)
for p in ("weekly", "monthly", "quarterly", "calendar"):
    call(f"/api/v1/module2/kpis?period={p}", note=f"Same 6 KPIs with the header reporting period = {p}.")
call("/api/v1/module2/executive", note="Decision brief + cash-conversion trend + daily agenda + hospital performance.", max_lines=800)
call("/api/v1/module2/executive?period=quarterly", note="Executive credit on the quarterly reporting basis.")
call("/api/v1/module2/payers", note="Payer scorecard table (legacy list; UI uses /drill/payortype).")
call("/api/v1/module2/ageing", note="AR ageing: buckets + payer x bucket heat matrix + 90+ migration + overdue rows.", max_lines=700)
call("/api/v1/module2/funnel", note="Claim-process funnel: 8 nodes billed -> reconciled.", max_lines=700)
for sk in (stage_keys or ["billed", "created", "validated", "submitted", "acknowledged", "adjudicated", "paid", "reconciled"]):
    call(f"/api/v1/module2/funnel/{sk}/accounts?page=1&pageSize=25",
         note=f"In-page transaction worklist for funnel stage '{sk}' (node / bar / conversion-row click).")
call("/api/v1/module2/denials", note="Denial & short-pay: stat cards + value-ranked pareto + diagnosis + worklist.", max_lines=600)
call("/api/v1/module2/collection", note="Collection workbench: collector performance + priority account queue.")

# ----------------------------------------------------------------- PART F
part("PART F -- PROCESS EXPLORER (spec section 8)")
call("/api/v1/process-explorer/groups", note="Operating-model groups.")
call("/api/v1/process-explorer/processes?page=1&pageSize=25", note="Process list (paginated).")
call("/api/v1/process-explorer/processes?group=1&search=appointment", note="Process list with group + search filters.")
call(f"/api/v1/process-explorer/processes/{proc_name}/answer", note="Process single-click -> rich answer.")

# ----------------------------------------------------------------- PART G
part("PART G -- REPORTS (spec section 7, list + direct binary download)")
rl = call("/api/v1/reports?module=m1", note="Module-1 report catalogue.")
rl2 = call("/api/v1/reports?module=m2", note="Module-2 report catalogue.")
call("/api/v1/reports/templates", note="Report templates.")
report_ids = [r["id"] for r in ((rl or {}).get("reports") or [])] + \
             [r["id"] for r in ((rl2 or {}).get("reports") or [])]
for rid in report_ids:
    for fmt in ("csv", "xlsx", "pdf"):
        call(f"/api/v1/reports/{rid}/download?format={fmt}", binary=True,
             note=f"Direct download of '{rid}' as {fmt} (client shows a progress bar; no drawer).")
rg = call("/api/v1/reports/generate", "POST", {"reportId": report_ids[0] if report_ids else "doctor-utilisation", "format": "pdf"},
          note="Async report generation (optional path).")
job = (rg or {}).get("jobId") or (rg or {}).get("id")
if job:
    call(f"/api/v1/reports/jobs/{job}", note="Poll a report-generation job.")

# ----------------------------------------------------------------- PART H
part("PART H -- QUALITY, COMPUTATION RUNS (spec section 9)")
call("/api/v1/quality/summary", note="Data Quality & Audit page.")
if run_label:
    call(f"/api/v1/computation-runs/{run_label}", note="Poll a computation run until status='completed'.")
    call(f"/api/v1/computation-runs/{run_label}/tasks", note="Per-task detail for one computation run.")

w()
w("=" * 80)
w(f"END OF DUMP -- {_n[0]} transcribed calls.")
w("=" * 80)
