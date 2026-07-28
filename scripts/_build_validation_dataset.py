"""Validation dataset: every calculated number with its child splits, straight from raw canonical rows.

Written for reconciliation. Each CSV totals to the level above it, so a reviewer can add a column up
and land on the parent figure -- department-wise sums to enterprise, doctor-wise sums to department,
payer-wise sums to payor-type, and so on. Every value is a SQL-reproducible aggregate; nothing here
reads the API or any cached projection.

Outputs into --outdir:

  OPD (appointment / walk-in / no-show / utilisation)
    opd_enterprise.csv            one row: the enterprise totals
    opd_by_specialty.csv          split by specialty
    opd_by_department.csv         split by department
    opd_by_doctor.csv             split by doctor (with its specialty + department parent keys)
    opd_by_day.csv                split by calendar day
    opd_by_hour.csv               split by hour of day
  Credit realisation / AR
    credit_enterprise.csv         one row: the enterprise totals
    credit_by_payor_type.csv      split by payer type (insurer / TPA / corporate / self-pay)
    credit_by_payer.csv           split by payer, carrying its payor-type parent key
    credit_by_doctor.csv          split by treating doctor
    credit_by_facility.csv        split by facility
    credit_ageing_by_payer.csv    AR ageing bucket x payer matrix
    credit_recovery_by_band.csv   observed recovery rate per age band x denial state
  reconciliation_checks.csv       parent-vs-sum-of-children assertions, each PASS/FAIL
  README.txt                      column definitions and the exact rule behind each metric

Run:
  docker exec performance-web python /scripts/_build_validation_dataset.py \
      --outdir /doctor-performance/verification_exports/validation_dataset
"""
import argparse
import csv
import os
import sys
from collections import defaultdict
from datetime import timedelta

sys.path.insert(0, "/doctor-performance")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

from django.db.models import Count, Q, Sum  # noqa: E402

from edns_canonical.models import (  # noqa: E402
    AppointmentSlot, BillingCharge, Claim, ClaimStatusEvent, DoctorSession, OPConsultation, Payer,
    PaymentAllocation, RemittanceAllocation,
)
from edns_engine.demo_pipeline import DemoProjectionService  # noqa: E402

RUN = DemoProjectionService.latest_run()
PSTART, PEND, ASOF = RUN.period_start, RUN.period_end, RUN.as_of_date
BOOKED = ["booked", "completed", "no_show"]

# Period-scoped querysets stop at the as-of date, not at the period end.
#
# They used to run to PEND. With a period of 1-31 Jul and an as-of of 25 Jul that included six days
# of activity that had not happened yet: 781 claims worth Rs 6.41L submitted after the reporting
# date, and cash allocated as far out as 17 September counted as though it had arrived. Credit
# realisation read 83.3% on that basis; honouring as-of it was 23.5%. A month-to-date figure has to
# stop at the date it is "to".
PEND_ASOF = min(PEND, ASOF)

SLOTS = AppointmentSlot.objects.filter(starts_at__date__gte=PSTART, starts_at__date__lte=PEND_ASOF)
CONSULTS = OPConsultation.objects.filter(occurred_at__date__gte=PSTART, occurred_at__date__lte=PEND_ASOF)
CLAIMS = Claim.objects.filter(submitted_at__date__gte=PSTART, submitted_at__date__lte=PEND_ASOF)
CHARGES = BillingCharge.objects.filter(charge_captured_at__date__gte=PSTART, charge_captured_at__date__lte=PEND_ASOF)
OPD_CHARGES = CHARGES.filter(encounter_class__in=[BillingCharge.EncounterClass.OPD,
                                                 BillingCharge.EncounterClass.DAYCARE])


def pct(part, whole, nd=1):
    return round(part / whole * 100, nd) if whole else 0.0


def money(value):
    return round(float(value or 0), 2)


# ---------------------------------------------------------------------------- OPD
def opd_row(label, parent, slots_qs, consults_qs, sessions_qs=None):
    published = slots_qs.count()
    booked = slots_qs.filter(booking_status__in=BOOKED).count()
    no_show = slots_qs.filter(booking_status="no_show").count()
    attended = consults_qs.filter(slot__isnull=False).count()
    walk_in = consults_qs.filter(slot__isnull=True).count()
    total = consults_qs.count()
    open_slots = published - booked
    published_minutes = (sessions_qs.aggregate(v=Sum("published_minutes"))["v"] or 0) if sessions_qs is not None else ""

    # OPD revenue for exactly the encounters in this scope. Attributed through the consultation
    # rather than by re-filtering charges on doctor/specialty columns, so every split totals to the
    # parent by construction -- a charge is captured up to 90 minutes after the encounter and can
    # cross midnight, which would put it in a different day bucket than its consultation.
    #
    # The workbook previously carried no revenue column at all: it reported slots, consultations,
    # utilisation and no-show rates, and nothing about what any of that activity earned.
    rev = OPD_CHARGES.filter(consultation__in=consults_qs).aggregate(
        lines=Count("id"), gross=Sum("gross_amount"), discount=Sum("discount_amount"),
        net=Sum("net_billable_amount"), patient=Sum("patient_responsibility_amount"),
        payer=Sum("payer_responsibility_amount"))
    gross, net = money(rev["gross"]), money(rev["net"])
    return {
        "scope": label,
        "parent": parent,
        "sessions": sessions_qs.count() if sessions_qs is not None else "",
        "published_session_minutes": published_minutes,
        "published_slots": published,
        "booked_slots": booked,
        "open_slots": open_slots,
        "attended_slots": attended,
        "no_show_slots": no_show,
        "slot_utilisation_pct": pct(booked, published),
        "no_show_rate_pct_of_booked": pct(no_show, booked),
        "opd_consultations_total": total,
        "appointment_consultations": attended,
        "walk_in_consultations": walk_in,
        "appointment_share_pct": pct(attended, total),
        "walk_in_share_pct": pct(walk_in, total),
        "opd_charge_lines": rev["lines"] or 0,
        "opd_gross_revenue": gross,
        "opd_discount": money(rev["discount"]),
        "opd_net_revenue": net,
        "opd_patient_responsibility": money(rev["patient"]),
        "opd_payer_responsibility": money(rev["payer"]),
        "opd_net_revenue_per_consultation": round(net / total, 2) if total else 0.0,
        "opd_net_revenue_per_published_slot": round(net / published, 2) if published else 0.0,
    }


