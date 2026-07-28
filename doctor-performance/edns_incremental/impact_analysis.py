import calendar
from datetime import date, datetime

from django.utils import timezone

from edns_ingestion.pipeline import ENTITY_MODEL_REGISTRY

from .dependency_graph import ImpactGraph
from .models import ChangeRecord, DependencyEdge, ImpactAssessment, NodeType, PeriodPropagationRule

# Node types that are real recompute targets. FIELD is an intermediate graph node representing
# raw source data -- it never becomes an ImpactAssessment row on its own.
DEFINITION_NODE_TYPES = {
    NodeType.MEASURE,
    NodeType.KPI,
    NodeType.SIGNAL,
    NodeType.SITUATION,
    NodeType.FORECAST_MODEL,
    NodeType.RECOMMENDATION,
}

SCOPE_ATTRIBUTES = ["doctor", "payer", "facility", "department", "specialty"]


def _period_bounds(value):
    if isinstance(value, datetime):
        value = value.date()
    if not isinstance(value, date):
        return None
    start = value.replace(day=1)
    last_day = calendar.monthrange(start.year, start.month)[1]
    return (start, start.replace(day=last_day))


def _current_as_of_period():
    today = date.today()
    return _period_bounds(today)


def _start_nodes_for_change(change_record):
    entity_code = change_record.canonical_entity.code
    if change_record.changed_fields:
        return [(NodeType.FIELD, f"{entity_code}.{field_code}") for field_code in change_record.changed_fields]
    # DELETE (or any change with no per-field diff available): treat every field this entity
    # feeds into a measure as a start node, since removing the row can affect all of them.
    field_keys = (
        DependencyEdge.objects.filter(to_node_type=NodeType.FIELD, to_node_key__startswith=f"{entity_code}.")
        .values_list("to_node_key", flat=True)
        .distinct()
    )
    return [(NodeType.FIELD, key) for key in field_keys]


def _load_instance(change_record):
    model = ENTITY_MODEL_REGISTRY.get(change_record.canonical_entity.code)
    if not model or not change_record.canonical_record_pk:
        return None
    return model.objects.filter(pk=change_record.canonical_record_pk).first()


class _MetadataCache:
    """Per-analyze()-call cache for metadata that's identical across every change record of
    the same entity (PeriodPropagationRule rows don't vary per row, only the FK'd instance's
    field values do) -- avoids re-querying the same rules once per changed row."""

    def __init__(self):
        self._rules_by_entity_id = {}

    def rules_for(self, entity):
        if entity.id not in self._rules_by_entity_id:
            self._rules_by_entity_id[entity.id] = list(PeriodPropagationRule.objects.filter(from_entity=entity).select_related("to_entity"))
        return self._rules_by_entity_id[entity.id]


def _resolve_scopes(entity, instance, cache, _depth=0):
    """Direct scope FKs on the instance (doctor/payer/facility/department/specialty). If the
    entity carries none directly (e.g. RemittanceAllocation), follow PeriodPropagationRule to
    the related anchor entity (e.g. Claim) and resolve scope from there instead -- the same
    "look at the related record" mechanism used for cohort-period reopening applies just as
    well to scope resolution for entities with no scope FK of their own."""
    if instance is None or _depth > 4:
        return []
    scopes = []
    for scope_type in SCOPE_ATTRIBUTES:
        related = getattr(instance, scope_type, None)
        if related is not None and hasattr(related, "code"):
            scopes.append((scope_type, related.code))
    if scopes:
        return scopes
    for rule in cache.rules_for(entity):
        related_instance = getattr(instance, rule.via_field_code, None)
        if related_instance is not None:
            nested = _resolve_scopes(rule.to_entity, related_instance, cache, _depth=_depth + 1)
            if nested:
                return nested
    return []


