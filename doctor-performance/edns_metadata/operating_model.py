import json
import re
from functools import lru_cache
from pathlib import Path

from django.utils.text import slugify




REGISTER_GROUP_PROCESS_COUNTS = {
    1: 15,
    2: 14,
    3: 15,
    4: 16,
    5: 18,
    6: 16,
    7: 15,
    8: 10,
    9: 7,
}

_GROUP_METADATA = {
    1: {
        "short_name": "Patient Access",
        "description": "Patient access, OPD, ambulatory flow, scheduling, registration, check-in, queue management, consultation flow, follow-up and OPD billing closure.",
        "intelligence_focus": "Waiting-time risk, no-show risk, slot fill, consultation delay, journey completion, and handoff leakage.",
        "primary_module": "module1",
        "process_count": 15,
    },
    2: {
        "short_name": "IPD & Bed",
        "description": "Admission, bed allocation, ward movement, discharge readiness, discharge clearance and bed turnover operations.",
        "intelligence_focus": "Bed availability, admission TAT, discharge bottlenecks, bed cleaning turnaround and occupancy readiness.",
        "primary_module": "",
        "process_count": 14,
    },
    3: {
        "short_name": "Emergency",
        "description": "Emergency arrival, triage, emergency assessment, escalation, observation, ICU movement and critical-care handovers.",
        "intelligence_focus": "Triage delays, critical alert response, emergency throughput and ICU transition readiness.",
        "primary_module": "",
        "process_count": 15,
    },
    4: {
        "short_name": "OT & Daycare",
        "description": "OT scheduling, readiness, OT room preparation, procedure execution, recovery, turnaround and daycare discharge.",
        "intelligence_focus": "OT utilisation, on-time start, overrun risk, turnover delay, readiness gaps and unused room/chair capacity.",
        "primary_module": "module1",
        "process_count": 16,
    },
    5: {
        "short_name": "Diagnostics",
        "description": "Laboratory and radiology order, collection, transport, reporting and result-delivery operations.",
        "intelligence_focus": "Collection TAT, reporting delay, capacity imbalance and request-to-result leakage.",
        "primary_module": "",
        "process_count": 18,
    },
    6: {
        "short_name": "Pharmacy",
        "description": "Medication verification, dispensing, fulfilment, replenishment, return and controlled-drug operations.",
        "intelligence_focus": "Dispense SLA, stock availability, fulfilment risk and replenishment leakage.",
        "primary_module": "",
        "process_count": 16,
    },
    7: {
        "short_name": "Revenue Cycle",
        "description": "Estimate, eligibility, pre-authorisation, charge capture, billing, claim submission, denial handling, collection and closure.",
        "intelligence_focus": "Charge leakage, denial risk, cash-realisation drag, ageing growth and collection prioritisation.",
        "primary_module": "module2",
        "process_count": 15,
    },
    8: {
        "short_name": "Support",
        "description": "Housekeeping, porter movement, transport, meals, linen, maintenance and facility support services.",
        "intelligence_focus": "Request turnaround, handoff delay, service backlog and movement bottlenecks.",
        "primary_module": "",
        "process_count": 10,
    },
    9: {
        "short_name": "Quality",
        "description": "Incident, complaint, audit, compliance, enterprise KPI and management action-tracking operations.",
        "intelligence_focus": "Complaint backlog, CAPA closure, audit leakage and enterprise action follow-through.",
        "primary_module": "",
        "process_count": 7,
    },
}


def _html_seed_path():
    return Path(__file__).resolve().parent.parent / "data" / "EDNS_Healthcare_Operations_360_Demo (2).html"


@lru_cache(maxsize=1)
def load_operating_model_seed():
    html = _html_seed_path().read_text(encoding="utf-8")
    match = re.search(r"const\s+EDNS_DATA=(\{.*?\});", html, flags=re.DOTALL)
    if not match:
        return {"groups": [], "procs": []}
    return json.loads(match.group(1))


def seed_operating_model_registry():
    from .models import OperatingModelGroup, OperatingModelProcess

    payload = load_operating_model_seed()
    groups = payload.get("groups", [])
    processes = payload.get("procs", [])
    # GenericProjectionService.__init__ calls this on EVERY request (a fresh instance per
    # request), and the loop below is ~135 update_or_create() calls (9 groups + 126 processes,
    # each a SELECT then UPDATE/INSERT) -- unconditionally, even though this registry is static
    # seed data that essentially never changes after first load. That was costing every single
    # API call ~3s of pure DB round-trip time regardless of what the endpoint actually needed.
    # Two cheap COUNT queries short-circuit the other ~270+ round trips once the registry is
    # already fully seeded; it still self-heals (re-runs the full seed) if counts don't match,
    # e.g. after a fresh migration or a seed-file change.
    if OperatingModelGroup.objects.count() >= len(groups) and OperatingModelProcess.objects.count() >= len(processes):
        return
    group_by_name = {}
    for item in groups:
        meta = _GROUP_METADATA.get(int(item.get("id", 0)), {})
        group, _ = OperatingModelGroup.objects.update_or_create(
            code=f"group_{int(item['id']):02d}",
            defaults={
                "sequence": int(item["id"]),
                "name": item["name"],
                "short_name": meta.get("short_name", item["name"]),
                "description": meta.get("description", ""),
                "intelligence_focus": meta.get("intelligence_focus", ""),
                "primary_module": meta.get("primary_module", ""),
                "process_count": int(meta.get("process_count", REGISTER_GROUP_PROCESS_COUNTS.get(int(item.get("id", 0)), item.get("nProc", 0)))),
                "transaction_volume": int(item.get("tx", 0)),
                "breach_pct": item.get("breachPct", 0) or 0,
                "high_risk_count": int(item.get("high", 0)),
                "value_at_risk_m": item.get("valM", 0) or 0,
            },
        )
        group_by_name[group.name] = group

    sequence_by_group = {}
    for item in processes:
        group = group_by_name.get(item.get("group"))
        if not group:
            continue
        sequence_by_group[group.id] = sequence_by_group.get(group.id, 0) + 1
        OperatingModelProcess.objects.update_or_create(
            code=slugify(f"{group.code}-{item['name']}").replace("-", "_"),
            defaults={
                "group": group,
                "sequence": sequence_by_group[group.id],
                "name": item["name"],
                "department_name": item.get("dept", ""),
                "owner_name": item.get("owner", ""),
                "description": f"{item['name']} in {group.name}.",
                "primary_outcome": (item.get("rca") or [{}])[0].get("cause", ""),
                "transaction_volume": int(item.get("tx", 0)),
                "average_cycle_minutes": item.get("avgCyc", 0) or 0,
                "target_cycle_minutes": item.get("avgTgt", 0) or 0,
                "breach_pct": item.get("breachPct", 0) or 0,
                "high_risk_count": int(item.get("high", 0)),
                "medium_risk_count": int(item.get("med", 0)),
                "value_at_risk_m": item.get("valM", 0) or 0,
            },
        )
