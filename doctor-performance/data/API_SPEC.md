# EDNS 360 — Backend API Specification

**Product:** EDNS 360 — Healthcare Operations Decision Intelligence
**Audience:** Backend engineering team
**Purpose:** This document lists every HTTP endpoint the UI needs to become fully data-driven,
with request parameters and response payloads. The JSON shapes below are **exactly** what the
front-end components already consume today (they are currently served from a static in-memory
dataset). Implement these contracts and the UI integrates with no shape changes.

> Two demo use cases are covered end-to-end:
> **Module 1 — Doctor Revenue & Utilisation** and **Module 2 — Credit Realisation & AR**,
> plus the Control Centre, Objectives & KPIs, Process Explorer, Ask EDNS, Notifications,
> Reports and Data Quality surfaces.

---

## 1. Conventions

| Topic | Convention |
|---|---|
| **Base URL** | `https://<host>/api/v1` |
| **Auth** | `Authorization: Bearer <JWT>` on every request. 401 on missing/expired. |
| **Format** | `Content-Type: application/json; charset=utf-8` for requests and responses. |
| **Errors** | Standard envelope (see below). Non-2xx uses it. |
| **Pagination** | `?page=1&pageSize=25` → response includes `page`, `pageSize`, `total`. |
| **Time range** | `?range=weekly \| monthly \| quarterly \| calendar` (default `monthly`). |
| **Dates** | ISO-8601 (`YYYY-MM-DD`) or month anchors (`YYYY-MM-01`). |
| **Money** | Numeric in the unit named by the field (`*M` = USD millions, `*Cr` = ₹ crore, `*L` = ₹ lakh). |
| **Percent** | Numeric, not string (e.g. `88` = 88 %). |
| **Tenancy** | `X-Facility-Id` header optional; when present scopes results to a facility. |

### 1.1 Error envelope

```json
{
  "error": {
    "code": "NOT_FOUND",
    "message": "Doctor 'a-rao' not found",
    "requestId": "req_01H..."
  }
}
```

`code` ∈ `BAD_REQUEST | UNAUTHORIZED | FORBIDDEN | NOT_FOUND | CONFLICT | RATE_LIMITED | INTERNAL`.

### 1.2 List envelope

```json
{ "items": [ /* … */ ], "page": 1, "pageSize": 25, "total": 214 }
```

---

## 2. Shared object schemas

These recur across many endpoints; individual endpoints reference them by name.

### 2.1 `KpiSummary` (KPI card / tile)

```json
{
  "id": "kpi-12",
  "key": "capacity_utilisation",
  "metric": "Capacity Utilisation",
  "unit": "Percentage",
  "scopeType": "specialty",
  "scopeId": "cardiology",
  "scopeName": "Cardiology",
  "accent": "#2F74D0",
  "direction": "Higher is better",
  "higher": true,
  "value": 88.0,
  "goal": 85,
  "baseline": 80.1,
  "lastMonth": 79.96,
  "attainment": 103.53,
  "status": "MET",
  "fmt": "pct",
  "delta": 0.33,
  "period": "Jul 2026 · monthly",
  "monthly": [80.1, 80.6, 80.0, 79.8, 80.2, 80.1, 79.9, 80.5, 80.6, 79.5, 80.1, 80.3, 79.96, 88.0],
  "monthLabels": ["Jun 25", "Jul 25", "Aug 25", "…", "Jul 26"],
  "monthISO": ["2025-06-01", "2025-07-01", "…", "2026-07-01"]
}
```

| Field | Type | Notes |
|---|---|---|
| `fmt` | `"pct" \| "m" \| "int"` | Display format: percentage / USD-millions / integer. |
| `status` | `"MET" \| "AT RISK" \| "BREACHED"` | Derived: `attainment ≥ 100` MET, `≥ 92` AT RISK, else BREACHED. |
| `attainment` | number | `higher ? value/goal*100 : goal/value*100`. |
| `higher` | boolean | `true` when higher is better. |
| `monthly` | number[] | 14 trailing points ending at the current period (last = `value`). |

### 2.2 `KpiDetail` (KPI detail drawer) — extends `KpiSummary`

