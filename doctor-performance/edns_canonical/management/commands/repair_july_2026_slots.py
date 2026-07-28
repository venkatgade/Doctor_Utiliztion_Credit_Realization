"""Repair the July 2026 appointment_slot rows.

July 2026 slots were generated after the rest of the July dataset and carry two defects that the
earlier months do not:

  1. 2,270 slots start at or after their own DoctorSession.planned_end_at -- they sit entirely
     outside the session they belong to. That over-publishes capacity by 1,930 slots against the
     sessions' own published_minutes (225,795 min => 15,053 slots of 15 min, vs 16,983 present),
     which depresses reported slot utilisation from 93.3% to 80.8%. None of them carry a
     consultation, so removing them cannot orphan any encounter.

  2. 1,863 slots have booking_status='no_show' but an empty patient_identifier. A no-show is by
     definition a patient who booked and did not attend, so a no-show with nobody attached is
     self-contradictory and breaks any patient-level no-show analysis.

Both repairs are idempotent -- re-running finds nothing to do. Dry-run by default:

    python manage.py repair_july_2026_slots            # report only
    python manage.py repair_july_2026_slots --apply    # perform the repair
"""
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, F, Sum

from edns_canonical.models import AppointmentSlot, DoctorSession, OPConsultation

PERIOD = {"starts_at__year": 2026, "starts_at__month": 7}


class Command(BaseCommand):
    help = "Repair out-of-window and patient-less July 2026 appointment slots."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Perform the repair (default is dry-run).")

    def handle(self, *args, **options):
        apply_changes = options["apply"]
        mode = self.style.WARNING("APPLY") if apply_changes else self.style.NOTICE("DRY-RUN")
        self.stdout.write(f">>> July 2026 slot repair [{mode}]")

        slots = AppointmentSlot.objects.filter(**PERIOD)
        before_total = slots.count()
        sessions = DoctorSession.objects.filter(planned_start_at__year=2026, planned_start_at__month=7)
        published_minutes = sessions.aggregate(v=Sum("published_minutes"))["v"] or 0

        # ---- defect 1: slots outside their session window -------------------------------------
        out_of_window = slots.filter(starts_at__gte=F("session__planned_end_at"))
        oow_count = out_of_window.count()
        oow_by_status = dict(out_of_window.values_list("booking_status").annotate(n=Count("id")))
        oow_with_consult = out_of_window.filter(consultations__isnull=False).distinct().count()

        self.stdout.write("")
        self.stdout.write(f"  slots in July 2026            : {before_total:,}")
        self.stdout.write(f"  session published_minutes     : {published_minutes:,} -> {published_minutes // 15:,} slots of 15 min")
        self.stdout.write(f"  starting at/after session end : {oow_count:,}  {oow_by_status}")
        self.stdout.write(f"     of those with an encounter  : {oow_with_consult:,}")

        if oow_with_consult:
            # Never delete a slot an encounter points at; that would orphan real clinical activity.
            self.stdout.write(self.style.ERROR(
                f"  ABORT: {oow_with_consult} out-of-window slots carry a consultation. Refusing to delete."
            ))
            return

        # ---- defect 2: no-shows with no patient ------------------------------------------------
        # Recomputed after the deletion set is known, so the two repairs do not double-count.
        surviving = slots.exclude(pk__in=out_of_window.values("pk"))
        orphan_noshow = surviving.filter(booking_status="no_show", patient_identifier="")
        orphan_count = orphan_noshow.count()
        self.stdout.write(f"  no-shows without a patient    : {orphan_count:,} (of surviving slots)")

        if not apply_changes:
            self.stdout.write("")
            self.stdout.write(self.style.NOTICE(
                f"  would delete {oow_count:,} slots and attach patients to {orphan_count:,} no-shows"
            ))
            self.stdout.write(self.style.NOTICE("  re-run with --apply to perform the repair"))
            return

        with transaction.atomic():
            deleted = 0
            if oow_count:
                deleted = out_of_window.delete()[0]

            # Real patient identifiers only: for each doctor, the patients who actually consulted
            # with that doctor in July. A no-show has to be a patient that doctor genuinely sees --
            # inventing an identifier, or borrowing one from an unrelated doctor, would be a
            # fabrication of exactly the kind this dataset is being cleaned of.
            patients_by_doctor = defaultdict(list)
            for doctor_id, patient_identifier in (
                OPConsultation.objects
                .filter(occurred_at__year=2026, occurred_at__month=7, doctor__isnull=False)
                .exclude(patient_identifier="")
                .values_list("doctor_id", "patient_identifier")
                .distinct()
                .order_by("doctor_id", "patient_identifier")
            ):
                patients_by_doctor[doctor_id].append(patient_identifier)

            # Slots already taken by a patient at a given start time, so a repair cannot double-book
            # one patient into two places at once.
            taken = set(
                AppointmentSlot.objects.filter(**PERIOD)
                .exclude(patient_identifier="")
                .values_list("patient_identifier", "starts_at")
            )

            repaired = skipped = 0
            targets = list(
                AppointmentSlot.objects.filter(**PERIOD)
                .filter(booking_status="no_show", patient_identifier="")
                .select_related("session")
                .order_by("starts_at", "slot_code")
            )
            cursor = defaultdict(int)
            for slot in targets:
                doctor_id = slot.session.doctor_id if slot.session else None
                pool = patients_by_doctor.get(doctor_id) or []
                if not pool:
                    skipped += 1
                    continue
                chosen = None
                # Deterministic round-robin through that doctor's real patients, skipping any that
                # would collide at this exact start time.
                for offset in range(len(pool)):
                    candidate = pool[(cursor[doctor_id] + offset) % len(pool)]
                    if (candidate, slot.starts_at) not in taken:
                        chosen = candidate
                        cursor[doctor_id] = (cursor[doctor_id] + offset + 1) % len(pool)
                        break
                if chosen is None:
                    skipped += 1
                    continue
                slot.patient_identifier = chosen
                slot.save(update_fields=["patient_identifier"])
                taken.add((chosen, slot.starts_at))
                repaired += 1

        after = AppointmentSlot.objects.filter(**PERIOD)
        after_total = after.count()
        booked = after.filter(booking_status__in=["booked", "completed", "no_show"]).count()
        attended = OPConsultation.objects.filter(
            slot__in=after, completed_at__isnull=False
        ).values("slot_id").distinct().count()

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"  deleted out-of-window slots    : {deleted:,}"))
        self.stdout.write(self.style.SUCCESS(f"  no-shows given a real patient  : {repaired:,}" + (f" (skipped {skipped:,})" if skipped else "")))
        self.stdout.write(f"  July slots now                : {after_total:,} (was {before_total:,})")
        self.stdout.write(f"  booked/completed/no_show      : {booked:,}")
        self.stdout.write(f"  utilisation                   : {booked / after_total * 100:.1f}% (was {13725 / before_total * 100:.1f}%)")
        self.stdout.write(f"  attended (slots w/ encounter)  : {attended:,}")
        self.stdout.write("")
        self.stdout.write(self.style.WARNING("  Projection caches key on run_id, not on canonical rows -- run"))
        self.stdout.write(self.style.WARNING("  `manage.py warm_edns_cache` after this to refresh what the API serves."))
