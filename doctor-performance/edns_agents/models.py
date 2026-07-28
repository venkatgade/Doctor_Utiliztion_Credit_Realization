from django.db import models

from edns_core.models import ManagedModel
from edns_engine.models import CalculationRun
from edns_intelligence.models import ActionTask, RecommendationInstance, SituationOccurrence


class AgentDefinition(ManagedModel):
    class AgentType(models.TextChoices):
        NARRATIVE = "narrative", "Narrative"
        RCA = "rca", "RCA"
        FORECAST = "forecast", "Forecast"
        RECOMMENDATION = "recommendation", "Recommendation"
        ORCHESTRATION = "orchestration", "Orchestration"

    code = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=255)
    agent_type = models.CharField(max_length=30, choices=AgentType.choices)
    description = models.TextField(blank=True)
    execution_policy = models.JSONField(default=dict, blank=True)
    prompt_template = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["agent_type", "code"]


class AgentSkillBinding(ManagedModel):
    agent = models.ForeignKey(AgentDefinition, on_delete=models.CASCADE, related_name="skills")
    skill_code = models.CharField(max_length=100)
    config = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["agent__code", "skill_code"]
        unique_together = [("agent", "skill_code")]


class AgentRun(ManagedModel):
    class Status(models.TextChoices):
        PLANNED = "planned", "Planned"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    agent = models.ForeignKey(AgentDefinition, on_delete=models.PROTECT, related_name="runs")
    calculation_run = models.ForeignKey(CalculationRun, on_delete=models.CASCADE, related_name="agent_runs")
    situation = models.ForeignKey(SituationOccurrence, on_delete=models.SET_NULL, null=True, blank=True, related_name="agent_runs")
    recommendation = models.ForeignKey(RecommendationInstance, on_delete=models.SET_NULL, null=True, blank=True, related_name="agent_runs")
    action_task = models.ForeignKey(ActionTask, on_delete=models.SET_NULL, null=True, blank=True, related_name="agent_runs")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PLANNED)
    input_payload = models.JSONField(default=dict, blank=True)
    output_payload = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    error_summary = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]


class AgentArtifact(ManagedModel):
    agent_run = models.ForeignKey(AgentRun, on_delete=models.CASCADE, related_name="artifacts")
    artifact_type = models.CharField(max_length=50)
    title = models.CharField(max_length=255)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["artifact_type", "title"]
