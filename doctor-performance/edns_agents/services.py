from edns_agents.models import AgentDefinition, AgentSkillBinding
from edns_engine.models import CalculationRun
from edns_intelligence.models import ActionStatusHistory, ActionTask
from edns_intelligence.ml import MlLifecycleService


class AgentPlanner:
    @staticmethod
    def build_phase_summary(run: CalculationRun):
        return {
            "definitions": AgentDefinition.objects.filter(is_active=True).count(),
            "runs": run.agent_runs.count(),
        }


class AgentLearningService:
    SKILL_CODE = "action-learning-memory"

    @classmethod
    def refresh_memory(cls):
        config = {}
        for agent in AgentDefinition.objects.filter(is_active=True):
            binding, _ = AgentSkillBinding.objects.get_or_create(agent=agent, skill_code=cls.SKILL_CODE, defaults={"config": {}})
            config = MlLifecycleService.train_action_outcome_memory(binding)
        return config.get("patterns", {}) if config else {}

    @classmethod
    def current_memory(cls):
        binding = AgentSkillBinding.objects.filter(skill_code=cls.SKILL_CODE).order_by("-updated_at").first()
        if not binding:
            return {}
        return binding.config or {}

    @classmethod
    def recommendation_multiplier(cls, recommendation_code, *, domain=None, scope_type=None, owner_role=None):
        memory = cls.current_memory()
        score, _ = MlLifecycleService.contextual_score(memory, recommendation_code, domain=domain, scope_type=scope_type, owner_role=owner_role)
        return score

    @classmethod
    def recommendation_learning_snapshot(cls, recommendation_code, *, domain=None, scope_type=None, owner_role=None):
        memory = cls.current_memory()
        _, pattern = MlLifecycleService.contextual_score(memory, recommendation_code, domain=domain, scope_type=scope_type, owner_role=owner_role)
        return pattern or {}

    @classmethod
    def update_action_outcome(cls, action: ActionTask, *, status=None, actual_recovery_amount=None, owner_name="", approver_name="", closure_evidence=None, notes=""):
        previous = action.status
        changed = False
        if status and status != action.status:
            action.status = status
            changed = True
        if actual_recovery_amount is not None:
            action.actual_recovery_amount = actual_recovery_amount
            changed = True
        if owner_name:
            action.owner_name = owner_name
            changed = True
        if approver_name:
            action.approver_name = approver_name
            changed = True
        if closure_evidence is not None:
            action.closure_evidence = closure_evidence
            changed = True
        if changed:
            action.save()
        if status:
            ActionStatusHistory.objects.create(action_task=action, from_status=previous, to_status=status, notes=notes or "Action updated through API")
        if action.status == ActionTask.Status.COMPLETED:
            cls.refresh_memory()
        return action
