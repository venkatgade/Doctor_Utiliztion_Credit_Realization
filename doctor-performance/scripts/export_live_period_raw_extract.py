import argparse
import csv
import json
import os
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.db.models import Q

from edns_canonical.models import (
    AppointmentSlot,
    BillingCharge,
    Claim,
    ClaimStatusEvent,
    CorporateAccount,
    CreditAccount,
    Department,
    Doctor,
    DoctorContract,
    DoctorPayout,
    DoctorSession,
    Facility,
    OPConsultation,
    OTSession,
    Patient,
    Payer,
    Payment,
    PaymentAllocation,
    ProcedureCase,
    RemittanceAllocation,
    Specialty,
)
from edns_engine.models import CalculationRun


def parse_args():
    parser = argparse.ArgumentParser(
        description="Export a live period-specific raw synthetic extract from canonical EDNS tables."
    )
    parser.add_argument("--run-id", help="CalculationRun.run_id to anchor the export. Defaults to latest completed run.")
    parser.add_argument("--output-dir", required=True, help="Directory where the extract should be written.")
    return parser.parse_args()


def latest_run(run_id=None):
    qs = CalculationRun.objects.filter(status=CalculationRun.Status.COMPLETED).order_by("-created_at")
    if run_id:
        return qs.get(run_id=run_id)
    return qs.first()


def date_bounds(run):
    start = run.period_start
    end = run.period_end
    return start, end