```json
{
  "…": "all KpiSummary fields, plus:",
  "rootCause": "The KPI <b>Capacity Utilisation</b> is meeting its goal (88 vs 85); no material root cause.",
  "recommended": { "priority": "low", "text": "If the trend holds, review whether capacity can be re-based upward." },
  "prediction": { "value": 80.62, "ciLow": 79.39, "ciHigh": 81.86, "series": [80.1, 80.3, 80.5, 80.62] },
  "forecast": {
    "monthly":   [ { "label": "Dec-2025", "current": 80.1, "prediction": null, "ci": null },
                   { "label": "Jul-2026", "current": null, "prediction": 80.4, "ci": [79.0, 81.8] } ],
    "quarterly": [ { "label": "Q1", "current": 80.0, "prediction": null, "ci": null } ]
  },
  "contributors": {
    "negative": [ { "label": "Orthopaedics", "value": 81, "goal": 85, "deviationPct": -4.7 } ],
    "positive": [ { "label": "General Medicine", "value": 92, "goal": 85, "deviationPct": 8.2 } ]
  },
  "related": [
    { "scopeName": "Orthopaedics", "value": 81, "goal": 85, "attainment": 95.3,
      "status": "AT RISK", "accent": "#6B5CF0", "higher": true, "fmt": "pct", "unit": "Percentage",
      "monthly": [ /* 14 pts */ ] }
  ]
}
```

* `recommended.priority` ∈ `high | medium | low`.
* `rootCause` may contain inline `<b>` markup.
* `forecast.*[].ci` is a 2-tuple `[low, high]` or `null` for history points; `current`/`prediction`
  are `null` where the series doesn't apply (prediction back-tests the last ~3 history points).
* `contributors` is derived from the per-child `related` list (below-goal = negative/drag,
  at-or-above = positive/boost). The backend may compute and return it, or the UI can derive it.
* `related` = the same metric measured for sibling children ("Same metric · per child").

### 2.3 `Answer` (Ask EDNS six-layer answer)

```json
{
  "id": "cardiology",
  "kind": "specialty",
  "q": "Why is Cardiology slot utilisation down this week?",
  "name": "Cardiology",
  "color": "#DE8A2C",
  "owner": "Schedule owner",
  "value": "~$0.09M recoverable slot value",
  "subtitle": "Six-layer decision intelligence … Operational only, never clinical.",
  "kpis": [ { "v": "88%", "l": "Slot utilisation" }, { "v": "512", "l": "Demand" } ],
  "chart": { "series": [93, 92.4, "…", 88], "goal": 85, "unit": "Percentage" },
  "observe":  "Cardiology slot utilisation is <b>88%</b> …",
  "compare":  "That is <b>4 points below</b> …",
  "explain":  "Primary driver is <b>doctor cancellation</b> …",
  "impact":   "The 48 unused slots represent roughly <b>$0.09M</b> …",
  "predict":  "If the Thursday pattern repeats … <b>~84%</b> …",
  "recommend":"Release the blocked follow-up slots …",
  "actions": [ { "id": "consolidate", "label": "Consolidate sessions", "done": "Session consolidation task created." } ]
}
```

* `kind` ∈ `specialty | doctor | payer | enterprise | global`.
* Layer fields (`observe … recommend`) contain inline HTML markup.
* `chart` renders the Observe-step trend (series values + goal line + unit).
* `actions[]` power the orchestrate buttons; `done` is the confirmation toast text.

### 2.4 `TrendPoint`

```json
{ "period": "2026-07-01", "value": 80.6 }
```

---

## 3. Control Centre

### 3.1 Enterprise health summary
`GET /control-centre/summary`

**Response**
```json
{
  "network": "ExperienceFlow Hospital Network",
  "datasetReady": true,
  "dataset": { "transactions": 150000, "groups": 9, "processes": 126, "facilities": 4, "milestones": 16, "quality": 92.5 },
  "healthCards": [
    { "id": "transactions", "tag": "TX",   "label": "Transactions analysed",        "value": "150,000", "foot": "9 groups · 126 processes",    "trend": "up",   "accent": "#2F74D0" },
    { "id": "sla",          "tag": "SLA",  "label": "SLA compliance",               "value": "38.3%",   "foot": "61.7% breached target",       "trend": "down", "accent": "#DE4C42" },
    { "id": "risk",         "tag": "RISK", "label": "High / critical-risk events",  "value": "6,000",   "foot": "2,400 critical this shift",   "trend": "warn", "accent": "#DE8A2C" },
    { "id": "value",        "tag": "VAL",  "label": "Value at risk",                "value": "$28.5M",  "foot": "$8.4M recoverable near-term", "trend": "up",   "accent": "#0E9F8E" }
  ]
}
```

