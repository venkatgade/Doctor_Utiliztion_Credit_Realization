from django.db import models

from edns_core.models import ManagedModel
from edns_engine.models import CalculationRun, KpiResult


class SignalDefinition(ManagedModel):
    class SignalType(models.TextChoices):
        DETERMINISTIC = "deterministic", "Deterministic"
        STATISTICAL = "statistical", "Statistical"
        DRIFT = "drift", "Drift"
        PREDICTIVE = "predictive", "Predictive"

    code = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=255)
    signal_type = models.CharField(max_length=20, choices=SignalType.choices)
    domain = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    condition_dsl = models.JSONField(default=dict, blank=True)
    severity_policy = models.JSONField(default=dict, blank=True)
    confidence_policy = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["domain", "code"]


class SignalOccurrence(ManagedModel):
    class Severity(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"
        CRITICAL = "critical", "Critical"

    signal_definition = models.ForeignKey(SignalDefinition, on_delete=models.PROTECT, related_name="occurrences")
    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.CASCADE, related_name="signals")
    kpi_result = models.ForeignKey(KpiResult, on_delete=models.SET_NULL, null=True, blank=True, related_name="signals")
    scope_type = models.CharField(max_length=50)
    scope_key = models.CharField(max_length=100)
    scope_label = models.CharField(max_length=255, blank=True)
    severity = models.CharField(max_length=20, choices=Severity.choices)
    confidence_score = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    observed_value = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    threshold_value = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    impact_amount = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    impact_unit = models.CharField(max_length=50, blank=True)
    evidence_payload = models.JSONField(default=dict, blank=True)
    occurred_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-confidence_score", "-occurred_at"]


class SituationDefinition(ManagedModel):
    code = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=255)
    domain = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    composition_rule = models.JSONField(default=dict, blank=True)
    severity_policy = models.JSONField(default=dict, blank=True)
    owner_role = models.CharField(max_length=100, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["domain", "code"]


class SituationOccurrence(ManagedModel):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"
        RESOLVED = "resolved", "Resolved"
        DISMISSED = "dismissed", "Dismissed"

    situation_definition = models.ForeignKey(SituationDefinition, on_delete=models.PROTECT, related_name="occurrences")
    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.CASCADE, related_name="situations")
    scope_type = models.CharField(max_length=50)
    scope_key = models.CharField(max_length=100)
    scope_label = models.CharField(max_length=255, blank=True)
    title = models.CharField(max_length=255)
    severity = models.CharField(max_length=20, default="medium")
    confidence_score = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    impact_amount = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    impact_unit = models.CharField(max_length=50, blank=True)
    summary = models.TextField(blank=True)
    evidence_payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-confidence_score", "title"]
        indexes = [
            models.Index(
                fields=["situation_definition", "scope_type", "scope_key", "-created_at"],
                name="situation_latest_idx",
            ),
        ]


class SituationEvidence(ManagedModel):
    situation = models.ForeignKey(SituationOccurrence, on_delete=models.CASCADE, related_name="evidence_items")
    signal = models.ForeignKey(SignalOccurrence, on_delete=models.SET_NULL, null=True, blank=True, related_name="situation_evidence")
    evidence_type = models.CharField(max_length=50)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["evidence_type"]


class ForecastModelDefinition(ManagedModel):
    class ModelType(models.TextChoices):
        RULE_BASED = "rule_based", "Rule Based"
        TIME_SERIES = "time_series", "Time Series"
        REGRESSION = "regression", "Regression"
        CLASSIFICATION = "classification", "Classification"

    code = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=255)
    model_type = models.CharField(max_length=30, choices=ModelType.choices)
    target_code = models.CharField(max_length=100)
    feature_spec = models.JSONField(default=dict, blank=True)
    execution_config = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code"]


class ForecastRun(ManagedModel):
    class Status(models.TextChoices):
        PLANNED = "planned", "Planned"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.CASCADE, related_name="forecast_runs")
    model_definition = models.ForeignKey(ForecastModelDefinition, on_delete=models.PROTECT, related_name="runs")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PLANNED)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    metrics_payload = models.JSONField(default=dict, blank=True)
    error_summary = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]


class ForecastResult(ManagedModel):
    forecast_run = models.ForeignKey(ForecastRun, on_delete=models.CASCADE, related_name="results")
    kpi_result = models.ForeignKey(KpiResult, on_delete=models.SET_NULL, null=True, blank=True, related_name="forecast_results")
    scope_type = models.CharField(max_length=50)
    scope_key = models.CharField(max_length=100)
    horizon_label = models.CharField(max_length=50)
    forecast_period = models.DateField()
    predicted_value = models.DecimalField(max_digits=18, decimal_places=6)
    ci_low = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    ci_high = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    supporting_features = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["forecast_period", "scope_type", "scope_key"]


class RecommendationDefinition(ManagedModel):
    code = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=255)
    domain = models.CharField(max_length=100)
    eligibility_rule = models.JSONField(default=dict, blank=True)
    action_template = models.JSONField(default=dict, blank=True)
    owner_role = models.CharField(max_length=100, blank=True)
    sla_hours = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["domain", "code"]


class RecommendationInstance(ManagedModel):
    class Priority(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"

    recommendation_definition = models.ForeignKey(RecommendationDefinition, on_delete=models.PROTECT, related_name="instances")
    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.CASCADE, related_name="recommendations")
    situation = models.ForeignKey(SituationOccurrence, on_delete=models.SET_NULL, null=True, blank=True, related_name="recommendations")
    title = models.CharField(max_length=255)
    priority = models.CharField(max_length=20, choices=Priority.choices)
    confidence_score = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    expected_recovery_amount = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    expected_recovery_unit = models.CharField(max_length=50, blank=True)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-confidence_score", "title"]
        indexes = [
            models.Index(fields=["recommendation_definition", "-created_at"], name="recommendation_latest_idx"),
        ]


class ActionTask(ManagedModel):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    recommendation = models.ForeignKey(RecommendationInstance, on_delete=models.SET_NULL, null=True, blank=True, related_name="actions")
    owner_role = models.CharField(max_length=100)
    owner_name = models.CharField(max_length=255, blank=True)
    approver_name = models.CharField(max_length=255, blank=True)
    title = models.CharField(max_length=255)
    due_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    expected_recovery_amount = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    actual_recovery_amount = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    closure_evidence = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["due_at", "title"]


class ActionStatusHistory(ManagedModel):
    action_task = models.ForeignKey(ActionTask, on_delete=models.CASCADE, related_name="history")
    from_status = models.CharField(max_length=20, blank=True)
    to_status = models.CharField(max_length=20)
    changed_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["changed_at"]