def dump_queryset(path, queryset, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(fields)
        for obj in queryset.iterator(chunk_size=2000):
            row = []
            for field in fields:
                value = getattr(obj, field)
                if hasattr(value, "isoformat"):
                    value = value.isoformat()
                row.append(value)
            writer.writerow(row)


def local_fields(model):
    return [field.attname for field in model._meta.fields]


def main():
    args = parse_args()
    run = latest_run(args.run_id)
    if not run:
        raise SystemExit("No completed CalculationRun found.")

    period_start, period_end = date_bounds(run)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    sessions = DoctorSession.objects.filter(scheduled_date__gte=period_start, scheduled_date__lte=period_end)
    slots = AppointmentSlot.objects.filter(session__in=sessions)
    consultations = OPConsultation.objects.filter(occurred_at__date__gte=period_start, occurred_at__date__lte=period_end)
    charges = BillingCharge.objects.filter(charge_captured_at__date__gte=period_start, charge_captured_at__date__lte=period_end)
    claims = Claim.objects.filter(submitted_at__date__gte=period_start, submitted_at__date__lte=period_end)
    claim_events = ClaimStatusEvent.objects.filter(claim__in=claims)
    payment_allocations = PaymentAllocation.objects.filter(Q(claim__in=claims) | Q(allocated_at__date__gte=period_start, allocated_at__date__lte=period_end)).distinct()
    remittance_allocations = RemittanceAllocation.objects.filter(Q(claim__in=claims) | Q(allocated_at__date__gte=period_start, allocated_at__date__lte=period_end)).distinct()
    payments = Payment.objects.filter(
        Q(received_at__date__gte=period_start, received_at__date__lte=period_end)
        | Q(id__in=payment_allocations.values_list("payment_id", flat=True))
        | Q(id__in=remittance_allocations.values_list("payment_id", flat=True))
    ).distinct()
    payouts = DoctorPayout.objects.filter(period_start=period_start)
    ot_sessions = OTSession.objects.filter(staffed_start_at__date__gte=period_start, staffed_start_at__date__lte=period_end)
    procedure_cases = ProcedureCase.objects.filter(
        Q(ot_session__in=ot_sessions)
        | Q(planned_start_at__date__gte=period_start, planned_start_at__date__lte=period_end)
        | Q(actual_start_at__date__gte=period_start, actual_start_at__date__lte=period_end)
    ).distinct()

    doctor_ids = set(sessions.values_list("doctor_id", flat=True))
    doctor_ids.update(consultations.values_list("doctor_id", flat=True))
    doctor_ids.update(charges.values_list("doctor_id", flat=True))
    doctor_ids.update(claims.values_list("doctor_id", flat=True))
    doctor_ids.update(procedure_cases.values_list("surgeon_id", flat=True))
    doctor_ids.update(payouts.values_list("doctor_id", flat=True))
    doctor_ids.discard(None)

    department_ids = set(sessions.values_list("department_id", flat=True))
    department_ids.update(charges.values_list("department_id", flat=True))
    department_ids.update(claims.values_list("department_id", flat=True))
    department_ids.update(consultations.values_list("doctor__department_id", flat=True))
    department_ids.discard(None)

    payer_ids = set(charges.values_list("payer_id", flat=True))
    payer_ids.update(claims.values_list("payer_id", flat=True))
    payer_ids.update(payments.values_list("payer_id", flat=True))
    payer_ids.discard(None)

    corporate_ids = set(charges.values_list("corporate_account_id", flat=True))
    corporate_ids.discard(None)

    patient_ids = set(consultations.values_list("patient_identifier", flat=True))
    patient_ids.discard(None)

    ot_specialty_ids = set(ot_sessions.values_list("specialty_id", flat=True))
    ot_specialty_ids.discard(None)

    doctors = Doctor.objects.filter(id__in=doctor_ids)
    facilities = Facility.objects.filter(
        Q(id__in=sessions.values_list("facility_id", flat=True))
        | Q(id__in=doctors.values_list("facility_id", flat=True))
    ).distinct()
    specialties = Specialty.objects.filter(
        Q(id__in=doctors.values_list("specialty_id", flat=True))
        | Q(id__in=ot_specialty_ids)
    ).distinct()
    departments = Department.objects.filter(id__in=department_ids)
    payers = Payer.objects.filter(id__in=payer_ids)
    patients = Patient.objects.filter(patient_identifier__in=patient_ids)
    corporate_accounts = CorporateAccount.objects.filter(id__in=corporate_ids)
    doctor_contracts = DoctorContract.objects.filter(
        doctor_id__in=doctor_ids,
        effective_from__lte=period_end,
    ).filter(Q(effective_to__isnull=True) | Q(effective_to__gte=period_start))
    credit_accounts = CreditAccount.objects.filter(
        Q(payer_id__in=payer_ids) | Q(corporate_account_id__in=corporate_ids) | Q(facility_id__in=facilities.values_list("id", flat=True))
    ).distinct()

    exports = [
        ("facility.csv", facilities, Facility),
        ("department.csv", departments, Department),
        ("specialty.csv", specialties, Specialty),
        ("doctor.csv", doctors, Doctor),
        ("payer.csv", payers, Payer),
        ("patient.csv", patients, Patient),
        ("corporate_account.csv", corporate_accounts, CorporateAccount),
        ("doctor_contract.csv", doctor_contracts, DoctorContract),
        ("credit_account.csv", credit_accounts, CreditAccount),
        ("doctor_session.csv", sessions, DoctorSession),
        ("appointment_slot.csv", slots, AppointmentSlot),
        ("op_consultation.csv", consultations, OPConsultation),
        ("billing_charge.csv", charges, BillingCharge),
        ("claim.csv", claims, Claim),
        ("claim_status_event.csv", claim_events, ClaimStatusEvent),
        ("payment.csv", payments, Payment),
        ("payment_allocation.csv", payment_allocations, PaymentAllocation),
        ("remittance_allocation.csv", remittance_allocations, RemittanceAllocation),
        ("doctor_payout.csv", payouts, DoctorPayout),
        ("ot_session.csv", ot_sessions, OTSession),
        ("procedure_case.csv", procedure_cases, ProcedureCase),
    ]

    counts = {}
    for filename, queryset, model in exports:
        fields = local_fields(model)
        dump_queryset(output_dir / filename, queryset.order_by(*model._meta.ordering), fields)
        counts[filename] = queryset.count()

    readme = {
        "extractType": "live_canonical_period_extract",
        "runId": run.run_id,
        "periodStart": str(period_start),
        "periodEnd": str(period_end),
        "asOfDate": str(run.as_of_date),
        "note": (
            "This is a live July 2026 canonical synthetic extract from the deployed EDNS service. "
            "It is not a slice of the repo zip, because the repo zip ends on 2026-06-30."
        ),
        "counts": counts,
    }
    (output_dir / "manifest.json").write_text(json.dumps(readme, indent=2))
    (output_dir / "README.txt").write_text(
        "Live July 2026 canonical synthetic extract.\n"
        f"Run ID: {run.run_id}\n"
        f"Period: {period_start} to {period_end}\n"
        f"As of: {run.as_of_date}\n"
        "The original repo raw zip covers 2024-07-01 to 2026-06-30 only, so this folder was exported "
        "from the deployed canonical tables backing the live July 2026 APIs.\n"
    )


if __name__ == "__main__":
    main()
