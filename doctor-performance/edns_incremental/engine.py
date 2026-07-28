from collections import defaultdict
from datetime import date
from uuid import uuid4

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from edns_engine.formula import DependencyScheduler
from edns_engine.generic_pipeline import GenericComputationEngine
from edns_engine.models import CalculationRun, KpiResult, LifecycleState, MeasureResult
from edns_ingestion.models import UploadBatch
from edns_ingestion.pipeline import GenericMappingExecutor, GenericUploadPipeline

from .dependency_graph import DependencyGraphBootstrap
from .impact_analysis import ImpactAnalysisService
from .models import ChangeRecord, DependencyEdge, NodeType, RecalculationTask, ResultInvalidation
from .tasking import TaskGenerationService


class SelectiveInvalidationService:
    """Marks prior PUBLISHED rows as SUPERSEDED (never deleted) for exactly the (code, scope,
    period) tuples a run just recomputed -- everything else stays PUBLISHED untouched, which is
    the actual "selective" guarantee: an unrelated payer's/doctor's results are never even
    considered, let alone modified."""

    @staticmethod
    def _scope_period_query(scope_period_filter):
        query = Q()
        for scope_type, scope_key, period_start in scope_period_filter:
            query |= Q(scope_type=scope_type, scope_key=scope_key, period_start=period_start)
        return query

    @classmethod
    def supersede_measure_results(cls, run, measure_codes, scope_period_filter):
        if not measure_codes or not scope_period_filter:
            return 0
        stale_ids = list(
            MeasureResult.objects.filter(cls._scope_period_query(scope_period_filter), measure__code__in=measure_codes, lifecycle_state=LifecycleState.PUBLISHED)
            .exclude(calculation_run=run)
            .values_list("id", flat=True)
        )
        if not stale_ids:
            return 0
        MeasureResult.objects.filter(id__in=stale_ids).update(lifecycle_state=LifecycleState.SUPERSEDED)
        ResultInvalidation.objects.bulk_create([ResultInvalidation(result_type=ResultInvalidation.ResultType.MEASURE_RESULT, result_id=rid, superseded_by_calculation_run=run) for rid in stale_ids])
        return len(stale_ids)

    @classmethod
    def supersede_kpi_results(cls, run, kpi_codes, scope_period_filter):
        if not kpi_codes or not scope_period_filter:
            return 0
        stale_ids = list(
            KpiResult.objects.filter(cls._scope_period_query(scope_period_filter), kpi__code__in=kpi_codes, lifecycle_state=LifecycleState.PUBLISHED)
            .exclude(calculation_run=run)
            .values_list("id", flat=True)
        )
        if not stale_ids:
            return 0
        KpiResult.objects.filter(id__in=stale_ids).update(lifecycle_state=LifecycleState.SUPERSEDED)
        ResultInvalidation.objects.bulk_create([ResultInvalidation(result_type=ResultInvalidation.ResultType.KPI_RESULT, result_id=rid, superseded_by_calculation_run=run) for rid in stale_ids])
        return len(stale_ids)


def _row_classification_stats(upload_batch):
    """Breaks the aggregate "rowsChanged" count into the per-type breakdown observability
    actually needs (inserted/updated/unchanged/deleted), plus how many distinct fields moved --
    queried once here from ALL ChangeRecord rows for the batch (including UNCHANGED, which the
    impact-analysis change_records list itself deliberately excludes)."""
    counts = defaultdict(int)
    fields_changed = set()
    for change_type, changed_fields in ChangeRecord.objects.filter(upload_batch=upload_batch).values_list("change_type", "changed_fields"):
        counts[change_type] += 1
        fields_changed.update(changed_fields or [])
    return {
        "rowsReceived": upload_batch.rows_received,
        "rowsInserted": counts.get(ChangeRecord.ChangeType.INSERT, 0),
        "rowsUpdated": counts.get(ChangeRecord.ChangeType.UPDATE, 0),
        "rowsUnchanged": counts.get(ChangeRecord.ChangeType.UNCHANGED, 0),
        "rowsDeleted": counts.get(ChangeRecord.ChangeType.DELETE, 0),
        "fieldsChanged": len(fields_changed),
    }


def _new_run(upload_batch, run_id_prefix, period_start, period_end):
    return CalculationRun.objects.create(
        run_id=f"{run_id_prefix}_{uuid4().hex[:10]}",
        upload_batch=upload_batch,
        status=CalculationRun.Status.RUNNING,
        modules=["incremental"],
        period_start=period_start,
        period_end=period_end,
        as_of_date=date.today(),
        execution_plan={"mode": "incremental"},
        started_at=timezone.now(),
    )