def build_opd():
    out = {}
    sessions = DoctorSession.objects.filter(planned_start_at__date__gte=PSTART, planned_start_at__date__lte=PEND)
    out["opd_enterprise"] = [opd_row("ENTERPRISE", "", SLOTS, CONSULTS, sessions)]

    rows = []
    for code, name in sorted({(c, n) for c, n in CONSULTS.values_list("doctor__specialty__code", "doctor__specialty__name") if c}):
        rows.append(opd_row(name or code, "ENTERPRISE",
                            SLOTS.filter(session__doctor__specialty__code=code),
                            CONSULTS.filter(doctor__specialty__code=code),
                            sessions.filter(doctor__specialty__code=code)))
    out["opd_by_specialty"] = sorted(rows, key=lambda r: -r["opd_consultations_total"])

    rows = []
    for code, name in sorted({(c, n) for c, n in CONSULTS.values_list("doctor__department__code", "doctor__department__name") if c}):
        rows.append(opd_row(name or code, "ENTERPRISE",
                            SLOTS.filter(session__doctor__department__code=code),
                            CONSULTS.filter(doctor__department__code=code),
                            sessions.filter(doctor__department__code=code)))
    out["opd_by_department"] = sorted(rows, key=lambda r: -r["opd_consultations_total"])

    rows = []
    doctors = sorted({(c, n, s, d) for c, n, s, d in CONSULTS.values_list(
        "doctor__code", "doctor__name", "doctor__specialty__name", "doctor__department__name") if c})
    for code, name, spec, dept in doctors:
        row = opd_row(name or code, spec or "",
                      SLOTS.filter(session__doctor__code=code),
                      CONSULTS.filter(doctor__code=code),
                      sessions.filter(doctor__code=code))
        row["doctor_code"] = code
        row["specialty"] = spec or ""
        row["department"] = dept or ""
        rows.append(row)
    out["opd_by_doctor"] = sorted(rows, key=lambda r: -r["opd_consultations_total"])

    rows = []
    day = PSTART
    while day <= min(PEND, ASOF):
        rows.append(opd_row(str(day), "ENTERPRISE",
                            SLOTS.filter(starts_at__date=day),
                            CONSULTS.filter(occurred_at__date=day),
                            sessions.filter(planned_start_at__date=day)))
        day += timedelta(days=1)
    out["opd_by_day"] = rows

    rows = []
    for hour in range(24):
        row = opd_row(f"{hour:02d}:00", "ENTERPRISE",
                      SLOTS.filter(starts_at__hour=hour),
                      CONSULTS.filter(occurred_at__hour=hour))
        if row["published_slots"] or row["opd_consultations_total"]:
            rows.append(row)
    out["opd_by_hour"] = rows
    return out


