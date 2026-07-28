# EDNS 360 Final Backend Architecture

## 1. Platform Position

EDNS 360 is implemented as a metadata-driven computation platform on Django, DRF, and PostgreSQL-compatible models.

It is not a set of hard-coded KPI APIs.
It is not a dashboard-only backend.
It is a governed ingestion, canonicalization, computation, intelligence, recommendation, action, learning, and projection system.

Two execution modes are implemented:
- Demo mode using `data/EDNS_Hospital_Synthetic_Data.zip`
- Generic upload mode using Excel, CSV, or ZIP uploads

Timezone standard is fixed to `Asia/Kolkata` / Indian Standard Time for application runtime and generic workbook datetime coercion.

All API endpoints require JWT authentication (`rest_framework_simplejwt`) except `health` and the `auth/token`/`auth/token/refresh` endpoints themselves — obtain a token via `POST /api/v1/auth/token` with a Django user's credentials.

## 2. End-to-End Runtime

```mermaid
flowchart LR
    A[UI Upload: Excel / CSV / ZIP] --> B[Upload API]
    B --> C[Upload Batch]
    C --> D[Upload Sheet]
    D --> E[Staged Record]
    E --> F[Row Validation]
    F --> G[Source Mapping]
    G --> H[Canonical Load]
    H --> I[Measure Engine]
    I --> J[KPI Engine]
    J --> K[Signal Engine]
    K --> L[Situation Engine]
    L --> M[RCA]
    M --> N[Forecast / ML Lifecycle]
    N --> O[Recommendation Ranking]
    O --> P[Action Orchestration]
    P --> Q[Action Outcome Learning]
    Q --> R[Agent Orchestration]
    R --> S[Projection APIs]
    S --> T[UI JSON contracts]
```

## 3. Application Structure

```text
config/
doctor_performance/
edns_core/
edns_metadata/
edns_ingestion/
edns_canonical/
edns_engine/
edns_intelligence/
edns_agents/
edns_api/
edns_incremental/
docs/
data/
```

### 3.1 App Responsibilities

- `edns_core`
  - shared base models
  - dataset lineage fields

- `edns_metadata`
  - canonical entity registry
  - canonical field registry
  - entity relationships
  - source objects and source mappings
  - measure definitions and versions
  - KPI definitions and versions

- `edns_ingestion`
  - upload batches
  - upload sheets
  - staged records
  - mapping runs
  - canonical lineage
  - generic Excel / CSV / ZIP parsing
  - schema inference
  - row-level validation
  - metadata-driven mapping and load ordering

- `edns_canonical`
  - facility, department, specialty, doctor, payer
  - doctor contracts
  - doctor sessions and slots
  - consultations and billing charges
  - credit accounts, claims, payments, remittance allocations

- `edns_engine`
  - calculation runs
  - measure results
  - KPI results
  - KPI evidence
  - RCA findings
  - safe formula DSL compiler
  - dependency scheduler
  - demo engine
  - generic ORM-backed computation engine
  - generic projection service

- `edns_intelligence`
  - signals and situations
  - forecast model definitions, runs, results
  - recommendations and actions
  - ML lifecycle services

- `edns_agents`
  - agent definitions, skills, runs, artifacts
  - action outcome learning memory
  - local knowledge-agent orchestration

- `edns_api`
  - DRF endpoints (JWT-authenticated; `health`/`token` endpoints are the only open routes)
  - orchestration endpoints
  - analytical projection endpoints
  - action feedback endpoints
  - report/notification endpoints
  - recalculation task status endpoint

- `edns_incremental`
  - row-hash index and change records (INSERT/UPDATE/DELETE/UNCHANGED)
  - generic dependency graph (field → measure → KPI → signal → situation → forecast model → recommendation)
  - period-propagation rules (cohort-period reopening)
  - impact assessments and recalculation tasks
  - result-invalidation audit trail
  - the incremental computation engine and selective-invalidation service

## 4. Metadata Layer

```mermaid
flowchart TD
    A[source_system] --> B[source_object]
    B --> C[source_field_mapping]
    D[canonical_entity_definition] --> E[canonical_field_definition]
    D --> F[entity_relationship]
    D --> G[measure_definition]
    G --> H[measure_version]
    D --> I[kpi_definition]
    I --> J[kpi_version]
```

### 4.1 Implemented Metadata Capabilities

- Canonical entity bootstrap from current canonical Django models
- Canonical field bootstrap with aliases
- Source-object registration per uploaded sheet/file
- Source-field mapping persistence
- Auto-inferred mappings from aliases and sheet structure
- Versioned measure metadata
- Versioned KPI metadata
- Dependency-aware formula execution order

## 5. Ingestion and Validation

### 5.1 Supported Inputs

- `.xlsx`
- `.csv`
- `.zip` containing CSV or JSON payloads
- Multiple files in one upload (`POST /uploads/operational-data`, repeated `files` field) --
  every file lands in one `UploadBatch`; same-named sheets/objects across files are
  concatenated (not overwritten), each still reported as a distinct entry in the response's
  `files[]` breakdown (`edns_ingestion/pipeline.py::GenericUploadPipeline.ingest_multi`). Bad
  file type / corrupt workbook now returns `400 {"error": "..."}` instead of an unhandled `500`.

### 5.2 Ingestion Pipeline

```mermaid
sequenceDiagram
    participant UI as UI
    participant API as Upload API
    participant ING as Ingestion Pipeline
    participant META as Metadata Registry
    participant STAGE as Staging Tables

    UI->>API: POST /api/v1/uploads/operational-data
    API->>META: get/create source system
    API->>ING: parse file
    ING->>STAGE: create upload_batch
    ING->>STAGE: create upload_sheet
    ING->>STAGE: create staged_record rows
    ING->>ING: infer schema
    ING->>ING: validate rows
    ING-->>API: validated upload summary
```

### 5.3 Validation Rules Implemented

- required field checks from mapping metadata
- data-type coercion checks
- sheet-level schema snapshot generation
- valid / invalid row status tracking
- rejected-row persistence in `staged_record.validation_errors`

### 5.4 IST Normalization

- Generic upload datetimes are coerced to aware datetimes in `Asia/Kolkata`
- Month bucketing normalizes timezone before period aggregation
- Application runtime timezone is `Asia/Kolkata`

## 6. Canonical Loading

### 6.1 Dependency-Ordered Load

Canonical entities are loaded in dependency order to resolve foreign keys safely.

Implemented load order:
- facility
- department
- specialty
- payer
- corporate_account
- doctor
- doctor_contract
- doctor_session
- appointment_slot
- op_consultation
- billing_charge
- credit_account
- claim
- claim_status_event
- payment
- remittance_allocation

### 6.2 Evidence Lineage

Each canonical load creates lineage records:
- upload batch
- staged record
- canonical entity
- canonical record PK
- mapped payload snapshot

This lineage is later reused by KPI evidence and RCA evidence.

## 7. Measure Engine

### 7.1 Measure Metadata

Measures are versioned and linked to canonical base entities.

Examples:
- `available_doctor_minutes`
- `productive_consultation_minutes`
- `net_billed_amount`
- `claim_submitted_amount`
- `allocated_receipt_amount`
- `approved_credit_limit_amount`

### 7.2 Execution Model

The generic engine:
- reads active `MeasureVersion`
- parses expression DSL
- resolves dependencies
- evaluates row-level expressions safely
- aggregates by scope and month
- persists `MeasureResult`

## 8. Formula DSL and KPI Engine

### 8.1 Safe DSL

Implemented operators include:
- `ref`
- `literal`
- `add`
- `subtract`
- `multiply`
- `divide`
- `safe_divide`
- `coalesce`
- `nullif`
- `round`
- `min`
- `max`
- `abs`
- `negate`
- comparisons: `gt`, `gte`, `lt`, `lte`, `eq`, `neq`

### 8.2 Compiler Outputs

For each expression, the system can:
- parse to DSL tree
- evaluate against runtime context
- compile to SQL-like expression text for evidence/lineage
- resolve references
- detect circular dependencies

### 8.3 KPI Execution

The generic engine:
- reads active `KpiVersion`
- schedules KPI dependencies
- merges measure and prior KPI context
- evaluates formulas
- computes goal, attainment, status
- persists `KpiResult`

This is the **full-recompute** path (`ComputationRunService.create_run(mode="full")`), retained unmodified. See §16 for the **incremental** path (`mode="incremental"`, the default), which calls the same measure/KPI methods but scoped to only the affected codes and scope/periods.

## 9. Intelligence Layer

### 9.1 Signal Engine

Implemented:
- deterministic signal detection from configured KPI thresholds
- severity and confidence policies
- persisted signal evidence

### 9.2 Situation Engine

Implemented:
- signal composition by configured situation definitions
- impact roll-up
- confidence roll-up
- evidence linking

### 9.3 RCA

Implemented:
- persisted RCA findings per situation
- linked recommendation payloads
- KPI linkage when available

## 10. Forecast and ML Lifecycle

### 10.1 Forecasting

Implemented lifecycle:
- training
- validation
- artifact persistence
- prediction
- API projection

### 10.2 Current Model Family

Implemented model:
- validated linear trend model

Stored artifact metrics:
- slope
- intercept
- MAE
- RMSE
- train points
- validation points
- trained timestamp

### 10.3 ML Lifecycle Persistence

Model lifecycle is stored in `forecast_model_definition.execution_config`.

## 11. Recommendation Engine and Learning

### 11.1 Recommendation Creation

Recommendations are generated from situations and RCA findings.

### 11.2 Action Creation

Each recommendation can become an owned action with:
- owner role
- due time
- expected recovery
- closure evidence
- status history

### 11.3 Action Outcome Learning

Implemented learning loop:
- completed actions are re-read
- recovery ratio is calculated
- cycle time is calculated
- contextual success metrics are recalculated
- memory is persisted into agent skill bindings

Contextual keys include:
- recommendation code
- domain
- scope type
- owner role

Learned outputs include:
- success rate
- average recovery ratio
- average cycle hours
- sample size
- contextual recommendation score multiplier

## 12. Agent Orchestration

### 12.1 Implemented Mode

