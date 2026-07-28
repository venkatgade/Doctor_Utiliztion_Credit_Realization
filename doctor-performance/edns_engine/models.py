from django.db import models

from edns_core.models import ManagedModel
from edns_ingestion.models import CanonicalLineageRecord, UploadBatch
from edns_metadata.models import KpiDefinition, KpiVersion, MeasureDefinition


class LifecycleState(models.TextChoices):
    DRAFT = "draft", "Draft"
    VALIDATED = "validated", "Validated"
    PUBLISHED = "published", "Published"
    SUPERSEDED = "superseded", "Superseded"
    FAILED = "failed", "Failed"


class CalculationRun(ManagedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PLANNED = "planned", "Planned"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    run_id = models.CharField(max_length=100, unique=True)
    upload_batch = models.ForeignKey(UploadBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name="calculation_runs")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    modules = models.JSONField(default=list, blank=True)
    period_start = models.DateField()
    period_end = models.DateField()
    as_of_date = models.DateField()
    records_processed = models.PositiveIntegerField(default=0)
    measures_computed = models.PositiveIntegerField(default=0)
    kpis_computed = models.PositiveIntegerField(default=0)
    signals_detected = models.PositiveIntegerField(default=0)
    situations_formed = models.PositiveIntegerField(default=0)
    forecasts_generated = models.PositiveIntegerField(default=0)
    recommendations_generated = models.PositiveIntegerField(default=0)
    agent_runs_triggered = models.PositiveIntegerField(default=0)
    rca_hypotheses_evaluated = models.PositiveIntegerField(default=0)
    duration_ms = models.PositiveIntegerField(default=0)
    execution_plan = models.JSONField(default=dict, blank=True)
    error_summary = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.run_id


class MeasureResult(ManagedModel):
    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.CASCADE, related_name="measure_results")
    measure = models.ForeignKey(MeasureDefinition, on_delete=models.PROTECT, related_name="results")
    scope_type = models.CharField(max_length=50)
    scope_key = models.CharField(max_length=100)
    scope_label = models.CharField(max_length=255, blank=True)
    period_start = models.DateField()
    period_end = models.DateField()
    numerator = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    denominator = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    value = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    unit = models.CharField(max_length=50, blank=True)
    source_record_count = models.PositiveIntegerField(default=0)
    result_payload = models.JSONField(default=dict, blank=True)
    lifecycle_state = models.CharField(max_length=20, choices=LifecycleState.choices, default=LifecycleState.PUBLISHED, db_index=True)

    class Meta:
        ordering = ["measure__code", "scope_type", "scope_key"]
        unique_together = [("calculation_run", "measure", "scope_type", "scope_key", "period_start", "period_end")]
        indexes = [
            models.Index(
                fields=["measure", "scope_type", "scope_key", "lifecycle_state", "-period_start"],
                name="measureresult_latest_idx",
            ),
            # _latest_ids_by_group()'s second pass (MAX(created_at) per group at the winning
            # period_start, to break ties between multiple CalculationRuns that wrote the same
            # real period) had no index covering created_at -- MySQL fell back to a temp-table
            # scan of ~425k rows for this table alone. This lets that GROUP BY run as a covering
            # index scan instead.
            models.Index(
                fields=["measure", "scope_type", "scope_key", "lifecycle_state", "period_start", "-created_at"],
                name="measureresult_created_idx",
            ),
        ]


class KpiResult(ManagedModel):
    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.CASCADE, related_name="kpi_results")
    kpi = models.ForeignKey(KpiDefinition, on_delete=models.PROTECT, related_name="results")
    kpi_version = models.ForeignKey(KpiVersion, on_delete=models.PROTECT, related_name="results")
    scope_type = models.CharField(max_length=50)
    scope_key = models.CharField(max_length=100)
    scope_label = models.CharField(max_length=255, blank=True)
    period_start = models.DateField()
    period_end = models.DateField()
    numerator = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    denominator = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    value = models.DecimalField(max_digits=18, decimal_places=6)
    goal = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    attainment = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    status = models.CharField(max_length=20, blank=True)
    unit = models.CharField(max_length=50, blank=True)
    fmt = models.CharField(max_length=20, blank=True)
    prior_period_value = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    peer_value = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    source_record_count = models.PositiveIntegerField(default=0)
    evidence_summary = models.JSONField(default=dict, blank=True)
    lifecycle_state = models.CharField(max_length=20, choices=LifecycleState.choices, default=LifecycleState.PUBLISHED, db_index=True)

    class Meta:
        ordering = ["kpi__code", "scope_type", "scope_key"]
        unique_together = [("calculation_run", "kpi", "scope_type", "scope_key", "period_start", "period_end")]
        indexes = [
            models.Index(fields=["scope_type", "scope_key"], name="kpiresult_scope_idx"),
            models.Index(
                fields=["kpi", "scope_type", "scope_key", "lifecycle_state", "-period_start"],
                name="kpiresult_latest_idx",
            ),
            # Same reasoning as measureresult_created_idx above.
            models.Index(
                fields=["kpi", "scope_type", "scope_key", "lifecycle_state", "period_start", "-created_at"],
                name="kpiresult_created_idx",
            ),
        ]


class KpiResultEvidence(ManagedModel):
    kpi_result = models.ForeignKey(KpiResult, on_delete=models.CASCADE, related_name="evidence_items")
    lineage_record = models.ForeignKey(CanonicalLineageRecord, on_delete=models.SET_NULL, null=True, blank=True, related_name="kpi_evidence_items")
    evidence_type = models.CharField(max_length=50)
    entity_code = models.CharField(max_length=100)
    record_pk = models.CharField(max_length=100)
    contribution_amount = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["entity_code", "record_pk"]


class RcaFinding(ManagedModel):
    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.CASCADE, related_name="rca_findings")
    kpi_result = models.ForeignKey(KpiResult, on_delete=models.CASCADE, related_name="rca_findings", null=True, blank=True)
    driver_code = models.CharField(max_length=100)
    title = models.CharField(max_length=255)
    confidence_score = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    impact_amount = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    impact_unit = models.CharField(max_length=50, blank=True)
    evidence_payload = models.JSONField(default=dict, blank=True)
    recommendation_payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-confidence_score", "driver_code"]
        indexes = [
            models.Index(fields=["driver_code", "-created_at"], name="rcafinding_latest_idx"),
        ]