Each `healthCards[].id` maps to an Ask EDNS answer — see **§9.2**.

### 3.2 Operational group performance
`GET /control-centre/groups` → see **§8.1** (`GET /process-explorer/groups`); the Control Centre reuses it.

### 3.3 Connected revenue journey
`GET /control-centre/journey`  *(also rendered in Module 1 → Executive summary)*

**Response**
```json
{
  "stages": [
    { "name": "Doctor capacity & slots", "value": "62.2%", "unit": "slot fill gap", "stuck": "1,247 unused slots", "severity": "high",   "module": "module1" },
    { "name": "Realisation",             "value": "61.7%", "unit": "collection breach", "stuck": "DSO 52 days",   "severity": "high",   "module": "module2" }
  ]
}
```
`severity` ∈ `high | medium | low`. `module` deep-links to `/doctor-utilisation` or `/credit-realisation`.

---

## 4. Objectives & KPIs

### 4.1 Business objective KPIs
`GET /objectives/kpis?range=monthly`

**Response** — `{ "items": [ KpiSummary, … ] }` where each objective is a `KpiSummary`
(`scopeType: "objective"`, `metric` = objective name e.g. `"Patient Experience"`, `unit: "Index score (0–100)"`, `goal: 80`).

### 4.2 Objective KPI detail
`GET /objectives/kpis/{objectiveId}?range=monthly` → `KpiDetail` (see **§2.2**).

### 4.3 Target cascade
`GET /objectives/cascade`

**Response**
```json
{ "items": [
  { "level": "Business",  "kpi": "Hospital operating score", "target": "≥ 80",  "actual": "71",    "owner": "COO",                "status": "at-risk" },
  { "level": "Function",  "kpi": "Credit realisation %",     "target": "≥ 78%", "actual": "62.5%", "owner": "Revenue-cycle head", "status": "below" }
] }
```
`level` ∈ `Business | Function | Department | Process`; `status` ∈ `met | at-risk | below`.

---

## 5. Module 1 — Doctor Revenue & Utilisation

### 5.1 Executive summary
`GET /module1/executive-summary?range=monthly`

**Response**
```json
{
  "kpis": [
    { "tag": "REV",   "label": "Doctor-attributed revenue", "value": "$10.6M", "foot": "+4.2% vs last period", "trend": "up" },
    { "tag": "CONTR", "label": "Hospital contribution",     "value": "$6.9M",  "foot": "65% retention",        "trend": "up" },
    { "tag": "UTIL",  "label": "Slot utilisation",          "value": "80.4%",  "foot": "1,247 unused slots",   "trend": "warn" },
    { "tag": "LEAK",  "label": "Revenue leakage",           "value": "$0.62M", "foot": "from charge-capture delay", "trend": "down" }
  ],
  "revenueTrend": [ { "label": "Aug 25", "Revenue": 8.6, "Contribution": 5.4, "Payout": 3.1 } ],
  "utilisationMix": [ { "name": "Attended", "value": 80 }, { "name": "No-show", "value": 6 }, { "name": "Unused", "value": 14 } ]
}
```

### 5.2 Specialty intelligence — list
`GET /module1/specialties`

**Response** — `{ "items": [ Specialty, … ] }`
```json
{
  "id": "cardiology", "n": "Cardiology", "color": "#2F74D0", "icon": "heart",
  "demand": 512, "cap": 560, "util": 88, "rev": 2.14, "ns": 8.2,
  "sessions": 42, "doctors": 8, "chargeSla": 91, "dso": 44,
  "status": "efficient",
  "marketGoals": { "util": 85, "rev": 2.0, "ns": 8 },
  "utilSeries": [ /* 14 */ ], "revSeries": [ /* 14 */ ]
}
```
`status` ∈ `efficient | watch | underused`. `icon` is a semantic name (`heart`, `bone`, `stethoscope`, `activity`, `droplet`, `wind`).

