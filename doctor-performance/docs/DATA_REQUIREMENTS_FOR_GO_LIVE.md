# EDNS 360 — Data Requirements for Go-Live
### Doctor Utilization & Credit Realization Platform

| | |
|---|---|
| **Document** | Data Requirements Specification (Source Data Only) |
| **Version** | 1.0 |
| **Status** | For Client / Data-Provider Sign-off |
| **Date** | 29 July 2026 |
| **Prepared for** | Go-Live of Module 1 (Doctor Utilization) & Module 2 (Credit Realization) |
| **Scope of this document** | **What data the business must supply to make the application live.** It does *not* describe database tables, storage design, or internal implementation. |

---

## 1. Purpose

This document defines **the complete set of source data the application needs to go live and to keep running**. It is written for the teams who own the source systems (HIS/EHR, billing, scheduling, revenue-cycle/claims) and for the project manager coordinating the data hand-over.

For every data feed it states:

- **What it is** and **why the platform needs it**
- The **grain** (what one row/record represents)
- The **mandatory** vs **optional** data attributes
- The **identifier and linking keys** that hold the data together
- **Business rules and allowed values** the data must obey
- **How much history** is required and **how often** it must refresh

If a feed listed as *mandatory* is missing or fails its quality rules, the corresponding module **cannot go live**. Feeds marked *optional* degrade specific screens but do not block go-live.

---

## 2. Executive summary — what "go-live ready" means

The platform turns raw operational and financial records into governed KPIs, drill-downs, and RCA for two questions:

- **Module 1 — Doctor Utilization:** Are doctor and clinical capacity being used well? *(Network → Department → Doctor → Payer → Patient)*
- **Module 2 — Credit Realization:** Is billed credit revenue actually being collected? *(Payer → Claim → Payment)*

To answer these, the platform needs **three kinds of data**:

1. **Master / reference data** — the fixed entities everything else hangs off (facilities, departments, specialties, doctors, payers, corporate accounts, patients). *Relatively static.*
2. **Operational transaction data** — what actually happened clinically (sessions, slots, consultations, theatre cases). *Daily.*
3. **Financial / revenue-cycle data** — money owed and money collected (charges, claims, claim status events, payments, allocations). *Daily.*

**Go-live is gated on all mandatory feeds arriving, reconciling to the source system's own totals, and passing the data-quality rules in Section 8.**

---

## 3. Global data standards (apply to every feed)

These are non-negotiable and must be true of **all** data supplied.

| Standard | Requirement |
|---|---|
| **Currency** | All monetary values in **INR**, as absolute base units with 2 decimal places (e.g. `154900.00`). **No** "in lakhs/crores", no thousands separators, no currency symbols. Presentation units (L/Cr) are computed by the app, never supplied. |
| **Timezone** | All dates/times in **Asia/Kolkata (IST)**. Timestamps must be unambiguous (prefer ISO 8601 `YYYY-MM-DDTHH:MM:SS`). Do not mix IST and UTC within a feed. |
| **Date vs datetime** | Where a field is a *date* (e.g. service date, effective date) supply a date. Where it is an *event time* (e.g. captured-at, submitted-at, received-at) supply a full timestamp — the platform's period logic and SLAs depend on the time component. |
| **Encoding & format** | UTF-8. Delivered as **`.csv`, `.xlsx`, or a `.zip`** bundle of CSV/JSON files. One logical feed = one sheet/file, with a header row. |
| **Codes are stable** | Every business identifier (doctor code, claim code, payer code, etc.) must be **stable across deliveries** — the same real-world entity keeps the same code every day. Codes must be **unique** within their feed. |
| **No pre-aggregation** | Supply **transaction-level rows**, not monthly summaries. The platform computes the aggregates. |
| **Completeness over a period** | A daily feed must contain **all** records for its period, not just changed rows, unless an incremental contract is explicitly agreed per feed. |
| **Enumerations** | Status/type fields must use the allowed values listed per feed (Section 5–7). Unknown values are rejected at validation. |

