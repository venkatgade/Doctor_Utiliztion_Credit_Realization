from django.db.models import Q

from edns_engine.formula import FormulaCompiler
from edns_intelligence.models import ForecastModelDefinition, RecommendationDefinition, SignalDefinition, SituationDefinition
from edns_metadata.models import CanonicalEntityDefinition, CanonicalFieldDefinition, KpiDefinition, KpiVersion, MeasureDefinition, MeasureVersion

from .models import DependencyEdge, NodeType, PeriodPropagationRule

PERIOD_ROLE_MAP = {
    ("claim", "service_date"): CanonicalFieldDefinition.PeriodRole.SERVICE,
    ("claim", "submitted_at"): CanonicalFieldDefinition.PeriodRole.SUBMISSION,
    ("payment", "received_at"): CanonicalFieldDefinition.PeriodRole.PAYMENT,
    ("remittance_allocation", "allocated_at"): CanonicalFieldDefinition.PeriodRole.PAYMENT,
    ("billing_charge", "charge_captured_at"): CanonicalFieldDefinition.PeriodRole.EVENT,
    ("op_consultation", "occurred_at"): CanonicalFieldDefinition.PeriodRole.EVENT,
    ("doctor_session", "scheduled_date"): CanonicalFieldDefinition.PeriodRole.EVENT,
}

# (from_entity_code, to_entity_code, via_field_code_on_from_entity) -- which related entity's
# period must reopen when the from_entity changes. This is exactly the "July payment against a
# June claim" case: a RemittanceAllocation change reopens its Claim's service-period cohort.
PERIOD_PROPAGATION_RULES = [
    ("remittance_allocation", "claim", "claim"),
    ("claim_status_event", "claim", "claim"),
]


def _add_edge(from_type, from_key, to_type, to_key):
    DependencyEdge.objects.get_or_create(from_node_type=from_type, from_node_key=from_key, to_node_type=to_type, to_node_key=to_key)


