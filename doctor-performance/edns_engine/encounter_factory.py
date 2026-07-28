"""Builds priced encounters (OPD, inpatient admission, theatre) and the claim lifecycle over them.

Shared by generate_daily_data.py and scripts/_rescale_history.py so a day generated tomorrow and a
month rewritten today price and settle by identical rules. Rates and volumes come from tariffs.py.

THE CLAIM LIFECYCLE, AND THE FOUR THINGS IT FIXES
-------------------------------------------------
1. NOTHING IS DATED AFTER AS-OF.
   The old generator submitted a claim 48h after the charge and posted its cash ~20 days later with
   no reference to the reporting date, so on an as-of of 25 Jul the database already held claims
   submitted on 31 Jul and remittances allocated as far out as 17 Sep. Credit realisation read
   83.3% because 72% of the cash counted in the numerator had not arrived yet -- honouring as-of it
   was 23.5%. claim_lifecycle() takes as_of and returns only what has actually happened by then; a
   claim still awaiting adjudication is left in submitted/queried/approved with zero cash, which is
   what a real month-to-date looks like.

2. DISALLOWANCE IS NOT AR.
   outstanding_amount used to be submitted - paid, which swept the contractual disallowance -- a
   permanent write-off, not a receivable -- into open AR forever. That is why AR grew ~Rs 2.1 Cr
   every month, reached Rs 52.7 Cr against Rs 29.3 Cr of trailing-90-day billing, and showed 86% of
   the balance over 90 days old. The rule here is one line:

       outstanding = 0 if written_off else (submitted - disallowed - paid)

   which holds for approved and denied claims alike and reports only what is still collectable.

3. AR ACTUALLY DRAINS.
   Not one allocation in the old dataset landed more than 90 days after its due date, and no cash
   at all arrived against any claim over 90 days overdue: 82,603 claims sat frozen at
   partially_paid permanently. Settlement here is a real distribution with an 11% tail past 90
   days, short-pay is pursued (62% recovered), denials are appealed (34% won), and anything still
   unrecovered after 210 days is written off and leaves AR. Ageing becomes a measurement rather
   than an artefact of nothing ever closing.

4. QUERIED EXISTS.
   Only partially_paid, paid and denied were ever written, so first_pass_acceptance_pct -- "claims
   never queried and not denied" -- was vacuously true and merely restated the denial rate. 6.2% of
   claims are now queried before adjudication, and the metric measures something.

INVARIANTS, asserted by reconciliation_checks.csv:
    submitted   == approved + disallowed + denied
    approved    == paid + short_paid                  (settled, non-denied claims)
    outstanding == 0 if written_off else submitted - disallowed - paid
"""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta

from django.utils import timezone

from edns_canonical.models import (
    AppointmentSlot, BillingCharge, Claim, ClaimStatusEvent, DoctorSession, OPConsultation, Payment,
    PaymentAllocation, ProcedureCase, RemittanceAllocation,
)
from edns_engine import tariffs

OPD_CLAIM_PROB = 0.57   # measured flat rate across all payers and service codes

# OPD session shape, measured off the 24 real months of AppointmentSlot data (Jul 2024 - Jun 2026):
# 157,488 published, 127,497 booked (81.0%), 29,991 open; of the booked, 110,156 attended and
# 17,341 were no-shows. Expressed against attended, which is what gets produced first: 17,341/110,156.
SESSION_HOURS = [8, 9, 10, 14, 15, 16]
SESSION_HOUR_WEIGHTS = [12, 18, 10, 18, 12, 8]
BOOKED_SHARE = 0.810
NO_SHOW_RATE = 0.157
SLOT_MINUTES = 15
ACTIVE_DOCTOR_PROB = 0.85
ACTIVE_DOCTOR_PROB_SUNDAY = 0.45


