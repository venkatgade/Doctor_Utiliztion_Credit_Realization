import copy
import os
import csv
import hashlib
import io
import json
from datetime import timedelta
from threading import Lock
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.utils import timezone
from django.views import View as DjangoView
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from edns_agents.models import AgentDefinition, AgentRun
from edns_agents.services import AgentLearningService, AgentPlanner
from edns_agents.tasking import AgentTaskingService
from edns_engine.demo_pipeline import DATASET_ZIP, DemoProjectionService
from edns_engine.generic_projection import GenericProjectionService
from edns_engine.models import CalculationRun
from edns_engine.services import ComputationRunService
from edns_incremental.models import RecalculationTask
from edns_ingestion.models import UploadBatch
from edns_ingestion.pipeline import IngestionError
from edns_ingestion.services import UploadBatchService
from edns_intelligence.models import (
    ActionTask,
    ForecastModelDefinition,
    RecommendationDefinition,
    SignalDefinition,
    SignalOccurrence,
    SituationDefinition,
    SituationOccurrence,
)
from edns_intelligence.services import IntelligencePlanner
from edns_metadata.models import KpiDefinition, MeasureDefinition, SourceSystem

from .models import ControlCentrePreference, NotificationRecord, ReportJob
from .serializers import CalculationRunCreateSerializer, CalculationRunResponseSerializer, UploadBatchCreateSerializer


# Was 60s. control_summary() costs ~6s to rebuild and is read by both /bootstrap and
# /control-centre/summary on first paint, so a one-minute TTL meant the very first visitor after
# any quiet minute paid that cost again. The key already carries run_id + status, so a recompute
# invalidates it by key -- expiry never needed to be the safety net.
_CONTROL_SUMMARY_CACHE_TTL_SECONDS = int(os.getenv("EDNS_CONTROL_SUMMARY_CACHE_TTL_SECONDS", "3600"))
_CONTROL_SUMMARY_CACHE_LOCK = Lock()

_PROJECTION_CACHE_LOCKS = {}
_PROJECTION_CACHE_LOCKS_GUARD = Lock()


def _projection_lock(cache_key):
    """One lock per cache key, so a cold 15s aggregate is computed once rather than N times when
    the UI fires several requests at first paint."""
    with _PROJECTION_CACHE_LOCKS_GUARD:
        lock = _PROJECTION_CACHE_LOCKS.get(cache_key)
        if lock is None:
            lock = Lock()
            _PROJECTION_CACHE_LOCKS[cache_key] = lock
        return lock


def _cache_key_suffix(key_parts):
    """Build a cache-key-safe suffix from arbitrary argument values.

    Free-text arguments (an /ask/query question, a process name with spaces) would otherwise
    produce keys with spaces and punctuation -- legal for Redis but they trip Django's
    memcached-compatibility validator and blow past the 250-char key limit. Hash anything that
    isn't a short alphanumeric token.
    """
    parts = [p for p in key_parts if p is not None]
    if not parts:
        return ""
    raw = ":".join(str(p) for p in parts)
    if len(raw) <= 80 and all(ch.isalnum() or ch in "-_.:" for ch in raw):
        return f":{raw}"
    return ":" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def _stable_context_key(context):
    """Deterministic cache-key fragment for a client-supplied `context` value.

    The heatmap/slot answer endpoints accept `context` as either a string or an arbitrary JSON
    object. Two clients can send the same object with its keys in a different order, so the raw
    value is not a stable key -- sort it before hashing, or the cache would miss on what is
    logically the same request.
    """
    if context in (None, "", {}, []):
        return "none"
    if isinstance(context, str):
        return context
    try:
        return json.dumps(context, sort_keys=True, default=str)
    except Exception:
        return str(context)


def cached_projection(name, run, compute, *key_parts):
    """Memoise an expensive projection result against the CalculationRun that produced it.

    The heavy aggregates run 5-50s cold against a 60s client timeout; whenever one loses that
    race the UI silently swaps in synthetic data. A completed CalculationRun is immutable, so
    keying on run_id makes the cache correct by construction -- a recompute produces a new
    run_id and therefore new keys, with no explicit invalidation needed.
    """
    run_id = getattr(run, "run_id", None) or "norun"
    run_status = getattr(run, "status", "")
    cache_key = f"edns:proj:{name}:{run_id}:{run_status}{_cache_key_suffix(key_parts)}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    with _projection_lock(cache_key):
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        value = compute()
        cache.set(cache_key, value, timeout=settings.EDNS_PROJECTION_CACHE_TTL_SECONDS)
        return value


def _parse_page_params(request, default_page_size):
    try:
        page = int(request.query_params.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(request.query_params.get("pageSize", default_page_size))
    except (TypeError, ValueError):
        page_size = default_page_size
    page = max(page, 1)
    page_size = min(max(page_size, 1), 200)
    return page, page_size


_RUN_PHASE_BY_STATUS = {
    CalculationRun.Status.PENDING: "queued",
    CalculationRun.Status.PLANNED: "queued",
    CalculationRun.Status.RUNNING: "computing",
    CalculationRun.Status.COMPLETED: "projection",
    CalculationRun.Status.FAILED: "failed",
}


def _serialize_run(run: CalculationRun):
    # Execution is synchronous today (the create-run call blocks until done), so by the time
    # any response is built the run is already in its final state -- progress is 0/100, not a
    # genuine mid-flight percentage. phase/progress are included because the frontend contract
    # asks for them as an optional progress signal, not because there's real partial progress.
    data = {
        "runId": run.run_id,
        "status": run.status,
        "recordsProcessed": run.records_processed,
        "measuresComputed": run.measures_computed,
        "kpisComputed": run.kpis_computed,
        "signalsDetected": run.signals_detected,
        "situationsFormed": run.situations_formed,
        "forecastsGenerated": run.forecasts_generated,
        "recommendationsGenerated": run.recommendations_generated,
        "agentRunsTriggered": run.agent_runs_triggered,
        "rcaHypothesesEvaluated": run.rca_hypotheses_evaluated,
        "durationMs": run.duration_ms,
        "phase": _RUN_PHASE_BY_STATUS.get(run.status, run.status),
        "progress": 100 if run.status in (CalculationRun.Status.COMPLETED, CalculationRun.Status.FAILED) else 0,
    }
    if run.status == CalculationRun.Status.FAILED:
        data["error"] = (run.error_summary or {}).get("message") or "Computation run failed."
    return data


def projection_service():
    run = DemoProjectionService.latest_run()
    if not run:
        raise Http404("No completed computation run is available.")
    return projection_service_for_run(run)


def projection_service_for_run(run):
    source_path = None
    if run.upload_batch and run.upload_batch.metadata:
        source_path = run.upload_batch.metadata.get("sourcePath")
    if source_path and str(source_path).endswith(str(DATASET_ZIP.name)) and not (run.upload_batch and run.upload_batch.uploaded_file):
        return DemoProjectionService(run)
    return GenericProjectionService(run)


def projection_service_for_as_of(as_of):
    """Module 2 snapshot pinning (docs/api_reconciliation_findings_20260725.md, final open
    question): without this, two separate requests each independently resolve "latest completed
    run" at the instant they run, so a summary call and its split call are not guaranteed to read
    the same CalculationRun if a recompute lands between them. ?as_of=<run_id> lets a caller pin
    both calls to the exact same run; omitting it falls back to the pre-existing "latest" behavior,
    so nothing breaks for callers that don't pass it."""
    if not as_of:
        return projection_service(), None
    try:
        run = CalculationRun.objects.get(run_id=as_of)
    except CalculationRun.DoesNotExist:
        raise Http404(f"No computation run found with as_of={as_of!r}.")
    return projection_service_for_run(run), run


def cached_control_summary():
    run = DemoProjectionService.latest_run()
    if not run:
        raise Http404("No completed computation run is available.")
    cache_key = f"edns:control-summary:{run.run_id}:{run.status}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    # The UI requests /bootstrap and /control-centre/summary together on first paint.
    # Both used to recompute the same expensive summary independently, which pushed
    # response time high enough for the browser to abort one or both requests.
    with _CONTROL_SUMMARY_CACHE_LOCK:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        summary = projection_service_for_run(run).control_summary()
        cache.set(cache_key, summary, timeout=_CONTROL_SUMMARY_CACHE_TTL_SECONDS)
        return summary


class HealthView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({"ok": True, "application": "edns_360_backend", "mode": "metadata-driven-computation-platform", "phase": "execution-enabled"})


class ArchitectureView(APIView):
    def get(self, request):
        safe_operators = sorted([
            "abs",
            "add",
            "coalesce",
            "divide",
            "eq",
            "gt",
            "gte",
            "literal",
            "lt",
            "lte",
            "max",
            "min",
            "multiply",
            "negate",
            "neq",
            "nullif",
            "ref",
            "round",
            "safe_divide",
            "subtract",
        ])
        return Response({
            "apps": ["edns_core", "edns_metadata", "edns_ingestion", "edns_canonical", "edns_engine", "edns_intelligence", "edns_agents", "edns_api"],
            "postgresql_ready": True,
            "agentRuntime": {"mode": "local_knowledge_agent", "externalLlmDependency": False, "knowledgeControl": "repo_and_database"},
            "formula_dsl": {"safeOperators": safe_operators},
            "pipelinePhases": ["validation", "mapping", "canonical-load", "measure-computation", "kpi-computation", "signal-detection", "situation-composition", "rca", "forecast", "recommendation", "action-orchestration", "agent-execution", "projection", "action-learning"],
            "phaseStatus": {"sourceSystems": SourceSystem.objects.count(), "measures": MeasureDefinition.objects.count(), "kpis": KpiDefinition.objects.count(), "signalDefinitions": SignalDefinition.objects.count(), "situationDefinitions": SituationDefinition.objects.count(), "forecastModels": ForecastModelDefinition.objects.count(), "recommendationDefinitions": RecommendationDefinition.objects.count(), "agentDefinitions": AgentDefinition.objects.count(), "runs": CalculationRun.objects.count()},
        })


class PlatformStatusView(APIView):
    def get(self, request):
        latest_run = DemoProjectionService.latest_run()
        latest = _serialize_run(latest_run) if latest_run else None
        return Response({
            "definitions": {"signals": SignalDefinition.objects.filter(is_active=True).count(), "situations": SituationDefinition.objects.filter(is_active=True).count(), "forecastModels": ForecastModelDefinition.objects.filter(is_active=True).count(), "recommendations": RecommendationDefinition.objects.filter(is_active=True).count(), "agents": AgentDefinition.objects.filter(is_active=True).count()},
            "occurrences": {"signals": SignalOccurrence.objects.count(), "situations": SituationOccurrence.objects.count(), "actions": ActionTask.objects.count(), "agentRuns": AgentRun.objects.count()},
            "latestRun": latest,
        })


class UploadBatchCreateView(APIView):
    def post(self, request):
        serializer = UploadBatchCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        source_code = serializer.validated_data.get("sourceSystemCode")
        source_system = None
        if source_code:
            source_type = SourceSystem.SourceType.EXCEL if "excel" in source_code.lower() else SourceSystem.SourceType.CSV
            source_system, _ = SourceSystem.objects.get_or_create(
                code=source_code,
                defaults={
                    "name": source_code.replace("_", " ").title(),
                    "source_type": source_type,
                    "description": "Auto-registered upload source.",
                },
            )
        files = serializer.validated_data.get("files")
        try:
            if files:
                upload, files_payload, rejections = UploadBatchService.create_multi_file_batch(files=files, source_system=source_system, metadata=serializer.validated_data.get("metadata"))
                return Response({
                    "uploadId": upload.upload_id,
                    "status": upload.status,
                    "filesReceived": len(files_payload),
                    "sheetsReceived": upload.sheets_received,
                    "rowsReceived": upload.rows_received,
                    "validRows": upload.valid_rows,
                    "rejectedRows": upload.rejected_rows,
                    "files": files_payload,
                    "rejections": rejections,
                }, status=status.HTTP_201_CREATED)
            upload = UploadBatchService.create_batch(file_obj=serializer.validated_data.get("file"), source_system=source_system, metadata=serializer.validated_data.get("metadata"))
        except IngestionError as exc:
            # Unsupported file type / no source resolvable -- a client error (400), not a
            # server error. Without this, it raised all the way up to Django's generic
            # unhandled-exception handler (a raw HTML 500), which is what the frontend's
            # contract explicitly does NOT want.
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            # Corrupt workbook / unparsable content (e.g. a truncated .xlsx, garbage bytes in a
            # .csv) raises whatever the underlying parser (openpyxl/pandas/zipfile) throws, not
            # our own IngestionError -- still the client's bad file, not a server bug, so still
            # a 400 rather than an unhandled 500.
            return Response({"error": f"Could not parse the uploaded file(s): {exc}"}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"uploadId": upload.upload_id, "status": upload.status, "sheetsReceived": upload.sheets_received, "rowsReceived": upload.rows_received, "validRows": upload.valid_rows, "rejectedRows": upload.rejected_rows}, status=status.HTTP_201_CREATED)


