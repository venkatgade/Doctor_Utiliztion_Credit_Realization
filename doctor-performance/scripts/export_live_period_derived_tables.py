import argparse
import csv
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from edns_engine.models import CalculationRun, KpiResult, MeasureResult, RcaFinding
from edns_intelligence.models import SignalOccurrence, SituationOccurrence


def parse_args():
    parser = argparse.ArgumentParser(
        description="Export live derived EDNS database tables for a specific completed run."
    )
    parser.add_argument("--run-id", required=True, help="CalculationRun.run_id to export.")
    parser.add_argument("--output-dir", required=True, help="Directory where the export should be written.")
    return parser.parse_args()


def local_fields(model):
    return [field.attname for field in model._meta.fields]


def dump_queryset(path, queryset, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(fields)
        for obj in queryset.iterator(chunk_size=2000):
            row = []
            for field in fields:
                value = getattr(obj, field)
                if hasattr(value, "isoformat"):
                    value = value.isoformat()
                row.append(value)
            writer.writerow(row)


def main():
    args = parse_args()
    run = CalculationRun.objects.get(run_id=args.run_id)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    exports = [
        ("calculation_run.csv", CalculationRun.objects.filter(id=run.id), CalculationRun),
        ("measure_result.csv", MeasureResult.objects.filter(calculation_run=run).order_by("measure__code", "scope_type", "scope_key", "period_start"), MeasureResult),
        ("kpi_result.csv", KpiResult.objects.filter(calculation_run=run).order_by("kpi__code", "scope_type", "scope_key", "period_start"), KpiResult),
        ("signal_occurrence.csv", SignalOccurrence.objects.filter(calculation_run=run).order_by("-confidence_score", "scope_type", "scope_key"), SignalOccurrence),
        ("situation_occurrence.csv", SituationOccurrence.objects.filter(calculation_run=run).order_by("-confidence_score", "scope_type", "scope_key"), SituationOccurrence),
        ("rca_finding.csv", RcaFinding.objects.filter(calculation_run=run).order_by("-confidence_score", "driver_code"), RcaFinding),
    ]

    counts = {}
    for filename, queryset, model in exports:
        dump_queryset(output_dir / filename, queryset, local_fields(model))
        counts[filename] = queryset.count()

    manifest = {
        "extractType": "live_derived_db_tables",
        "runId": run.run_id,
        "periodStart": str(run.period_start),
        "periodEnd": str(run.period_end),
        "asOfDate": str(run.as_of_date),
        "note": (
            "These are live DB-derived tables for the deployed EDNS run. "
            "They cover the computed layers referenced as derived_db_table / derived_db in the verification files."
        ),
        "tables": counts,
    }
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (output_dir / "README.txt").write_text(
        "Live derived DB tables export for EDNS verification.\n"
        f"Run ID: {run.run_id}\n"
        f"Period: {run.period_start} to {run.period_end}\n"
        f"As of: {run.as_of_date}\n"
        "Includes CalculationRun, MeasureResult, KpiResult, SignalOccurrence, SituationOccurrence, and RcaFinding.\n"
    )


if __name__ == "__main__":
    main()
