from django.db import models

from edns_core.models import DatasetStampedModel, ManagedModel
from edns_metadata.models import CanonicalEntityDefinition, SourceObject, SourceSystem


class UploadBatch(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        RECEIVED = "received", "Received"
        VALIDATING = "validating", "Validating"
        VALIDATED = "validated", "Validated"
        REJECTED = "rejected", "Rejected"
        MAPPED = "mapped", "Mapped"
        LOADED = "loaded", "Loaded"

    upload_id = models.CharField(max_length=100, unique=True)
    source_system = models.ForeignKey(SourceSystem, on_delete=models.PROTECT, related_name="uploads", null=True, blank=True)
    uploaded_file = models.FileField(upload_to="uploads/%Y/%m/%d", blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RECEIVED)
    sheets_received = models.PositiveIntegerField(default=0)
    rows_received = models.PositiveIntegerField(default=0)
    valid_rows = models.PositiveIntegerField(default=0)
    rejected_rows = models.PositiveIntegerField(default=0)
    validation_summary = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.upload_id


class UploadSheet(ManagedModel):
    class Status(models.TextChoices):
        RECEIVED = "received", "Received"
        VALIDATED = "validated", "Validated"
        REJECTED = "rejected", "Rejected"
        MAPPED = "mapped", "Mapped"

    batch = models.ForeignKey(UploadBatch, on_delete=models.CASCADE, related_name="sheets")
    sheet_name = models.CharField(max_length=255)
    row_count = models.PositiveIntegerField(default=0)
    valid_row_count = models.PositiveIntegerField(default=0)
    rejected_row_count = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RECEIVED)
    schema_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["sheet_name"]
        unique_together = [("batch", "sheet_name")]

    def __str__(self):
        return f"{self.batch.upload_id}:{self.sheet_name}"


class StagedRecord(ManagedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        VALID = "valid", "Valid"
        INVALID = "invalid", "Invalid"
        MAPPED = "mapped", "Mapped"
        LOADED = "loaded", "Loaded"

    batch = models.ForeignKey(UploadBatch, on_delete=models.CASCADE, related_name="staged_records")
    sheet = models.ForeignKey(UploadSheet, on_delete=models.CASCADE, related_name="records", null=True, blank=True)
    source_object = models.ForeignKey(SourceObject, on_delete=models.SET_NULL, null=True, blank=True)
    row_number = models.PositiveIntegerField()
    external_row_id = models.CharField(max_length=255, blank=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    validation_errors = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["row_number"]
        unique_together = [("batch", "sheet", "row_number")]

    def __str__(self):
        return f"{self.batch.upload_id}:{self.row_number}"


class MappingRun(ManagedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    batch = models.ForeignKey(UploadBatch, on_delete=models.CASCADE, related_name="mapping_runs")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    mapped_records = models.PositiveIntegerField(default=0)
    rejected_records = models.PositiveIntegerField(default=0)
    summary = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class CanonicalLineageRecord(ManagedModel):
    class LineageType(models.TextChoices):
        DIRECT = "direct", "Direct"
        DERIVED = "derived", "Derived"
        ENRICHED = "enriched", "Enriched"

    batch = models.ForeignKey(UploadBatch, on_delete=models.CASCADE, related_name="lineage_records")
    staged_record = models.ForeignKey(StagedRecord, on_delete=models.SET_NULL, null=True, blank=True, related_name="lineage_records")
    canonical_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.PROTECT, related_name="lineage_records")
    canonical_record_pk = models.CharField(max_length=100)
    lineage_type = models.CharField(max_length=20, choices=LineageType.choices, default=LineageType.DIRECT)
    evidence_payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["canonical_entity__code", "canonical_record_pk"]
        unique_together = [("canonical_entity", "canonical_record_pk", "staged_record")]