class CalculationRunCreateView(APIView):
    def post(self, request):
        serializer = CalculationRunCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        upload = UploadBatch.objects.get(upload_id=serializer.validated_data["uploadId"])
        run = ComputationRunService.create_run(upload_batch=upload, modules=serializer.validated_data["modules"], period_start=serializer.validated_data["periodStart"], period_end=serializer.validated_data["periodEnd"], as_of_date=serializer.validated_data["asOfDate"], mode=serializer.validated_data["mode"])
        return Response(_serialize_run(run), status=status.HTTP_201_CREATED)


class CalculationRunDetailView(APIView):
    def get(self, request, run_id):
        run = CalculationRun.objects.get(run_id=run_id)
        data = _serialize_run(run)
        data["executionPlan"] = run.execution_plan
        data["intelligence"] = IntelligencePlanner.build_phase_summary(run)
        data["agents"] = AgentPlanner.build_phase_summary(run)
        data["serializerFields"] = CalculationRunResponseSerializer(run).data
        return Response(data)


class RecalculationTaskListView(APIView):
    """Task-level status for an incremental run -- includes tasks already linked to this
    CalculationRun (DONE) plus any other task for the same upload batch (PENDING/RUNNING/FAILED),
    since a failed task isn't linked to the run that failed it until it's retried."""

    def get(self, request, run_id):
        run = CalculationRun.objects.get(run_id=run_id)
        tasks = RecalculationTask.objects.filter(Q(calculation_run=run) | Q(upload_batch=run.upload_batch)).distinct().order_by("-created_at")
        items = [
            {
                "id": str(task.id),
                "definitionType": task.definition_type,
                "definitionKey": task.definition_key,
                "scopeType": task.scope_type,
                "scopeKey": task.scope_key,
                "periodStart": task.period_start,
                "periodEnd": task.period_end,
                "priority": task.priority,
                "status": task.status,
                "attempts": task.attempts,
                "lastError": task.last_error,
                "reason": task.reason,
                "startedAt": task.started_at,
                "completedAt": task.completed_at,
            }
            for task in tasks
        ]
        counts = {}
        for task in tasks:
            counts[task.status] = counts.get(task.status, 0) + 1
        return Response({"runId": run_id, "tasks": items, "statusCounts": counts})


class CommandBarStatsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        service = projection_service()
        data = cached_projection('command-bar-stats', service.run, service.command_bar_stats)
        data["meta"] = {
            "snapshot": _snapshot_meta(service.run),
            "audit": _audit_meta(
                "These command-bar figures are read from live stored data. The explanation rules below describe exactly which entities and filters produce each displayed number.",
                rules=[
                    _audit_rule("stats[key=transactions].value", "Patients this month", "Distinct OPConsultation.patient_identifier values in the latest consultation month.", source_entities=["OPConsultation"], source_fields=["occurred_at", "patient_identifier"]),
                    _audit_rule("stats[key=lastReceived].value", "Last received", "Latest BillingCharge.charge_captured_at value in the loaded dataset.", source_entities=["BillingCharge"], source_fields=["charge_captured_at"]),
                    _audit_rule("stats[key=groups].value", "Groups enabled", "Count of OperatingModelGroup register rows.", source_entities=["OperatingModelGroup"], source_fields=["id"]),
                    _audit_rule("stats[key=processes].value", "Processes", "Authoritative G1 + G5 process counts from the operating-model register override map.", basis_type="hybrid", source_entities=["OperatingModelGroup", "OperatingModelProcess"], source_fields=["REGISTER_GROUP_PROCESS_COUNTS"]),
                    _audit_rule("stats[key=sopBreaches].value", "SOP breaches", "Current SituationOccurrence rows restricted to the G1/G5 situation codes.", source_entities=["SituationOccurrence"], source_fields=["situation_definition", "scope_type"]),
                ],
            ),
        }
        return Response(data)


class DrillCardsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, kind):
        parent_kind = request.query_params.get("parentKind")
        parent_id = request.query_params.get("parentId")
        lens = request.query_params.get("lens", "overview")
        service = projection_service()
        cards = cached_projection('drill', service.run,
                                  lambda: service.drill_cards(kind, parent_kind=parent_kind, parent_id=parent_id, lens=lens),
                                  kind, parent_kind, parent_id, lens)
        return Response({"kind": kind, "cards": cards, "lens": lens})


class EntityAnswerView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, kind, entity_id):
        service = projection_service()
        answer = cached_projection('entity-answer', service.run,
                                   lambda: service.answer_for(kind, entity_id), kind, entity_id)
        if not answer:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(answer)


class KpiLibraryView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        service = projection_service()
        return Response(cached_projection('kpi-library', service.run, service.kpi_library))


class ProcessCapabilityView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        service = projection_service()
        return Response(cached_projection('process-capability', service.run, service.process_capability))


class SlotAnswerView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        data = request.data
        answer = projection_service().answer_slot(data.get("day"), data.get("hour"), data.get("metric", "fill"), data.get("value"), data.get("context", ""))
        return Response(answer)


class HeatmapExplainAnswerView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        data = request.data
        metric = data.get("metric", "fill")
        context = data.get("context", "")
        # Rebuilds the whole 72-cell grid distribution (capability band, exceptions, comparisons)
        # per request -- ~3s, the last endpoint still over the 1.5s bar. Deterministic for a given
        # (run, metric, context), so it caches like every other aggregate. `context` is free-text
        # from the client, so it goes through the same hashing the ask-query key uses.
        service = projection_service()
        answer = cached_projection('heatmap-explain', service.run,
                                   lambda: service.answer_heatmap_explain(metric, context),
                                   metric, _stable_context_key(context))
        return Response(answer)


class ProcessFlowView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        scope = request.query_params.get("scope", "module")
        scope_id = request.query_params.get("scopeId")
        service = projection_service()
        return Response(cached_projection('process-flow', service.run,
                                          lambda: service.process_flow(scope=scope, scope_id=scope_id), scope, scope_id))


class PatientTimelineView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, patient_id):
        service = projection_service()
        timeline = cached_projection('patient-timeline', service.run,
                                     lambda: service.patient_timeline(patient_id), patient_id)
        if not timeline:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(timeline)


class ControlCentrePreferenceView(APIView):
    def get(self, request):
        pref, _ = ControlCentrePreference.objects.get_or_create(user=request.user)
        return Response({"pinned": pref.pinned, "added": pref.added})

    def put(self, request):
        pref, _ = ControlCentrePreference.objects.get_or_create(user=request.user)
        pref.pinned = request.data.get("pinned", pref.pinned)
        pref.added = request.data.get("added", pref.added)
        pref.save(update_fields=["pinned", "added", "updated_at"])
        return Response({"ok": True})


