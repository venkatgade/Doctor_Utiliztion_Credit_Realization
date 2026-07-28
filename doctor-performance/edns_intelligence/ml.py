import math
from dataclasses import dataclass
from statistics import mean

import numpy as np
from numpy.linalg import LinAlgError
from django.utils import timezone

from edns_agents.models import AgentSkillBinding
from edns_engine.models import KpiResult
from edns_intelligence.models import ActionTask, ForecastModelDefinition


@dataclass
class ForecastArtifact:
    slope: float
    intercept: float
    mae: float
    rmse: float
    train_points: int
    validation_points: int


class MlLifecycleService:
    @staticmethod
    def train_forecast_artifact(model_definition: ForecastModelDefinition, *, kpi_code=None, scope_type=None, scope_key=None):
        qs = KpiResult.objects.all().order_by("period_start")
        if kpi_code:
            qs = qs.filter(kpi__code=kpi_code)
        if scope_type:
            qs = qs.filter(scope_type=scope_type)
        if scope_key:
            qs = qs.filter(scope_key=scope_key)
        values = [float(v) for v in qs.values_list("value", flat=True) if v is not None]
        if len(values) < 2:
            artifact = ForecastArtifact(0.0, values[0] if values else 0.0, 0.0, 0.0, len(values), 0)
            MlLifecycleService._persist_forecast_artifact(model_definition, artifact, kpi_code, scope_type, scope_key)
            return artifact
        split = max(2, int(len(values) * 0.7)) if len(values) >= 3 else len(values)
        train_y = np.array(values[:split], dtype=float)
        val_y = np.array(values[split:], dtype=float)
        if len(train_y) < 2 or np.allclose(train_y, train_y[0]):
            artifact = ForecastArtifact(0.0, float(train_y[-1] if len(train_y) else values[-1]), 0.0, 0.0, len(train_y), len(val_y))
            MlLifecycleService._persist_forecast_artifact(model_definition, artifact, kpi_code, scope_type, scope_key)
            return artifact
        x_train = np.arange(len(train_y), dtype=float)
        try:
            slope, intercept = np.polyfit(x_train, train_y, 1)
        except LinAlgError:
            artifact = ForecastArtifact(0.0, float(train_y[-1]), 0.0, 0.0, len(train_y), len(val_y))
            MlLifecycleService._persist_forecast_artifact(model_definition, artifact, kpi_code, scope_type, scope_key)
            return artifact
        if len(val_y) > 0:
            x_val = np.arange(len(train_y), len(train_y) + len(val_y), dtype=float)
            preds = intercept + slope * x_val
            mae = float(np.mean(np.abs(preds - val_y)))
            rmse = float(np.sqrt(np.mean((preds - val_y) ** 2)))
        else:
            mae = 0.0
            rmse = 0.0
        artifact = ForecastArtifact(float(slope), float(intercept), mae, rmse, len(train_y), len(val_y))
        MlLifecycleService._persist_forecast_artifact(model_definition, artifact, kpi_code, scope_type, scope_key)
        return artifact

    @staticmethod
    def predict_next(artifact: ForecastArtifact, history_length: int):
        return artifact.intercept + artifact.slope * history_length

    @staticmethod
    def _persist_forecast_artifact(model_definition, artifact, kpi_code, scope_type, scope_key):
        execution = model_definition.execution_config or {}
        artifacts = execution.get("artifacts", {})
        key = "::".join([part or "*" for part in [kpi_code, scope_type, scope_key]])
        artifacts[key] = {
            "type": "linear_trend",
            "slope": artifact.slope,
            "intercept": artifact.intercept,
            "mae": artifact.mae,
            "rmse": artifact.rmse,
            "trainPoints": artifact.train_points,
            "validationPoints": artifact.validation_points,
            "trainedAt": timezone.now().isoformat(),
        }
        execution["artifacts"] = artifacts
        execution["lifecycle"] = {
            "lastTrainAt": timezone.now().isoformat(),
            "status": "validated",
            "modelFamily": model_definition.model_type,
        }
        model_definition.execution_config = execution
        model_definition.save(update_fields=["execution_config", "updated_at"])

    @staticmethod
    def train_action_outcome_memory(skill_binding: AgentSkillBinding):
        actions = ActionTask.objects.filter(status=ActionTask.Status.COMPLETED, recommendation__isnull=False).select_related(
            "recommendation__recommendation_definition",
            "recommendation__situation",
        )
        global_patterns = {}
        contextual_patterns = {}
        for action in actions:
            rec = action.recommendation
            rec_code = rec.recommendation_definition.code
            situation = rec.situation
            domain = rec.recommendation_definition.domain
            scope_type = situation.scope_type if situation else "global"
            owner = action.owner_role
            expected = float(action.expected_recovery_amount or 0)
            actual = float(action.actual_recovery_amount or 0)
            recovery_ratio = (actual / expected) if expected > 0 else 1.0
            completed = action.history.filter(to_status=ActionTask.Status.COMPLETED).order_by("changed_at").first()
            cycle_hours = ((completed.changed_at - action.created_at).total_seconds() / 3600.0) if completed else 0.0
            success = 1.0 if recovery_ratio >= 0.6 else 0.0
            MlLifecycleService._accumulate(global_patterns, (rec_code,), recovery_ratio, cycle_hours, success)
            MlLifecycleService._accumulate(contextual_patterns, (rec_code, domain, scope_type, owner), recovery_ratio, cycle_hours, success)
        skill_binding.config = {
            **(skill_binding.config or {}),
            "patterns": MlLifecycleService._finalize(global_patterns),
            "contextualPatterns": MlLifecycleService._finalize(contextual_patterns),
            "trainedAt": timezone.now().isoformat(),
            "status": "validated",
            "modelType": "contextual_outcome_memory",
        }
        skill_binding.save(update_fields=["config", "updated_at"])
        return skill_binding.config

    @staticmethod
    def contextual_score(memory, recommendation_code, *, domain=None, scope_type=None, owner_role=None):
        contextual = memory.get("contextualPatterns", {})
        keys = [
            "::".join([recommendation_code or "*", domain or "*", scope_type or "*", owner_role or "*"]),
            "::".join([recommendation_code or "*", domain or "*", scope_type or "*", "*"]),
        ]
        for key in keys:
            if key in contextual:
                item = contextual[key]
                return float(item.get("score", 1.0)), item
        base = memory.get("patterns", {}).get(recommendation_code, {})
        return float(base.get("score", 1.0)), base

    @staticmethod
    def _accumulate(target, key_parts, recovery_ratio, cycle_hours, success):
        key = "::".join(key_parts)
        bucket = target.setdefault(key, {"recovery": [], "cycle": [], "success": []})
        bucket["recovery"].append(recovery_ratio)
        bucket["cycle"].append(cycle_hours)
        bucket["success"].append(success)

    @staticmethod
    def _finalize(target):
        finalized = {}
        for key, bucket in target.items():
            success_rate = mean(bucket["success"]) if bucket["success"] else 0.0
            recovery_ratio = mean(bucket["recovery"]) if bucket["recovery"] else 0.0
            cycle = mean(bucket["cycle"]) if bucket["cycle"] else 0.0
            score = max(0.6, min(1.4, 0.8 + success_rate * 0.4 + min(recovery_ratio, 1.0) * 0.2 - min(cycle / 240.0, 0.2)))
            finalized[key] = {
                "successRate": success_rate,
                "avgRecoveryRatio": recovery_ratio,
                "avgCycleHours": cycle,
                "sampleSize": len(bucket["success"]),
                "score": score,
                "updatedAt": timezone.now().isoformat(),
            }
        return finalized
