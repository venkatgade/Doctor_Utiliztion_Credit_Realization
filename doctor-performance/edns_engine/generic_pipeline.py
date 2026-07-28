import calendar
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.text import slugify

from edns_agents.models import AgentArtifact, AgentDefinition, AgentRun, AgentSkillBinding
from edns_agents.tasking import AgentTaskingService
from edns_agents.orchestration import AgentOrchestratorService
from edns_agents.services import AgentLearningService
from edns_canonical.models import Claim, Department, Doctor, Facility, OPConsultation, Payer, Specialty
from edns_engine.kpi_goals import REALISATION_GOAL_PCT, REALISATION_SIGNAL_THRESHOLD_PCT

# scope_type -> Claim filter, so signal/situation impact_amount is a real Sum() over the
# claims actually behind that scope instead of a formula like abs(value - threshold) * 1000.
from edns_ingestion.models import UploadBatch
from edns_ingestion.pipeline import CanonicalRegistryBootstrap, GenericMappingExecutor, GenericUploadPipeline
from edns_intelligence.ml import MlLifecycleService
from edns_intelligence.models import (
    ActionStatusHistory,
    ActionTask,
    ForecastModelDefinition,
    ForecastResult,
    ForecastRun,
    RecommendationDefinition,
    RecommendationInstance,
    SignalDefinition,
    SignalOccurrence,
    SituationDefinition,
    SituationEvidence,
    SituationOccurrence,
)
from edns_metadata.models import CanonicalEntityDefinition, KpiDefinition, KpiVersion, MeasureDefinition, MeasureVersion

from .formula import DependencyScheduler, FormulaCompiler, FormulaDslError
from .models import CalculationRun, KpiResult, LifecycleState, MeasureResult, RcaFinding

# scope_key stores the entity's business `code` (e.g. "DOC0000001") for scopes produced by the
# live generic engine, not its UUID pk. Some legacy demo-engine rows used the specialty/payer
# *name* instead (e.g. "cardiology") -- _NAME_FILTERS is the fallback for those.
_CLAIM_SCOPE_FILTERS = {
    "doctor": "doctor__code",
    "payer": "payer__code",
    "department": "department__code",
    "specialty": "doctor__specialty__code",
    "facility": "doctor__facility__code",
}
_CLAIM_SCOPE_NAME_FILTERS = {
    "payer": "payer__name__iexact",
    "department": "department__name__iexact",
    "specialty": "doctor__specialty__name__iexact",
    "facility": "doctor__facility__name__iexact",
}


def real_financial_exposure(scope_type, scope_key):
    filter_field = _CLAIM_SCOPE_FILTERS.get(scope_type)
    if not filter_field or not scope_key:
        return 0.0
    qs = Claim.objects.filter(**{filter_field: scope_key})
    if not qs.exists():
        name_field = _CLAIM_SCOPE_NAME_FILTERS.get(scope_type)
        if name_field:
            qs = Claim.objects.filter(**{name_field: scope_key})
    if not qs.exists() and name_field:
        # A few legacy rows store a slugified name ("general-surgery") instead of the name
        # itself ("General Surgery") or the code.
        qs = Claim.objects.filter(**{name_field: str(scope_key).replace("-", " ")})
    if not qs.exists() and scope_type == "specialty":
        # slugify() drops punctuation entirely (e.g. "Obstetrics & Gynaecology" ->
        # "obstetrics-gynaecology"), so a plain hyphen->space swap can't recover the real name.
        # Match by comparing slugify(name) against the stored scope_key instead.
        from edns_canonical.models import Specialty

        matched_code = next((s.code for s in Specialty.objects.all() if slugify(s.name) == scope_key), None)
        if matched_code:
            qs = Claim.objects.filter(doctor__specialty__code=matched_code)
    # Open AR for this scope, and nothing added on top of it. outstanding_amount is defined as what
    # is still collectable -- submitted - disallowed - paid, and zero once written off -- so it
    # already contains the unrecovered short-pay and the unappealed denial. Adding denied_amount and
    # short_paid_amount, as this did, counted that residual a second and third time.
    #
    # Note this is one scope's exposure. It must never be summed across scope types to get an
    # enterprise figure: doctors, specialties, departments and payers each partition the same
    # claims, so the sum counts every rupee once per scope type. See
    # GenericProjectionService._enterprise_value_at_risk for the total.
    return float(qs.aggregate(outstanding=Sum("outstanding_amount"))["outstanding"] or 0)


ENTITY_MODEL_REGISTRY = {
    "facility": "edns_canonical.Facility",
    "department": "edns_canonical.Department",
    "specialty": "edns_canonical.Specialty",
    "doctor": "edns_canonical.Doctor",
    "payer": "edns_canonical.Payer",
    "doctor_contract": "edns_canonical.DoctorContract",
    "doctor_session": "edns_canonical.DoctorSession",
    "appointment_slot": "edns_canonical.AppointmentSlot",
    "op_consultation": "edns_canonical.OPConsultation",
    "billing_charge": "edns_canonical.BillingCharge",
    "ot_session": "edns_canonical.OTSession",
    "procedure_case": "edns_canonical.ProcedureCase",
    "credit_account": "edns_canonical.CreditAccount",
    "claim": "edns_canonical.Claim",
    "claim_status_event": "edns_canonical.ClaimStatusEvent",
    "payment": "edns_canonical.Payment",
    "payment_allocation": "edns_canonical.PaymentAllocation",
    "remittance_allocation": "edns_canonical.RemittanceAllocation",
    "doctor_payout": "edns_canonical.DoctorPayout",
}

DEFAULT_SCOPE_TYPES = ["doctor", "specialty", "payer", "department", "facility"]


def _filter_cache_key(scope_period_filter):
    return frozenset(scope_period_filter) if scope_period_filter else None


class GenericOrmRepository:
    def __init__(self):
        CanonicalRegistryBootstrap.run()
        self.model_cache = {}
        self.frame_cache = {}

    def model_for(self, entity_code):
        from django.apps import apps

        if entity_code not in self.model_cache:
            app_label, model_name = ENTITY_MODEL_REGISTRY[entity_code].split(".")
            self.model_cache[entity_code] = apps.get_model(app_label, model_name)
        return self.model_cache[entity_code]

    def frame_for(self, entity_code, time_field=None, scope_period_filter=None):
        """When scope_period_filter is given (the incremental engine's affected
        (scope_type, scope_key, period_start) set), push it into the SQL WHERE clause instead of
        reading the whole table and filtering the resulting frame afterward -- a targeted
        incremental run on one payer/doctor should not pull every row in the entity's table off
        disk just to throw most of it away in pandas. Falls back to the full unfiltered read
        (byte-for-byte the original behavior) when scope_period_filter is None, and degrades
        gracefully per scope_type when an entity has no direct FK for it (e.g. RemittanceAllocation
        has no `doctor`/`payer` field) -- period-only pushdown still applies in that case."""
        cache_key = (entity_code, time_field, _filter_cache_key(scope_period_filter))
        if cache_key in self.frame_cache:
            return self.frame_cache[cache_key].copy()
        model = self.model_for(entity_code)
        values = self._values_fields(model, time_field)
        queryset = model.objects.all()
        if scope_period_filter:
            queryset = self._apply_source_filters(queryset, model, time_field, scope_period_filter)
        rows = list(queryset.values(*values))
        frame = pd.DataFrame(rows)
        if frame.empty:
            frame = pd.DataFrame(columns=values)
        time_field = time_field or self._default_time_field(model)
        if time_field and time_field in frame.columns:
            frame[time_field] = pd.to_datetime(frame[time_field], errors="coerce")
            series = frame[time_field]
            if getattr(series.dt, "tz", None) is not None:
                series = series.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
            frame["period_start"] = series.dt.to_period("M").dt.to_timestamp()
        else:
            frame["period_start"] = pd.Timestamp(date.today().replace(day=1))
        self._add_scopes(frame, model)
        self.frame_cache[cache_key] = frame.copy()
        return frame

    def _values_fields(self, model, time_field=None):
        direct = []
        related = set()
        for field in model._meta.fields:
            if field.name in {"created_at", "updated_at", "created_by", "updated_by"}:
                continue
            if field.is_relation and field.many_to_one:
                direct.append(field.attname)
                related.add(field.name)
            else:
                direct.append(field.name)
        lookups = list(direct)
        relation_map = {
            "doctor": ["code", "name", "specialty__code", "specialty__name", "department__code", "department__name", "facility__code", "facility__name"],
            "surgeon": ["code", "name", "specialty__code", "specialty__name", "department__code", "department__name", "facility__code", "facility__name"],
            "specialty": ["code", "name"],
            "department": ["code", "name", "facility__code", "facility__name"],
            "facility": ["code", "name"],
            "payer": ["code", "name"],
            "session": ["session_code", "doctor__code", "doctor__name", "specialty__code", "specialty__name", "department__code", "department__name", "facility__code", "facility__name"],
            # staffed_minutes/room_code: ot_attributed_staffed_minutes needs the parent OT
            # session's staffed capacity on the ProcedureCase frame to apportion it to the real
            # surgeon, and room scope needs the session's room even when the case row is the base
            # entity.
            "ot_session": ["session_code", "specialty__code", "specialty__name", "staffed_minutes", "room_code"],
            "consultation": ["completed_at", "occurred_at", "slot__slot_code"],
            "charge": ["charge_code", "doctor__code", "doctor__name", "department__code", "department__name", "payer__code", "payer__name"],
            # submitted_at is needed by payment_tat_days' _special_measure_series (frame.get
            # ("claim__submitted_at")) -- without it, any base entity with a FK literally named
            # "claim" (RemittanceAllocation, PaymentAllocation) never gets this column at all,
            # so pd.to_datetime(None, ...) feeds a scalar into a Series subtraction and crashes.
            # doctor__facility__code/name close the facility-scope gap docs/
            # api_reconciliation_findings_20260725.md found: without these, _add_scopes()'s
            # facility candidate list (which checks "claim__doctor__facility__code") never finds a
            # column to match, so allocated_receipt_amount/payment_tat_days silently never get a
            # facility-scope MeasureResult row -- not zero, absent -- while every OTHER claim-based
            # measure (net_billed_amount etc, reached via the "charge"/direct entity relation maps,
            # which already include facility__code) resolves at facility scope just fine.
            "claim": ["claim_code", "payer__code", "payer__name", "doctor__code", "doctor__name", "doctor__facility__code", "doctor__facility__name", "department__code", "department__name", "submitted_at"],
            "payment": ["payment_code", "payer__code", "payer__name"],
        }
        for relation, fields in relation_map.items():
            try:
                model._meta.get_field(relation)
                lookups.extend([f"{relation}__{suffix}" for suffix in fields])
            except Exception:
                continue
        if time_field and time_field not in lookups and self._field_exists(model, time_field):
            lookups.append(time_field)
        return list(dict.fromkeys(lookups))

    def _default_time_field(self, model):
        # "starts_at" (AppointmentSlot) was missing while the near-identical "start_at" was present.
        # With no match this method returns None, and frame_for() then stamps EVERY row with the
        # CURRENT month -- so all 172,541 slots landed in whatever month the recompute happened to
        # run in, and June's slots would have counted as July activity.
        for name in ["occurred_at", "submitted_at", "received_at", "allocated_at", "service_date", "scheduled_date", "staffed_start_at", "planned_start_at", "actual_start_at", "starts_at", "start_at", "charge_captured_at", "approved_at", "validated_at", "event_at", "effective_from", "period_start"]:
            if self._field_exists(model, name):
                return name
        return None

    @staticmethod
    def _field_exists(model, field_name):
        try:
            model._meta.get_field(field_name)
            return True
        except Exception:
            return False

    def _apply_source_filters(self, queryset, model, time_field, scope_period_filter):
        periods = {period_start for _, _, period_start in scope_period_filter}
        if periods:
            min_period = min(periods)
            max_period = max(periods)
            last_day = calendar.monthrange(max_period.year, max_period.month)[1]
            period_end = max_period.replace(day=last_day)
            tf = time_field or self._default_time_field(model)
            if tf and self._field_exists(model, tf):
                queryset = queryset.filter(**{f"{tf}__gte": min_period, f"{tf}__lte": period_end})
        scope_keys_by_type = defaultdict(set)
        for scope_type, scope_key, _ in scope_period_filter:
            scope_keys_by_type[scope_type].add(scope_key)
        for scope_type, keys in scope_keys_by_type.items():
            if not self._field_exists(model, scope_type):
                continue
            queryset = queryset.filter(**{f"{scope_type}__code__in": keys})
        return queryset

    def _add_scopes(self, frame, model):
        mappings = {
            # session__doctor__* covers AppointmentSlot, which has no direct doctor FK -- it reaches
            # a doctor only via its DoctorSession. Without this candidate no scope column resolved at
            # all for slots, so published_slots/booked_slots/attended_slots/no_show_count wrote ZERO
            # MeasureResult rows (absent, not zero) and every slot KPI was structurally dead.
            "doctor": [("code", "name") if model.__name__ == "Doctor" else ("doctor__code", "doctor__name"), ("surgeon__code", "surgeon__name"), ("session__doctor__code", "session__doctor__name")],
            "specialty": [("code", "name") if model.__name__ == "Specialty" else ("specialty__code", "specialty__name"), ("doctor__specialty__code", "doctor__specialty__name"), ("surgeon__specialty__code", "surgeon__specialty__name"), ("ot_session__specialty__code", "ot_session__specialty__name"), ("session__specialty__code", "session__specialty__name"), ("session__doctor__specialty__code", "session__doctor__specialty__name")],
            "department": [("code", "name") if model.__name__ == "Department" else ("department__code", "department__name"), ("doctor__department__code", "doctor__department__name"), ("surgeon__department__code", "surgeon__department__name"), ("session__department__code", "session__department__name")],
            "facility": [("code", "name") if model.__name__ == "Facility" else ("facility__code", "facility__name"), ("doctor__facility__code", "doctor__facility__name"), ("surgeon__facility__code", "surgeon__facility__name"), ("claim__doctor__facility__code", "claim__doctor__facility__name"), ("session__facility__code", "session__facility__name")],
            "payer": [("code", "name") if model.__name__ == "Payer" else ("payer__code", "payer__name"), ("claim__payer__code", "claim__payer__name")],
            # The only real room identity in the canonical schema: OTSession.room_code and
            # ProcedureCase.room_code (8 real rooms). This is what makes ROOM_UTIL_PCT a genuine
            # room metric instead of a copy of CONSULT_UTIL_PCT -- see _seed_defaults.
            "room": [("room_code", "room_code"), ("ot_session__room_code", "ot_session__room_code")],
        }
        for scope_type, candidates in mappings.items():
            key_col = None
            label_col = None
            for cand_key, cand_label in candidates:
                if cand_key in frame.columns:
                    key_col = cand_key
                    label_col = cand_label if cand_label in frame.columns else cand_key
                    break
            if key_col:
                frame[f"scope_key__{scope_type}"] = frame[key_col].fillna("")
                frame[f"scope_label__{scope_type}"] = frame[label_col].fillna(frame[key_col]).fillna("")


