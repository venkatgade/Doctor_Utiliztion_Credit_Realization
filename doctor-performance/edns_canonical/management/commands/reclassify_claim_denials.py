"""Separate contractual disallowance from genuine denial on Claim.

`denied_amount` was carrying two different things:

    a real denial          payer refused the claim outright        status = denied
    a disallowance         submitted minus approved on a claim     status = paid / partially_paid
                           the payer DID accept -- tariff cuts,
                           non-payable items, package capping

Worked example of the misfiling, straight from the data:

    submitted 3,129.36   approved 2,597.37   denied_amount 531.99
    531.99 == 3,129.36 - 2,597.37            <- the non-approved residual, not a refusal

Consequences while they shared a field:

    true denial rate        1.45%  reported as  89.8%   (78,354 claims wrongly flagged)
    denial leakage KPI      7.80%  reported as  19.30%
    recovery curve          cohorts skewed 79,639 "denied" vs 9,041 clean, making the
                            denied-vs-clean recovery comparison meaningless
    denial worklists        filled with claims nobody ever denied

The two need different responses -- disallowance is a tariff negotiation, denial is an appeal -- so
merging them also destroys the action the number is supposed to drive.

This moves the residual to `disallowed_amount` and leaves `denied_amount` holding only genuine
denials. No total changes: submitted, approved, paid, short-paid and outstanding are untouched, and
denied + disallowed always equals the old denied figure.

Idempotent. Dry-run by default.

    python manage.py reclassify_claim_denials
    python manage.py reclassify_claim_denials --apply
"""
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, F, Q, Sum

from edns_canonical.models import Claim


class Command(BaseCommand):
    help = "Move contractual disallowance out of denied_amount into disallowed_amount."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the reclassification (default dry-run).")

    def handle(self, *args, **options):
        apply_changes = options["apply"]
        mode = self.style.WARNING("APPLY") if apply_changes else self.style.NOTICE("DRY-RUN")
        self.stdout.write(f">>> Claim denial reclassification [{mode}]")

        # A genuine denial is one the payer refused: status = denied. Everything else carrying a
        # denied_amount is the submitted-minus-approved residual.
        misfiled = Claim.objects.exclude(status=Claim.Status.DENIED).filter(denied_amount__gt=0)
        genuine = Claim.objects.filter(status=Claim.Status.DENIED)

        before_denied = self._sum(Claim.objects, "denied_amount")
        before_disallowed = self._sum(Claim.objects, "disallowed_amount")
        misfiled_value = self._sum(misfiled, "denied_amount")
        genuine_value = self._sum(genuine, "denied_amount")
        submitted = self._sum(Claim.objects, "submitted_amount")
        short_paid = self._sum(Claim.objects, "short_paid_amount")
        total_claims = Claim.objects.count()

        # Sanity: does the residual actually equal submitted - approved on those rows?
        matches_residual = misfiled.filter(
            denied_amount=F("submitted_amount") - F("approved_amount")
        ).count()

        self.stdout.write("")
        self.stdout.write(f"  claims                              : {total_claims:,}")
        self.stdout.write(f"  denied_amount today                 : {self._cr(before_denied)}")
        self.stdout.write(f"    genuine denials (status=denied)    : {self._cr(genuine_value)}  n={genuine.count():,}")
        self.stdout.write(f"    misfiled disallowance              : {self._cr(misfiled_value)}  n={misfiled.count():,}")
        self.stdout.write(f"      of which exactly submitted-approved: {matches_residual:,} rows"
                          f"  ({matches_residual / misfiled.count() * 100 if misfiled.count() else 0:.1f}%)")
        self.stdout.write("")
        self.stdout.write("  EFFECT ON REPORTED FIGURES:")
        self.stdout.write(f"    denial rate by claim count        : "
                          f"{Claim.objects.filter(denied_amount__gt=0).count() / total_claims * 100:.2f}%"
                          f"  ->  {genuine.count() / total_claims * 100:.2f}%")
        self.stdout.write(f"    denial + short-pay leakage        : "
                          f"{(before_denied + short_paid) / submitted * 100:.2f}%"
                          f"  ->  {(genuine_value + short_paid) / submitted * 100:.2f}%")
        self.stdout.write(f"    new: contractual disallowance rate : "
                          f"{misfiled_value / submitted * 100:.2f}%  ({self._cr(misfiled_value)})")

        if not apply_changes:
            self.stdout.write("")
            self.stdout.write(self.style.NOTICE("  nothing written. re-run with --apply."))
            return

        with transaction.atomic():
            # Single UPDATE: the residual becomes disallowance, denied_amount clears.
            moved = misfiled.update(
                disallowed_amount=F("disallowed_amount") + F("denied_amount"),
                denied_amount=Decimal("0.00"),
            )

        after_denied = self._sum(Claim.objects, "denied_amount")
        after_disallowed = self._sum(Claim.objects, "disallowed_amount")
        conserved = abs((after_denied + after_disallowed) - (before_denied + before_disallowed)) < 0.01

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"  reclassified rows                 : {moved:,}"))
        self.stdout.write(f"  denied_amount      : {self._cr(before_denied)} -> {self._cr(after_denied)}")
        self.stdout.write(f"  disallowed_amount  : {self._cr(before_disallowed)} -> {self._cr(after_disallowed)}")
        self.stdout.write(
            (self.style.SUCCESS if conserved else self.style.ERROR)(
                f"  value conserved (denied + disallowed unchanged): {conserved}")
        )
        self.stdout.write(f"  submitted / short-paid / outstanding untouched")
        self.stdout.write("")
        self.stdout.write(self.style.WARNING("  Recompute and re-warm:"))
        self.stdout.write(self.style.WARNING("    manage.py generate_daily_data --date 2026-07-25"))
        self.stdout.write(self.style.WARNING("    manage.py warm_edns_cache"))

    @staticmethod
    def _sum(qs, field):
        return float(qs.aggregate(v=Sum(field))["v"] or 0)

    @staticmethod
    def _cr(value):
        return f"₹{float(value or 0) / 10000000:,.2f}Cr"