# ---------------------------------------------------------------------------- credit / AR
def credit_row(label, parent, claims_qs, all_claims_qs=None):
    """all_claims_qs is the unfiltered (all-time) claim set for this scope -- AR is a balance, so
    outstanding and ageing must NOT be period-scoped, while the flow ratios must be."""
    ar_qs = all_claims_qs if all_claims_qs is not None else claims_qs
    agg = claims_qs.aggregate(
        submitted=Sum("submitted_amount"), approved=Sum("approved_amount"), paid=Sum("paid_amount"),
        denied=Sum("denied_amount"), short=Sum("short_paid_amount"),
        disallowed=Sum("disallowed_amount"), n=Count("id"))
    submitted = money(agg["submitted"])
    disallowed = money(agg["disallowed"])
    allocated = money(RemittanceAllocation.objects.filter(claim__in=claims_qs).aggregate(v=Sum("allocated_amount"))["v"])
    open_ar = money(ar_qs.aggregate(v=Sum("outstanding_amount"))["v"])
    ar_90 = money(ar_qs.filter(due_date__isnull=False, due_date__lt=ASOF - timedelta(days=90))
                  .aggregate(v=Sum("outstanding_amount"))["v"])
    ar_dated = money(ar_qs.filter(due_date__isnull=False).aggregate(v=Sum("outstanding_amount"))["v"])
    # Collection efficiency is a COHORT metric: of the claim value that fell due inside the period,
    # how much cash was allocated against THOSE claims inside the period.
    #
    # It used to divide all cash allocated in the window by the value that fell due in the window --
    # two unrelated populations. On July 2026 that read 62.98% from a numerator of Rs 68.10L, of
    # which Rs 50.05L belonged to older claims and Rs 18.05L to July claims not due until August,
    # over a denominator of Rs 1.08 Cr of claims submitted between 31 May and 1 July. The cash that
    # actually landed against the fell-due cohort was Rs 51.44L, a true 47.6%. The reported figure
    # was neither number.
    #
    # collected_in_period stays as-is -- all cash movement in the window is a real and useful figure
    # -- but it is no longer used as this ratio's numerator.
    fell_due_qs = ar_qs.filter(due_date__gte=PSTART, due_date__lte=PEND)
    collected_in_period = money(RemittanceAllocation.objects
                               .filter(claim__in=ar_qs, allocated_at__date__gte=PSTART, allocated_at__date__lte=ASOF)
                               .aggregate(v=Sum("allocated_amount"))["v"])
    fell_due_in_period = money(fell_due_qs.aggregate(v=Sum("submitted_amount"))["v"])
    collected_on_fell_due = money(RemittanceAllocation.objects
                                 .filter(claim__in=fell_due_qs, allocated_at__date__gte=PSTART,
                                         allocated_at__date__lte=ASOF)
                                 .aggregate(v=Sum("allocated_amount"))["v"])
    window_billed = money(ar_qs.filter(submitted_at__date__gt=ASOF - timedelta(days=90),
                                       submitted_at__date__lte=ASOF).aggregate(v=Sum("submitted_amount"))["v"])
    # "Adjudicated" means the payer has actually decided. Excluding only PREPARED excluded nothing --
    # no claim was ever in that state -- so first-pass acceptance was computed over claims the payer
    # had not looked at yet. A claim in submitted/queried has no decision to be clean or otherwise.
    undecided = [Claim.Status.PREPARED, Claim.Status.SUBMITTED, Claim.Status.ACKNOWLEDGED, Claim.Status.QUERIED]
    decided = claims_qs.exclude(status__in=undecided)
    n_decided = decided.count()
    # Never queried and not denied. This is measured off the audit trail, not off current status: a
    # queried claim that was later approved has moved on from `queried`, so testing the status field
    # alone always found zero and the metric silently restated the denial rate.
    queried_ids = ClaimStatusEvent.objects.filter(claim__in=decided, status_code="queried").values("claim_id")
    clean = decided.exclude(id__in=queried_ids).exclude(status=Claim.Status.DENIED).count()
    return {
        "scope": label,
        "parent": parent,
        "claims": agg["n"] or 0,
        "submitted_amount": submitted,
        "approved_amount": money(agg["approved"]),
        "claim_paid_amount": money(agg["paid"]),
        "remittance_allocated_amount": allocated,
        "denied_amount": money(agg["denied"]),
        "disallowed_amount": disallowed,
        "short_paid_amount": money(agg["short"]),
        "credit_realisation_pct": pct(allocated, submitted, 2),
        # Leakage is every rupee of submitted value that will not become cash: contractual
        # disallowance, outright denial, and unrecovered short-pay.
        #
        # disallowed_amount was missing from this numerator, which understated leakage badly. On July
        # 2026 the reported figure was 5.94% against a true 16.70% -- and 16.70% is exactly
        # 100 - credit_realisation_pct, which is the arithmetic proof the numerator was incomplete.
        # The gap was Rs 8.28L of contractual write-down carried on 8,668 of 8,672 claims with
        # denied_amount left at zero, so it appeared in no leakage figure at all.
        "leakage_pct": pct(disallowed + money(agg["denied"]) + money(agg["short"]), submitted, 2),
        "denial_leakage_pct": pct(money(agg["denied"]), submitted, 2),
        "disallowance_leakage_pct": pct(disallowed, submitted, 2),
        "shortpay_leakage_pct": pct(money(agg["short"]), submitted, 2),
        "collected_in_period": collected_in_period,
        "fell_due_in_period": fell_due_in_period,
        "collected_on_fell_due_cohort": collected_on_fell_due,
        "collection_efficiency_pct": pct(collected_on_fell_due, fell_due_in_period, 2),
        "first_pass_acceptance_pct": pct(clean, n_decided, 2),
        "open_ar_all_time": open_ar,
        "ar_above_90_all_time": ar_90,
        "ar_above_90_pct": pct(ar_90, ar_dated, 2),
        "trailing_90d_billed": window_billed,
        "dso_days": round(open_ar / (window_billed / 90), 1) if window_billed else 0.0,
    }


AGE_BANDS = (("0-30", 0, 30), ("31-60", 31, 60), ("61-90", 61, 90),
             ("91-120", 91, 120), ("121-180", 121, 180), ("180+", 181, None))


def band_qs(qs, low, high):
    """Age bands, matching the API's rule that negative age clips to 0.

    A claim whose due_date is still in the future is outstanding but not yet overdue. Excluding it
    from every band left it in no bucket at all -- Rs 20.05L of real open AR vanished from the
    ageing split and the enterprise total stopped reconciling. module2_ageing() clips age below zero
    to 0 and folds those claims into 0-30, so the first band carries no upper bound here.
    """
    qs = qs.filter(due_date__isnull=False)
    if low == 0:
        return qs.filter(due_date__gte=ASOF - timedelta(days=high)) if high is not None else qs
    qs = qs.filter(due_date__lte=ASOF - timedelta(days=low))
    if high is not None:
        qs = qs.filter(due_date__gte=ASOF - timedelta(days=high))
    return qs