### 5.3 Specialty KPIs (KPIs sub-tab)
`GET /module1/specialties/kpis?range=monthly` → `{ "items": [ KpiSummary, … ] }`
(4 metrics × 5 specialties: Capacity Utilisation, No-show Rate, Revenue Realisation, Charge Capture SLA).

### 5.4 Specialty six-layer answer (single-click Ask EDNS)
`GET /module1/specialties/{specialtyId}/answer` → `Answer` (`kind: "specialty"`).

### 5.5 Doctor scorecard — list
`GET /module1/doctors?page=1&pageSize=25`

**Response** — `{ "items": [ Doctor, … ], "total": 214 }`
```json
{
  "id": "a-rao", "n": "Dr A. Rao", "full": "Dr Aarav Rao", "initials": "AR",
  "sp": "Cardiology", "spId": "cardiology", "color": "#2F74D0",
  "sess": 42, "att": 389, "ns": 11, "nsRate": 2.8, "proc": 28,
  "rev": 2.14, "pay": 0.71, "contr": 1.43, "out": 0.31,
  "util": 88, "roomUtil": 89, "otUtil": 57, "startAdherence": 83, "margin": 66.8,
  "facility": "Rama Central", "facilityName": "Rama Healthcare (Main)", "contract": "Minimum guarantee", "exp": 16,
  "status": "efficient",
  "money": { "billedCr": 2.28, "outstandingCr": 0.26, "payoutCr": 0.79, "contribCr": 1.39, "unbilledL": 13, "realisedPct": 90 },
  "utilSeries": [ /* 14 */ ], "contrSeries": [ /* 14 */ ], "outSeries": [ /* 14 */ ]
}
```

### 5.6 Doctor scorecard KPIs (KPIs sub-tab)
`GET /module1/doctors/kpis?range=monthly` → `{ "items": [ KpiSummary, … ] }`
(6 metrics × doctors: Consultation Utilisation, No-show Rate, Session-Start Adherence, Room Utilisation, OT Utilisation, Hospital Contribution).

### 5.7 Doctor detail page
`GET /module1/doctors/{doctorId}`

**Response**
```json
{
  "doctor": { /* Doctor object from §5.5 */ },
  "kpis":   [ /* KpiSummary[] — the 6 detail KPIs for this doctor */ ],
  "processFlow": [
    { "name": "Capacity & slots", "value": "88%", "unit": "utilisation", "status": "ok" },
    { "name": "Charge capture",   "value": "62%", "unit": "SLA breach",  "status": "breach" }
  ]
}
```
`processFlow[].status` ∈ `ok | warn | breach`.

### 5.8 Doctor six-layer answer (single-click Ask EDNS)
`GET /module1/doctors/{doctorId}/answer` → `Answer` (`kind: "doctor"`).

### 5.9 Payer-wise — payers for a doctor
`GET /module1/doctors/{doctorId}/payers`

**Response** — `{ "items": [ Payer, … ] }`
```json
{
  "id": "tpa", "n": "TPA", "icon": "shield", "color": "#2F74D0", "docId": "a-rao",
  "share": 24, "claims": 71, "billed": 0.51,
  "realisedPct": 74.1, "outstanding": 0.15, "denialPct": 4.1, "tat": 38,
  "status": "underused",
  "realisedSeries": [ /* 14 */ ], "outSeries": [ /* 14 */ ]
}
```
`icon` ∈ `wallet | shield | building | landmark | umbrella | globe`. `tat` = payment TAT in days.

### 5.10 Payer KPIs (KPIs sub-tab)
`GET /module1/doctors/{doctorId}/payers/kpis?range=monthly` → `{ "items": [ KpiSummary, … ] }`
(Credit Realisation, Denial Rate, Payment TAT, Payer Outstanding per payer).

### 5.11 Payer six-layer answer (single-click Ask EDNS)
`GET /module1/doctors/{doctorId}/payers/{payerId}/answer` → `Answer` (`kind: "payer"`).

