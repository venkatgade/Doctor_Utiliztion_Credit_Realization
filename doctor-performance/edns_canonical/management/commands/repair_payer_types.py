"""Repair Payer.payer_type values that contradict the payer's own identity.

`payer_type` drives the Module 2 payor-type drill (insurer / TPA / corporate), so a mistyped payer
silently lands its whole claim book in the wrong bucket. Nine payers literally named "Corporate N"
were typed `insurer`, putting 24,697 claims and Rs 17.2Cr of open AR under Insurer instead of
Corporate.

Only renames where the payer's name states the answer unambiguously. Deliberately does NOT touch:

  * PAY001 "Self Pay" (typed corporate, 33,982 claims). Self-pay cannot be expressed in this model
    -- payer_type has no such choice, and more importantly a self-pay patient files no claim at all,
    so 33,982 self-pay CLAIMS is a modelling contradiction rather than a typo. Reclassifying it
    would move Rs 4.6L of AR between buckets without resolving the underlying issue. Flagged for a
    decision instead.
  * "Government Scheme" (typed insurer). A government scheme is arguably its own category, but the
    model offers only insurer/TPA/corporate and insurer is the defensible fit of the three.

    python manage.py repair_payer_types            # report only
    python manage.py repair_payer_types --apply
"""
import re

from django.core.management.base import BaseCommand
from django.db.models import Count, Sum

from edns_canonical.models import Claim, Payer

# Name pattern -> the type that name implies. Ordered; first match wins.
NAME_RULES = (
    (re.compile(r"^corporate\b", re.I), Payer.PayerType.CORPORATE),
    (re.compile(r"\btpa\b", re.I), Payer.PayerType.TPA),
)

# Payers whose typing is questionable but must not be auto-changed.
FLAG_ONLY = {"PAY001": "Self Pay: model has no self-pay type, and self-pay should file no claims at all",
             "PAY006": "Government Scheme: arguably its own category; insurer is the best of three choices"}


class Command(BaseCommand):
    help = "Correct Payer.payer_type where the payer's name unambiguously contradicts it."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the corrections (default dry-run).")

    def handle(self, *args, **options):
        apply_changes = options["apply"]
        mode = self.style.WARNING("APPLY") if apply_changes else self.style.NOTICE("DRY-RUN")
        self.stdout.write(f">>> Payer type repair [{mode}]")
        self.stdout.write("")

        changes, flagged = [], []
        for payer in Payer.objects.order_by("name"):
            if payer.code in FLAG_ONLY:
                flagged.append((payer, FLAG_ONLY[payer.code]))
                continue
            for pattern, implied in NAME_RULES:
                if pattern.search(payer.name or "") and payer.payer_type != implied:
                    changes.append((payer, payer.payer_type, implied))
                break

        for payer, old, new in changes:
            claims = Claim.objects.filter(payer=payer)
            open_ar = float(claims.aggregate(v=Sum("outstanding_amount"))["v"] or 0)
            self.stdout.write(f"  {payer.code:<12} {payer.name[:26]:<27} {old:<10} -> {new:<10}"
                              f" {claims.count():>7,} claims  ₹{open_ar / 100000:>10,.2f}L open AR")
        if not changes:
            self.stdout.write("  nothing to correct")

        if flagged:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING("  flagged, NOT auto-changed (needs a decision):"))
            for payer, reason in flagged:
                claims = Claim.objects.filter(payer=payer)
                self.stdout.write(f"    {payer.code:<12} {payer.name[:22]:<23} type={payer.payer_type:<10}"
                                  f" {claims.count():>7,} claims -- {reason}")

        if not apply_changes:
            self.stdout.write("")
            self.stdout.write(self.style.NOTICE(f"  would retype {len(changes)} payers -- re-run with --apply"))
            return

        for payer, _old, new in changes:
            payer.payer_type = new
            payer.save(update_fields=["payer_type"])

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"  retyped {len(changes)} payers"))
        self.stdout.write("")
        self.stdout.write("  payor-type mix now:")
        for row in (Payer.objects.values("payer_type")
                    .annotate(payers=Count("id"))
                    .order_by("payer_type")):
            claims = Claim.objects.filter(payer__payer_type=row["payer_type"])
            open_ar = float(claims.aggregate(v=Sum("outstanding_amount"))["v"] or 0)
            self.stdout.write(f"    {row['payer_type']:<12} {row['payers']:>3} payers  {claims.count():>7,} claims"
                              f"  ₹{open_ar / 10000000:>7,.2f}Cr open AR")
        self.stdout.write("")
        self.stdout.write(self.style.WARNING("  Run `manage.py warm_edns_cache` to refresh the payor-type drill."))