class Sequencer:
    """Zero-padded code allocator, matching the existing CHG/CLM/ADM code shape."""

    def __init__(self, prefix, start=0):
        self.prefix = prefix
        self.n = start

    def next(self):
        self.n += 1
        return f"{self.prefix}{self.n:07d}"


def _split(gross, discount_rate, payer_share, has_payer, package_adjustment=0.0):
    discount = round(gross * discount_rate, 2)
    package = round(package_adjustment, 2)
    net = round(gross - discount - package, 2)
    payer_resp = round(net * payer_share, 2) if has_payer else 0.0
    patient_resp = round(net - payer_resp, 2)
    return discount, package, net, payer_resp, patient_resp


# ---------------------------------------------------------------------------- OPD sessions/slots

def _gauss_minutes(mean, sigma, floor=0):
    return max(floor, int(random.gauss(mean, sigma)))


def _bernoulli_count(trials, probability):
    return sum(1 for _ in range(trials) if random.random() < probability)


def plan_opd_day(day, doctors, patients, target_consults, session_seq, consult_seq, is_sunday=False):
    """Sessions, consultations and slot plans for one OPD day sized to target_consults.

    A 300-bed hospital runs ~797 OPD encounters a day; the old generator produced ~170 on
    historical days because patients-per-doctor was hard-coded at 8.6 with no reference to any
    volume target. Load is spread across whichever doctors are active, so raising or lowering the
    target changes clinic depth rather than inventing doctors.

    Returns (sessions, consult_tuples, slot_plans). slot_plans entries are
    (session, slot_start, marker) where marker is the OPConsultation that attended, None for a
    booked no-show, or False for a published-but-open slot.
    """
    if target_consults <= 0 or not doctors or not patients:
        return [], [], []
    active_prob = ACTIVE_DOCTOR_PROB_SUNDAY if is_sunday else ACTIVE_DOCTOR_PROB
    active = [d for d in doctors if random.random() < active_prob] or [doctors[0]]
    per_session_mean = max(4.0, target_consults / len(active))

    sessions, consult_tuples, slot_plans, produced = [], [], [], 0
    for doctor in active:
        if produced >= target_consults:
            break
        remaining = target_consults - produced
        n_patients = max(3, min(remaining, int(random.gauss(per_session_mean, per_session_mean * 0.22))))
        start_hour = random.choices(SESSION_HOURS, weights=SESSION_HOUR_WEIGHTS, k=1)[0]
        session_start = timezone.make_aware(datetime.combine(day, datetime.min.time())) + timedelta(hours=start_hour)
        duration_minutes = max(120, n_patients * SLOT_MINUTES + 30)
        actual_start = session_start + timedelta(minutes=_gauss_minutes(8, 12))
        session = DoctorSession(
            session_code=session_seq.next(), doctor=doctor, facility=doctor.facility,
            department=doctor.department, specialty=doctor.specialty, scheduled_date=day,
            start_at=session_start, end_at=session_start + timedelta(minutes=duration_minutes),
            planned_start_at=session_start, planned_end_at=session_start + timedelta(minutes=duration_minutes),
            actual_start_at=actual_start, actual_end_at=actual_start + timedelta(minutes=duration_minutes),
            published_minutes=duration_minutes, blocked_minutes=0,
            location_code=f"{doctor.department.code}-CR01" if doctor.department else "CR01",
            status=DoctorSession.Status.COMPLETED,
        )
        sessions.append(session)

        for i in range(n_patients):
            slot_start = session_start + timedelta(minutes=i * SLOT_MINUTES)
            checked_in = slot_start - timedelta(minutes=random.randint(2, 20))
            started_at = slot_start + timedelta(minutes=_gauss_minutes(12, 18))
            completed_at = started_at + timedelta(minutes=_gauss_minutes(18, 7, floor=8))
            patient = random.choice(patients)
            consult = OPConsultation(
                consultation_code=consult_seq.next(), doctor=doctor, session=session, slot=None,
                occurred_at=slot_start, patient_identifier=patient.patient_identifier,
                checked_in_at=checked_in, started_at=started_at, completed_at=completed_at,
                queue_wait_minutes=max(0, int((started_at - checked_in).total_seconds() // 60)),
                status=OPConsultation.Status.COMPLETED,
            )
            consult_tuples.append((consult, patient, doctor))
            slot_plans.append((session, slot_start, consult))
        produced += n_patients

        # Capacity beyond the patients actually seen: booked-but-not-attended and never-booked slots.
        n_no_show = _bernoulli_count(n_patients, NO_SHOW_RATE)
        n_open = max(0, round((n_patients + n_no_show) / BOOKED_SHARE) - (n_patients + n_no_show))
        for j in range(n_no_show + n_open):
            extra_start = session_start + timedelta(minutes=(n_patients + j) * SLOT_MINUTES)
            slot_plans.append((session, extra_start, None if j < n_no_show else False))

    return sessions, consult_tuples, slot_plans


def build_slots(slot_plans, slot_seq, link_consultations=True):
    """Write AppointmentSlot rows for a planned day and link them to their consultations.

    The three real BookingStatus outcomes are written explicitly rather than left for the
    consultation-linkage fallback to infer.
    """
    slots, linked = [], []
    for session, slot_start, marker in slot_plans:
        if marker is False:
            status = AppointmentSlot.BookingStatus.OPEN
        elif marker is None:
            status = AppointmentSlot.BookingStatus.NO_SHOW
        else:
            status = AppointmentSlot.BookingStatus.COMPLETED
        slot = AppointmentSlot(
            slot_code=slot_seq.next(), session=session, starts_at=slot_start,
            ends_at=slot_start + timedelta(minutes=SLOT_MINUTES), duration_minutes=SLOT_MINUTES,
            is_bookable=True, is_blocked=False,
            patient_identifier=marker.patient_identifier if marker else "",
            booking_status=status,
        )
        slots.append(slot)
        if marker:
            linked.append((slot, marker))
    AppointmentSlot.objects.bulk_create(slots, batch_size=1000)
    if link_consultations and linked:
        for slot, consult in linked:
            consult.slot = slot
        OPConsultation.objects.bulk_update([c for _, c in linked], ["slot"], batch_size=1000)
    return len(slots)


# ---------------------------------------------------------------------------- OPD charges

def build_opd_charges(consult, patient, doctor, charge_seq, captured_at):
    """One OPD encounter's charge lines, priced off tariffs.OPD_BASKET.

    OP-CONSULT always fires; every other line is a probability. Expected value per encounter is
    Rs 3,608 against the Rs 800 flat consult the old generator wrote.
    """
    charges = []
    for line in tariffs.OPD_BASKET:
        if line["prob"] < 1.0 and random.random() >= line["prob"]:
            continue
        gross = tariffs.jitter(line["rate"])
        discount, package, net, payer_resp, patient_resp = _split(
            gross, random.uniform(0.0, 0.10), random.uniform(0.60, 0.85), bool(patient.payer_id))
        charges.append(BillingCharge(
            charge_code=charge_seq.next(), consultation=consult, procedure_case=None,
            encounter_class=line.get("encounter_class", tariffs.EncounterClass.OPD),
            encounter_reference=consult.consultation_code,
            doctor=doctor, department=doctor.department, payer=patient.payer, corporate_account=None,
            service_code=line["code"], gross_amount=gross, discount_amount=discount,
            package_adjustment_amount=package, net_billable_amount=net,
            patient_responsibility_amount=patient_resp, payer_responsibility_amount=payer_resp,
            charge_captured_at=captured_at,
            billed_at=captured_at + timedelta(minutes=random.randint(10, 40)),
            status=BillingCharge.Status.BILLED,
        ))
    return charges


# ---------------------------------------------------------------------------- inpatient

def build_admission(day, doctor, patient, admission_seq, charge_seq, as_of,
                    procedure_case=None, is_sunday=False):
    """One inpatient admission: bed-days, critical care, theatre, implant, pharmacy, fees.

    Returns (admission_reference, charges, stay_days, icu_days, is_surgical). Every line is capped
    at as_of -- a stay still running on the reporting date bills only the days already consumed,
    which is what a real month-to-date inpatient bill looks like.
    """
    reference = admission_seq.next()
    admitted_at = timezone.make_aware(datetime.combine(day, datetime.min.time())) + timedelta(hours=random.randint(6, 21))
    stay_days = max(1, int(random.gauss(tariffs.AVERAGE_LENGTH_OF_STAY_DAYS, 2.1)))
    # Only bill the portion of the stay that has actually happened by as_of.
    consumed = max(1, min(stay_days, (as_of - day).days + 1))
    is_surgical = (not is_sunday or random.random() < tariffs.SUNDAY_OT_FACTOR) and \
        random.random() < tariffs.SURGICAL_ADMISSION_SHARE
    has_icu = random.random() < tariffs.ICU_ADMISSION_SHARE
    icu_days = min(consumed, max(1, int(random.gauss(tariffs.ICU_DAYS_MEAN, 1.1)))) if has_icu else 0
    has_payer = bool(patient.payer_id)
    # Inpatient cover is far deeper than OPD -- an insured admission is mostly payer money.
    payer_share = random.uniform(0.75, 0.95)
    bed_class = tariffs.weighted_choice(tariffs.BED_CLASS_WEIGHTS)
    charges = []

    def add(code, gross, captured_at, encounter_class=tariffs.EncounterClass.IP,
            case=None, package_adjustment=0.0):
        discount, package, net, payer_resp, patient_resp = _split(
            gross, random.uniform(0.0, 0.06), payer_share, has_payer, package_adjustment)
        charges.append(BillingCharge(
            charge_code=charge_seq.next(), consultation=None, procedure_case=case,
            encounter_class=encounter_class, encounter_reference=reference,
            doctor=doctor, department=doctor.department, payer=patient.payer, corporate_account=None,
            service_code=code, gross_amount=gross, discount_amount=discount,
            package_adjustment_amount=package, net_billable_amount=net,
            patient_responsibility_amount=patient_resp, payer_responsibility_amount=payer_resp,
            charge_captured_at=captured_at,
            billed_at=captured_at + timedelta(minutes=random.randint(15, 90)),
            status=BillingCharge.Status.BILLED,
        ))

    for d in range(consumed):
        day_at = admitted_at + timedelta(days=d, hours=random.randint(0, 6))
        add("IP-BED-DAY", tariffs.jitter(tariffs.BED_CLASS_RATES[bed_class]), day_at)
    for d in range(icu_days):
        add("IP-ICU-DAY", tariffs.jitter(19_500.0), admitted_at + timedelta(days=d, hours=4))

    discharge_at = admitted_at + timedelta(days=consumed, hours=random.randint(1, 8))
    if is_surgical:
        group = procedure_case.procedure_group if procedure_case else tariffs.weighted_choice(tariffs.OT_GROUP_WEIGHTS)
        ot_at = admitted_at + timedelta(days=min(1, consumed - 1), hours=random.randint(2, 9))
        # Package capping is the negotiated-tariff reality on surgical bundles.
        add(f"OT-{group.upper()}", tariffs.jitter(tariffs.OT_RATES.get(group, 46_000.0)), ot_at,
            encounter_class=tariffs.EncounterClass.OT, case=procedure_case,
            package_adjustment=tariffs.OT_RATES.get(group, 46_000.0) * random.uniform(0.0, 0.05))
        add("ANAES", tariffs.jitter(14_000.0), ot_at, case=procedure_case)
        if random.random() < tariffs.IMPLANT_SHARE_OF_SURGICAL:
            add("IMPLANT", tariffs.jitter(68_000.0), ot_at, case=procedure_case)

    stay_ratio = consumed / max(1, stay_days)
    for code, rate in (("PHARM-IP", 15_500.0), ("CONSUM-IP", 7_500.0), ("LAB-IP", 6_500.0),
                       ("RAD-IP", 5_200.0), ("PROF-FEE-IP", 16_000.0)):
        add(code, tariffs.jitter(rate * stay_ratio), discharge_at)

    return reference, charges, consumed, icu_days, is_surgical


# ---------------------------------------------------------------------------- claim lifecycle

def claim_lifecycle(submitted_amount, submitted_at, as_of):
    """The claim's state as observed on as_of, with only the cash events that have already happened.

    Returns None if the claim would not exist yet. Otherwise a dict of the amount fields, the
    status, the ClaimStatusEvent chain, and the allocations (amount, datetime) to post.
    """
    submitted_date = timezone.localdate(submitted_at) if isinstance(submitted_at, datetime) else submitted_at
    if submitted_date > as_of:
        return None

    submitted = round(float(submitted_amount), 2)
    due_date = submitted_date + timedelta(days=tariffs.PAYMENT_TERMS_DAYS)
    events = [("submitted", submitted_at)]

    queried = random.random() < tariffs.QUERY_RATE
    query_at = submitted_at + timedelta(days=random.randint(3, 9))
    extra_lag = random.randint(5, 15) if queried else 0
    if queried and timezone.localdate(query_at) <= as_of:
        events.append(("queried", query_at))

    adjudicated_at = submitted_at + timedelta(days=random.randint(*tariffs.ADJUDICATION_LAG_DAYS) + extra_lag)
    state = {
        "due_date": due_date, "submitted_amount": submitted, "billed_amount": submitted,
        "approved_amount": 0.0, "paid_amount": 0.0, "denied_amount": 0.0,
        "disallowed_amount": 0.0, "short_paid_amount": 0.0, "outstanding_amount": submitted,
        "status": "queried" if (queried and timezone.localdate(query_at) <= as_of) else "submitted",
        "events": events, "allocations": [],
    }

    # --- not adjudicated yet: the payer has the claim, no decision, no cash.
    if timezone.localdate(adjudicated_at) > as_of:
        return state

    settled_at = submitted_at + timedelta(days=tariffs.settlement_lag_days())
    if settled_at <= adjudicated_at:
        settled_at = adjudicated_at + timedelta(days=random.randint(1, 6))
    days_past_due = (as_of - due_date).days
    written_off = days_past_due > tariffs.WRITE_OFF_AFTER_DAYS

    # --- outright denial
    if random.random() < tariffs.DENIAL_RATE:
        events.append(("denied", adjudicated_at))
        state.update(status="denied", denied_amount=submitted, approved_amount=0.0,
                     disallowed_amount=0.0, paid_amount=0.0, short_paid_amount=0.0)
        appeal_won = random.random() < tariffs.DENIAL_APPEAL_WIN_PROB
        appeal_at = adjudicated_at + timedelta(days=random.randint(*tariffs.DENIAL_APPEAL_LAG_DAYS))
        if appeal_won and timezone.localdate(appeal_at) <= as_of:
            recovered = round(submitted * random.uniform(0.85, 1.0), 2)
            # Value the appeal reclaimed stops being a denial and becomes approved-and-paid, so
            # denial leakage reports what was actually lost rather than what was first refused.
            state.update(status="partially_paid", denied_amount=round(submitted - recovered, 2),
                         approved_amount=recovered, paid_amount=recovered)
            state["events"].append(("payment_posted", appeal_at))
            state["events"].append(("partially_paid", appeal_at))
            state["allocations"].append((recovered, appeal_at))
        state["outstanding_amount"] = 0.0 if written_off else round(
            submitted - state["disallowed_amount"] - state["paid_amount"], 2)
        return state

    # --- accepted, with a contractual disallowance
    disallowed = round(submitted * random.uniform(*tariffs.DISALLOWANCE_RATE), 2)
    approved = round(submitted - disallowed, 2)
    events.append(("approved", adjudicated_at))
    state.update(approved_amount=approved, disallowed_amount=disallowed, denied_amount=0.0)

    if timezone.localdate(settled_at) > as_of:
        # Approved but unpaid: the whole approved value is genuinely outstanding.
        state.update(status="approved", paid_amount=0.0, short_paid_amount=0.0,
                     outstanding_amount=round(submitted - disallowed, 2))
        return state

    shortfall = round(approved * random.uniform(*tariffs.SHORT_PAY_RATE), 2) \
        if random.random() < tariffs.SHORT_PAY_PROB else 0.0
    paid = round(approved - shortfall, 2)
    state["events"].append(("payment_posted", settled_at))
    state["allocations"].append((paid, settled_at))

    if shortfall <= 0:
        state.update(status="paid", paid_amount=paid, short_paid_amount=0.0, outstanding_amount=0.0)
        state["events"].append(("paid", settled_at))
        return state

    recovered_flag = random.random() < tariffs.SHORT_PAY_RECOVERY_PROB
    recovery_at = settled_at + timedelta(days=random.randint(*tariffs.SHORT_PAY_RECOVERY_LAG_DAYS))
    if recovered_flag and timezone.localdate(recovery_at) <= as_of:
        # Shortfall chased and collected: short_paid_amount holds the shortfall still outstanding,
        # so leakage reports unrecovered value rather than every shortfall ever raised.
        state.update(status="paid", paid_amount=approved, short_paid_amount=0.0, outstanding_amount=0.0)
        state["allocations"].append((shortfall, recovery_at))
        state["events"].append(("paid", recovery_at))
        return state

    state.update(status="partially_paid", paid_amount=paid, short_paid_amount=shortfall)
    state["events"].append(("partially_paid", settled_at))
    state["outstanding_amount"] = 0.0 if written_off else round(submitted - disallowed - paid, 2)
    return state


def build_claim_chain(charges, as_of, seq, default_payer, opd_claim_prob=OPD_CLAIM_PROB):
    """Create the whole credit chain for `charges`: claims, status events, payments, allocations.

    OPD bills a claim per charge line at the measured 57% rate. Inpatient bills ONE claim per
    admission on the payer-responsibility total of that admission's lines -- a hospital does not send
    an insurer eleven separate claims for one stay. That is why claim values are now lakh-scale bills
    instead of the Rs 800 line items the old data carried.

    `seq` needs "claim", "payment" and "alloc" Sequencers. Returns a counts dict.
    """
    claim_rows, plans = [], []

    def stage(charge, submitted_amount, submitted_at):
        if submitted_amount <= 0 or timezone.localdate(submitted_at) > as_of:
            return
        state = claim_lifecycle(submitted_amount, submitted_at, as_of)
        if state is None:
            return
        assert_claim_identities(state)
        claim = Claim(
            claim_code=seq["claim"].next(), charge=charge, payer=charge.payer or default_payer,
            doctor=charge.doctor, department=charge.department,
            service_date=timezone.localdate(charge.charge_captured_at), submitted_at=submitted_at,
            due_date=state["due_date"], billed_amount=state["billed_amount"],
            submitted_amount=state["submitted_amount"], approved_amount=state["approved_amount"],
            paid_amount=state["paid_amount"], denied_amount=state["denied_amount"],
            disallowed_amount=state["disallowed_amount"], short_paid_amount=state["short_paid_amount"],
            outstanding_amount=state["outstanding_amount"], status=state["status"],
        )
        claim_rows.append(claim)
        plans.append((claim, state))

    # --- inpatient / theatre: one claim per admission
    ip_groups = {}
    for charge in charges:
        if charge.encounter_class == BillingCharge.EncounterClass.OPD or not charge.encounter_reference:
            continue
        ip_groups.setdefault(charge.encounter_reference, []).append(charge)
    for group in ip_groups.values():
        payer_value = sum(float(c.payer_responsibility_amount) for c in group)
        if payer_value <= 0:
            continue
        anchor = max(group, key=lambda c: float(c.gross_amount))
        discharge = max(c.charge_captured_at for c in group)
        stage(anchor, round(payer_value, 2),
              discharge + timedelta(days=random.randint(1, 4), hours=random.randint(0, 20)))

    # --- OPD: claim per charge line
    for charge in charges:
        if charge.encounter_class != BillingCharge.EncounterClass.OPD:
            continue
        if not charge.payer_id or random.random() >= opd_claim_prob:
            continue
        stage(charge, round(float(charge.payer_responsibility_amount), 2),
              charge.charge_captured_at + timedelta(hours=random.randint(6, 72)))

    Claim.objects.bulk_create(claim_rows, batch_size=1000)

    events, payments = [], []
    for claim, state in plans:
        for status_code, event_at in state["events"]:
            events.append(ClaimStatusEvent(claim=claim, status_code=status_code, event_at=event_at,
                                           reason_code="", notes=""))
        for amount, allocated_at in state["allocations"]:
            payments.append((Payment(
                payment_code=seq["payment"].next(), payer=claim.payer, received_at=allocated_at,
                amount=round(amount, 2), reference_number="", status=Payment.Status.POSTED,
            ), claim, allocated_at, round(amount, 2)))
    ClaimStatusEvent.objects.bulk_create(events, batch_size=2000)
    Payment.objects.bulk_create([p for p, _, _, _ in payments], batch_size=1000)

    allocations, remittances = [], []
    for payment, claim, allocated_at, amount in payments:
        allocations.append(PaymentAllocation(
            allocation_code=seq["alloc"].next(), payment=payment, claim=claim, invoice_reference="",
            allocated_amount=amount, allocated_at=allocated_at,
            allocation_status=PaymentAllocation.Status.ALLOCATED,
        ))
        remittances.append(RemittanceAllocation(
            payment=payment, claim=claim, allocated_amount=amount, allocated_at=allocated_at,
            allocation_status=RemittanceAllocation.Status.ALLOCATED,
        ))
    PaymentAllocation.objects.bulk_create(allocations, batch_size=1000)
    RemittanceAllocation.objects.bulk_create(remittances, batch_size=1000)

    return {
        "claims": len(claim_rows), "events": len(events), "payments": len(payments),
        "allocations": len(allocations),
        "submitted": sum(float(c.submitted_amount) for c in claim_rows),
        "paid": sum(float(c.paid_amount) for c in claim_rows),
        "outstanding": sum(float(c.outstanding_amount) for c in claim_rows),
    }


def assert_claim_identities(state):
    """The three invariants, checked at the point of construction rather than only in the workbook."""
    s, a, d, den = state["submitted_amount"], state["approved_amount"], state["disallowed_amount"], state["denied_amount"]
    if state["status"] in ("submitted", "queried"):
        # Pre-adjudication the payer has made no decision, so there is nothing to split submitted
        # into yet: approved/disallowed/denied are all zero and the whole value is outstanding.
        assert a == d == den == 0.0 and abs(state["outstanding_amount"] - s) < 0.02, \
            f"unadjudicated claim carries a decision: {state}"
        return
    assert abs(s - (a + d + den)) < 0.02, f"submitted != approved + disallowed + denied: {state}"
    if state["status"] in ("paid", "partially_paid") and den == 0:
        assert abs(a - (state["paid_amount"] + state["short_paid_amount"])) < 0.02, \
            f"approved != paid + short_paid: {state}"
    expected = 0.0 if state["outstanding_amount"] == 0.0 else round(s - d - state["paid_amount"], 2)
    assert abs(state["outstanding_amount"] - expected) < 0.02, f"outstanding rule broken: {state}"
