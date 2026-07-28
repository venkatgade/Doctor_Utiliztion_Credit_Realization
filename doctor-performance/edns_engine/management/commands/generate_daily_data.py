import random
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from edns_canonical.models import (
    AppointmentSlot,
    BillingCharge,
    Claim,
    ClaimStatusEvent,
    Department,
    Doctor,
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
from edns_engine import encounter_factory, tariffs
from edns_engine.generic_pipeline import GenericComputationEngine
from edns_engine.models import CalculationRun
from edns_engine.payouts import sync_doctor_payouts_for_as_of
from edns_ingestion.models import UploadBatch

# Rates, volumes and the claim lifecycle all live in edns_engine/tariffs.py and
# edns_engine/encounter_factory.py, shared with scripts/_rescale_history.py so a day generated here
# and a month rewritten there price and settle identically.
#
# This file used to carry its own price list: {"CONSULT": 800, "LAB-CHEM": 900, "RAD-XRAY": 750} and
# nothing else -- no bed-day, no ICU, no theatre charge, no pharmacy, no implant. Every rupee the
# hospital earned was an OPD ancillary, so a 300-bed hospital billed Rs 1.5 Cr a month and the
# average claim was Rs 887 against Rs 3,403 in the historical months this command was extending.
_OT_SPECIALTY_CODES = ["S004", "S005", "S006", "S007", "S008", "S009", "S010", "S011"]
_OT_ROOMS = [f"OT{i:02d}" for i in range(1, 9)]
_SLOT_MINUTES = encounter_factory.SLOT_MINUTES
_BOOKED_SHARE = encounter_factory.BOOKED_SHARE
_NO_SHOW_RATE = encounter_factory.NO_SHOW_RATE
_bernoulli_count = encounter_factory._bernoulli_count
_gauss_minutes = encounter_factory._gauss_minutes


def _max_seq(model, field, prefix):
    pattern = re.compile(rf"^{prefix}(\d+)$")
    best = 0
    for value in model.objects.filter(**{f"{field}__startswith": prefix}).values_list(field, flat=True):
        m = pattern.match(value)
        if m:
            best = max(best, int(m.group(1)))
    return best


class _Sequencer:
    def __init__(self, prefix, start):
        self.prefix = prefix
        self.n = start

    def next(self):
        self.n += 1
        return f"{self.prefix}{self.n:07d}"


class Command(BaseCommand):
    help = (
        "Generate one real calendar day of canonical hospital transactions (OPD consultations, "
        "OT procedure cases, billing charges, claims, payments) at realistic 300-bed-hospital "
        "volume, then recompute measures/KPIs/signals/situations so the new day is reflected "
        "live. Idempotent per day -- skips if that date already has OPConsultation rows."
    )

    def add_arguments(self, parser):
        parser.add_argument("--date", help="YYYY-MM-DD to generate. Defaults to the day after the latest existing OPConsultation.")
        parser.add_argument("--skip-compute", action="store_true", help="Only generate transactional rows, skip measure/KPI/signal/situation recompute.")
        parser.add_argument("--backfill-slots", action="store_true", help="Write AppointmentSlot rows for existing DoctorSessions that have none (days generated before the generator emitted slots), then recompute.")

    def handle(self, *args, **opts):
        target_date = self._resolve_target_date(opts.get("date"))
        if opts.get("backfill_slots"):
            started = timezone.now()
            with transaction.atomic():
                created, touched = self._backfill_slots()
            self.stdout.write(self.style.SUCCESS(
                f"backfill: wrote {created} AppointmentSlot rows across {touched} sessions "
                f"in {(timezone.now() - started).total_seconds():.1f}s"
            ))
        if OPConsultation.objects.filter(occurred_at__date=target_date).exists():
            self.stdout.write(self.style.WARNING(f"{target_date} already has OPConsultation rows -- skipping generation (idempotent), recompute still runs below."))
        else:
            started = timezone.now()
            with transaction.atomic():
                counts = self._generate_day(target_date)
            elapsed = (timezone.now() - started).total_seconds()
            self.stdout.write(self.style.SUCCESS(f"{target_date}: generated {counts} in {elapsed:.1f}s"))

        if not opts.get("skip_compute"):
            compute_started = timezone.now()
            run = self._recompute(target_date)
            compute_elapsed = (timezone.now() - compute_started).total_seconds()
            self.stdout.write(self.style.SUCCESS(
                f"{target_date}: recompute run {run.run_id} done in {compute_elapsed:.1f}s "
                f"({run.measures_computed} measures, {run.kpis_computed} kpis, "
                f"{run.signals_detected} signals, {run.situations_formed} situations)"
            ))

    def _resolve_target_date(self, date_str):
        if date_str:
            try:
                return datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError:
                raise CommandError("--date must be YYYY-MM-DD")
        latest = OPConsultation.objects.order_by("-occurred_at").values_list("occurred_at", flat=True).first()
        if not latest:
            raise CommandError("No existing OPConsultation rows -- cannot infer next date, pass --date explicitly.")
        return latest.date() + timedelta(days=1)

    # ------------------------------------------------------------------
    # Generation
    # ------------------------------------------------------------------

    def _generate_day(self, day):
        """One real calendar day: OPD clinics, inpatient admissions, theatre, billing and claims.

        Volumes and rates come from tariffs.py; the encounters, charge baskets and claim lifecycle
        come from encounter_factory, shared with the history rewrite. `day` is also the as-of date,
        so nothing dated beyond it is written: a claim submitted today has not been adjudicated yet
        and carries no cash, and an admission still in progress bills only the days consumed.
        """
        is_sunday = day.weekday() == 6
        doctors = [d for d in Doctor.objects.select_related("department", "specialty", "facility").all()
                   if d.department_id]
        patients = list(Patient.objects.select_related("payer").order_by("?")[:6000])
        if not doctors or not patients:
            raise CommandError("No Doctor or Patient rows exist -- cannot generate.")
        surgical = [d for d in doctors if d.specialty and d.specialty.code in _OT_SPECIALTY_CODES] or doctors
        specialties_by_code = {s.code: s for s in Specialty.objects.filter(code__in=_OT_SPECIALTY_CODES)}
        default_payer = Payer.objects.filter(code="PAY002").first() or Payer.objects.first()

        seq = {
            "session": encounter_factory.Sequencer("SES", _max_seq(DoctorSession, "session_code", "SES")),
            "consult": encounter_factory.Sequencer("ENC", _max_seq(OPConsultation, "consultation_code", "ENC")),
            "charge": encounter_factory.Sequencer("CHG", _max_seq(BillingCharge, "charge_code", "CHG")),
            "ot": encounter_factory.Sequencer("OTS", _max_seq(OTSession, "session_code", "OTS")),
            "case": encounter_factory.Sequencer("CAS", _max_seq(ProcedureCase, "case_code", "CAS")),
            "admission": encounter_factory.Sequencer("ADM", _max_seq(BillingCharge, "encounter_reference", "ADM")),
            "claim": encounter_factory.Sequencer("CLM", _max_seq(Claim, "claim_code", "CLM")),
            "payment": encounter_factory.Sequencer("PAYM", _max_seq(Payment, "payment_code", "PAYM")),
            "alloc": encounter_factory.Sequencer("ALC", _max_seq(PaymentAllocation, "allocation_code", "ALC")),
            "slot": encounter_factory.Sequencer("SLT", _max_seq(AppointmentSlot, "slot_code", "SLT")),
        }

        # --- OPD
        opd_target = int(round(tariffs.OPD_CONSULTS_PER_DAY * (tariffs.SUNDAY_OPD_FACTOR if is_sunday else 1.0)))
        sessions, consultations, slot_plans = encounter_factory.plan_opd_day(
            day, doctors, patients, opd_target, seq["session"], seq["consult"], is_sunday=is_sunday)
        DoctorSession.objects.bulk_create(sessions, batch_size=500)
        OPConsultation.objects.bulk_create([c for c, _, _ in consultations], batch_size=1000)
        slot_count = encounter_factory.build_slots(slot_plans, seq["slot"])

        charges = []
        for consult, patient, doctor in consultations:
            captured = consult.completed_at + timedelta(minutes=_gauss_minutes(35, 45))
            if timezone.localdate(captured) > day:
                captured = consult.completed_at
            charges.extend(encounter_factory.build_opd_charges(consult, patient, doctor, seq["charge"], captured))

        # --- theatre capacity for the day
        ot_sessions, procedure_cases, room_cursor = [], [], {}
        if not is_sunday or random.random() < tariffs.SUNDAY_OT_FACTOR:
            for room in _OT_ROOMS:
                staffed_start = timezone.make_aware(datetime.combine(day, datetime.min.time())) + timedelta(hours=8)
                ot_sessions.append(OTSession(
                    session_code=seq["ot"].next(), room_code=room,
                    specialty=specialties_by_code.get(random.choice(_OT_SPECIALTY_CODES)),
                    staffed_start_at=staffed_start, staffed_end_at=staffed_start + timedelta(hours=10),
                    staffed_minutes=600, status=OTSession.Status.COMPLETED,
                ))
                room_cursor[room] = staffed_start + timedelta(minutes=_gauss_minutes(25, 20))
        OTSession.objects.bulk_create(ot_sessions, batch_size=200)
        ot_by_room = {s.room_code: s for s in ot_sessions}

        # --- inpatient admissions
        ip_target = int(round(tariffs.IP_ADMISSIONS_PER_DAY * (tariffs.SUNDAY_IP_FACTOR if is_sunday else 1.0)))
        admissions, pending = [], []
        for _ in range(ip_target):
            pending.append((random.choice(surgical if random.random() < tariffs.SURGICAL_ADMISSION_SHARE else doctors),
                            random.choice(patients)))
        for doctor, patient in pending:
            case = None
            if ot_sessions and random.random() < tariffs.SURGICAL_ADMISSION_SHARE:
                room = random.choice(_OT_ROOMS)
                ot_session, cursor = ot_by_room.get(room), room_cursor.get(room)
                if ot_session and cursor and cursor < ot_session.staffed_end_at - timedelta(minutes=60):
                    group = tariffs.weighted_choice(tariffs.OT_GROUP_WEIGHTS)
                    duration = max(45, _gauss_minutes({"Major": 190, "Intermediate": 120, "Minor": 60}[group], 30))
                    actual_start = cursor + timedelta(minutes=_gauss_minutes(12, 18))
                    actual_end = actual_start + timedelta(minutes=duration)
                    case = ProcedureCase(
                        case_code=seq["case"].next(), ot_session=ot_session, room_code=room,
                        procedure_group=group, surgeon=doctor if doctor in surgical else random.choice(surgical),
                        planned_start_at=cursor, planned_end_at=cursor + timedelta(minutes=duration),
                        actual_start_at=actual_start, actual_end_at=actual_end, planned_minutes=duration,
                        actual_minutes=int((actual_end - actual_start).total_seconds() // 60),
                        status=ProcedureCase.Status.COMPLETED,
                    )
                    procedure_cases.append(case)
                    room_cursor[room] = actual_end + timedelta(minutes=_gauss_minutes(30, 12, floor=15))
            admissions.append((doctor, patient, case))
        ProcedureCase.objects.bulk_create(procedure_cases, batch_size=500)

        admission_count = 0
        for doctor, patient, case in admissions:
            _reference, ip_charges, _stay, _icu, _surgical = encounter_factory.build_admission(
                day, doctor, patient, seq["admission"], seq["charge"], day,
                procedure_case=case, is_sunday=is_sunday)
            ip_charges = [c for c in ip_charges if timezone.localdate(c.charge_captured_at) <= day]
            if ip_charges:
                charges.extend(ip_charges)
                admission_count += 1
        BillingCharge.objects.bulk_create(charges, batch_size=1000)

        # --- claims, payments, allocations
        credit = encounter_factory.build_claim_chain(charges, day, seq, default_payer)

        return {
            "sessions": len(sessions), "slots": slot_count, "consultations": len(consultations),
            "charges": len(charges), "gross_lakh": round(sum(float(c.gross_amount) for c in charges) / 1e5, 2),
            "ot_sessions": len(ot_sessions), "procedure_cases": len(procedure_cases),
            "admissions": admission_count, "claims": credit["claims"],
            "payments": credit["payments"], "allocations": credit["allocations"],
        }
    # ------------------------------------------------------------------
    # Recompute
    # ------------------------------------------------------------------

    def _build_slots(self, seq, slot_plans):
        """Write the AppointmentSlot rows for a generated day and link them to their consultations.

        The generator produced sessions, consultations, charges, claims and OT cases but never a
        single AppointmentSlot, so slot data ended at Jun 2026 while everything else ran on into
        Jul 2026. Every slot-denominated KPI (SLOT_UTIL_PCT, NO_SHOW_RATE_PCT, attended_slots) was
        therefore measuring a month that had no published, booked or attended slots at all.

        Each plan entry is (session, slot_start, marker) where marker is the OPConsultation that
        attended the slot, None for a booked no-show, or False for a published-but-open slot --
        the three real BookingStatus outcomes, written explicitly rather than left for the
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
                slot_code=seq["slot"].next(), session=session, starts_at=slot_start,
                ends_at=slot_start + timedelta(minutes=_SLOT_MINUTES), duration_minutes=_SLOT_MINUTES,
                is_bookable=True, is_blocked=False,
                patient_identifier=marker.patient_identifier if marker else "",
                booking_status=status,
            )
            slots.append(slot)
            if marker:
                linked.append((slot, marker))
        AppointmentSlot.objects.bulk_create(slots, batch_size=1000)
        for slot, consult in linked:
            consult.slot = slot
        if linked:
            OPConsultation.objects.bulk_update([c for _, c in linked], ["slot"], batch_size=1000)
        return len(slots)

    def _backfill_slots(self):
        """Give already-generated sessions the slot rows the generator never wrote.

        Jul 2026 has 1,488 DoctorSessions and 11,862 consultations but zero AppointmentSlots,
        because slot generation did not exist when those days were produced. Each consultation
        gets the slot it actually occupied (booking_status "completed", real patient identifier,
        real start time); the booked-no-show and open slots around them are added at the rates
        measured off the 24 real months. Only sessions with no slots at all are touched, so this
        is safe to re-run and never rewrites a real historical slot.
        """
        sessions_without_slots = list(
            DoctorSession.objects.filter(slots__isnull=True).prefetch_related("consultations").order_by("scheduled_date", "session_code")
        )
        if not sessions_without_slots:
            return 0, 0
        seq = {"slot": _Sequencer("SLT", _max_seq(AppointmentSlot, "slot_code", "SLT"))}
        plans = []
        for session in sessions_without_slots:
            consults = sorted(session.consultations.all(), key=lambda c: c.occurred_at)
            for consult in consults:
                plans.append((session, consult.occurred_at, consult))
            if not consults:
                continue
            last_start = consults[-1].occurred_at
            n_no_show = _bernoulli_count(len(consults), _NO_SHOW_RATE)
            n_open = max(0, round((len(consults) + n_no_show) / _BOOKED_SHARE) - (len(consults) + n_no_show))
            for j in range(n_no_show + n_open):
                plans.append((session, last_start + timedelta(minutes=(j + 1) * _SLOT_MINUTES), None if j < n_no_show else False))
        return self._build_slots(seq, plans), len(sessions_without_slots)

    def _recompute(self, day):
        sync_doctor_payouts_for_as_of(day)
        batch = UploadBatch.objects.filter(status=UploadBatch.Status.LOADED).order_by("-created_at").first()
        if not batch:
            raise CommandError("No LOADED UploadBatch exists to attach the recompute run to.")
        month_start = day.replace(day=1)
        next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
        month_end = next_month - timedelta(days=1)

        # Recompute is scoped to (a) the current month only -- not the full 2-year history --
        # and (b) every real scope key that exists, via scope_period_filter. A full unfiltered
        # recompute (engine.run()'s normal path) scans the entire multi-year canonical tables
        # per measure per scope type and took >5 minutes in testing; this restricts frame_for's
        # queryset to just this month's rows (see _apply_source_filters), which is what actually
        # changed. Historical months' KpiResult/MeasureResult rows are untouched.
        scope_period_filter = set()
        for scope_type, model in (("doctor", Doctor), ("specialty", Specialty), ("department", Department), ("payer", Payer), ("facility", Facility)):
            for code in model.objects.values_list("code", flat=True):
                scope_period_filter.add((scope_type, code, month_start))
        # Room is not a canonical entity table -- its keys are the distinct room_code values on
        # OTSession/ProcedureCase. Without them here, _compute_measures' scope_period_filter check
        # drops every room-scope group and ROOM_UTIL_PCT never gets a row on a daily run.
        for room_code in OTSession.objects.values_list("room_code", flat=True).distinct():
            if room_code:
                scope_period_filter.add(("room", room_code, month_start))

        engine = GenericComputationEngine(batch)
        with transaction.atomic():
            # engine.run() seeds the measure/KPI registry before computing; this scoped path did
            # not, so a changed KPI definition (formula, supported_dimensions) never reached the
            # daily runs that actually produce the live numbers.
            engine._seed_defaults()
            engine._seed_doctor_utilisation_defaults()
            run = CalculationRun.objects.create(
                run_id=f"run_daily_{day.isoformat()}_{timezone.now().strftime('%H%M%S')}", upload_batch=batch, status=CalculationRun.Status.RUNNING,
                modules=["daily_incremental"], period_start=month_start, period_end=month_end, as_of_date=day,
                started_at=timezone.now(),
            )
            measure_context = engine._compute_measures(run, scope_period_filter=scope_period_filter)
            engine._compute_kpis(run, measure_context)
            engine._compute_signals(run)
            engine._compute_situations(run)
            engine._compute_forecasts(run)
            engine._sync_learning_into_recommendations()
            engine._update_run(run)
        return run
