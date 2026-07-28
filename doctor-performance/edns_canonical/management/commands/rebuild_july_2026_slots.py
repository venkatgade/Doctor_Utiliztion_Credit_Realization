"""Rebuild July 2026 appointment slots so OPD activity reflects hospital ground reality.

Two problems this fixes.

(A) 18 impossible encounters. The same patient has two consultations at the SAME instant with two
    DIFFERENT doctors. Each carries its own charges and claim, so neither can simply be deleted --
    the later one is shifted forward inside its own doctor's session, and its charge timestamps move
    by the identical delta so the charge-capture lag (and therefore the revenue-leakage metric) is
    unchanged.

(B) Slot structure that does not describe a real OPD.

      before                          problem
      15-minute slots                 every other month uses 20; July was shrunk purely to make
                                      11,862 consultations fit inside the published session minutes
      utilisation 91.5%               no real outpatient department runs at 91.5% booked capacity
      walk-in 0.0%                    every single patient supposedly pre-booked
      no-show 10.9%                   only plausible figure of the three

    Capacity is the reason the generator cheated: 225,795 published session minutes is 11,289 slots
    at 20 minutes, but there are 11,862 consultations. Demand genuinely exceeds bookable capacity --
    which is exactly why real OPDs run a walk-in queue alongside the appointment book. Modelling that
    walk-in stream is what makes the numbers both realistic AND arithmetically consistent, instead of
    shrinking the slot grid until everything squeezes in.

    Rebuilt so that, per session: slots exactly fill the published window at 20 minutes, a realistic
    share is booked, a realistic share of those no-show, and consultations that cannot be seated in a
    slot become walk-ins -- capacity overflow producing walk-ins, the way it happens on a real OPD
    floor.

Defaults (override on the command line):
    --slot-minutes 20     matches every other month in the dataset
    --utilisation 0.78    booked share of published slots; typical Indian multi-specialty OPD 70-85%
    --no-show 0.12        no-show share of booked slots; typical 10-15%

Money is never touched: charges and claims hang off consultations, not slots, and the collision fix
moves charge timestamps by the same delta as their consultation.

    python manage.py rebuild_july_2026_slots              # dry-run
    python manage.py rebuild_july_2026_slots --apply
"""
from collections import defaultdict
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, Sum

from edns_canonical.models import AppointmentSlot, BillingCharge, DoctorSession, OPConsultation

YEAR, MONTH = 2026, 7