### 5.12 Patients for a payer
`GET /module1/doctors/{doctorId}/payers/{payerId}/patients`

**Response** — `{ "items": [ Patient, … ] }`
```json
{
  "id": "P-80995", "name": "Priya Nair", "initials": "PN", "age": 52, "sex": "F",
  "docId": "a-rao", "payerId": "self-pay", "color": "#0E9F8E",
  "billed": 0.22, "outstanding": 0.16, "visits": 6, "status": "Outstanding", "lastVisit": "2d ago",
  "billedSeries": [ /* 14 */ ]
}
```
`status` ∈ `Realised | Outstanding | In query | Denied`.

### 5.13 Patient KPIs (KPIs sub-tab)
`GET /module1/doctors/{doctorId}/payers/{payerId}/patients/kpis?range=monthly` → `{ "items": [ KpiSummary, … ] }`
(Claim Realisation, Visit Adherence, Outstanding per patient).

### 5.14 Patient journey timeline
`GET /module1/doctors/{doctorId}/payers/{payerId}/patients/{patientId}/journey`

**Response**
```json
{
  "patient": { /* Patient object from §5.12 */ },
  "payer":   { /* Payer object from §5.9 */ },
  "steps": [
    { "stage": "Appointment booked",         "owner": "Front office",   "status": "done",    "time": "Day 1 · 08:40", "note": "Completed within SLA." },
    { "stage": "Charge capture",             "owner": "Billing",        "status": "delayed", "time": "Day 6 · 13:00", "note": "Charge posted in batch — 2-day delay." },
    { "stage": "Payment & reconciliation",   "owner": "AR",             "status": "pending", "time": "Day 9 · 16:20", "note": "Awaiting resubmission outcome." }
  ]
}
```
`steps[].status` ∈ `done | delayed | pending`. Stages are the fixed 10-step operating model
(booked → confirmed → check-in → vitals/triage → consultation → diagnostics/procedure →
charge capture → claim submission → adjudication → payment & reconciliation).

### 5.15 Slot-utilisation heatmap
`GET /module1/heatmap?metric=fill&specialty=All%20specialties&facility=All%20facilities&session=all`

**Query params**

| Param | Values | Notes |
|---|---|---|
| `metric` | `fill \| noshow \| revenue` | Colour scale + value domain differ per metric. |
| `specialty` | specialty name or `All specialties` | |
| `facility` | facility name or `All facilities` | |
| `session` | `all \| opd \| ot \| daycare` | |

**Response**
```json
{
  "metric": "fill",
  "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
  "hours": [8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19],
  "grid": [ [67, 89, 66, 88, 50, 72, 94, 71, 93, 55, 77, 99], "… one array per day" ],
  "max": 100,
  "legend": [ { "color": "#E1F5F1", "label": "Low fill" }, { "color": "#DE4C42", "label": "Over-demand" } ]
}
```
`grid` is `days.length × hours.length` numeric cells. `max` bounds the colour scale.

### 5.16 Appointment & slot — supporting panels
`GET /module1/slots/no-show-risk` → `{ "items": [ { "label": "Cardiology", "value": 8.2 } ] }`
`GET /module1/slots/recommended-actions` → `{ "items": [ { "kind": "recommend", "title": "Consolidate", "text": "Gastroenterology at 69% …" } ] }`

### 5.17 Room & procedure
`GET /module1/rooms` →
```json
{
  "kpis": [ { "tag": "ROOM", "label": "Consultation-room utilisation", "value": "76.8%", "foot": "+2.1%", "trend": "up" } ],
  "processes": [ { "process": "OT Scheduling", "avgCycle": "46m", "target": "40m", "slaBreach": 61.4, "highRisk": 48, "value": "$134k", "rootCause": "Batch-based work queue" } ]
}
```

### 5.18 Consultancy fee & payout
`GET /module1/payout` →
```json
{
  "kpis": [ { "tag": "DUE", "label": "Payout due", "value": "$3.7M", "foot": "42 statements" } ],
  "exceptions": [ { "doctor": "Dr M. Iyer", "exception": "Missing procedure attribution", "value": "$0.11M", "action": "Resolve charge attribution before payout closure" } ]
}
```

