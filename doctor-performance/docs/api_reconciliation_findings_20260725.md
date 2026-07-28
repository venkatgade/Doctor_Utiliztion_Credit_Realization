# API Reconciliation Findings — 2026-07-25

> **Update, same day:** per your direction ("we are showing current-month values,
> all monthly values should match their children"), Check 2's defect (Symptom A)
> has been fixed and re-verified live — see "Fix applied" section below. Symptom B
> (`doctor_payers()`) and the systemic enabler (no snapshot parameter) are
> unresolved and still need your call (Open Questions, updated).

Scope: verify that dimensional split APIs sum back to their scalar totals, using
real live data (`performance-web` container, `GenericProjectionService`, not demo).
All arithmetic below uses `Decimal` pulled directly from the DB (`MeasureResult.value`
is a `DecimalField`, `Claim.*_amount` are `DecimalField`s) — no `float` was used in
any comparison reported as PASS or FAIL. Where an intermediate pandas `float64` sum
produced spurious 1e-10-level noise during my own checking, I re-verified with a
pure-Decimal ORM aggregate before drawing a conclusion (see Check 1 note).

No project scaffold was built per your instruction — this is the direct result of
running the checks against the live system.

## Method note — no snapshot parameter exists

Before reading the results: **no endpoint in this API accepts an `as_of` / `period`
/ `snapshot` query parameter** (confirmed by grepping every view in `edns_api/views.py`
for `query_params.get`/`as_of`/`snapshot` — the only place `as_of_date` appears is
at *ingestion* time, `CalculationRunCreateView`, never on a read endpoint). "Current
period" for measure-frame-backed endpoints is silently whatever
`_current_measure_frame()` resolves as "latest published period" at the moment of
the call (`edns_engine/generic_projection.py:207-220`). This matters for every
finding below.

---

## Check 1 — PASS: Module 1 specialty revenue = sum of its doctors' revenue

**Your example, run for real:** does Cardiology's specialty-level revenue equal
the sum of its doctors' revenue?

Verified for **all 16 specialties**, using the exact row-selection the production
code uses (`GenericProjectionService._current_measures('doctor'|'specialty')`,
`edns_engine/generic_projection.py:105-117`) and `Decimal` summation via
`MeasureResult.objects.filter(id__in=...).aggregate(Sum('value'))`:

| Specialty | Specialty total (`net_billed_amount`) | Sum of its doctors | Diff |
|---|---:|---:|---:|
| Cardiology (S002) | 1,152,197.94 | 1,152,197.94 | 0.00 |
| General Medicine (S001) | 1,122,584.11 | 1,122,584.11 | 0.00 |
| Neurology (S003) | 1,147,395.12 | 1,147,395.12 | 0.00 |
| Orthopaedics (S004) | 1,154,713.52 | 1,154,713.52 | 0.00 |
| General Surgery (S005) | 1,166,839.88 | 1,166,839.88 | 0.00 |
| Obstetrics & Gynaecology (S006) | 1,078,845.10 | 1,078,845.10 | 0.00 |
| Paediatrics (S007) | 1,121,629.78 | 1,121,629.78 | 0.00 |
| Oncology (S008) | 1,123,224.97 | 1,123,224.97 | 0.00 |
| Nephrology (S009) | 1,154,821.83 | 1,154,821.83 | 0.00 |
| Urology (S010) | 1,098,056.45 | 1,098,056.45 | 0.00 |
| ENT (S011) | 1,197,557.52 | 1,197,557.52 | 0.00 |
| Ophthalmology (S012) | 874,148.81 | 874,148.81 | 0.00 |
| Dermatology (S013) | 904,575.75 | 904,575.75 | 0.00 |
| Pulmonology (S014) | 924,340.52 | 924,340.52 | 0.00 |
| Gastroenterology (S015) | 844,927.66 | 844,927.66 | 0.00 |
| Emergency Medicine (S016) | 885,641.55 | 885,641.55 | 0.00 |
| **Total (16 specialties / 75 doctors)** | **16,951,500.51** | **16,951,500.51** | **0.00** |

Also checked: **0 doctors with a null/unmapped specialty** (no "Unassigned" bucket
needed — every doctor row in the current-period frame maps to exactly one
specialty). This metric is `additive`, both endpoints read the same
`_current_measure_frame` source at the same "current period," and the join
(`doctor → specialty`) does not fan out.

**Classification: EXPECTED / correctly reconciling.** No action needed. `rev` /
`revM` fields on `/module1/specialties` and `/module1/doctors` are safe to
cross-foot.

*(Note on method: a first pass using pandas' `.sum()` on the frame reported a
1×10⁻¹⁰ "mismatch" on S006 only. That was `float64` summation noise inside my own
check, not a real defect — re-verified with a pure-`Decimal` ORM aggregate above,
which is exact. Flagging this so the same false alarm isn't rediscovered later.)*

---

## Check 2 — SEMANTIC MISMATCH: two unrelated "totals" live under one root cause

Three symptoms, one cause. Ordering by how much they explain, per your triage
convention:

### Root cause

Some endpoints compute their number from `Claim.objects.all()` (or
`.filter(doctor=...)`) directly — the **entire historical claims table, ~122,662
rows spanning ~2 years, no date filter at all**. Others compute from
`_current_measure_frame(...)` — a **single "current period"** slice of the
`MeasureResult` table (in this dataset: just `2026-07-01` / `2026-08-01`, 16 payer
rows). Both are legitimate concepts ("all-time" vs "this month"), but nothing in
the API tells a caller which one it's getting, no parameter lets a caller pin the
same window across two calls, and — critically — **two sibling fields inside a
single JSON response** sometimes come from different windows without saying so.

### Symptom A — `/module2/kpis` + the new `/module2/executive` blocks vs. the pre-existing `/module2/executive.kpis` / `/module2/payers`

| | Source | submitted_amount | paid_amount | row count / window |
|---|---|---:|---:|---|
| `/module2/kpis`, `/module2/executive.agenda/.hospitals` (built this session, `edns_engine/generic_projection.py` `_module2_claim_kpis`) | `Claim.objects.all()` | 389,510,666.86 | 336,328,933.65 | 122,662 claims, ~2 years |
| `/module2/executive.kpis` (pre-existing, `module2_executive()` line ~1745) + `/module2/payers` | `_current_measure_frame("payer")` | 3,192,125.19 | 2,685,520.52 | 16 payer rows, period_start ∈ {2026-07-01, 2026-08-01} |

Same conceptual metric ("credit billed"), same response object family, **122×
apart**. This is exactly why `/module2/kpis`' DSO read as 4.1 days against an
`ar_above_90` of 85.6% in the earlier capture (`docs/edns_api_dump_20260725_full.txt`,
entries [24]/[25]) — the denominator is the full 2-year billing volume, not the
current month's.

**Where this bites you specifically:** the "Credit Realisation" KPI you originally
asked to wire up now disagrees with the payer scorecard on the same page, for the
same underlying data, because I built it against the raw table for speed
(explicitly your choice — "Compute path: live Claim aggregate" — recorded in
memory) without knowing the sibling endpoint used a different window. That
tradeoff is now visible and needs a decision (see Open Questions).

### Symptom B — Module 1 doctor total vs. that doctor's own payer-split drill-down

`doctor_payers()` (`edns_engine/generic_projection.py:1363-1386`, backs
`GET /module1/doctors/{id}/payers`) computes `billed = sum(claim.submitted_amount
for claim in Claim.objects.filter(doctor__code=doctor_id))` — all-time, un-netted.
The doctor's own headline total (`module1_doctors()` / `doctor_detail()`) comes
from `_current_measure_frame("doctor")`'s `net_billed_amount` — current period,
net of discounts.

Example, Dr. Kiran Reddy (`DOC0000002`):

| Source | Value |
|---|---:|
| Doctor list/detail total (`net_billed_amount`, current period) | 234,578.69 |
| Sum of `doctor_payers()` rows (`submitted_amount`, all-time) | 6,959,129.78 |

29.7× apart. If a user opens this doctor's card, sees 234,578.69, then clicks into
"Payers" and mentally cross-foots the payer rows, they will not get back to
234,578.69 — same defect class as Symptom A, different endpoint pair.

### Symptom C — no snapshot pinning anywhere (structural enabler of A and B)

Already stated in the Method note above — repeating here because it's *why* A and
B are possible at all, and because R4-style snapshot pinning is the fix that would
make both symptoms impossible to reintroduce accidentally in the future.

**Classification: SEMANTIC, not a data-integrity bug.** The underlying data is not
wrong in either path — `Claim` rows are not double-counted or dropped in either
query. The defect is that two different, undeclared time windows are being
presented as if they were the same "total."

---

## Fix applied (Symptom A) — verified live, same day

`credit_realisation`, `dso`, `denial_shortpay_leakage`, `collection_efficiency`,
and the per-facility `hospitals` rows now read from the **same current-period
`MeasureResult` frame** `module2_payers()`/`module2_executive()` already use
(`_module2_frame_flow_metrics()`, `edns_engine/generic_projection.py`), instead of
an unscoped `Claim.objects.all()`. `ar_above_90` stays a point-in-time AR balance
(unscoped, matching `module2_ageing()`'s own convention — it isn't a monthly flow
figure, so "current month" doesn't apply to it the same way). `first_pass_acceptance`
is scoped to `submitted_at` within the run's `period_start`/`period_end` (the best
available "this month" cohort — no sibling exists to reconcile it against). Mirrored
in `demo_pipeline.py`.

**Caught during verification, fixed before shipping:** the first version of this
fix reconciled on *scope* but used the wrong *numerator* — `claim_paid_amount`
instead of `allocated_receipt_amount` — which disagreed with
`module2_executive()`'s own "REAL" figure (84.1% vs 76.2% on live data). Corrected
to `allocated_receipt_amount`, matching both the pre-existing `CREDIT_REALISATION_PCT`
`KpiDefinition` formula and `module2_executive()`'s "REAL" tag exactly.

**Verified live** (Decimal-safe, direct frame inspection, `performance-web`
container):

| | Before fix | After fix |
|---|---:|---:|
| `module2_kpis.credit_realisation` | 86.35% (all-time) | **76.23%** |
| `module2_executive.kpis[REAL]` (sibling, unchanged) | 76.2% | 76.2% |
| Match? | No — 10-point gap | **Yes** — 76.23% vs 76.2%, rounding only |

Sum of all 7 relevant columns across every payer-frame row = the frame's own
overall sum, to the cent (`claim_submitted_amount`, `allocated_receipt_amount`,
`claim_denied_amount`, `claim_short_paid_amount`, `outstanding_amount`,
`due_claim_amount`, `due_paid_amount` — all diff = 0.00). `module2_kpis()` and
`_module2_kpi_contributors()` now read from this same frame, so they reconcile by
construction, not by coincidence.

### New finding, surfaced by this fix: facility scope silently drops `allocated_receipt_amount`

Rewiring `hospitals` to the facility-scope frame hit a **pre-existing** gap (not
introduced today — flagged as a risk in this session's very first discovery pass,
now confirmed empirically): the pipeline's facility-scope resolver
(`_add_scopes()`, `edns_engine/generic_pipeline.py`) was only ever wired for
claim-based measures, not `remittance_allocation`-based ones. `allocated_receipt_amount`
is **entirely absent** from the facility-scope frame (`KeyError`, not zero) —
without a guard, this would have silently rendered "0.0%" realisation for every
hospital, indistinguishable from a real (very bad) number.

**Worked around, not fixed:** `_module2_hospitals()` now falls back to
`claim.paid_amount / claim.submitted_amount` (current-period, facility-scoped)
for this one field only, with the gap documented inline. This means **hospital-level
realisation currently uses a different numerator than the overall KPI tile** —
an accepted, labeled exception, not a silent one. Fixing the root cause (wiring
`remittance_allocation` through facility scope in `_add_scopes()`) is a shared
pipeline change affecting every KPI, not scoped to this fix — flagging for your
call, not doing it unprompted.

---

## What I did not have time/scope to check further

- Module 2 `ageing` buckets sum vs. `module2_executive`'s outstanding total (both
  use `_current_measure_frame`/raw `Claim`, likely same-window issue as above —
  not independently verified).
- Cross-footing `module2_denials` pareto vs. its own `stats.denied` total.
- Duplicate/overlap detection (same `claim_id` appearing in two doctors/payers) —
  not attempted; would need a record-level endpoint, which none of these expose
  directly (would have to go straight to `Claim` rows).

I stopped here rather than keep expanding scope, since Check 1 (your literal
example) already came back clean and Check 2 already surfaces one clear,
actionable, evidence-backed defect class rather than a long tail of restatements
of the same root cause.

---

## Update — doctor_payers() fixed + facility-scope gap fixed at the root (same day)

Per "fix doctor_payers to scope by current month too and fix all the gaps you found":

### `doctor_payers()` (Symptom B) — fixed, verified

`edns_engine/generic_projection.py` (real) and `demo_pipeline.py` (demo): scoped
to `submitted_at` within the run's `period_start`/`period_end` (was all-time).
`realisedPct`'s numerator switched from `claim.paid_amount` to
`RemittanceAllocation.allocated_amount` (real pipeline) / `allocated_amount_total`
(demo) — same numerator correction as the Module 2 fix, for the same reason
(matches the established `CREDIT_REALISATION_PCT` definition).

**This does not make "sum of doctor_payers() rows" equal the doctor's own
`net_billed_amount`** even after scoping — flagged in code comments, not hidden.
They're genuinely different source entities (`BillingCharge.net_billable_amount`,
netted, vs `Claim.submitted_amount`, gross-of-claim), a structural difference the
date-scope fix narrows but cannot close. Say the word if you want the doctor
headline total switched to a Claim-based figure instead, for true 1:1 reconciliation.

