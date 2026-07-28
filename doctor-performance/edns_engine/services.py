from datetime import datetime
from pathlib import Path
from uuid import uuid4

from django.utils import timezone

from edns_ingestion.models import UploadBatch
from edns_metadata.models import KpiVersion, MeasureVersion

from .demo_pipeline import DATASET_ZIP, DemoComputationEngine
from .generic_pipeline import GenericComputationEngine
from .models import CalculationRun


class ComputationRunService:
    @staticmethod
    def create_run(*, upload_batch, modules, period_start, period_end, as_of_date, mode="incremental"):
        """mode="incremental" (default): detect what changed and recompute only the affected
        measures/KPIs/signals/situations/scopes/periods (edns_incremental.engine). mode="full":
        the original, unmodified full-dataset recompute -- retained for formula/mapping changes,
        historical correction, backfill, or an administrator-triggered rebuild. The demo/synthetic
        dataset path is untouched either way; it always runs its own full engine."""
        source_path = None
        if upload_batch and upload_batch.uploaded_file:
            source_path = upload_batch.uploaded_file.path
        elif upload_batch and upload_batch.metadata:
            source_path = upload_batch.metadata.get("sourcePath")
        is_demo_dataset = bool(source_path) and Path(source_path).name == Path(DATASET_ZIP).name and not upload_batch.uploaded_file

        if not is_demo_dataset and mode == "incremental":
            from edns_incremental.engine import IncrementalComputationEngine

            return IncrementalComputationEngine(upload_batch).run()

        execution_plan = {
            "validate_grain": True,
            "validate_joins": True,
            "validate_units": True,
            "validate_formula_dependencies": True,
            "validate_lineage": True,
            "measure_versions": list(MeasureVersion.objects.filter(is_active=True).values_list("measure__code", flat=True)),
            "kpi_versions": list(KpiVersion.objects.filter(is_active=True).values_list("kpi__code", flat=True)),
            "phases": [
                "validation",
                "mapping",
                "canonical-load",
                "measure-computation",
                "kpi-computation",
                "signal-detection",
                "situation-composition",
                "rca",
                "forecast",
                "recommendation",
                "action-orchestration",
                "agent-execution",
                "projection",
                "action-learning",
            ],
        }
        run = CalculationRun.objects.create(
            run_id=f"run_{datetime.utcnow():%Y%m%d_%H%M%S}_{uuid4().hex[:6]}",
            upload_batch=upload_batch,
            modules=modules,
            period_start=period_start,
            period_end=period_end,
            as_of_date=as_of_date,
            status=CalculationRun.Status.RUNNING,
            execution_plan=execution_plan,
        )
        try:
            if is_demo_dataset:
                engine = DemoComputationEngine(source_path or DATASET_ZIP)
                return engine.run(upload_batch, run)
            engine = GenericComputationEngine(upload_batch)
            return engine.run(run)
        except Exception as exc:
            # Full/demo mode has no internal try/except (unlike the incremental engine, which
            # already catches its own failures) -- without this, a compute error here would
            # propagate as an unhandled 500 instead of a graceful {"status":"failed","error":...}.
            run.status = CalculationRun.Status.FAILED
            run.error_summary = {"message": str(exc)[:2000]}
            run.completed_at = timezone.now()
            run.save(update_fields=["status", "error_summary", "completed_at", "updated_at"])
            return run

    @staticmethod
    def latest_completed_run():
        return CalculationRun.objects.filter(status=CalculationRun.Status.COMPLETED).order_by("-completed_at", "-created_at").first()