def build_credit():
    out = {}
    all_claims = Claim.objects.all()
    out["credit_enterprise"] = [credit_row("ENTERPRISE", "", CLAIMS, all_claims)]

    rows = []
    for ptype in sorted({p for p in Payer.objects.values_list("payer_type", flat=True) if p}):
        rows.append(credit_row(ptype, "ENTERPRISE",
                               CLAIMS.filter(payer__payer_type=ptype),
                               all_claims.filter(payer__payer_type=ptype)))
    self_pay = CHARGES.filter(payer__isnull=True, corporate_account__isnull=True)
    rows.append({**{k: 0 for k in rows[0]},
                 "scope": "self_pay", "parent": "ENTERPRISE",
                 "claims": self_pay.count(),
                 "submitted_amount": money(self_pay.aggregate(v=Sum("net_billable_amount"))["v"]),
                 "remittance_allocated_amount": money(self_pay.aggregate(v=Sum("patient_responsibility_amount"))["v"]),
                 "credit_realisation_pct": "n/a (no claim filed; settled at counter)",
                 "open_ar_all_time": 0.0, "dso_days": 0.0})
    out["credit_by_payor_type"] = rows

    rows = []
    for code, name, ptype in sorted(Payer.objects.values_list("code", "name", "payer_type")):
        rows.append({**credit_row(name or code, ptype or "", CLAIMS.filter(payer__code=code),
                                  all_claims.filter(payer__code=code)),
                     "payer_code": code, "payor_type": ptype or ""})
    out["credit_by_payer"] = sorted(rows, key=lambda r: -r["open_ar_all_time"])

    rows = []
    for code, name, spec in sorted({(c, n, s) for c, n, s in CLAIMS.values_list(
            "doctor__code", "doctor__name", "doctor__specialty__name") if c}):
        rows.append({**credit_row(name or code, spec or "", CLAIMS.filter(doctor__code=code),
                                  all_claims.filter(doctor__code=code)),
                     "doctor_code": code, "specialty": spec or ""})
    out["credit_by_doctor"] = sorted(rows, key=lambda r: -r["submitted_amount"])

    rows = []
    for code, name in sorted({(c, n) for c, n in CLAIMS.values_list(
            "doctor__facility__code", "doctor__facility__name") if c}):
        rows.append(credit_row(name or code, "ENTERPRISE",
                               CLAIMS.filter(doctor__facility__code=code),
                               all_claims.filter(doctor__facility__code=code)))
    out["credit_by_facility"] = rows

    # AR ageing bucket x payer (balance, all-time by definition)
    rows = []
    for code, name, ptype in sorted(Payer.objects.values_list("code", "name", "payer_type")):
        payer_claims = all_claims.filter(payer__code=code)
        row = {"payer": name or code, "payer_code": code, "payor_type": ptype or ""}
        total = 0.0
        for label, low, high in AGE_BANDS:
            cohort = band_qs(payer_claims, low, high)
            value = money(cohort.aggregate(v=Sum("outstanding_amount"))["v"])
            row[f"bucket_{label}_value"] = value
            row[f"bucket_{label}_accounts"] = cohort.count()
            total += value
        row["total_open_ar"] = round(total, 2)
        rows.append(row)
    out["credit_ageing_by_payer"] = sorted(rows, key=lambda r: -r["total_open_ar"])

    # observed recovery per age band x denial state
    rows = []
    for label, low, high in AGE_BANDS:
        for denied in (False, True):
            cohort = band_qs(all_claims, low, high)
            cohort = cohort.filter(denied_amount__gt=0) if denied else cohort.filter(denied_amount=0)
            billed = money(cohort.aggregate(v=Sum("submitted_amount"))["v"])
            recovered = money(RemittanceAllocation.objects.filter(claim__in=cohort)
                              .aggregate(v=Sum("allocated_amount"))["v"])
            rows.append({
                "age_band_days": label, "was_denied": denied, "claims": cohort.count(),
                "submitted_amount": billed, "recovered_amount": recovered,
                "observed_recovery_rate_pct": pct(recovered, billed, 1),
            })
    out["credit_recovery_by_band"] = rows
    return out


# ---------------------------------------------------------------------------- claim funnel
FUNNEL_STAGES = (
    ("1_billed", "Credit billed", "every claim submitted in the period"),
    ("2_created", "Claim created", "same rows -- no separate creation timestamp exists in the source model"),
    ("3_validated", "Validated", "claims with a payer set (validation proxy; no validation event is stored)"),
    ("4_submitted", "Submitted", "claims with submitted_at set -- the authoritative submission field"),
    ("5_acknowledged", "Payer acknowledged", "submitted claims carrying a payment_posted / terminal status event"),
    ("6_adjudicated", "Adjudicated", "acknowledged claims whose status is paid / partially paid / denied"),
    ("7_paid", "Paid or partially paid", "adjudicated claims with paid_amount > 0"),
    ("8_reconciled", "Reconciled", "claims with a RemittanceAllocation -- cash matched to the claim"),
)