class ControlCentreSummaryView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        data = cached_control_summary()
        # Spec: meta.hero.stats is superseded by GET /command-bar/stats -- safe to drop meta.hero.
        data["meta"] = {
            "sections": {
                "health": {"heading": "Enterprise health today", "subheading": "Near real-time · click a card to ask EDNS"},
                "objectives": {"heading": "Business objective performance", "subheading": "Scorecard linking process outcomes to strategy · click for full KPI detail"},
                "groups": {"heading": "Operational group performance", "subheading": "Click a group to explore its processes"},
            },
            "audit": _audit_meta(
                "This summary mixes current published measures/KPIs, live situations, and operating-model register totals. Fields explicitly estimated remain flagged in the payload itself.",
                rules=[
                    _audit_rule("dataset.transactions", "Transactions analysed", "Sum of transactionBreakdown counts across canonical transactional entities.", basis_type="hybrid", source_fields=["dataset.transactionBreakdown"]),
                    _audit_rule("dataset.groups", "Groups", "Count of OperatingModelGroup rows.", source_entities=["OperatingModelGroup"], source_fields=["id"]),
                    _audit_rule("dataset.processes", "Processes", "Count of OperatingModelProcess rows.", source_entities=["OperatingModelProcess"], source_fields=["id"]),
                    _audit_rule("healthCards[id=kpis].value", "KPIs analysed", "Count of distinct kpi_id over the current published KpiResult set (latest period per kpi/scope). Not a row count -- the footer carries the result-row and scope totals.", source_entities=["KpiResult", "KpiDefinition"], source_fields=["kpi_id", "scope_type", "scope_key", "lifecycle_state"]),
                    _audit_rule("healthCards[id=sla].value", "Slot utilisation", "Current Group 1 slot utilisation from current measures, with canonical slot totals used only if current slot-volume measures are absent.", basis_type="hybrid", source_entities=["MeasureResult", "AppointmentSlot", "OPConsultation"], source_fields=["published_slots", "booked_slots", "attended_slots"]),
                    _audit_rule("healthCards[id=risk].value", "High-risk situations", "Count of current SituationOccurrence rows.", source_entities=["SituationOccurrence"], source_fields=["severity"]),
                    _audit_rule("healthCards[id=value].value", "Value at risk", "SUM(Claim.outstanding_amount) over all claims -- open AR counted once. outstanding = submitted - disallowed - paid, and 0 once written off, so contractual disallowance (a permanent write-off, never collectable) is excluded. This was previously the sum of current SituationOccurrence.impact_amount, which overstated it 20.4x: scope types partition the same claims, so every rupee was counted once per scope type.", source_entities=["Claim"], source_fields=["outstanding_amount"]),
                    _audit_rule("dataset.quality", "Dataset quality", "Estimated quality score, not a stored canonical KPI.", basis_type="estimated", source_fields=["dataset.isEstimated", "dataset.estimatedFields"]),
                ],
            ),
        }
        return Response(data)


class ControlCentreJourneyView(APIView):
    def get(self, request):
        return Response(projection_service().control_journey())


class ControlCentreGroupsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        service = projection_service()
        data = copy.deepcopy(cached_projection('process-groups', service.run, service.process_groups))
        for item in data["items"]:
            item["status"] = _process_status(item["breachPct"])
            item["txDisplay"] = f"{item['tx']:,}"
        return Response(data)


class ObjectivesKpisView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        page, page_size = _parse_page_params(request, default_page_size=50)
        service = projection_service()
        period = _reporting_period(request)
        data = cached_projection('objectives-kpis', service.run,
                                 lambda: service.objectives_kpis(page=page, page_size=page_size, period=period),
                                 page, page_size, period)
        data["meta"] = {
            "sections": {
                "grid": {"heading": "Business objective performance", "subheading": "Scorecard linking process outcomes to strategy · click for full KPI detail"},
                "cascade": {"heading": "Target cascade & accountability", "subheading": "Business → Function → Department → Process"},
            },
            "audit": _audit_meta(
                "Objective cards are network-wide KPI aggregates built from current published KpiResult rows. One objective tile represents one business KPI, not one doctor or one payer.",
                rules=[
                    _audit_rule("items[].value", "Current value", "Current published KPI value for the objective's mapped KPI.", source_entities=["KpiResult"], source_fields=["value", "period_start"]),
                    _audit_rule("items[].goal", "Goal", "Configured KPI goal carried on the published KpiResult/KpiDefinition.", source_entities=["KpiResult", "KpiDefinition"], source_fields=["goal"]),
                    _audit_rule("items[].attainment", "Attainment", "Derived attainment percentage comparing current KPI value to goal using the KPI direction.", basis_type="derived", source_fields=["items[].value", "items[].goal"]),
                ],
            ),
        }
        return Response(data)


class ObjectiveDetailView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, objective_id):
        service = projection_service()
        detail = cached_projection('objective-detail', service.run,
                                   lambda: service.objective_detail(objective_id), objective_id)
        if not detail:
            raise Http404
        return Response(detail)


class ObjectiveCascadeView(APIView):
    def get(self, request):
        service = projection_service()
        data = cached_projection('target-cascade', service.run, service.target_cascade)
        data["meta"] = {"columns": [{"key": "level", "label": "Level"}, {"key": "kpi", "label": "KPI"}, {"key": "target", "label": "Target"}, {"key": "actual", "label": "Actual"}, {"key": "owner", "label": "Owner"}, {"key": "status", "label": "Status"}]}
        return Response(data)


class Module1MetaView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        # Spec: old dark `hero` block is removed from the UI -- dropped here; `flow` and
        # `reports` tabs added per §5.1.
        return Response({
            "tabs": [
                {"key": "exec", "label": "Executive summary"},
                {"key": "specialty", "label": "Specialty intelligence", "default": True},
                {"key": "doctor", "label": "Doctor scorecard"},
                {"key": "flow", "label": "Process flow"},
                {"key": "slot", "label": "Appointment & slot"},
                {"key": "room", "label": "Room & procedure"},
                {"key": "payout", "label": "Consultancy fee & payout"},
                {"key": "reports", "label": "Reports"},
            ],
        })


class Module1ExecutiveSummaryView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m1-executive-summary', run or service.run, service.module1_executive_summary)
        return Response({**data, "meta": {**_snapshot_meta(run or service.run), "audit": _audit_meta(
            "Module 1 executive numbers come from current doctor-scope measure rows, with canonical slot counts used only if the current measure frame has zero slot volume.",
            rules=[
                _audit_rule("kpis[tag=REV].value", "Doctor-attributed revenue", "Sum of current-period doctor-scope net_billed_amount.", source_entities=["MeasureResult"], source_fields=["net_billed_amount"]),
                _audit_rule("kpis[tag=CONTR].value", "Hospital contribution", "Current-period net_billed_amount minus doctor_payout_amount.", basis_type="derived", source_entities=["MeasureResult"], source_fields=["net_billed_amount", "doctor_payout_amount"]),
                _audit_rule("kpis[tag=UTIL].value", "Slot utilisation", "Booked slots divided by published slots for the current doctor frame, with canonical AppointmentSlot/OPConsultation fallback only when slot measures are absent.", basis_type="hybrid", source_entities=["MeasureResult", "AppointmentSlot", "OPConsultation"], source_fields=["booked_slots", "published_slots", "attended_slots"]),
                _audit_rule("kpis[tag=LEAK].value", "Revenue leakage", "Derived charge-capture delay proxy from rows where charge_capture_on_time_count is below charge_count.", basis_type="derived", source_entities=["MeasureResult"], source_fields=["charge_capture_on_time_count", "charge_count"]),
            ],
        )}})


class Module1SpecialtiesView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m1-specialties', run or service.run, service.module1_specialties)
        data["meta"] = {
            "subTabs": [{"key": "specialities", "label": "Specialities", "icon": "layout-grid"}, {"key": "kpis", "label": "KPIs", "icon": "gauge"}],
            "sections": {
                "specialities": {"heading": "Specialty intelligence", "subheading": "Single-click a card to open its six-layer Ask EDNS view · double-click to drill into the Doctor scorecard"},
                "kpis": {"heading": "Specialty KPIs", "subheading": "Every operational KPI across the specialties · click any card for the full trend, related KPIs, root cause and prediction"},
            },
            "card": {
                "metrics": [{"key": "util", "label": "Utilisation"}, {"key": "rev", "label": "Revenue"}, {"key": "ns", "label": "No-show"}],
                "charts": [{"key": "demandVsCap", "label": "Demand vs capacity", "goal": 85}, {"key": "revenue", "label": "Revenue / specialty", "goal": 2.0}],
                "askLabel": "Ask EDNS", "hint": "Double-click → Doctor scorecard",
                "grain": "monthly", "periodField": "periodLabel", "revenueDisplayField": "revDisplay", "revenueUnit": "M",
            },
            "snapshot": _snapshot_meta(run or service.run),
            "audit": _audit_meta(
                "Specialty cards combine current specialty-scope measures with canonical slot counts when current-period slot measures are missing.",
                rules=[
                    _audit_rule("items[].demand", "Demand", "Booked slot count for the specialty; sourced from specialty measures if present, else from canonical AppointmentSlot rows.", basis_type="hybrid", source_entities=["MeasureResult", "AppointmentSlot"], source_fields=["booked_slots"]),
                    _audit_rule("items[].cap", "Capacity", "Published slot count for the specialty; sourced from specialty measures if present, else from canonical AppointmentSlot rows.", basis_type="hybrid", source_entities=["MeasureResult", "AppointmentSlot"], source_fields=["published_slots"]),
                    _audit_rule("items[].util", "Utilisation", "Demand divided by capacity for the specialty.", basis_type="derived", source_fields=["items[].demand", "items[].cap"]),
                    _audit_rule("items[].rev|items[].revM|items[].revCr", "Revenue", "Current-period specialty-scope net_billed_amount rendered in multiple units.", source_entities=["MeasureResult"], source_fields=["net_billed_amount"]),
                    _audit_rule("items[].ns", "No-show", "No-show percentage from specialty booked and no-show counts.", basis_type="derived", source_entities=["MeasureResult", "AppointmentSlot", "OPConsultation"], source_fields=["no_show_count", "booked_slots"]),
                ],
            ),
        }
        return Response(data)