- `local_knowledge_agent`
  - fully local deterministic runtime
  - uses repository code, database evidence, KPI results, RCA findings, forecasts, and action-learning memory
  - does not depend on external LLM credentials, external inference endpoints, or hosted model calls

### 12.2 Agent Grounding

Agents are grounded on:
- situation evidence
- KPI results
- forecasts
- recommendation learning memory
- action ownership

## 13. Projection Layer

Two projection adapters are implemented:
- demo projection for packaged synthetic zip runtime
- generic projection for workbook/CSV/ZIP uploads

Both drive the same API shapes.

Implemented surfaces:
- architecture
- platform status
- bootstrap (app chrome, navigation, vocabularies, current user via `/me`)
- control centre
- objectives
- module 1 (incl. `/module1/meta`, `/module1/slots`)
- module 2 (incl. `/module2/meta`)
- process explorer
- ask EDNS
- notifications
- reports
- quality summary
- KPI detail
- action feedback

Every list/tab endpoint additionally carries a `meta` object (heading/subheading/columns/tabs/
sections/card hints) alongside its existing data fields — additive, driven by the frontend's
"Master API Spec" (zero-hardcoding) contract; see `docs/EDNS_API_SPEC_FULL.txt` §0.3-0.4 and §13
for the full field-by-field breakdown and what's fully/partially/not implemented against that
spec. `KpiSummary`/`KpiDetail` (§4 there) gained `uid`, a `direction` code (`higher`/`lower`,
replacing a display string), `step`, `ranges` (weekly/monthly/quarterly/calendar), real
`prediction`/`related`/`objSub` fields, and `_current_kpis()` now resolves "current" as the
latest published period per (kpi, scope) across ALL completed runs rather than one run ID —
this is what actually fixed several endpoints going empty (see §14.5 below).

## 14. Current Verification

### 14.1 Demo Runtime

Verified on packaged synthetic source:
- upload registration
- computation run
- signals, situations, RCA, forecasts, recommendations, actions, agent artifacts
- analytical API surface

### 14.2 Generic Runtime

Verified on workbook-driven upload:
- upload validated: `14` rows
- computation completed
- `46` measure results
- `9` KPI results
- `2` signals
- `2` situations
- `9` forecasts
- `2` recommendations
- `2` agent runs
- action creation and action completion feedback
- learned recommendation snapshot updated after completion

### 14.3 Live Deployment (`performance-web`/`performance-nginx`, MySQL at `192.168.1.111`)

The running deployment was previously crash-looping on every request (`ModuleNotFoundError: No module named 'rest_framework_simplejwt'` — its image predated the dependency and auth fixes) and its `performance-tracker` MySQL database had zero tables (never successfully migrated, for the same reason). Rebuilt the image from current `requirements-doctor.txt`, restarted, and confirmed against the real MySQL backend:
- all migrations (including `edns_incremental`) applied cleanly to MySQL
- `GET /api/v1/health/` → `200`
- `GET /api/v1/platform/status` → `401` without a token, `200` with one (previously `500` unconditionally)
- Incremental engine exercised live against MySQL: insert for Payer A, unrelated insert for Payer B (confirmed zero cross-contamination), unchanged re-upload (confirmed zero `MeasureResult`/`KpiResult` rows created), update (confirmed old row → `superseded`, new row `published`, Payer B untouched) — identical behavior to the SQLite test suite.
- CORS enabled (`django-cors-headers`). **Superseded — see §18.12**: the original hardcoded allowlist (`http://localhost:5175`/`http://127.0.0.1:5175` only) silently blocked every other origin with no `Access-Control-Allow-Origin` header on preflight; `CORS_ALLOW_ALL_ORIGINS` now defaults `true` instead.
- Base URL: `http://192.168.1.111:8444` (nginx, proxying to `performance-web:8333`) — **HTTPS added 2026-07-20, see §18.14 below.**

### 14.4 Synthetic Dataset Load and Real-Scale Performance (2026-07-19)

Loaded `data/EDNS_Hospital_Synthetic_Data.zip` live through the demo engine (67,253 records processed): 2,606 measures → 36,490 `MeasureResult` rows, 618 KPIs → 8,658 `KpiResult` rows, 78 signals, 19 situations, 624 forecasts, 19 recommendations, 19 agent runs. Demo mode persists only reference/dimension canonical entities (facility, department, specialty, doctor, doctor_contract, payer, credit_account — 75 doctors, 22 departments, 16 specialties, 2 facilities, 15 payers, 15 credit accounts); transactional facts (claim, billing_charge, op_consultation, doctor_session, payment, remittance_allocation) are computed from in-memory pandas frames and never written to canonical tables at that time. **This has since been fixed — see §14.5.**

500-row incremental-engine benchmark against this same live MySQL instance surfaced a real batch-scale performance bug (see `docs/EDNS_INCREMENTAL_COMPUTATION.md` "Performance" section for full detail): impact analysis was re-deriving the same blast-radius/assessment lookups once per changed row instead of once per distinct scope+period, costing 377.98s for 500 rows in one scope (`taskCount` incorrectly `15000` instead of `30`). Fixed with in-call caching in `ImpactAnalysisService.analyze()`; re-measured at **5.94s** (63× faster), `taskCount` correctly `30`. Full test suite reran clean; live deployment rebuilt and reverified post-fix.

Two sample uploads (`data/sample_uploads/`) verified end-to-end through the real live API: `claim.csv` (10 rows, Credit Realisation) — 6 measures + 10 KPIs, ~11.5s; `doctor_utilisation_sample.zip` (13 rows / 2 sheets, Doctor Utilisation) — 8 measures + 5 KPIs, 66/66 tasks `done`, ~12.4s.

### 14.5 Master API Spec Alignment & Data-Completeness Fixes (2026-07-19)

A pass against the frontend team's "Master API Spec" surfaced that several endpoints were reading from a single "latest completed run" pointer instead of live/current state, and a follow-up self-loop verification pass ("check every endpoint has realistic, non-empty data") surfaced four real, pre-existing bugs in the demo engine -- none caused by earlier work in this document, all present since the demo dataset feature was first built.

**Read-model fix (`GenericProjectionService`, `edns_engine/generic_projection.py`).** KPI cards and intelligence panels (situations, RCA, recommendations, notifications) were scoped to `calculation_run=self.run` -- the single most-recently-completed `CalculationRun`. Incremental runs only recompute the scope/period they actually touch, so a run with zero changes, or a run covering only one scope, made every OTHER scope's KPI cards read empty. Fixed: `_current_kpis()` now resolves "current" as the latest **published** period per `(kpi, scope_type, scope_key)` across every completed run (a correlated subquery on max `period_start`, gated on `lifecycle_state=PUBLISHED`); `_current_situations()`/`_current_recommendations()`/`_current_notifications()`/`_current_rca_findings()` similarly read live state across runs. `latest_run()` also skips completed runs with zero `KpiResult` rows as a backstop. Net effect: any completed run, full or incremental, any scope, is immediately visible platform-wide with no `mode="full"` rebuild step required -- this fully resolves the earlier read-your-writes caveat.

**Bug 1 -- canonical facts never persisted (`DemoComputationEngine`, `edns_engine/demo_pipeline.py`).** As noted in §14.4, `_sync_masters()` deleted `Claim`/`DoctorSession`/`OPConsultation`/`BillingCharge`/`RemittanceAllocation`/`Payment` every run but never rebuilt them -- only the reference/dimension tables got rebuilt. Any endpoint reading those tables directly (doctor revenue/sessions/claims, doctor-payer drilldown, patient journeys, payer-scorecard row detail, ageing, funnel, collection workbench) ran on a handful of leftover manual test rows. Fixed: new `DemoComputationEngine._sync_facts()` persists the real rows via `bulk_create(..., ignore_conflicts=True)`, reusing the same pandas frames (`session_fact()`/`appointment_fact()`/`encounter_fact()`/`charge_fact()`/`claim_fact()`) and FK resolution the KPI computation already trusted.

**Bug 2 -- silent zero via a broken merge key (`DemoAnalyticsRepository._merge_metrics()`).** The real root cause of "every doctor/payer shows zero revenue everywhere, always," independent of bug 1. `_merge_metrics()` joined metric frames on `(period_start, scope_key, scope_label)`, but charge/claim/appointment/encounter-derived metric frames never actually carried the real name as `scope_label` -- only a fallback equal to the raw code, since those frames never merged in a `doctor_name`/`payer_name` column. The label values didn't match, the join silently found no rows, and `.fillna(0)` masked it as "no activity." Fixed: join on `(period_start, scope_key)` only -- the label always comes from the dimension-backed base grid, which was already correct.

**Bug 3 -- duplicate rows from the same pattern (`_sum_metric`/`_avg_metric`/`_weighted_avg_metric`).** Each of these did its own internal label lookup before being fixed too; when a `scope_key` mapped to more than one label value in a given fact frame, that lookup fanned out into duplicate rows per doctor (observed as 4x-duplicated doctors in `current_period_frame`). Fixed by removing the now-unused internal label lookups.

**Bug 4 -- hardcoded notification ID collision (`_generate_notifications()`).** Used `notification_id=f"n{idx}"` against a globally-unique column; any second demo run collided with the first run's `n1..n10` and rolled back the entire compute transaction -- including bug 1's freshly bulk-created fact rows, since everything runs inside one `transaction.atomic()` block. Fixed: `notification_id=f"n-{run.run_id}-{idx}"`.

**Verified live, post-fix** (`run_20260719_103609_72764c`, `mode="full"`, 215.5s): canonical tables -- Doctor 75, Payer 15, DoctorSession 18,361, AppointmentSlot 192,609, OPConsultation 32,390, BillingCharge 52,723, Claim 25,808, Payment 20,144, RemittanceAllocation 20,144; claim financials (whole dataset) -- billed ₹9.34Cr, paid ₹5.76Cr, outstanding ₹3.59Cr, denied ₹2.14Cr; 75/75 doctors now have real linked claims (was 1/75); MeasureResult 109,466, KpiResult 25,971, RcaFinding 53, SituationOccurrence 53, RecommendationInstance 53, SignalOccurrence 230, ForecastResult 1,869, NotificationRecord 30. Full 28-endpoint sweep (bootstrap through quality/ask) -- all HTTP 200, all non-empty, values vary sensibly across doctors/payers (no flat zeros, no duplicated rows).