---

## 4. Data domains at a glance

| # | Data feed | Kind | Module(s) | Grain (1 row = ) | Go-live |
|---|---|---|---|---|---|
| M1 | Facilities | Master | 1 & 2 | one hospital/facility | **Mandatory** |
| M2 | Departments | Master | 1 & 2 | one department | **Mandatory** |
| M3 | Specialties | Master | 1 | one clinical specialty | **Mandatory** |
| M4 | Doctors | Master | 1 & 2 | one doctor | **Mandatory** |
| M5 | Payers | Master | 2 | one payer (insurer/TPA/corporate) | **Mandatory** |
| M6 | Corporate Accounts | Master | 2 | one corporate credit customer | Conditional* |
| M7 | Patients | Master | 1 & 2 | one patient (identity + name) | Recommended |
| M8 | Credit Accounts | Master | 2 | one credit limit account | Conditional* |
| M9 | Doctor Contracts | Master | 1 (payout) | one contract version per doctor | Optional |
| O1 | Doctor Sessions (roster/schedule) | Operational | 1 | one scheduled clinic session | **Mandatory** |
| O2 | Appointment Slots | Operational | 1 | one bookable slot | **Mandatory** |
| O3 | OP Consultations | Operational | 1 | one outpatient consultation event | **Mandatory** |
| O4 | OT Sessions | Operational | 1 | one operating-theatre session | Optional |
| O5 | Procedure Cases | Operational | 1 | one surgical/procedure case | Optional |
| F1 | Billing Charges | Financial | 1 & 2 | one charge line | **Mandatory** |
| F2 | Claims | Financial | 2 | one payer claim | **Mandatory** |
| F3 | Claim Status Events | Financial | 2 | one status change on a claim | Recommended |
| F4 | Payments | Financial | 2 | one payment received | **Mandatory** |
| F5 | Payment Allocations | Financial | 2 | one payment-to-claim allocation | **Mandatory** |
| F6 | Remittance Allocations | Financial | 2 | one remittance line | Optional |
| F7 | Doctor Payouts | Financial | 1 (payout) | one payout calculation per doctor/period | Optional |

*\*Conditional: mandatory only if the hospital extends credit to corporate accounts and/or governs collections against approved credit limits. If credit is only insurer/TPA-based, corporate/credit-account feeds are optional.*

> **The minimum viable go-live set** is every row marked **Mandatory** above. Module 1 can go live on the mandatory Master + Operational + Billing Charges feeds. Module 2 additionally needs Claims, Payments, and Payment Allocations.

---

## 5. Master / reference data (required first)

Master data must be loaded **before** any transaction feed, because every transaction links to it by code. A transaction that references a code not present in master data will fail referential-integrity validation.

### M1 — Facilities
- **Why:** top of the location hierarchy; scopes credit accounts and sessions.
- **Grain:** one facility (hospital/site).
- **Mandatory:** Facility **code** (unique, stable), Facility name.
- **Optional:** City, State.

### M2 — Departments
- **Why:** the primary drill level in Module 1 ("Network → Department"); groups doctors, charges, claims.
- **Grain:** one department.
- **Mandatory:** Department **code** (unique, stable), Department name.
- **Optional:** Owning facility code (link to M1).

### M3 — Specialties
- **Why:** clinical grouping for doctors, sessions, and theatre.
- **Grain:** one specialty.
- **Mandatory:** Specialty **code** (unique, stable), Specialty name.

### M4 — Doctors
- **Why:** the central entity of Module 1 and the attribution key for charges, consultations, claims, and payouts.
- **Grain:** one doctor.
- **Mandatory:** Doctor **code** (unique, stable), Doctor name.
- **Strongly recommended:** Specialty code (M3), Department code (M2), Facility code (M1).
- **Optional:** Active-from / active-to dates (so utilization denominators exclude doctors before they joined or after they left).