class Module1SpecialtyKpisView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        page, page_size = _parse_page_params(request, default_page_size=50)
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('kpi-summaries', run or service.run,
                                 lambda: service.kpi_summaries('specialty', page=page, page_size=page_size),
                                 'specialty', page, page_size)
        data["meta"] = _snapshot_meta(run or service.run)
        return Response(data)


class Module1SpecialtyAnswerView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, specialty_id):
        service, _ = projection_service_for_as_of(request.query_params.get("as_of"))
        answer = cached_projection('entity-answer', service.run,
                                   lambda: service.answer_for('specialty', specialty_id), 'specialty', specialty_id)
        if not answer:
            raise Http404
        return Response(answer)


class Module1DoctorsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        page, page_size = _parse_page_params(request, default_page_size=25)
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m1-doctors', run or service.run,
                                 lambda: service.module1_doctors(page=page, page_size=page_size), page, page_size)
        data["meta"] = {
            "subTabs": [{"key": "doctors", "label": "Doctors", "icon": "users"}, {"key": "kpis", "label": "KPIs", "icon": "gauge"}],
            "sections": {
                "doctors": {"heading": "Doctor scorecard", "subheading": "Single-click for Ask EDNS · “View doctor” for the details page · double-click to drill into payer-wise realisation"},
                "kpis": {"heading": "Doctor KPIs", "subheading": "Utilisation, contribution, outstanding and no-show KPIs per doctor · click any card for the full detail"},
            },
            "card": {
                "metrics": [{"key": "util", "label": "Utilisation"}, {"key": "contr", "label": "Contribution"}, {"key": "out", "label": "Outstanding"}],
                "charts": [{"key": "util", "label": "Utilisation", "goal": 85}, {"key": "contr", "label": "Contribution", "goal": 1.2}],
                "askLabel": "Ask EDNS", "viewLabel": "View doctor", "hint": "Double-click → Payers",
                "grain": "monthly", "valueUnit": "M",
            },
            "snapshot": _snapshot_meta(run or service.run),
            "audit": _audit_meta(
                "Doctor cards are built from current doctor-scope measure rows, doctor master data, and the latest active doctor contract per doctor.",
                rules=[
                    _audit_rule("items[].sess", "Sessions", "Current-period completed/on-time session counts from doctor-scope measures.", source_entities=["MeasureResult"], source_fields=["completed_sessions_count", "session_started_on_time_count"]),
                    _audit_rule("items[].att", "Attended slots", "Current-period attended slot count for the doctor.", source_entities=["MeasureResult"], source_fields=["attended_slots"]),
                    _audit_rule("items[].rev|items[].revM|items[].revCr", "Revenue", "Current-period doctor-scope net_billed_amount rendered in multiple units.", source_entities=["MeasureResult"], source_fields=["net_billed_amount"]),
                    _audit_rule("items[].pay|items[].payM|items[].payCr", "Payout", "Current-period doctor_payout_amount from published doctor-scope measures.", source_entities=["MeasureResult"], source_fields=["doctor_payout_amount"]),
                    _audit_rule("items[].contr|items[].contrM|items[].contrCr", "Contribution", "Revenue minus payout for the doctor.", basis_type="derived", source_fields=["items[].rev", "items[].pay"]),
                    _audit_rule("items[].out|items[].outM|items[].outCr", "Outstanding", "Current-period outstanding_amount attributed to the doctor.", source_entities=["MeasureResult"], source_fields=["outstanding_amount"]),
                    _audit_rule("items[].util", "Utilisation", "Productive consultation minutes divided by available doctor minutes.", basis_type="derived", source_entities=["MeasureResult"], source_fields=["productive_consultation_minutes", "available_doctor_minutes"]),
                ],
            ),
        }
        return Response(data)


class Module1DoctorKpisView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        page, page_size = _parse_page_params(request, default_page_size=50)
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('kpi-summaries', run or service.run,
                                 lambda: service.kpi_summaries('doctor', page=page, page_size=page_size),
                                 'doctor', page, page_size)
        data["meta"] = _snapshot_meta(run or service.run)
        return Response(data)


class Module1DoctorDetailView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, doctor_id):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        detail = cached_projection('m1-doctor-detail', run or service.run,
                                   lambda: service.doctor_detail(doctor_id), doctor_id)
        if not detail:
            raise Http404
        detail["meta"] = {
            "emptyState": "Doctor not found.",
            "backLabel": detail["doctor"].get("sp", ""),
            "actions": [{"key": "ask", "label": "Ask EDNS", "icon": "sparkles"}, {"key": "payers", "label": "Payer-wise", "icon": "credit-card", "route": f"/doctor-utilisation/doctor/{doctor_id}/payers"}],
            "tabs": [{"key": "kpis", "label": "KPIs", "icon": "gauge", "count": len(detail["kpis"])}, {"key": "flow", "label": "Process Flow", "icon": "git-branch"}, {"key": "heatmap", "label": "Appointment Slots Heatmap", "icon": "grid"}],
            "snapshot": _snapshot_meta(run or service.run),
        }
        return Response(detail)


class Module1DoctorAnswerView(APIView):
    def get(self, request, doctor_id):
        service, _ = projection_service_for_as_of(request.query_params.get("as_of"))
        answer = cached_projection('entity-answer', service.run,
                                   lambda: service.answer_for('doctor', doctor_id), 'doctor', doctor_id)
        if not answer:
            raise Http404
        return Response(answer)


class Module1DoctorPayersView(APIView):
    def get(self, request, doctor_id):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m1-doctor-payers', run or service.run,
                                 lambda: service.doctor_payers(doctor_id), doctor_id)
        data["meta"] = {
            "emptyState": "Doctor not found.",
            "breadcrumb": [{"label": "Doctor scorecard", "route": "/doctor-utilisation"}, {"label": doctor_id, "route": f"/doctor-utilisation/doctor/{doctor_id}"}, {"label": "Payer-wise"}],
            "heading": f"{doctor_id} · Payer-wise realisation",
            "subheading": "How each payer type is realising, denying and ageing",
            "backLabel": "Scorecard",
            "subTabs": [{"key": "payers", "label": "Payers", "icon": "credit-card"}, {"key": "kpis", "label": "KPIs", "icon": "gauge"}],
            "sections": {
                "payers": {"heading": "Payers", "subheading": "Single-click for the six-layer Ask EDNS view · double-click to open that payer’s patients"},
                "kpis": {"heading": "Payer KPIs", "subheading": "Realisation, denial, TAT and outstanding per payer · click any card for the full detail"},
            },
            "card": {
                "metrics": [{"key": "realisedPct", "label": "Realisation"}, {"key": "outstanding", "label": "Outstanding"}, {"key": "denialPct", "label": "Denial"}],
                "charts": [{"key": "realised", "label": "Realisation", "goal": 80}, {"key": "outstanding", "label": "Outstanding", "goal": 0.15}],
                "subTemplate": "{share}% of billed · {claims} claims", "askLabel": "Ask EDNS", "hint": "Double-click → Patients",
            },
            "snapshot": _snapshot_meta(run or service.run),
        }
        return Response(data)


class Module1DoctorPayerKpisView(APIView):
    def get(self, request, doctor_id):
        page, page_size = _parse_page_params(request, default_page_size=50)
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('kpi-summaries', run or service.run,
                                 lambda: service.kpi_summaries('payer', page=page, page_size=page_size),
                                 'payer', page, page_size)
        data["meta"] = _snapshot_meta(run or service.run)
        return Response(data)


class Module1DoctorPayerAnswerView(APIView):
    def get(self, request, doctor_id, payer_id):
        service, _ = projection_service_for_as_of(request.query_params.get("as_of"))
        answer = cached_projection('entity-answer', service.run,
                                   lambda: service.answer_for('payer', payer_id), 'payer', payer_id)
        if not answer:
            raise Http404
        return Response(answer)


class Module1DoctorPayerPatientsView(APIView):
    def get(self, request, doctor_id, payer_id):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        return Response({**service.doctor_patients(doctor_id, payer_id), "meta": _snapshot_meta(run or service.run)})


class Module1DoctorPayerPatientKpisView(APIView):
    def get(self, request, doctor_id, payer_id, patient_id=None):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        patients = service.doctor_patients(doctor_id, payer_id)["items"]
        if patient_id:
            patients = [patient for patient in patients if patient["id"] == patient_id]
        items = []
        for patient in patients:
            billed = patient["billed"] * 10000000
            outstanding = patient["outstanding"] * 10000000
            realised = 100 - (outstanding / billed * 100 if billed else 0)
            items.append({"id": f"patient-realisation--patient--{patient['id']}", "key": "patient_claim_realisation", "metric": "Claim Realisation", "unit": "Percentage", "scopeType": "patient", "scopeId": patient["id"], "scopeName": patient["name"], "accent": "#0E9F8E", "direction": "Higher is better", "higher": True, "value": round(realised, 2), "goal": 90, "baseline": round(realised, 2), "lastMonth": round(realised, 2), "attainment": round(realised / 90 * 100, 2) if 90 else 0, "status": "MET" if realised >= 90 else ("AT RISK" if realised >= 82.8 else "BREACHED"), "fmt": "pct", "delta": 0, "period": "Jun 2026 · monthly", "monthly": [round(realised, 2)] * 14, "monthLabels": [f"P{i+1}" for i in range(14)], "monthISO": [str((timezone.now() - timedelta(days=30 * (13 - i))).date()) for i in range(14)]})
        return Response({"items": items, "meta": _snapshot_meta(run or service.run)})


class Module1DoctorPayerPatientJourneyView(APIView):
    def get(self, request, doctor_id, payer_id, patient_id):
        service, _ = projection_service_for_as_of(request.query_params.get("as_of"))
        return Response(cached_projection('patient-journey', service.run,
                                          lambda: service.patient_journey(doctor_id, payer_id, patient_id),
                                          doctor_id, payer_id, patient_id))


