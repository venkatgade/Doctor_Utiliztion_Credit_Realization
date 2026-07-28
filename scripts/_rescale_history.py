"""Rewrite the canonical transactional history to a real 300-bed hospital at ~Rs 350 Cr a year.

    docker exec performance-web python /scripts/_rescale_history.py --dry-run
    docker exec performance-web python /scripts/_rescale_history.py

WHY
---
The dataset billed Rs 1.5 Cr a month -- Rs 18 Cr a year for 300 beds, roughly a twentieth of
reality -- because it had three service codes, all OPD ancillary, and no inpatient revenue at all.
Every "Cr" figure the product published was really lakhs. See edns_engine/tariffs.py for the
revenue model this rewrites to, and edns_engine/encounter_factory.py for the claim lifecycle.

WHAT IT TOUCHES
---------------
Preserved, never rewritten:
    Facility, Department, Specialty, Doctor, Payer, Patient, CorporateAccount, DoctorContract
    every existing DoctorSession, AppointmentSlot, OPConsultation, OTSession, ProcedureCase
    every CalculationRun, MeasureResult, KpiResult, signal/situation history

Added:
    OPD sessions/slots/consultations to lift each day to ~797 encounters (a 300-bed hospital's
    real OPD load; the old data ran ~170/day on historical days)
    inpatient admissions at ~49/day with bed-days, critical care, theatre, implants, pharmacy,
    consumables, inpatient labs/imaging and professional fees
    OT sessions and procedure cases to carry the surgical admissions

Rebuilt from scratch (every row replaced):
    BillingCharge, Claim, ClaimStatusEvent, Payment, PaymentAllocation, RemittanceAllocation

Charge and claim codes are reissued from CHG0000001/CLM0000001 -- they are derived documents, not
entity identities. No Facility/Doctor/Patient/Payer code changes.

AS-OF DISCIPLINE
----------------
Nothing is dated after the reporting date. The old data held claims submitted on 31 Jul and
remittances allocated to 17 Sep against an as-of of 25 Jul, which is why credit realisation read
83.3% when honouring as-of made it 23.5%. Charges stop at as-of, stays bill only the days already
consumed, and claim_lifecycle() emits only the adjudication and cash events that have happened.

IDEMPOTENCE
-----------
Per-day and committed per day. A day that already holds inpatient charges is skipped, so an
interrupted run resumes with --start at the last incomplete day. --rebuild-day-range forces days
to be redone.
"""
import argparse
import os
import random
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta

sys.path.insert(0, "/doctor-performance")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

from django.db import connection, transaction  # noqa: E402
from django.db.models import Count, Max, Sum  # noqa: E402
from django.utils import timezone  # noqa: E402

from edns_canonical.models import (  # noqa: E402
    AppointmentSlot, BillingCharge, Claim, ClaimStatusEvent, Doctor, DoctorSession, OPConsultation,
    OTSession, Patient, Payer, Payment, PaymentAllocation, ProcedureCase, RemittanceAllocation,
    Specialty,
)
from edns_engine import tariffs  # noqa: E402
from edns_engine.encounter_factory import (  # noqa: E402
    OPD_CLAIM_PROB, Sequencer, build_admission, build_claim_chain, build_opd_charges, build_slots,
    plan_opd_day,
)
from edns_engine.demo_pipeline import DemoProjectionService  # noqa: E402

OT_SPECIALTY_CODES = ["S004", "S005", "S006", "S007", "S008", "S009", "S010", "S011"]
OT_ROOMS = [f"OT{i:02d}" for i in range(1, 9)]


def log(message):
    print(f"[{timezone.now().strftime('%H:%M:%S')}] {message}", flush=True)


def money(value):
    return round(float(value or 0), 2)


def cr(value):
    return round(float(value or 0) / 1e7, 2)


# ---------------------------------------------------------------------------- purge