### M5 — Payers
- **Why:** the top drill level in Module 2; credit realization, denials, and ageing are all sliced by payer.
- **Grain:** one payer.
- **Mandatory:** Payer **code** (unique, stable), Payer name, **Payer type** — one of `insurer`, `tpa`, `corporate`.
- **Optional:** Approved credit limit amount (INR).

### M6 — Corporate Accounts *(conditional)*
- **Why:** corporate credit customers billed on account, distinct from insurers/TPAs.
- **Grain:** one corporate account.
- **Mandatory (if used):** Account **code**, name.
- **Optional:** Approved credit limit amount (INR).

### M7 — Patients *(recommended)*
- **Why:** without this, every patient-facing card and drill-down title shows a raw code instead of a real name. Not a numbers feed — an **identity/labelling** feed.
- **Grain:** one patient.
- **Mandatory (if supplied):** Patient **identifier** (the same identifier used on consultations, charges, and claims — this is the join key), name.
- **Optional:** Date of birth, gender, city, blood group, default payer code.

### M8 — Credit Accounts *(conditional)*
- **Why:** represents an approved credit limit/relationship for a payer or corporate account at a facility; drives credit-limit governance in Module 2.
- **Grain:** one credit account.
- **Mandatory (if used):** Account **code**, linked payer code **or** corporate account code, facility code.
- **Optional:** Approved limit amount, active-from/to dates, status (`active` / `on_hold` / `closed`).

### M9 — Doctor Contracts *(optional; required only for the payout screen)*
- **Why:** drives doctor payout calculations (fixed fee, revenue share, guarantees).
- **Grain:** one contract version per doctor (versioned by effective date).
- **Mandatory (if used):** Doctor code, **contract type** (`salaried` / `visiting` / `revenue_share` / `hybrid`), effective-from date.
- **Optional:** Effective-to, payout basis, fixed consultation fee, fixed procedure fee, revenue-share %, minimum guarantee amount, any rule parameters.

---

## 6. Operational transaction data (Module 1 — Doctor Utilization)

These feeds describe **clinical capacity and what was done with it**. Utilization is fundamentally *productive time ÷ available time*, so both the **denominator** (planned/available capacity — sessions and slots) and the **numerator** (what actually happened — consultations) must be supplied.

### O1 — Doctor Sessions (roster / schedule)  **Mandatory**
- **Why:** defines **available doctor minutes** — the denominator of doctor utilization. Missing sessions understate capacity and inflate utilization.
- **Grain:** one scheduled clinic session for a doctor.
- **Mandatory:** Session **code** (unique), Doctor code, Facility code, Department code, Specialty code, Scheduled date, Start time, End time.
- **Recommended:** Planned start/end, Actual start/end, Published minutes, Blocked minutes, Status (`published` / `completed` / `cancelled` / `blocked`).
- **Rule:** end must be after start; minutes must reconcile to the start/end span.

