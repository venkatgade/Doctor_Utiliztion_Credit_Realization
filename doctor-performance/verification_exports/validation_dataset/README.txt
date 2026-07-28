EDNS 360 -- validation dataset
=================================
Run     : run_daily_2026-07-25_065121
Period  : 2026-07-01 to 2026-07-31   (as-of 2026-07-25)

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
  published_slots            slots on the session grid (15-minute slots, never crossing the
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