def purge_window(start, end, dry_run):
    """Purge only the credit chain and the charges inside [start, end].

    Used to rebuild one month first -- flow metrics for that month are self-contained, since a
    claim's amounts derive from its own charge. Balance metrics (open AR, ageing, DSO) span all
    history, so until the remaining months are rebuilt they report only this window's receivables.
    Claims, payments and allocations are derived documents with no independent identity, so they are
    cleared wholesale rather than by date.
    """
    counts = {
        "RemittanceAllocation": RemittanceAllocation.objects.count(),
        "PaymentAllocation": PaymentAllocation.objects.count(),
        "ClaimStatusEvent": ClaimStatusEvent.objects.count(),
        "Claim": Claim.objects.count(),
        "Payment": Payment.objects.count(),
        "BillingCharge in window": BillingCharge.objects.filter(
            charge_captured_at__date__gte=start, charge_captured_at__date__lte=end).count(),
        "BillingCharge outside window (kept)": BillingCharge.objects.exclude(
            charge_captured_at__date__gte=start, charge_captured_at__date__lte=end).count(),
    }
    log(f"window purge targets: {counts}")
    if dry_run:
        log("dry-run: nothing deleted")
        return counts
    RemittanceAllocation.objects.all().delete()
    PaymentAllocation.objects.all().delete()
    ClaimStatusEvent.objects.all().delete()
    Claim.objects.all().delete()
    Payment.objects.all().delete()
    BillingCharge.objects.filter(charge_captured_at__date__gte=start,
                                 charge_captured_at__date__lte=end).delete()
    log("window purge done")
    return counts


def purge_credit_tables(dry_run):
    counts = {
        "RemittanceAllocation": RemittanceAllocation.objects.count(),
        "PaymentAllocation": PaymentAllocation.objects.count(),
        "ClaimStatusEvent": ClaimStatusEvent.objects.count(),
        "Claim": Claim.objects.count(),
        "Payment": Payment.objects.count(),
        "BillingCharge": BillingCharge.objects.count(),
    }
    log(f"purge targets: {counts}")
    if dry_run:
        log("dry-run: nothing deleted")
        return counts
    # TRUNCATE, not queryset.delete().
    #
    # The ORM path took over 25 minutes on 258k charges without committing: Collector SELECTs every
    # primary key into memory, then issues batched DELETE ... WHERE id IN (...) against UUID primary
    # keys across six indexes, inside one transaction. Every table here is being emptied completely,
    # which is exactly what TRUNCATE is for -- it drops and recreates the table, so the cost does not
    # scale with row count.
    #
    # FK checks are disabled for the block because these six tables reference each other and there is
    # no truncation order that satisfies the constraints while each table still exists. Safe here
    # precisely because ALL rows in the whole reference set go: nothing is left to dangle. TRUNCATE
    # is DDL and self-commits, so this is not rollback-able -- the backup taken before the run is the
    # recovery path.
    tables = [
        RemittanceAllocation._meta.db_table,
        PaymentAllocation._meta.db_table,
        ClaimStatusEvent._meta.db_table,
        Claim._meta.db_table,
        Payment._meta.db_table,
        BillingCharge._meta.db_table,
    ]
    with connection.cursor() as cursor:
        cursor.execute("SET FOREIGN_KEY_CHECKS=0")
        try:
            for table in tables:
                cursor.execute(f"TRUNCATE TABLE `{table}`")
                log(f"  truncated {table}")
        finally:
            cursor.execute("SET FOREIGN_KEY_CHECKS=1")
    log("purge done")
    return counts


# ---------------------------------------------------------------------------- per-day build