class Module1HeatmapView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        metric = request.query_params.get("metric", "fill")
        specialty = request.query_params.get("specialty")
        facility = request.query_params.get("facility")
        session = request.query_params.get("session")
        data = copy.deepcopy(cached_projection(
            'm1-heatmap', run or service.run,
            lambda: service.module1_heatmap(metric=metric, specialty=specialty, facility=facility, session=session),
            metric, specialty, facility, session,
        ))
        real_meta = data.get("meta", {})
        data["meta"] = {
            "filtersLabel": "Filters", "metricLabel": "Metric", "specialtyLabel": "Specialty", "facilityLabel": "Facility", "sessionLabel": "Session",
            "metricOptions": [{"key": "fill", "label": "Fill"}, {"key": "noshow", "label": "No-show"}, {"key": "revenue", "label": "Revenue"}],
            "sessionOptions": [{"key": "all", "label": "All"}, {"key": "opd", "label": "OPD"}, {"key": "ot", "label": "OT"}, {"key": "daycare", "label": "Daycare"}],
            "specialtyOptions": real_meta.get("specialtyOptions", ["All specialties"]),
            "facilityOptions": real_meta.get("facilityOptions", ["All facilities"]),
            "rightTagTemplate": "Mon–Sat · 8am–6pm · {metricLabel}",
            "snapshot": _snapshot_meta(run or service.run),
        }
        return Response(data)


class Module1SlotsView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        snapshot_run = run or service.run
        no_show = cached_projection('m1-no-show-risk', snapshot_run, service.slots_no_show_risk)["items"]
        return Response({
            "meta": {"sections": {"noShow": {"heading": "No-show risk"}, "actions": {"heading": "Recommended slot actions"}}, "snapshot": _snapshot_meta(snapshot_run)},
            "heatmap": cached_projection('m1-heatmap', snapshot_run, lambda: service.module1_heatmap(metric="fill"), "fill"),
            "noShowRisk": {"max": max([i["value"] for i in no_show], default=0), "threshold": 12, "items": no_show},
            "recommendedActions": cached_projection('m1-slot-actions', snapshot_run, service.slots_recommended_actions)["items"],
        })


class Module1NoShowRiskView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m1-no-show-risk', run or service.run, service.slots_no_show_risk)
        return Response({**data, "meta": _snapshot_meta(run or service.run)})


class Module1SlotActionsView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m1-slot-actions', run or service.run, service.slots_recommended_actions)
        return Response({**data, "meta": _snapshot_meta(run or service.run)})


class Module1RoomsView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m1-rooms', run or service.run, service.module1_rooms)
        return Response({**data, "meta": {**_snapshot_meta(run or service.run), "audit": _audit_meta(
            "Room and procedure numbers come from consultation-room utilisation, OT session, procedure, slot, and billing aggregates.",
            rules=[
                _audit_rule("kpis[].value", "Room KPI values", "Rendered from consultation-room utilisation, room count, OT count, slot load/capacity, and walk-in calculations.", basis_type="hybrid", source_entities=["DoctorSession", "AppointmentSlot", "OPConsultation", "OTSession", "BillingCharge"]),
                _audit_rule("processes.rows[].value", "Process value", "Financial or exposure value derived per room/OT process row from the same canonical room/OT aggregates.", basis_type="derived", source_entities=["DoctorSession", "OPConsultation", "OTSession", "ProcedureCase", "BillingCharge"]),
            ],
        )}})


class Module1PayoutView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m1-payout', run or service.run, service.module1_payout)
        return Response({**data, "meta": {**_snapshot_meta(run or service.run), "audit": _audit_meta(
            "Payout numbers come from real DoctorPayout rows for the run period. No API-side fabricated fallback is used.",
            rules=[
                _audit_rule("kpis[tag=DUE].value", "Payout due", "Sum of approved_amount, else validated_amount, else calculated_amount across DoctorPayout rows for the run period.", basis_type="hybrid", source_entities=["DoctorPayout"], source_fields=["approved_amount", "validated_amount", "calculated_amount", "period_start"]),
                _audit_rule("exceptions.rows[].value", "Exception value", "Displayed payout amount for each listed DoctorPayout row using approved > validated > calculated precedence.", basis_type="hybrid", source_entities=["DoctorPayout"], source_fields=["approved_amount", "validated_amount", "calculated_amount"]),
            ],
        )}})


class Module1RcaView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m1-rca', run or service.run, service.module1_rca)
        return Response({**data, "meta": _snapshot_meta(run or service.run)})


class Module2MetaView(APIView):
    def get(self, request):
        # Spec: old dark `hero` block is removed from the UI -- dropped here; `reports` tab added.
        return Response({
            "tabs": [
                {"key": "exec", "label": "Executive credit", "default": True},
                {"key": "payer", "label": "Payer scorecard"},
                {"key": "ageing", "label": "AR ageing"},
                {"key": "funnel", "label": "Claim funnel"},
                {"key": "denial", "label": "Denial & short-pay"},
                {"key": "collect", "label": "Collection workbench"},
                {"key": "reports", "label": "Reports"},
            ],
        })


def _reporting_period(request):
    """The header reporting-period control (spec v3 section 0) sends ?period= on every time-series
    endpoint. It used to be accepted and dropped on the floor, so all four values returned an
    identical payload -- the control looked broken. Unknown values fall back to monthly."""
    value = str(request.query_params.get("period", "monthly") or "monthly").strip().lower()
    return value if value in ("weekly", "monthly", "quarterly", "calendar") else "monthly"


def _audit_rule(path, label, source_basis, *, basis_type="direct", source_entities=None, source_fields=None, note=None):
    rule = {
        "path": path,
        "label": label,
        "basisType": basis_type,
        "sourceBasis": source_basis,
    }
    if source_entities:
        rule["sourceEntities"] = source_entities
    if source_fields:
        rule["sourceFields"] = source_fields
    if note:
        rule["note"] = note
    return rule


def _audit_meta(summary, rules=None, **extra):
    audit = {"enabled": True, "summary": summary}
    if rules is not None:
        audit["rules"] = rules
    audit.update(extra)
    return audit


def _snapshot_meta(run):
    """?as_of=<run_id> response marker -- lets a caller confirm which CalculationRun it actually
    got (matters when as_of was omitted and "latest" was resolved implicitly), and lets it read
    this back to pin a FOLLOW-UP call (e.g. a KPI tile's summary call, then its split call) to the
    exact same run. See docs/api_reconciliation_findings_20260725.md, final open question.

    `asOfDate` is the frontend-facing display date only. It advances with the real calendar so the
    UI can stay current without mutating canonical data or forcing a recompute. The run's actual
    stored snapshot date remains exposed separately as `dataAsOfDate` for audit/debug parity.
    """
    return {
        "runId": run.run_id,
        "periodStart": str(run.period_start),
        "periodEnd": str(run.period_end),
        "asOfDate": str(timezone.localdate()),
        "dataAsOfDate": str(run.as_of_date),
    }


class Module2ExecutiveView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        period = _reporting_period(request)
        data = cached_projection('m2-executive', run or service.run,
                                 lambda: service.module2_executive(period=period), period)
        data["meta"] = {
            **_snapshot_meta(run or service.run),
            "period": period,
            "audit": _audit_meta(
                "Executive credit numbers are based on current-period claim, remittance, and AR balances. The rules below map each displayed tile to its stored source basis.",
                rules=[
                    _audit_rule("kpis[tag=REAL].value", "Credit realisation", "Allocated remittance amount divided by submitted claim amount for the current cohort.", basis_type="derived", source_entities=["Claim", "RemittanceAllocation"], source_fields=["submitted_amount", "allocated_amount", "submitted_at"]),
                    _audit_rule("kpis[tag=DSO].value", "DSO", "Current open AR balance divided by average billed per day across the reporting period.", basis_type="derived", source_entities=["Claim"], source_fields=["outstanding_amount", "submitted_amount", "submitted_at"]),
                    _audit_rule("kpis[tag=AR90].value", "AR > 90 days", "Share of current outstanding amount where claim age exceeds 90 days.", basis_type="derived", source_entities=["Claim"], source_fields=["outstanding_amount", "submitted_at"]),
                    _audit_rule("kpis[tag=DEN].value", "Denial rate", "Denied amount divided by submitted amount in the current cohort.", basis_type="derived", source_entities=["Claim"], source_fields=["denied_amount", "submitted_amount", "submitted_at"]),
                ],
            ),
        }
        return Response(data)


class Module2KpisView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        period = _reporting_period(request)
        data = cached_projection('m2-kpis', run or service.run,
                                 lambda: service.module2_kpis(period=period), period)
        data["meta"] = {
            **_snapshot_meta(run or service.run),
            "period": period,
            "audit": _audit_meta(
                "Module 2 KPI cards are built from current published payer-scope KPI results and underlying claim/remittance facts.",
                rules=[
                    _audit_rule("items[].value", "Current KPI value", "Current published KPI value for the payer/credit KPI mapped to this card.", source_entities=["KpiResult"], source_fields=["value", "period_start"]),
                    _audit_rule("items[].goal", "Goal", "Configured KPI goal for the mapped KPI.", source_entities=["KpiResult", "KpiDefinition"], source_fields=["goal"]),
                    _audit_rule("items[].attainment", "Attainment", "Derived comparison of current value versus goal using KPI direction.", basis_type="derived", source_fields=["items[].value", "items[].goal"]),
                ],
            ),
        }
        return Response(data)


