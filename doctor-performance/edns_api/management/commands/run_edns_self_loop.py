import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand
from django.test import Client
from django.utils import timezone

from edns_agents.models import AgentArtifact, AgentDefinition, AgentRun, AgentSkillBinding
from edns_canonical.models import (
    AppointmentSlot,
    BillingCharge,
    Claim,
    ClaimStatusEvent,
    CreditAccount,
    Department,
    Doctor,
    DoctorContract,
    DoctorSession,
    Facility,
    OPConsultation,
    Payer,
    Payment,
    RemittanceAllocation,
    Specialty,
)
from edns_engine.models import CalculationRun, KpiResult, KpiResultEvidence, MeasureResult, RcaFinding
from edns_ingestion.models import CanonicalLineageRecord, UploadBatch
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
from edns_metadata.models import (
    CanonicalEntityDefinition,
    CanonicalFieldDefinition,
    KpiDefinition,
    KpiVersion,
    MeasureDefinition,
    MeasureVersion,
    SourceSystem,
)


class Command(BaseCommand):
    help = "Run a self-loop engineering test across the implemented EDNS foundation and emit a report."

    def add_arguments(self, parser):
        parser.add_argument(
            "--report",
            default="docs/EDNS_SELF_LOOP_REPORT.txt",
            help="Path relative to doctor-performance/ for the generated self-loop report.",
        )

    def handle(self, *args, **options):
        report_rel_path = options["report"]
        base_dir = Path(__file__).resolve().parents[3]
        report_path = base_dir / report_rel_path
        report_path.parent.mkdir(parents=True, exist_ok=True)

        source_system = self._seed_metadata()
        upload = self._create_upload_through_api(source_system.code)
        run = self._create_run_through_api(upload.upload_id)
        self._seed_canonical_and_results(upload, run)
        self._refresh_run_counters(run)

        client = Client()
        architecture = client.get("/api/v1/architecture/").json()
        platform_status = client.get("/api/v1/platform/status").json()
        run_detail = client.get(f"/api/v1/computation-runs/{run.run_id}").json()

        report = {
            "generatedAt": timezone.now().isoformat(),
            "uploadId": upload.upload_id,
            "runId": run.run_id,
            "selfLoopSummary": {
                "implementedFlow": [
                    "metadata registry",
                    "upload orchestration",
                    "canonical persistence",
                    "measure result persistence",
                    "kpi result persistence",
                    "signal persistence",
                    "situation persistence",
                    "forecast persistence",
                    "recommendation persistence",
                    "action persistence",
                    "agent persistence",
                    "api status projection",
                ],
                "testMethod": "Django test client + seeded sample graph + persisted evidence chain",
            },
            "apiChecks": {
                "architecture": architecture,
                "platformStatus": platform_status,
                "runDetail": run_detail,
            },
            "recordCounts": self._collect_counts(),
            "pendingImplementation": [
                "Workbook parser for EDNS_Doctor_Credit_Live_Upload_Dataset.xlsx is not implemented yet.",
                "Source-sheet schema inference and row-level validation pipeline are placeholders.",
                "SQL measure compiler is not implemented yet.",
                "Formula DSL execution against canonical data is not implemented yet.",
                "KPI scheduler and dependency execution are metadata-ready but not executing formulas yet.",
                "Signal evaluators and situation composer are persisted but not automated yet.",
                "Forecast/ML runners are modeled but not training or scoring yet.",
                "Agent workflows are modeled but not invoking LLM tools or orchestration yet.",
                "Full API_SPEC.md analytical endpoints are not projected yet.",
                "Authentication, RBAC, and audit policies are not implemented yet.",
            ],
        }

        report_text = self._render_report(report)
        report_path.write_text(report_text)
        self.stdout.write(self.style.SUCCESS(f"EDNS self-loop report written to {report_path}"))

    def _seed_metadata(self):
        source_system, _ = SourceSystem.objects.get_or_create(
            code="edns_demo_excel",
            defaults={
                "name": "EDNS Demo Excel Upload",
                "source_type": SourceSystem.SourceType.EXCEL,
                "description": "Synthetic UI upload source for self-loop testing.",
            },
        )

        entities = {
            "doctor_session": ("Doctor Session", "transaction", "one row per doctor session", "scheduled_date", False, True),
            "op_consultation": ("OP Consultation", "transaction", "one row per consultation", "occurred_at", False, True),
            "billing_charge": ("Billing Charge", "transaction", "one row per charge line", "charge_captured_at", False, True),
            "claim": ("Claim", "transaction", "one row per claim", "service_date", False, True),
            "payment": ("Payment", "transaction", "one row per payment", "received_at", False, True),
        }
        entity_objs = {}
        for code, values in entities.items():
            entity_objs[code], _ = CanonicalEntityDefinition.objects.get_or_create(
                code=code,
                defaults={
                    "name": values[0],
                    "layer": values[1],
                    "business_grain": values[2],
                    "time_field_code": values[3],
                    "is_dimension": values[4],
                    "is_fact": values[5],
                    "status": CanonicalEntityDefinition.Status.ACTIVE,
                },
            )

        fields = [
            ("doctor_session", "published_minutes", "Published Minutes", "integer", "measure", "minutes"),
            ("op_consultation", "productive_minutes", "Productive Minutes", "integer", "measure", "minutes"),
            ("billing_charge", "net_billable_amount", "Net Billable Amount", "decimal", "measure", "INR"),
            ("claim", "submitted_amount", "Submitted Amount", "decimal", "measure", "INR"),
            ("payment", "allocated_receipt_amount", "Allocated Receipt Amount", "decimal", "measure", "INR"),
        ]
        field_objs = {}
        for entity_code, code, name, data_type, role, unit in fields:
            field_objs[code], _ = CanonicalFieldDefinition.objects.get_or_create(
                entity=entity_objs[entity_code],
                code=code,
                defaults={
                    "name": name,
                    "data_type": data_type,
                    "role": role,
                    "unit": unit,
                    "nullable": False,
                    "is_required_for_compute": True,
                },
            )

        measure_specs = [
            ("available_doctor_minutes", "Available Doctor Minutes", "doctor_session", "published_minutes", "sum", "minutes"),
            ("productive_consultation_minutes", "Productive Consultation Minutes", "op_consultation", "productive_minutes", "sum", "minutes"),
            ("net_billed_amount", "Net Billed Amount", "billing_charge", "net_billable_amount", "sum", "INR"),
            ("submitted_claim_amount", "Submitted Claim Amount", "claim", "submitted_amount", "sum", "INR"),
            ("allocated_receipt_amount", "Allocated Receipt Amount", "payment", "allocated_receipt_amount", "sum", "INR"),
        ]
        measure_objs = {}
        for code, name, entity_code, field_code, aggregation, unit in measure_specs:
            measure_objs[code], _ = MeasureDefinition.objects.get_or_create(
                code=code,
                defaults={
                    "name": name,
                    "base_entity": entity_objs[entity_code],
                    "value_field": field_objs[field_code],
                    "aggregation": aggregation,
                    "unit": unit,
                    "status": MeasureDefinition.Status.ACTIVE,
                },
            )
            MeasureVersion.objects.get_or_create(
                measure=measure_objs[code],
                version=1,
                defaults={"expression_dsl": {"operator": aggregation, "measure": code}, "is_active": True},
            )

        util_kpi, _ = KpiDefinition.objects.get_or_create(
            code="DOCTOR_CONSULTATION_UTIL",
            defaults={
                "name": "Doctor Consultation Utilisation",
                "domain": "doctor-utilisation",
                "description": "Productive consultation minutes divided by available doctor minutes.",
                "unit": "Percentage",
                "direction": KpiDefinition.Direction.HIGHER_IS_BETTER,
                "base_entity": entity_objs["doctor_session"],
                "supported_dimensions": ["facility", "department", "specialty", "doctor", "month"],
                "status": KpiDefinition.Status.ACTIVE,
            },
        )
        KpiVersion.objects.get_or_create(
            kpi=util_kpi,
            version=1,
            defaults={
                "formula_dsl": {
                    "operator": "multiply",
                    "arguments": [
                        {
                            "operator": "safe_divide",
                            "arguments": [
                                {"operator": "sum", "measure": "productive_consultation_minutes"},
                                {"operator": "sum", "measure": "available_doctor_minutes"},
                            ],
                        },
                        100,
                    ],
                },
                "numerator_measure": measure_objs["productive_consultation_minutes"],
                "denominator_measure": measure_objs["available_doctor_minutes"],
                "is_active": True,
            },
        )

        realisation_kpi, _ = KpiDefinition.objects.get_or_create(
            code="CREDIT_REALISATION_PCT",
            defaults={
                "name": "Credit Realisation Percent",
                "domain": "credit-realisation",
                "description": "Allocated receipts divided by submitted credit amount.",
                "unit": "Percentage",
                "direction": KpiDefinition.Direction.HIGHER_IS_BETTER,
                "base_entity": entity_objs["claim"],
                "supported_dimensions": ["payer", "doctor", "month"],
                "status": KpiDefinition.Status.ACTIVE,
            },
        )
        KpiVersion.objects.get_or_create(
            kpi=realisation_kpi,
            version=1,
            defaults={
                "formula_dsl": {
                    "operator": "multiply",
                    "arguments": [
                        {
                            "operator": "safe_divide",
                            "arguments": [
                                {"operator": "sum", "measure": "allocated_receipt_amount"},
                                {"operator": "sum", "measure": "submitted_claim_amount"},
                            ],
                        },
                        100,
                    ],
                },
                "numerator_measure": measure_objs["allocated_receipt_amount"],
                "denominator_measure": measure_objs["submitted_claim_amount"],
                "is_active": True,
            },
        )

        SignalDefinition.objects.get_or_create(
            code="LOW_DOCTOR_UTIL",
            defaults={
                "name": "Low Doctor Utilisation",
                "signal_type": SignalDefinition.SignalType.DETERMINISTIC,
                "domain": "doctor-utilisation",
                "condition_dsl": {"operator": "lt", "left": "kpi.value", "right": 82},
                "severity_policy": {"high_below": 70},
                "confidence_policy": {"default": 0.91},
            },
        )
        SituationDefinition.objects.get_or_create(
            code="CARDIO_CAPACITY_MISMATCH",
            defaults={
                "name": "Cardiology Capacity Mismatch",
                "domain": "doctor-utilisation",
                "composition_rule": {"requires": ["LOW_DOCTOR_UTIL"]},
                "owner_role": "Schedule owner",
            },
        )
        ForecastModelDefinition.objects.get_or_create(
            code="UTIL_FORECAST_V1",
            defaults={
                "name": "Utilisation Forecast V1",
                "model_type": ForecastModelDefinition.ModelType.TIME_SERIES,
                "target_code": "DOCTOR_CONSULTATION_UTIL",
                "feature_spec": {"window": 14, "frequency": "monthly"},
            },
        )
        RecommendationDefinition.objects.get_or_create(
            code="SHIFT_SESSION_TO_EVENING",
            defaults={
                "name": "Shift Session To Evening",
                "domain": "doctor-utilisation",
                "eligibility_rule": {"situation": "CARDIO_CAPACITY_MISMATCH"},
                "owner_role": "Operations head",
                "sla_hours": 48,
            },
        )
        agent, _ = AgentDefinition.objects.get_or_create(
            code="ASK_EDNS_NARRATIVE",
            defaults={
                "name": "Ask EDNS Narrative Agent",
                "agent_type": AgentDefinition.AgentType.NARRATIVE,
                "execution_policy": {"mode": "on-demand"},
                "prompt_template": "Summarize observe, compare, explain, impact, predict, recommend.",
            },
        )
        AgentSkillBinding.objects.get_or_create(agent=agent, skill_code="narrative-composition")

        return source_system

    def _create_upload_through_api(self, source_system_code):
        client = Client()
        response = client.post(
            "/api/v1/uploads/operational-data",
            data={
                "sourceSystemCode": source_system_code,
                "metadata": {
                    "workbook": "EDNS_Doctor_Credit_Live_Upload_Dataset.xlsx",
                    "modules": ["doctor-utilisation", "credit-realisation"],
                },
            },
            content_type="application/json",
        )
        if response.status_code != 201:
            raise RuntimeError(f"Upload API failed: {response.status_code} {response.content!r}")
        upload = UploadBatch.objects.get(upload_id=response.json()["uploadId"])
        upload.sheets_received = 11
        upload.rows_received = 17929
        upload.valid_rows = 17929
        upload.rejected_rows = 0
        upload.status = UploadBatch.Status.VALIDATED
        upload.validation_summary = {"status": "validated", "duplicateRows": 0}
        upload.save()
        return upload

    def _create_run_through_api(self, upload_id):
        client = Client()
        response = client.post(
            "/api/v1/computation-runs",
            data={
                "uploadId": upload_id,
                "modules": ["doctor-utilisation", "credit-realisation"],
                "periodStart": "2026-06-01",
                "periodEnd": "2026-06-30",
                "asOfDate": "2026-07-18",
            },
            content_type="application/json",
        )
        if response.status_code != 201:
            raise RuntimeError(f"Run API failed: {response.status_code} {response.content!r}")
        return CalculationRun.objects.get(run_id=response.json()["runId"])

    def _seed_canonical_and_results(self, upload, run):
        facility, _ = Facility.objects.get_or_create(code="FAC01", defaults={"name": "ExperienceFlow Central Hospital", "city": "Bengaluru"})
        specialty, _ = Specialty.objects.get_or_create(code="CARD", defaults={"name": "Cardiology"})
        department, _ = Department.objects.get_or_create(code="OPD-CARD", defaults={"name": "Cardiology OPD", "facility": facility})
        doctor, _ = Doctor.objects.get_or_create(
            code="D009",
            defaults={"name": "Dr Dev Patel", "specialty": specialty, "department": department, "facility": facility},
        )
        DoctorContract.objects.get_or_create(
            doctor=doctor,
            effective_from=date(2026, 1, 1),
            defaults={"contract_type": DoctorContract.ContractType.REVENUE_SHARE, "revenue_share_pct": Decimal("22.50")},
        )
        payer, _ = Payer.objects.get_or_create(code="PAY001", defaults={"name": "National Insurance", "approved_credit_limit_amount": Decimal("50000000.00")})
        CreditAccount.objects.get_or_create(
            account_code="CA001",
            defaults={"payer": payer, "facility": facility, "approved_limit_amount": Decimal("50000000.00")},
        )

        session, _ = DoctorSession.objects.get_or_create(
            session_code="SES-D009-20260612-AM",
            defaults={
                "doctor": doctor,
                "facility": facility,
                "department": department,
                "specialty": specialty,
                "scheduled_date": date(2026, 6, 12),
                "start_at": timezone.make_aware(datetime(2026, 6, 12, 14, 0)),
                "end_at": timezone.make_aware(datetime(2026, 6, 12, 18, 0)),
                "published_minutes": 240,
                "blocked_minutes": 15,
                "status": DoctorSession.Status.COMPLETED,
            },
        )
        slot, _ = AppointmentSlot.objects.get_or_create(
            slot_code="SLT-D009-001",
            defaults={
                "session": session,
                "starts_at": timezone.make_aware(datetime(2026, 6, 12, 14, 0)),
                "ends_at": timezone.make_aware(datetime(2026, 6, 12, 14, 20)),
                "duration_minutes": 20,
                "is_bookable": True,
                "booking_status": AppointmentSlot.BookingStatus.COMPLETED,
                "patient_identifier": "PAT001",
            },
        )
        consultation, _ = OPConsultation.objects.get_or_create(
            consultation_code="CONS-001",
            defaults={
                "doctor": doctor,
                "session": session,
                "slot": slot,
                "occurred_at": timezone.make_aware(datetime(2026, 6, 12, 14, 5)),
                "patient_identifier": "PAT001",
                "checked_in_at": timezone.make_aware(datetime(2026, 6, 12, 13, 55)),
                "started_at": timezone.make_aware(datetime(2026, 6, 12, 14, 7)),
                "completed_at": timezone.make_aware(datetime(2026, 6, 12, 14, 22)),
                "queue_wait_minutes": 12,
            },
        )
        charge, _ = BillingCharge.objects.get_or_create(
            charge_code="CHG-001",
            defaults={
                "consultation": consultation,
                "doctor": doctor,
                "department": department,
                "payer": payer,
                "service_code": "CONSULT-CARD",
                "gross_amount": Decimal("3500.00"),
                "discount_amount": Decimal("200.00"),
                "package_adjustment_amount": Decimal("0.00"),
                "net_billable_amount": Decimal("3300.00"),
                "patient_responsibility_amount": Decimal("300.00"),
                "payer_responsibility_amount": Decimal("3000.00"),
                "charge_captured_at": timezone.make_aware(datetime(2026, 6, 12, 14, 30)),
                "billed_at": timezone.make_aware(datetime(2026, 6, 12, 15, 0)),
                "status": BillingCharge.Status.BILLED,
            },
        )
        claim, _ = Claim.objects.get_or_create(
            claim_code="CLM-001",
            defaults={
                "charge": charge,
                "payer": payer,
                "doctor": doctor,
                "department": department,
                "service_date": date(2026, 6, 12),
                "submitted_at": timezone.make_aware(datetime(2026, 6, 14, 10, 0)),
                "due_date": date(2026, 7, 14),
                "billed_amount": Decimal("3000.00"),
                "submitted_amount": Decimal("3000.00"),
                "approved_amount": Decimal("2600.00"),
                "paid_amount": Decimal("1800.00"),
                "denied_amount": Decimal("200.00"),
                "short_paid_amount": Decimal("600.00"),
                "outstanding_amount": Decimal("1200.00"),
                "status": Claim.Status.PARTIALLY_PAID,
            },
        )
        ClaimStatusEvent.objects.get_or_create(
            claim=claim,
            status_code="submitted",
            event_at=timezone.make_aware(datetime(2026, 6, 14, 10, 0)),
        )
        payment, _ = Payment.objects.get_or_create(
            payment_code="PAY-001",
            defaults={
                "payer": payer,
                "received_at": timezone.make_aware(datetime(2026, 7, 5, 11, 0)),
                "amount": Decimal("1800.00"),
                "reference_number": "RM-1001",
            },
        )
        RemittanceAllocation.objects.get_or_create(
            payment=payment,
            claim=claim,
            allocated_at=timezone.make_aware(datetime(2026, 7, 5, 11, 15)),
            defaults={"allocated_amount": Decimal("1800.00"), "allocation_status": RemittanceAllocation.Status.ALLOCATED},
        )

        lineage = CanonicalLineageRecord.objects.create(
            batch=upload,
            canonical_entity=CanonicalEntityDefinition.objects.get(code="billing_charge"),
            canonical_record_pk=charge.charge_code,
            lineage_type=CanonicalLineageRecord.LineageType.DIRECT,
            evidence_payload={"sourceSheet": "Billing_Charges", "sourceRow": 2},
        )

        available_measure = MeasureDefinition.objects.get(code="available_doctor_minutes")
        productive_measure = MeasureDefinition.objects.get(code="productive_consultation_minutes")
        submitted_measure = MeasureDefinition.objects.get(code="submitted_claim_amount")
        allocated_measure = MeasureDefinition.objects.get(code="allocated_receipt_amount")
        util_kpi = KpiDefinition.objects.get(code="DOCTOR_CONSULTATION_UTIL")
        util_version = KpiVersion.objects.get(kpi=util_kpi, version=1)
        real_kpi = KpiDefinition.objects.get(code="CREDIT_REALISATION_PCT")
        real_version = KpiVersion.objects.get(kpi=real_kpi, version=1)

        MeasureResult.objects.create(
            calculation_run=run,
            measure=available_measure,
            scope_type="doctor",
            scope_key=doctor.code,
            scope_label=doctor.name,
            period_start=run.period_start,
            period_end=run.period_end,
            value=Decimal("240.000000"),
            unit="minutes",
            source_record_count=1,
        )
        MeasureResult.objects.create(
            calculation_run=run,
            measure=productive_measure,
            scope_type="doctor",
            scope_key=doctor.code,
            scope_label=doctor.name,
            period_start=run.period_start,
            period_end=run.period_end,
            value=Decimal("147.000000"),
            unit="minutes",
            source_record_count=1,
        )
        MeasureResult.objects.create(
            calculation_run=run,
            measure=submitted_measure,
            scope_type="payer",
            scope_key=payer.code,
            scope_label=payer.name,
            period_start=run.period_start,
            period_end=run.period_end,
            value=Decimal("3000.000000"),
            unit="INR",
            source_record_count=1,
        )
        MeasureResult.objects.create(
            calculation_run=run,
            measure=allocated_measure,
            scope_type="payer",
            scope_key=payer.code,
            scope_label=payer.name,
            period_start=run.period_start,
            period_end=run.period_end,
            value=Decimal("1800.000000"),
            unit="INR",
            source_record_count=1,
        )

        util_result = KpiResult.objects.create(
            calculation_run=run,
            kpi=util_kpi,
            kpi_version=util_version,
            scope_type="doctor",
            scope_key=doctor.code,
            scope_label=doctor.name,
            period_start=run.period_start,
            period_end=run.period_end,
            numerator=Decimal("147.000000"),
            denominator=Decimal("240.000000"),
            value=Decimal("61.250000"),
            goal=Decimal("82.000000"),
            attainment=Decimal("74.695121"),
            status="BREACHED",
            unit="Percentage",
            fmt="pct",
            prior_period_value=Decimal("67.500000"),
            source_record_count=1,
            evidence_summary={"rootEntity": "doctor_session", "sourceRows": 1},
        )
        KpiResultEvidence.objects.create(
            kpi_result=util_result,
            lineage_record=lineage,
            evidence_type="charge-lineage",
            entity_code="billing_charge",
            record_pk=charge.charge_code,
            contribution_amount=Decimal("3300.000000"),
            payload={"serviceCode": charge.service_code},
        )
        RcaFinding.objects.create(
            calculation_run=run,
            kpi_result=util_result,
            driver_code="ROSTER_DEMAND_MISMATCH",
            title="Roster does not match evening demand pattern",
            confidence_score=Decimal("0.89"),
            impact_amount=Decimal("48.000000"),
            impact_unit="unused_slots",
            evidence_payload={"afternoonUtilisation": 61.25, "eveningWaitList": 19},
            recommendation_payload={"candidateRecommendation": "SHIFT_SESSION_TO_EVENING"},
        )

        realisation_result = KpiResult.objects.create(
            calculation_run=run,
            kpi=real_kpi,
            kpi_version=real_version,
            scope_type="payer",
            scope_key=payer.code,
            scope_label=payer.name,
            period_start=run.period_start,
            period_end=run.period_end,
            numerator=Decimal("1800.000000"),
            denominator=Decimal("3000.000000"),
            value=Decimal("60.000000"),
            goal=Decimal("78.000000"),
            attainment=Decimal("76.923077"),
            status="BREACHED",
            unit="Percentage",
            fmt="pct",
            prior_period_value=Decimal("63.000000"),
            source_record_count=1,
            evidence_summary={"rootEntity": "claim", "sourceRows": 1},
        )

        low_util_signal = SignalDefinition.objects.get(code="LOW_DOCTOR_UTIL")
        signal = SignalOccurrence.objects.create(
            signal_definition=low_util_signal,
            calculation_run=run,
            kpi_result=util_result,
            scope_type="doctor",
            scope_key=doctor.code,
            scope_label=doctor.name,
            severity=SignalOccurrence.Severity.HIGH,
            confidence_score=Decimal("0.91"),
            observed_value=Decimal("61.250000"),
            threshold_value=Decimal("82.000000"),
            impact_amount=Decimal("93000.000000"),
            impact_unit="INR",
            evidence_payload={"unusedSlotMinutes": 93},
        )
        situation_def = SituationDefinition.objects.get(code="CARDIO_CAPACITY_MISMATCH")
        situation = SituationOccurrence.objects.create(
            situation_definition=situation_def,
            calculation_run=run,
            scope_type="specialty",
            scope_key=specialty.code,
            scope_label=specialty.name,
            title="Cardiology afternoon capacity is under-used",
            severity="high",
            confidence_score=Decimal("0.88"),
            impact_amount=Decimal("93000.000000"),
            impact_unit="INR",
            summary="Afternoon sessions run well below target while evening demand remains constrained.",
            evidence_payload={"driver": "ROSTER_DEMAND_MISMATCH"},
        )
        SituationEvidence.objects.create(
            situation=situation,
            signal=signal,
            evidence_type="signal",
            payload={"signalCode": low_util_signal.code},
        )

        model = ForecastModelDefinition.objects.get(code="UTIL_FORECAST_V1")
        forecast_run = ForecastRun.objects.create(
            calculation_run=run,
            model_definition=model,
            status=ForecastRun.Status.COMPLETED,
            started_at=timezone.now() - timedelta(seconds=2),
            completed_at=timezone.now(),
            metrics_payload={"method": "time-series-placeholder", "mape": 0.08},
        )
        ForecastResult.objects.create(
            forecast_run=forecast_run,
            kpi_result=util_result,
            scope_type="doctor",
            scope_key=doctor.code,
            horizon_label="next_month",
            forecast_period=date(2026, 7, 1),
            predicted_value=Decimal("58.700000"),
            ci_low=Decimal("55.000000"),
            ci_high=Decimal("62.500000"),
            supporting_features={"lag1": 61.25, "lag2": 67.5},
        )

        recommendation_def = RecommendationDefinition.objects.get(code="SHIFT_SESSION_TO_EVENING")
        recommendation = RecommendationInstance.objects.create(
            recommendation_definition=recommendation_def,
            calculation_run=run,
            situation=situation,
            title="Move one low-fill afternoon cardiology session to evening",
            priority=RecommendationInstance.Priority.HIGH,
            confidence_score=Decimal("0.87"),
            expected_recovery_amount=Decimal("93000.000000"),
            expected_recovery_unit="INR",
            payload={"ownerRole": "Operations head", "slaHours": 48},
        )
        action = ActionTask.objects.create(
            recommendation=recommendation,
            owner_role="Operations head",
            owner_name="Schedule Owner",
            approver_name="COO",
            title="Rebaseline cardiology session template for evening demand",
            due_at=timezone.now() + timedelta(days=2),
            status=ActionTask.Status.OPEN,
            expected_recovery_amount=Decimal("93000.000000"),
        )
        ActionStatusHistory.objects.create(action_task=action, to_status=ActionTask.Status.OPEN, notes="Created by self-loop test")

        agent = AgentDefinition.objects.get(code="ASK_EDNS_NARRATIVE")
        agent_run = AgentRun.objects.create(
            agent=agent,
            calculation_run=run,
            situation=situation,
            recommendation=recommendation,
            action_task=action,
            status=AgentRun.Status.COMPLETED,
            input_payload={"kpiCode": util_kpi.code, "scope": doctor.code},
            output_payload={"observe": "Utilisation is low", "recommend": "Shift session to evening"},
            started_at=timezone.now() - timedelta(seconds=1),
            completed_at=timezone.now(),
        )
        AgentArtifact.objects.create(
            agent_run=agent_run,
            artifact_type="answer",
            title="Ask EDNS summary",
            payload={"kind": "doctor", "name": doctor.name},
        )

        # Keep one credit-side RCA linkage through the same run for breadth.
        RcaFinding.objects.create(
            calculation_run=run,
            kpi_result=realisation_result,
            driver_code="SLOW_PAYER_SETTLEMENT",
            title="Claims approved but receipts lag collection target",
            confidence_score=Decimal("0.83"),
            impact_amount=Decimal("1200.000000"),
            impact_unit="INR",
            evidence_payload={"approvedAmount": 2600, "paidAmount": 1800},
            recommendation_payload={"candidateRecommendation": "ESCALATE_COLLECTION_OWNER"},
        )

    def _refresh_run_counters(self, run):
        run.measures_computed = run.measure_results.count()
        run.kpis_computed = run.kpi_results.count()
        run.signals_detected = run.signals.count()
        run.situations_formed = run.situations.count()
        run.forecasts_generated = ForecastResult.objects.filter(forecast_run__calculation_run=run).count()
        run.recommendations_generated = run.recommendations.count()
        run.agent_runs_triggered = run.agent_runs.count()
        run.rca_hypotheses_evaluated = run.rca_findings.count()
        run.records_processed = 11
        run.duration_ms = 2840
        run.status = CalculationRun.Status.COMPLETED
        run.started_at = timezone.now() - timedelta(seconds=3)
        run.completed_at = timezone.now()
        run.save()

    def _collect_counts(self):
        return {
            "sourceSystems": SourceSystem.objects.count(),
            "canonicalEntities": CanonicalEntityDefinition.objects.count(),
            "canonicalFields": CanonicalFieldDefinition.objects.count(),
            "measures": MeasureDefinition.objects.count(),
            "kpis": KpiDefinition.objects.count(),
            "uploads": UploadBatch.objects.count(),
            "runs": CalculationRun.objects.count(),
            "signals": SignalOccurrence.objects.count(),
            "situations": SituationOccurrence.objects.count(),
            "forecasts": ForecastResult.objects.count(),
            "recommendations": RecommendationInstance.objects.count(),
            "actions": ActionTask.objects.count(),
            "agentRuns": AgentRun.objects.count(),
        }

    def _render_report(self, report):
        return (
            "EDNS SELF-LOOP ENGINEERING REPORT\n"
            "================================\n\n"
            f"Generated At: {report['generatedAt']}\n"
            f"Upload ID: {report['uploadId']}\n"
            f"Run ID: {report['runId']}\n\n"
            "Implemented Flow\n"
            "----------------\n"
            + "\n".join(f"- {item}" for item in report["selfLoopSummary"]["implementedFlow"])
            + "\n\nRecord Counts\n-------------\n"
            + "\n".join(f"- {k}: {v}" for k, v in report["recordCounts"].items())
            + "\n\nPending Implementation\n----------------------\n"
            + "\n".join(f"- {item}" for item in report["pendingImplementation"])
            + "\n\nAPI Checks (JSON)\n-----------------\n"
            + json.dumps(report["apiChecks"], indent=2, default=str)
            + "\n"
        )