def build_day(day, as_of, doctors, surgical_doctors, specialties_by_code, patients, seq, force=False):
    """Top up OPD to target, add the inpatient day, and price every charge. Returns a count dict."""
    is_sunday = day.weekday() == 6
    # OP-CONSULT is the marker: only the new tariff writes it (the old data used CONSULT), and it is
    # written for every encounter on the day being processed. An inpatient charge is the wrong
    # marker -- a 4-day stay admitted on the 22nd puts bed-day charges on the 23rd, 24th and 25th,
    # which made every day after an admission look already-rewritten and get skipped.
    if not force and BillingCharge.objects.filter(
            charge_captured_at__date=day, service_code="OP-CONSULT").exists():
        return {"skipped": 1}

    opd_target = int(round(tariffs.OPD_CONSULTS_PER_DAY * (tariffs.SUNDAY_OPD_FACTOR if is_sunday else 1.0)))
    existing = list(OPConsultation.objects.filter(occurred_at__date=day).select_related("doctor__department"))
    shortfall = max(0, opd_target - len(existing))

    sessions, new_consults, slot_plans = plan_opd_day(
        day, doctors, patients, shortfall, seq["session"], seq["consult"], is_sunday=is_sunday)
    DoctorSession.objects.bulk_create(sessions, batch_size=500)
    OPConsultation.objects.bulk_create([c for c, _, _ in new_consults], batch_size=1000)
    slots_written = build_slots(slot_plans, seq["slot"]) if slot_plans else 0

    # --- OPD charges: the freshly created encounters plus every pre-existing one, all repriced.
    patients_by_identifier = {p.patient_identifier: p for p in patients}
    charges = []
    for consult, patient, doctor in new_consults:
        captured = consult.completed_at + timedelta(minutes=random.randint(10, 90))
        if timezone.localdate(captured) > as_of:
            captured = consult.completed_at
        charges.extend(build_opd_charges(consult, patient, doctor, seq["charge"], captured))
    for consult in existing:
        patient = patients_by_identifier.get(consult.patient_identifier) or random.choice(patients)
        doctor = consult.doctor
        if doctor is None or doctor.department_id is None:
            continue
        captured = (consult.completed_at or consult.occurred_at) + timedelta(minutes=random.randint(10, 90))
        if timezone.localdate(captured) > as_of:
            captured = consult.occurred_at
        charges.extend(build_opd_charges(consult, patient, doctor, seq["charge"], captured))

    # --- inpatient day: admissions, with theatre cases for the surgical ones.
    ip_target = int(round(tariffs.IP_ADMISSIONS_PER_DAY * (tariffs.SUNDAY_IP_FACTOR if is_sunday else 1.0)))
    ot_sessions, procedure_cases, pending_admissions = [], [], []
    room_cursor = {}
    for _ in range(ip_target):
        doctor = random.choice(surgical_doctors if random.random() < tariffs.SURGICAL_ADMISSION_SHARE else doctors)
        if doctor.department_id is None:
            doctor = next((d for d in doctors if d.department_id), doctors[0])
        pending_admissions.append((doctor, random.choice(patients)))

    # Theatre capacity for the day, reused across surgical admissions.
    if not is_sunday or random.random() < tariffs.SUNDAY_OT_FACTOR:
        for room in OT_ROOMS:
            staffed_start = timezone.make_aware(datetime.combine(day, datetime.min.time())) + timedelta(hours=8)
            ot_sessions.append(OTSession(
                session_code=seq["ot"].next(), room_code=room,
                specialty=specialties_by_code.get(random.choice(OT_SPECIALTY_CODES)),
                staffed_start_at=staffed_start, staffed_end_at=staffed_start + timedelta(hours=10),
                staffed_minutes=600, status=OTSession.Status.COMPLETED,
            ))
            room_cursor[room] = staffed_start + timedelta(minutes=random.randint(10, 45))
    OTSession.objects.bulk_create(ot_sessions, batch_size=200)
    ot_by_room = {s.room_code: s for s in ot_sessions}

    admissions = []
    for doctor, patient in pending_admissions:
        case = None
        if ot_sessions and random.random() < tariffs.SURGICAL_ADMISSION_SHARE:
            room = random.choice(OT_ROOMS)
            ot_session = ot_by_room.get(room)
            cursor = room_cursor.get(room)
            if ot_session and cursor and cursor < ot_session.staffed_end_at - timedelta(minutes=60):
                group = tariffs.weighted_choice(tariffs.OT_GROUP_WEIGHTS)
                duration = {"Major": 190, "Intermediate": 120, "Minor": 60}[group]
                duration = max(45, int(random.gauss(duration, duration * 0.22)))
                actual_start = cursor + timedelta(minutes=random.randint(0, 25))
                actual_end = actual_start + timedelta(minutes=duration)
                case = ProcedureCase(
                    case_code=seq["case"].next(), ot_session=ot_session, room_code=room,
                    procedure_group=group, surgeon=doctor if doctor in surgical_doctors else random.choice(surgical_doctors),
                    planned_start_at=cursor, planned_end_at=cursor + timedelta(minutes=duration),
                    actual_start_at=actual_start, actual_end_at=actual_end, planned_minutes=duration,
                    actual_minutes=int((actual_end - actual_start).total_seconds() // 60),
                    status=ProcedureCase.Status.COMPLETED,
                )
                procedure_cases.append(case)
                room_cursor[room] = actual_end + timedelta(minutes=random.randint(15, 45))
        admissions.append((doctor, patient, case))
    ProcedureCase.objects.bulk_create(procedure_cases, batch_size=500)

    admission_groups = []
    for doctor, patient, case in admissions:
        reference, ip_charges, stay_days, icu_days, is_surgical = build_admission(
            day, doctor, patient, seq["admission"], seq["charge"], as_of,
            procedure_case=case, is_sunday=is_sunday)
        ip_charges = [c for c in ip_charges if timezone.localdate(c.charge_captured_at) <= as_of]
        if not ip_charges:
            continue
        charges.extend(ip_charges)
        admission_groups.append((reference, patient, ip_charges))

    BillingCharge.objects.bulk_create(charges, batch_size=1000)
    return {
        "sessions": len(sessions), "slots": slots_written, "new_consults": len(new_consults),
        "existing_consults": len(existing), "charges": len(charges),
        "ot_sessions": len(ot_sessions), "procedure_cases": len(procedure_cases),
        "admissions": len(admission_groups),
        "gross": sum(float(c.gross_amount) for c in charges),
        "ip_gross": sum(float(c.gross_amount) for c in charges
                        if c.encounter_class != BillingCharge.EncounterClass.OPD),
    }


# ---------------------------------------------------------------------------- claims

def build_claims_for_charges(as_of, seq, batch_days, start, end, default_payer):
    """Rebuild the credit chain off the new charges, a window of days at a time.

    The per-claim rules -- OPD claims a line at a time, inpatient claims one bill per admission --
    live in encounter_factory.build_claim_chain, shared with the daily generator so both produce the
    same thing. Batching keeps each transaction and each in-memory charge list bounded.
    """
    totals = defaultdict(float)
    day = start
    while day <= end:
        window_end = min(end, day + timedelta(days=batch_days - 1))
        charges = list(BillingCharge.objects
                       .filter(charge_captured_at__date__gte=day, charge_captured_at__date__lte=window_end)
                       .select_related("payer", "doctor", "department"))
        if not charges:
            day = window_end + timedelta(days=1)
            continue
        counts = build_claim_chain(charges, as_of, seq, default_payer, OPD_CLAIM_PROB)
        for key, value in counts.items():
            totals[key] += value
        log(f"  claims {day}..{window_end}: {counts['claims']:,} claims, {counts['allocations']:,} allocations")
        day = window_end + timedelta(days=1)
    return totals


# ---------------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--as-of", help="YYYY-MM-DD reporting date. Defaults to the latest run's as_of_date.")
    parser.add_argument("--start", help="YYYY-MM-DD first day to rewrite. Defaults to the earliest OPConsultation.")
    parser.add_argument("--end", help="YYYY-MM-DD last day to rewrite. Defaults to --as-of.")
    parser.add_argument("--dry-run", action="store_true", help="Report the plan and the model, write nothing.")
    parser.add_argument("--force", action="store_true", help="Rebuild days that already carry inpatient charges.")
    parser.add_argument("--claim-batch-days", type=int, default=7, help="Days of charges per claim-build batch.")
    parser.add_argument("--window-only", action="store_true",
                        help="Rebuild just --start..--end: purge the credit chain and only the charges inside the "
                             "window, leaving charges outside it untouched. Use to get one month real before "
                             "backfilling the rest of history.")
    parser.add_argument("--skip-purge", action="store_true",
                        help="Leave existing charges/claims in place and issue new codes above the current maximum. "
                             "For validating a short --start/--end slice without wiping the dataset.")
    parser.add_argument("--seed", type=int, default=20260726, help="RNG seed, so a rerun reproduces the same dataset.")
    args = parser.parse_args()
    random.seed(args.seed)

    run = DemoProjectionService.latest_run()
    as_of = datetime.strptime(args.as_of, "%Y-%m-%d").date() if args.as_of else run.as_of_date
    first_consult = OPConsultation.objects.order_by("occurred_at").values_list("occurred_at", flat=True).first()
    start = datetime.strptime(args.start, "%Y-%m-%d").date() if args.start else first_consult.date()
    end = datetime.strptime(args.end, "%Y-%m-%d").date() if args.end else as_of

    log("=" * 78)
    log("REVENUE MODEL")
    for key, value in tariffs.model_summary().items():
        log(f"  {key:32} {value}")
    log("=" * 78)
    log(f"as-of {as_of} | rewriting {start} .. {end} ({(end - start).days + 1} days) | seed {args.seed}")

    before = {
        "charges": BillingCharge.objects.count(),
        "gross_cr": cr(BillingCharge.objects.aggregate(v=Sum("gross_amount"))["v"]),
        "claims": Claim.objects.count(),
        "submitted_cr": cr(Claim.objects.aggregate(v=Sum("submitted_amount"))["v"]),
        "open_ar_cr": cr(Claim.objects.aggregate(v=Sum("outstanding_amount"))["v"]),
    }
    log(f"BEFORE: {before}")

    if args.dry_run:
        opd_days = (end - start).days + 1
        log(f"dry-run projection: ~{opd_days * tariffs.OPD_CONSULTS_PER_DAY:,} OPD encounters, "
            f"~{opd_days * tariffs.IP_ADMISSIONS_PER_DAY:,} admissions, "
            f"~Rs {tariffs.expected_annual_revenue_cr() * opd_days / 365:,.0f} Cr billed")
        purge_credit_tables(dry_run=True)
        return

    if args.skip_purge:
        log("--skip-purge: existing charges and claims retained; new codes issued above current maximum")
    elif args.window_only:
        purge_window(start, end, dry_run=False)
    else:
        purge_credit_tables(dry_run=False)

    doctors = list(Doctor.objects.select_related("department", "specialty", "facility").filter(department__isnull=False))
    surgical = [d for d in doctors if d.specialty and d.specialty.code in OT_SPECIALTY_CODES] or doctors
    specialties_by_code = {s.code: s for s in Specialty.objects.filter(code__in=OT_SPECIALTY_CODES)}
    patients = list(Patient.objects.select_related("payer").all())
    default_payer = Payer.objects.filter(code="PAY002").first() or Payer.objects.first()
    if not doctors or not patients:
        raise SystemExit("No Doctor or Patient rows -- cannot rewrite.")
    log(f"reference data: {len(doctors)} doctors ({len(surgical)} surgical), {len(patients):,} patients")

    # Derived-document codes restart at 1 after a purge. Entity-adjacent codes (sessions, slots,
    # consultations, OT) are offset well clear of the preserved rows so nothing collides.
    derived_offset = 5_000_000 if args.skip_purge else 0
    if args.window_only and not args.skip_purge:
        # Charges outside the window survive and keep their CHG codes, so new ones must start above
        # the highest existing suffix. Claims/payments/allocations are cleared wholesale, so those
        # restart at 1.
        existing = BillingCharge.objects.filter(charge_code__startswith="CHG").aggregate(m=Max("charge_code"))["m"]
        charge_start = int(existing[3:]) if existing and existing[3:].isdigit() else 0
        log(f"--window-only: charge codes continue from {existing or 'CHG0000000'}")
    else:
        charge_start = derived_offset
    seq = {
        "session": Sequencer("SES", DoctorSession.objects.count() + 2_000_000),
        "consult": Sequencer("ENC", OPConsultation.objects.count() + 2_000_000),
        "slot": Sequencer("SLT", AppointmentSlot.objects.count() + 2_000_000),
        "charge": Sequencer("CHG", charge_start),
        "ot": Sequencer("OTS", OTSession.objects.count() + 2_000_000),
        "case": Sequencer("CAS", ProcedureCase.objects.count() + 2_000_000),
        "admission": Sequencer("ADM", derived_offset),
        "claim": Sequencer("CLM", derived_offset),
        "payment": Sequencer("PAYM", derived_offset),
        "alloc": Sequencer("ALC", derived_offset),
    }

    started = time.time()
    running = defaultdict(float)
    day = start
    # After a full purge no day can already be built, so the per-day "already rewritten" probe is
    # pure cost: it filters on service_code, which is unindexed, so every day scanned the whole
    # charge table and the scan grew as the table did. Skipped unless charges actually survived.
    skip_marker_probe = args.force or not (args.skip_purge or args.window_only)
    if skip_marker_probe:
        log("full purge: skipping the per-day already-rewritten probe (nothing can pre-exist)")
    while day <= end:
        with transaction.atomic():
            counts = build_day(day, as_of, doctors, surgical, specialties_by_code, patients, seq,
                               force=skip_marker_probe)
        for key, value in counts.items():
            running[key] += value
        if counts.get("skipped"):
            log(f"{day}: skipped (already rewritten)")
        elif day.day == 1 or day == end:
            elapsed = time.time() - started
            log(f"{day}: charges so far {running['charges']:,.0f}  "
                f"gross Rs {cr(running['gross'])} Cr  admissions {running['admissions']:,.0f}  "
                f"[{elapsed / 60:.1f} min]")
        day += timedelta(days=1)
    log(f"charges written: {running['charges']:,.0f} "
        f"(gross Rs {cr(running['gross'])} Cr, of which IP/OT Rs {cr(running['ip_gross'])} Cr) "
        f"in {(time.time() - started) / 60:.1f} min")

    log("rebuilding claims, payments and allocations")
    claim_totals = build_claims_for_charges(as_of, seq, args.claim_batch_days, start, end, default_payer)
    log(f"claims: {claim_totals['claims']:,.0f} | submitted Rs {cr(claim_totals['submitted'])} Cr "
        f"| paid Rs {cr(claim_totals['paid'])} Cr | open AR Rs {cr(claim_totals['outstanding'])} Cr")

    after = {
        "charges": BillingCharge.objects.count(),
        "gross_cr": cr(BillingCharge.objects.aggregate(v=Sum("gross_amount"))["v"]),
        "claims": Claim.objects.count(),
        "submitted_cr": cr(Claim.objects.aggregate(v=Sum("submitted_amount"))["v"]),
        "open_ar_cr": cr(Claim.objects.aggregate(v=Sum("outstanding_amount"))["v"]),
    }
    log(f"BEFORE: {before}")
    log(f"AFTER : {after}")

    days = (end - start).days + 1
    # Annualise the WINDOW's own billing, not the whole table -- in --window-only mode the table
    # still holds months that were not rewritten, and dividing that by the window's day count
    # reported nonsense (Rs 896 Cr against a Rs 350 Cr target).
    window_gross = cr(BillingCharge.objects.filter(
        charge_captured_at__date__gte=start, charge_captured_at__date__lte=end)
        .aggregate(v=Sum("gross_amount"))["v"])
    log(f"window gross: Rs {window_gross} Cr over {days} days "
        f"-> annualised Rs {window_gross / days * 365:,.1f} Cr (target Rs {tariffs.TARGET_ANNUAL_REVENUE_CR} Cr)")
    log("  annualising a month-to-date window understates the run rate: Sundays are lighter and an "
        "admission still in progress on the as-of date has only billed the days consumed.")
    late = RemittanceAllocation.objects.filter(allocated_at__date__gt=as_of).count()
    future_claims = Claim.objects.filter(submitted_at__date__gt=as_of).count()
    log(f"as-of violations: {late} allocations and {future_claims} claims dated after {as_of} (must be 0)")
    log(f"total elapsed {(time.time() - started) / 60:.1f} min")
    log("next: python /doctor-performance/manage.py generate_daily_data --date "
        f"{as_of} --skip-compute is NOT needed; run the recompute, then rebuild the exports.")


if __name__ == "__main__":
    main()