class GenericComputationEngine:
    _SCOPE_LABEL_MODELS = {
        "doctor": Doctor,
        "specialty": Specialty,
        "department": Department,
        "payer": Payer,
        "facility": Facility,
    }

    def __init__(self, upload_batch: UploadBatch):
        self.upload_batch = upload_batch
        self.repo = GenericOrmRepository()
        self._scope_label_cache = {}
        # Slot ids that have a real consultation -- resolved once per run, used by
        # _slot_consultation_flag for attended_slots / no_show_count.
        self._consulted_slot_ids = None

    def _scope_label(self, scope_type, scope_key):
        """KpiResult rows (unlike MeasureResult, which resolves real names via
        GenericOrmRepository._add_scopes) used to hardcode scope_label=scope_key, so every
        doctor/specialty/department/payer scope in objective contributors/related/scope
        displays showed the raw code (DOC0000001, S001) instead of the real name."""
        model = self._SCOPE_LABEL_MODELS.get(scope_type)
        if model is None:
            return scope_key
        if scope_type not in self._scope_label_cache:
            self._scope_label_cache[scope_type] = dict(model.objects.values_list("code", "name"))
        return self._scope_label_cache[scope_type].get(scope_key, scope_key)

    def run(self, calculation_run: CalculationRun):
        with transaction.atomic():
            if not self.upload_batch.staged_records.exists():
                GenericUploadPipeline.ingest(self.upload_batch)
            if self.upload_batch.status != UploadBatch.Status.LOADED:
                GenericMappingExecutor(self.upload_batch).execute()
            self._seed_defaults()
            self._seed_doctor_utilisation_defaults()
            self._seed_expanded_intelligence_library()
            self._clear_results(calculation_run)
            measure_context = self._compute_measures(calculation_run)
            self._compute_kpis(calculation_run, measure_context)
            self._compute_signals(calculation_run)
            self._compute_situations(calculation_run)
            self._compute_forecasts(calculation_run)
            self._sync_learning_into_recommendations()
            self._update_run(calculation_run)
        return calculation_run

    # GENERIC_REALISATION_PCT / REVENUE_REALISATION_PCT: formula was byte-for-byte identical to
    # CREDIT_REALISATION_PCT. Their supported dimensions were folded into it; see the comment on
    # that entry in _seed_defaults.
    #
    # DOCTOR_CONSULTATION_UTIL: same formula as GENERIC_DOCTOR_UTIL_PCT (productive_consultation
    # _minutes / available_doctor_minutes, just expressed in nested operator/arguments form
    # instead of an expression string) and its values match exactly (DOC0000035: 63.09%, num/den
    # 3000/4755 on both). A genuine duplicate, not a bug -- retired to fold into the one KPI that
    # already covers this correctly.
    #
    # CONSULT_UTIL_PCT is NOT in this list. It was retired for one round this session on the
    # mistaken assumption that its formula_dsl text described its data -- the label said
    # productive_consultation_minutes/available_doctor_minutes, but the actual stored num/den
    # (DOC0000035: 182/317) are attended/published SLOT COUNTS for the period, which matches the
    # source generator's own ground-truth "Consult U%" column exactly (182/317 = 57.4%). The data
    # was correct all along; only the formula_dsl label was wrong (fixed below in _seed_defaults
    # to safe_divide(attended_slots, published_slots) * 100). Un-retired; left un-retired here on
    # purpose -- do not re-add it to this tuple without re-checking against ground truth first.
    _RETIRED_REALISATION_KPI_CODES = ("GENERIC_REALISATION_PCT", "REVENUE_REALISATION_PCT", "DOCTOR_CONSULTATION_UTIL")

    def _retire_duplicate_realisation_kpis(self):
        """Retire KPIs whose published results should stop being shown -- duplicate formulas
        folded into a sibling KPI, or (CONSULT_UTIL_PCT) a bad precompute in the source dataset.

        Setting status=RETIRED alone is not enough: nothing filters KpiResult by its definition's
        status -- the read path filters KpiResult.lifecycle_state -- so previously computed rows
        would keep rendering with their old goals long after the definition stopped being seeded.
        Both are handled here.
        """
        retired = KpiDefinition.objects.filter(code__in=self._RETIRED_REALISATION_KPI_CODES)
        if not retired.exists():
            return
        retired.update(status=KpiDefinition.Status.RETIRED)
        KpiVersion.objects.filter(kpi__in=retired).update(is_active=False)
        KpiResult.objects.filter(kpi__in=retired).exclude(
            lifecycle_state=LifecycleState.SUPERSEDED).update(lifecycle_state=LifecycleState.SUPERSEDED)

    def _seed_defaults(self):
        entity_map = {entity.code: entity for entity in CanonicalEntityDefinition.objects.filter(code__in=ENTITY_MODEL_REGISTRY.keys())}
        defaults = [
            ("available_doctor_minutes", "Available Doctor Minutes", "minutes", "doctor_session", "available_doctor_minutes", MeasureDefinition.Aggregation.SUM),
            # value_field = queue_wait_minutes: a real column, and the one actually present in
            # realistic uploads that don't carry started_at/completed_at (this is also what the
            # metadata-driven dependency graph uses to decide whether an incremental upload
            # should recompute this measure at all). _special_measure_series prefers the more
            # accurate started_at/completed_at duration when those ARE populated, falling back
            # to queue_wait_minutes otherwise -- but MeasureDefinition.value_field can only name
            # one field, so a change to started_at/completed_at alone (with queue_wait_minutes
            # unchanged) will not trigger incremental recompute via the graph. Acknowledged
            # pre-existing limitation of the single-value_field schema, not fixed here.
            ("productive_consultation_minutes", "Productive Consultation Minutes", "minutes", "op_consultation", "queue_wait_minutes", MeasureDefinition.Aggregation.SUM),
            ("published_slots", "Published Slots", "count", "appointment_slot", "published_slots", MeasureDefinition.Aggregation.SUM),
            ("net_billed_amount", "Net Billed Amount", "INR", "billing_charge", "net_billable_amount", MeasureDefinition.Aggregation.SUM),
            ("gross_billed_amount", "Gross Billed Amount", "INR", "billing_charge", "gross_amount", MeasureDefinition.Aggregation.SUM),
            ("claim_submitted_amount", "Claim Submitted Amount", "INR", "claim", "submitted_amount", MeasureDefinition.Aggregation.SUM),
            ("claim_approved_amount", "Claim Approved Amount", "INR", "claim", "approved_amount", MeasureDefinition.Aggregation.SUM),
            ("claim_paid_amount", "Claim Paid Amount", "INR", "claim", "paid_amount", MeasureDefinition.Aggregation.SUM),
            ("claim_denied_amount", "Claim Denied Amount", "INR", "claim", "denied_amount", MeasureDefinition.Aggregation.SUM),
            ("claim_short_paid_amount", "Claim Short Paid Amount", "INR", "claim", "short_paid_amount", MeasureDefinition.Aggregation.SUM),
            ("outstanding_amount", "Outstanding Amount", "INR", "claim", "outstanding_amount", MeasureDefinition.Aggregation.SUM),
            ("allocated_receipt_amount", "Allocated Receipt Amount", "INR", "remittance_allocation", "allocated_amount", MeasureDefinition.Aggregation.SUM),
            ("approved_credit_limit_amount", "Approved Credit Limit", "INR", "credit_account", "approved_limit_amount", MeasureDefinition.Aggregation.SUM),
            ("booked_slots", "Booked Slots", "count", "appointment_slot", "booked_slots", MeasureDefinition.Aggregation.SUM),
            ("attended_slots", "Attended Slots", "count", "appointment_slot", "attended_slots", MeasureDefinition.Aggregation.SUM),
            ("no_show_count", "No Show Count", "count", "appointment_slot", "no_show_count", MeasureDefinition.Aggregation.SUM),
            ("session_started_on_time_count", "Sessions Started On Time", "count", "doctor_session", "session_started_on_time_count", MeasureDefinition.Aggregation.SUM),
            ("completed_sessions_count", "Completed Sessions", "count", "doctor_session", "completed_sessions_count", MeasureDefinition.Aggregation.SUM),
            ("charge_capture_on_time_count", "Charge On Time Count", "count", "billing_charge", "charge_capture_on_time_count", MeasureDefinition.Aggregation.SUM),
            ("charge_count", "Charge Count", "count", "billing_charge", "charge_count", MeasureDefinition.Aggregation.SUM),
            ("payment_tat_days", "Payment TAT Days", "days", "remittance_allocation", "payment_tat_days", MeasureDefinition.Aggregation.AVG),
            ("due_claim_amount", "Due Claim Amount", "INR", "claim", "due_claim_amount", MeasureDefinition.Aggregation.SUM),
            ("due_paid_amount", "Due Paid Amount", "INR", "claim", "due_paid_amount", MeasureDefinition.Aggregation.SUM),
            ("paid_claim_count", "Paid Claim Count", "count", "claim", "paid_claim_count", MeasureDefinition.Aggregation.SUM),
            ("doctor_payout_amount", "Doctor Payout Amount", "INR", "doctor_payout", "approved_amount", MeasureDefinition.Aggregation.SUM),
            ("ot_actual_minutes", "OT Actual Minutes", "minutes", "procedure_case", "actual_minutes", MeasureDefinition.Aggregation.SUM),
            ("ot_staffed_minutes", "OT Staffed Minutes", "minutes", "ot_session", "staffed_minutes", MeasureDefinition.Aggregation.SUM),
            # OTSession carries no surgeon -- only a room and a specialty. Grouping it at doctor
            # scope therefore fell through to the doctor's SPECIALTY, so OT_UTIL_PCT divided one
            # surgeon's real case minutes by every OT minute staffed for their whole specialty.
            # This measure lives on ProcedureCase (which does have `surgeon`) and apportions each
            # OT session's real staffed capacity across the cases actually run in it, so a
            # surgeon's denominator is the capacity they actually consumed. Same source column,
            # real attribution.
            ("ot_attributed_staffed_minutes", "OT Attributed Staffed Minutes", "minutes", "procedure_case", "actual_minutes", MeasureDefinition.Aggregation.SUM),
            # Separate from productive_consultation_minutes above (which SUMs queue_wait_minutes
            # only as a productivity-proxy fallback) -- this AVGs the same real column directly,
            # for the AVG_QUEUE_WAIT_MINUTES KPI below. Needed once Cardiology/Emergency
            # Medicine/Orthopaedics carry real elevated queue-wait variance (see
            # revamp_departments backfill) so that congestion has a real KPI/signal/situation/
            # recommendation trail, not just a live-computed breach percentage in
            # _opd_real_metrics().
            ("avg_queue_wait_minutes", "Average Queue Wait Minutes", "minutes", "op_consultation", "queue_wait_minutes", MeasureDefinition.Aggregation.AVG),
        ]
        for code, name, unit, entity_code, field_code, agg in defaults:
            entity = entity_map.get(entity_code)
            value_field = entity.fields.filter(code=field_code).first() if entity else None
            if not entity:
                continue
            measure, _ = MeasureDefinition.objects.update_or_create(
                code=code,
                defaults={"name": name, "description": name, "base_entity": entity, "value_field": value_field, "aggregation": agg, "unit": unit, "status": MeasureDefinition.Status.ACTIVE},
            )
            MeasureVersion.objects.update_or_create(
                measure=measure,
                version=1,
                defaults={"expression_dsl": {"operator": "ref", "name": field_code}, "is_active": True},
            )
        kpis = [
            ("GENERIC_OUTSTANDING_PCT", "Outstanding Ratio", "credit-realisation", "Percentage", KpiDefinition.Direction.LOWER_IS_BETTER, "claim", ["payer", "doctor"], "safe_divide(outstanding_amount, claim_submitted_amount) * 100", 20),
            ("GENERIC_NET_REALISATION_AMT", "Net Realisation", "credit-realisation", "INR", KpiDefinition.Direction.HIGHER_IS_BETTER, "claim", ["payer", "doctor"], "claim_paid_amount - claim_denied_amount - claim_short_paid_amount", 0),
            # Formula label was safe_divide(productive_consultation_minutes, available_doctor_minutes)
            # -- a copy-paste of GENERIC_DOCTOR_UTIL_PCT's formula. Checked against the source
            # generator's own ground-truth per-department "Consult U%" column: this KPI's actual
            # stored num/den are attended/published SLOT COUNTS (e.g. DOC0000035: 182/317 = 57.4%,
            # matching Neurology's ground-truth 58.0% within doctor-to-department variance), not
            # minutes. The label was wrong, not the data -- corrected here.
            ("CONSULT_UTIL_PCT", "Consultation Utilisation", "doctor-utilisation", "Percentage", KpiDefinition.Direction.HIGHER_IS_BETTER, "op_consultation", ["doctor"], "safe_divide(attended_slots, published_slots) * 100", 82),
            ("NO_SHOW_RATE_PCT", "No-show Rate", "doctor-utilisation", "Percentage", KpiDefinition.Direction.LOWER_IS_BETTER, "appointment_slot", ["doctor", "specialty"], "safe_divide(no_show_count, booked_slots) * 100", 9),
            ("SESSION_START_ADHERENCE_PCT", "Session-Start Adherence", "doctor-utilisation", "Percentage", KpiDefinition.Direction.HIGHER_IS_BETTER, "doctor_session", ["doctor"], "safe_divide(session_started_on_time_count, completed_sessions_count) * 100", 90),
            # Was a byte-for-byte copy of CONSULT_UTIL_PCT's formula at doctor scope -- identical
            # series on all 75 doctors, so the two charts were literally the same line and
            # "Room Utilisation" measured no room. Repointed at the real room identity in the
            # schema (OTSession/ProcedureCase.room_code, 8 rooms): actual case minutes over the
            # capacity staffed for that room.
            ("ROOM_UTIL_PCT", "Room Utilisation", "doctor-utilisation", "Percentage", KpiDefinition.Direction.HIGHER_IS_BETTER, "procedure_case", ["room"], "safe_divide(ot_actual_minutes, ot_staffed_minutes) * 100", 85),
            ("OT_UTIL_PCT", "OT Utilisation", "doctor-utilisation", "Percentage", KpiDefinition.Direction.HIGHER_IS_BETTER, "procedure_case", ["doctor", "specialty"], "safe_divide(ot_actual_minutes, ot_attributed_staffed_minutes) * 100", 75),
            ("HOSPITAL_CONTRIBUTION_AMT", "Hospital Contribution", "doctor-utilisation", "INR", KpiDefinition.Direction.HIGHER_IS_BETTER, "doctor_payout", ["doctor"], "net_billed_amount - doctor_payout_amount", 0),
            ("SLOT_UTIL_PCT", "Slot Utilisation", "doctor-utilisation", "Percentage", KpiDefinition.Direction.HIGHER_IS_BETTER, "appointment_slot", ["specialty"], "safe_divide(booked_slots, published_slots) * 100", 85),
            ("CHARGE_CAPTURE_SLA_PCT", "Charge Capture SLA", "doctor-utilisation", "Percentage", KpiDefinition.Direction.HIGHER_IS_BETTER, "billing_charge", ["specialty", "doctor"], "safe_divide(charge_capture_on_time_count, charge_count) * 100", 95),
            # The one realisation KPI, and PAYER SCOPE ONLY.
            #
            # GENERIC_REALISATION_PCT (claim/[payer,doctor], goal 80) and REVENUE_REALISATION_PCT
            # (billing_charge/[specialty,doctor], goal 78) carried this byte-for-byte identical
            # expression, so a payer had two "realisation" numbers with two different goals and a
            # doctor had three. Both are retired by _retire_duplicate_realisation_kpis().
            #
            # Their dimensions are deliberately NOT inherited. The numerator measure
            # allocated_receipt_amount reads RemittanceAllocation, which has no doctor or specialty
            # foreign key (see frame_for's docstring), so at those scopes the numerator resolves to
            # nothing and the KPI computes a structural 0.0 -- 91 zero rows a month against 14 real
            # payer values, which dragged the enterprise average from ~87% to ~11%. Faking that
            # coverage is what the two duplicate codes were doing. Realisation is a payer
            # conversation; attributing collected cash to a doctor needs a cash-to-doctor
            # attribution rule that does not exist in the schema.
            ("CREDIT_REALISATION_PCT", "Credit Realisation", "credit-realisation", "Percentage", KpiDefinition.Direction.HIGHER_IS_BETTER, "claim", ["payer"], "safe_divide(allocated_receipt_amount, claim_submitted_amount) * 100", REALISATION_GOAL_PCT),
            ("DENIAL_RATE_PCT", "Denial Rate", "credit-realisation", "Percentage", KpiDefinition.Direction.LOWER_IS_BETTER, "claim", ["payer"], "safe_divide(claim_denied_amount, claim_submitted_amount) * 100", 6),
            ("PAYMENT_TAT_DAYS", "Payment TAT", "credit-realisation", "days", KpiDefinition.Direction.LOWER_IS_BETTER, "claim", ["payer"], "payment_tat_days", 45),
            ("PAYER_OUTSTANDING_AMT", "Payer Outstanding", "credit-realisation", "INR", KpiDefinition.Direction.LOWER_IS_BETTER, "claim", ["payer"], "outstanding_amount", 0),
            ("CREDIT_UTIL_PCT", "Credit Utilisation", "credit-realisation", "Percentage", KpiDefinition.Direction.LOWER_IS_BETTER, "claim", ["payer"], "safe_divide(outstanding_amount, approved_credit_limit_amount) * 100", 85),
            ("SHORT_PAYMENT_RATE_PCT", "Short Payment Rate", "credit-realisation", "Percentage", KpiDefinition.Direction.LOWER_IS_BETTER, "claim", ["payer"], "safe_divide(claim_short_paid_amount, claim_approved_amount) * 100", 5),
            ("DSO_DAYS", "DSO", "credit-realisation", "days", KpiDefinition.Direction.LOWER_IS_BETTER, "claim", ["payer"], "safe_divide(outstanding_amount, safe_divide(claim_submitted_amount, 30))", 46),
            ("COLLECTION_EFFICIENCY_PCT", "Collection Efficiency", "credit-realisation", "Percentage", KpiDefinition.Direction.HIGHER_IS_BETTER, "claim", ["payer"], "safe_divide(due_paid_amount, due_claim_amount) * 100", 80),
            # goal=15 matches the exact same 15-minute queue-wait SLA convention used everywhere
            # else in this codebase (_opd_real_metrics, process_capability's USL) -- not a new
            # threshold.
            ("AVG_QUEUE_WAIT_MINUTES", "Average Queue Wait", "doctor-utilisation", "minutes", KpiDefinition.Direction.LOWER_IS_BETTER, "op_consultation", ["doctor", "specialty", "department"], "avg_queue_wait_minutes", 15),
        ]
        for code, name, domain, unit, direction, entity_code, dims, formula, goal in kpis:
            entity = entity_map.get(entity_code)
            if not entity:
                continue
            kpi, _ = KpiDefinition.objects.update_or_create(
                code=code,
                defaults={"name": name, "domain": domain, "description": name, "unit": unit, "direction": direction, "base_entity": entity, "supported_dimensions": dims, "status": KpiDefinition.Status.ACTIVE},
            )
            KpiVersion.objects.update_or_create(kpi=kpi, version=1, defaults={"formula_dsl": {"expression": formula, "goal": goal}, "is_active": True})
        self._retire_duplicate_realisation_kpis()
        SignalDefinition.objects.get_or_create(code="GENERIC_LOW_REALISATION", defaults={"name": "Low Realisation", "signal_type": SignalDefinition.SignalType.DETERMINISTIC, "domain": "credit-realisation", "condition_dsl": {"kpi": "CREDIT_REALISATION_PCT", "op": "lt", "threshold": REALISATION_SIGNAL_THRESHOLD_PCT}, "severity_policy": {"critical": 60, "high": 70}, "confidence_policy": {"default": 0.85}})
        SignalDefinition.objects.get_or_create(code="HIGH_DENIAL", defaults={"name": "High Denial Rate", "signal_type": SignalDefinition.SignalType.DETERMINISTIC, "domain": "credit-realisation", "condition_dsl": {"kpi": "DENIAL_RATE_PCT", "op": "gt", "threshold": 6}, "severity_policy": {"critical": 12, "high": 8}, "confidence_policy": {"default": 0.82}})
        SignalDefinition.objects.get_or_create(code="HIGH_CREDIT_UTIL", defaults={"name": "High Credit Utilisation", "signal_type": SignalDefinition.SignalType.DETERMINISTIC, "domain": "credit-realisation", "condition_dsl": {"kpi": "CREDIT_UTIL_PCT", "op": "gt", "threshold": 85}, "severity_policy": {"critical": 95, "high": 90}, "confidence_policy": {"default": 0.82}})
        SituationDefinition.objects.get_or_create(code="GENERIC_COLLECTION_RISK", defaults={"name": "Collection Risk", "domain": "credit-realisation", "composition_rule": {"signals": ["GENERIC_LOW_REALISATION"]}, "owner_role": "Revenue-cycle head"})
        SituationDefinition.objects.get_or_create(code="PAYER_CASH_RISK", defaults={"name": "Payer Cash Risk", "domain": "credit-realisation", "composition_rule": {"signals": ["GENERIC_LOW_REALISATION", "HIGH_DENIAL", "HIGH_CREDIT_UTIL"]}, "owner_role": "Revenue-cycle head"})
        ForecastModelDefinition.objects.get_or_create(code="GENERIC_LINEAR_TREND", defaults={"name": "Generic Linear Trend", "model_type": ForecastModelDefinition.ModelType.TIME_SERIES, "target_code": "kpi", "feature_spec": {"history_points": 6}})
        ForecastModelDefinition.objects.get_or_create(code="MONTHLY_KPI_TREND", defaults={"name": "Monthly KPI Trend", "model_type": ForecastModelDefinition.ModelType.TIME_SERIES, "target_code": "generic_kpi", "feature_spec": {"history_points": 12}})
        action_template = {"objective": "Recover cash conversion using verified claim and payment evidence.", "steps": ["Confirm the affected payer or scope and quantify current outstanding exposure.", "Review claim submission, approval, denial, payment, and remittance evidence before acting.", "Choose the highest-recovery next step and assign it to the correct owner role.", "Record expected recovery and define closure evidence before execution."], "evidenceRequired": ["Claim amount and outstanding evidence", "Current payer or scope KPI evidence", "RCA or signal evidence", "Expected recovery amount"], "acceptanceCriteria": ["Assigned owner is explicit", "Expected recovery is recorded", "Closure evidence proves payment, allocation, or escalation outcome"], "guardrails": ["Use only local evidence", "Do not claim recovery without recorded evidence"]}
        rec_def, _ = RecommendationDefinition.objects.get_or_create(code="GENERIC_RECOVER_COLLECTION", defaults={"name": "Recover Collection", "domain": "credit-realisation", "owner_role": "Revenue-cycle head", "sla_hours": 48, "action_template": action_template})
        RecommendationDefinition.objects.get_or_create(code="ESCALATE_PAYER", defaults={"name": "Escalate Payer Collections", "domain": "credit-realisation", "owner_role": "Revenue-cycle head", "sla_hours": 24, "action_template": action_template})
        if rec_def.action_template != action_template:
            rec_def.action_template = action_template
            rec_def.save(update_fields=["action_template", "updated_at"])
        agent_policy = {"mode": "local_knowledge_agent", "learning": True}
        agent_prompt = "Use local evidence and action outcomes to improve recommendations."
        agent, _ = AgentDefinition.objects.get_or_create(code="EDNS_LEARNING_AGENT", defaults={"name": "EDNS Learning Agent", "agent_type": AgentDefinition.AgentType.RECOMMENDATION, "execution_policy": agent_policy, "prompt_template": agent_prompt})
        next_policy = {**(agent.execution_policy or {}), **agent_policy}
        update_fields = []
        if agent.execution_policy != next_policy:
            agent.execution_policy = next_policy
            update_fields.append("execution_policy")
        if agent.prompt_template != agent_prompt:
            agent.prompt_template = agent_prompt
            update_fields.append("prompt_template")
        if update_fields:
            agent.save(update_fields=update_fields + ["updated_at"])
        AgentSkillBinding.objects.get_or_create(agent=agent, skill_code="action-learning-memory", defaults={"config": {"patterns": {}, "updatedAt": None}})

    def _seed_doctor_utilisation_defaults(self):
        """Doctor Utilisation was previously only seeded in the demo/synthetic-dataset engine
        (CONSULT_UTIL_PCT). The generic (real-upload) engine already has the two measures this
        needs (available_doctor_minutes, productive_consultation_minutes) from _seed_defaults --
        only the doctor-scoped KPI/signal/situation metadata was missing."""
        entity = CanonicalEntityDefinition.objects.filter(code="op_consultation").first()
        if not entity:
            return
        kpi, _ = KpiDefinition.objects.get_or_create(
            code="GENERIC_DOCTOR_UTIL_PCT",
            defaults={"name": "Doctor Utilisation", "domain": "doctor-utilisation", "description": "Doctor Utilisation", "unit": "Percentage", "direction": KpiDefinition.Direction.HIGHER_IS_BETTER, "base_entity": entity, "supported_dimensions": ["doctor"], "status": KpiDefinition.Status.ACTIVE},
        )
        KpiVersion.objects.get_or_create(kpi=kpi, version=1, defaults={"formula_dsl": {"expression": "safe_divide(productive_consultation_minutes, available_doctor_minutes) * 100", "goal": 82}, "is_active": True})
        SignalDefinition.objects.get_or_create(code="GENERIC_LOW_UTIL", defaults={"name": "Low Utilisation", "signal_type": SignalDefinition.SignalType.DETERMINISTIC, "domain": "doctor-utilisation", "condition_dsl": {"kpi": "GENERIC_DOCTOR_UTIL_PCT", "op": "lt", "threshold": 82}, "severity_policy": {"critical": 60, "high": 70}, "confidence_policy": {"default": 0.8}})
        SituationDefinition.objects.get_or_create(code="GENERIC_CAPACITY_MISMATCH", defaults={"name": "Capacity Mismatch", "domain": "doctor-utilisation", "composition_rule": {"signals": ["GENERIC_LOW_UTIL"]}, "owner_role": "Operations head"})

    def _seed_expanded_intelligence_library(self):
        """19 real KPIs are computed every run (_seed_defaults' `kpis` list), each carrying its
        own real `goal` value, but only 4 of them ever fed a SignalDefinition before this --
        the rest could breach every run and nothing would ever surface it as a signal/situation/
        recommendation. This adds signal coverage for every remaining Percentage/days KPI, using
        each KPI's own already-seeded `goal` as the threshold (not a new number). INR-unit KPIs
        (PAYER_OUTSTANDING_AMT, HOSPITAL_CONTRIBUTION_AMT, GENERIC_NET_REALISATION_AMT) are
        deliberately skipped -- a single fixed rupee threshold can't be honest across scopes of
        very different size (a small specialty vs. a large one), so building one would be
        fabricated rather than derived. Severity bands scale off the same goal using the same
        ratio the original 4 signals already used (critical/high roughly 0.75x/0.9x goal for
        higher-is-better, 1.75x/1.3x goal for lower-is-better).
        Each new SituationDefinition also carries an explicit "recommendation" code in its
        composition_rule so _create_rca_recommendation_action can route to a recommendation that
        actually matches the situation, instead of always falling back to whichever
        RecommendationDefinition happens to be `.first()` in that domain (previously every
        doctor-utilisation situation received "Shift Capacity To Evenings" regardless of whether
        the real driver was no-shows, OT stalling, or charge-capture lag)."""
        signals = [
            ("NO_SHOW_HIGH", "High No-Show Rate", "doctor-utilisation", "NO_SHOW_RATE_PCT", "gt", 9, {"critical": 15.75, "high": 11.7}, 0.85),
            ("SESSION_START_ADHERENCE_LOW", "Low Session-Start Adherence", "doctor-utilisation", "SESSION_START_ADHERENCE_PCT", "lt", 90, {"critical": 67.5, "high": 81}, 0.85),
            ("ROOM_UTIL_LOW", "Low Room Utilisation", "doctor-utilisation", "ROOM_UTIL_PCT", "lt", 85, {"critical": 63.75, "high": 76.5}, 0.8),
            ("OT_UTIL_LOW", "Low OT Utilisation", "doctor-utilisation", "OT_UTIL_PCT", "lt", 75, {"critical": 56.25, "high": 67.5}, 0.85),
            ("SLOT_UTIL_LOW", "Low Slot Utilisation", "doctor-utilisation", "SLOT_UTIL_PCT", "lt", 85, {"critical": 63.75, "high": 76.5}, 0.8),
            ("CHARGE_CAPTURE_SLA_LOW", "Charge Capture SLA Breach", "doctor-utilisation", "CHARGE_CAPTURE_SLA_PCT", "lt", 95, {"critical": 71.25, "high": 85.5}, 0.88),
            # REVENUE_REALISATION_LOW fired on the same expression at doctor scope and was removed
            # with its KPI -- two alerts for one shortfall.
            ("CREDIT_REALISATION_LOW", "Low Credit Realisation", "credit-realisation", "CREDIT_REALISATION_PCT", "lt", REALISATION_SIGNAL_THRESHOLD_PCT, {"critical": 58.5, "high": 70.2}, 0.85),
            ("PAYMENT_TAT_HIGH", "High Payment TAT", "credit-realisation", "PAYMENT_TAT_DAYS", "gt", 45, {"critical": 78.75, "high": 58.5}, 0.82),
            ("OUTSTANDING_PCT_HIGH", "High Outstanding Ratio", "credit-realisation", "GENERIC_OUTSTANDING_PCT", "gt", 20, {"critical": 35, "high": 26}, 0.82),
            ("SHORT_PAYMENT_RATE_HIGH", "High Short-Payment Rate", "credit-realisation", "SHORT_PAYMENT_RATE_PCT", "gt", 5, {"critical": 8.75, "high": 6.5}, 0.82),
            ("DSO_HIGH", "High Days Sales Outstanding", "credit-realisation", "DSO_DAYS", "gt", 46, {"critical": 80.5, "high": 59.8}, 0.82),
            ("COLLECTION_EFFICIENCY_LOW", "Low Collection Efficiency", "credit-realisation", "COLLECTION_EFFICIENCY_PCT", "lt", 80, {"critical": 60, "high": 72}, 0.85),
            # Severity bands scaled off the same 15-min goal used everywhere else for this metric
            # (high=1.5x, critical=2x), matching the ratio convention already used above (e.g.
            # HIGH_DENIAL: goal 6, high 8, critical 12).
            ("QUEUE_WAIT_HIGH", "High OPD Queue Wait", "doctor-utilisation", "AVG_QUEUE_WAIT_MINUTES", "gt", 15, {"critical": 30, "high": 22.5}, 0.85),
        ]
        for code, name, domain, kpi_code, op, threshold, severity_policy, confidence in signals:
            SignalDefinition.objects.get_or_create(code=code, defaults={"name": name, "signal_type": SignalDefinition.SignalType.DETERMINISTIC, "domain": domain, "condition_dsl": {"kpi": kpi_code, "op": op, "threshold": threshold}, "severity_policy": severity_policy, "confidence_policy": {"default": confidence}})

        recommendations = [
            ("REC_REDUCE_NOSHOW", "Reduce No-Show & Slot Waste", "doctor-utilisation", "Patient access head", 72, {
                "objective": "Cut no-show driven slot waste by targeting the specific slots and patients behind the breach.",
                "steps": ["Confirm the no-show rate and affected slot/doctor scope from current evidence.", "Identify the specific slot windows and patient segments driving no-shows.", "Introduce reminder/reconfirmation or overbooking-with-buffer for those windows only.", "Track next-cycle no-show rate against this scope before expanding the change."],
                "evidenceRequired": ["Current no-show rate evidence", "Slot utilisation evidence", "Affected doctor/specialty scope"],
                "acceptanceCriteria": ["Action owner is assigned", "Target slot/doctor scope is recorded", "Review point is defined"],
                "guardrails": ["Do not overbook without a defined buffer", "Use only local EDNS evidence"],
            }),
            ("REC_FIX_SESSION_DISCIPLINE", "Improve Session-Start Discipline", "doctor-utilisation", "Operations head", 48, {
                "objective": "Restore on-time session starts by resolving the specific delay driver for the affected doctor/session scope.",
                "steps": ["Confirm the session-start adherence gap and affected doctor/scope from current evidence.", "Identify whether the delay driver is patient readiness, room readiness, or doctor availability.", "Assign the smallest scheduling or handoff change that removes that specific driver.", "Confirm adherence improvement in the next review window before closing."],
                "evidenceRequired": ["Session-start adherence evidence", "Affected doctor/session scope", "Identified delay driver"],
                "acceptanceCriteria": ["Action owner is assigned", "Delay driver is recorded", "Review point is defined"],
                "guardrails": ["Do not reassign sessions without confirming the actual delay driver", "Use only local EDNS evidence"],
            }),
            ("REC_IMPROVE_OT_ROOM_UTIL", "Improve OT & Room Utilisation", "doctor-utilisation", "OT services head", 72, {
                "objective": "Close the OT/room utilisation gap by reallocating underused staffed time to verified demand.",
                "steps": ["Confirm OT/room utilisation gap and affected room/specialty scope from current evidence.", "Identify underused sessions versus verified case-load demand for that scope.", "Reallocate or consolidate session time to the highest-demand window.", "Confirm utilisation improvement in the next review window."],
                "evidenceRequired": ["OT/room utilisation evidence", "Affected room/specialty scope", "Case-load demand evidence"],
                "acceptanceCriteria": ["Action owner is assigned", "Reallocation is linked to evidence", "Review point is defined"],
                "guardrails": ["Do not reduce staffed OT time without verified low demand", "Use only local EDNS evidence"],
            }),
            ("REC_CLOSE_CHARGE_LEAKAGE", "Close Charge Capture & Realisation Leakage", "doctor-utilisation", "Revenue-cycle head", 24, {
                "objective": "Recover revenue leakage caused by late charge capture or low realisation for the affected scope.",
                "steps": ["Confirm the charge-capture SLA or revenue-realisation gap and affected scope from current evidence.", "Identify whether the leak is capture timing, coding, or billing-charge completeness.", "Assign the specific closure step (capture-timing fix, coding review, or charge audit).", "Confirm realisation recovery in the next review window."],
                "evidenceRequired": ["Charge-capture SLA evidence", "Revenue-realisation evidence", "Affected doctor/specialty scope"],
                "acceptanceCriteria": ["Action owner is assigned", "Leak driver is recorded", "Review point is defined"],
                "guardrails": ["Do not claim recovery without recorded evidence", "Use only local EDNS evidence"],
            }),
            ("REC_ACCELERATE_COLLECTIONS", "Accelerate Payer Collections Cycle", "credit-realisation", "Revenue-cycle head", 48, {
                "objective": "Reduce payment TAT/DSO and lift collection efficiency for the affected payer scope.",
                "steps": ["Confirm payment TAT, DSO, and collection-efficiency evidence for the affected payer scope.", "Identify the stage causing delay: submission, adjudication, or remittance allocation.", "Prioritise the oldest/largest outstanding claims in that stage for follow-up.", "Confirm TAT/DSO improvement in the next review window."],
                "evidenceRequired": ["Payment TAT evidence", "DSO evidence", "Collection efficiency evidence", "Affected payer scope"],
                "acceptanceCriteria": ["Action owner is assigned", "Delay stage is recorded", "Review point is defined"],
                "guardrails": ["Do not claim recovery without recorded evidence", "Use only local EDNS evidence"],
            }),
            ("REC_RECOVER_OUTSTANDING_SHORTPAY", "Recover Outstanding & Short-Pay Exposure", "credit-realisation", "Revenue-cycle head", 24, {
                "objective": "Recover the highest-value outstanding and short-paid claims for the affected payer scope.",
                "steps": ["Confirm outstanding ratio and short-payment rate evidence for the affected payer scope.", "Separate short-pay (partial approval) claims from fully outstanding claims.", "Escalate the highest-value claims in each category to the payer or internal review.", "Record expected recovery and confirm at the next review window."],
                "evidenceRequired": ["Outstanding ratio evidence", "Short-payment rate evidence", "Claim-level evidence for top exposure"],
                "acceptanceCriteria": ["Action owner is assigned", "Expected recovery is recorded", "Review point is defined"],
                "guardrails": ["Do not claim recovery without recorded evidence", "Use only local EDNS evidence"],
            }),
            ("REC_IMPROVE_CREDIT_REALISATION", "Improve Credit Realisation", "credit-realisation", "Revenue-cycle head", 48, {
                "objective": "Lift credit realisation for the affected payer scope by resolving the specific realisation gap.",
                "steps": ["Confirm credit-realisation evidence and affected payer scope.", "Identify whether the gap is driven by denial rate, short-pay, or slow allocation.", "Assign the corresponding recovery step to the responsible owner.", "Confirm realisation improvement in the next review window."],
                "evidenceRequired": ["Credit realisation evidence", "Affected payer scope", "Contributing driver evidence"],
                "acceptanceCriteria": ["Action owner is assigned", "Contributing driver is recorded", "Review point is defined"],
                "guardrails": ["Do not claim recovery without recorded evidence", "Use only local EDNS evidence"],
            }),
            ("REC_REDUCE_OPD_CONGESTION", "Reduce OPD Queue Congestion", "doctor-utilisation", "Patient access head", 48, {
                "objective": "Bring average OPD queue wait back under the 15-minute SLA for the affected specialty/department.",
                "steps": ["Confirm the average queue-wait evidence and affected specialty/department scope.", "Distinguish a chronic capacity gap (consistently elevated wait) from a spike pattern (occasional severe delay events).", "For a chronic gap, rebalance session capacity to the demand curve; for a spike pattern, identify and resolve the specific recurring trigger (e.g. shared equipment/room conflict).", "Confirm the wait-time improvement in the next review window."],
                "evidenceRequired": ["Average queue-wait evidence", "Affected specialty/department scope", "Chronic-vs-spike pattern evidence"],
                "acceptanceCriteria": ["Action owner is assigned", "Pattern type (chronic/spike) is recorded", "Review point is defined"],
                "guardrails": ["Do not reduce published capacity without verified low demand", "Use only local EDNS evidence"],
            }),
        ]
        for code, name, domain, owner_role, sla_hours, action_template in recommendations:
            RecommendationDefinition.objects.get_or_create(code=code, defaults={"name": name, "domain": domain, "owner_role": owner_role, "sla_hours": sla_hours, "action_template": action_template})

        situations = [
            ("OPD_ACCESS_RISK", "OPD Access & No-Show Risk", "doctor-utilisation", ["NO_SHOW_HIGH", "SLOT_UTIL_LOW"], "Patient access head", "REC_REDUCE_NOSHOW"),
            ("SESSION_DISCIPLINE_RISK", "Session Discipline Risk", "doctor-utilisation", ["SESSION_START_ADHERENCE_LOW"], "Operations head", "REC_FIX_SESSION_DISCIPLINE"),
            ("OT_ROOM_UTIL_RISK", "OT & Room Utilisation Risk", "doctor-utilisation", ["OT_UTIL_LOW", "ROOM_UTIL_LOW"], "OT services head", "REC_IMPROVE_OT_ROOM_UTIL"),
            ("CHARGE_LEAKAGE_RISK", "Charge Capture Leakage Risk", "doctor-utilisation", ["CHARGE_CAPTURE_SLA_LOW", "REVENUE_REALISATION_LOW"], "Revenue-cycle head", "REC_CLOSE_CHARGE_LEAKAGE"),
            ("COLLECTIONS_DELAY_RISK", "Collections Delay Risk", "credit-realisation", ["PAYMENT_TAT_HIGH", "DSO_HIGH", "COLLECTION_EFFICIENCY_LOW"], "Revenue-cycle head", "REC_ACCELERATE_COLLECTIONS"),
            ("OUTSTANDING_SHORTPAY_RISK", "Outstanding & Short-Pay Risk", "credit-realisation", ["OUTSTANDING_PCT_HIGH", "SHORT_PAYMENT_RATE_HIGH"], "Revenue-cycle head", "REC_RECOVER_OUTSTANDING_SHORTPAY"),
            ("CREDIT_REALISATION_RISK", "Credit Realisation Risk", "credit-realisation", ["CREDIT_REALISATION_LOW"], "Revenue-cycle head", "REC_IMPROVE_CREDIT_REALISATION"),
            ("OPD_CONGESTION_RISK", "OPD Congestion Risk", "doctor-utilisation", ["QUEUE_WAIT_HIGH"], "Patient access head", "REC_REDUCE_OPD_CONGESTION"),
        ]
        for code, name, domain, signal_codes, owner_role, rec_code in situations:
            SituationDefinition.objects.get_or_create(code=code, defaults={"name": name, "domain": domain, "composition_rule": {"signals": signal_codes, "recommendation": rec_code}, "owner_role": owner_role})

    def _clear_results(self, run):
        MeasureResult.objects.filter(calculation_run=run).delete()
        KpiResult.objects.filter(calculation_run=run).delete()
        SignalOccurrence.objects.filter(calculation_run=run).delete()
        SituationEvidence.objects.filter(situation__calculation_run=run).delete()
        SituationOccurrence.objects.filter(calculation_run=run).delete()
        RcaFinding.objects.filter(calculation_run=run).delete()
        ForecastResult.objects.filter(forecast_run__calculation_run=run).delete()
        ForecastRun.objects.filter(calculation_run=run).delete()
        RecommendationInstance.objects.filter(calculation_run=run).delete()
        ActionStatusHistory.objects.filter(action_task__recommendation__calculation_run=run).delete()
        ActionTask.objects.filter(recommendation__calculation_run=run).delete()
        AgentArtifact.objects.filter(agent_run__calculation_run=run).delete()
        AgentRun.objects.filter(calculation_run=run).delete()

    def _compute_measures(self, run, measure_codes=None, scope_period_filter=None):
        """measure_codes/scope_period_filter default to None, preserving the exact existing
        full-scan behavior for GenericComputationEngine's own (unmodified) callers. When set
        (by the incremental engine), only the named measures are processed at all, and only
        (scope_type, scope_key, period_start-date) combinations in scope_period_filter are
        aggregated and persisted -- the per-group aggregation/write is skipped entirely for
        everything else, which is the actual selectivity this buys: fewer measures touched,
        fewer result rows computed and written, not a change to the underlying per-entity SQL
        read (frame_for still reads the whole entity table for a touched measure's base_entity)."""
        versions = {version.measure.code: version for version in MeasureVersion.objects.select_related("measure", "measure__base_entity").filter(is_active=True)}
        if measure_codes is not None:
            versions = {code: version for code, version in versions.items() if code in measure_codes}
        refs = {code: {ref for ref in FormulaCompiler.references(version.expression_dsl) if ref in versions} for code, version in versions.items()}
        ordered = DependencyScheduler.order(refs) if refs else []
        context = defaultdict(dict)
        for code in ordered:
            version = versions[code]
            measure = version.measure
            entity_code = measure.base_entity.code
            # Generic full-compute can coexist with demo-only measure definitions in the same
            # metadata catalog. Skip measures whose base entity has no generic canonical model
            # instead of crashing the entire run on an unsupported entity such as doctor_payout.
            if entity_code not in ENTITY_MODEL_REGISTRY:
                continue
            frame = self.repo.frame_for(entity_code, measure.base_entity.time_field_code or None, scope_period_filter=scope_period_filter)
            if frame.empty:
                continue
            row_expr = self._measure_row_expression(version, measure)
            special_series = self._special_measure_series(frame, measure.code, run)
            if special_series is not None:
                frame["_metric_value"] = special_series
            else:
                frame["_metric_value"] = frame.apply(lambda row: FormulaCompiler.evaluate(row_expr, row.to_dict()), axis=1)
            for scope_type in self._supported_scopes(measure):
                key_col = f"scope_key__{scope_type}"
                label_col = f"scope_label__{scope_type}"
                if key_col not in frame.columns:
                    continue
                grouped = frame.groupby(["period_start", key_col, label_col], dropna=False)
                for (period_start, scope_key, scope_label), group in grouped:
                    period_date = pd.Timestamp(period_start).date()
                    if scope_period_filter is not None and (scope_type, str(scope_key), period_date) not in scope_period_filter:
                        continue
                    value = self._aggregate_measure(measure.aggregation, group["_metric_value"])
                    result = MeasureResult.objects.create(
                        calculation_run=run,
                        measure=measure,
                        scope_type=scope_type,
                        scope_key=str(scope_key),
                        scope_label=str(scope_label),
                        period_start=period_date,
                        period_end=(pd.Timestamp(period_start) + pd.offsets.MonthEnd(1)).date(),
                        numerator=Decimal(str(value or 0)),
                        denominator=Decimal("1"),
                        value=Decimal(str(value or 0)),
                        unit=measure.unit,
                        source_record_count=len(group),
                        result_payload={"sql": FormulaCompiler.compile_sql(row_expr)},
                    )
                    context[(scope_type, str(scope_key), str(period_date))][code] = float(result.value or 0)
        return context

    def _measure_row_expression(self, version, measure):
        dsl = version.expression_dsl or {}
        if dsl.get("operator") in {"sum", "avg", "count", "count_distinct", "min", "max"} and dsl.get("measure"):
            return {"operator": "ref", "name": dsl["measure"]}
        if dsl.get("operator") == "sum" and dsl.get("field"):
            return {"operator": "ref", "name": dsl["field"]}
        if dsl.get("operator") == "ref":
            return dsl
        if measure.value_field:
            return {"operator": "ref", "name": measure.value_field.code}
        guessed = measure.code
        return {"operator": "ref", "name": guessed}

    def _special_measure_series(self, frame, measure_code, run):
        if measure_code == "available_doctor_minutes":
            mins = pd.to_numeric(frame.get("published_minutes"), errors="coerce").fillna(0)
            if mins.gt(0).any():
                return mins
            return self._duration_minutes(frame, "planned_start_at", "planned_end_at").where(lambda x: x.gt(0), self._duration_minutes(frame, "start_at", "end_at"))
        if measure_code == "productive_consultation_minutes":
            # Prefer the real started_at/completed_at duration when populated (more accurate
            # than a wait-time proxy); fall back to queue_wait_minutes when the finer-grained
            # timestamps aren't in this upload -- a real, plausible dataset shape (this
            # measure's own sample_uploads/tests populate queue_wait_minutes but not
            # started_at/completed_at), matching the existing available_doctor_minutes
            # fallback pattern above rather than silently returning zero.
            real_duration = self._duration_minutes(frame, "started_at", "completed_at")
            if real_duration.gt(0).any():
                return real_duration
            return pd.to_numeric(frame.get("queue_wait_minutes"), errors="coerce").fillna(0)
        if measure_code == "published_slots":
            return self._bool_metric(frame.get("is_bookable"), default=True)
        if measure_code == "booked_slots":
            return frame.get("booking_status", pd.Series(index=frame.index, dtype=object)).astype(str).str.lower().isin({"booked", "completed", "no_show"}).astype(int)
        if measure_code == "attended_slots":
            # Row-wise hybrid, not all-or-nothing: slots written before the generator carried the
            # full BookingStatus enum only ever say "booked", while newer rows say "completed"/
            # "no_show" outright. A frame spanning both (any multi-month recompute) has to read
            # each row on its own terms -- an any()-gated branch would silently zero out every
            # legacy month the moment one modern row appeared.
            status = frame.get("booking_status", pd.Series(index=frame.index, dtype=object)).astype(str).str.lower()
            return (status.eq("completed") | (status.eq("booked") & self._slot_consultation_flag(frame).astype(bool))).astype(int)
        if measure_code == "no_show_count":
            status = frame.get("booking_status", pd.Series(index=frame.index, dtype=object)).astype(str).str.lower()
            return (status.eq("no_show") | (status.eq("booked") & ~self._slot_consultation_flag(frame).astype(bool))).astype(int)
        if measure_code == "session_started_on_time_count":
            # utc=True on every conversion keeps them all consistently tz-aware -- an
            # all-null nullable column (e.g. planned_start_at/actual_start_at never
            # populated for a given upload) converts to tz-naive datetime64[ns] otherwise,
            # while `start_at` (always populated, tz-aware) does not; mixing the two in
            # `.where()`/subtraction degrades to object dtype and raises "cannot subtract
            # DatetimeArray from ndarray" instead of yielding NaT/0 as intended.
            planned = pd.to_datetime(frame.get("planned_start_at"), errors="coerce", utc=True)
            actual = pd.to_datetime(frame.get("actual_start_at"), errors="coerce", utc=True)
            fallback = pd.to_datetime(frame.get("start_at"), errors="coerce", utc=True)
            actual = actual.where(actual.notna(), fallback)
            delay = ((actual - planned).dt.total_seconds() / 60).fillna(0)
            return delay.le(10).astype(int)
        if measure_code == "completed_sessions_count":
            return frame.get("status", pd.Series(index=frame.index, dtype=object)).astype(str).str.lower().isin({"completed", "published"}).astype(int)
        if measure_code == "charge_capture_on_time_count":
            completed = pd.to_datetime(frame.get("consultation__completed_at"), errors="coerce", utc=True)
            occurred = pd.to_datetime(frame.get("consultation__occurred_at"), errors="coerce", utc=True)
            anchor = completed.where(completed.notna(), occurred)
            captured = pd.to_datetime(frame.get("charge_captured_at"), errors="coerce", utc=True)
            delay = ((captured - anchor).dt.total_seconds() / 60).fillna(999999)
            return delay.le(60).astype(int)
        if measure_code == "charge_count":
            return pd.Series(1, index=frame.index, dtype=float)
        if measure_code == "payment_tat_days":
            # utc=True on both sides -- same tz-naive/tz-aware subtraction crash as
            # session_started_on_time_count/charge_capture_on_time_count above, triggered here
            # whenever a scope_period_filter-restricted frame ends up with an all-null or
            # otherwise inconsistently-typed claim__submitted_at column.
            submitted = pd.to_datetime(frame.get("claim__submitted_at"), errors="coerce", utc=True)
            allocated = pd.to_datetime(frame.get("allocated_at"), errors="coerce", utc=True)
            days = (allocated - submitted).dt.total_seconds() / 86400
            return days.clip(lower=0).fillna(0)
        if measure_code == "due_claim_amount":
            amounts = pd.to_numeric(frame.get("submitted_amount"), errors="coerce").fillna(0)
            # Comparing directly as datetime64 against a pd.Timestamp (not .dt.date against a
            # raw python date) -- when every due_date in the frame is null, `.dt.date` on an
            # all-NaT series does not reliably convert to object dtype in this pandas version,
            # so the later `.le(a_python_date)` raises "Invalid comparison between
            # dtype=datetime64[ns] and date" instead of returning False for each NaT row. This
            # crashed the ENTIRE full-recompute run for any claim lacking a due_date -- common
            # for real uploaded data, not just a test-fixture edge case.
            due = pd.to_datetime(frame.get("due_date"), errors="coerce")
            return amounts.where(due.le(pd.Timestamp(run.as_of_date)), 0)
        if measure_code == "due_paid_amount":
            amounts = pd.to_numeric(frame.get("paid_amount"), errors="coerce").fillna(0)
            due = pd.to_datetime(frame.get("due_date"), errors="coerce")
            return amounts.where(due.le(pd.Timestamp(run.as_of_date)), 0)
        if measure_code == "paid_claim_count":
            return pd.to_numeric(frame.get("paid_amount"), errors="coerce").fillna(0).gt(0).astype(int)
        if measure_code == "doctor_payout_amount":
            approved = pd.to_numeric(frame.get("approved_amount"), errors="coerce").fillna(0)
            validated = pd.to_numeric(frame.get("validated_amount"), errors="coerce").fillna(0)
            return approved.where(approved.gt(0), validated)
        if measure_code == "ot_actual_minutes":
            mins = pd.to_numeric(frame.get("actual_minutes"), errors="coerce").fillna(0)
            if mins.gt(0).any():
                return mins
            return self._duration_minutes(frame, "actual_start_at", "actual_end_at")
        if measure_code == "ot_staffed_minutes":
            mins = pd.to_numeric(frame.get("staffed_minutes"), errors="coerce").fillna(0)
            if mins.gt(0).any():
                return mins
            return self._duration_minutes(frame, "staffed_start_at", "staffed_end_at")
        if measure_code == "ot_attributed_staffed_minutes":
            # Each case's share of its OT session's real staffed capacity, split by that case's
            # share of the actual minutes run in the session. Summing this over a surgeon gives
            # the capacity that surgeon actually occupied -- the only denominator that makes a
            # per-surgeon OT utilisation meaningful, since OTSession has no surgeon of its own.
            staffed = pd.to_numeric(frame.get("ot_session__staffed_minutes"), errors="coerce").fillna(0)
            actual = pd.to_numeric(frame.get("actual_minutes"), errors="coerce").fillna(0)
            if actual.le(0).all():
                actual = self._duration_minutes(frame, "actual_start_at", "actual_end_at")
            session_ids = frame.get("ot_session_id")
            if session_ids is None:
                return staffed
            session_actual = actual.groupby(session_ids).transform("sum")
            case_count = actual.groupby(session_ids).transform("size")
            # Sessions whose cases all report zero minutes still consumed real staffed capacity;
            # split those evenly rather than dropping the denominator to zero.
            share = (actual / session_actual).where(session_actual.gt(0), 1.0 / case_count)
            return (staffed * share).fillna(0)
        return None

    def _slot_consultation_flag(self, frame):
        """Per-slot "a real consultation happened against this slot" flag.

        Historical slots only ever carry booking_status "booked"/"open" -- no "completed" and no
        "no_show" row exists in the 24 months written before the generator emitted the full enum
        -- so attended_slots and no_show_count were structurally zero and NO_SHOW_RATE_PCT drew a
        flat 0.0 line for all 75 doctors. The signal is present in the data though: 17,341 booked
        slots have no OPConsultation against them. A booked slot with a consultation was attended;
        a booked slot without one was a no-show. Returns all-False (not a guess) when the frame
        carries no slot ids to join on.
        """
        slot_ids = frame.get("id")
        if slot_ids is None:
            return pd.Series(False, index=frame.index)
        if self._consulted_slot_ids is None:
            self._consulted_slot_ids = set(
                OPConsultation.objects.exclude(slot__isnull=True).values_list("slot_id", flat=True).distinct()
            )
        return slot_ids.isin(self._consulted_slot_ids)

    @staticmethod
    def _duration_minutes(frame, start_col, end_col):
        # utc=True keeps both sides consistently tz-aware regardless of whether the column is
        # entirely null (converts tz-naive otherwise) -- see the session_started_on_time_count
        # comment above for the failure this avoids.
        start = pd.to_datetime(frame.get(start_col), errors="coerce", utc=True)
        end = pd.to_datetime(frame.get(end_col), errors="coerce", utc=True)
        return ((end - start).dt.total_seconds() / 60).clip(lower=0).fillna(0)

    @staticmethod
    def _bool_metric(series, default=False):
        if series is None:
            return pd.Series(dtype=float)
        if getattr(series, "dtype", None) == bool:
            return series.astype(int)
        lowered = series.astype(str).str.strip().str.lower()
        truthy = {"1", "true", "yes", "y", "booked", "completed", "open" if default else ""}
        truthy.discard("")
        return lowered.isin(truthy).astype(int)

    def _supported_scopes(self, measure):
        # "room" is included unconditionally rather than pulled from base_entity-matched KPIs:
        # ROOM_UTIL_PCT's base entity is procedure_case, but its denominator measure
        # (ot_staffed_minutes) is based on ot_session, so a base_entity-only union would never
        # give the denominator a room-scope row. The grouping loop skips any scope whose
        # scope_key__ column is absent from the frame, so this is a no-op for the entities that
        # carry no room_code.
        scopes = set(DEFAULT_SCOPE_TYPES) | {"room"}
        for kpi in KpiDefinition.objects.filter(base_entity=measure.base_entity):
            scopes.update(kpi.supported_dimensions or [])
        return [scope for scope in scopes if scope != "month"]

    def _aggregate_measure(self, aggregation, series):
        clean = pd.to_numeric(series, errors="coerce")
        if aggregation == MeasureDefinition.Aggregation.SUM:
            return float(clean.fillna(0).sum())
        if aggregation == MeasureDefinition.Aggregation.COUNT:
            return int(series.notna().sum())
        if aggregation == MeasureDefinition.Aggregation.COUNT_DISTINCT:
            return int(series.dropna().astype(str).nunique())
        if aggregation == MeasureDefinition.Aggregation.AVG:
            return float(clean.mean() or 0)
        if aggregation == MeasureDefinition.Aggregation.MIN:
            return float(clean.min() or 0)
        if aggregation == MeasureDefinition.Aggregation.MAX:
            return float(clean.max() or 0)
        return float(clean.fillna(0).sum())

    def _compute_kpis(self, run, measure_context, kpi_codes=None):
        """kpi_codes defaults to None (all active KPIs, existing full-recompute behavior). When
        set, only those KPIs are evaluated. No separate scope/period filter is needed here --
        all_scope_keys is already derived from measure_context, which the incremental engine
        already restricted via _compute_measures' own scope_period_filter."""
        versions = {version.kpi.code: version for version in KpiVersion.objects.select_related("kpi").filter(is_active=True)}
        if kpi_codes is not None:
            versions = {code: version for code, version in versions.items() if code in kpi_codes}
        dependencies = {code: {ref for ref in FormulaCompiler.references((version.formula_dsl or {}).get("expression") or version.formula_dsl) if ref in versions} for code, version in versions.items()}
        ordered = DependencyScheduler.order(dependencies) if dependencies else []
        kpi_context = defaultdict(dict)
        all_scope_keys = set(measure_context.keys())
        skipped = set()
        for code in ordered:
            version = versions[code]
            formula = (version.formula_dsl or {}).get("expression") or version.formula_dsl
            goal = float((version.formula_dsl or {}).get("goal", 0) or 0)
            sql = FormulaCompiler.compile_sql(formula)
            refs = FormulaCompiler.references(formula)
            for scope_tuple in all_scope_keys:
                scope_type, scope_key, period = scope_tuple
                if scope_type not in (version.kpi.supported_dimensions or [scope_type]):
                    continue
                ctx = {**measure_context.get(scope_tuple, {}), **kpi_context.get(scope_tuple, {})}
                # A scope-period lands in measure_context if ANY measure produced a row there, so
                # every KPI used to be written for every scope -- OT_UTIL_PCT got a 0.00 row for
                # the 31 of 75 doctors who never step into an OT, and those flat-zero rows are
                # what made so many trend charts look identical. No source measure present means
                # the KPI is not applicable at this scope, which is different from measuring zero.
                if refs and not (refs & ctx.keys()):
                    skipped.add((version.kpi_id, scope_type, scope_key, pd.Timestamp(period).date()))
                    continue
                value = FormulaCompiler.evaluate(formula, ctx)
                attainment = (float(value or 0) / goal * 100) if goal and version.kpi.direction == KpiDefinition.Direction.HIGHER_IS_BETTER else ((goal / float(value) * 100) if goal and float(value or 0) else 0)
                status = "MET" if attainment >= 100 else ("AT RISK" if attainment >= 92 else "BREACHED")
                period_start = pd.Timestamp(period).date()
                result = KpiResult.objects.create(
                    calculation_run=run,
                    kpi=version.kpi,
                    kpi_version=version,
                    scope_type=scope_type,
                    scope_key=scope_key,
                    scope_label=self._scope_label(scope_type, scope_key),
                    period_start=period_start,
                    period_end=(pd.Timestamp(period_start) + pd.offsets.MonthEnd(1)).date(),
                    numerator=Decimal(str(value or 0)),
                    denominator=Decimal("1"),
                    value=Decimal(str(value or 0)),
                    goal=Decimal(str(goal)),
                    attainment=Decimal(str(attainment)),
                    status=status,
                    unit=version.kpi.unit,
                    # Was inverted: defaulted to "m" ($-millions) for ANY unit not in a small
                    # allowlist, so a KPI with unit="minutes" (the first non-Percentage/INR/days
                    # unit ever seeded -- AVG_QUEUE_WAIT_MINUTES) rendered as "$15.00M" instead of
                    # "15". Only currency should use the $M format; everything else (minutes,
                    # days, count, etc.) is a plain number.
                    fmt="pct" if version.kpi.unit.lower().startswith("percentage") else ("m" if version.kpi.unit.upper() == "INR" else "int"),
                    prior_period_value=Decimal("0"),
                    source_record_count=0,
                    evidence_summary={"id": self.kpi_result_id(code, scope_type, scope_key), "sql": sql},
                )
                kpi_context[scope_tuple][code] = float(result.value or 0)
        self._retire_stale_kpi_results(run, skipped, versions)

    def _retire_stale_kpi_results(self, run, skipped, versions):
        """Supersede published rows this run deliberately did not rewrite.

        Two cases, both of which otherwise leave a stale row as the "current" value forever
        (the projection layer reads latest-published-per-(kpi, scope), not latest-run):
          1. A KPI whose supported_dimensions changed -- ROOM_UTIL_PCT moved from doctor scope to
             room scope, so its 75 old doctor rows would keep serving the duplicated
             CONSULT_UTIL_PCT series.
          2. A (kpi, scope, period) skipped above for having no source measure -- e.g. the
             flat-zero OT rows for doctors who run no cases.
        """
        # Grouped into one UPDATE per (kpi, scope_type, period) rather than one per skipped
        # tuple -- the skipped set is KPIs x scopes x periods, which is thousands of statements
        # inside the run's transaction otherwise.
        by_group = defaultdict(list)
        for kpi_id, scope_type, scope_key, period_start in skipped:
            by_group[(kpi_id, scope_type, period_start)].append(scope_key)
        for (kpi_id, scope_type, period_start), scope_keys in by_group.items():
            KpiResult.objects.filter(
                kpi_id=kpi_id, scope_type=scope_type, scope_key__in=scope_keys,
                period_start=period_start, lifecycle_state=LifecycleState.PUBLISHED,
            ).exclude(calculation_run=run).update(lifecycle_state=LifecycleState.SUPERSEDED)
        for version in versions.values():
            supported = version.kpi.supported_dimensions or []
            if not supported:
                continue
            KpiResult.objects.filter(
                kpi=version.kpi, lifecycle_state=LifecycleState.PUBLISHED,
            ).exclude(scope_type__in=supported).update(lifecycle_state=LifecycleState.SUPERSEDED)

    def _compute_signals(self, run, signal_codes=None):
        qs = SignalDefinition.objects.filter(is_active=True)
        if signal_codes is not None:
            qs = qs.filter(code__in=signal_codes)
        for signal in qs:
            condition = signal.condition_dsl or {}
            kpi_code = condition.get("kpi")
            threshold = float(condition.get("threshold", 0) or 0)
            op = condition.get("op", "gt")
            for result in KpiResult.objects.filter(calculation_run=run, kpi__code=kpi_code):
                value = float(result.value or 0)
                matched = {
                    "gt": value > threshold,
                    "gte": value >= threshold,
                    "lt": value < threshold,
                    "lte": value <= threshold,
                    "eq": value == threshold,
                }.get(op, False)
                if not matched:
                    continue
                severity_policy = signal.severity_policy or {}
                severity = SignalOccurrence.Severity.MEDIUM
                if "critical" in severity_policy and ((op in {"lt", "lte"} and value <= float(severity_policy["critical"])) or (op in {"gt", "gte"} and value >= float(severity_policy["critical"]))):
                    severity = SignalOccurrence.Severity.CRITICAL
                elif "high" in severity_policy and ((op in {"lt", "lte"} and value <= float(severity_policy["high"])) or (op in {"gt", "gte"} and value >= float(severity_policy["high"]))):
                    severity = SignalOccurrence.Severity.HIGH
                SignalOccurrence.objects.create(
                    signal_definition=signal,
                    calculation_run=run,
                    kpi_result=result,
                    scope_type=result.scope_type,
                    scope_key=result.scope_key,
                    scope_label=result.scope_label,
                    severity=severity,
                    confidence_score=Decimal(str((signal.confidence_policy or {}).get("default", 0.8))),
                    observed_value=result.value,
                    threshold_value=Decimal(str(threshold)),
                    impact_amount=Decimal(str(round(real_financial_exposure(result.scope_type, result.scope_key), 2))),
                    impact_unit="INR",
                    evidence_payload={"sql": result.evidence_summary.get("sql")},
                )

    def _compute_situations(self, run, situation_codes=None):
        qs = SituationDefinition.objects.filter(is_active=True)
        if situation_codes is not None:
            qs = qs.filter(code__in=situation_codes)
        for definition in qs:
            signal_codes = (definition.composition_rule or {}).get("signals", [])
            signals = SignalOccurrence.objects.filter(calculation_run=run, signal_definition__code__in=signal_codes)
            grouped = defaultdict(list)
            for signal in signals:
                grouped[(signal.scope_type, signal.scope_key, signal.scope_label)].append(signal)
            for (scope_type, scope_key, scope_label), items in grouped.items():
                # Each signal in `items` already carries the same real exposure for this scope
                # (see _compute_signals) -- summing them would multiply it by len(items) instead
                # of reporting the real amount once.
                impact = real_financial_exposure(scope_type, scope_key)
                confidence = np.mean([float(item.confidence_score or 0) for item in items]) if items else 0
                situation = SituationOccurrence.objects.create(
                    situation_definition=definition,
                    calculation_run=run,
                    scope_type=scope_type,
                    scope_key=scope_key,
                    scope_label=scope_label,
                    title=f"{scope_label} {definition.name.lower()}",
                    severity="high" if impact > 0 else "medium",
                    confidence_score=Decimal(str(round(confidence, 2))),
                    impact_amount=Decimal(str(round(impact, 2))),
                    impact_unit="INR",
                    summary=f"{len(items)} supporting signals indicate {definition.name.lower()} for {scope_label}.",
                    evidence_payload={"signalCount": len(items)},
                )
                for signal in items:
                    SituationEvidence.objects.create(situation=situation, signal=signal, evidence_type="signal", payload={"signalCode": signal.signal_definition.code})
                self._create_rca_recommendation_action(run, situation)

    def _create_rca_recommendation_action(self, run, situation):
        rec_code = (situation.situation_definition.composition_rule or {}).get("recommendation")
        rec_def = (RecommendationDefinition.objects.filter(code=rec_code).first() if rec_code else None) or RecommendationDefinition.objects.filter(domain=situation.situation_definition.domain).first() or RecommendationDefinition.objects.first()
        multiplier = AgentLearningService.recommendation_multiplier(rec_def.code if rec_def else "", domain=rec_def.domain if rec_def else None, scope_type=situation.scope_type, owner_role=rec_def.owner_role if rec_def else None)
        confidence = float(situation.confidence_score or 0) * multiplier
        RcaFinding.objects.create(
            calculation_run=run,
            driver_code=f"{situation.situation_definition.code}_DRIVER",
            title=f"{situation.situation_definition.name} is driven by repeated KPI breaches and supporting signals.",
            confidence_score=Decimal(str(round(min(confidence, 0.99), 2))),
            impact_amount=situation.impact_amount,
            impact_unit=situation.impact_unit,
            evidence_payload=situation.evidence_payload,
            recommendation_payload={"recommendationCode": rec_def.code if rec_def else None},
            kpi_result=situation.evidence_items.first().signal.kpi_result if situation.evidence_items.exists() else None,
        )
        if not rec_def:
            return
        rec = RecommendationInstance.objects.create(
            recommendation_definition=rec_def,
            calculation_run=run,
            situation=situation,
            title=rec_def.name,
            priority=RecommendationInstance.Priority.HIGH,
            confidence_score=Decimal(str(round(min(confidence, 0.99), 2))),
            expected_recovery_amount=situation.impact_amount,
            expected_recovery_unit=situation.impact_unit,
            payload={"learningMultiplier": multiplier},
        )
        action = ActionTask.objects.create(
            recommendation=rec,
            owner_role=rec_def.owner_role or situation.situation_definition.owner_role or "Operations head",
            title=rec.title,
            due_at=timezone.now() + timedelta(hours=rec_def.sla_hours or 48),
            status=ActionTask.Status.OPEN,
            expected_recovery_amount=rec.expected_recovery_amount,
        )
        ActionStatusHistory.objects.create(action_task=action, to_status=ActionTask.Status.OPEN, notes="Created by generic computation engine")
        self._create_agent_artifact(run, situation, rec, action)

    def _compute_forecasts(self, run):
        model = ForecastModelDefinition.objects.filter(is_active=True).first()
        if not model:
            return
        frun = ForecastRun.objects.create(calculation_run=run, model_definition=model, status=ForecastRun.Status.RUNNING, started_at=timezone.now())
        trained = 0
        for result in KpiResult.objects.filter(calculation_run=run):
            history = list(KpiResult.objects.filter(kpi=result.kpi, scope_type=result.scope_type, scope_key=result.scope_key).order_by("period_start").values_list("value", flat=True))
            artifact = MlLifecycleService.train_forecast_artifact(model, kpi_code=result.kpi.code, scope_type=result.scope_type, scope_key=result.scope_key)
            pred = MlLifecycleService.predict_next(artifact, len(history))
            ForecastResult.objects.create(
                forecast_run=frun,
                kpi_result=result,
                scope_type=result.scope_type,
                scope_key=result.scope_key,
                horizon_label="next_month",
                forecast_period=result.period_end + timedelta(days=1),
                predicted_value=Decimal(str(round(pred, 6))),
                ci_low=Decimal(str(round(pred - max(artifact.mae, 0.01), 6))),
                ci_high=Decimal(str(round(pred + max(artifact.mae, 0.01), 6))),
                supporting_features={"historyPoints": len(history), "mae": artifact.mae, "rmse": artifact.rmse, "trainPoints": artifact.train_points, "validationPoints": artifact.validation_points},
            )
            trained += 1
        frun.status = ForecastRun.Status.COMPLETED
        frun.completed_at = timezone.now()
        frun.metrics_payload = {"trainedModels": trained, "method": "validated_linear_trend", "modelLifecycle": model.execution_config.get("lifecycle", {})}
        frun.save(update_fields=["status", "completed_at", "metrics_payload", "updated_at"])

    def _create_agent_artifact(self, run, situation, rec, action):
        agent = AgentDefinition.objects.filter(is_active=True).first()
        if not agent:
            return
        learned = AgentLearningService.recommendation_learning_snapshot(
            rec.recommendation_definition.code if rec.recommendation_definition else "",
            domain=rec.recommendation_definition.domain if rec.recommendation_definition else None,
            scope_type=situation.scope_type,
            owner_role=action.owner_role,
        )
        fallback_recommend = rec.title
        if learned.get("successRate") is not None:
            fallback_recommend = f"{rec.title}. Contextual completion effectiveness: {round(float(learned.get('successRate', 0)) * 100, 1)}%."
        prompt = "Produce a six-layer operational answer with observe, compare, explain, impact, predict, recommend."
        task_contract = AgentTaskingService.assignment_contract(
            agent=agent,
            situation=situation,
            recommendation=rec,
            action=action,
        )
        context = {
            "situation": situation.title,
            "scopeType": situation.scope_type,
            "scopeLabel": situation.scope_label,
            "impactAmount": float(situation.impact_amount or 0),
            "confidence": float(situation.confidence_score or 0),
            "learning": learned,
            "recommendation": rec.title,
            "taskContract": task_contract,
        }
        response = AgentOrchestratorService.run(
            agent_name=agent.name,
            prompt=prompt,
            context=context,
            fallback_builder=lambda: fallback_recommend,
        )
        agent_run = AgentRun.objects.create(
            agent=agent,
            calculation_run=run,
            situation=situation,
            recommendation=rec,
            action_task=action,
            status=AgentRun.Status.COMPLETED,
            started_at=timezone.now(),
            completed_at=timezone.now(),
            input_payload={"situation": situation.title, "context": context, "taskContract": task_contract},
            output_payload={"recommend": response.content, "mode": response.mode, "metadata": response.metadata, "taskContract": task_contract},
        )
        AgentArtifact.objects.create(
            agent_run=agent_run,
            artifact_type="answer",
            title=situation.title,
            payload={
                "id": slugify(situation.scope_key),
                "kind": situation.scope_type,
                "name": situation.scope_label,
                "owner": action.owner_role,
                "value": f"INR {float(situation.impact_amount or 0):,.0f}",
                "subtitle": f"Operational six-layer answer · {response.mode}",
                "kpis": [{"v": f"{float(situation.confidence_score or 0) * 100:.0f}%", "l": "Confidence"}, {"v": f"{round(float(learned.get('successRate', 0)) * 100, 1)}%", "l": "Learned success"}],
                "chart": {"series": [round(float(situation.confidence_score or 0) * 100, 2)], "goal": 80, "unit": "Index"},
                "observe": situation.summary,
                "compare": f"Impact is approximately INR {float(situation.impact_amount or 0):,.0f}.",
                "explain": "Derived from mapped source records, KPI results, linked signal evidence, and action-outcome learning memory.",
                "impact": f"{len(list(situation.evidence_items.all()))} evidence items support this condition.",
                "predict": "Forecast trend has been generated for the supporting KPI set.",
                "recommend": response.content,
                "actions": [{"id": str(action.id), "label": action.title, "done": "Action created."}],
                "taskContract": task_contract,
                "agentMode": response.mode,
                "agentMetadata": response.metadata,
            },
        )

    def _sync_learning_into_recommendations(self):
        AgentLearningService.refresh_memory()

    def _update_run(self, run):
        run.status = CalculationRun.Status.COMPLETED
        run.measures_computed = MeasureResult.objects.filter(calculation_run=run).count()
        run.kpis_computed = KpiResult.objects.filter(calculation_run=run).count()
        run.signals_detected = SignalOccurrence.objects.filter(calculation_run=run).count()
        run.situations_formed = SituationOccurrence.objects.filter(calculation_run=run).count()
        run.forecasts_generated = ForecastResult.objects.filter(forecast_run__calculation_run=run).count()
        run.recommendations_generated = RecommendationInstance.objects.filter(calculation_run=run).count()
        run.agent_runs_triggered = AgentRun.objects.filter(calculation_run=run).count()
        run.rca_hypotheses_evaluated = RcaFinding.objects.filter(calculation_run=run).count()
        run.records_processed = self.upload_batch.valid_rows or self.upload_batch.rows_received
        run.duration_ms = max(1000, run.measures_computed + run.kpis_computed)
        run.started_at = run.started_at or timezone.now()
        run.completed_at = timezone.now()
        run.save()

    @staticmethod
    def kpi_result_id(kpi_code, scope_type, scope_key):
        return f"{slugify(kpi_code)}--{scope_type}--{slugify(str(scope_key))}"