**Operational note:** the web container bind-mounts source but Daphne does not hot-reload -- `docker exec manage.py shell` checks (fresh Python process, re-imports from disk) can look correct while the actual serving process still runs old bytecode. A container restart is required after any `edns_engine/demo_pipeline.py`/`generic_projection.py` change before it's visible over HTTP. This cost real time mid-fix and is worth remembering for future changes here.

## 15. Incremental / Impact-Based Recomputation

`edns_incremental` app. Scope: the generic (real-upload) engine only, targeting the Doctor Utilisation and Credit Realisation KPI families in phase 1; the impact-analysis framework itself is generic and metadata-driven (no KPI-specific branches).

### 15.1 Pipeline

```mermaid
flowchart LR
    A[Upload] --> B[Change Detection]
    B --> C[Impact Analysis]
    C --> D[Task Generation]
    D --> E[Topological Sort]
    E --> F[Selective Invalidation]
    F --> G[Selective Recompute]
    G --> H[Publish]
```

### 15.2 Change Detection

Wired into `GenericMappingExecutor.execute()` per staged row.
- Business key: the same `COMMON_UNIQUE_FIELDS` convention already used for canonical upsert (`claim_code`, `code`, etc).
- Row hash: `sha256` over a recursively-normalized, key-sorted JSON encoding of the mapped canonical payload.
- Classification against `row_hash_index` (latest hash per entity + business key): no prior row → `insert`; hash differs → `update` (field-by-field diff persisted as `changed_fields`); same hash → `unchanged` (persisted for observability, excluded from impact analysis).
- `delete` is detected only when the upload batch explicitly sets `metadata.reconciliation = true` for that source object — never inferred from a partial upload. Canonical rows are never auto-deleted; only the change is recorded.
- Persisted on `change_record`: `upload_batch`, `canonical_entity`, `source_record_key`, `source_record_hash`, `previous_hash`, `change_type`, `changed_fields`, `canonical_record_pk`, `staged_record`, `detected_at`.

### 15.3 Dependency Graph

Single generic typed-edge table `dependency_edge`: `from_node_type/from_node_key → to_node_type/to_node_key`, where node type is one of `field, measure, kpi, signal, situation, forecast_model, recommendation`. Populated by `DependencyGraphBootstrap` (idempotent, same `get_or_create` pattern as `CanonicalRegistryBootstrap`) walking the same `expression_dsl` / `formula_dsl` / `condition_dsl` / `composition_rule` / `eligibility_rule` sources the full-recompute engine already reads, via the existing `FormulaCompiler.references()`. `ImpactGraph.descendants()` does reverse-BFS blast-radius traversal with a visited-set cycle guard. The pre-existing `kpi_dependency` table is left in place but unused (nothing ever read or wrote it; its edges are version-FK-keyed while DSL refs resolve to codes).

`period_propagation_rule` records which related entity's period must also reopen when an entity changes (e.g. `remittance_allocation → claim`, `claim_status_event → claim`) — used for both cohort-period reopening and scope resolution for entities with no scope FK of their own.

`canonical_field_definition.period_role` tags a field's semantic period meaning (`event/service/submission/payment/cohort/current_as_of`) for observability; the actual period used to scope a recompute is always the changed entity's own `time_field_code` (the exact column the compute engine buckets by), to guarantee alignment with `GenericOrmRepository.frame_for()`.

### 15.4 Impact Analysis and Recalculation Queue

`impact_assessment`: one row per `(definition_type, definition_key, scope_type, scope_key, period_start, period_end)` reached from a change, deduplicated (M2M back to contributing `change_record`s). Scope resolved from the changed record's own FK chain — never a scope-type-wide sweep. Period = the entity's own bucketing field + the current as-of period + any cohort period via `period_propagation_rule`.

`recalculation_task`: idempotent (unique on batch + definition + scope + period), fields `definition_type/definition_key, scope_type/scope_key, period_start/period_end, as_of, reason, priority, status (pending/running/done/failed/skipped), attempts, last_error`, M2M back to the `impact_assessment`(s) that generated it.

### 15.5 Selective Recompute and Invalidation

`IncrementalComputationEngine` reuses `GenericComputationEngine`'s own `_compute_measures` / `_compute_kpis` / `_compute_signals` / `_compute_situations`, now accepting optional code/scope/period restrictions (default `None` = the original unrestricted full scan, unchanged). Only the affected measure/KPI codes are processed at all; only the affected `(scope, period)` groups are aggregated and written. A KPI needing an unrelated sibling measure's value gets it from the last-published `MeasureResult`, not zero.

`measure_result` / `kpi_result` gained `lifecycle_state` (`draft/validated/published/superseded/failed`, default `published`). Recompute-then-invalidate ordering inside one transaction: new rows compute and are marked `published`; only then are the prior `published` rows for the exact same `(code, scope, period)` marked `superseded` (never deleted — audited via `result_invalidation`, pointing at the superseding `calculation_run`). A mid-run failure leaves the previously published state fully intact; the task is marked `failed` with the error, retry-safe (a retry recomputes the same scope/period from scratch — idempotent).

Downstream `signal_occurrence` / `situation_occurrence` / `forecast_result` / `recommendation_instance` don't get the full lifecycle field yet — they accumulate as historical per-run rows (same model the full-recompute engine already uses), scoped by only evaluating the affected signal/situation codes; nothing from a prior run is ever deleted.

### 15.6 Full Recompute Mode

`ComputationRunService.create_run(mode="full")` calls the original `GenericComputationEngine.run()` directly, byte-for-byte unchanged — the explicit path for formula/mapping changes, historical correction, backfill, or an administrator-triggered rebuild. `mode="incremental"` is the default for the generic (non-demo) upload path; the demo/synthetic-dataset engine is untouched either way.

### 15.7 API and Observability

- `POST /api/v1/computation-runs` — `mode: "incremental" | "full"`.
- `GET /api/v1/computation-runs/<run_id>` — unchanged; `executionPlan.incremental` carries the stats (`rowsChanged, measuresAffected, kpisAffected, signalsAffected, situationsAffected, periodsReopened, scopesRecomputed, measureResultsSuperseded, kpiResultsSuperseded, taskCount, executionOrder, retryCount`) when `mode="incremental"` was used — merged into the existing `execution_plan` payload, never overwriting it.
- `GET /api/v1/computation-runs/<run_id>/tasks` — new: per-task status, attempts, last error, reason.
- Celery: `config/celery.py` (standard app factory, imported from `config/__init__.py`); `edns_incremental/tasks.py::run_incremental_recomputation` is a thin `@shared_task` wrapper — the planner itself (`IncrementalComputationEngine.run`) is a plain synchronous function with no Celery dependency, callable directly for tests or synchronous API use.

### 15.8 Measured Performance

500 changed rows in one scope+period: **5.94s** against real MySQL (post-fix; see §14.4 and `docs/EDNS_INCREMENTAL_COMPUTATION.md` for the batch-scale N+1 bug this number replaced — first measurement was 377.98s before the `ImpactAnalysisService.analyze()` caching fix). Cost scales with distinct affected `(scope, period)` pairs × affected definitions, not with row count — 500 rows landing in one scope costs the same as 5 rows in that same scope; 500 rows spread across 50 scopes costs roughly 50× more, because each distinct scope is a genuinely separate aggregate.

### 15.9 Deliberate Phase-1 Limitations

- ~~Projection/API read layer ... not yet rewired to read `lifecycle_state=published` across runs~~ — **fixed, see §14.5.** `_current_kpis()` and friends now resolve "current" across all completed runs, not one `calculation_run` snapshot.
- `productive_consultation_minutes` still maps to `queue_wait_minutes` (wait time, not consultation duration — `op_consultation` has no real duration column); acknowledged pre-existing placeholder, not fixed in this phase.

Full detail, service-by-service, plus a before/after example: §17 below (full text of `docs/EDNS_INCREMENTAL_COMPUTATION.md`, consolidated here).

## 16. Local Agent Position

The backend agent layer is now fully local for the agreed scope.

Current position:
- no external LLM dependency
- no hosted inference requirement
- agent outputs are generated from local evidence, deterministic policy logic, and persisted action-learning memory
- Ask EDNS query routing is performed locally against computed answer candidates

## 17. Incremental Computation — Full Reference (consolidated from `EDNS_INCREMENTAL_COMPUTATION.md`)

> Everything below is the complete, unabridged text of `docs/EDNS_INCREMENTAL_COMPUTATION.md`,
> folded into this document so the whole backend picture — schema, API, and the incremental
> engine's full detail (including the bugs found and fixed) — lives in one place. That standalone
> file is left in place too (unchanged, not deleted) in case anything still links to it directly;
> this copy is the one to keep current going forward.

Scope: the **generic (real-upload) engine** only (`edns_engine/generic_pipeline.py::GenericComputationEngine`). The demo/synthetic-dataset engine is untouched. Phase 1 target KPI families: **Doctor Utilisation** (doctor-scoped) and **Credit Realisation** (payer-scoped) — the impact-analysis framework itself is generic and metadata-driven, not hardcoded to these two.

### 17.1 The problem

The existing engine recomputed the entire canonical dataset on every upload — `GenericOrmRepository.frame_for()` issues `model.objects.all()` with no `WHERE` clause, for every active measure, every run. Verified live earlier in this project: adding 2 claims to a 1-claim dataset changed an existing KPI value from 1000 to 3500 on the very next run, because the whole table was re-aggregated from scratch. Cost grows linearly with total historical data, forever.

### 17.2 The pipeline

```
Upload → change detection → impact analysis → task generation → topological sort
       → selective invalidation → selective recompute → publish
```

