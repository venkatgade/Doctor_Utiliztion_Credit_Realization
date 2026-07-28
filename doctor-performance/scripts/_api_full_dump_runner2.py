"""One-shot script: exercises every EDNS 360 API endpoint via DRF's APIClient and prints a
single JSON object mapping label -> {method, path, status, body} to stdout. Regenerated after
this session's fixes (module2 numerator correction, scope-anchoring fix, denials rescoping,
ageing labeling, as_of param on module1+module2, test-data cleanup) to capture CURRENT real
values, since the prior dump (edns_api_dump_20260725_full.txt) is now stale.
Not a management command on purpose -- meant to be deleted after use.
"""
import os
import sys
import json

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

results = {}


def call(label, method, path, body=None, query=None):
    full_path = path
    if query:
        full_path = f"{path}?{query}"
    fn = getattr(client, method.lower())
    if method in ("POST", "PATCH", "PUT"):
        resp = fn(full_path, data=body or {}, format="json")
    else:
        resp = fn(full_path)
    try:
        parsed = resp.json()
    except Exception:
        parsed = {"_raw": resp.content.decode("utf-8", "replace")[:2000]}
    results[label] = {"method": method, "path": full_path, "status": resp.status_code, "body": parsed}
    return parsed


# ---- discovery: real IDs from live data ----
specialties = call("_disc_specialties", "GET", "/api/v1/module1/specialties")
sp_id = specialties["items"][0]["id"]

doctors = call("_disc_doctors", "GET", "/api/v1/module1/doctors")
doc_id = doctors["items"][0]["id"]

payers = call("_disc_payers", "GET", f"/api/v1/module1/doctors/{doc_id}/payers")
pay_id = payers["items"][0]["id"] if payers.get("items") else "PAY001"