**New observation from verifying this live, not a bug:** at (doctor × payer ×
current-month) granularity, `realisedPct` reads 0.0% for every payer for a
representative doctor (`DOC0000051`) this month — confirmed correct, not broken:
zero `RemittanceAllocation` rows exist yet for claims submitted this month
(normal payment lag; claims submitted July 2–25 haven't had time to be paid and
reconciled within the same month). This makes `realisedPct` at this granularity
close to uninformative for most of any given month — a product question for you,
not something I've changed.

**Also observed, not fixed:** `billed` on this endpoint displays in Crore, 2
decimal places (`_money_cr`) — the existing convention across this whole API.
At doctor+payer+month granularity the raw values are small enough (₹10K–150K)
that they now display as a flat `"0.0"` for every row. The underlying number is
correct (verified: raw sum ₹145,071.68 for this doctor this month); only the
*display* is too coarse to read at this granularity. Left as-is because changing
units on an existing field risks breaking whatever already assumes Crore there —
flagging for your call, not changing unprompted.

### Facility-scope `allocated_receipt_amount` gap — fixed at the root, not worked around

Root cause confirmed: `edns_engine/generic_pipeline.py`'s `_values_fields()`
`relation_map["claim"]` list (used by every entity with a `claim` FK —
`RemittanceAllocation`, `PaymentAllocation`) never included
`doctor__facility__code`/`doctor__facility__name`, so `_add_scopes()`'s facility
candidate list had no column to match. Added both:

- `_values_fields()`: `relation_map["claim"]` now includes
  `doctor__facility__code`, `doctor__facility__name`.
- `_add_scopes()`: facility candidates now include
  `("claim__doctor__facility__code", "claim__doctor__facility__name")`.

Purely additive (new candidate columns only) — verified it does not change any
existing doctor/specialty/payer/department scope resolution for any entity.

**Verified in isolation before running anything expensive:** called
`GenericOrmRepository().frame_for("remittance_allocation")` directly —
`scope_key__facility` now resolves (`F001`, 110,156 rows), where it was
previously entirely absent.

**Recompute run to actually populate it:** `generate_daily_data` (the same
idempotent command your daily cron already runs) — took 287s this run (vs the
usual ~3.7s), because the pipeline is now actually computing facility-scope
`allocated_receipt_amount`/`payment_tat_days` rows it was silently skipping
before. **Your daily cron job will take longer going forward** — flagging this
operational cost, not hiding it. Confirmed post-recompute: `allocated_receipt_amount`
for facility F001 = 7,856,593.22 (previously: column absent).

`_module2_hospitals()`'s temporary `claim.paid_amount` fallback has been removed
— it now reads `credit_realisation` straight from the (now-complete) facility
frame, the same way `module2_kpis()` reads the payer frame. No more labeled
exception needed for this one.