1. **Change detection** (`edns_incremental/change_detection.py`) — wired into the existing `GenericMappingExecutor.execute()` per staged row. Business key = the same `COMMON_UNIQUE_FIELDS` convention already used for upsert (`claim_code`, `code`, etc). Hash = `sha256` over a recursively-normalized, key-sorted JSON encoding of the mapped canonical payload. Looked up against `RowHashIndex` (latest hash per entity+key): no row → `insert`; hash differs → `update` (diffed field-by-field for `changed_fields`); same hash → `unchanged` (persisted, excluded downstream). `DELETE` is detected **only** when the upload batch is explicitly flagged `metadata.reconciliation = true` for that source object — inferring deletes from a partial upload is undecidable without that contract, so it's opt-in, never assumed.

2. **Dependency graph** (`edns_incremental/dependency_graph.py`) — a single generic typed-edge table (`DependencyEdge`: `field → measure → kpi → signal → situation → forecast_model → recommendation`), populated by walking the *same* `expression_dsl` / `formula_dsl` / `condition_dsl` / `composition_rule` / `eligibility_rule` sources the engine already reads at runtime, via the existing `FormulaCompiler.references()`. `ImpactGraph.descendants()` does the reverse-BFS blast-radius traversal (the one thing `DependencyScheduler` doesn't expose). The pre-existing `KpiDependency` table is left untouched/unused — nothing ever read or wrote it, and its edges are `KpiVersion`-FK-keyed while DSL refs resolve to codes, which would have forced two incompatible lookup shapes into one graph.

3. **Impact analysis** (`edns_incremental/impact_analysis.py`) — for each changed field, walks the graph outward, then resolves:
   - **Scope**: the changed record's *own* FK chain (doctor/payer/facility/department/specialty) — never a scope-type-wide sweep. Entities with no scope FK of their own (e.g. `RemittanceAllocation`) follow `PeriodPropagationRule` to the related anchor record (`Claim`) and inherit its scope.
   - **Period**: the entity's own `time_field_code` (the exact column the compute engine buckets by — this must match exactly, not an independently-chosen "semantic" period field), plus the **current as-of period** (always included), plus any `PeriodPropagationRule`-linked related entity's period (the cohort-reopening case: a `RemittanceAllocation` change also reopens its `Claim`'s service-month, even if that's months in the past).

4. **Task generation** (`edns_incremental/tasking.py`) — idempotent (`RecalculationTask` unique on batch+definition+scope+period); re-running analysis for the same batch never duplicates tasks.

5. **Selective recompute** (`edns_incremental/engine.py::IncrementalComputationEngine`) — reuses `GenericComputationEngine`'s own `_compute_measures` / `_compute_kpis` / `_compute_signals` / `_compute_situations` methods, now parameterized with optional `measure_codes` / `kpi_codes` / `signal_codes` / `situation_codes` and a `scope_period_filter`. **All default to `None`**, which preserves the exact original full-scan behavior for `GenericComputationEngine`'s own unmodified callers — the full-recompute path (`mode="full"`) is completely untouched code.

   What "selective" actually means here, precisely: only the *affected measure/KPI codes* are processed at all (an upload that only touches Credit Realisation data never touches Doctor Utilisation, or vice versa — proven in tests), and only the *affected `(scope_type, scope_key, period)` groups* are aggregated and written. `frame_for()` still reads the whole entity table for a touched measure's base entity — this is honest about not being a SQL-row-level partition, only a measure/KPI-family and scope/period selection. That selection is still the dominant cost saving for the common case (an upload almost never touches every KPI family and every scope in the system), and it's what determines which result *rows* get computed and published.

   Because a KPI formula can reference several measures and only the changed field's own dependency path is in `measure_codes`, the engine seeds the evaluation context with the last-known **published** value of every measure for the affected scope/periods first, then overlays the freshly recomputed ones — an untouched sibling measure a KPI also needs is never silently treated as zero.

6. **Selective invalidation** (`edns_incremental/engine.py::SelectiveInvalidationService`) — adds `lifecycle_state` (`DRAFT/VALIDATED/PUBLISHED/SUPERSEDED/FAILED`) to `MeasureResult` and `KpiResult` only (the two tables the requirement names). Prior `PUBLISHED` rows for exactly the recomputed `(code, scope, period)` tuples are marked `SUPERSEDED` (never deleted — full history preserved, with a `ResultInvalidation` audit row per superseded result) after the new rows compute successfully; everything else stays `PUBLISHED`, untouched. Recompute-then-invalidate ordering, inside one transaction: a mid-run failure leaves the old published state fully intact.

   Downstream `SignalOccurrence` / `SituationOccurrence` / `ForecastResult` / `RecommendationInstance` do **not** get the full lifecycle field in this phase — they accumulate as historical per-run rows (same as the existing full-recompute model already does), scoped down by only evaluating the affected signal/situation codes. Nothing from a prior run is ever deleted, so a human-reviewed `SituationOccurrence` (`ACKNOWLEDGED`/`RESOLVED`/`DISMISSED`) is never at risk.

7. **Full recompute mode** (req #9) — `ComputationRunService.create_run(..., mode="full")` calls the original `GenericComputationEngine.run()` directly, unchanged. This is the explicit path for formula/mapping changes, historical correction, backfill, or an administrator-triggered rebuild.

8. **Observability** — stats (`rowsChanged`, `measuresAffected`, `kpisAffected`, `periodsReopened`, `scopesRecomputed`, `taskCount`, `measureResultsSuperseded`, `kpiResultsSuperseded`, `executionOrder`, `retryCount`) are merged into `CalculationRun.execution_plan["incremental"]` — merged, not overwritten, since `ComputationRunService` already writes a static payload (`validate_grain`, `phases`, `measure_versions`, `kpi_versions`) into that same field for the full-mode path.

### 17.3 API

- `POST /api/v1/computation-runs` — `mode: "incremental"` (default) or `"full"`.
- `GET /api/v1/computation-runs/<run_id>` — unchanged; `executionPlan` in the response now carries the incremental stats when applicable.
- `GET /api/v1/computation-runs/<run_id>/tasks` — new: per-task status (`PENDING`/`RUNNING`/`DONE`/`FAILED`/`SKIPPED`), attempts, last error, reason.

### 17.4 Celery

`config/celery.py` is a standard Django+Celery app factory, imported from `config/__init__.py`. `edns_incremental/tasks.py::run_incremental_recomputation` is a thin `@shared_task` wrapper around the plain synchronous `IncrementalComputationEngine.run()` — the planner itself has no Celery dependency, so it's directly callable (and is, throughout the test suite) without a broker. `CELERY_BROKER_URL`/`CELERY_RESULT_BACKEND` read from `REDIS_HOST`/`REDIS_PORT` env vars; note `.env`'s existing `CELERY_BROKER_URL=redis://${REDIS_HOST}:${REDIS_PORT}/0` uses shell-style interpolation that Docker Compose's `env_file:` does **not** expand (only the `environment:` key gets that substitution) — `settings.py` detects the literal unexpanded `${` and falls back to building the URL from `REDIS_HOST`/`REDIS_PORT` directly. Worth fixing at the `.env` level too, but that's outside this change.

### 17.5 Known, deliberate phase-1 limitations

- **`productive_consultation_minutes`** is still mapped to `queue_wait_minutes` (wait time, not consultation duration — `OPConsultation` has no real duration column) — a pre-existing placeholder, flagged with a code comment, not silently "fixed" here (that would be a generic start/end-timestamp-diff measure feature, out of this phase's scope).
- **DELETE detection** requires an explicit `reconciliation` flag on the upload; canonical rows themselves are never auto-deleted even when a business key disappears — only detected and recorded.
- ~~**Projection/API read layer** ... not rewired to read `lifecycle_state=PUBLISHED` across runs~~ — **this is now fixed, see 17.6 below.**
- `KpiDependency` (pre-existing table) is left in place, unused, in favor of the new generic `DependencyEdge` graph.

### 17.6 Read-model fix (2026-07-19) — the projection layer now reads across runs

The limitation above ("projection layer reads one specific run as a complete snapshot") was
real and became visible in exactly the way it predicted: an incremental run that only touched
Payer A's scope made every OTHER payer's/doctor's KPI cards read empty, and any run with a
zero-change diff (nothing to recompute) made **every** KPI card empty, because
`GenericProjectionService._current_kpis()` filtered `KpiResult.objects.filter(calculation_run=
self.run)` — literally one run row's ID.

Fixed: `_current_kpis()` now resolves "current" as the latest **published** period per
`(kpi, scope_type, scope_key)` across every completed run — a correlated subquery on max
`period_start`, gated on `lifecycle_state=PUBLISHED`. This is exactly the `lifecycle_state`-based
read model this doc's phase-1 limitations section said was the correct foundation for a future
fix; it's now built. `_current_situations()`/`_current_recommendations()`/
`_current_notifications()`/`_current_rca_findings()` got the equivalent treatment (reading live
state across runs instead of one run ID), and `latest_run()` gained a backstop that skips
completed runs with zero `KpiResult` rows. Net effect: an incremental run's results are visible
platform-wide immediately, with no `mode="full"` rebuild step needed to "refresh" untouched
scopes — they were never invalidated, they just weren't being read correctly.

**Three more bugs found in the same verification pass, all in the demo/synthetic-dataset engine
(`edns_engine/demo_pipeline.py`), NOT the incremental engine itself** — noted here because they
were surfaced by asking the same question this doc's test scenarios ask ("is the data this
engine relies on actually there and correct?"), and because the fourth one (notification ID
collision) rolled back canonical writes inside the same kind of `transaction.atomic()` pattern
this engine also uses for its recompute-then-invalidate step:
1. `DemoComputationEngine._sync_masters()` deleted `Claim`/`DoctorSession`/`OPConsultation`/
   `BillingCharge`/`RemittanceAllocation`/`Payment` every run but never rebuilt them — fixed by
   a new `_sync_facts()` step.
2. `DemoAnalyticsRepository._merge_metrics()` joined on a `scope_label` that never matched the
   real dimension name for charge/claim/appointment/encounter-derived metrics, silently zeroing
   every doctor/payer revenue and claim figure via `.fillna(0)` — fixed by joining on
   `(period_start, scope_key)` only.
3. The same frames' internal label lookups (`_sum_metric`/`_avg_metric`/`_weighted_avg_metric`)
   could fan out into duplicate rows per scope — removed, since `_merge_metrics` never needed
   them.
4. A hardcoded `notification_id=f"n{idx}"` collided across runs and rolled back the entire
   compute transaction on any second run, discarding fix #1's freshly written rows too — fixed
   with a per-run-unique ID.

Full detail and verified post-fix stats: §14.5 above.

### 17.7 Before / after example

**Before** (full recompute, demonstrated live earlier in this project): starting from 1 claim for a payer with `claim_submitted_amount = 1000`, adding 2 more claims for the *same* payer and re-running produced `claim_submitted_amount = 3500` — correct for an aggregate, but achieved by re-reading and re-aggregating the entire `edns_canonical_claim` table (confirmed via captured SQL: `SELECT ... FROM "edns_canonical_claim" ... ORDER BY ...`, zero `WHERE` clause), for every measure and every KPI in the system, regardless of which payer or KPI family the change actually touched.

**After** (this engine, `EngineScopedRecomputeTests` / `PaymentUpdatesOnlyRelatedARKpisTests` in `edns_incremental/tests.py`):

| Scenario | Result |
|---|---|
| Insert claim for Payer A | `claim_submitted_amount`/`GENERIC_REALISATION_PCT`/`GENERIC_OUTSTANDING_PCT` recomputed for Payer A only |
| Insert unrelated claim for Payer B | Payer A's `MeasureResult`/`KpiResult` rows untouched (`lifecycle_state` still `PUBLISHED`, same `updated_at`) — confirmed **zero** rows written for Payer A in Payer B's run |
| Re-upload Payer A's claim unchanged | **Zero** `MeasureResult`/`KpiResult` rows created; `execution_plan["incremental"]["rowsChanged"] == 0` |
| Update Payer A's claim amount | Old Payer A result → `SUPERSEDED` (preserved, not deleted) + new `PUBLISHED` result; Payer B's result still untouched |
| Insert a doctor's appointment (OPConsultation) | Only `GENERIC_DOCTOR_UTIL_PCT` recomputed for that doctor; `GENERIC_REALISATION_PCT` never touched |
| Insert a July remittance allocation against a June claim | Both the July period *and* the June cohort period reopen for that payer; unrelated payers untouched |
| Circular dependency injected into the affected subset | Run fails cleanly, tasks marked `FAILED` with the error recorded, no partial/corrupted published state |
| Force a task to `FAILED`, then retry it | Recomputes from scratch, reaches `DONE`, produces the same correct result |

### 17.8 Tests

`edns_incremental/tests.py` — 20 tests covering change detection, dependency-graph resolution (including cross-KPI-family isolation), impact analysis (cohort reopening + scope isolation), the full engine (scoped recompute, supersession, retry, circular-dependency rejection), and the multi-measure context-merge correctness fix. `edns_api/tests.py` adds 2 more covering the `mode` param end to end through the real API (including the task-status endpoint) and confirming `mode="full"` still exercises the original, unmodified engine. All are run the same way as the rest of this project's test suite: `manage.py test edns_incremental edns_api edns_ingestion edns_engine`.

### 17.9 Performance — measured, against real MySQL, not projected

**A real bug this surfaced: batch-scale N+1 in impact analysis**

First live benchmark (500 new claims, same payer, same month, run against the real deployed MySQL instance) took **377.98s**. `execution_plan.incremental.taskCount` came back as `15000` — a hard signal something was wrong, since the batch only touches one `(payer, period)` pair and 15 downstream definitions × 2 periods = **30** is the correct count.

Root cause (`edns_incremental/impact_analysis.py::ImpactAnalysisService.analyze`): the method looped over every changed row and, for *each one individually*, re-ran the full blast-radius graph traversal (`ImpactGraph.descendants`) and re-issued `ImpactAssessment.objects.get_or_create(...)` for every `(definition, scope, period)` triple — 500 rows × 30 combinations = 15,000 redundant DB round trips, even though only 30 distinct rows ever needed to exist. `get_or_create` correctly *deduplicated the storage* (no duplicate rows landed in the table), but did nothing to stop the **query cost** scaling with row count instead of with distinct-scope-period count — exactly the "avoid row-by-row ORM loops where set-based queries are possible" failure mode this engine exists to prevent, just at a scale (1 row vs. 2-3 rows) too small for the earlier tests to expose it.

Fix: three in-call caches inside `analyze()`:
- `descendants_cache`, keyed by `frozenset(start_nodes)` — the blast radius only depends on *which fields changed*, never on which specific row.
- a per-entity `PeriodPropagationRule` cache (`_MetadataCache`) — the rule set is identical for every row of the same entity.
- an `assessment_cache`, keyed by the exact `(batch, definition_type, definition_key, scope_type, scope_key, period_start, period_end)` tuple — once a row establishes a given tuple, every subsequent row sharing it hits the Python dict, not the database.

M2M linking (`assessment.change_records`) was also batched: one `.add(*change_record_ids)` per distinct assessment instead of one `.add()` call per row per assessment.

Re-measured, identical 500-row scenario, same live MySQL instance: **5.94s**. **63× faster.** `taskCount` correctly `30`. Full 29-test suite reran clean after the fix; live deployment rebuilt and reverified.

**Reference numbers (this deployment, real MySQL at `192.168.1.111`, 2026-07-19)**

| Scenario | Rows | Wall time | Notes |
|---|---|---|---|
| Incremental engine, 1 changed claim | 1 | ~2-3s | dominated by fixed per-call overhead (dependency-graph idempotency check, metadata seeding check), not row count |
| Incremental engine, 500 changed claims, 1 payer/1 month, 8 KPIs affected | 500 | **5.94s** | post-fix; `measuresAffected: 2`, `kpisAffected: 8`, `taskCount: 30` |
| Incremental engine, 500 changed claims (pre-fix bug) | 500 | 377.98s | superseded by the fix above; kept here as the "before" half of the before/after |
| Real API round trip, 10-row `claim.csv` upload + compute | 10 | ~11.5s | includes JWT auth, HTTP, and upload parsing overhead on top of engine time |
| Real API round trip, 13-row 2-sheet `doctor_utilisation_sample.zip` | 13 | ~12.4s | same fixed-overhead dominance as above |

**Extrapolation for "500 records affecting 10 KPIs," in general**: cost is `O(distinct affected (scope, period) pairs × affected definitions)`, not `O(rows)`. 500 rows landing in **one** scope+period (the common single-payer-batch-upload case) cost the same ~6s as landing in a handful of scope+periods would; 500 rows spread across e.g. 50 different payers (50 distinct scopes) would multiply the recompute-and-invalidate work roughly 50×, since each distinct scope is a genuinely separate aggregate that has to be recomputed from its own source rows — that scaling is inherent to what "affected scope" means, not a bug. What the fix eliminated was the *fake* multiplier (row count instead of distinct-tuple count) in the analysis/task-generation phase specifically.

**Sample uploads, verified live (`data/sample_uploads/`)**

| File | Rows | Result |
|---|---|---|
| `claim.csv` (Credit Realisation, payer `PAY001`) | 10 | 6 measures + 10 KPIs computed, run completed ~11.5s |
| `doctor_utilisation_sample.zip` (`doctor_session.csv` + `op_consultation.csv`, doctor `DOC0000001`) | 13 (2 sheets) | 8 measures + 5 KPIs computed, 66/66 tasks `done`, run completed ~12.4s |

Both uploaded and computed through the real `POST /api/v1/uploads/operational-data` → `POST /api/v1/computation-runs` → `GET /api/v1/computation-runs/{runId}/tasks` flow against the live deployment, not just local tests. See `data/sample_uploads/README.md` for the exact commands.

## 18. Full Frontend API Specification (consolidated from `EDNS_API_SPEC_FULL.txt`)

> Everything below is the complete, unabridged text of `docs/EDNS_API_SPEC_FULL.txt` — every
> endpoint, request/response shape, the upload contract (including the multi-file `files` field
> the frontend team requested), the shared `KpiSummary`/`KpiDetail` schema, and the full
> Master-API-Spec alignment writeup with the data-completeness bugs. Folded in here so the whole
> contract lives alongside the schema/engine documentation in one file. The standalone file is
> left in place too (unchanged, not deleted); this copy is the one to keep current going forward.

### 18.0 Status, conventions, authentication

This document reflects the implemented backend contract.

**Runtime modes:** (1) Demo packaged dataset mode. (2) Generic workbook / CSV / ZIP upload mode.

**Timezone:** application timezone `Asia/Kolkata`; generic upload datetimes are normalized to IST.

**Base conventions:** Base URL `/api/v1` · Content type `application/json` · Uploads `multipart/form-data` · Ask EDNS accepts `question` (legacy `q` also accepted) · Agent runtime is fully local (`local_knowledge_agent`), no external LLM dependency required.

**Authentication:** every endpoint below requires a JWT bearer token EXCEPT `GET /api/v1/health/` and the two token endpoints themselves. Obtain a Django user first (`manage.py createsuperuser` or the admin site), then:

**`POST /api/v1/auth/token`** — Request: `{"username": "admin", "password": "..."}` — Response: `{"access": "<jwt access token, ~5 min lifetime by default>", "refresh": "<jwt refresh token>"}`

**`POST /api/v1/auth/token/refresh`** — Request: `{"refresh": "<jwt refresh token>"}` — Response: `{"access": "<new jwt access token>"}`

Send the access token on every other request: `Authorization: Bearer <access token>`. A missing/expired/invalid token returns `{"detail": "Authentication credentials were not provided."}` with HTTP 401.

**`GET /api/v1/me`** — current signed-in user, for topbar chrome (avatar initials, name, role):
```json
{"id": "3", "name": "Anand", "initials": "AN", "email": "anand@experienceflow.ai", "role": "Operations head", "roleKey": "operations_head"}
```
`role`/`roleKey` are derived from `is_superuser` today (`Administrator`/`administrator` vs `Operations head`/`operations_head`) — there is no dedicated role/persona model yet, so every non-superuser account reads as the same generic role.

**`GET /api/v1/bootstrap`** — one call at app start. Serves app chrome: navigation, route subtitles, the live dataset card, the six-layer-answer copy, and every status/severity vocabulary used across the app (see "Meta envelopes and vocabularies" below). `datasetCard`/`app.datasetStatus` populated from the live `control_summary()` dataset counts (falls back to a zeroed, `not-ready` card if no computation run has completed yet, rather than a fake dataset). Fields: `app`, `navigation`, `routeSubtitles`, `datasetCard`, `search`, `askButton`, `uploadButton`, `sixLayerAnswer`, `vocabularies`, `kpiTileLabels`, `kpiDetailLabels`, `chartLabels`, `uploadUI`.

**Meta envelopes and vocabularies:** every list/tab endpoint below additionally returns a `meta` key alongside its existing data fields (heading/subheading/columns/tabs/sections/card hints, per the calling screen) — additive, no existing field removed or renamed. Status/severity fields on entity, patient, journey-step and alert objects are vocabulary *codes* (e.g. `"efficient"`, `"Outstanding"`, `"done"`, `"high"`), not display strings — the frontend resolves `label`/`tone` from `GET /bootstrap` → `vocabularies.*` by code. `KpiSummary.direction` changed in this pass from a literal string (`"Higher is better"`) to the `higher`/`lower` code, resolved the same way via `vocabularies.kpiDirection` — **this is a breaking field-value change** for any client reading `direction` as a display string.

**Full endpoint index** (every route that exists, generated straight from `edns_api/urls.py` + `config/urls.py` — if a route is added there, add it here too so this list never drifts from what's deployed):

| Method | Path | Section |
|---|---|---|
| POST | `/api/v1/auth/token` | §18.0 |
| POST | `/api/v1/auth/token/refresh` | §18.0 |
| GET | `/api/v1/me` | §18.0 |
| GET | `/api/v1/bootstrap` | §18.0 |
| GET | `/api/v1/health/` (no auth) | §18.1 |
| GET | `/api/v1/architecture/` | §18.1 |
| GET | `/api/v1/platform/status` | §18.1 |
| POST | `/api/v1/uploads/operational-data` | §18.1 |
| POST | `/api/v1/computation-runs` | §18.1 |
| GET | `/api/v1/computation-runs/{runId}` | §18.1 |
| GET | `/api/v1/computation-runs/{runId}/tasks` | §18.1 |
| GET | `/api/v1/control-centre/summary` | §18.2 |
| GET | `/api/v1/control-centre/journey` | §18.2 |
| GET | `/api/v1/control-centre/groups` | §18.2 |
| GET | `/api/v1/objectives/kpis` | §18.3 |
| GET | `/api/v1/objectives/kpis/{objectiveId}` | §18.3 |
| GET | `/api/v1/objectives/cascade` | §18.3 |
| GET | `/api/v1/kpis/{kpiId}` | §18.4 |
| GET | `/api/v1/module1/meta` | §18.5 |
| GET | `/api/v1/module1/executive-summary` | §18.5 |
| GET | `/api/v1/module1/specialties` | §18.5 |
| GET | `/api/v1/module1/specialties/kpis` | §18.5 |
| GET | `/api/v1/module1/specialties/{specialtyId}/answer` | §18.5 |
| GET | `/api/v1/module1/doctors?page=&pageSize=` | §18.5 |
| GET | `/api/v1/module1/doctors/kpis` | §18.5 |
| GET | `/api/v1/module1/doctors/{doctorId}` | §18.5 |
| GET | `/api/v1/module1/doctors/{doctorId}/answer` | §18.5 |
| GET | `/api/v1/module1/doctors/{doctorId}/payers` | §18.5 |
| GET | `/api/v1/module1/doctors/{doctorId}/payers/kpis` | §18.5 |
| GET | `/api/v1/module1/doctors/{doctorId}/payers/{payerId}/answer` | §18.5 |
| GET | `/api/v1/module1/doctors/{doctorId}/payers/{payerId}/patients` | §18.5 |
| GET | `/api/v1/module1/doctors/{doctorId}/payers/{payerId}/patients/kpis` | §18.5 |
| GET | `/api/v1/module1/doctors/{doctorId}/payers/{payerId}/patients/{patientId}/kpis` | §18.5 |
| GET | `/api/v1/module1/doctors/{doctorId}/payers/{payerId}/patients/{patientId}/journey` | §18.5 |
| GET | `/api/v1/module1/heatmap?metric=` | §18.5 |
| GET | `/api/v1/module1/slots` | §18.5 |
| GET | `/api/v1/module1/slots/no-show-risk` | §18.5 |
| GET | `/api/v1/module1/slots/recommended-actions` | §18.5 |
| GET | `/api/v1/module1/rooms` | §18.5 |
| GET | `/api/v1/module1/payout` | §18.5 |
| GET | `/api/v1/module1/rca` | §18.5 |
| GET | `/api/v1/module2/meta` | §18.6 |
| GET | `/api/v1/module2/executive` | §18.6 |
| GET | `/api/v1/module2/payers` | §18.6 |
| GET | `/api/v1/module2/ageing` | §18.6 |
| GET | `/api/v1/module2/funnel` | §18.6 |
| GET | `/api/v1/module2/denials` | §18.6 |
| GET | `/api/v1/module2/collection?page=&pageSize=` | §18.6 |
| GET | `/api/v1/process-explorer/groups` | §18.7 |
| GET | `/api/v1/process-explorer/processes?group=&search=&page=&pageSize=` | §18.7 |
| GET | `/api/v1/process-explorer/processes/{name}/answer` | §18.7 |
| GET | `/api/v1/ask/suggestions` | §18.8 |
| POST | `/api/v1/ask/query` | §18.8 |
| GET | `/api/v1/ask/answers/{answerId}` | §18.8 |
| POST | `/api/v1/actions` | §18.9 |
| GET | `/api/v1/actions/{actionId}` | §18.9 |
| PATCH | `/api/v1/actions/{actionId}` | §18.9 |
| GET | `/api/v1/notifications` | §18.10 |
| POST | `/api/v1/notifications/{notificationId}/ack` | §18.10 |
| GET | `/api/v1/reports/templates` | §18.10 |
| POST | `/api/v1/reports/generate` | §18.10 |
| GET | `/api/v1/reports/jobs/{jobId}` | §18.10 |
| GET | `/api/v1/quality/summary` | §18.10 |

Total: 62 routes (2 auth + 60 under `/api/v1/` via `edns_api.urls`). Every route requires a JWT bearer token except `GET /api/v1/health/` and the two auth endpoints.

### 18.1 Platform and orchestration

**`GET /api/v1/health/`** — no auth required. Response: `{"ok": true, "application": "edns_360_backend", "mode": "metadata-driven-computation-platform", "phase": "execution-enabled"}`

**`GET /api/v1/architecture/`** — Response: `{"apps": [...], "postgresql_ready": true, "agentRuntime": {...}, "formula_dsl": {"safeOperators": [...]}, "pipelinePhases": [...], "phaseStatus": {...}}`

**`GET /api/v1/platform/status`** — Response: `{"definitions": {...}, "occurrences": {...}, "latestRun": {...}}`

**`POST /api/v1/uploads/operational-data`** (multipart/form-data). Fields (send ONE of `file` or `files`, not both):
- `sourceSystemCode`: string, optional, defaults to `excel_ui_generic`
- `file`: single Excel/CSV/ZIP file — the original, still-supported single-file path. Optional when `metadata.sourcePath` is used instead.
- `files`: REPEATED file parts (send the same `files` field name once per file, 2..N times) — accepts `.xlsx .xls .xlsm .csv .zip`, any mix. All files land in ONE upload batch/`uploadId`. This is the multi-file path requested by the frontend team; `files` (repeated) was the option implemented, not a differently-named single-list alternative.
- `metadata`: optional JSON payload

Multi-file semantics: every file is parsed independently, then merged into the batch. If two files happen to produce the same sheet/object name (e.g. both are named `claim.csv`, or both contain a sheet called "Claims"), their rows are CONCATENATED, not one overwriting the other — and both still appear as separate entries in the `files[]` breakdown below (matched by position, since filename alone isn't guaranteed unique across the set). Validation runs once, across everything staged from every file together. There is no per-file size limit enforced server-side beyond Django's default request body limits; the client-side 50 MB guard mentioned in the frontend brief is a client policy, not something the server currently caps independently.

Example response, single file (`file` field) — UNCHANGED, no `filesReceived`/`files`/`rejections` keys:
```json
{"uploadId": "upl_20260718_113856_92d82d", "status": "validated", "sheetsReceived": 14, "rowsReceived": 14, "validRows": 14, "rejectedRows": 0}
```

Example response, multi-file (`files` field) — adds `filesReceived`, `files[]`, `rejections[]`:
```json
{
  "uploadId": "upl_20260719_115901_a1b2c3", "status": "validated", "filesReceived": 2,
  "sheetsReceived": 6, "rowsReceived": 4820, "validRows": 4790, "rejectedRows": 30,
  "files": [
    {"name": "doctor_master.xlsx", "sheets": 3, "rows": 2400, "validRows": 2395, "rejectedRows": 5},
    {"name": "claims_june.csv", "sheets": 1, "rows": 2420, "validRows": 2395, "rejectedRows": 25}
  ],
  "rejections": [{"file": "claims_june.csv", "row": 118, "reason": "validation failed"}]
}
```
`rejections[]` is capped at the first 20 rejected rows across the whole batch (not per file) to keep the response bounded on large uploads; `rejectedRows` per file and in aggregate is always the true count regardless of the cap.

`status`: `validated` (all rows staged, proceed) · `rejected` (any row rejected). Errors: `400` bad file type / corrupt workbook (body `{"error": "..."}`) — verified live: an unsupported extension (e.g. `.txt`) returns `400 {"error": "Unsupported upload type: .txt"}`; a truncated/corrupt workbook returns `400` with the underlying parser's message. Both previously raised an unhandled `500` — fixed. No explicit `413` handler is implemented today.

**`POST /api/v1/computation-runs`** — Request: `{"uploadId": "...", "modules": [...], "periodStart": "2026-06-01", "periodEnd": "2026-06-30", "asOfDate": "2026-07-18", "mode": "incremental"}`. `mode` optional, defaults to `"incremental"`. `"full"` runs the original unmodified full-dataset recompute. `mode` only affects the generic (non-demo) upload path — a demo-dataset upload always runs its own full engine regardless of `mode`.

**Sync, not async**: this endpoint runs the computation inline and does not return until it is done — there is no separate queued/running state visible via polling today. `status` in the response is therefore always `"completed"` or `"failed"`, never `"running"`/`"queued"`; `phase`/`progress` are included per the frontend's optional contract but only ever show the two end states (`"projection"`/100 or `"failed"`/100). The 4-step stepper's "Computing" stage should be driven by this call being in flight (a spinner), not by polling a running status.

Example response (compute failed): `{"runId": "...", "status": "failed", "recordsProcessed": 0, "durationMs": 0, "phase": "failed", "progress": 100, "error": "No upload file or source path supplied."}`. Both `mode="full"` and `mode="incremental"` compute failures return this shape (`201` HTTP status — the request itself succeeded, the run failed) rather than an unhandled `500`.

**`GET /api/v1/computation-runs/{runId}`** — same fields as the create response, plus `executionPlan`/`intelligence`/`agents`. `phase` ∈ `queued`·`computing`·`projection`(done)·`failed`. When `mode="incremental"`, `executionPlan.incremental` carries `rowsChanged, measuresAffected, kpisAffected, signalsAffected, situationsAffected, periodsReopened, scopesRecomputed, measureResultsSuperseded, kpiResultsSuperseded, taskCount, tasksSkipped, failures, retryCount, executionOrder`.

**`GET /api/v1/computation-runs/{runId}/tasks`** — per-task status for an incremental run: `{"runId": "...", "tasks": [{"id": "...", "definitionType": "kpi", "definitionKey": "GENERIC_REALISATION_PCT", "scopeType": "payer", "scopeKey": "PAYER_A", "periodStart": "...", "periodEnd": "...", "priority": "medium", "status": "done", "attempts": 0, "lastError": "", "reason": "claim:CLM-A-1 update (submitted_amount)"}], "statusCounts": {"done": 12}}`. `status` ∈ `pending`/`running`/`done`/`failed`/`skipped`.

### 18.2 Control Centre

**`GET /api/v1/control-centre/summary`** — `network`, `datasetReady`, `dataset` (transactions/groups/processes/facilities/milestones/quality), `healthCards[]` (each with `answerId`), `meta.hero`/`meta.sections`. `healthCards[].spark` intentionally NOT sent (no real sub-daily series to back it).

**`GET /api/v1/control-centre/journey`** — `{"stages": [{"id": "upload", "name": "Upload", "status": "done", "value": 14}, ...]}`

**`GET /api/v1/control-centre/groups`** (new) — operational group cards, reusing Process Explorer's group list: `{"items": [{"id": 1, "name": "Doctor & OPD", "nProc": 3, "tx": 18, "txDisplay": "18", "breachPct": 10.0, "high": 21, "valM": 0.49, "status": {"code": "on_track", "label": "On track", "tone": "good"}}]}`. `status` thresholds: `breachPct >= 62` → `breached`, `>= 60` → `at_risk`, else `on_track`.

### 18.3 Objectives

`GET /api/v1/objectives/kpis` → `{"items": [KpiSummary, ...]}` with `meta.sections`. `GET /api/v1/objectives/kpis/{objectiveId}` → single KPI detail. `GET /api/v1/objectives/cascade` → `{"items": [...]}` with `meta.columns` (level/kpi/target/actual/owner/status); `owner`/`level` honestly marked `isEstimated` — no owner/business-hierarchy dimension modeled yet.

### 18.4 Shared KPI schema

**`KpiSummary`** — `_current_kpis()` resolves "current" as the latest **published** period per `(kpi, scope_type, scope_key)` across every completed run, not "whatever the most recent `CalculationRun` happened to touch" (§17.6 above explains why that distinction matters).
```json
{
  "id": "generic_realisation_pct--payer--pay1", "uid": "generic_realisation_pct--payer--pay1",
  "key": "generic_realisation_pct", "metric": "Generic Realisation", "unit": "Percentage",
  "scopeType": "payer", "scopeId": "PAY1", "scopeName": "Alpha Payer", "accent": "#2F74D0",
  "direction": "higher", "higher": true, "value": 89.5, "goal": 80.0, "baseline": 89.5,
  "lastMonth": 89.5, "attainment": 111.88, "status": "MET", "fmt": "pct", "step": 0.5, "delta": 0,
  "period": "Jun 2026 · monthly", "monthly": [89.5, "..."], "monthLabels": ["Jun 26", "..."],
  "monthISO": ["2026-06-01", "..."],
  "ranges": [
    {"key": "weekly", "label": "Weekly", "trend": [{"period": "Now", "value": 89.5}], "isEstimated": true},
    {"key": "monthly", "label": "Monthly", "trend": [{"period": "Jun 26", "value": 89.5}]},
    {"key": "quarterly", "label": "Quarterly", "trend": [{"period": "Q1", "value": 89.5}], "isEstimated": true},
    {"key": "calendar", "label": "Calendar year", "trend": [{"period": "Jun 26", "value": 89.5}], "isEstimated": true}
  ],
  "prediction": {"value": 90.1, "ciLow": 88.7, "ciHigh": 91.5, "series": [90.1]},
  "related": [{"scopeName": "Beta Payer", "value": 82.1, "goal": 80.0, "attainment": 102.6, "status": "MET", "accent": "#2F74D0", "monthly": ["..."], "higher": true, "fmt": "pct", "unit": "Percentage"}],
  "objSub": null
}
```
`uid` duplicates `id`. `direction` is now the `higher`/`lower` code (was a display string). `ranges.weekly`/`quarterly`/`calendar` are honest re-bucketings of the one series actually stored (`monthly`), flagged `isEstimated`. `prediction` is `null` when no `ForecastResult` row exists — never fabricated. `related` capped at 5 same-`key` siblings.

**`GET /api/v1/kpis/{kpiId}`** (`KpiDetail`, rewritten field-for-field to the frontend's contract):
```json
{
  "uid": "...", "name": "Generic Realisation", "unit": "Percentage", "fmt": "pct",
  "nodeLabel": "Alpha Payer", "timeRangeLabel": "monthly", "isHigherBetter": true,
  "value": 89.5, "formattedValue": "89.5%", "goalTarget": 80.0, "pctMet": 111.88, "deltaPct": 0,
  "baselineValue": 89.5, "baselineFormatted": "89.5%", "previousValue": 89.5, "previousFormatted": "89.5%",
  "periodStart": "2026-06-01", "periodEnd": "2026-06-30", "ranges": ["... same shape as KpiSummary.ranges ..."],
  "negativeContributors": [{"label": "Beta Payer", "value": 82.1, "goal": 80.0, "deviationPct": -9.28}],
  "positiveContributors": [{"label": "Gamma Payer", "value": 95.0, "goal": 80.0, "deviationPct": 5.12}],
  "recommendations": [{"title": "High", "detail": "Escalate collections and denial cleanup."}],
  "rootCause": {"summary": "Payment TAT breach on 3 claims.", "drivers": [{"label": "...", "detail": "payer_tat_breach"}]},
  "forecast": {"nextValue": 90.1, "meetsGoal": true, "confidence": null, "note": "...", "series": {"monthly": [...], "quarterly": []}},
  "relatedKpis": [{"label": "Beta Payer", "subLabel": "Generic Realisation · Percentage", "formattedValue": "82.1%", "pctMet": 102.6, "isHigherBetter": true}]
}
```
`negativeContributors`/`positiveContributors` are real siblings split by attainment, not fabricated driver text. `rootCause.summary` is the top linked `RcaFinding.title` for this KPI code if one exists; honestly says so when none is linked. `confidence` is `null` unless `ForecastResult.supporting_features` carries one.

**Objective-tile fallback (bug found and fixed):** `GET /objectives/kpis` items (business-level tiles like `patient_experience`/`cash_realisation`/`operating_score`) hand out flat IDs that don't match the `code--scopeType--scopeKey` uid format every per-scope KPI uses — clicking through to `GET /kpis/{uid}` previously 404'd unconditionally, since `kpi_detail()` throws on the malformed id before ever querying. Fixed: `KpiDetailView` now falls back to `objective_detail()` when `kpi_detail()` returns nothing and the projection service exposes one. Real per-scope KPI ids are unaffected; a genuinely invalid id still correctly 404s.

### 18.5 Module 1 — Doctor Revenue and OP Utilisation

- `GET /module1/meta` (new) — hero copy + tab bar.
- `GET /module1/executive-summary`, `GET /module1/specialties` (+`kpis`), `GET /module1/doctors?page=&pageSize=` (+`kpis`), `GET /module1/doctors/{id}` (+`/answer`, `/payers`, `/payers/{id}/answer`, `/payers/{id}/patients`, `.../patients/{id}/kpis`, `.../patients/{id}/journey`).
- `GET /module1/heatmap` — `grid` is one row per day (6×12); cell values are still a flat placeholder (`60` everywhere, no real per-hour measure wired up); `specialtyOptions`/`facilityOptions` in `meta` ARE real, pulled live from the dataset.
- `GET /module1/slots` (new, combined tab) — `{"meta": {...}, "heatmap": {...}, "noShowRisk": {"max": ..., "threshold": 12, "items": [...]}, "recommendedActions": [...]}`.
- `GET /module1/slots/no-show-risk`, `GET /module1/slots/recommended-actions` (unchanged, standalone).
- `GET /module1/rooms` — `processes` changed from a flat array to `{heading, columns, rows}`.
- `GET /module1/payout` — `exceptions` is `{heading, columns, rows}`; `rows` honestly empty (no payout-exception detection pass wired up).
- `GET /module1/rca` — now `{heading, rightTag, ownerLabel, items: [...]}`.

### 18.6 Module 2 — Credit Utilisation, Realisation and AR

- `GET /module2/meta` (new) — hero copy + tab bar.
- `GET /module2/executive`, `GET /module2/payers`, `GET /module2/ageing`, `GET /module2/funnel`, `GET /module2/denials`, `GET /module2/collection?page=&pageSize=` — each carries a `meta` block (headings/columns) additive to its existing data fields.

### 18.7 Process Explorer

`GET /process-explorer/groups` (items now carry a `status` code, thresholds as in §18.2), `GET /process-explorer/processes?group=&search=&page=&pageSize=`, `GET /process-explorer/processes/{name}/answer`.

### 18.8 Ask EDNS

`GET /ask/suggestions`, `POST /ask/query` (`{"question": "..."}` → `{"answer": SixLayerAnswer}`), `GET /ask/answers/{answerId}` — returns the `SixLayerAnswer` object directly (NOT wrapped in `{"answer": ...}`) for every `answerId` except the literal string `"query"`, which wraps it the same way `POST /ask/query` does. That's a quirk of this endpoint doubling as the generic answer-lookup, not a deliberate frontend contract choice — worth flagging if the unwrapped-vs-wrapped inconsistency ever causes a client-side bug. 404 if no matching answer can be built for that `answerId`.

### 18.9 Actions and recommendation learning

`POST /actions` (`{"answerId", "actionId", "owner"}` → created action + `toast` + `learning` snapshot + `taskContract`), `GET /actions/{actionId}`, `PATCH /actions/{actionId}` (status update → refreshed `learning` snapshot).

### 18.10 Notifications, reports, quality

`GET /notifications` (+`meta`), `POST /notifications/{id}/ack`, `GET /reports/templates` (+`meta`), `POST /reports/generate` (→ `{"jobId", "status": "queued", "toast": {...}}`), `GET /reports/jobs/{jobId}`, `GET /quality/summary` (rewritten to `kpis`(Tile[])/`completeness`/`governance`, computed from the real current upload batch's validation summary + source system count + the real fact that every endpoint requires JWT auth).

### 18.11 Local agent runtime notes

Agent execution uses the local knowledge-agent runtime only; recommendation text is generated from local evidence, KPI state, RCA findings, forecasts, and action-learning memory; Ask EDNS query routing is performed locally across computed answer candidates; no external model credentials or hosted inference endpoints are required.

### 18.12 Frontend multi-file upload contract — backend confirmations

Direct answers to the frontend team's "EDNS 360 — Data Upload & Recompute API" checklist, all verified live against the real deployment (`http://192.168.1.111:8444`):

- **Multi-file upload**: implemented. Field name is `files` (repeated), as preferred.
- **Upload response** includes `filesReceived` + per-file `files[]` and `rejections[]` on the multi-file path only; single-`file` response unchanged.
- **`POST /computation-runs` status semantics**: NOT changed to return `"running"` — execution is synchronous. `edns_incremental` has Celery wiring ready (`edns_incremental/tasks.py`) but no worker container is deployed today. Flag if synchronous-with-a-possibly-long-request is a hard blocker.
- **`GET /computation-runs/{runId}`** returns `status`, `recordsProcessed`, `kpisComputed`, `error` on failure, `progress`/`phase`.
- **Read-your-writes** — fixed this pass (§17.6/§14.5): any completed run, full or incremental, any scope, is immediately visible platform-wide with no `mode="full"` rebuild step needed. No `?runId=`/`activate` endpoint was needed as a result.
- **Scope**: confirmed global replace, no `workspaceId`/session scoping exists or is planned.
- **CORS**: enabled (`django-cors-headers`). **Two bugs found and fixed (2026-07-19)**: (1) the hardcoded allowlist only ever covered `http://localhost:5175`/`http://127.0.0.1:5175` — every other origin (Vite's actual default `:5173`, `:3000`, any LAN/deployed URL) got `200` on the CORS preflight but no `Access-Control-Allow-Origin` header at all, invisible to a plain `curl` sweep (no `Origin` header sent). Fixed: `CORS_ALLOW_ALL_ORIGINS` now defaults `true`. (2) With that alone, `CORS_ALLOW_CREDENTIALS` unset meant the middleware sent a literal `Access-Control-Allow-Origin: *` — which browsers hard-reject on any credentialed request (cookies, `credentials: 'include'`, `withCredentials: true`), looking exactly like a plain CORS failure even with the header present. Fixed: `CORS_ALLOW_CREDENTIALS` now also defaults `true`, so the middleware reflects the exact request `Origin` instead of `*` — works for both credentialed and non-credentialed requests. Verified live across 5 different origins on both preflight and a real authenticated request: each gets its own origin echoed back plus `Access-Control-Allow-Credentials: true`. Set both env vars to `false` (and list real origins in `CORS_ALLOWED_ORIGINS`) once the frontend origin(s) are confirmed — wide-open CORS is a temporary unblock, not a permanent posture.
- **KPI-detail objective fallback bug found and fixed**: `GET /objectives/kpis` items (`patient_experience`/`cash_realisation`/`operating_score`) hand out flat IDs that don't match the `code--scopeType--scopeKey` uid format real per-scope KPIs use — clicking through to `GET /kpis/{uid}` unconditionally 404'd. Fixed: `KpiDetailView` falls back to `objective_detail()` when `kpi_detail()` finds nothing. Real per-scope KPI ids unaffected; a genuinely invalid id still 404s.

Two related things found and fixed while implementing this, not explicitly requested but required for the contract to actually behave as described: a bad file type or corrupt workbook previously raised an unhandled `500` instead of `400 {"error": "..."}` — fixed; a `mode="full"`/demo-mode compute failure previously raised an unhandled `500` instead of a graceful `{"status":"failed","error":"..."}` — fixed.

### 18.13 Master API Spec alignment pass — what's fully done, partial, or not done

A full pass against the frontend team's "Master API Spec" (UI-complete, zero-hardcoding) document. Grouped honestly by how complete it is — this is NOT a claim of 100% field-for-field parity with every example in that doc.

**Fully implemented:** `GET /bootstrap` and `GET /me` (new); `KpiSummary`/`KpiDetail` schema realignment (§18.4); the read-your-writes fix (§17.6/§14.5 — the single most consequential change, since it made every KPI-scoped endpoint reliably non-empty regardless of run history); `meta` envelopes across every list/tab endpoint; new `GET /control-centre/groups`, `GET /module1/meta`, `GET /module1/slots`, `GET /module2/meta`; `quality/summary` rewrite; `module1/rooms.processes` and `module1/payout.exceptions` changed to `{heading, columns, rows}` table objects.

**Partial:** doctor detail tiles/chips still use the pre-existing simpler shape (only `meta` added on top); patient journey `subheadingTemplate`/`heroLabels` not added; `healthCards[].spark` intentionally not sent; `objectives/cascade` owner/level honestly marked `isEstimated`; reports templates still one generic group, not the spec's multi-category example.

**Not implemented:** `POST /auth/logout` (explicitly optional in the spec).

**Real-data completeness finding and fix** (significant, found via self-loop verification) — full detail in §14.5 above; summary: four real, pre-existing bugs (canonical facts never persisted; a broken merge key silently zeroing every doctor/payer revenue figure; duplicate rows from the same pattern; a hardcoded notification ID collision rolling back the whole compute transaction) — all fixed and verified live (`run_20260719_103609_72764c`, 215.5s): 75/75 doctors now have real linked claims (was 1/75), full 28-endpoint sweep all HTTP 200 and non-empty with sensibly varying values.

A live web server restart is required after any `edns_engine/demo_pipeline.py`/`generic_projection.py` change — the container bind-mounts source but Daphne does not hot-reload; a `docker exec manage.py shell` check can look correct (fresh process, re-imports from disk) while the actual serving process still runs old bytecode. This cost real time during this pass and is worth remembering.

### 18.14 HTTPS added (2026-07-20) — mixed-content blocking was the real "still facing CORS" cause

After the CORS fixes above (§18.12) were verified correct via `curl` and Postman on every origin tested, the frontend team still reported failures from real browsers — including the login screen itself (`POST /auth/token`) failing with the frontend's generic "Cannot reach the server" message. That message fires when the browser's `fetch` never gets an HTTP response at all, before CORS or auth even come into play.

Root cause: the frontend is served over **https**, calling the API at `http://192.168.1.111:8444` — plain **http**. Browsers silently block this as mixed (active) content; no CORS error is shown, no request even reaches the server, which is exactly why `curl`/Postman (neither enforces mixed-content policy) worked the whole time while every real browser session failed identically. This was diagnosed by ruling out, in order: stale browser-cached preflight (server confirmed correct via fresh `curl` requests with the exact origins involved), then confirming the protocol mismatch directly.

Fixed: TLS added to nginx (`proxy/default.conf` gained a second `server` block on port 443, self-signed cert at `proxy/certs/server.{crt,key}`, mounted read-only via `docker-compose.local2.yml`; `8443:443` port mapping added). New base URL: **`https://192.168.1.111:8443`**. Verified live: login (`POST /auth/token`) and a sweep of core endpoints (`bootstrap`, `me`, `objectives/kpis`, `control-centre/summary`, `module1/doctors`, `module2/payers`, `quality/summary`) all return `200` with correct data and correct CORS headers over https.

**Operational caveat, self-signed cert**: since this isn't a CA-issued certificate, a browser hitting it will silently fail the same way (untrusted cert) until the cert is explicitly trusted for that browser profile — visit `https://192.168.1.111:8443/api/v1/health/` directly once, click through the "not secure" warning ("Advanced → Proceed"), *then* point the frontend's API base URL at it. This is a real, separate follow-up gotcha worth flagging to anyone testing this fresh, not an implementation gap.

`CORS_PREFLIGHT_MAX_AGE` was also dropped from django-cors-headers' default 86400s (24h) to 60s while CORS config was still being iterated on, precisely because a browser that caches a bad preflight answer keeps failing for a full day after the server-side fix — the exact confusing "server is fine, browser still broken" split symptom seen during this pass.

The plain-http base URL (`http://192.168.1.111:8444`) is untouched and still works for any client that doesn't enforce mixed-content (curl, Postman, a plain-http-served frontend) — this is additive, not a replacement.
