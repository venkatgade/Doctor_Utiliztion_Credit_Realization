from celery import shared_task


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def run_incremental_recomputation(self, upload_batch_id):
    """Celery dispatch layer only -- the actual planner (IncrementalComputationEngine.run) is a
    plain synchronous function with no Celery dependency, so tests and the API's synchronous
    call path (edns_engine.services.ComputationRunService.create_run) both call it directly
    without needing a broker. This task exists purely so callers who want async execution have
    somewhere to dispatch to."""
    from edns_ingestion.models import UploadBatch

    from .engine import IncrementalComputationEngine

    upload_batch = UploadBatch.objects.get(pk=upload_batch_id)
    run = IncrementalComputationEngine(upload_batch).run()
    return {"runId": run.run_id, "status": run.status}
