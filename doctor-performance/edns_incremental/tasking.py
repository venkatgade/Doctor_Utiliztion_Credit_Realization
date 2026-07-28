from django.utils import timezone

from .models import RecalculationTask


class TaskGenerationService:
    @staticmethod
    def generate(impact_assessments):
        """Idempotent: unique_together on RecalculationTask (same 7-tuple as ImpactAssessment)
        means re-running task generation for the same batch never creates duplicates."""
        tasks = []
        for assessment in impact_assessments:
            task, _created = RecalculationTask.objects.get_or_create(
                upload_batch=assessment.upload_batch,
                definition_type=assessment.definition_type,
                definition_key=assessment.definition_key,
                scope_type=assessment.scope_type,
                scope_key=assessment.scope_key,
                period_start=assessment.period_start,
                period_end=assessment.period_end,
                defaults={"as_of": assessment.as_of, "reason": assessment.reason},
            )
            task.impact_assessments.add(assessment)
            tasks.append(task)
        return tasks

    @staticmethod
    def mark_running(tasks):
        now = timezone.now()
        RecalculationTask.objects.filter(id__in=[t.id for t in tasks]).update(status=RecalculationTask.Status.RUNNING, started_at=now, updated_at=now)

    @staticmethod
    def mark_done(tasks, calculation_run):
        RecalculationTask.objects.filter(id__in=[t.id for t in tasks]).update(status=RecalculationTask.Status.DONE, calculation_run=calculation_run, completed_at=timezone.now(), updated_at=timezone.now())

    @staticmethod
    def mark_failed(tasks, error):
        now = timezone.now()
        for task in tasks:
            task.status = RecalculationTask.Status.FAILED
            task.attempts += 1
            task.last_error = str(error)[:2000]
            task.completed_at = now
            task.save(update_fields=["status", "attempts", "last_error", "completed_at", "updated_at"])