def build_funnel():
    """The 8-stage claim funnel, plus the audit-trail coverage that determines several stages.

    Stage 4 read 2.6% for July 2026 because it was gated on a ClaimStatusEvent row that
    generate_daily_data never wrote, and stage 8 read 2.7% because the same command wrote a
    PaymentAllocation without its matching RemittanceAllocation. Neither was a business backlog --
    both were missing audit records. The coverage table below exists so that class of defect is
    visible as coverage rather than mistaken for conversion.
    """
    acked = set(ClaimStatusEvent.objects.filter(claim__in=CLAIMS,
               status_code__in=["payment_posted", "partially_paid", "paid", "denied"])
               .values_list("claim_id", flat=True))
    remit = set(RemittanceAllocation.objects.filter(claim__in=CLAIMS).values_list("claim_id", flat=True))
    terminal = [Claim.Status.PARTIALLY_PAID, Claim.Status.PAID, Claim.Status.DENIED]
    stage_qs = {
        "1_billed": CLAIMS,
        "2_created": CLAIMS,
        "3_validated": CLAIMS.exclude(payer__isnull=True),
        "4_submitted": CLAIMS.filter(submitted_at__isnull=False),
        "5_acknowledged": CLAIMS.filter(id__in=acked),
        "6_adjudicated": CLAIMS.filter(id__in=acked, status__in=terminal),
        "7_paid": CLAIMS.filter(id__in=acked, status__in=terminal[:2]).exclude(paid_amount=0),
        "8_reconciled": CLAIMS.filter(id__in=remit),
    }
    rows, prev = [], None
    for key, name, rule in FUNNEL_STAGES:
        qs = stage_qs[key]
        count = qs.count()
        rows.append({
            "stage": key, "name": name, "claims": count,
            "submitted_value": money(qs.aggregate(v=Sum("submitted_amount"))["v"]),
            "conversion_from_previous_pct": pct(count, prev) if prev else 100.0,
            "rule": rule,
        })
        prev = count
    return {"claim_funnel": rows}


def build_audit_coverage():
    """Per-month completeness of the records the funnel and realisation depend on.

    A month showing less than ~99% here is a recording gap, not a performance story.
    """
    from django.db.models.functions import TruncMonth
    totals, subs, posts, remits, allocs = {}, {}, {}, {}, {}
    for label, target, qs in (
        ("t", totals, Claim.objects.filter(submitted_at__isnull=False)),
        ("s", subs, ClaimStatusEvent.objects.filter(status_code="submitted")),
        ("p", posts, ClaimStatusEvent.objects.filter(status_code="payment_posted")),
        ("r", remits, RemittanceAllocation.objects.all()),
        ("a", allocs, PaymentAllocation.objects.all()),
    ):
        field = "submitted_at" if label == "t" else "claim__submitted_at"
        counter = "id" if label == "t" else "claim_id"
        for row in (qs.annotate(m=TruncMonth(field)).values("m")
                    .annotate(n=Count(counter, distinct=True)).order_by("-m")):
            if row["m"]:
                target[str(row["m"])[:7]] = row["n"]
    rows = []
    for month in sorted(totals, reverse=True):
        total = totals[month]
        rows.append({
            "claim_month": month, "claims": total,
            "with_submitted_event": subs.get(month, 0),
            "submitted_event_coverage_pct": pct(subs.get(month, 0), total),
            "with_payment_posted_event": posts.get(month, 0),
            "with_payment_allocation": allocs.get(month, 0),
            "with_remittance_allocation": remits.get(month, 0),
            "remittance_coverage_pct": pct(remits.get(month, 0), total),
        })
    return {"claim_audit_trail_coverage": rows}