class DependencyGraphBootstrap:
    """Idempotent, metadata-driven population of the DependencyEdge graph -- same get_or_create
    pattern as CanonicalRegistryBootstrap/GenericComputationEngine._seed_defaults. Walks the
    SAME expression_dsl/formula_dsl/condition_dsl/composition_rule/eligibility_rule sources the
    existing engine already reads at runtime; adds no new DSL concepts."""

    @classmethod
    def run(cls):
        cls._seed_period_roles()
        cls._seed_period_propagation_rules()
        cls._sync_measure_edges()
        cls._sync_kpi_edges()
        cls._sync_signal_edges()
        cls._sync_situation_edges()
        cls._sync_forecast_edges()
        cls._sync_recommendation_edges()

    @staticmethod
    def _seed_period_roles():
        for (entity_code, field_code), role in PERIOD_ROLE_MAP.items():
            CanonicalFieldDefinition.objects.filter(entity__code=entity_code, code=field_code).update(period_role=role)

    @staticmethod
    def _seed_period_propagation_rules():
        for from_code, to_code, via_field in PERIOD_PROPAGATION_RULES:
            from_entity = CanonicalEntityDefinition.objects.filter(code=from_code).first()
            to_entity = CanonicalEntityDefinition.objects.filter(code=to_code).first()
            if from_entity and to_entity:
                PeriodPropagationRule.objects.get_or_create(from_entity=from_entity, to_entity=to_entity, via_field_code=via_field)

    @staticmethod
    def _sync_measure_edges():
        measure_codes = set(MeasureDefinition.objects.values_list("code", flat=True))
        for version in MeasureVersion.objects.select_related("measure", "measure__base_entity", "measure__value_field").filter(is_active=True):
            measure = version.measure
            entity_code = measure.base_entity.code
            if measure.value_field:
                _add_edge(NodeType.MEASURE, measure.code, NodeType.FIELD, f"{entity_code}.{measure.value_field.code}")
            refs = FormulaCompiler.references(version.expression_dsl) if version.expression_dsl else set()
            for ref in refs:
                if ref == measure.code:
                    continue
                if ref in measure_codes:
                    _add_edge(NodeType.MEASURE, measure.code, NodeType.MEASURE, ref)
                else:
                    _add_edge(NodeType.MEASURE, measure.code, NodeType.FIELD, f"{entity_code}.{ref}")

    @staticmethod
    def _sync_kpi_edges():
        measure_codes = set(MeasureDefinition.objects.values_list("code", flat=True))
        kpi_codes = set(KpiDefinition.objects.values_list("code", flat=True))
        for version in KpiVersion.objects.select_related("kpi", "kpi__base_entity", "numerator_measure", "denominator_measure").filter(is_active=True):
            kpi = version.kpi
            if version.numerator_measure:
                _add_edge(NodeType.KPI, kpi.code, NodeType.MEASURE, version.numerator_measure.code)
            if version.denominator_measure:
                _add_edge(NodeType.KPI, kpi.code, NodeType.MEASURE, version.denominator_measure.code)
            expression = (version.formula_dsl or {}).get("expression") if isinstance(version.formula_dsl, dict) else None
            expression = expression if expression is not None else version.formula_dsl
            refs = FormulaCompiler.references(expression) if expression else set()
            for ref in refs:
                if ref == kpi.code:
                    continue
                if ref in kpi_codes:
                    _add_edge(NodeType.KPI, kpi.code, NodeType.KPI, ref)
                elif ref in measure_codes:
                    _add_edge(NodeType.KPI, kpi.code, NodeType.MEASURE, ref)
                elif kpi.base_entity:
                    _add_edge(NodeType.KPI, kpi.code, NodeType.FIELD, f"{kpi.base_entity.code}.{ref}")

    @staticmethod
    def _sync_signal_edges():
        kpi_codes = set(KpiDefinition.objects.values_list("code", flat=True))
        for signal in SignalDefinition.objects.filter(is_active=True):
            kpi_ref = (signal.condition_dsl or {}).get("kpi")
            if kpi_ref and kpi_ref in kpi_codes:
                _add_edge(NodeType.SIGNAL, signal.code, NodeType.KPI, kpi_ref)

    @staticmethod
    def _sync_situation_edges():
        signal_codes = set(SignalDefinition.objects.values_list("code", flat=True))
        for situation in SituationDefinition.objects.filter(is_active=True):
            for signal_ref in (situation.composition_rule or {}).get("signals", []):
                if signal_ref in signal_codes:
                    _add_edge(NodeType.SITUATION, situation.code, NodeType.SIGNAL, signal_ref)

    @staticmethod
    def _sync_forecast_edges():
        # ForecastModelDefinition.target_code is a generic placeholder in the current engine
        # (e.g. "kpi", not a real KPI code) for models applied across every active KPI at
        # runtime rather than pinned to one. Only add an edge when target_code genuinely
        # resolves to a real KpiDefinition -- otherwise forecast regeneration for an affected
        # scope+KPI is triggered directly by the execution engine, not via this graph.
        kpi_codes = set(KpiDefinition.objects.values_list("code", flat=True))
        for forecast_model in ForecastModelDefinition.objects.filter(is_active=True):
            if forecast_model.target_code in kpi_codes:
                _add_edge(NodeType.FORECAST_MODEL, forecast_model.code, NodeType.KPI, forecast_model.target_code)

    @staticmethod
    def _sync_recommendation_edges():
        situation_codes = set(SituationDefinition.objects.values_list("code", flat=True))
        for recommendation in RecommendationDefinition.objects.filter(is_active=True):
            for situation_ref in (recommendation.eligibility_rule or {}).get("situations", []):
                if situation_ref in situation_codes:
                    _add_edge(NodeType.RECOMMENDATION, recommendation.code, NodeType.SITUATION, situation_ref)


class ImpactGraph:
    @staticmethod
    def descendants(start_nodes):
        """Reverse-BFS blast-radius traversal: given a set of (node_type, node_key) tuples that
        changed, return every (node_type, node_key) that depends on them, directly or
        transitively. Visited-set guards against cycles (DependencyScheduler.order() detects
        cycles at topological-sort time; this guard independently protects traversal itself)."""
        visited = set()
        frontier = list(dict.fromkeys(start_nodes))
        while frontier:
            query = Q()
            for node_type, node_key in frontier:
                query |= Q(to_node_type=node_type, to_node_key=node_key)
            next_frontier = []
            for from_type, from_key in DependencyEdge.objects.filter(query).values_list("from_node_type", "from_node_key"):
                node = (from_type, from_key)
                if node not in visited:
                    visited.add(node)
                    next_frontier.append(node)
            frontier = next_frontier
        return visited