### 5.19 RCA & actions (module scope)
`GET /module1/rca` → `{ "items": [ { "cause": "Late approval / dependency", "count": 2240, "detail": "Follow-up and OT slots blocked …", "value": "$0.62M", "severity": "high", "owner": "Operations head" } ] }`

---

## 6. Module 2 — Credit Realisation & AR

### 6.1 Executive credit
`GET /module2/executive` →
```json
{
  "kpis": [
    { "tag": "BILL", "label": "Credit billed",           "value": "$24.0M",  "foot": "12,480 claims" },
    { "tag": "REAL", "label": "Realisation",             "value": "62.5%",   "foot": "target 78%", "trend": "warn" },
    { "tag": "DSO",  "label": "Days sales outstanding",  "value": "52 days", "foot": "+6 vs target", "trend": "down" },
    { "tag": "RISK", "label": "Denial + short-pay",      "value": "$3.4M",   "foot": "$1.9M recoverable", "trend": "down" }
  ],
  "revenueSplit": [ { "label": "Realised", "value": 62, "color": "#0E9F8E" }, { "label": "Outstanding", "value": 24, "color": "#DE8A2C" } ],
  "ageing": [ { "bucket": "Not due", "value": 3.2 }, { "bucket": "180+", "value": 0.6 } ]
}
```

### 6.2 Payer scorecard
`GET /module2/payers` →
```json
{ "items": [
  { "n": "National Insurance", "billed": 5.6, "approved": 4.4, "paid": 3.1, "outstanding": 2.5, "tat": 52, "denial": 8.9, "shortPay": 6.7, "score": 58 }
] }
```

### 6.3 AR ageing
`GET /module2/ageing` → `{ "buckets": [ { "bucket": "1–30", "value": 2.8 } ], "topOverduePayers": [ { "payer": "National Insurance", "outstanding": 2.5 } ] }`

### 6.4 Claim funnel
`GET /module2/funnel` → `{ "stages": [ { "stage": "Billed", "value": 24.0, "count": 12480 }, { "stage": "Reconciled", "value": 11.1, "count": 5640 } ], "biggestLeak": "$3.4M drops between Approved and Paid …" }`

### 6.5 Denial & short-pay
`GET /module2/denials` → `{ "denialByCategory": [ { "label": "Missing document", "value": 28 } ], "shortPayReasons": [ { "label": "Package deduction", "value": 31 } ], "recommendations": [ { "kind": "recommend", "title": "Prevent", "text": "…" } ] }`

### 6.6 Collection workbench
`GET /module2/collection?page=1&pageSize=25` →
```json
{ "items": [
  { "account": "CLM-48213", "payer": "National Insurance", "outstanding": 0.42, "ageDays": 96, "recoveryProb": 61, "nextAction": "Escalate broken commitment", "owner": "R. Menon" }
] }
```

---

## 7. Process Explorer

### 7.1 Groups
`GET /process-explorer/groups` →
```json
{ "items": [
  { "id": 1, "name": "OPD & Ambulatory Care", "nProc": 14, "tx": 16674, "breachPct": 61.8, "high": 665, "valM": 3.12 }
] }
```

### 7.2 Processes (optionally filtered by group)
`GET /process-explorer/processes?group=OPD%20%26%20Ambulatory%20Care&search=queue&page=1&pageSize=50` →
```json
{ "items": [
  { "name": "OPD Queue Management", "group": "OPD & Ambulatory Care", "dept": "Nursing",
    "tx": 1191, "avgCyc": 92.0, "avgTgt": 80.0, "breachPct": 62.2, "high": 47, "valM": 0.356,
    "rca": [ { "cause": "Batch-based work queue", "n": 46 } ], "owner": "K. Patel" }
], "total": 126 }
```

### 7.3 Process detail / Ask EDNS
`GET /process-explorer/processes/{name}/answer` → `Answer` (`kind: "global"`).

---

## 8. KPI detail (generic)

Any KPI card in the app opens the same detail drawer. Prefer a **single canonical endpoint**
so every surface reuses it:

`GET /kpis/{kpiId}?range=monthly` → `KpiDetail` (**§2.2**).