class Module2PayersView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m2-payers', run or service.run, service.module2_payers)
        data["meta"] = {
            "heading": "Payer scorecard", "rightTag": f"{len(data['items'])} payers · click a row to ask EDNS",
            "columns": [{"key": "n", "label": "Payer"}, {"key": "billed", "label": "Billed"}, {"key": "approved", "label": "Approved"}, {"key": "paid", "label": "Paid"}, {"key": "outstanding", "label": "Outstanding"}, {"key": "tat", "label": "Pay TAT"}, {"key": "denial", "label": "Denial"}, {"key": "shortPay", "label": "Short-pay"}, {"key": "score", "label": "Score"}],
            "rowAnswerId": "payer_delay",
            "snapshot": _snapshot_meta(run or service.run),
            "audit": _audit_meta(
                "Each payer row is aggregated from current-period claims and matched remittance/payment events for that payer.",
                rules=[
                    _audit_rule("items[].billed", "Billed", "Sum of Claim.submitted_amount for the payer in the run period.", source_entities=["Claim"], source_fields=["submitted_amount", "submitted_at", "payer"]),
                    _audit_rule("items[].approved", "Approved", "Sum of payer-approved claim value for the payer in the run period.", source_entities=["Claim"], source_fields=["approved_amount", "submitted_at", "payer"]),
                    _audit_rule("items[].paid", "Paid", "Sum of remittance allocated to the payer's claims.", source_entities=["RemittanceAllocation", "Claim"], source_fields=["allocated_amount", "claim"]),
                    _audit_rule("items[].outstanding", "Outstanding", "Sum of Claim.outstanding_amount for open balances on the payer.", source_entities=["Claim"], source_fields=["outstanding_amount", "payer"]),
                    _audit_rule("items[].tat", "Pay TAT", "Average days from claim submission to matched payment allocation.", basis_type="derived", source_entities=["Claim", "PaymentAllocation"], source_fields=["submitted_at", "allocated_at"]),
                    _audit_rule("items[].denial", "Denial", "Denied amount divided by submitted amount for the payer.", basis_type="derived", source_entities=["Claim"], source_fields=["denied_amount", "submitted_amount"]),
                    _audit_rule("items[].shortPay", "Short-pay", "Approved amount minus paid amount, rendered as the open short-paid value where positive.", basis_type="derived", source_entities=["Claim", "RemittanceAllocation"], source_fields=["approved_amount", "allocated_amount"]),
                ],
            ),
        }
        return Response(data)


class Module2AgeingView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        period = _reporting_period(request)
        data = cached_projection('m2-ageing', run or service.run, service.module2_ageing)
        total_display = service._money_from_cr(data.get("totalOutstandingCr", 0))
        data["meta"] = {
            "sections": {"ageing": {"heading": "AR ageing", "rightTag": f"Total outstanding {total_display}"}, "overdue": {"heading": "Top overdue payers"}, "broken": {"heading": "Broken payment commitments"}},
            "snapshot": _snapshot_meta(run or service.run),
            "period": period,
            "periodNote": "AR ageing is a point-in-time balance, so the reporting period does not re-bucket it.",
            "audit": _audit_meta(
                "AR ageing is derived from the current outstanding claim balance bucketed by age in days. It is a point-in-time snapshot, not a period-aggregated flow.",
                rules=[
                    _audit_rule("buckets[].value|cards[].value", "Ageing bucket value", "Sum of Claim.outstanding_amount for claims whose age falls within the bucket.", source_entities=["Claim"], source_fields=["outstanding_amount", "submitted_at"]),
                    _audit_rule("buckets[].accounts|cards[].subValue", "Ageing bucket accounts", "Count of claims/accounts whose age falls within the bucket.", source_entities=["Claim"], source_fields=["claim_code", "submitted_at"]),
                    _audit_rule("totalOutstandingCr", "Total outstanding", "Sum of Claim.outstanding_amount across all open claims.", source_entities=["Claim"], source_fields=["outstanding_amount"]),
                    _audit_rule("overdue.rows[].value", "Top overdue payer value", "Outstanding amount for the payer in the overdue population.", source_entities=["Claim"], source_fields=["outstanding_amount", "payer"]),
                ],
            ),
        }
        return Response(data)


class Module2FunnelView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        period = _reporting_period(request)
        data = cached_projection('m2-funnel', run or service.run, service.module2_funnel)
        data["meta"] = {
            "heading": "Claim-process funnel",
            "snapshot": _snapshot_meta(run or service.run),
            "period": period,
            "audit": {
                "enabled": True,
                "nodeField": "sourceBasis",
                "detailField": "audit",
                "note": "Each node carries an exact source-basis note explaining which stored entities, fields, and filters produced its count and value.",
            },
        }
        return Response(data)


class Module2FunnelStageAccountsView(APIView):
    def get(self, request, stage_key):
        page, page_size = _parse_page_params(request, default_page_size=25)
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m2-funnel-accounts', run or service.run,
                                 lambda: service.module2_funnel_stage_accounts(stage_key, page=page, page_size=page_size),
                                 stage_key, page, page_size)
        if data is None:
            raise Http404(f"Unknown funnel stage {stage_key!r}.")
        data["meta"] = {
            **_snapshot_meta(run or service.run),
            "audit": {
                "enabled": True,
                "stageField": "stage",
                "note": "The selected funnel stage echoes the exact source-basis note used by the parent node.",
            },
        }
        return Response(data)


class Module2AccountAnswerView(APIView):
    def get(self, request, claim_code):
        service, _ = projection_service_for_as_of(request.query_params.get("as_of"))
        answer = cached_projection('m2-account-answer', service.run,
                                   lambda: service.module2_account_answer(claim_code), claim_code)
        if not answer:
            raise Http404(f"No claim found with code {claim_code!r}.")
        return Response(answer)


class Module2DenialsView(APIView):
    def get(self, request):
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m2-denials', run or service.run, service.module2_denials)
        data["meta"] = {
            "sections": {"byCategory": {"heading": "Denial by category"}, "shortPay": {"heading": "Short-payment reasons"}, "actions": {"heading": "Recommended corrective actions"}},
            "snapshot": _snapshot_meta(run or service.run),
            "audit": _audit_meta(
                "Denial and short-pay views are aggregated from real claim denial amounts, reason codes, and remittance gaps.",
                rules=[
                    _audit_rule("byCategory.rows[].value", "Denied value by category", "Sum of Claim.denied_amount grouped by mapped denial category.", source_entities=["Claim"], source_fields=["denied_amount", "denial_reason"]),
                    _audit_rule("shortPay.rows[].value", "Short-pay value", "Approved minus paid amount for claims where paid is below approved.", basis_type="derived", source_entities=["Claim", "RemittanceAllocation"], source_fields=["approved_amount", "allocated_amount"]),
                    _audit_rule("actions.rows[].value", "Recoverable value", "Estimated recoverable value tied to each denial/short-pay action group.", basis_type="derived", source_entities=["Claim"], source_fields=["denied_amount", "outstanding_amount"]),
                ],
            ),
        }
        return Response(data)


class Module2CollectionView(APIView):
    def get(self, request):
        page, page_size = _parse_page_params(request, default_page_size=25)
        service, run = projection_service_for_as_of(request.query_params.get("as_of"))
        data = cached_projection('m2-collection', run or service.run,
                                 lambda: service.module2_collection(page=page, page_size=page_size),
                                 page, page_size)
        data["meta"] = {
            "heading": "Collection workbench", "rightTag": "Prioritised by recoverable value",
            "columns": [{"key": "account", "label": "Account"}, {"key": "payer", "label": "Payer"}, {"key": "outstanding", "label": "Outstanding"}, {"key": "ageDays", "label": "Age"}, {"key": "recoveryProb", "label": "Recovery prob."}, {"key": "nextAction", "label": "Next action"}, {"key": "owner", "label": "Owner"}],
            "snapshot": _snapshot_meta(run or service.run),
            "audit": _audit_meta(
                "Collection workbench rows are claim-level open balances ranked by recoverable value and ageing.",
                rules=[
                    _audit_rule("items[].outstanding", "Outstanding", "Claim.outstanding_amount for the listed account.", source_entities=["Claim"], source_fields=["outstanding_amount", "claim_code"]),
                    _audit_rule("items[].ageDays", "Age", "Days elapsed since claim submission for the listed account.", basis_type="derived", source_entities=["Claim"], source_fields=["submitted_at"]),
                    _audit_rule("items[].recoveryProb", "Recovery probability", "Operational recovery score derived from the account's age, payer behaviour, denial, and payment history.", basis_type="derived", source_entities=["Claim", "PaymentAllocation", "RemittanceAllocation"], source_fields=["submitted_at", "denied_amount", "allocated_amount"]),
                ],
            ),
        }
        return Response(data)


def _process_status(breach_pct):
    if breach_pct >= 62:
        return {"code": "breached", "label": "Breached", "tone": "bad"}
    if breach_pct >= 60:
        return {"code": "at_risk", "label": "At risk", "tone": "warn"}
    return {"code": "on_track", "label": "On track", "tone": "good"}


class ProcessExplorerGroupsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        service = projection_service()
        data = copy.deepcopy(cached_projection('process-groups', service.run, service.process_groups))
        for item in data["items"]:
            item["status"] = _process_status(item["breachPct"])
        proc_count = sum(item["nProc"] for item in data["items"])
        data["meta"] = {
            "heading": "Process Explorer",
            "subheadingTemplate": "{procCount} processes · {groupCount} operational groups",
            "intro": "Every process in the operating model, grouped by solution area. Open a group to explore its processes.",
            "metricLabels": {"breach": "SLA breach", "high": "High-risk", "value": "Value at risk"},
            "cardCta": "Explore processes", "cardHint": "{nProc} processes",
            "procCount": proc_count, "groupCount": len(data["items"]),
            "audit": _audit_meta(
                "Process explorer group cards are built from the operating-model register plus current group-level KPI, situation, and transaction aggregates.",
                rules=[
                    _audit_rule("items[].nProc|items[].processCount", "Process count", "Authoritative process-count register for the operating-model group.", source_entities=["OperatingModelProcess"], source_fields=["group", "id"]),
                    _audit_rule("items[].tx", "Transactions", "Current group transaction volume from the mapped canonical entities for that group.", basis_type="hybrid", source_fields=["group transaction aggregates"]),
                    _audit_rule("items[].breachPct", "SLA breach", "Current group SLA-breach percentage derived from the group's mapped process performance.", basis_type="derived", source_fields=["group SLA aggregates"]),
                    _audit_rule("items[].valM", "Value at risk", "Current value-at-risk aggregated for the group's processes.", basis_type="derived", source_fields=["group value-at-risk aggregates"]),
                ],
            ),
        }
        return Response(data)