class Command(BaseCommand):
    help = "Rebuild July 2026 slots to a realistic OPD shape and fix simultaneous-encounter collisions."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Perform the rebuild (default dry-run).")
        parser.add_argument("--slot-minutes", type=int, default=20)
        parser.add_argument("--utilisation", type=float, default=0.78)
        parser.add_argument("--no-show", type=float, default=0.12, dest="no_show")

    # ---------------------------------------------------------------- helpers
    def _sessions(self):
        return (DoctorSession.objects
                .filter(planned_start_at__year=YEAR, planned_start_at__month=MONTH)
                .select_related("doctor")
                .order_by("planned_start_at", "id"))

    def _collisions(self):
        """Groups of consultations sharing a patient AND an instant (physically impossible)."""
        dupes = (OPConsultation.objects
                 .filter(occurred_at__year=YEAR, occurred_at__month=MONTH)
                 .values("patient_identifier", "occurred_at")
                 .annotate(n=Count("id")).filter(n__gt=1)
                 .order_by("occurred_at"))
        groups = []
        for d in dupes:
            rows = list(OPConsultation.objects
                        .filter(patient_identifier=d["patient_identifier"], occurred_at=d["occurred_at"])
                        .select_related("session")
                        .order_by("created_at", "id"))
            if len(rows) > 1:
                groups.append(rows)
        return groups

    def handle(self, *args, **opts):
        apply_changes = opts["apply"]
        step = opts["slot_minutes"]
        util_target = opts["utilisation"]
        noshow_target = opts["no_show"]
        mode = self.style.WARNING("APPLY") if apply_changes else self.style.NOTICE("DRY-RUN")
        self.stdout.write(f">>> July 2026 OPD rebuild [{mode}]  slot={step}min util={util_target:.0%} no-show={noshow_target:.0%}")

        sessions = list(self._sessions())
        consults_by_session = defaultdict(list)
        for c in (OPConsultation.objects
                  .filter(occurred_at__year=YEAR, occurred_at__month=MONTH)
                  .order_by("occurred_at", "id")):
            consults_by_session[c.session_id].append(c)
        total_consults = sum(len(v) for v in consults_by_session.values())
        published_minutes = sum(int(s.published_minutes or 0) for s in sessions)
        collisions = self._collisions()

        # ---- plan ------------------------------------------------------------------------------
        plan_slots = plan_attended = plan_noshow = 0
        # Fractional no-shows carried across sessions. Rounding per session is what produced 17.6%
        # against a 12% target: a session seating 4 patients wants 0.55 no-shows, round() makes that
        # 1, and one spurious no-show per session across 1,488 sessions swamps the real figure.
        noshow_debt = 0.0
        for s in sessions:
            n_slots = self._slot_count(s, step)
            booked = int(round(n_slots * util_target))
            # No-show is a RATE on booked slots, not the leftover after seating consultations.
            # Taking it as a residual made short sessions report their empty seats as no-shows and
            # pushed the no-show rate to 17.8% when 12% was asked for; an unseated slot is simply
            # never booked, so it stays open.
            # Seat as many real consultations as the booked capacity allows, then derive no-shows
            # FROM the seated count so no_show / (attended + no_show) is exactly the target rate.
            # Deriving it from planned capacity instead let short sessions inflate the rate to 17.7%.
            # Utilisation may land under target where there simply were not enough patients -- that
            # is the honest outcome; you cannot book a seat nobody turned up for.
            attended = min(booked - int(round(booked * noshow_target)), len(consults_by_session.get(s.id, [])))
            noshow_debt += (attended * noshow_target / (1 - noshow_target)) if noshow_target < 1 else 0
            no_show = min(int(noshow_debt), max(0, n_slots - attended))
            noshow_debt -= no_show
            plan_slots += n_slots
            plan_attended += attended
            plan_noshow += no_show
        plan_booked = plan_attended + plan_noshow
        plan_walkin = total_consults - plan_attended

        self.stdout.write("")
        self.stdout.write(f"  sessions                    : {len(sessions):,}")
        self.stdout.write(f"  published session minutes   : {published_minutes:,}  -> {published_minutes // step:,} slots at {step}min")
        self.stdout.write(f"  consultations               : {total_consults:,}")
        self.stdout.write(f"  simultaneous-encounter fixes: {len(collisions)}")
        self.stdout.write("")
        self.stdout.write("  planned OPD shape:")
        self.stdout.write(f"    published slots           : {plan_slots:,}")
        self.stdout.write(f"    booked (attended+no-show) : {plan_booked:,}   utilisation {self._pct(plan_booked, plan_slots)}")
        self.stdout.write(f"      attended                : {plan_attended:,}")
        self.stdout.write(f"      no-show                 : {plan_noshow:,}   {self._pct(plan_noshow, plan_booked)} of booked")
        self.stdout.write(f"    open slots                : {plan_slots - plan_booked:,}")
        self.stdout.write(f"    walk-in consultations     : {plan_walkin:,}   {self._pct(plan_walkin, total_consults)} of OPD volume")
        self.stdout.write(f"    appointment consultations : {plan_attended:,}   {self._pct(plan_attended, total_consults)} of OPD volume")

        if not apply_changes:
            self.stdout.write("")
            self.stdout.write(self.style.NOTICE("  re-run with --apply to perform the rebuild"))
            return

        with transaction.atomic():
            shifted = self._fix_collisions(collisions, step)
            built = self._rebuild_slots(sessions, consults_by_session, step, util_target, noshow_target)

        self._report(step, shifted, built)

    # ---------------------------------------------------------------- collision repair
    def _fix_collisions(self, groups, step):
        """Move every consultation after the first in each group forward inside its own session.

        Charge timestamps move by the same delta, so charge-capture lateness -- and the revenue
        leakage figure derived from it -- is bit-for-bit unchanged.
        """
        shifted = 0
        for rows in groups:
            for c in rows[1:]:
                session = c.session
                delta = timedelta(minutes=step)
                # Keep the encounter inside its own session window; step forward until it fits.
                for _ in range(24):
                    new_start = c.occurred_at + delta
                    end = getattr(session, "planned_end_at", None)
                    if end is None or new_start < end:
                        break
                    delta -= timedelta(minutes=step)
                    if delta <= timedelta(0):
                        break
                if delta <= timedelta(0):
                    continue
                for field in ("occurred_at", "checked_in_at", "started_at", "completed_at"):
                    value = getattr(c, field, None)
                    if value:
                        setattr(c, field, value + delta)
                c.save(update_fields=[f for f in ("occurred_at", "checked_in_at", "started_at", "completed_at")
                                      if getattr(c, f, None)])
                for charge in BillingCharge.objects.filter(consultation=c):
                    for field in ("charge_captured_at", "billed_at"):
                        value = getattr(charge, field, None)
                        if value:
                            setattr(charge, field, value + delta)
                    charge.save(update_fields=[f for f in ("charge_captured_at", "billed_at")
                                               if getattr(charge, f, None)])
                shifted += 1
        return shifted

    # ---------------------------------------------------------------- slot rebuild
    def _slot_count(self, session, step):
        """Slots that fit the published window without ever crossing planned_end_at."""
        by_minutes = int(session.published_minutes or 0) // step
        if session.planned_start_at and session.planned_end_at:
            window = int((session.planned_end_at - session.planned_start_at).total_seconds() // 60)
            by_window = max(0, window // step)
            return min(by_minutes, by_window) if by_minutes else by_window
        return by_minutes

    def _rebuild_slots(self, sessions, consults_by_session, step, util_target, noshow_target):
        # Detach consultations first so the old slot rows can go without orphaning encounters.
        OPConsultation.objects.filter(slot__starts_at__year=YEAR, slot__starts_at__month=MONTH).update(slot=None)
        removed = AppointmentSlot.objects.filter(starts_at__year=YEAR, starts_at__month=MONTH).delete()[0]

        # Real patients per doctor, for no-show rows: a no-show has to be somebody that doctor sees.
        patients_by_doctor = defaultdict(list)
        for doctor_id, pid in (OPConsultation.objects
                               .filter(occurred_at__year=YEAR, occurred_at__month=MONTH, doctor__isnull=False)
                               .exclude(patient_identifier="")
                               .values_list("doctor_id", "patient_identifier")
                               .distinct().order_by("doctor_id", "patient_identifier")):
            patients_by_doctor[doctor_id].append(pid)

        seq = (AppointmentSlot.objects.exclude(starts_at__year=YEAR, starts_at__month=MONTH).count() or 0) + 1
        noshow_debt = 0.0
        taken = set()          # (patient_identifier, starts_at) -- nobody in two places at once
        cursor = defaultdict(int)
        new_slots, attach, stats = [], [], defaultdict(int)

        for session in sessions:
            n_slots = self._slot_count(session, step)
            if not n_slots:
                continue
            consults = consults_by_session.get(session.id, [])
            booked = int(round(n_slots * util_target))
            attended = min(booked - int(round(booked * noshow_target)), len(consults))
            noshow_debt += (attended * noshow_target / (1 - noshow_target)) if noshow_target < 1 else 0
            no_show = min(int(noshow_debt), max(0, n_slots - attended))
            noshow_debt -= no_show
            pool = patients_by_doctor.get(session.doctor_id) or []

            for index in range(n_slots):
                starts = session.planned_start_at + timedelta(minutes=step * index)
                ends = starts + timedelta(minutes=step)
                slot = AppointmentSlot(
                    slot_code=f"SLT{seq:07d}", session=session, starts_at=starts, ends_at=ends,
                    duration_minutes=step, is_bookable=True, is_blocked=False,
                    patient_identifier="", booking_status=AppointmentSlot.BookingStatus.OPEN,
                )
                seq += 1
                if index < attended:
                    consult = consults[index]
                    if (consult.patient_identifier, starts) in taken:
                        stats["attended_skipped_collision"] += 1
                    else:
                        slot.patient_identifier = consult.patient_identifier
                        slot.booking_status = AppointmentSlot.BookingStatus.COMPLETED
                        taken.add((consult.patient_identifier, starts))
                        attach.append((consult, slot))
                        stats["attended"] += 1
                elif index < attended + no_show and pool:
                    chosen = None
                    for offset in range(len(pool)):
                        candidate = pool[(cursor[session.doctor_id] + offset) % len(pool)]
                        if (candidate, starts) not in taken:
                            chosen = candidate
                            cursor[session.doctor_id] = (cursor[session.doctor_id] + offset + 1) % len(pool)
                            break
                    if chosen:
                        slot.patient_identifier = chosen
                        slot.booking_status = AppointmentSlot.BookingStatus.NO_SHOW
                        taken.add((chosen, starts))
                        stats["no_show"] += 1
                    else:
                        stats["open"] += 1
                else:
                    stats["open"] += 1
                new_slots.append(slot)

        AppointmentSlot.objects.bulk_create(new_slots, batch_size=2000)
        code_to_id = dict(AppointmentSlot.objects.filter(starts_at__year=YEAR, starts_at__month=MONTH)
                          .values_list("slot_code", "id"))
        for consult, slot in attach:
            consult.slot_id = code_to_id[slot.slot_code]
        OPConsultation.objects.bulk_update([c for c, _ in attach], ["slot"], batch_size=2000)

        stats["removed"] = removed
        stats["created"] = len(new_slots)
        return stats

    # ---------------------------------------------------------------- reporting
    @staticmethod
    def _pct(part, whole):
        return f"{(part / whole * 100) if whole else 0:.1f}%"

    def _report(self, step, shifted, built):
        slots = AppointmentSlot.objects.filter(starts_at__year=YEAR, starts_at__month=MONTH)
        consults = OPConsultation.objects.filter(occurred_at__year=YEAR, occurred_at__month=MONTH)
        published = slots.count()
        booked = slots.filter(booking_status__in=["booked", "completed", "no_show"]).count()
        attended = consults.filter(slot__isnull=False).count()
        no_show = slots.filter(booking_status="no_show").count()
        walk_in = consults.filter(slot__isnull=True).count()
        total = consults.count()

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"  encounters de-collided        : {shifted}"))
        self.stdout.write(self.style.SUCCESS(f"  slots replaced                : {built['removed']:,} -> {built['created']:,} at {step}min"))
        self.stdout.write("")
        self.stdout.write("  ACTUAL OPD shape now:")
        self.stdout.write(f"    published slots           : {published:,}")
        self.stdout.write(f"    utilisation               : {self._pct(booked, published)}  ({booked:,} booked)")
        self.stdout.write(f"      attended                : {attended:,}")
        self.stdout.write(f"      no-show                 : {no_show:,}  {self._pct(no_show, booked)} of booked")
        self.stdout.write(f"    open slots                : {published - booked:,}")
        self.stdout.write("")
        self.stdout.write(f"    appointment consultations : {attended:,}  {self._pct(attended, total)} of OPD volume")
        self.stdout.write(f"    walk-in consultations     : {walk_in:,}  {self._pct(walk_in, total)} of OPD volume")
        self.stdout.write(f"    total OPD consultations   : {total:,}")
        if built.get("attended_skipped_collision"):
            self.stdout.write(self.style.WARNING(f"    seat collisions skipped   : {built['attended_skipped_collision']}"))
        self.stdout.write("")
        self.stdout.write(self.style.WARNING("  Run `manage.py warm_edns_cache` -- cache keys are run_id-based and do not"))
        self.stdout.write(self.style.WARNING("  notice canonical row changes."))