# ---------------------------------------------------------------------------- reconciliation
def build_checks(opd, credit):
    checks = []

    def check(name, parent, children, tol=0.01):
        delta = round(children - parent, 2)
        checks.append({
            "check": name, "parent_value": round(parent, 2), "sum_of_children": round(children, 2),
            "delta": delta, "result": "PASS" if abs(delta) <= tol else "FAIL",
        })

    ent = opd["opd_enterprise"][0]
    for field in ("published_slots", "booked_slots", "no_show_slots", "opd_consultations_total",
                  "appointment_consultations", "walk_in_consultations",
                  "opd_charge_lines", "opd_gross_revenue", "opd_net_revenue",
                  "opd_patient_responsibility", "opd_payer_responsibility"):
        check(f"OPD {field}: enterprise vs sum(specialty)", ent[field],
              sum(r[field] for r in opd["opd_by_specialty"]))
        check(f"OPD {field}: enterprise vs sum(doctor)", ent[field],
              sum(r[field] for r in opd["opd_by_doctor"]))
    check("OPD attended + walk-in = total consultations",
          ent["opd_consultations_total"], ent["appointment_consultations"] + ent["walk_in_consultations"])
    check("OPD booked + open = published slots", ent["published_slots"], ent["booked_slots"] + ent["open_slots"])
    check("OPD attended + no-show = booked slots", ent["booked_slots"], ent["attended_slots"] + ent["no_show_slots"])
    check("OPD gross - discount = net revenue", ent["opd_net_revenue"],
          ent["opd_gross_revenue"] - ent["opd_discount"], tol=1.0)
    check("OPD patient + payer responsibility = net revenue", ent["opd_net_revenue"],
          ent["opd_patient_responsibility"] + ent["opd_payer_responsibility"], tol=1.0)

    # Claim amount identities. These are the rules encounter_factory.claim_lifecycle constructs to,
    # asserted here against what actually landed in the database.
    adjudicated = CLAIMS.exclude(status__in=[Claim.Status.PREPARED, Claim.Status.SUBMITTED,
                                             Claim.Status.ACKNOWLEDGED, Claim.Status.QUERIED])
    a = {k: money(v) for k, v in adjudicated.aggregate(
        sub=Sum("submitted_amount"), app=Sum("approved_amount"), dis=Sum("disallowed_amount"),
        den=Sum("denied_amount"), paid=Sum("paid_amount"), short=Sum("short_paid_amount"),
        out=Sum("outstanding_amount")).items()}
    check("Claim identity: submitted = approved + disallowed + denied (adjudicated)",
          a["sub"], a["app"] + a["dis"] + a["den"], tol=1.0)
    # Only claims that have actually been PAID against. A claim in `approved` has the payer's
    # acceptance but no cash yet, so approved > 0 with paid and short_paid both 0 is correct for it --
    # including that state made this identity fail by the whole approved-but-unpaid balance.
    settled = adjudicated.filter(status__in=[Claim.Status.PAID, Claim.Status.PARTIALLY_PAID])
    s = {k: money(v) for k, v in settled.aggregate(
        app=Sum("approved_amount"), paid=Sum("paid_amount"), short=Sum("short_paid_amount")).items()}
    check("Claim identity: approved = paid + short-paid (settled claims)",
          s["app"], s["paid"] + s["short"], tol=1.0)
    approved_unpaid = adjudicated.filter(status=Claim.Status.APPROVED).aggregate(
        app=Sum("approved_amount"), out=Sum("outstanding_amount"))
    check("Approved-but-unpaid: outstanding = approved (no cash yet)",
          money(approved_unpaid["app"]), money(approved_unpaid["out"]), tol=1.0)
    # Disallowance must NOT sit in AR -- it is a permanent write-off, not a receivable. Carrying it
    # there is what grew open AR by ~Rs 2.1 Cr a month to Rs 52.7 Cr with 86% of it over 90 days.
    written_off = adjudicated.filter(outstanding_amount=0)
    live = adjudicated.exclude(outstanding_amount=0)
    l = {k: money(v) for k, v in live.aggregate(
        sub=Sum("submitted_amount"), dis=Sum("disallowed_amount"), paid=Sum("paid_amount"),
        out=Sum("outstanding_amount")).items()}
    check("AR identity: outstanding = submitted - disallowed - paid (claims still open)",
          l["out"], l["sub"] - l["dis"] - l["paid"], tol=1.0)
    checks.append({
        "check": "As-of discipline: claims submitted after as-of", "parent_value": 0,
        "sum_of_children": Claim.objects.filter(submitted_at__date__gt=ASOF).count(),
        "delta": Claim.objects.filter(submitted_at__date__gt=ASOF).count(),
        "result": "PASS" if not Claim.objects.filter(submitted_at__date__gt=ASOF).exists() else "FAIL",
    })
    late_cash = RemittanceAllocation.objects.filter(allocated_at__date__gt=ASOF).count()
    checks.append({
        "check": "As-of discipline: remittance allocated after as-of", "parent_value": 0,
        "sum_of_children": late_cash, "delta": late_cash,
        "result": "PASS" if late_cash == 0 else "FAIL",
    })

    cent = credit["credit_enterprise"][0]
    for field in ("claims", "submitted_amount", "denied_amount", "short_paid_amount",
                  "remittance_allocated_amount", "open_ar_all_time"):
        # Self-pay files no claim, so it is excluded from the payor-type sum for claim-based fields.
        children = sum(r[field] for r in credit["credit_by_payor_type"] if r["scope"] != "self_pay")
        check(f"Credit {field}: enterprise vs sum(payor type)", cent[field], children)
        check(f"Credit {field}: enterprise vs sum(payer)", cent[field],
              sum(r[field] for r in credit["credit_by_payer"]))
    check("AR ageing: enterprise open AR vs sum(payer x bucket)", cent["open_ar_all_time"],
          sum(r["total_open_ar"] for r in credit["credit_ageing_by_payer"]))
    return checks


def build_funnel_checks(funnel, credit):
    """The funnel must be monotonic and must start from the enterprise claim count."""
    rows = funnel["claim_funnel"]
    checks = [{
        "check": "Funnel stage 1 equals enterprise claim count",
        "parent_value": credit["credit_enterprise"][0]["claims"],
        "sum_of_children": rows[0]["claims"],
        "delta": rows[0]["claims"] - credit["credit_enterprise"][0]["claims"],
        "result": "PASS" if rows[0]["claims"] == credit["credit_enterprise"][0]["claims"] else "FAIL",
    }]
    for previous, current in zip(rows, rows[1:]):
        ok = current["claims"] <= previous["claims"]
        checks.append({
            "check": f"Funnel monotonic: {current['name']} <= {previous['name']}",
            "parent_value": previous["claims"], "sum_of_children": current["claims"],
            "delta": current["claims"] - previous["claims"],
            "result": "PASS" if ok else "FAIL",
        })
    return checks


