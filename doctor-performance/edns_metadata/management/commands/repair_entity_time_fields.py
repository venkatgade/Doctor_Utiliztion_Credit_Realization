"""Repair CanonicalEntityDefinition.time_field_code values that name no real model field.

`frame_for()` uses this field to stamp each source row with the period it belongs to. When it is
empty -- or names a column that does not exist -- the lookup silently falls through to
`_default_time_field()`, and if that also misses, EVERY row is stamped with the month the recompute
happens to run in. Rows then land in the wrong period entirely: June appointment slots counted as
July activity, and slot measures resolved to nothing.

Five entities were affected, verified against the actual model fields:

    entity              stored            real field           consequence
    appointment_slot    (empty)           starts_at            every slot stamped to current month
    doctor_payout       period_id         period_start         payout periods mis-stamped
    ot_session          staffed_start     staffed_start_at     OT activity mis-stamped
    payment_allocation  allocation_ts     allocated_at         cash allocation mis-stamped
    procedure_case      actual_start      actual_start_at      procedure activity mis-stamped

Idempotent -- it only writes where the stored value differs from the correct one, and it validates
every target against the model before writing.

    python manage.py repair_entity_time_fields            # report only
    python manage.py repair_entity_time_fields --apply
"""
from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import models as dj_models

from edns_metadata.models import CanonicalEntityDefinition

# entity code -> the field that actually carries that entity's business timestamp
CORRECT_TIME_FIELDS = {
    "appointment_slot": "starts_at",
    "doctor_payout": "period_start",
    "ot_session": "staffed_start_at",
    "payment_allocation": "allocated_at",
    "procedure_case": "actual_start_at",
    # remittance_allocation stored "claim__submitted_at" -- a real traversal, so it never tripped
    # the does-this-field-exist check the other five failed, but semantically wrong. It stamped
    # every cash row with the month its CLAIM was submitted rather than the month the cash arrived,
    # which silently turned allocated_receipt_amount into a cohort numerator: "cash belonging to
    # month M's claims" instead of "cash received in month M".
    #
    # CREDIT_REALISATION_PCT is built as allocated_receipt_amount / claim_submitted_amount, so it
    # read as a cohort ratio while its formula says window ratio, and the trend ran backwards --
    # Jan 93.6% falling to Jun 47.4%, because recent cohorts have had less time to settle. Measured
    # off raw rows the true window ratio does the opposite, ramping 5.2% -> 88.2% as the pipeline
    # fills and converging on the 87% goal.
    #
    # payment_allocation, the sibling table, already used allocated_at. This aligns the two.
    # payment_tat_days also sits on this entity and keeps working -- it reads claim__submitted_at
    # explicitly via _values_fields' relation_map -- it is now bucketed by the month the payment
    # landed rather than the month the claim went out, which is what "payment TAT this month" means.
    "remittance_allocation": "allocated_at",
}


class Command(BaseCommand):
    help = "Point every canonical entity's time_field_code at a field that actually exists."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the corrections (default dry-run).")

    def handle(self, *args, **options):
        from edns_engine.generic_pipeline import ENTITY_MODEL_REGISTRY

        apply_changes = options["apply"]
        mode = self.style.WARNING("APPLY") if apply_changes else self.style.NOTICE("DRY-RUN")
        self.stdout.write(f">>> Canonical time_field_code repair [{mode}]")
        self.stdout.write("")

        changes, invalid_remaining = [], []
        for entity in CanonicalEntityDefinition.objects.order_by("code"):
            model_path = ENTITY_MODEL_REGISTRY.get(entity.code)
            if not model_path:
                continue
            model = apps.get_model(model_path)
            field_names = {f.name for f in model._meta.get_fields() if hasattr(f, "attname")}
            stored = entity.time_field_code or ""
            root = stored.split("__")[0]
            stored_valid = bool(stored) and root in field_names

            target = CORRECT_TIME_FIELDS.get(entity.code)
            if target:
                if target not in field_names:
                    # Never write a field that does not exist -- that is the bug being fixed.
                    self.stdout.write(self.style.ERROR(
                        f"  {entity.code:<22} target {target!r} is not a field on {model.__name__}; skipped"
                    ))
                    continue
                if stored != target:
                    changes.append((entity, stored, target, model.__name__))
                continue

            # Not in the correction map: only report, never guess a replacement.
            is_fact = getattr(entity, "is_fact", False)
            if stored and not stored_valid:
                invalid_remaining.append((entity.code, stored, model.__name__))
            elif not stored and is_fact:
                dated = [f.name for f in model._meta.get_fields()
                         if isinstance(f, (dj_models.DateTimeField, dj_models.DateField))
                         and f.name not in ("created_at", "updated_at")]
                if dated:
                    invalid_remaining.append((entity.code, "(empty, fact entity)", f"{model.__name__} has {dated}"))

        for entity, stored, target, model_name in changes:
            self.stdout.write(f"  {entity.code:<22} {stored or '(empty)':<18} -> {target:<20} ({model_name})")
        if not changes:
            self.stdout.write("  nothing to correct")

        if invalid_remaining:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING("  still questionable (not auto-corrected, review by hand):"))
            for code, stored, detail in invalid_remaining:
                self.stdout.write(f"    {code:<22} {stored:<26} {detail}")

        if not apply_changes:
            self.stdout.write("")
            self.stdout.write(self.style.NOTICE(f"  would update {len(changes)} entities -- re-run with --apply"))
            return

        for entity, _stored, target, _model_name in changes:
            entity.time_field_code = target
            entity.save(update_fields=["time_field_code"])

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"  updated {len(changes)} entities"))
        self.stdout.write(self.style.WARNING("  A recompute is required for this to reach MeasureResult:"))
        self.stdout.write(self.style.WARNING("    manage.py generate_daily_data   (or the project's recompute entry point)"))
        self.stdout.write(self.style.WARNING("  then: manage.py warm_edns_cache"))