patients = call("_disc_patients", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients")
pat_id = patients["items"][0]["id"] if patients.get("items") else None

processes = call("_disc_processes", "GET", "/api/v1/process-explorer/processes")
process_name = processes["items"][0]["name"] if processes.get("items") else "Appointment Scheduling"

kpi_lib = call("_disc_kpi_library", "GET", "/api/v1/kpis/library")
lib_uid = None
for group in kpi_lib.get("groups", []):
    for k in group.get("kpis", []):
        if k.get("uid", "").startswith("lib-"):
            lib_uid = k["uid"]
            break
    if lib_uid:
        break

doctor_kpis = call("_disc_doctor_kpis", "GET", "/api/v1/module1/doctors/kpis")
doctor_kpi_uid = doctor_kpis["items"][0]["uid"] if doctor_kpis.get("items") else None

payortype_drill = call("_disc_payortype", "GET", "/api/v1/drill/payortype")
payortype_id = payortype_drill["cards"][0]["refId"] if payortype_drill.get("cards") else "insurer"

reports_m1 = call("_disc_reports", "GET", "/api/v1/reports", query="module=m1")
report_id = reports_m1["reports"][0]["id"] if reports_m1.get("reports") else "doctor-utilisation"

notifications = call("_disc_notifications", "GET", "/api/v1/notifications")
notif_id = notifications["items"][0]["id"] if notifications.get("items") else None

from edns_engine.models import CalculationRun  # noqa: E402
run = CalculationRun.objects.order_by("-created_at").first()
run_id = run.run_id if run else None

# ---- Part 0: platform / chrome ----
call("bootstrap", "GET", "/api/v1/bootstrap")
call("me", "GET", "/api/v1/me")
call("health", "GET", "/api/v1/health/")
call("architecture", "GET", "/api/v1/architecture/")
call("platform_status", "GET", "/api/v1/platform/status")
call("command_bar_stats", "GET", "/api/v1/command-bar/stats")
call("notifications", "GET", "/api/v1/notifications")
if notif_id:
    call("notification_ack", "POST", f"/api/v1/notifications/{notif_id}/ack")

# ---- Part A: Control Centre ----
call("control_centre_summary", "GET", "/api/v1/control-centre/summary")
call("control_centre_groups", "GET", "/api/v1/control-centre/groups")
call("control_centre_journey", "GET", "/api/v1/control-centre/journey")
call("objectives_kpis", "GET", "/api/v1/objectives/kpis")
objectives = results["objectives_kpis"]["body"]
objective_id = objectives["items"][0]["uid"] if objectives.get("items") else None
if objective_id:
    call("objective_detail", "GET", f"/api/v1/objectives/kpis/{objective_id}")
call("objective_cascade", "GET", "/api/v1/objectives/cascade")
call("me_preferences_get", "GET", "/api/v1/me/preferences/control-centre")
call("me_preferences_put", "PUT", "/api/v1/me/preferences/control-centre", body={"pinned": ["credit_realisation--m2"], "added": [lib_uid] if lib_uid else []})

# ---- Part B: Module 1 (with as_of pinned to the current run, dogfooding the new param) ----
call("module1_meta", "GET", "/api/v1/module1/meta")
call("module1_executive_summary", "GET", "/api/v1/module1/executive-summary", query=f"as_of={run_id}")
call("module1_specialties", "GET", "/api/v1/module1/specialties", query=f"as_of={run_id}")
call("module1_specialties_kpis", "GET", "/api/v1/module1/specialties/kpis", query=f"as_of={run_id}")
call("module1_specialty_answer", "GET", f"/api/v1/module1/specialties/{sp_id}/answer")
call("module1_doctors", "GET", "/api/v1/module1/doctors", query=f"as_of={run_id}")
call("module1_doctors_kpis", "GET", "/api/v1/module1/doctors/kpis", query=f"as_of={run_id}")
call("module1_doctor_detail", "GET", f"/api/v1/module1/doctors/{doc_id}", query=f"as_of={run_id}")
call("module1_doctor_answer", "GET", f"/api/v1/module1/doctors/{doc_id}/answer")
call("module1_doctor_payers", "GET", f"/api/v1/module1/doctors/{doc_id}/payers", query=f"as_of={run_id}")
call("module1_doctor_payers_kpis", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/kpis")
call("module1_doctor_payer_answer", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/answer")
call("module1_doctor_payer_patients", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients")
call("module1_doctor_payer_patients_kpis", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients/kpis")
if pat_id:
    call("module1_doctor_payer_patient_kpis", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients/{pat_id}/kpis")
    call("module1_doctor_payer_patient_journey", "GET", f"/api/v1/module1/doctors/{doc_id}/payers/{pay_id}/patients/{pat_id}/journey")
    call("patient_timeline", "GET", f"/api/v1/patients/{pat_id}/timeline")
call("module1_heatmap", "GET", "/api/v1/module1/heatmap")
call("module1_slots", "GET", "/api/v1/module1/slots")
call("module1_slots_no_show_risk", "GET", "/api/v1/module1/slots/no-show-risk")
call("module1_slots_recommended_actions", "GET", "/api/v1/module1/slots/recommended-actions")
call("module1_rooms", "GET", "/api/v1/module1/rooms")
call("module1_payout", "GET", "/api/v1/module1/payout")
call("module1_rca", "GET", "/api/v1/module1/rca")
call("process_flow", "GET", "/api/v1/process-flow", query="scope=module")

# ---- Part C: Module 2 (with as_of pinned) ----
call("module2_meta", "GET", "/api/v1/module2/meta")
call("module2_executive", "GET", "/api/v1/module2/executive", query=f"as_of={run_id}")
call("module2_kpis", "GET", "/api/v1/module2/kpis", query=f"as_of={run_id}")
call("module2_payers", "GET", "/api/v1/module2/payers", query=f"as_of={run_id}")
call("module2_ageing", "GET", "/api/v1/module2/ageing", query=f"as_of={run_id}")
call("module2_funnel", "GET", "/api/v1/module2/funnel", query=f"as_of={run_id}")
call("module2_denials", "GET", "/api/v1/module2/denials", query=f"as_of={run_id}")
call("module2_collection", "GET", "/api/v1/module2/collection", query=f"as_of={run_id}")
call("kpi_detail_credit_realisation_m2", "GET", "/api/v1/kpis/credit_realisation--m2")
call("kpi_detail_dso_m2", "GET", "/api/v1/kpis/dso--m2")

# ---- Part D: Process Explorer / KPI library ----
call("process_explorer_groups", "GET", "/api/v1/process-explorer/groups")
call("process_explorer_processes", "GET", "/api/v1/process-explorer/processes")
call("process_explorer_answer", "GET", f"/api/v1/process-explorer/processes/{process_name}/answer")
call("process_capability", "GET", "/api/v1/process-capability")
call("kpi_library", "GET", "/api/v1/kpis/library")
if doctor_kpi_uid:
    call("kpi_detail_doctor_scope", "GET", f"/api/v1/kpis/{doctor_kpi_uid}")
if lib_uid:
    call("kpi_detail_lib", "GET", f"/api/v1/kpis/{lib_uid}")

# ---- Part E: Ask EDNS ----
call("ask_suggestions", "GET", "/api/v1/ask/suggestions")
call("ask_answer_risk", "GET", "/api/v1/ask/answers/risk")
call("ask_query", "POST", "/api/v1/ask/query", body={"question": "Why is DSO above target?"})
call("answers_slot", "POST", "/api/v1/answers/slot", body={"day": "Mon", "hour": 10, "metric": "fill", "value": 62, "context": {}})
call("answers_heatmap_explain", "POST", "/api/v1/answers/heatmap-explain", body={"metric": "fill", "context": {}})

# ---- Part F: Drill + entity answers ----
call("drill_specialty", "GET", "/api/v1/drill/specialty")
call("drill_doctor", "GET", "/api/v1/drill/doctor", query=f"parentKind=specialty&parentId={sp_id}")
call("drill_payer", "GET", "/api/v1/drill/payer", query=f"parentKind=doctor&parentId={doc_id}")
call("drill_patient", "GET", "/api/v1/drill/patient", query=f"parentKind=doctor&parentId={doc_id}")
call("drill_payortype", "GET", "/api/v1/drill/payortype")
call("drill_company", "GET", "/api/v1/drill/company", query=f"parentKind=payortype&parentId={payortype_id}")
call("answers_entity_doctor", "GET", f"/api/v1/answers/entity/doctor/{doc_id}")
call("answers_entity_specialty", "GET", f"/api/v1/answers/entity/specialty/{sp_id}")
call("answers_entity_payer", "GET", f"/api/v1/answers/entity/payer/{pay_id}")
call("answers_entity_process", "GET", f"/api/v1/answers/entity/process/{process_name}")
call("answers_entity_payortype", "GET", f"/api/v1/answers/entity/payortype/{payortype_id}")

# ---- Part G: Actions ----
action = call("action_create", "POST", "/api/v1/actions", body={"answerId": "risk", "actionId": "act-demo", "owner": "Revenue-cycle head"})
action_id = action.get("id")
if action_id:
    call("action_detail", "GET", f"/api/v1/actions/{action_id}")
    call("action_patch", "PATCH", f"/api/v1/actions/{action_id}", body={"done": True})

# ---- Part H: Reports ----
call("reports_list_m1", "GET", "/api/v1/reports", query="module=m1")
call("reports_list_m2", "GET", "/api/v1/reports", query="module=m2")
call("reports_templates", "GET", "/api/v1/reports/templates")
for fmt in ("csv", "xlsx", "pdf"):
    r = client.get(f"/api/v1/reports/{report_id}/download?format={fmt}")
    results[f"report_download_{fmt}"] = {
        "method": "GET",
        "path": f"/api/v1/reports/{report_id}/download?format={fmt}",
        "status": r.status_code,
        "body": {"_binary": True, "contentType": r.get("Content-Type"), "contentDisposition": r.get("Content-Disposition"), "byteLength": len(r.content)},
    }
report_gen = call("report_generate", "POST", "/api/v1/reports/generate", body={"reportId": report_id, "format": "pdf"})
job_id = report_gen.get("jobId") or report_gen.get("id")
if job_id:
    call("report_job", "GET", f"/api/v1/reports/jobs/{job_id}")

# ---- Part I: Quality / computation runs ----
call("quality_summary", "GET", "/api/v1/quality/summary")
if run_id:
    call("computation_run_detail", "GET", f"/api/v1/computation-runs/{run_id}")
    call("computation_run_tasks", "GET", f"/api/v1/computation-runs/{run_id}/tasks")

for k in list(results.keys()):
    if k.startswith("_disc_"):
        del results[k]

print(json.dumps(results))
