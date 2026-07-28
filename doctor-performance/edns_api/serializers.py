from rest_framework import serializers

from edns_engine.models import CalculationRun
from edns_ingestion.models import UploadBatch


class UploadBatchCreateSerializer(serializers.Serializer):
    file = serializers.FileField(required=False)
    files = serializers.ListField(child=serializers.FileField(), required=False, allow_empty=True)
    sourceSystemCode = serializers.CharField(required=False, allow_blank=True)
    metadata = serializers.JSONField(required=False)


class CalculationRunCreateSerializer(serializers.Serializer):
    uploadId = serializers.CharField()
    modules = serializers.ListField(child=serializers.CharField(), min_length=1)
    periodStart = serializers.DateField()
    periodEnd = serializers.DateField()
    asOfDate = serializers.DateField()
    mode = serializers.ChoiceField(choices=["incremental", "full"], default="incremental")

    def validate_uploadId(self, value):
        if not UploadBatch.objects.filter(upload_id=value).exists():
            raise serializers.ValidationError("Unknown upload ID.")
        return value


class CalculationRunResponseSerializer(serializers.ModelSerializer):
    class Meta:
        model = CalculationRun
        fields = [
            "run_id",
            "status",
            "records_processed",
            "measures_computed",
            "kpis_computed",
            "signals_detected",
            "situations_formed",
            "forecasts_generated",
            "recommendations_generated",
            "agent_runs_triggered",
            "rca_hypotheses_evaluated",
            "duration_ms",
        ]