class ProcessExplorerProcessesView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        page, page_size = _parse_page_params(request, default_page_size=50)
        data = projection_service().processes(group=request.query_params.get("group"), search=request.query_params.get("search"), page=page, page_size=page_size)
        data["meta"] = {
            "backLabel": "All groups",
            "subheadingTemplate": "{count} processes · {tx} transactions · SLA breach {breachPct}%",
            "metricLabels": {"avgCycle": "Avg cycle", "target": "Target", "breach": "SLA breach"},
            "cardFootTemplate": "{high} high-risk · {value} value", "cardHint": "Ask EDNS",
            "audit": _audit_meta(
                "Process rows come from the operating-model process register enriched with current transaction, cycle-time, breach, and value-at-risk aggregates.",
                rules=[
                    _audit_rule("items[].tx", "Transactions", "Current transaction volume attributed to the process.", basis_type="hybrid", source_fields=["process transaction aggregates"]),
                    _audit_rule("items[].avgCycle", "Average cycle", "Average elapsed minutes measured for the process's mapped events.", basis_type="derived", source_fields=["process event timestamps"]),
                    _audit_rule("items[].target", "Target", "Configured target cycle time from the operating-model register.", source_entities=["OperatingModelProcess"], source_fields=["target_cycle_minutes"]),
                    _audit_rule("items[].breachPct", "SLA breach", "Share of process transactions exceeding the configured target.", basis_type="derived", source_fields=["items[].avgCycle", "items[].target"]),
                    _audit_rule("items[].value", "Value at risk", "Current financial exposure attributed to the process.", basis_type="derived", source_fields=["process value-at-risk aggregates"]),
                ],
            ),
        }
        return Response(data)


class ProcessExplorerAnswerView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, name):
        # Was answer_for("global", name) -- which ignores `name` entirely and returns whichever
        # situation happens to have the highest confidence score, so every process in the explorer
        # opened the same answer about some unrelated doctor. Resolve the process itself, and only
        # fall back to the global situation answer if this name has no process behind it.
        service = projection_service()
        answer = cached_projection('process-answer', service.run,
                                   lambda: service.answer_for("process", name), name)
        if not answer:
            answer = cached_projection('ask-answer', service.run,
                                       lambda: service.answer_for("global", "risk"), "risk")
        if not answer:
            raise Http404
        return Response(answer)


class KpiDetailView(APIView):
    def get(self, request, kpi_id):
        service = projection_service()
        detail = cached_projection('kpi-detail', service.run,
                                   lambda: service.kpi_detail(kpi_id), kpi_id)
        if not detail and hasattr(service, "objective_detail"):
            # Business-objective tiles (e.g. "patient_experience") hand out flat IDs that
            # aren't real per-scope KPI uids -- kpi_detail() correctly can't resolve them,
            # but they ARE valid objective IDs, so fall back rather than 404 on a click-through
            # the frontend's click-map explicitly documents (objective tile -> GET /kpis/{uid}).
            detail = cached_projection('objective-detail', service.run,
                                       lambda: service.objective_detail(kpi_id), kpi_id)
        if not detail:
            raise Http404
        return Response(detail)


class AskSuggestionsView(APIView):
    def get(self, request):
        service = projection_service()
        return Response(cached_projection('ask-suggestions', service.run, service.ask_suggestions))


class AskQueryView(APIView):
    def post(self, request):
        question = request.data.get("question") or request.data.get("q", "")
        service = projection_service()
        return Response(cached_projection('ask-query', service.run,
                                          lambda: service.ask_query(question), question.strip().lower()))


class AskAnswerByIdView(APIView):
    def get(self, request, answer_id):
        service = projection_service()
        answer = cached_projection('ask-answer', service.run,
                                   lambda: service.ask_answer_by_id(answer_id), answer_id)
        return Response({"answer": answer} if answer_id == "query" else answer)


class ActionCreateView(APIView):
    def post(self, request):
        return Response(projection_service().create_action(request.data.get("answerId", ""), request.data.get("actionId", ""), request.data.get("owner", "Operations head")), status=status.HTTP_201_CREATED)


class ActionDetailView(APIView):
    def get(self, request, action_id):
        action = ActionTask.objects.get(id=action_id)
        agent_run = action.agent_runs.select_related("agent", "recommendation__recommendation_definition", "recommendation__situation").order_by("-created_at").first()
        recommendation = action.recommendation
        situation = recommendation.situation if recommendation else None
        agent = agent_run.agent if agent_run else AgentDefinition.objects.filter(is_active=True).first()
        task_contract = AgentTaskingService.assignment_contract(agent=agent, situation=situation, recommendation=recommendation, action=action)
        return Response({
            "id": str(action.id),
            "status": action.status,
            "title": action.title,
            "owner": action.owner_role,
            "ownerName": action.owner_name,
            "expectedRecoveryAmount": float(action.expected_recovery_amount or 0),
            "actualRecoveryAmount": float(action.actual_recovery_amount or 0),
            "closureEvidence": action.closure_evidence,
            "taskContract": task_contract,
            "history": [
                {
                    "from": item.from_status,
                    "to": item.to_status,
                    "at": item.changed_at.isoformat(),
                    "notes": item.notes,
                }
                for item in action.history.order_by("changed_at")
            ],
        })

    def patch(self, request, action_id):
        action = ActionTask.objects.get(id=action_id)
        AgentLearningService.update_action_outcome(
            action,
            status=request.data.get("status"),
            actual_recovery_amount=request.data.get("actualRecoveryAmount"),
            owner_name=request.data.get("ownerName", ""),
            approver_name=request.data.get("approverName", ""),
            closure_evidence=request.data.get("closureEvidence"),
            notes=request.data.get("notes", ""),
        )
        agent_run = action.agent_runs.select_related("agent").order_by("-created_at").first()
        recommendation = action.recommendation
        situation = recommendation.situation if recommendation else None
        agent = agent_run.agent if agent_run else AgentDefinition.objects.filter(is_active=True).first()
        task_contract = AgentTaskingService.assignment_contract(agent=agent, situation=situation, recommendation=recommendation, action=action)
        return Response({
            "id": str(action.id),
            "status": action.status,
            "learning": AgentLearningService.recommendation_learning_snapshot(action.recommendation.recommendation_definition.code if action.recommendation else "", domain=action.recommendation.recommendation_definition.domain if action.recommendation and action.recommendation.recommendation_definition else None, scope_type=action.recommendation.situation.scope_type if action.recommendation and action.recommendation.situation else None, owner_role=action.owner_role),
            "taskContract": task_contract,
        })


class NotificationListView(APIView):
    def get(self, request):
        data = projection_service().notifications(status=request.query_params.get("status", "active"))
        data["meta"] = {"heading": "Notifications", "subheadingTemplate": "{total} active · {high} high severity", "footer": "Routed by role & severity · operational only"}
        return Response(data)


class NotificationAckView(APIView):
    def post(self, request, notification_id):
        try:
            return Response(projection_service().acknowledge_notification(notification_id))
        except NotificationRecord.DoesNotExist:
            raise Http404


class ReportTemplatesView(APIView):
    def get(self, request):
        data = projection_service().report_templates()
        data["meta"] = {"heading": "Readymade report templates", "subheading": "Grouped by function · fully parameterised", "cardSub": "Period, facility, specialty & payer parameterised"}
        return Response(data)


class ReportsListView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response(projection_service().reports_list(module=request.query_params.get("module"), scope=request.query_params.get("scope")))


