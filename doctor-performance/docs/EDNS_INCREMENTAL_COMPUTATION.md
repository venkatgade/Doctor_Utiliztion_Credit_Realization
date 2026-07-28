# Incremental / Impact-Based KPI Recomputation

Scope: the **generic (real-upload) engine** only (`edns_engine/generic_pipeline.py::GenericComputationEngine`). The demo/synthetic-dataset engine is untouched. Phase 1 target KPI families: **Doctor Utilisation** (doctor-scoped) and **Credit Realisation** (payer-scoped) — the impact-analysis framework itself is generic and metadata-driven, not hardcoded to these two.

## The problem

The existing engine recomputed the entire canonical dataset on every upload — `GenericOrmRepository.frame_for()` issues `model.objects.all()` with no `WHERE` clause, for every active measure, every run. Verified live earlier in this project: adding 2 claims to a 1-claim dataset changed an existing KPI value from 1000 to 3500 on the very next run, because the whole table was re-aggregated from scratch. Cost grows linearly with total historical data, forever.

## The pipeline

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

## API

- `POST /api/v1/computation-runs` — `mode: "incremental"` (default) or `"full"`.
- `GET /api/v1/computation-runs/<run_id>` — unchanged; `executionPlan` in the response now carries the incremental stats when applicable.
- `GET /api/v1/computation-runs/<run_id>/tasks` — new: per-task status (`PENDING`/`RUNNING`/`DONE`/`FAILED`/`SKIPPED`), attempts, last error, reason.

## Celery

`config/celery.py` is a standard Django+Celery app factory, imported from `config/__init__.py`. `edns_incremental/tasks.py::run_incremental_recomputation` is a thin `@shared_task` wrapper around the plain synchronous `IncrementalComputationEngine.run()` — the planner itself has no Celery dependency, so it's directly callable (and is, throughout the test suite) without a broker. `CELERY_BROKER_URL`/`CELERY_RESULT_BACKEND` read from `REDIS_HOST`/`REDIS_PORT` env vars; note `.env`'s existing `CELERY_BROKER_URL=redis://${REDIS_HOST}:${REDIS_PORT}/0` uses shell-style interpolation that Docker Compose's `env_file:` does **not** expand (only the `environment:` key gets that substitution) — `settings.py` detects the literal unexpanded `${` and falls back to building the URL from `REDIS_HOST`/`REDIS_PORT` directly. Worth fixing at the `.env` level too, but that's outside this change.

## Known, deliberate phase-1 limitations