### `?as_of=<run_id>` — added, verified live (Module 2 only, per your choice)

`edns_api/views.py`: new `projection_service_for_as_of(as_of)` resolves a specific
`CalculationRun` by `run_id` when `?as_of=` is given, falling back to the
pre-existing "latest completed run" behavior when omitted (nothing breaks for
callers that don't pass it). Wired into all 8 `module2/*` views (not
`module1/*`, not the shared `/kpis/{uid}` detail route, not the other ~55
endpoints — scope was explicitly limited to Module 2 for this pass). Every
response now carries a `meta` (or `meta.snapshot`) block: `{runId, periodStart,
periodEnd, asOfDate}`, so a caller can read back which run it got and pin a
follow-up call to the exact same one.

**Verified live:**
- No `as_of` → 200, resolves latest run (`run_daily_2026-07-26_054436`), unchanged behavior.
- `as_of=<that same run_id>` → 200, identical `credit_realisation` value, confirming the pin round-trips correctly.
- `as_of=<an older run_id>` → 200, different `asOfDate` (2026-07-25 vs 2026-07-26) in the response, confirming it actually switches runs rather than ignoring the parameter.
- `as_of=<garbage>` → 404 (via Django's `Http404`, so the body is DRF's generic `{"detail":"Not found."}` — same as every other `Http404` already in this codebase, e.g. `projection_service()` itself; not a new inconsistency).

