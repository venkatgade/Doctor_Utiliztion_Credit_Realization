"""Backfill the claim audit trail that generate_daily_data omitted.

Two record types were written for the historical bulk dataset but not for the days produced by
generate_daily_data, leaving the newest month structurally different from the 24 before it:

  1. ClaimStatusEvent lifecycle chain. Historical claims carry three events
     (submitted -> payment_posted -> terminal status); daily-generated claims carried only the
     terminal one. The claim funnel identified its "Submitted" stage from the submitted event, so
     8,443 of 8,672 July claims reported as never submitted -- a 2.6% conversion cliff that was a
     missing audit trail, not a submission backlog.

  2. RemittanceAllocation. Daily-generated claims got a PaymentAllocation but no matching
     RemittanceAllocation (99.0% vs 2.6% coverage for July, against ~99% on both for every earlier
     month). Credit realisation is measured from RemittanceAllocation, so that cash was invisible:
     July realisation read 8.5% while the payments existed all along.

Nothing is invented. Every backfilled row is derived from data already stored:
    submitted event   <- Claim.submitted_at
    payment_posted    <- the claim's existing terminal event timestamp
    remittance        <- the claim's existing PaymentAllocation (same payment, amount, timestamp)

Additive only -- no row is modified or deleted. Idempotent: re-running finds nothing to do.

    python manage.py backfill_claim_audit_trail                    # report only
    python manage.py backfill_claim_audit_trail --apply
    python manage.py backfill_claim_audit_trail --apply --all-time  # not just the current period
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, Max, Q, Sum

from edns_canonical.models import Claim, ClaimStatusEvent, PaymentAllocation, RemittanceAllocation
from edns_engine.demo_pipeline import DemoProjectionService

TERMINAL_PAID = (Claim.Status.PAID, Claim.Status.PARTIALLY_PAID)


class Command(BaseCommand):
    help = "Backfill missing claim lifecycle events and remittance allocations."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the backfill (default dry-run).")
        parser.add_argument("--all-time", action="store_true",
                            help="Cover every claim, not only the current reporting period.")

    def handle(self, *args, **options):
        apply_changes = options["apply"]
        mode = self.style.WARNING("APPLY") if apply_changes else self.style.NOTICE("DRY-RUN")
        run = DemoProjectionService.latest_run()

        claims = Claim.objects.filter(submitted_at__isnull=False)
        scope = "all time"
        if not options["all_time"] and run:
            claims = claims.filter(submitted_at__date__gte=run.period_start, submitted_at__date__lte=run.period_end)
            scope = f"{run.period_start}..{run.period_end}"
        self.stdout.write(f">>> Claim audit-trail backfill [{mode}]  scope: {scope}")

        # --- what is missing ------------------------------------------------------------------
        with_submitted = set(ClaimStatusEvent.objects
                             .filter(claim__in=claims, status_code="submitted")
                             .values_list("claim_id", flat=True))
        with_posted = set(ClaimStatusEvent.objects
                          .filter(claim__in=claims, status_code="payment_posted")
                          .values_list("claim_id", flat=True))
        with_remit = set(RemittanceAllocation.objects
                         .filter(claim__in=claims)
                         .values_list("claim_id", flat=True))

        need_submitted = list(claims.exclude(id__in=with_submitted).values_list("id", "submitted_at"))
        # payment_posted only belongs on claims where money actually moved.
        paid_claims = claims.filter(status__in=TERMINAL_PAID, paid_amount__gt=0)
        need_posted = list(paid_claims.exclude(id__in=with_posted).values_list("id", flat=True))
        need_remit = list(PaymentAllocation.objects
                          .filter(claim__in=claims)
                          .exclude(claim_id__in=with_remit)
                          .values_list("claim_id", "payment_id", "allocated_amount", "allocated_at"))

        total = claims.count()
        self.stdout.write("")
        self.stdout.write(f"  claims in scope                    : {total:,}")
        self.stdout.write(f"  missing 'submitted' event          : {len(need_submitted):,}")
        self.stdout.write(f"  missing 'payment_posted' event     : {len(need_posted):,}  (of {paid_claims.count():,} paid claims)")
        self.stdout.write(f"  missing RemittanceAllocation       : {len(need_remit):,}"
                          f"   {self._cr(sum(r[2] for r in need_remit))} of cash currently invisible to realisation")

        if not apply_changes:
            self.stdout.write("")
            self.stdout.write(self.style.NOTICE("  nothing written. re-run with --apply."))
            return

        # --- write ----------------------------------------------------------------------------
        with transaction.atomic():
            # 'submitted' event takes the claim's own submitted_at -- the authoritative timestamp.
            ClaimStatusEvent.objects.bulk_create(
                [ClaimStatusEvent(claim_id=cid, status_code="submitted", event_at=submitted_at,
                                  reason_code="", notes="backfilled from Claim.submitted_at")
                 for cid, submitted_at in need_submitted],
                batch_size=2000)

            # 'payment_posted' sits at the claim's existing terminal event, so the chain stays
            # ordered without inventing a new point in time.
            terminal_at = dict(ClaimStatusEvent.objects
                               .filter(claim_id__in=need_posted)
                               .exclude(status_code__in=["submitted", "payment_posted"])
                               .values_list("claim_id")
                               .annotate(t=Max("event_at")))
            posted_rows = []
            for cid in need_posted:
                event_at = terminal_at.get(cid)
                if event_at is None:
                    continue
                posted_rows.append(ClaimStatusEvent(
                    claim_id=cid, status_code="payment_posted", event_at=event_at,
                    reason_code="", notes="backfilled to match the historical lifecycle chain"))
            ClaimStatusEvent.objects.bulk_create(posted_rows, batch_size=2000)

            # Remittance mirrors the PaymentAllocation that already records the same cash.
            RemittanceAllocation.objects.bulk_create(
                [RemittanceAllocation(claim_id=cid, payment_id=pid, allocated_amount=amount,
                                      allocated_at=allocated_at,
                                      allocation_status=RemittanceAllocation.Status.ALLOCATED)
                 for cid, pid, amount, allocated_at in need_remit],
                batch_size=2000, ignore_conflicts=True)

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"  wrote 'submitted' events        : {len(need_submitted):,}"))
        self.stdout.write(self.style.SUCCESS(f"  wrote 'payment_posted' events   : {len(posted_rows):,}"))
        self.stdout.write(self.style.SUCCESS(f"  wrote RemittanceAllocation rows : {len(need_remit):,}"))

        # --- verify ----------------------------------------------------------------------------
        after_sub = ClaimStatusEvent.objects.filter(claim__in=claims, status_code="submitted").values("claim_id").distinct().count()
        after_remit = RemittanceAllocation.objects.filter(claim__in=claims).values("claim_id").distinct().count()
        alloc_claims = PaymentAllocation.objects.filter(claim__in=claims).values("claim_id").distinct().count()
        self.stdout.write("")
        self.stdout.write("  AFTER:")
        self.stdout.write(f"    submitted-event coverage       : {after_sub:,}/{total:,}  {after_sub / total * 100:.1f}%")
        self.stdout.write(f"    remittance coverage            : {after_remit:,}/{alloc_claims:,} of claims holding a payment allocation")
        self.stdout.write("")
        self.stdout.write(self.style.WARNING("  Recompute and re-warm:"))
        self.stdout.write(self.style.WARNING("    manage.py generate_daily_data --date 2026-07-25"))
        self.stdout.write(self.style.WARNING("    manage.py warm_edns_cache"))

    @staticmethod
    def _cr(value):
        return f"₹{float(value or 0) / 10000000:,.2f}Cr"
