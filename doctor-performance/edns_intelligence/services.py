from edns_engine.models import CalculationRun
from edns_intelligence.models import ForecastModelDefinition, RecommendationDefinition, SignalDefinition, SituationDefinition


class IntelligencePlanner:
    @staticmethod
    def build_phase_summary(run: CalculationRun):
        return {
            "signals": {
                "definitions": SignalDefinition.objects.filter(is_active=True).count(),
                "detected": run.signals.count(),
            },
            "situations": {
                "definitions": SituationDefinition.objects.filter(is_active=True).count(),
                "formed": run.situations.count(),
            },
            "forecasts": {
                "models": ForecastModelDefinition.objects.filter(is_active=True).count(),
                "runs": run.forecast_runs.count(),
            },
            "recommendations": {
                "definitions": RecommendationDefinition.objects.filter(is_active=True).count(),
                "generated": run.recommendations.count(),
            },
        }