README = """EDNS 360 -- validation dataset
=================================
Run     : {run}
Period  : {ps} to {pe}   (as-of {asof})

Every figure here is an aggregate of raw canonical rows. Nothing reads the API or a cached
projection, so this bundle is an independent check on what the UI reports.

HOW TO RECONCILE
  Each *_by_* file totals to its parent. reconciliation_checks.csv already asserts this for you:
  parent value, sum of children, delta, PASS/FAIL. Any FAIL is a real inconsistency, not rounding.

SHEET LAYOUT
  opd_all.csv, credit_all.csv and claim_funnel_all.csv each hold every split for that subject as
  titled blocks separated by three blank rows, rather than one file per split. The per-split CSVs
  are still written alongside them for scripting and for the reconciliation checks.

PERIOD SCOPING -- the one rule that matters
  Flow metrics are period-scoped, and they stop at the AS-OF date, not the period end:
    slots, consultations, OPD revenue, submitted/approved/paid/denied/disallowed/short-paid
    amounts, realisation, leakage, collection efficiency, first-pass acceptance.
  Balance metrics are NOT period-scoped (a stock as of today, across all claims):
    open_ar_all_time, ar_above_90_all_time, the ageing buckets, DSO.
  Mixing the two is the single most common way these numbers get misread. A month of billing
  cannot be compared against an AR balance that accumulated over two years.

  Period queries used to run to the period END. With a period of 1-31 Jul and an as-of of 25 Jul
  that counted six days that had not happened: 781 claims submitted after the reporting date and
  cash allocated as far out as 17 September. Realisation read 83.3% on that basis and 23.5%
  honouring as-of. reconciliation_checks.csv now asserts zero claims and zero remittances dated
  after as-of.

REVENUE MODEL
  Rates and volumes come from edns_engine/tariffs.py: a 300-bed hospital at ~Rs 350 Cr a year,
  ~797 OPD encounters and ~49 admissions a day, 68.6% occupancy, ARPOB ~Rs 46,500 per occupied
  bed-day, ~70% of revenue inpatient. Tariffs are CONFIGURED price list, not measured data --
  the same provenance class as an SLA target. Volumes and every aggregate over them are measured.

OPD COLUMN DEFINITIONS
  published_slots            slots on the session grid ({slot_min}-minute slots, never crossing the
                             session's planned_end_at)
  booked_slots               booking_status in (booked, completed, no_show)
  open_slots                 published - booked
  attended_slots             consultations that reference a slot
  no_show_slots              booking_status = no_show (booked, patient never arrived)
  slot_utilisation_pct       booked / published
  no_show_rate_pct_of_booked no_show / booked
  appointment_consultations  consultations WITH a slot
  walk_in_consultations      consultations with NO slot -- the walk-in queue
  appointment/walk_in_share  each as a share of total OPD consultations (they sum to 100)

OPD REVENUE COLUMNS
  opd_charge_lines           BillingCharge rows for the consultations in this scope
  opd_gross_revenue          SUM(gross_amount) -- list tariff before discount
  opd_discount               SUM(discount_amount)
  opd_net_revenue            SUM(net_billable_amount) = gross - discount - package adjustment
  opd_patient_responsibility / opd_payer_responsibility   the split of net; they sum to net
  opd_net_revenue_per_consultation      net / consultations
  opd_net_revenue_per_published_slot    net / published slots -- yield on capacity offered
  Revenue is attributed through the CONSULTATION, not by re-filtering charges on doctor or
  department, so every split totals to the parent even though a charge is captured up to 90
  minutes later and can cross midnight. Inpatient and theatre revenue is excluded here by
  encounter_class and reported in the credit sheets.

CREDIT COLUMN DEFINITIONS
  submitted_amount              SUM(claim.submitted_amount) for claims submitted in the period
  remittance_allocated_amount   cash actually matched to those claims (RemittanceAllocation)
  credit_realisation_pct        allocated / submitted -- cash conversion, NOT claim.paid_amount
  disallowed_amount             contractual write-down on an ACCEPTED claim (tariff reduction,
                                non-payable item, package cap). Permanent. Not a receivable.
  denied_amount                 value the payer refused outright. Pursuable by appeal.
  short_paid_amount             approved but underpaid, and still unrecovered. Pursuable.
  leakage_pct                   (disallowed + denied + short_paid) / submitted -- every rupee of
                                submitted value that will not become cash. Reported alongside its
                                three components so the conversation is routed correctly:
                                disallowance is a tariff negotiation, denial is an appeal,
                                short-pay is a collections chase.
                                This used to exclude disallowance and read 5.94% against a true
                                16.70% -- and 16.70% is exactly 100 - credit_realisation_pct,
                                which is the arithmetic proof the numerator was incomplete.
  collected_in_period           all remittance allocated between period start and as-of
  fell_due_in_period            claim value whose due_date falls inside the period
  collected_on_fell_due_cohort  of THAT cohort, cash allocated inside the period
  collection_efficiency_pct     collected_on_fell_due_cohort / fell_due_in_period -- a COHORT
                                metric. It used to divide ALL cash in the window by the fell-due
                                value: two unrelated populations, reading 62.98% where the cohort
                                truth was 47.6%.
  first_pass_acceptance_pct     claims never queried and not denied, over ADJUDICATED claims.
                                "Never queried" is read off ClaimStatusEvent, not the status field:
                                a queried claim later approved no longer sits in `queried`, so
                                testing status alone always found zero and the metric silently
                                restated the denial rate.
  open_ar_all_time              SUM(outstanding_amount), ALL claims -- a balance.
                                outstanding = submitted - disallowed - paid, and 0 once written off
                                (210 days past due). Disallowance is deliberately NOT in here:
                                carrying that permanent write-off as a receivable is what grew AR
                                by ~Rs 2.1 Cr a month to Rs 52.7 Cr with 86% of it over 90 days
                                and not one rupee ever recovered past 90 days.
  ar_above_90_all_time          open AR more than 90 days past due
  trailing_90d_billed           claim value submitted in the 90 days to as-of
  dso_days                      open_ar / (trailing_90d_billed / 90) -- balance over rate

  self_pay in credit_by_payor_type files no claim at all (settled at the counter), so its claim
  columns are zero by definition and realisation is marked n/a rather than asserted as 100%.

CLAIM FUNNEL AND AUDIT TRAIL
  claim_funnel.csv carries each stage's rule in its own `rule` column, so a conversion drop can be
  read against the definition that produced it. Stages are strict subsets, asserted monotonic in
  reconciliation_checks.csv.

  claim_audit_trail_coverage.csv is the guard against misreading the funnel. Two stages depend on
  records that a generator can omit:
      stage 4 Submitted  <- Claim.submitted_at (authoritative) -- previously a ClaimStatusEvent
      stage 8 Reconciled <- RemittanceAllocation
  July 2026 once showed 2.6% at both, which looked like a submission backlog and a reconciliation
  failure. Both were missing audit rows: the claims were submitted and the cash had arrived. Any
  month below ~99% coverage in this file is a recording gap, not a performance story.

  credit_recovery_by_band is the OBSERVED recovery curve: cash recovered over value billed, per age
  band and denial state. It is measured, not modelled -- these are the rates the product uses for
  recovery probability.
"""