`kpiId` is the stable `KpiSummary.id`. The list endpoints (§4.1, §5.3, §5.6, §5.10, §5.13)
return `KpiSummary`; the detail endpoint returns the richer `KpiDetail` including
`prediction`, `forecast`, `contributors`, `recommended`, `rootCause` and `related`.

Range tabs (Weekly / Monthly / Quarterly / Calendar year) call the same endpoint with
`?range=`. The server returns the `monthly` (or resampled) array and matching labels for
the requested range.

---

## 9. Ask EDNS

### 9.1 Pinned topics / suggestions
`GET /ask/suggestions` →
```json
{ "items": [
  { "q": "Why is Cardiology slot utilisation down this week?", "module": "Module 1 · Utilisation", "icon": "activity" }
] }
```

### 9.2 Ask a question (natural language)
`POST /ask/query`
```json
{ "q": "which payer is delaying our cash the most this month?" }
```
**Response** — `{ "answer": Answer | null }` (see **§2.3**). `null` when nothing matched
(UI shows a grounded fallback). For the pre-built Control Centre health cards, the UI opens an
answer directly by id: `GET /ask/answers/{answerId}` where `answerId` ∈
`transactions | sla | risk | value | cardiology_util | payer_delay | doctor_contrib | claim_stuck | opd_leak | denial_rate`.

### 9.3 Orchestrate an action
`POST /actions`
```json
{ "answerId": "cardiology", "actionId": "consolidate", "owner": "Operations head" }
```
**Response**
```json
{ "id": "act_01H…", "status": "created", "title": "Consolidate sessions", "owner": "Operations head", "sla": "72h", "createdAt": "2026-07-18T09:41:00Z" }
```
The UI shows the returned confirmation as a top-right notification.

---

## 10. Notifications / Alerts

### 10.1 List (bell panel)
`GET /notifications?status=active` →
```json
{ "items": [
  { "id": "n1", "title": "National Insurance — 3 payment commitments broken",
    "detail": "$0.9M aged 90+ days across 14 claims. Escalate before filing deadline.",
    "severity": "high", "module": "Module 2", "time": "2m ago", "createdAt": "2026-07-18T13:44:00Z" }
], "counts": { "total": 7, "high": 3 } }
```
`severity` ∈ `high | med | low`.

### 10.2 Acknowledge / dismiss
`POST /notifications/{id}/ack` → `{ "id": "n1", "status": "acknowledged" }`

---

## 11. Reports & Compliance

### 11.1 Templates
`GET /reports/templates` →
```json
{ "groups": [
  { "category": "Doctor & OPD (Module 1)",
    "templates": [ { "id": "doctor-contribution", "name": "Doctor Contribution & Payout Statement", "formats": ["PDF", "Excel", "PPTX"] } ] }
] }
```

### 11.2 Generate
`POST /reports/generate`
```json
{ "templateId": "doctor-contribution", "format": "PDF", "params": { "period": "2026-07", "facility": "all", "specialty": "cardiology" } }
```
**Response** — `{ "jobId": "rep_01H…", "status": "queued" }`
`GET /reports/jobs/{jobId}` → `{ "jobId": "rep_01H…", "status": "ready", "downloadUrl": "https://…/report.pdf", "expiresAt": "…" }`

---

## 12. Data Quality & Audit

`GET /quality/summary` →
```json
{
  "kpis": [
    { "tag": "DQ",    "label": "Data quality score",         "value": "92.5%", "trend": "up" },
    { "tag": "FEEDS", "label": "Source feeds connected",     "value": "11" },
    { "tag": "GAPS",  "label": "Feeds with gaps",            "value": "3",    "trend": "warn" },
    { "tag": "RBAC",  "label": "Access-controlled entities", "value": "100%" }
  ],
  "completenessByGroup": [ { "label": "OPD & Ambulatory", "value": 94 } ],
  "governance": [ { "kind": "recommend", "title": "Role-based access", "text": "Every surface scoped to role, facility and sensitivity." } ]
}
```

---

## 13. Endpoint index

