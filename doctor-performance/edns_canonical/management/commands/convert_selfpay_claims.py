"""Convert the "Self Pay" pseudo-payer's claim book into true self-pay charges.

PAY001 "Self Pay" is modelled as a Payer with a full claim book: 33,982 claims, remittance
allocations, payments, the lot. That is not how self-pay works -- a self-pay patient settles at the
counter, so no claim is ever raised, no payer adjudicates, and no receivable exists. The dataset
already contains 941 correctly-modelled self-pay charges (payer NULL, corporate_account NULL,
patient_responsibility = net_billable, no claim), so this brings PAY001 into line with that shape.

WHAT THIS DELETES -- irreversible:
    Claim                 33,982   Rs 10.79Cr submitted, Rs 4.61L outstanding
    ClaimStatusEvent      95,236
    RemittanceAllocation  30,627   Rs 10.52Cr
    PaymentAllocation     33,942   Rs 10.74Cr
    Payment               33,942   Rs 10.74Cr   (payer = PAY001)

WHAT THIS PRESERVES:
    BillingCharge rows and their net_billable_amount are untouched, so billed revenue does not
    move. Only the payer attribution and the responsibility split change.

BLAST RADIUS: total claims fall 122,662 -> 88,680 (-28%). Credit realisation, DSO, AR ageing, the
claim funnel, denial and collection figures all shift, because a large block of fully-paid claims
leaves the denominator. That is the point -- those claims should never have existed -- but it is a
material change to every Module 2 number, so this command dry-runs by default and prints the exact
before/after.

    python manage.py convert_selfpay_claims                 # full impact report, changes nothing
    python manage.py convert_selfpay_claims --apply
    python manage.py convert_selfpay_claims --apply --keep-payer   # leave the Payer row in place
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import ProtectedError
from django.db.models import Count, Sum

from edns_canonical.models import (
    BillingCharge, Claim, ClaimStatusEvent, CreditAccount, Payer, Payment, PaymentAllocation,
    RemittanceAllocation,
)

SELF_PAY_CODE = "PAY001"


class Command(BaseCommand):
    help = "Retire the Self Pay pseudo-payer, converting its claims into true self-pay charges."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Perform the conversion (default dry-run).")
        parser.add_argument("--payer-code", default=SELF_PAY_CODE)
        parser.add_argument("--keep-payer", action="store_true",
                            help="Keep the Payer row even once nothing references it.")

    def handle(self, *args, **options):
        apply_changes = options["apply"]
        code = options["payer_code"]
        mode = self.style.WARNING("APPLY") if apply_changes else self.style.NOTICE("DRY-RUN")
        self.stdout.write(f">>> Self-pay conversion for payer {code} [{mode}]")

        payer = Payer.objects.filter(code=code).first()
        if not payer:
            self.stdout.write(self.style.SUCCESS(f"  payer {code} not present -- already converted, nothing to do"))
            return

        claims = Claim.objects.filter(payer=payer)
        charges_via_claim = BillingCharge.objects.filter(claims__in=claims).distinct()
        charges_direct = BillingCharge.objects.filter(payer=payer)
        events = ClaimStatusEvent.objects.filter(claim__in=claims)
        remits = RemittanceAllocation.objects.filter(claim__in=claims)
        pay_allocs = PaymentAllocation.objects.filter(claim__in=claims)
        payments = Payment.objects.filter(payer=payer)
        # CreditAccount.payer is PROTECTed, so it blocks the payer delete. A credit line for a
        # self-pay payer is contradictory in its own right -- self-pay settles at the counter and is
        # extended no credit -- so it goes with the payer rather than being preserved.
        credit_accounts = CreditAccount.objects.filter(payer=payer)

        money = claims.aggregate(sub=Sum("submitted_amount"), paid=Sum("paid_amount"),
                                 out=Sum("outstanding_amount"), den=Sum("denied_amount"),
                                 short=Sum("short_paid_amount"))
        before_claims = Claim.objects.count()
        before_ar = float(Claim.objects.aggregate(v=Sum("outstanding_amount"))["v"] or 0)
        before_billed = float(BillingCharge.objects.aggregate(v=Sum("net_billable_amount"))["v"] or 0)

        self.stdout.write("")
        self.stdout.write("  TO DELETE:")
        self.stdout.write(f"    Claim                {claims.count():>8,}   submitted {self._cr(money['sub'])}  outstanding {self._cr(money['out'])}")
        self.stdout.write(f"    ClaimStatusEvent     {events.count():>8,}")
        self.stdout.write(f"    RemittanceAllocation {remits.count():>8,}   {self._cr(remits.aggregate(v=Sum('allocated_amount'))['v'])}")
        self.stdout.write(f"    PaymentAllocation    {pay_allocs.count():>8,}   {self._cr(pay_allocs.aggregate(v=Sum('allocated_amount'))['v'])}")
        self.stdout.write(f"    Payment              {payments.count():>8,}   {self._cr(payments.aggregate(v=Sum('amount'))['v'])}")
        self.stdout.write(f"    CreditAccount        {credit_accounts.count():>8,}   limit {self._cr(credit_accounts.aggregate(v=Sum('approved_limit_amount'))['v'])}  (a self-pay payer holding a credit line)")
        self.stdout.write("")
        self.stdout.write("  TO CONVERT to true self-pay (payer=NULL, patient bears full responsibility):")
        self.stdout.write(f"    charges linked to those claims {charges_via_claim.count():>8,}   {self._cr(charges_via_claim.aggregate(v=Sum('net_billable_amount'))['v'])}")
        self.stdout.write(f"    charges pointing at {code} directly {charges_direct.count():>6,}   {self._cr(charges_direct.aggregate(v=Sum('net_billable_amount'))['v'])}")
        self.stdout.write("")
        self.stdout.write("  ENTERPRISE EFFECT:")
        self.stdout.write(f"    claims        {before_claims:>9,} -> {before_claims - claims.count():>9,}  ({-claims.count() / before_claims * 100:+.1f}%)")
        self.stdout.write(f"    open AR       {self._cr(before_ar)} -> {self._cr(before_ar - float(money['out'] or 0))}")
        self.stdout.write(f"    billed value  {self._cr(before_billed)} -> {self._cr(before_billed)}  (unchanged -- charges are preserved)")

        if not apply_changes:
            self.stdout.write("")
            self.stdout.write(self.style.NOTICE("  nothing changed. re-run with --apply to perform the conversion."))
            return

        with transaction.atomic():
            # 1. Charges first: make them true self-pay before their claims disappear, so the
            #    charge -> claim link is still available to find them.
            converted = 0
            for charge in BillingCharge.objects.filter(claims__in=claims).distinct().iterator(chunk_size=2000):
                charge.payer = None
                charge.corporate_account = None
                charge.patient_responsibility_amount = charge.net_billable_amount
                charge.payer_responsibility_amount = 0
                charge.save(update_fields=["payer", "corporate_account",
                                           "patient_responsibility_amount", "payer_responsibility_amount"])
                converted += 1
            # Charges that named the pseudo-payer but never raised a claim: same treatment, since the
            # payer is being retired entirely and nothing may keep pointing at it.
            for charge in BillingCharge.objects.filter(payer=payer).iterator(chunk_size=2000):
                charge.payer = None
                charge.corporate_account = None
                charge.patient_responsibility_amount = charge.net_billable_amount
                charge.payer_responsibility_amount = 0
                charge.save(update_fields=["payer", "corporate_account",
                                           "patient_responsibility_amount", "payer_responsibility_amount"])
                converted += 1

            # 2. Claim-dependent rows, innermost first.
            deleted = {
                "RemittanceAllocation": RemittanceAllocation.objects.filter(claim__in=claims).delete()[0],
                "PaymentAllocation": PaymentAllocation.objects.filter(claim__in=claims).delete()[0],
                "ClaimStatusEvent": ClaimStatusEvent.objects.filter(claim__in=claims).delete()[0],
            }
            deleted["Claim"] = Claim.objects.filter(payer=payer).delete()[0]
            deleted["Payment"] = Payment.objects.filter(payer=payer).delete()[0]
            deleted["CreditAccount"] = CreditAccount.objects.filter(payer=payer).delete()[0]

            payer_removed = False
            if not options["keep_payer"]:
                still_referenced = (
                    Claim.objects.filter(payer=payer).exists()
                    or BillingCharge.objects.filter(payer=payer).exists()
                    or Payment.objects.filter(payer=payer).exists()
                    or CreditAccount.objects.filter(payer=payer).exists()
                )
                if not still_referenced:
                    try:
                        payer.delete()
                        payer_removed = True
                    except ProtectedError as exc:
                        # Something else still points at it. Keep the payer rather than lose the
                        # whole conversion to a rollback -- the claim book is already converted, and
                        # an orphan payer row with no claims is harmless and reportable.
                        self.stdout.write(self.style.WARNING(f"  payer kept: {exc}"))

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"  charges converted to self-pay : {converted:,}"))
        for model, n in deleted.items():
            self.stdout.write(self.style.SUCCESS(f"  deleted {model:<22}: {n:,}"))
        self.stdout.write(self.style.SUCCESS(f"  payer row removed             : {payer_removed}"))

        after_claims = Claim.objects.count()
        after_ar = float(Claim.objects.aggregate(v=Sum("outstanding_amount"))["v"] or 0)
        after_billed = float(BillingCharge.objects.aggregate(v=Sum("net_billable_amount"))["v"] or 0)
        true_selfpay = BillingCharge.objects.filter(payer__isnull=True, corporate_account__isnull=True)
        self.stdout.write("")
        self.stdout.write("  AFTER:")
        self.stdout.write(f"    claims                  {after_claims:,}")
        self.stdout.write(f"    open AR                 {self._cr(after_ar)}")
        self.stdout.write(f"    billed value            {self._cr(after_billed)}  (must equal the before figure)")
        self.stdout.write(f"    true self-pay charges   {true_selfpay.count():,}  {self._cr(true_selfpay.aggregate(v=Sum('net_billable_amount'))['v'])}")
        self.stdout.write(f"    self-pay charges w/ claim {Claim.objects.filter(charge__in=true_selfpay).count():,}  (must be 0)")
        self.stdout.write("")
        self.stdout.write(self.style.WARNING("  Recompute then re-warm -- measures and caches both need it:"))
        self.stdout.write(self.style.WARNING("    manage.py generate_daily_data --date 2026-07-25"))
        self.stdout.write(self.style.WARNING("    manage.py warm_edns_cache"))

    @staticmethod
    def _cr(value):
        return f"₹{float(value or 0) / 10000000:,.2f}Cr"
