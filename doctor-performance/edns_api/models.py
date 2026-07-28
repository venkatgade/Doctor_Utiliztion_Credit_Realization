from django.conf import settings
from django.db import models

from edns_core.models import ManagedModel
from edns_engine.models import CalculationRun


class NotificationRecord(ManagedModel):
    class Severity(models.TextChoices):
        HIGH = "high", "High"
        MED = "med", "Medium"
        LOW = "low", "Low"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"

    notification_id = models.CharField(max_length=100, unique=True)
    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.CASCADE, related_name="notifications")
    title = models.CharField(max_length=255)
    detail = models.TextField()
    severity = models.CharField(max_length=20, choices=Severity.choices)
    module = models.CharField(max_length=50)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]


class ReportJob(ManagedModel):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    job_id = models.CharField(max_length=100, unique=True)
    template_id = models.CharField(max_length=100)
    format = models.CharField(max_length=20)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    params = models.JSONField(default=dict, blank=True)
    download_url = models.CharField(max_length=500, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class ControlCentrePreference(ManagedModel):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="control_centre_preference")
    pinned = models.JSONField(default=list, blank=True)
    added = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["user_id"]
