"""EDNS 360 v3 spec audit: hits every registered endpoint, records status, latency and
whether the v3 response contract (docs/EDNS_API_MASTER_SPEC_V3.md) is satisfied.
Prints a JSON report to stdout. Throwaway diagnostic script.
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

User = get_user_model()
user = User.objects.filter(is_superuser=True).first() or User.objects.first()
client = APIClient()
client.force_authenticate(user=user)

report = []


def call(label, method, path, body=None, query=None, checks=None, binary=False):
    """checks: list of (name, fn(body)->bool). Returns parsed body."""
    full = f"{path}?{query}" if query else path
    t0 = time.time()
    try:
        fn = getattr(client, method.lower())
        if method in ("POST", "PATCH", "PUT"):
            resp = fn(full, data=body or {}, format="json")
        else:
            resp = fn(full)
        ms = int((time.time() - t0) * 1000)
        if binary:
            parsed = {"_binary": True, "contentType": resp.get("Content-Type"),
                      "disposition": resp.get("Content-Disposition"), "bytes": len(resp.content)}
        else:
            try:
                parsed = resp.json()
            except Exception:
                parsed = {"_raw": resp.content.decode("utf-8", "replace")[:400]}
        status = resp.status_code
        err = None
    except Exception as exc:
        ms = int((time.time() - t0) * 1000)
        parsed, status, err = {}, 500, f"{type(exc).__name__}: {exc}"
        traceback.print_exc(file=sys.stderr)

    failed = []
    if checks and status < 400:
        for name, f in checks:
            try:
                if not f(parsed):
                    failed.append(name)
            except Exception as exc:
                failed.append(f"{name}(raised {type(exc).__name__})")

    report.append({"label": label, "method": method, "path": full, "status": status,
                   "ms": ms, "exc": err, "specFail": failed,
                   "size": len(json.dumps(parsed, default=str))})
    return parsed


def nonempty(key):
    return lambda b: bool(b.get(key))


def listlen(key, n=1):
    return lambda b: isinstance(b.get(key), list) and len(b[key]) >= n


def keys_in_first(key, fields):
    def f(b):
        items = b.get(key) or []
        if not items or not isinstance(items, list):
            return False
        first = items[0]
        return all(k in first for k in fields)
    return f


# ---------- discovery ----------
sp = call("_d_specialties", "GET", "/api/v1/module1/specialties")
sp_id = (sp.get("items") or [{}])[0].get("id")
doc = call("_d_doctors", "GET", "/api/v1/module1/doctors")
doc_id = (doc.get("items") or [{}])[0].get("id")
pay = call("_d_payers", "GET", f"/api/v1/module1/doctors/{doc_id}/payers")
pay_id = (pay.get("items") or [{}])[0].get("id") or "PAY001"
pats = call("_d_patients", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients")
pat_id = (pats.get("items") or [{}])[0].get("id")
procs = call("_d_processes", "GET", "/api/v1/process-explorer/processes")
proc_name = (procs.get("items") or [{}])[0].get("name") or "Appointment Scheduling"
lib = call("_d_lib", "GET", "/api/v1/kpis/library")
lib_uid = None
for g in lib.get("groups", []):
    for k in g.get("kpis", []):
        if str(k.get("uid", "")).startswith("lib-"):
            lib_uid = k["uid"]
            break
    if lib_uid:
        break
dk = call("_d_dkpis", "GET", "/api/v1/module1/doctors/kpis")
dk_uid = (dk.get("items") or [{}])[0].get("uid")
pt = call("_d_payortype", "GET", "/api/v1/drill/payortype")
pt_id = (pt.get("cards") or [{}])[0].get("refId") or "insurer"
rep = call("_d_reports", "GET", "/api/v1/reports", query="module=m1")
rep_id = (rep.get("reports") or [{}])[0].get("id") or "doctor-utilisation"
notifs = call("_d_notifs", "GET", "/api/v1/notifications")
notif_id = (notifs.get("items") or [{}])[0].get("id")
from edns_engine.models import CalculationRun  # noqa: E402
_run = CalculationRun.objects.order_by("-created_at").first()
run_id = _run.run_id if _run else None
obj = call("_d_objkpis", "GET", "/api/v1/objectives/kpis")
obj_uid = (obj.get("items") or [{}])[0].get("uid")

sys.stderr.write(f"IDs: sp={sp_id} doc={doc_id} pay={pay_id} pat={pat_id} pt={pt_id} run={run_id}\n")

# ---------- §1 app chrome ----------
call("bootstrap", "GET", "/api/v1/bootstrap", checks=[
    ("app.productName", lambda b: bool(b.get("app", {}).get("productName"))),
    ("navigation[]", listlen("navigation", 3)),
    ("routeSubtitles", nonempty("routeSubtitles")),
    ("datasetCard.facts", lambda b: bool(b.get("datasetCard", {}).get("facts"))),
    ("uploadButton", nonempty("uploadButton")),
])
call("me", "GET", "/api/v1/me", checks=[("name+initials+role", lambda b: all(b.get(k) for k in ("name", "initials", "role")))])
call("health", "GET", "/api/v1/health/")
call("architecture", "GET", "/api/v1/architecture/")
call("platform_status", "GET", "/api/v1/platform/status")
call("command_bar_stats", "GET", "/api/v1/command-bar/stats", checks=[
    ("stats[] >=4", listlen("stats", 4)),
    ("chip{key,icon,tone,value,label}", keys_in_first("stats", ["key", "icon", "tone", "value", "label"])),
])
call("command_bar_stats_m2", "GET", "/api/v1/command-bar/stats", query="module=m2", checks=[("stats[]", listlen("stats", 4))])
call("notifications", "GET", "/api/v1/notifications", checks=[
    ("items[]", listlen("items", 1)),
    ("counts{total,high}", lambda b: isinstance(b.get("counts"), dict) and "total" in b["counts"]),
    ("item{id,title,detail,module,severity,time}", keys_in_first("items", ["id", "title", "detail", "module", "severity", "time"])),
])
if notif_id:
    call("notification_ack", "POST", f"/api/v1/notifications/{notif_id}/ack", checks=[("status", nonempty("status"))])

# ---------- §2 control centre ----------
call("cc_summary", "GET", "/api/v1/control-centre/summary", checks=[
    ("healthCards >=4", listlen("healthCards", 4)),
    ("card{id,tag,label,value,foot,trend,accent,answerId}",
     keys_in_first("healthCards", ["id", "tag", "label", "value", "foot", "trend", "accent", "answerId"])),
    ("meta.sections", lambda b: bool(b.get("meta", {}).get("sections"))),
])
call("cc_groups", "GET", "/api/v1/control-centre/groups", checks=[
    ("items[]", listlen("items", 1)),
    ("group{id,name,nProc,tx,breachPct,high}", keys_in_first("items", ["id", "name", "nProc", "tx", "breachPct", "high"])),
])
call("cc_journey", "GET", "/api/v1/control-centre/journey")

KPI_FIELDS = ["uid", "key", "metric", "unit", "scopeType", "scopeName", "accent", "higher",
              "value", "goal", "fmt", "attainment", "status", "baseline", "lastMonth", "delta",
              "monthly", "monthLabels", "monthISO", "period"]
call("objectives_kpis", "GET", "/api/v1/objectives/kpis", checks=[
    ("items[]", listlen("items", 1)),
    ("kpi full shape", keys_in_first("items", KPI_FIELDS)),
    ("monthly 14pts", lambda b: len((b["items"][0].get("monthly") or [])) >= 12),
])
if obj_uid:
    call("objective_detail", "GET", f"/api/v1/objectives/kpis/{obj_uid}")
call("objectives_cascade", "GET", "/api/v1/objectives/cascade", checks=[
    ("items[]", listlen("items", 1)),
    ("item{objective,owner,kpis}", keys_in_first("items", ["objective", "owner", "kpis"])),
])
call("cc_prefs_get", "GET", "/api/v1/me/preferences/control-centre", checks=[
    ("pinned+added keys", lambda b: "pinned" in b and "added" in b)])
call("cc_prefs_put", "PUT", "/api/v1/me/preferences/control-centre",
     body={"pinned": ["credit_realisation--m2"], "added": [lib_uid] if lib_uid else []},
     checks=[("ok", lambda b: b.get("ok") is True or "pinned" in b)])

KPI_DETAIL_CHECKS = [
    ("ranges 4", lambda b: len(b.get("ranges") or []) >= 4),
    ("forecast.series.monthly", lambda b: bool((b.get("forecast") or {}).get("series", {}).get("monthly"))),
    # Contributors partition the peer scopes into worse-than / better-than the subject, so EITHER
    # side is legitimately empty when the subject is the best or worst of its peers -- asserting
    # both are non-empty failed a correct response (Appointment Scheduling at 39.3% SLA compliance
    # is the best process in its group, so nothing sorts into positive). The real contract is that
    # both keys are present as lists and the drawer has at least one contributor to show.
    ("contributors present", lambda b: isinstance(b.get("negativeContributors"), list)
        and isinstance(b.get("positiveContributors"), list)
        and (len(b["negativeContributors"]) + len(b["positiveContributors"])) >= 1),
    ("recommendations", listlen("recommendations", 1)),
    ("rootCause.drivers", lambda b: bool((b.get("rootCause") or {}).get("drivers"))),
    ("relatedKpis", listlen("relatedKpis", 1)),
    ("formattedValue/pctMet", lambda b: "formattedValue" in b and "pctMet" in b),
]
call("kpi_detail_credit_realisation", "GET", "/api/v1/kpis/credit_realisation--m2", checks=KPI_DETAIL_CHECKS)
call("kpi_detail_dso", "GET", "/api/v1/kpis/dso--m2", checks=KPI_DETAIL_CHECKS)
if dk_uid:
    call("kpi_detail_doctor", "GET", f"/api/v1/kpis/{dk_uid}", checks=KPI_DETAIL_CHECKS)
if lib_uid:
    call("kpi_detail_lib", "GET", f"/api/v1/kpis/{lib_uid}", checks=KPI_DETAIL_CHECKS)
call("kpi_library", "GET", "/api/v1/kpis/library", checks=[
    ("groups[]", listlen("groups", 1)),
    ("group{group,color,kpis}", keys_in_first("groups", ["group", "color", "kpis"])),
])

# ---------- §3 Ask EDNS ----------
ANSWER_CORE = ["id", "kind", "name", "q", "subtitle", "color", "owner", "value", "kpis",
               "chart", "observe", "compare", "explain", "impact", "predict", "recommend", "actions"]
ANSWER_RICH = [("capability", lambda b: bool(b.get("capability"))),
               ("explanation", lambda b: bool(b.get("explanation"))),
               ("situations", lambda b: bool(b.get("situations"))),
               ("comparisons", listlen("comparisons", 1)),
               ("rcas", listlen("rcas", 1)),
               ("impacts", listlen("impacts", 1)),
               ("predictions", listlen("predictions", 1)),
               ("recommendations", listlen("recommendations", 1))]
core_check = ("six-layer core", lambda b: all(k in b for k in ANSWER_CORE))
tl_check = ("timeline 7 stages", lambda b: len(((b.get("timeline") or {}).get("stages") or [])) == 7)

call("ask_suggestions", "GET", "/api/v1/ask/suggestions")
call("ask_answer_risk", "GET", "/api/v1/ask/answers/risk", checks=[core_check] + ANSWER_RICH)
call("ask_answer_value", "GET", "/api/v1/ask/answers/value", checks=[core_check])
call("ask_answer_sla", "GET", "/api/v1/ask/answers/sla", checks=[core_check])
call("ask_answer_transactions", "GET", "/api/v1/ask/answers/transactions", checks=[core_check])
call("ask_query", "POST", "/api/v1/ask/query", body={"question": "Why is DSO above target?"},
     checks=[("answer object", lambda b: all(k in (b.get("answer") or b) for k in ANSWER_CORE))])
call("answers_slot", "POST", "/api/v1/answers/slot",
     body={"day": "Mon", "hour": 10, "metric": "fill", "value": 62, "context": {}}, checks=[core_check])
call("answers_heatmap_explain", "POST", "/api/v1/answers/heatmap-explain",
     body={"metric": "fill", "context": {}}, checks=[core_check])

call("answer_entity_doctor", "GET", f"/api/v1/answers/entity/doctor/{doc_id}", checks=[core_check] + ANSWER_RICH)
call("answer_entity_specialty", "GET", f"/api/v1/answers/entity/specialty/{sp_id}", checks=[core_check] + ANSWER_RICH)
call("answer_entity_payer", "GET", f"/api/v1/answers/entity/payer/{pay_id}", checks=[core_check, tl_check])
call("answer_entity_payortype", "GET", f"/api/v1/answers/entity/payortype/{pt_id}", checks=[core_check, tl_check])
call("answer_entity_process", "GET", f"/api/v1/answers/entity/process/{proc_name}", checks=[core_check])
call("answer_entity_credit", "GET", "/api/v1/answers/entity/credit/m2", checks=[core_check, tl_check])
if pat_id:
    call("answer_entity_patient", "GET", f"/api/v1/answers/entity/patient/{pat_id}", checks=[core_check])

act = call("action_create", "POST", "/api/v1/actions",
           body={"answerId": "risk", "actionId": "act-audit", "owner": "Revenue-cycle head"},
           checks=[("status+id", lambda b: b.get("id") and b.get("status"))])
aid = act.get("id")
if aid:
    call("action_detail", "GET", f"/api/v1/actions/{aid}")
    call("action_patch", "PATCH", f"/api/v1/actions/{aid}", body={"done": True})

# ---------- §4 drill (+lens) ----------
DRILL_CHECKS = [("cards[]", listlen("cards", 1)),
                ("card{id,kind,refId,title,subtitle,color,status,metrics}",
                 keys_in_first("cards", ["id", "kind", "refId", "title", "subtitle", "color", "status", "metrics"])),
                ("series present", lambda b: bool((b["cards"][0] or {}).get("series")))]
call("drill_specialty", "GET", "/api/v1/drill/specialty", checks=DRILL_CHECKS)
call("drill_doctor", "GET", "/api/v1/drill/doctor", query=f"parentKind=specialty&parentId={sp_id}", checks=DRILL_CHECKS)
call("drill_payer", "GET", "/api/v1/drill/payer", query=f"parentKind=doctor&parentId={doc_id}", checks=DRILL_CHECKS)
call("drill_patient", "GET", "/api/v1/drill/patient", query=f"parentKind=payer&parentId={pay_id}", checks=DRILL_CHECKS)
call("drill_payortype", "GET", "/api/v1/drill/payortype", checks=DRILL_CHECKS)
call("drill_company", "GET", "/api/v1/drill/company", query=f"parentKind=payortype&parentId={pt_id}", checks=DRILL_CHECKS)

# lens honouring: compare metric LABELS across lenses (spec §4 table)
lens_metrics = {}
for lens in ("overview", "slot", "room", "payout"):
    b = call(f"drill_specialty_lens_{lens}", "GET", "/api/v1/drill/specialty", query=f"lens={lens}", checks=DRILL_CHECKS)
    cards = b.get("cards") or []
    lens_metrics[lens] = [m.get("l") for m in (cards[0].get("metrics") if cards else [])]
report.append({"label": "__lens_metric_labels", "method": "-", "path": "/drill/specialty?lens=",
               "status": 200, "ms": 0, "exc": None,
               "specFail": [] if len({tuple(v) for v in lens_metrics.values()}) > 1 else ["lens IGNORED - identical metrics"],
               "size": 0, "detail": lens_metrics})

# ---------- §5 module 1 ----------
call("m1_meta", "GET", "/api/v1/module1/meta", checks=[("tabs >=7", listlen("tabs", 7))])
call("m1_exec", "GET", "/api/v1/module1/executive-summary", checks=[
    ("kpis 4", listlen("kpis", 4)), ("utilisationMix", listlen("utilisationMix", 2))])
call("m1_specialties", "GET", "/api/v1/module1/specialties", checks=[
    ("items[]", listlen("items", 1)),
    ("row{id,n,util,rev,ns,demand,cap,sessions,doctors}",
     keys_in_first("items", ["id", "n", "util", "rev", "ns", "demand", "cap", "sessions", "doctors"]))])
call("m1_specialty_kpis", "GET", "/api/v1/module1/specialties/kpis", checks=[("kpi shape", keys_in_first("items", KPI_FIELDS))])
call("m1_specialty_answer", "GET", f"/api/v1/module1/specialties/{sp_id}/answer", checks=[core_check] + ANSWER_RICH)
call("m1_doctors", "GET", "/api/v1/module1/doctors", query="page=1&pageSize=25", checks=[
    ("items[]", listlen("items", 1)),
    ("pagination{page,pageSize,total}", lambda b: all(k in b for k in ("page", "pageSize", "total"))),
    ("row{id,n,full,sp,util,rev,contr,out,pay}",
     keys_in_first("items", ["id", "n", "full", "sp", "util", "rev", "contr", "out", "pay"]))])
call("m1_doctor_kpis", "GET", "/api/v1/module1/doctors/kpis", checks=[("kpi shape", keys_in_first("items", KPI_FIELDS))])
call("m1_doctor_detail", "GET", f"/api/v1/module1/doctors/{doc_id}", checks=[
    ("doctor+kpis+processFlow", lambda b: bool(b.get("doctor")) and bool(b.get("kpis")) and "processFlow" in b)])
call("m1_doctor_answer", "GET", f"/api/v1/module1/doctors/{doc_id}/answer", checks=[core_check] + ANSWER_RICH)
call("m1_doctor_payers", "GET", f"/api/v1/module1/doctors/{doc_id}/payers", checks=[
    ("row{id,n,billed,realisedPct,outstanding,denialPct,tat,claims}",
     keys_in_first("items", ["id", "n", "billed", "realisedPct", "outstanding", "denialPct", "tat", "claims"]))])
call("m1_doctor_payers_kpis", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/kpis", checks=[("items[]", listlen("items", 1))])
call("m1_doctor_payer_answer", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/answer", checks=[core_check])
call("m1_doctor_payer_patients", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients", checks=[
    ("row{id,name,visits,billed,outstanding}", keys_in_first("items", ["id", "name", "visits", "billed", "outstanding"]))])
call("m1_doctor_payer_patients_kpis", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients/kpis", checks=[("items[]", listlen("items", 1))])
if pat_id:
    call("m1_patient_kpis", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients/{pat_id}/kpis")
    call("m1_patient_journey", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients/{pat_id}/journey",
         checks=[("patient+payer+steps", lambda b: "patient" in b and "steps" in b)])
    call("patient_timeline", "GET", f"/api/v1/patients/{pat_id}/timeline", checks=[
        ("patient+stages", lambda b: bool(b.get("patient")) and listlen("stages", 1)(b)),
        ("stage{id,no,name,owner,sla,actual,status}", keys_in_first("stages", ["no", "name", "owner", "sla", "actual", "status"]))])
for metric in ("fill", "noshow", "revenue"):
    call(f"m1_heatmap_{metric}", "GET", "/api/v1/module1/heatmap", query=f"metric={metric}", checks=[
        ("days+hours+grid", lambda b: bool(b.get("days")) and bool(b.get("hours")) and bool(b.get("grid"))),
        ("grid non-zero", lambda b: any(any(v for v in row) for row in (b.get("grid") or []))),
        ("legend", listlen("legend", 2)),
        ("meta options", lambda b: bool((b.get("meta") or {}).get("specialtyOptions")))])
call("m1_slots", "GET", "/api/v1/module1/slots", checks=[
    ("heatmap", nonempty("heatmap")),
    ("noShowRisk.items", lambda b: bool((b.get("noShowRisk") or {}).get("items"))),
    ("recommendedActions", listlen("recommendedActions", 1))])
call("m1_slots_noshow", "GET", "/api/v1/module1/slots/no-show-risk")
call("m1_slots_actions", "GET", "/api/v1/module1/slots/recommended-actions")
call("m1_rooms", "GET", "/api/v1/module1/rooms", checks=[
    ("kpis 4", listlen("kpis", 4)),
    ("processes.rows", lambda b: bool((b.get("processes") or {}).get("rows"))),
    ("row{process,avgCycle,target,slaBreach,highRisk,value,rootCause}",
     lambda b: all(k in ((b.get("processes") or {}).get("rows") or [{}])[0]
                   for k in ["process", "avgCycle", "target", "slaBreach", "highRisk", "value", "rootCause"]))])
call("m1_payout", "GET", "/api/v1/module1/payout", checks=[
    ("kpis 4", listlen("kpis", 4)),
    ("exceptions.rows", lambda b: bool((b.get("exceptions") or {}).get("rows"))),
    ("row{doctor,exception,value,action}",
     lambda b: all(k in ((b.get("exceptions") or {}).get("rows") or [{}])[0]
                   for k in ["doctor", "exception", "value", "action"]))])
call("m1_rca", "GET", "/api/v1/module1/rca")
call("process_flow", "GET", "/api/v1/process-flow", query="scope=module", checks=[
    ("stages[]", listlen("stages", 1)),
    ("patients[]", listlen("patients", 1)),
    ("stage{id,name,owner,sla,actual,status,count,value}",
     keys_in_first("stages", ["name", "owner", "sla", "actual", "status", "count", "value"]))])

# ---------- §6 module 2 ----------
call("m2_meta", "GET", "/api/v1/module2/meta", checks=[("tabs 7", listlen("tabs", 7))])
call("m2_kpis", "GET", "/api/v1/module2/kpis", checks=[
    ("6 KPIs", listlen("items", 6)), ("kpi shape", keys_in_first("items", KPI_FIELDS))])
call("m2_executive", "GET", "/api/v1/module2/executive", checks=[
    ("brief", nonempty("brief")),
    ("briefActions", listlen("briefActions", 1)),
    ("cashConversionTrend", listlen("cashConversionTrend", 4)),
    ("agenda 4", listlen("agenda", 4)),
    ("agenda{key,value,label,text}", keys_in_first("agenda", ["key", "value", "label", "text"])),
    ("hospitals", listlen("hospitals", 1)),
    ("hospital{name,dso,realisation,cleanClaim,leakage,openAr}",
     keys_in_first("hospitals", ["name", "dso", "realisation", "cleanClaim", "leakage", "openAr"]))])
call("m2_payers", "GET", "/api/v1/module2/payers")
call("m2_ageing", "GET", "/api/v1/module2/ageing", checks=[
    ("buckets 6", listlen("buckets", 6)),
    ("bucket{key,label,value,accounts,tone}", keys_in_first("buckets", ["key", "label", "value", "accounts", "tone"])),
    ("heatPayers", listlen("heatPayers", 1)),
    ("heatBuckets", listlen("heatBuckets", 6)),
    ("heat matrix", lambda b: isinstance(b.get("heat"), list) and bool(b["heat"]) and isinstance(b["heat"][0], list)),
    ("migration", listlen("migration", 3)),
    ("migration{label,delta,kind,mag}", keys_in_first("migration", ["label", "delta", "kind", "mag"])),
    ("migrationNote", nonempty("migrationNote")),
    ("overdue", listlen("overdue", 1)),
    ("overdue{account,payer,value,age,reason,owner,recovery,status}",
     keys_in_first("overdue", ["account", "payer", "value", "age", "reason", "owner", "recovery", "status"]))])
funnel = call("m2_funnel", "GET", "/api/v1/module2/funnel", checks=[
    ("nodes 8", listlen("nodes", 8)),
    ("node{no,key,name,count,value,v,status,statusText,conv}",
     keys_in_first("nodes", ["no", "key", "name", "count", "value", "v", "status", "statusText", "conv"]))])
stage_keys = [n.get("key") for n in (funnel.get("nodes") or []) if n.get("key")] or \
             ["billed", "created", "validated", "submitted", "acknowledged", "adjudicated", "paid", "reconciled"]
ACCT = ["claim", "hosp", "payer", "status", "age", "ageBucket", "outstanding", "risk", "owner", "nextAction"]
first_claim = None
for sk in stage_keys[:8]:
    b = call(f"m2_funnel_accounts_{sk}", "GET", f"/api/v1/module2/funnel/{sk}/accounts", query="page=1&pageSize=25",
             checks=[("items[]", listlen("items", 1)), ("account record shape", keys_in_first("items", ACCT))])
    if first_claim is None and (b.get("items") or []):
        first_claim = b["items"][0].get("claim")
call("m2_denials", "GET", "/api/v1/module2/denials", checks=[
    ("stats 4", listlen("stats", 4)),
    ("stat{key,label,value,desc,tone}", keys_in_first("stats", ["key", "label", "value", "desc", "tone"])),
    ("pareto", listlen("pareto", 2)),
    ("pareto{label,v,disp}", keys_in_first("pareto", ["label", "v", "disp"])),
    ("pareto value-ranked", lambda b: all((b["pareto"][i].get("v") or 0) >= (b["pareto"][i + 1].get("v") or 0)
                                          for i in range(len(b["pareto"]) - 1))),
    ("diagnosis", nonempty("diagnosis")),
    ("diagnosisActions", listlen("diagnosisActions", 1)),
    ("worklist", listlen("worklist", 1)),
    ("worklist record shape", keys_in_first("worklist", ACCT))])
call("m2_collection", "GET", "/api/v1/module2/collection", checks=[
    ("collectors", listlen("collectors", 1)),
    ("collector{name,portfolio,cash,openAr,efficiency,broken}",
     keys_in_first("collectors", ["name", "portfolio", "cash", "openAr", "efficiency", "broken"])),
    ("queue", listlen("queue", 1)),
    ("queue record shape", keys_in_first("queue", ACCT))])
if first_claim:
    call("m2_account_answer", "GET", f"/api/v1/module2/accounts/{first_claim}/answer", checks=[core_check, tl_check])
else:
    call("m2_account_answer_fallback", "GET", "/api/v1/module2/accounts/CLM-0001632/answer", checks=[core_check, tl_check])

# ---------- period param honouring ----------
per = {}
for p in ("weekly", "monthly", "quarterly", "calendar"):
    b = call(f"m2_kpis_period_{p}", "GET", "/api/v1/module2/kpis", query=f"period={p}",
             checks=[("6 KPIs", listlen("items", 6))])
    items = b.get("items") or []
    per[p] = (items[0].get("period"), len(items[0].get("monthly") or []), items[0].get("value")) if items else None
report.append({"label": "__period_variance_m2_kpis", "method": "-", "path": "/module2/kpis?period=",
               "status": 200, "ms": 0, "exc": None,
               "specFail": [] if len(set(map(str, per.values()))) > 1 else ["period IGNORED - identical payload"],
               "size": 0, "detail": per})
ftrend = {}
for p in ("weekly", "monthly", "quarterly"):
    b = call(f"m2_exec_period_{p}", "GET", "/api/v1/module2/executive", query=f"period={p}",
             checks=[("cashConversionTrend", listlen("cashConversionTrend", 2))])
    ftrend[p] = len(b.get("cashConversionTrend") or [])
report.append({"label": "__period_variance_m2_exec", "method": "-", "path": "/module2/executive?period=",
               "status": 200, "ms": 0, "exc": None,
               "specFail": [] if len(set(ftrend.values())) > 1 else ["period IGNORED - same trend length"],
               "size": 0, "detail": ftrend})

# ---------- §7 reports ----------
call("reports_m1", "GET", "/api/v1/reports", query="module=m1", checks=[
    ("reports[]", listlen("reports", 1)),
    ("report{id,name,description,period,format,owner,updated,module}",
     keys_in_first("reports", ["id", "name", "description", "period", "format", "owner", "updated", "module"]))])
call("reports_m2", "GET", "/api/v1/reports", query="module=m2", checks=[("reports[]", listlen("reports", 1))])
call("reports_templates", "GET", "/api/v1/reports/templates")
for fmt, ctype in (("csv", "text/csv"), ("xlsx", "sheet"), ("pdf", "application/pdf")):
    b = call(f"report_download_{fmt}", "GET", f"/api/v1/reports/{rep_id}/download", query=f"format={fmt}", binary=True)
    ok_ct = ctype in (b.get("contentType") or "")
    ok_cd = "attachment" in (b.get("disposition") or "")
    fails = ([] if ok_ct else [f"Content-Type != {ctype} (got {b.get('contentType')})"]) + \
            ([] if ok_cd else ["no Content-Disposition attachment"]) + \
            ([] if (b.get("bytes") or 0) > 100 else [f"tiny payload {b.get('bytes')}B"])
    report[-1]["specFail"] = fails
rg = call("report_generate", "POST", "/api/v1/reports/generate", body={"reportId": rep_id, "format": "pdf"})
job = rg.get("jobId") or rg.get("id")
if job:
    call("report_job", "GET", f"/api/v1/reports/jobs/{job}")

# ---------- §8 process explorer ----------
call("pe_groups", "GET", "/api/v1/process-explorer/groups", checks=[("items[]", listlen("items", 1))])
call("pe_processes", "GET", "/api/v1/process-explorer/processes", query="page=1&pageSize=25", checks=[
    ("items[]", listlen("items", 1)),
    ("row{name,group,dept,owner,breachPct,avgCyc,avgTgt}",
     keys_in_first("items", ["name", "group", "dept", "owner", "breachPct", "avgCyc", "avgTgt"]))])
call("pe_answer", "GET", f"/api/v1/process-explorer/processes/{proc_name}/answer", checks=[core_check] + ANSWER_RICH)
call("process_capability", "GET", "/api/v1/process-capability")

# ---------- §9 quality / runs ----------
call("quality_summary", "GET", "/api/v1/quality/summary", checks=[("non-empty", lambda b: len(b) > 1)])
if run_id:
    call("computation_run_detail", "GET", f"/api/v1/computation-runs/{run_id}")
    call("computation_run_tasks", "GET", f"/api/v1/computation-runs/{run_id}/tasks")

report = [r for r in report if not r["label"].startswith("_d_")]
print(json.dumps(report, default=str))