- **`productive_consultation_minutes`** is still mapped to `queue_wait_minutes` (wait time, not consultation duration — `OPConsultation` has no real duration column) — a pre-existing placeholder, flagged with a code comment, not silently "fixed" here (that would be a generic start/end-timestamp-diff measure feature, out of this phase's scope).
- **DELETE detection** requires an explicit `reconciliation` flag on the upload; canonical rows themselves are never auto-deleted even when a business key disappears — only detected and recorded.
- ~~**Projection/API read layer** ... not rewired to read `lifecycle_state=PUBLISHED` across runs~~ — **this is now fixed, see "Read-model fix" below.**
- `KpiDependency` (pre-existing table) is left in place, unused, in favor of the new generic `DependencyEdge` graph.

## Read-model fix (2026-07-19) — the projection layer now reads across runs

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

Full detail and verified post-fix stats: `docs/EDNS_DB_ARCHITECTURE.md` §14.5.

## Before / after example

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

## Tests

`edns_incremental/tests.py` — 20 tests covering change detection, dependency-graph resolution (including cross-KPI-family isolation), impact analysis (cohort reopening + scope isolation), the full engine (scoped recompute, supersession, retry, circular-dependency rejection), and the multi-measure context-merge correctness fix. `edns_api/tests.py` adds 2 more covering the `mode` param end to end through the real API (including the task-status endpoint) and confirming `mode="full"` still exercises the original, unmodified engine. All are run the same way as the rest of this project's test suite: `manage.py test edns_incremental edns_api edns_ingestion edns_engine`.

## Performance — measured, against real MySQL, not projected

### A real bug this surfaced: batch-scale N+1 in impact analysis

First live benchmark (500 new claims, same payer, same month, run against the real deployed MySQL instance) took **377.98s**. `execution_plan.incremental.taskCount` came back as `15000` — a hard signal something was wrong, since the batch only touches one `(payer, period)` pair and 15 downstream definitions × 2 periods = **30** is the correct count.

Root cause (`edns_incremental/impact_analysis.py::ImpactAnalysisService.analyze`): the method looped over every changed row and, for *each one individually*, re-ran the full blast-radius graph traversal (`ImpactGraph.descendants`) and re-issued `ImpactAssessment.objects.get_or_create(...)` for every `(definition, scope, period)` triple — 500 rows × 30 combinations = 15,000 redundant DB round trips, even though only 30 distinct rows ever needed to exist. `get_or_create` correctly *deduplicated the storage* (no duplicate rows landed in the table), but did nothing to stop the **query cost** scaling with row count instead of with distinct-scope-period count — exactly the "avoid row-by-row ORM loops where set-based queries are possible" failure mode this engine exists to prevent, just at a scale (1 row vs. 2-3 rows) too small for the earlier tests to expose it.

Fix: three in-call caches inside `analyze()` --
- `descendants_cache`, keyed by `frozenset(start_nodes)` — the blast radius only depends on *which fields changed*, never on which specific row.
- a per-entity `PeriodPropagationRule` cache (`_MetadataCache`) — the rule set is identical for every row of the same entity.
- an `assessment_cache`, keyed by the exact `(batch, definition_type, definition_key, scope_type, scope_key, period_start, period_end)` tuple — once a row establishes a given tuple, every subsequent row sharing it hits the Python dict, not the database.

M2M linking (`assessment.change_records`) was also batched: one `.add(*change_record_ids)` per distinct assessment instead of one `.add()` call per row per assessment.

Re-measured, identical 500-row scenario, same live MySQL instance: **5.94s**. **63× faster.** `taskCount` correctly `30`. Full 29-test suite reran clean after the fix; live deployment rebuilt and reverified.

### Reference numbers (this deployment, real MySQL at `192.168.1.111`, 2026-07-19)

| Scenario | Rows | Wall time | Notes |
|---|---|---|---|
| Incremental engine, 1 changed claim | 1 | ~2-3s | dominated by fixed per-call overhead (dependency-graph idempotency check, metadata seeding check), not row count |
| Incremental engine, 500 changed claims, 1 payer/1 month, 8 KPIs affected | 500 | **5.94s** | post-fix; `measuresAffected: 2`, `kpisAffected: 8`, `taskCount: 30` |
| Incremental engine, 500 changed claims (pre-fix bug) | 500 | 377.98s | superseded by the fix above; kept here as the "before" half of the before/after |
| Real API round trip, 10-row `claim.csv` upload + compute | 10 | ~11.5s | includes JWT auth, HTTP, and upload parsing overhead on top of engine time |
| Real API round trip, 13-row 2-sheet `doctor_utilisation_sample.zip` | 13 | ~12.4s | same fixed-overhead dominance as above |

**Extrapolation for "500 records affecting 10 KPIs," in general**: cost is `O(distinct affected (scope, period) pairs × affected definitions)`, not `O(rows)`. 500 rows landing in **one** scope+period (the common single-payer-batch-upload case) cost the same ~6s as landing in a handful of scope+periods would; 500 rows spread across e.g. 50 different payers (50 distinct scopes) would multiply the recompute-and-invalidate work roughly 50×, since each distinct scope is a genuinely separate aggregate that has to be recomputed from its own source rows — that scaling is inherent to what "affected scope" means, not a bug. What the fix eliminated was the *fake* multiplier (row count instead of distinct-tuple count) in the analysis/task-generation phase specifically.

### Sample uploads, verified live (`data/sample_uploads/`)

| File | Rows | Result |
|---|---|---|
| `claim.csv` (Credit Realisation, payer `PAY001`) | 10 | 6 measures + 10 KPIs computed, run completed ~11.5s |
| `doctor_utilisation_sample.zip` (`doctor_session.csv` + `op_consultation.csv`, doctor `DOC0000001`) | 13 (2 sheets) | 8 measures + 5 KPIs computed, 66/66 tasks `done`, run completed ~12.4s |

Both uploaded and computed through the real `POST /api/v1/uploads/operational-data` → `POST /api/v1/computation-runs` → `GET /api/v1/computation-runs/{runId}/tasks` flow against the live deployment, not just local tests. See `data/sample_uploads/README.md` for the exact commands.