| # | Method | Path | Purpose |
|---|---|---|---|
| 3.1 | GET | `/control-centre/summary` | Enterprise health cards + dataset meta |
| 3.3 | GET | `/control-centre/journey` | Connected revenue journey |
| 4.1 | GET | `/objectives/kpis` | Business objective KPI cards |
| 4.2 | GET | `/objectives/kpis/{id}` | Objective KPI detail |
| 4.3 | GET | `/objectives/cascade` | Target cascade table |
| 5.1 | GET | `/module1/executive-summary` | Module 1 exec summary |
| 5.2 | GET | `/module1/specialties` | Specialty cards |
| 5.3 | GET | `/module1/specialties/kpis` | Specialty KPI cards |
| 5.4 | GET | `/module1/specialties/{id}/answer` | Specialty six-layer answer |
| 5.5 | GET | `/module1/doctors` | Doctor scorecard cards |
| 5.6 | GET | `/module1/doctors/kpis` | Doctor KPI cards |
| 5.7 | GET | `/module1/doctors/{id}` | Doctor detail page |
| 5.8 | GET | `/module1/doctors/{id}/answer` | Doctor six-layer answer |
| 5.9 | GET | `/module1/doctors/{id}/payers` | Payer cards |
| 5.10 | GET | `/module1/doctors/{id}/payers/kpis` | Payer KPI cards |
| 5.11 | GET | `/module1/doctors/{id}/payers/{pid}/answer` | Payer six-layer answer |
| 5.12 | GET | `/module1/doctors/{id}/payers/{pid}/patients` | Patient cards |
| 5.13 | GET | `/module1/doctors/{id}/payers/{pid}/patients/kpis` | Patient KPI cards |
| 5.14 | GET | `/module1/doctors/{id}/payers/{pid}/patients/{ptid}/journey` | Patient journey timeline |
| 5.15 | GET | `/module1/heatmap` | Slot-utilisation heatmap (filtered) |
| 5.16 | GET | `/module1/slots/*` | No-show risk / recommended actions |
| 5.17 | GET | `/module1/rooms` | Room & procedure |
| 5.18 | GET | `/module1/payout` | Consultancy fee & payout |
| 5.19 | GET | `/module1/rca` | Module 1 RCA |
| 6.1–6.6 | GET | `/module2/*` | Credit realisation surfaces |
| 7.1 | GET | `/process-explorer/groups` | Groups grid |
| 7.2 | GET | `/process-explorer/processes` | Processes grid |
| 7.3 | GET | `/process-explorer/processes/{name}/answer` | Process answer |
| 8 | GET | `/kpis/{id}` | Canonical KPI detail |
| 9.1 | GET | `/ask/suggestions` | Pinned topics |
| 9.2 | POST | `/ask/query` | NL query → six-layer answer |
| 9.2 | GET | `/ask/answers/{id}` | Answer by id |
| 9.3 | POST | `/actions` | Orchestrate an action |
| 10.1 | GET | `/notifications` | Bell notifications |
| 10.2 | POST | `/notifications/{id}/ack` | Acknowledge |
| 11.1 | GET | `/reports/templates` | Report templates |
| 11.2 | POST | `/reports/generate` | Generate report |
| 12 | GET | `/quality/summary` | Data quality & audit |

---

## 14. Notes for the backend team

1. **Series length.** All `*Series` / `monthly` arrays are **14 trailing points** ending at the
   current period; the final element equals the headline `value`. `monthLabels`/`monthISO` are
   parallel arrays of the same length.
2. **Ranges.** For `?range=weekly|quarterly|calendar`, return the resampled series and labels; the
   UI does not resample. Monthly is the source of truth.
3. **Attainment & status** are derivable from `value`, `goal`, `higher`; returning them
   pre-computed keeps the UI thin and guarantees a single definition.
4. **HTML in text fields.** `observe…recommend`, `rootCause`, and RCA `detail` may contain inline
   `<b>` tags. Keep it to inline emphasis only (no block elements); the UI renders it as HTML.
5. **IDs are stable slugs** (`a-rao`, `cardiology`, `self-pay`, `P-80995`) used directly in URLs.
6. **Operational only.** Every answer/analytic is operational — never clinical. Do not return
   diagnosis, medication or clinical-interpretation content in any field.
7. **Caching.** List endpoints are safe to cache 30–60s; KPI detail 15–30s; notifications are
   near-real-time (no cache / short TTL).