def write_csv(path, rows):
    if not rows:
        return
    columns, seen = [], set()
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                columns.append(key)
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({c: row.get(c, "") for c in columns})


SECTION_GAP = 3

# One sheet per subject area, not one per split. Slot/OPD material was spread over six sheets
# (enterprise, specialty, department, doctor, day, hour) that a reader had to tab between to compare
# a doctor against the enterprise; credit was spread over seven. Each subject is now a single sheet
# of titled blocks separated by blank rows, so the whole story scrolls in one place.
COMBINED_SHEETS = {
    "opd_all": [
        ("OPD AND SLOT UTILISATION -- ENTERPRISE", "opd_enterprise"),
        ("BY SPECIALTY", "opd_by_specialty"),
        ("BY DEPARTMENT", "opd_by_department"),
        ("BY DOCTOR", "opd_by_doctor"),
        ("BY DAY", "opd_by_day"),
        ("BY HOUR OF DAY", "opd_by_hour"),
    ],
    "credit_all": [
        ("CREDIT REALISATION AND AR -- ENTERPRISE", "credit_enterprise"),
        ("BY PAYOR TYPE", "credit_by_payor_type"),
        ("BY PAYER", "credit_by_payer"),
        ("BY DOCTOR", "credit_by_doctor"),
        ("BY FACILITY", "credit_by_facility"),
        ("AR AGEING -- BUCKET x PAYER", "credit_ageing_by_payer"),
        ("OBSERVED RECOVERY CURVE -- AGE BAND x DENIAL STATE", "credit_recovery_by_band"),
    ],
    "claim_funnel_all": [
        ("CLAIM FUNNEL", "claim_funnel"),
        ("AUDIT TRAIL COVERAGE", "claim_audit_trail_coverage"),
    ],
}


def write_sectioned_csv(path, sections):
    """Titled blocks in one file, separated by SECTION_GAP blank rows.

    Each block carries its own header row because the splits do not share a column set -- credit by
    payer has payer_code and payor_type, credit by doctor has doctor_code and specialty.
    """
    lines = []
    for title, rows in sections:
        if not rows:
            continue
        columns, seen = [], set()
        for row in rows:
            for key in row:
                if key not in seen:
                    seen.add(key)
                    columns.append(key)
        lines.append([title])
        lines.append(columns)
        for row in rows:
            lines.append([row.get(c, "") for c in columns])
        lines.extend([[] for _ in range(SECTION_GAP)])
    while lines and not lines[-1]:
        lines.pop()
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        csv.writer(fh).writerows(lines)
    return sum(1 for line in lines if line)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--outdir", default="/doctor-performance/verification_exports/validation_dataset")
    args = parser.parse_args()
    os.makedirs(args.outdir, exist_ok=True)

    opd = build_opd()
    credit = build_credit()
    funnel = build_funnel()
    coverage = build_audit_coverage()
    checks = build_checks(opd, credit)
    checks.extend(build_funnel_checks(funnel, credit))

    everything = {**opd, **credit, **funnel, **coverage}
    # The per-split CSVs stay on disk -- reconciliation and any downstream script reads them -- but
    # the workbook now shows the combined sheets instead of one tab per split.
    for name, rows in everything.items():
        write_csv(os.path.join(args.outdir, f"{name}.csv"), rows)
    write_csv(os.path.join(args.outdir, "reconciliation_checks.csv"), checks)

    for combined, plan in COMBINED_SHEETS.items():
        sections = [(title, everything.get(key, [])) for title, key in plan]
        written = write_sectioned_csv(os.path.join(args.outdir, f"{combined}.csv"), sections)
        blocks = [t for t, key in plan if everything.get(key)]
        print(f"  {combined}.csv  {len(blocks)} sections, {written} data rows: {', '.join(blocks)}")

    slot_min = SLOTS.values_list("duration_minutes", flat=True).first() or ""
    with open(os.path.join(args.outdir, "README.txt"), "w", encoding="utf-8") as fh:
        fh.write(README.format(run=RUN.run_id, ps=PSTART, pe=PEND, asof=ASOF, slot_min=slot_min))

    failed = [c for c in checks if c["result"] == "FAIL"]
    print(f"  reconciliation_checks.csv  {len(checks)} checks, {len(failed)} FAIL")
    for c in failed:
        print(f"     FAIL {c['check']}: parent={c['parent_value']} children={c['sum_of_children']} delta={c['delta']}")
    print(f"  outdir: {args.outdir}")


if __name__ == "__main__":
    main()