### O2 — Appointment Slots  **Mandatory**
- **Why:** the unit of **slot utilization / fill rate**; also the demand-side capacity picture (no-show risk, open slots).
- **Grain:** one bookable slot within a session.
- **Mandatory:** Slot **code** (unique), parent Session code (link to O1), Start time, End time, Duration minutes, **Booking status**.
- **Booking status allowed values:** `open`, `booked`, `completed`, `no_show`, `cancelled`. *(A prior go-live defect came from a feed using a status value the platform didn't expect — please use exactly these values.)*
- **Optional:** Is-bookable flag, is-blocked flag, patient identifier (if the slot is booked).

### O3 — OP Consultations  **Mandatory**
- **Why:** the **numerator** of consultation/doctor utilization (actual productive activity) and the source of **queue-wait** timing.
- **Grain:** one outpatient consultation event.
- **Mandatory:** Consultation **code** (unique), Doctor code, Session code (link to O1), Event/occurred timestamp, Patient identifier, **Status** (`completed` / `cancelled` / `no_show`).
- **Recommended (needed for queue-wait KPI):** Checked-in time, Started time, Completed time, Queue-wait minutes. If check-in/start times are supplied, the platform can derive queue wait; if not, supply queue-wait minutes directly.
- **Optional:** Slot code (link to O2).

### O4 — OT Sessions *(optional)*
- **Why:** operating-theatre capacity for theatre-utilization views.
- **Grain:** one theatre session.
- **Mandatory (if used):** Session code, Room code, Staffed start/end, Staffed minutes, Status (`scheduled` / `completed` / `cancelled`).
- **Optional:** Specialty code.

### O5 — Procedure Cases *(optional)*
- **Why:** theatre throughput and surgeon activity; links inpatient/theatre revenue to a clinical case.
- **Grain:** one procedure/surgical case.
- **Mandatory (if used):** Case code (unique), OT Session code (link to O4), Room code.
- **Optional:** Procedure group, surgeon (doctor code), planned/actual start & end, planned/actual minutes, status.

---

## 7. Financial / revenue-cycle data (Module 2 — Credit Realization)

These feeds describe **money billed and money collected**. The core question — *of what we billed on credit, how much have we realized?* — requires the full chain: **Charge → Claim → Payment → Allocation**. Each link must be supplied; a broken link makes realization uncomputable.

### F1 — Billing Charges  **Mandatory** (used by both modules)
- **Why:** the revenue base. Drives "net billed" everywhere in Module 1 and is the origin of every claim in Module 2. Also drives the **Charge-Capture SLA** KPI.
- **Grain:** one charge line.
- **Mandatory:** Charge **code** (unique), Doctor code, Department code, Service code, **Charge-captured timestamp**, gross amount, net billable amount.
- **Strongly recommended:** Payer code (M5) and/or Corporate account code (M6), Patient identifier, discount amount, package adjustment amount, patient-responsibility amount, payer-responsibility amount, billed timestamp, status (`captured` / `billed` / `reversed`).
- **Encounter fields (required for inpatient/theatre revenue):** **Encounter class** (`opd` / `ip` / `ot` / `daycare`) and **Encounter reference**. Every line of one admission (bed-days, ICU, theatre, implant, pharmacy, professional fees) must share the same encounter reference so an admission can be totalled and claimed as one bill. Without these, only OPD ancillary revenue can be represented.
- **Critical rule:** the **captured timestamp** is the event time that determines which reporting period a charge belongs to — supply the true capture time (charges captured with a lag must not be back-dated to the encounter date, or they will spill across month boundaries).
- **Amount rule:** `net billable = gross − discount − package adjustment`, and `net billable = patient responsibility + payer responsibility`. These must reconcile per row.

### F2 — Claims  **Mandatory**
- **Why:** the unit of credit realization, denials, disallowance, and ageing.
- **Grain:** one claim to a payer.
- **Mandatory:** Claim **code** (unique), Payer code, Service date, **Status**, billed amount.
- **Status allowed values:** `prepared`, `submitted`, `acknowledged`, `queried`, `approved`, `partially_paid`, `paid`, `denied`.
- **Strongly recommended:** Linked charge code (F1), Doctor code, Department code, Submitted timestamp, Due date, submitted amount, approved amount, paid amount, outstanding amount.
- **Denials vs disallowance — keep them in separate fields (a past defect conflated them):**
  - **Denied amount** = value the payer refused outright (an appeals conversation).
  - **Disallowed amount** = contractual reduction on a claim the payer *did* accept — tariff cuts, non-payable line items, package capping (a tariff conversation).
  - **Short-paid amount** = paid less than approved.
  - Supplying the residual as "denied" when it is really disallowance materially misstates the denial rate. Please populate the correct field.
- **Reconciliation rule:** on any claim, `approved + denied + disallowed (+ outstanding)` must reconcile to the submitted/billed amount consistent with the claim's status.

### F3 — Claim Status Events *(recommended)*
- **Why:** the claim lifecycle timeline used for ageing, RCA ("where did this claim stall?"), and funnel analysis.
- **Grain:** one status change on a claim.
- **Mandatory (if used):** Claim code (link to F2), Status code, Event timestamp.
- **Optional:** Reason code, notes.
- **Note:** without this feed, current claim status is still known from F2, but the *history* and stall-point analysis are unavailable.

### F4 — Payments  **Mandatory**
- **Why:** the cash-in side of realization and collection efficiency.
- **Grain:** one payment received.
- **Mandatory:** Payment **code** (unique), **Received timestamp**, amount.
- **Recommended:** Payer code (M5), reference number, status (`received` / `posted` / `reversed`).

### F5 — Payment Allocations  **Mandatory**
- **Why:** connects money received (F4) to the specific claim it settles (F2). Without allocations, the platform knows cash arrived but cannot attribute it to a claim/payer — realization by payer becomes impossible.
- **Grain:** one allocation of a payment to a claim.
- **Mandatory:** Payment code (link to F4), Claim code (link to F2), allocated amount, allocated timestamp.
- **Optional:** Allocation code, invoice reference, allocation status (`allocated` / `partial` / `unallocated`).
- **Rule:** total allocated across a payment must not exceed the payment amount; total allocated against a claim must not exceed its approved/paid amount.

### F6 — Remittance Allocations *(optional)*
- **Why:** remittance-advice-level detail where the payer settles many claims in one remittance.
- **Grain:** one remittance allocation line.
- **Mandatory (if used):** Payment code, Claim code, allocated amount, allocated timestamp.

### F7 — Doctor Payouts *(optional; only for the payout screen)*
- **Why:** doctor compensation calculated from contracts (M9) and realized revenue.
- **Grain:** one payout calculation per doctor per period.
- **Mandatory (if used):** Payout code, Doctor code, period start, calculated amount, status (`calculated` / `validated` / `approved` / `paid` / `rejected`).
- **Note:** the platform can *calculate* payouts from contracts + realized revenue; this feed is only needed if you want to load externally-computed payouts instead.

---

## 8. Data quality requirements (acceptance gate)

Every feed is validated on arrival. These rules are the **acceptance criteria** — a feed that fails a *blocking* rule is rejected and its module does not go live until corrected. (The lessons below reflect real defects caught during the pilot load.)

| # | Dimension | Requirement | Severity |
|---|---|---|---|
| Q1 | **Uniqueness** | Every business code is unique within its feed. Two different real records must not share a code. *(A pilot load hit 60k+ colliding slot codes and 156 duplicate charge ids — genuinely different records sharing a generated code. These must be distinguished at source.)* | **Blocking** |
| Q2 | **Referential integrity** | Every code a transaction references (doctor, department, payer, session, claim, payment, patient…) must exist in the corresponding master/parent feed **in the same delivery**. | **Blocking** |
| Q3 | **Completeness (mandatory fields)** | No nulls/blanks in any field marked *Mandatory* above. | **Blocking** |
| Q4 | **Valid enumerations** | Status/type fields contain only the allowed values listed. *(A pilot bug came from an unexpected booking-status value — utilization read 0% everywhere.)* | **Blocking** |
| Q5 | **Valid JSON** | Any field delivered as JSON (e.g. contract rules) must be valid JSON, not a bare string. *(5 rows of invalid JSON blocked a pilot load.)* | **Blocking** |
| Q6 | **Amount reconciliation** | Charge and claim amount components reconcile per the rules in F1/F2. Monetary values are non-negative unless a reversal/credit, and use INR base units. | **Blocking** |
| Q7 | **Temporal validity** | End ≥ start; captured/submitted/received timestamps are within the delivered period; no future-dated events beyond the as-of date. Event timestamps carry the correct time component (not midnight-defaulted). | **Blocking** |
| Q8 | **Period completeness** | A period's delivery contains *all* records for that period, and totals reconcile to the source system's own control totals (row counts and INR sums) supplied alongside the feed. | **Blocking** |
| Q9 | **Denial/disallowance separation** | Denied vs disallowed vs short-paid are in their correct fields (see F2). | **High** |
| Q10 | **Timezone consistency** | All timestamps in IST; no mixed-zone values within a feed. | **High** |
| Q11 | **Stable codes across deliveries** | A real-world entity keeps the same code every day. | **High** |
| Q12 | **Label coverage** | Patient identifiers on transactions resolve to a name in the Patients feed (else cards show raw codes). | **Medium** |

> **Control totals are part of the deliverable.** Each transactional feed should arrive with the source system's own **row count and total INR** for the period, so the platform can prove it loaded 100% of the data and matches source. This single practice is what let the pilot certify "verified end to end."

---

## 9. History, volume & refresh

### 9.1 Historical backfill (one-time, at go-live)
- **Minimum:** the **current month** for all mandatory feeds (enough to light up every screen for the live month).
- **Recommended:** **≥ 6–7 months** of history for all transactional feeds. Trend, ageing, forecast, and "this month vs prior months" comparisons are only meaningful with history. *(The pilot ran on ~7 months.)*
- History must be supplied at the **same grain and quality** as ongoing feeds — no summarized history.

### 9.2 Ongoing refresh
- **Transactional feeds (O1–O5, F1–F7):** **daily** full-period delivery, ideally overnight, so the morning view is as-of the previous close.
- **Master feeds (M1–M9):** **on change**, and at minimum re-confirmed on each daily cycle so new doctors/payers/departments are present before the transactions that reference them.
- **Ordering:** master data must land **before** the transactions that reference it in the same cycle.

### 9.3 Volume planning (for sizing the hand-over pipeline)
Indicative, for a ~300-bed multi-specialty hospital (~16 departments, tens of doctors):

| Feed | Order of magnitude |
|---|---|
| Billing Charges | ~ millions of rows over a multi-month backfill (largest feed) |
| Appointment Slots / Consultations | hundreds of thousands over the backfill |
| Claims / Payments / Allocations | hundreds of thousands over the backfill |
| Master feeds | tens to low thousands of rows total |

Confirm actuals with source-system owners; the pipeline and delivery windows should be sized to the Billing Charges volume, which dominates.

---

## 10. Delivery & handover

| Item | Requirement |
|---|---|
| **Format** | `.csv`, `.xlsx`, or a `.zip` bundle of CSV/JSON. One feed per file/sheet, header row present, UTF-8. |
| **Naming** | Stable, self-describing file names per feed and per period (e.g. `billing_charges_2026-07.csv`). |
| **Delivery channel** | Agreed secure channel (upload to the platform's operational-data intake, or agreed SFTP/secure drop). |
| **Data dictionary** | Provider supplies a short field-list per feed mapping their source column names to the fields in this document (used to configure field mapping). |
| **Control totals** | Row count + total INR per transactional feed per period (Section 8, Q8). |
| **Source files retained** | Keep the original source extract files. *(In the pilot, data arrived via a direct load that bypassed the file intake, so the original files were unavailable and figures could not be recomputed from source later — avoid this by always delivering through the file feed and retaining the extracts.)* |
| **PII / privacy** | Patient data is limited to what's listed (identity + name + basic demographics). Do not include clinical notes, diagnoses, or free-text medical history — the platform does not need them. Handle per the hospital's data-protection policy. |

---

## 11. Traceability — which data each headline KPI needs

So providers can see *why* each feed matters, this maps the five certified KPIs (and the utilization family) to their required source feeds.

| KPI (module) | What it measures | Required feeds |
|---|---|---|
| **Doctor Utilization %** (M1) | Productive consultation minutes ÷ available doctor minutes | Doctors (M4), Sessions (O1 → available minutes), Consultations (O3 → productive minutes) |
| **Slot / Consultation Utilization %** (M1) | Slots used / consultations attended vs published slots | Sessions (O1), Slots (O2), Consultations (O3) |
| **Avg Queue Wait (min)** (M1) | Patient wait before consultation | Consultations (O3 — check-in/start times or queue-wait minutes) |
| **Charge-Capture SLA %** (M1/M2) | Charges captured on time vs total | Billing Charges (F1 — captured timestamp) |
| **Credit Realization %** (M2) | Cash realized vs credit billed | Charges (F1) → Claims (F2) → Payments (F4) → Allocations (F5) |
| **Collection Efficiency %** (M2) | Collections vs collectable | Claims (F2), Payments (F4), Allocations (F5) |
| **Denial / Short-pay Leakage %** (M2) | Value lost to denials/short-pay | Claims (F2 — denied vs disallowed vs short-paid separated), Status Events (F3) |
| **Ageing** (M2) | How long claims stay outstanding | Claims (F2), Status Events (F3), Allocations (F5) |

> A gap in any feed above **directly disables** the mapped KPI. This is the fastest checklist for "can we go live with Module X?"

---

## 12. Roles & responsibilities (RACI)

| Activity | Source-system owner | Data / integration team | Platform (EDNS) team | Project Manager |
|---|---|---|---|---|
| Provide extracts per this spec | **R/A** | C | I | A |
| Field mapping (source → this spec) | C | **R** | C | A |
| Data-quality validation | C | **R** | **R** | A |
| Control-total reconciliation | **R** | C | **R** | A |
| Sign-off "go-live ready" | C | C | C | **R/A** |

*(R = Responsible, A = Accountable, C = Consulted, I = Informed.)*

---

## 13. Assumptions, risks & open items

**Assumptions**
- All feeds share the same code system across source modules (e.g. the doctor code on a charge is the same code as in the Doctor master).
- Patient identifier is consistent across consultations, charges, and claims (it is the cross-feed patient join key).
- Monetary data is already net of GST/tax at the line where required, or tax handling is agreed before load.

**Risks**
- **Broken links (Charge→Claim→Payment→Allocation):** the single biggest risk to Module 2 — realization cannot be computed if allocations don't tie payments to claims. *Mitigation: F5 is mandatory and reconciled.*
- **Denial/disallowance conflation:** overstates the denial problem and misdirects action. *Mitigation: separate fields, Q9.*
- **Missing source files / summary-only history:** blocks any future recompute or formula change. *Mitigation: deliver via file feed and retain extracts (Section 10).*
- **Unexpected enum values / duplicate codes:** silently zero-out or double-count KPIs. *Mitigation: Q1, Q4 blocking gates.*

**Open items for sign-off**
1. Confirm whether credit is insurer/TPA-only or also corporate — decides whether M6/M8 are mandatory.
2. Confirm history depth for backfill (6 vs 7+ months).
3. Confirm daily delivery window and channel.
4. Confirm the source-column → spec-field data dictionary per feed.
5. Confirm control-total format (counts + INR sums) accompanying each feed.

---

## Appendix A — Go-live readiness checklist

**Module 1 — Doctor Utilization can go live when:**
- [ ] Facilities, Departments, Specialties, Doctors masters loaded and reconciled
- [ ] Doctor Sessions (O1) loaded for the live period + history
- [ ] Appointment Slots (O2) loaded, booking-status values valid
- [ ] OP Consultations (O3) loaded, with timing fields for queue-wait
- [ ] Billing Charges (F1) loaded with correct captured timestamps and encounter fields
- [ ] All Q1–Q8 blocking quality gates passed; control totals match source

**Module 2 — Credit Realization can additionally go live when:**
- [ ] Payers master (M5) loaded; corporate/credit accounts if applicable (M6/M8)
- [ ] Claims (F2) loaded with denied/disallowed/short-paid separated
- [ ] Payments (F4) loaded
- [ ] Payment Allocations (F5) loaded and reconciled to payments and claims
- [ ] Claim Status Events (F3) loaded (recommended, for ageing/RCA)
- [ ] Realization, collection, denial, and ageing KPIs reconcile to source control totals

**Both modules:**
- [ ] Patients (M7) loaded so names (not codes) appear on screens
- [ ] ≥ 6 months history present for trend/ageing/forecast
- [ ] Daily refresh pipeline tested end-to-end
- [ ] Original source extract files retained

---

*End of document.*