class ReportDownloadView(DjangoView):
    # Plain Django View, not DRF's APIView -- DRF's content negotiation reserves the `format`
    # query param (its URL_FORMAT_OVERRIDE) and 404s any value that isn't a registered renderer
    # suffix (only "json" here), which broke exactly the ?format=csv|xlsx|pdf contract this
    # endpoint needs. This returns a raw file response and never needed DRF's request/response
    # machinery anyway.
    def get(self, request, report_id):
        # The binary itself can't be cached, but the row aggregation behind it can -- that is the
        # slow part (a doctor-utilisation CSV rebuilt the whole drill-card set on every click).
        service = projection_service()
        name, headers, rows = cached_projection('report-rows', service.run,
                                               lambda: service.report_rows(report_id), report_id)
        if name is None:
            return HttpResponse(status=404)
        fmt = (request.GET.get("format") or "csv").lower()
        date_stamp = timezone.now().strftime("%Y%m%d")

        if fmt in ("xlsx", "excel"):
            from openpyxl import Workbook

            wb = Workbook()
            ws = wb.active
            ws.title = name[:31]
            ws.append(headers)
            for row in rows:
                ws.append(row)
            for col_idx, header in enumerate(headers, start=1):
                width = max(len(str(header)), *(len(str(row[col_idx - 1])) for row in rows)) if rows else len(str(header))
                ws.column_dimensions[ws.cell(row=1, column=col_idx).column_letter].width = min(40, width + 2)
            buf = io.BytesIO()
            wb.save(buf)
            filename = f"{report_id}-{date_stamp}.xlsx"
            response = HttpResponse(buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            response["Cache-Control"] = "no-store, no-cache, must-revalidate"
            return response

        if fmt == "pdf":
            from reportlab.lib import colors
            from reportlab.lib.pagesizes import landscape, letter
            from reportlab.lib.styles import getSampleStyleSheet
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

            buf = io.BytesIO()
            doc = SimpleDocTemplate(buf, pagesize=landscape(letter), title=name)
            styles = getSampleStyleSheet()
            table_data = [headers] + [[str(cell) for cell in row] for row in rows]
            table = Table(table_data, repeatRows=1)
            table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2F74D0")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F2F6FC")]),
            ]))
            doc.build([Paragraph(name, styles["Title"]), Spacer(1, 12), table])
            filename = f"{report_id}-{date_stamp}.pdf"
            response = HttpResponse(buf.getvalue(), content_type="application/pdf")
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            response["Cache-Control"] = "no-store, no-cache, must-revalidate"
            return response

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(headers)
        writer.writerows(rows)
        filename = f"{report_id}-{date_stamp}.csv"
        response = HttpResponse(buf.getvalue(), content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return response


class ReportGenerateView(APIView):
    def post(self, request):
        template_id = request.data.get("templateId", "unknown")
        job_id = f"rep_{uuid4().hex[:8]}"
        # Points at our own real download endpoint (real CSV, real data) instead of a fabricated
        # external URL that resolved to nothing.
        job = ReportJob.objects.create(job_id=job_id, template_id=template_id, format=request.data.get("format", "CSV"), status=ReportJob.Status.READY, params=request.data.get("params", {}), download_url=f"/api/v1/reports/{template_id}/download", expires_at=timezone.now() + timedelta(days=1))
        title = next((t["name"] for group in projection_service().report_templates()["groups"] for t in group["templates"] if t["id"] == template_id), template_id)
        return Response({"jobId": job.job_id, "status": "queued", "toast": {"title": "Generating report", "body": title, "meta": "just now"}}, status=status.HTTP_201_CREATED)


class ReportJobView(APIView):
    def get(self, request, job_id):
        job = ReportJob.objects.get(job_id=job_id)
        return Response({"jobId": job.job_id, "status": job.status, "downloadUrl": job.download_url, "expiresAt": job.expires_at.isoformat() if job.expires_at else None})


class QualitySummaryView(APIView):
    def get(self, request):
        service = projection_service()
        return Response(cached_projection('quality-summary', service.run, service.quality_summary))


class MeView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        user = request.user
        if not getattr(user, "is_authenticated", False):
            return Response({
                "id": "guest",
                "name": "EDNS Demo User",
                "initials": "ED",
                "email": "",
                "role": "Operations head",
                "roleKey": "operations_head",
            })
        full_name = user.get_full_name() or user.username
        initials = "".join(part[0] for part in full_name.split()[:2]).upper() or user.username[:2].upper()
        role = "Administrator" if user.is_superuser else "Operations head"
        role_key = "administrator" if user.is_superuser else "operations_head"
        return Response({
            "id": str(user.id),
            "name": full_name,
            "initials": initials,
            "email": user.email,
            "role": role,
            "roleKey": role_key,
        })


class BootstrapView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        try:
            summary = cached_control_summary()
            dataset = summary["dataset"]
            dataset_ready = summary["datasetReady"]
        except Http404:
            dataset = {"transactions": 0, "groups": 0, "processes": 0, "facilities": 0, "milestones": 0}
            dataset_ready = False
        return Response({
            "app": {
                "productName": "EDNS 360",
                "productTagline": "Operations Decision Intelligence",
                "networkName": "EDNS Generic Network",
                "datasetStatus": {"label": "Dataset ready" if dataset_ready else "Awaiting upload", "tone": "good" if dataset_ready else "neutral", "ready": dataset_ready},
                "clockLocale": "en-GB",
            },
            "navigation": [
                {"type": "group", "label": "Command"},
                {"type": "item", "key": "control-centre", "label": "Control Centre", "route": "/", "icon": "layout-grid", "exact": True},
                {"type": "item", "key": "module1", "label": "Doctor Revenue & Utilisation", "route": "/doctor-utilisation", "icon": "user-cog", "badge": {"text": "M1", "tone": "warn"}},
                {"type": "item", "key": "module2", "label": "Credit Realisation & AR", "route": "/credit-realisation", "icon": "credit-card", "badge": {"text": "M2", "tone": "warn"}},
                {"type": "item", "key": "processes", "label": "Process Explorer", "route": "/processes", "icon": "workflow"},
                {"type": "item", "key": "objectives", "label": "Objectives & KPIs", "route": "/objectives", "icon": "target"},
                {"type": "group", "label": "Operate"},
                {"type": "item", "key": "reports", "label": "Reports & Compliance", "route": "/reports", "icon": "file-text"},
                {"type": "group", "label": "Govern"},
                {"type": "item", "key": "quality", "label": "Data Quality & Audit", "route": "/quality", "icon": "shield-check"},
            ],
            "routeSubtitles": {
                "/": "Control Centre · Enterprise operations workspace",
                "/doctor-utilisation": "Module 1 · Doctor, specialty, room, slot & procedure intelligence",
                "/credit-realisation": "Module 2 · Payer, claim, denial, AR & cash intelligence",
                "/processes": "Every process, event, KPI and root cause",
                "/objectives": "Targets cascaded from business to process level",
                "/reports": "Templates, LLM reports and downloadable packs",
                "/quality": "Governance, lineage and audit evidence",
            },
            "datasetCard": {
                "title": "Live dataset connected" if dataset_ready else "No dataset yet",
                "quality": {"label": "Data quality score", "value": dataset.get("quality", 0), "display": f"{dataset.get('quality', 0):.1f}%"},
                "facts": [
                    {"label": "transactions", "value": dataset["transactions"], "display": f"{dataset['transactions']:,}"},
                    {"label": "groups", "value": dataset["groups"], "display": str(dataset["groups"])},
                    {"label": "processes", "value": dataset["processes"], "display": str(dataset["processes"])},
                    {"label": "facilities", "value": dataset["facilities"], "display": str(dataset["facilities"])},
                    {"label": "timestamp milestones", "value": dataset["milestones"], "display": str(dataset["milestones"])},
                ],
            },
            "search": {"placeholder": "Search process, KPI, doctor, payer…"},
            "askButton": {"label": "Ask EDNS"},
            "uploadButton": {"label": "Upload data", "tooltip": "Upload your own Excel / CSV data"},
            "sixLayerAnswer": {
                "title": "Answer · six-layer intelligence",
                "orchestrateHeading": "Layer 7 · Orchestrate",
                "createActionLabel": "Create action",
                "disclaimer": "Answers are operational only — EDNS never provides clinical interpretation, diagnosis or medication advice.",
                "layers": [
                    {"key": "observe", "n": 1, "label": "Observe", "icon": "eye"},
                    {"key": "compare", "n": 2, "label": "Compare", "icon": "git-compare"},
                    {"key": "explain", "n": 3, "label": "Explain · root cause", "icon": "search"},
                    {"key": "impact", "n": 4, "label": "Impact", "icon": "zap"},
                    {"key": "predict", "n": 5, "label": "Predict", "icon": "trending-up"},
                    {"key": "recommend", "n": 6, "label": "Recommend", "icon": "check-circle"},
                ],
            },
            "vocabularies": {
                "kpiStatus": [
                    {"code": "MET", "label": "Met", "tone": "good"},
                    {"code": "AT_RISK", "label": "At risk", "tone": "warn"},
                    {"code": "BREACHED", "label": "Below goal", "tone": "bad"},
                    {"code": "NO_DATA", "label": "No data", "tone": "neutral"},
                ],
                "entityStatus": [
                    {"code": "efficient", "label": "Efficient", "tone": "good"},
                    {"code": "watch", "label": "Watch", "tone": "warn"},
                    {"code": "underused", "label": "Underutilised", "tone": "bad"},
                ],
                "patientStatus": [
                    {"code": "Realised", "label": "Realised", "tone": "good"},
                    {"code": "Outstanding", "label": "Outstanding", "tone": "warn"},
                    {"code": "In query", "label": "In query", "tone": "info"},
                    {"code": "Denied", "label": "Denied", "tone": "bad"},
                ],
                "journeyStepStatus": [
                    {"code": "done", "label": "On time", "tone": "good"},
                    {"code": "delayed", "label": "Delayed", "tone": "warn"},
                    {"code": "pending", "label": "Pending", "tone": "bad"},
                ],
                "alertSeverity": [
                    {"code": "high", "label": "High", "tone": "bad"},
                    {"code": "med", "label": "Medium", "tone": "warn"},
                    {"code": "low", "label": "Low", "tone": "info"},
                ],
                "kpiDirection": [
                    {"code": "higher", "label": "Higher is better"},
                    {"code": "lower", "label": "Lower is better"},
                ],
                "kpiRangeTabs": [
                    {"key": "weekly", "label": "Weekly"},
                    {"key": "monthly", "label": "Monthly"},
                    {"key": "quarterly", "label": "Quarterly"},
                    {"key": "calendar", "label": "Calendar year"},
                ],
            },
            "kpiTileLabels": {"vsGoal": "vs Goal"},
            "kpiDetailLabels": {
                "trend": "Trend", "contributors": "Contributors", "contributorsSub": "Drivers of the current period",
                "recommended": "Recommended actions", "recommendedSub": "AI suggestions", "rootCause": "Root cause analysis",
                "forecast": "Forecast", "forecastSub": "Next period", "related": "Related KPIs", "relatedSub": "Same metric · per child",
                "goal": "Goal", "current": "Current", "baseline": "Baseline", "previous": "Previous", "attainment": "Attainment",
                "negativeContributors": "Negative — drags", "positiveContributors": "Positive — boosts", "vsPrevious": "Vs previous period",
                "projected": "Projected", "onTrack": "On track to meet goal", "offTrack": "Projected to miss goal",
                "forecastMonthly": "Monthly", "forecastQuarterly": "Quarterly", "legendCurrent": "Current",
                "legendPrediction": "Prediction", "legendConfidence": "Confidence", "emptyTrend": "Not enough trend data.",
            },
            "chartLabels": {"value": "Value", "goal": "Goal", "marketGoal": "Market goal", "current": "Current", "prediction": "Prediction"},
            "uploadUI": {
                "title": "Upload data", "subtitle": "Upload your Excel / CSV source files for computation.",
                "stageLabels": {"uploading": "Uploading", "validating": "Validating", "computing": "Computing", "refreshing": "Refreshing", "done": "Done"},
                "dropzoneLabel": "Drag files here or click to browse", "submitLabel": "Upload & compute",
                "successTemplate": "{rowsReceived} rows received · {validRows} valid · {rejectedRows} rejected",
            },
        })