### Update — extended to Module 1 + `doctor_payers()`, verified live

All 22 `module1/*` views now accept `?as_of=<run_id>` the same way, falling back
to "latest" when omitted: `Module1ExecutiveSummaryView`, `Specialties`,
`SpecialtyKpis`, `SpecialtyAnswer`, `Doctors`, `DoctorKpis`, `DoctorDetail`,
`DoctorAnswer`, `DoctorPayers` (the endpoint behind `doctor_payers()`),
`DoctorPayerKpis`, `DoctorPayerAnswer`, `DoctorPayerPatients`,
`DoctorPayerPatientKpis`, `DoctorPayerPatientJourney`, `Heatmap`, `Slots`,
`NoShowRisk`, `SlotActions`, `Rooms`, `Payout`, `Rca`. Every one now also echoes
`meta`/`meta.snapshot` with `{runId, periodStart, periodEnd, asOfDate}`.

**Data consistency re-verified on the pinned snapshot, not just re-asserted:**
- `doctor_payers()` with `?as_of=<run_id>` → 200, correct snapshot echoed.
- Re-ran Check 1 (specialty revenue = sum of its doctors' revenue) end-to-end
  against this exact pinned run, with pure-`Decimal` ORM aggregation (not
  pandas float-summed): **all 16 specialties, 0 mismatches** — confirms the two
  `generate_daily_data` recomputes and the facility-scope pipeline change did
  not disturb this invariant.
- Re-ran the Module 2 check (`credit_realisation` vs its `REAL` sibling tag,
  `hospitals.realisation`) against the same pinned run: still matches
  (74.87 vs 74.9%, rounding only).

**Not extended:** the ~40 remaining non-module1/module2 endpoints (control-centre,
objectives, process-explorer, kpi library/detail, ask, reports, quality, actions)
still resolve "latest" implicitly. Not touched this pass — say the word if you
want full coverage.

---

## Round 3 — re-verified end-to-end with a pinned snapshot, 2 new gaps found

Per "once again make sure numbers are matched between total and children," re-ran
everything through the real HTTP API (not internal service calls), with a single
`?as_of=<run_id>` pinned across every call in this round.

**Confirmed still clean:** Module 1 specialty-vs-doctor revenue (all 16
specialties, sum-of-75-doctors, 0 mismatches beyond ±0.01 display rounding).
Module 2 `credit_realisation`/`dso` still match their `module2_executive`
siblings on the pinned run.

**New gap found — `module2_ageing` vs `module2_payers.outstanding`, ~105x apart.**
Ageing = ₹5.32Cr (all-time, every claim with a due date regardless of submission
period). `module2_payers`' `outstanding` column = ₹0.05Cr (current-period only,
same frame as the KPI tiles). **Decision (confirmed with you): keep ageing
all-time** — an ageing report has to include old unpaid balances or it isn't
one. Fixed by labeling, not recomputing: `module2_ageing()` now returns
`"scope": "all-time"` + a `scopeNote` explaining it won't match the
current-period `outstanding` shown elsewhere. Same field added to the demo
pipeline's version.

**New gap found and fixed — `module2_denials` vs the RISK tag, ~180x apart.**
`denialByCategory`/`shortPayReasons` were still all-time (never touched by the
earlier fixes). Rescoped to `_module2_current_period_claims()`, same treatment
as `module2_kpis()`/`module2_agenda()`. **Verified live:** ₹3.65Cr → ₹0.07Cr,
now within the same order of magnitude as the RISK tag (₹0.02Cr) rather than
180x off. The remaining ~3.5x gap has the same root cause as the still-open
facility-vs-payer-scope finding below (per-scope-key "latest period" can span
more than one calendar month for some payers; my rescoped query uses a single
fixed `period_start`–`period_end` window) — not a new defect, the same
already-flagged systemic quirk showing up in a second place.

**Re-confirmed, still open:** facility-scope total (₹1.09Cr, period=Jul only)
vs payer-scope total (₹0.32Cr, spans Jul+Aug) for the exact same underlying
claims — quantified precisely this round. Root cause: `_current_measure_frame()`
resolves "latest published period" independently *per scope_key*, so different
scope types (and even different members of the same scope type) can end up
reading different calendar-month windows without anything surfacing that fact.
This is the deepest, most structural finding of the whole exercise — fixing it
properly means either (a) making every scope's "latest period" resolve against
one shared clock instead of per-key independently, or (b) exposing which period
each row actually reflects so callers can filter/reconcile explicitly. Bigger
than a labeling fix or a query rescope — flagging for your call, not attempting
without direction.
