from django.db import models

from edns_core.models import ManagedModel
from edns_engine.models import CalculationRun
from edns_ingestion.models import StagedRecord, UploadBatch
from edns_metadata.models import CanonicalEntityDefinition


class NodeType(models.TextChoices):
    FIELD = "field", "Field"
    MEASURE = "measure", "Measure"
    KPI = "kpi", "KPI"
    SIGNAL = "signal", "Signal"
    SITUATION = "situation", "Situation"
    FORECAST_MODEL = "forecast_model", "Forecast Model"
    RECOMMENDATION = "recommendation", "Recommendation"


class RowHashIndex(ManagedModel):
    """Latest known content hash per (canonical_entity, business_key) -- the "previous_hash"
    lookup for change detection. Kept as a side table rather than a column on all 16 canonical
    models."""

    canonical_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.CASCADE, related_name="row_hash_indexes")
    source_record_key = models.CharField(max_length=255)
    current_hash = models.CharField(max_length=64)
    canonical_record_pk = models.CharField(max_length=100, blank=True)

    class Meta:
        unique_together = [("canonical_entity", "source_record_key")]
        indexes = [models.Index(fields=["canonical_entity", "source_record_key"], name="rowhash_entity_key_idx")]


class ChangeRecord(ManagedModel):
    class ChangeType(models.TextChoices):
        INSERT = "insert", "Insert"
        UPDATE = "update", "Update"
        DELETE = "delete", "Delete"
        UNCHANGED = "unchanged", "Unchanged"

    upload_batch = models.ForeignKey(UploadBatch, on_delete=models.CASCADE, related_name="change_records")
    canonical_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.CASCADE, related_name="change_records")
    source_record_key = models.CharField(max_length=255)
    source_record_hash = models.CharField(max_length=64)
    previous_hash = models.CharField(max_length=64, blank=True)
    change_type = models.CharField(max_length=20, choices=ChangeType.choices, db_index=True)
    changed_fields = models.JSONField(default=list, blank=True)
    canonical_record_pk = models.CharField(max_length=100, blank=True)
    staged_record = models.ForeignKey(StagedRecord, on_delete=models.SET_NULL, null=True, blank=True, related_name="change_records")
    detected_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-detected_at"]
        indexes = [
            models.Index(fields=["upload_batch", "change_type"], name="changerec_batch_type_idx"),
            models.Index(fields=["canonical_entity", "source_record_key"], name="changerec_entity_key_idx"),
        ]


class DependencyEdge(ManagedModel):
    """Generic typed dependency graph: from_node DEPENDS ON to_node (to_node changing impacts
    from_node). Deliberately a single generic table (not one junction table per node-type pair)
    so impact-analysis traversal is one query shape regardless of hop type."""

    from_node_type = models.CharField(max_length=20, choices=NodeType.choices)
    from_node_key = models.CharField(max_length=150)
    to_node_type = models.CharField(max_length=20, choices=NodeType.choices)
    to_node_key = models.CharField(max_length=150)

    class Meta:
        unique_together = [("from_node_type", "from_node_key", "to_node_type", "to_node_key")]
        indexes = [
            models.Index(fields=["to_node_type", "to_node_key"], name="depedge_to_idx"),
            models.Index(fields=["from_node_type", "from_node_key"], name="depedge_from_idx"),
        ]


class PeriodPropagationRule(ManagedModel):
    """Which related entity's period must reopen when this entity changes (e.g. a
    RemittanceAllocation change reopens its Claim's cohort period). Kept separate from
    EntityRelationship (query-join metadata) since period-cascade direction is a distinct
    concern from join semantics."""

    from_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.CASCADE, related_name="period_propagation_rules_from")
    to_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.CASCADE, related_name="period_propagation_rules_to")
    via_field_code = models.CharField(max_length=100)
    entity_relationship = models.ForeignKey("edns_metadata.EntityRelationship", on_delete=models.SET_NULL, null=True, blank=True, related_name="period_propagation_rules")

    class Meta:
        unique_together = [("from_entity", "to_entity", "via_field_code")]


class ImpactAssessment(ManagedModel):
    upload_batch = models.ForeignKey(UploadBatch, on_delete=models.CASCADE, related_name="impact_assessments")
    change_records = models.ManyToManyField(ChangeRecord, blank=True, related_name="impact_assessments")
    definition_type = models.CharField(max_length=20, choices=NodeType.choices)
    definition_key = models.CharField(max_length=150)
    scope_type = models.CharField(max_length=50)
    scope_key = models.CharField(max_length=100)
    period_start = models.DateField()
    period_end = models.DateField()
    as_of = models.DateTimeField()
    reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]
        unique_together = [("upload_batch", "definition_type", "definition_key", "scope_type", "scope_key", "period_start", "period_end")]
        indexes = [models.Index(fields=["definition_type", "definition_key"], name="impact_def_idx")]


class RecalculationTask(ManagedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    class Priority(models.TextChoices):
        HIGH = "high", "High"
        MEDIUM = "medium", "Medium"
        LOW = "low", "Low"

    upload_batch = models.ForeignKey(UploadBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name="recalculation_tasks")
    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.SET_NULL, null=True, blank=True, related_name="recalculation_tasks")
    impact_assessments = models.ManyToManyField(ImpactAssessment, blank=True, related_name="tasks")
    definition_type = models.CharField(max_length=20, choices=NodeType.choices)
    definition_key = models.CharField(max_length=150)
    scope_type = models.CharField(max_length=50)
    scope_key = models.CharField(max_length=100)
    period_start = models.DateField()
    period_end = models.DateField()
    as_of = models.DateTimeField()
    reason = models.CharField(max_length=255, blank=True)
    priority = models.CharField(max_length=10, choices=Priority.choices, default=Priority.MEDIUM)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["priority", "-created_at"]
        unique_together = [("upload_batch", "definition_type", "definition_key", "scope_type", "scope_key", "period_start", "period_end")]
        indexes = [models.Index(fields=["status"], name="recalctask_status_idx")]


class ResultInvalidation(ManagedModel):
    class ResultType(models.TextChoices):
        MEASURE_RESULT = "measure_result", "Measure Result"
        KPI_RESULT = "kpi_result", "KPI Result"
        SIGNAL_OCCURRENCE = "signal_occurrence", "Signal Occurrence"
        SITUATION_OCCURRENCE = "situation_occurrence", "Situation Occurrence"
        FORECAST_RESULT = "forecast_result", "Forecast Result"
        RECOMMENDATION_INSTANCE = "recommendation_instance", "Recommendation Instance"

    result_type = models.CharField(max_length=30, choices=ResultType.choices)
    result_id = models.UUIDField()
    superseded_by_calculation_run = models.ForeignKey(CalculationRun, on_delete=models.SET_NULL, null=True, blank=True, related_name="invalidations")
    recalculation_task = models.ForeignKey(RecalculationTask, on_delete=models.SET_NULL, null=True, blank=True, related_name="invalidations")
    invalidated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-invalidated_at"]
        indexes = [models.Index(fields=["result_type", "result_id"], name="resultinval_type_id_idx")]