def _resolve_periods(entity, instance, cache):
    """The primary period MUST come from entity.time_field_code specifically -- that is the
    exact column GenericOrmRepository.frame_for() buckets rows by, so a changed record's own
    recompute has to target the same period the compute engine will actually group it into.
    period_role tags (seeded by DependencyGraphBootstrap) label the *semantic* meaning of a
    field (service/submission/payment period) for observability/reasoning, but aren't used as
    an independent period source here -- an entity only ever buckets into one physical period
    column at a time in the current engine."""
    periods = []
    if instance is not None:
        if entity.time_field_code:
            bounds = _period_bounds(getattr(instance, entity.time_field_code, None))
            if bounds:
                periods.append(bounds)
        for rule in cache.rules_for(entity):
            related_instance = getattr(instance, rule.via_field_code, None)
            if related_instance is None or not rule.to_entity.time_field_code:
                continue
            bounds = _period_bounds(getattr(related_instance, rule.to_entity.time_field_code, None))
            if bounds:
                periods.append(bounds)
    periods.append(_current_as_of_period())
    seen = set()
    unique_periods = []
    for bounds in periods:
        if bounds and bounds not in seen:
            seen.add(bounds)
            unique_periods.append(bounds)
    return unique_periods


class ImpactAnalysisService:
    @staticmethod
    def analyze(change_records):
        """change_records: iterable of ChangeRecord instances (already excluding UNCHANGED --
        callers should filter with .exclude(change_type=ChangeRecord.ChangeType.UNCHANGED)).
        Returns the deduplicated list of ImpactAssessment rows (one per distinct
        upload_batch/definition_type/definition_key/scope_type/scope_key/period tuple).

        Cached within a single call: the blast-radius graph traversal (descendants depend only
        on which fields changed, not on which row), the PeriodPropagationRule metadata per
        entity, and the ImpactAssessment lookup itself. Without this, an upload where hundreds
        of rows share the same scope+period (the common case: one payer's claims for one month)
        would re-derive and re-query the identical ~30-row blast radius once per changed row
        instead of once per batch -- exactly the row-by-row-instead-of-set-based cost this
        engine exists to avoid."""
        as_of = timezone.now()
        metadata_cache = _MetadataCache()
        descendants_cache = {}
        assessment_cache = {}
        assessments = []
        change_record_ids_by_assessment_id = {}

        for change_record in change_records:
            if change_record.change_type == ChangeRecord.ChangeType.UNCHANGED:
                continue
            entity = change_record.canonical_entity
            instance = _load_instance(change_record)
            scopes = _resolve_scopes(entity, instance, metadata_cache) or [("enterprise", "ENTERPRISE")]
            periods = _resolve_periods(entity, instance, metadata_cache)
            start_nodes = _start_nodes_for_change(change_record)

            descendants_key = frozenset(start_nodes)
            descendants = descendants_cache.get(descendants_key)
            if descendants is None:
                descendants = ImpactGraph.descendants(start_nodes)
                descendants_cache[descendants_key] = descendants

            reason = f"{entity.code}:{change_record.source_record_key} {change_record.change_type}" + (f" ({', '.join(change_record.changed_fields)})" if change_record.changed_fields else "")

            for definition_type, definition_key in descendants:
                if definition_type not in DEFINITION_NODE_TYPES:
                    continue
                for scope_type, scope_key in scopes:
                    for period_start, period_end in periods:
                        key = (change_record.upload_batch_id, definition_type, definition_key, scope_type, scope_key, period_start, period_end)
                        assessment = assessment_cache.get(key)
                        if assessment is None:
                            assessment, _created = ImpactAssessment.objects.get_or_create(
                                upload_batch=change_record.upload_batch,
                                definition_type=definition_type,
                                definition_key=definition_key,
                                scope_type=scope_type,
                                scope_key=scope_key,
                                period_start=period_start,
                                period_end=period_end,
                                defaults={"as_of": as_of, "reason": reason},
                            )
                            assessment_cache[key] = assessment
                            assessments.append(assessment)
                        change_record_ids_by_assessment_id.setdefault(assessment.id, set()).add(change_record.id)

        for assessment in assessments:
            change_record_ids = change_record_ids_by_assessment_id.get(assessment.id)
            if change_record_ids:
                assessment.change_records.add(*change_record_ids)
        return assessments