def _complete_run(run, extra_stats):
    run.status = CalculationRun.Status.COMPLETED
    run.measures_computed = MeasureResult.objects.filter(calculation_run=run).count()
    run.kpis_computed = KpiResult.objects.filter(calculation_run=run).count()
    run.completed_at = timezone.now()
    run.duration_ms = int((run.completed_at - run.started_at).total_seconds() * 1000) if run.started_at else 0
    run.execution_plan = {**(run.execution_plan or {}), "incremental": extra_stats}
    run.save(update_fields=["status", "measures_computed", "kpis_computed", "completed_at", "duration_ms", "execution_plan", "updated_at"])
    return run


class IncrementalComputationEngine:
    """Upload -> change detection (already wired into GenericMappingExecutor) -> impact analysis
    -> task generation -> topological sort -> selective invalidation -> selective recompute ->
    publish. Reuses GenericComputationEngine's own compute methods (parameterized with optional
    scope/code restrictions) rather than duplicating them -- the full-recompute path they serve
    when called with no restriction is completely unmodified."""

    def __init__(self, upload_batch: UploadBatch):
        self.upload_batch = upload_batch
        self.engine = GenericComputationEngine(upload_batch)

    def run(self):
        # Metadata seeding MUST happen before the dependency-graph bootstrap: on a fresh
        # database with no MeasureDefinition/KpiDefinition rows yet, walking formula_dsl/etc.
        # before they exist produces zero DependencyEdge rows -- silently.
        self.engine._seed_defaults()
        self.engine._seed_doctor_utilisation_defaults()
        DependencyGraphBootstrap.run()
        if not self.upload_batch.staged_records.exists():
            GenericUploadPipeline.ingest(self.upload_batch)
        if self.upload_batch.status != UploadBatch.Status.LOADED:
            GenericMappingExecutor(self.upload_batch).execute()

        change_records = list(ChangeRecord.objects.filter(upload_batch=self.upload_batch).exclude(change_type=ChangeRecord.ChangeType.UNCHANGED))
        today = date.today()
        run = _new_run(self.upload_batch, "incr", today.replace(day=1), today)

        if not change_records:
            # Zero recomputation: no MeasureResult/KpiResult rows are ever created for this run.
            return _complete_run(run, {**_row_classification_stats(self.upload_batch), "rowsChanged": 0, "measuresAffected": 0, "kpisAffected": 0, "periodsReopened": 0, "scopesRecomputed": 0, "taskCount": 0, "tasksSkipped": 0, "failures": 0, "retryCount": 0})

        # Analysis + task generation commit as their own unit, independent of the recompute
        # transaction below -- if the recompute fails or a cycle is detected, the task rows
        # must survive (as FAILED) for retry/audit, not vanish via a rolled-back transaction.
        impact_assessments = ImpactAnalysisService.analyze(change_records)
        tasks = TaskGenerationService.generate(impact_assessments)
        TaskGenerationService.mark_running(tasks)

        try:
            with transaction.atomic():
                measure_codes = {a.definition_key for a in impact_assessments if a.definition_type == NodeType.MEASURE}
                kpi_codes = {a.definition_key for a in impact_assessments if a.definition_type == NodeType.KPI}
                signal_codes = {a.definition_key for a in impact_assessments if a.definition_type == NodeType.SIGNAL}
                situation_codes = {a.definition_key for a in impact_assessments if a.definition_type == NodeType.SITUATION}
                scope_period_filter = {(a.scope_type, a.scope_key, a.period_start) for a in impact_assessments if a.definition_type in (NodeType.MEASURE, NodeType.KPI)}

                execution_order = _topological_order(impact_assessments)

                # A KPI formula can reference several measures; only the ones on the changed
                # field's own dependency path are in measure_codes. Seed the context with the
                # last-known PUBLISHED value of every measure for these scope/periods first, so
                # an unrelated sibling measure the KPI also needs doesn't silently evaluate as
                # zero -- then overlay the freshly recomputed measures on top.
                measure_context = self._measure_context_from_published(scope_period_filter)
                if measure_codes:
                    fresh_context = self.engine._compute_measures(run, measure_codes=measure_codes, scope_period_filter=scope_period_filter)
                    for key, values in fresh_context.items():
                        measure_context[key].update(values)
                if kpi_codes:
                    self.engine._compute_kpis(run, measure_context, kpi_codes=kpi_codes)
                if signal_codes:
                    self.engine._compute_signals(run, signal_codes=signal_codes)
                if situation_codes:
                    self.engine._compute_situations(run, situation_codes=situation_codes)
                if kpi_codes:
                    self.engine._compute_forecasts(run)

                superseded_measures = SelectiveInvalidationService.supersede_measure_results(run, measure_codes, scope_period_filter)
                superseded_kpis = SelectiveInvalidationService.supersede_kpi_results(run, kpi_codes, scope_period_filter)

                TaskGenerationService.mark_done(tasks, run)

                stats = {
                    **_row_classification_stats(self.upload_batch),
                    "rowsChanged": len(change_records),
                    "measuresAffected": len(measure_codes),
                    "kpisAffected": len(kpi_codes),
                    "signalsAffected": len(signal_codes),
                    "situationsAffected": len(situation_codes),
                    "periodsReopened": len({p for _, _, p in scope_period_filter}),
                    "scopesRecomputed": len({(s, k) for s, k, _ in scope_period_filter}),
                    "measureResultsSuperseded": superseded_measures,
                    "kpiResultsSuperseded": superseded_kpis,
                    "taskCount": len(tasks),
                    "tasksSkipped": sum(1 for t in tasks if t.status == RecalculationTask.Status.SKIPPED),
                    "failures": 0,
                    "retryCount": sum(t.attempts for t in tasks),
                    "executionOrder": execution_order,
                }
                _complete_run(run, stats)
        except Exception as exc:
            TaskGenerationService.mark_failed(tasks, exc)
            run.refresh_from_db()
            run.status = CalculationRun.Status.FAILED
            run.error_summary = {"message": str(exc)}
            run.completed_at = timezone.now()
            run.execution_plan = {**(run.execution_plan or {}), "incremental": {**_row_classification_stats(self.upload_batch), "taskCount": len(tasks), "failures": len(tasks), "retryCount": sum(t.attempts for t in tasks)}}
            run.save(update_fields=["status", "error_summary", "completed_at", "execution_plan", "updated_at"])
        return run

    def retry_task(self, task):
        """Retry-safe: re-runs the scoped recompute for exactly this task's (definition, scope,
        period) from scratch in a fresh CalculationRun -- idempotent because recomputing the same
        aggregate from the same source rows always yields the same result. Supports MEASURE and
        KPI task types (the two the required retry scenario exercises); other node types are
        left for the next regular incremental run to pick up naturally."""
        task.attempts += 1
        task.status = task.Status.RUNNING
        task.started_at = timezone.now()
        task.save(update_fields=["attempts", "status", "started_at", "updated_at"])
        scope_period_filter = {(task.scope_type, task.scope_key, task.period_start)}
        run = _new_run(self.upload_batch, "retry", task.period_start, task.period_end)
        try:
            with transaction.atomic():
                if task.definition_type == NodeType.MEASURE:
                    self.engine._compute_measures(run, measure_codes={task.definition_key}, scope_period_filter=scope_period_filter)
                    SelectiveInvalidationService.supersede_measure_results(run, {task.definition_key}, scope_period_filter)
                elif task.definition_type == NodeType.KPI:
                    measure_context = self._measure_context_from_published(scope_period_filter)
                    self.engine._compute_kpis(run, measure_context, kpi_codes={task.definition_key})
                    SelectiveInvalidationService.supersede_kpi_results(run, {task.definition_key}, scope_period_filter)
                else:
                    task.status = task.Status.SKIPPED
                    task.completed_at = timezone.now()
                    task.save(update_fields=["status", "completed_at", "updated_at"])
                    return run
                task.status = task.Status.DONE
                task.calculation_run = run
                task.completed_at = timezone.now()
                task.save(update_fields=["status", "calculation_run", "completed_at", "updated_at"])
                _complete_run(run, {"retryOfTask": str(task.id), "definitionType": task.definition_type, "definitionKey": task.definition_key})
        except Exception as exc:
            task.status = task.Status.FAILED
            task.last_error = str(exc)[:2000]
            task.completed_at = timezone.now()
            task.save(update_fields=["status", "last_error", "completed_at", "updated_at"])
            run.status = CalculationRun.Status.FAILED
            run.error_summary = {"message": str(exc)}
            run.save(update_fields=["status", "error_summary", "updated_at"])
        return run

    @staticmethod
    def _measure_context_from_published(scope_period_filter):
        context = defaultdict(dict)
        if not scope_period_filter:
            return context
        query = SelectiveInvalidationService._scope_period_query(scope_period_filter)
        for row in MeasureResult.objects.filter(query, lifecycle_state=LifecycleState.PUBLISHED).select_related("measure"):
            context[(row.scope_type, row.scope_key, str(row.period_start))][row.measure.code] = float(row.value or 0)
        return context


def _topological_order(impact_assessments):
    """Reuses DependencyScheduler.order() unmodified, restricted to just the affected node
    subset -- surfaces the execution order for observability and raises (aborting the run,
    tasks marked FAILED) if the affected subset contains a cycle."""
    node_keys = {(a.definition_type, a.definition_key) for a in impact_assessments}
    if not node_keys:
        return []
    composite_keys = {f"{t}:{k}" for t, k in node_keys}
    query = Q()
    for node_type, node_key in node_keys:
        query |= Q(from_node_type=node_type, from_node_key=node_key)
    deps = defaultdict(set)
    for from_type, from_key, to_type, to_key in DependencyEdge.objects.filter(query).values_list("from_node_type", "from_node_key", "to_node_type", "to_node_key"):
        to_composite = f"{to_type}:{to_key}"
        if to_composite in composite_keys:
            deps[f"{from_type}:{from_key}"].add(to_composite)
    for key in composite_keys:
        deps.setdefault(key, set())
    return DependencyScheduler.order(deps)
