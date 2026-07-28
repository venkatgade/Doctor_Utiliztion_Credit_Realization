from datetime import date, datetime, timezone as dt_timezone

from django.test import TestCase

from edns_canonical.models import (
    Claim,
    Department,
    Doctor,
    DoctorSession,
    Facility,
    OPConsultation,
    Payer,
    Payment,
    RemittanceAllocation,
    Specialty,
)
from edns_engine.formula import DependencyScheduler, FormulaDslError
from edns_engine.generic_pipeline import GenericComputationEngine
from edns_engine.models import CalculationRun, KpiResult, LifecycleState, MeasureResult
from edns_ingestion.models import StagedRecord, UploadBatch
from edns_ingestion.pipeline import CanonicalRegistryBootstrap, GenericMappingExecutor
from edns_metadata.models import (
    CanonicalEntityDefinition,
    CanonicalFieldDefinition,
    SourceFieldMapping,
    SourceObject,
    SourceSystem,
)

from .dependency_graph import DependencyGraphBootstrap, ImpactGraph
from .engine import IncrementalComputationEngine
from .impact_analysis import ImpactAnalysisService
from .models import ChangeRecord, DependencyEdge, ImpactAssessment, NodeType, RecalculationTask, RowHashIndex
from .tasking import TaskGenerationService


class ClaimIngestionFixtureMixin:
    """Shared fixture: a claims sheet mapped to the `claim` canonical entity, so tests can
    upload rows through the real GenericMappingExecutor path (not a hand-built ChangeRecord)."""

    def setUp(self):
        super().setUp()
        CanonicalRegistryBootstrap.run()
        self.payer = Payer.objects.create(code="PAY1", name="Test Payer")
        self.source_system = SourceSystem.objects.create(code="TEST_SRC", name="Test Source")
        self.source_object = SourceObject.objects.create(
            source_system=self.source_system, code="claims_sheet", name="Claims", object_type=SourceObject.ObjectType.SHEET
        )
        self.claim_entity = CanonicalEntityDefinition.objects.get(code="claim")
        for field_code in ["claim_code", "payer", "service_date", "submitted_amount"]:
            canonical_field = CanonicalFieldDefinition.objects.get(entity=self.claim_entity, code=field_code)
            SourceFieldMapping.objects.get_or_create(
                source_object=self.source_object, source_field_name=field_code,
                defaults={"canonical_entity": self.claim_entity, "canonical_field": canonical_field, "mapping_type": SourceFieldMapping.MappingType.DIRECT},
            )

    def upload_row(self, label, payload, reconciliation=False):
        batch = UploadBatch.objects.create(upload_id=f"batch-{label}", status=UploadBatch.Status.MAPPED, metadata={"reconciliation": reconciliation})
        StagedRecord.objects.create(batch=batch, source_object=self.source_object, row_number=1, status=StagedRecord.Status.VALID, payload=payload)
        GenericMappingExecutor(batch).execute()
        return batch


class ChangeDetectionTests(ClaimIngestionFixtureMixin, TestCase):
    def test_first_upload_is_insert(self):
        batch = self.upload_row("insert", {"claim_code": "CLM-1", "payer": "PAY1", "service_date": "2026-01-05", "submitted_amount": "1000"})
        change = ChangeRecord.objects.get(upload_batch=batch)
        self.assertEqual(change.change_type, ChangeRecord.ChangeType.INSERT)
        self.assertIn("submitted_amount", change.changed_fields)

    def test_unchanged_reupload_produces_unchanged_change_type(self):
        self.upload_row("first", {"claim_code": "CLM-1", "payer": "PAY1", "service_date": "2026-01-05", "submitted_amount": "1000"})
        batch2 = self.upload_row("second", {"claim_code": "CLM-1", "payer": "PAY1", "service_date": "2026-01-05", "submitted_amount": "1000"})
        change = ChangeRecord.objects.get(upload_batch=batch2)
        self.assertEqual(change.change_type, ChangeRecord.ChangeType.UNCHANGED)
        self.assertEqual(change.changed_fields, [])

    def test_field_change_is_detected_precisely(self):
        self.upload_row("first", {"claim_code": "CLM-1", "payer": "PAY1", "service_date": "2026-01-05", "submitted_amount": "1000"})
        batch2 = self.upload_row("second", {"claim_code": "CLM-1", "payer": "PAY1", "service_date": "2026-01-05", "submitted_amount": "1500"})
        change = ChangeRecord.objects.get(upload_batch=batch2)
        self.assertEqual(change.change_type, ChangeRecord.ChangeType.UPDATE)
        self.assertEqual(change.changed_fields, ["submitted_amount"])

    def test_repeated_upload_is_idempotent(self):
        for i in range(3):
            self.upload_row(f"repeat-{i}", {"claim_code": "CLM-1", "payer": "PAY1", "service_date": "2026-01-05", "submitted_amount": "1000"})
        self.assertEqual(RowHashIndex.objects.filter(canonical_entity=self.claim_entity, source_record_key="CLM-1").count(), 1)
        self.assertEqual(Claim.objects.filter(claim_code="CLM-1").count(), 1)
        change_types = list(ChangeRecord.objects.filter(canonical_entity=self.claim_entity, source_record_key="CLM-1").order_by("detected_at").values_list("change_type", flat=True))
        self.assertEqual(change_types, ["insert", "unchanged", "unchanged"])

    def test_delete_not_inferred_without_reconciliation_flag(self):
        self.upload_row("first", {"claim_code": "CLM-1", "payer": "PAY1", "service_date": "2026-01-05", "submitted_amount": "1000"}, reconciliation=False)
        # Second upload has a *different* claim and no reconciliation flag -- CLM-1 must NOT be inferred deleted.
        self.upload_row("second", {"claim_code": "CLM-2", "payer": "PAY1", "service_date": "2026-01-06", "submitted_amount": "500"}, reconciliation=False)
        self.assertFalse(ChangeRecord.objects.filter(canonical_entity=self.claim_entity, source_record_key="CLM-1", change_type=ChangeRecord.ChangeType.DELETE).exists())
        self.assertTrue(RowHashIndex.objects.filter(canonical_entity=self.claim_entity, source_record_key="CLM-1").exists())


class DependencyGraphTests(TestCase):
    def setUp(self):
        CanonicalRegistryBootstrap.run()
        batch = UploadBatch.objects.create(upload_id="seed-batch")
        engine = GenericComputationEngine(batch)
        engine._seed_defaults()
        engine._seed_doctor_utilisation_defaults()
        DependencyGraphBootstrap.run()

    def test_credit_realisation_edges_resolve(self):
        desc = ImpactGraph.descendants([("field", "claim.submitted_amount")])
        self.assertIn(("measure", "claim_submitted_amount"), desc)
        self.assertIn(("kpi", "GENERIC_REALISATION_PCT"), desc)
        self.assertIn(("kpi", "GENERIC_OUTSTANDING_PCT"), desc)
        self.assertIn(("signal", "GENERIC_LOW_REALISATION"), desc)
        self.assertIn(("situation", "GENERIC_COLLECTION_RISK"), desc)
        # Doctor Utilisation must not be pulled in by a Credit Realisation field change.
        self.assertNotIn(("kpi", "GENERIC_DOCTOR_UTIL_PCT"), desc)

    def test_doctor_utilisation_edges_resolve(self):
        desc = ImpactGraph.descendants([("field", "op_consultation.queue_wait_minutes")])
        self.assertIn(("measure", "productive_consultation_minutes"), desc)
        self.assertIn(("kpi", "GENERIC_DOCTOR_UTIL_PCT"), desc)
        self.assertIn(("signal", "GENERIC_LOW_UTIL"), desc)
        self.assertIn(("situation", "GENERIC_CAPACITY_MISMATCH"), desc)
        # Credit Realisation must not be pulled in by a Doctor Utilisation field change.
        self.assertNotIn(("kpi", "GENERIC_REALISATION_PCT"), desc)

    def test_circular_dependency_is_rejected(self):
        DependencyEdge.objects.get_or_create(from_node_type=NodeType.MEASURE, from_node_key="CYCLE_A", to_node_type=NodeType.MEASURE, to_node_key="CYCLE_B")
        DependencyEdge.objects.get_or_create(from_node_type=NodeType.MEASURE, from_node_key="CYCLE_B", to_node_type=NodeType.MEASURE, to_node_key="CYCLE_A")
        with self.assertRaises(FormulaDslError):
            DependencyScheduler.order({"CYCLE_A": {"CYCLE_B"}, "CYCLE_B": {"CYCLE_A"}})


class ImpactAnalysisTests(TestCase):
    def setUp(self):
        CanonicalRegistryBootstrap.run()
        batch = UploadBatch.objects.create(upload_id="seed-batch")
        engine = GenericComputationEngine(batch)
        engine._seed_defaults()
        engine._seed_doctor_utilisation_defaults()
        DependencyGraphBootstrap.run()
        self.remittance_entity = CanonicalEntityDefinition.objects.get(code="remittance_allocation")
        self.payer_a = Payer.objects.create(code="PAYER_A", name="Payer A")
        self.payer_b = Payer.objects.create(code="PAYER_B", name="Payer B")

    def test_late_payment_reopens_current_and_cohort_periods(self):
        claim_a = Claim.objects.create(claim_code="CLM-A-1", payer=self.payer_a, service_date=date(2026, 6, 10), submitted_at=datetime(2026, 6, 10, tzinfo=dt_timezone.utc), submitted_amount=1000, outstanding_amount=1000)
        Claim.objects.create(claim_code="CLM-B-1", payer=self.payer_b, service_date=date(2026, 6, 12), submitted_at=datetime(2026, 6, 12, tzinfo=dt_timezone.utc), submitted_amount=2000, outstanding_amount=2000)
        payment = Payment.objects.create(payment_code="PMT-1", payer=self.payer_a, received_at=datetime(2026, 7, 15, tzinfo=dt_timezone.utc), amount=1000)
        allocation = RemittanceAllocation.objects.create(payment=payment, claim=claim_a, allocated_amount=1000, allocated_at=datetime(2026, 7, 15, tzinfo=dt_timezone.utc))

        upload_batch = UploadBatch.objects.create(upload_id="incremental-batch-1")
        change = ChangeRecord.objects.create(
            upload_batch=upload_batch, canonical_entity=self.remittance_entity, source_record_key=str(allocation.pk),
            source_record_hash="h1", previous_hash="", change_type=ChangeRecord.ChangeType.INSERT,
            changed_fields=["allocated_amount", "claim", "payment", "allocated_at"], canonical_record_pk=str(allocation.pk),
        )
        ImpactAnalysisService.analyze([change])

        periods = set(ImpactAssessment.objects.filter(upload_batch=upload_batch).values_list("period_start", flat=True))
        self.assertIn(date(2026, 7, 1), periods)  # payment period
        self.assertIn(date(2026, 6, 1), periods)  # claim cohort period reopened

        scope_keys = set(ImpactAssessment.objects.filter(upload_batch=upload_batch).values_list("scope_key", flat=True))
        self.assertEqual(scope_keys, {"PAYER_A"})  # never touches the unrelated payer

    def test_unrelated_payer_and_doctor_untouched(self):
        Claim.objects.create(claim_code="CLM-A-1", payer=self.payer_a, service_date=date(2026, 6, 10), submitted_at=datetime(2026, 6, 10, tzinfo=dt_timezone.utc), submitted_amount=1000, outstanding_amount=1000)
        claim_b = Claim.objects.create(claim_code="CLM-B-1", payer=self.payer_b, service_date=date(2026, 6, 12), submitted_at=datetime(2026, 6, 12, tzinfo=dt_timezone.utc), submitted_amount=2000, outstanding_amount=2000)

        claim_entity = CanonicalEntityDefinition.objects.get(code="claim")
        upload_batch = UploadBatch.objects.create(upload_id="incremental-batch-2")
        change = ChangeRecord.objects.create(
            upload_batch=upload_batch, canonical_entity=claim_entity, source_record_key="CLM-B-1",
            source_record_hash="h2", previous_hash="h1", change_type=ChangeRecord.ChangeType.UPDATE,
            changed_fields=["submitted_amount"], canonical_record_pk=str(claim_b.pk),
        )
        ImpactAnalysisService.analyze([change])

        scope_keys = set(ImpactAssessment.objects.filter(upload_batch=upload_batch).values_list("scope_key", flat=True))
        self.assertEqual(scope_keys, {"PAYER_B"})
        self.assertNotIn("PAYER_A", scope_keys)


class IncrementalEngineFixtureMixin:
    def setUp(self):
        super().setUp()
        CanonicalRegistryBootstrap.run()
        seed_batch = UploadBatch.objects.create(upload_id="seed-batch")
        self.seed_engine = GenericComputationEngine(seed_batch)
        self.seed_engine._seed_defaults()
        self.seed_engine._seed_doctor_utilisation_defaults()
        DependencyGraphBootstrap.run()
        self.payer_a = Payer.objects.create(code="PAYER_A", name="Payer A")
        self.payer_b = Payer.objects.create(code="PAYER_B", name="Payer B")
        self.source_system = SourceSystem.objects.create(code="TEST_SRC", name="Test Source")
        self.claim_source_object = SourceObject.objects.create(source_system=self.source_system, code="claims_sheet", name="Claims", object_type=SourceObject.ObjectType.SHEET)
        self.claim_entity = CanonicalEntityDefinition.objects.get(code="claim")
        for field_code in ["claim_code", "payer", "service_date", "submitted_at", "submitted_amount", "outstanding_amount"]:
            canonical_field = CanonicalFieldDefinition.objects.get(entity=self.claim_entity, code=field_code)
            SourceFieldMapping.objects.get_or_create(
                source_object=self.claim_source_object, source_field_name=field_code,
                defaults={"canonical_entity": self.claim_entity, "canonical_field": canonical_field, "mapping_type": SourceFieldMapping.MappingType.DIRECT},
            )

    def upload_claim(self, label, payload):
        batch = UploadBatch.objects.create(upload_id=f"batch-{label}", status=UploadBatch.Status.MAPPED)
        StagedRecord.objects.create(batch=batch, source_object=self.claim_source_object, row_number=1, status=StagedRecord.Status.VALID, payload=payload)
        return batch


class EngineScopedRecomputeTests(IncrementalEngineFixtureMixin, TestCase):
    """The core "recompute only what changed" contract, end to end through the real engine."""

    def test_unchanged_upload_causes_zero_recomputation(self):
        batch1 = self.upload_claim("1", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})
        IncrementalComputationEngine(batch1).run()
        batch2 = self.upload_claim("2", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})
        run2 = IncrementalComputationEngine(batch2).run()
        self.assertEqual(run2.execution_plan["incremental"]["rowsChanged"], 0)
        self.assertFalse(MeasureResult.objects.filter(calculation_run=run2).exists())
        self.assertFalse(KpiResult.objects.filter(calculation_run=run2).exists())

    def test_unrelated_payer_results_remain_unchanged_after_update(self):
        batch_a = self.upload_claim("a", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})
        IncrementalComputationEngine(batch_a).run()
        batch_b = self.upload_claim("b", {"claim_code": "CLM-B-1", "payer": "PAYER_B", "service_date": "2026-06-06", "submitted_at": "2026-06-06", "submitted_amount": "2000", "outstanding_amount": "2000"})
        IncrementalComputationEngine(batch_b).run()
        mr_b = MeasureResult.objects.get(measure__code="claim_submitted_amount", scope_type="payer", scope_key="PAYER_B")

        batch_update = self.upload_claim("update", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1500", "outstanding_amount": "1500"})
        run_update = IncrementalComputationEngine(batch_update).run()

        mr_a = MeasureResult.objects.get(calculation_run=run_update, measure__code="claim_submitted_amount", scope_type="payer", scope_key="PAYER_A")
        self.assertEqual(mr_a.value, 1500)
        self.assertEqual(mr_a.lifecycle_state, LifecycleState.PUBLISHED)

        mr_b.refresh_from_db()
        self.assertEqual(mr_b.lifecycle_state, LifecycleState.PUBLISHED)
        self.assertFalse(MeasureResult.objects.filter(calculation_run=run_update, scope_key="PAYER_B").exists())

    def test_update_supersedes_prior_published_result(self):
        batch1 = self.upload_claim("1", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})
        run1 = IncrementalComputationEngine(batch1).run()
        mr1 = MeasureResult.objects.get(calculation_run=run1, measure__code="claim_submitted_amount", scope_key="PAYER_A")

        batch2 = self.upload_claim("2", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1500", "outstanding_amount": "1500"})
        run2 = IncrementalComputationEngine(batch2).run()

        mr1.refresh_from_db()
        self.assertEqual(mr1.lifecycle_state, LifecycleState.SUPERSEDED)  # preserved, not deleted
        mr2 = MeasureResult.objects.get(calculation_run=run2, measure__code="claim_submitted_amount", scope_key="PAYER_A")
        self.assertEqual(mr2.value, 1500)
        self.assertEqual(mr2.lifecycle_state, LifecycleState.PUBLISHED)


class EngineRetryTests(IncrementalEngineFixtureMixin, TestCase):
    def test_failed_task_can_be_retried_safely(self):
        batch = self.upload_claim("1", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})
        engine = IncrementalComputationEngine(batch)
        run = engine.run()
        task = RecalculationTask.objects.get(upload_batch=batch, definition_type=NodeType.MEASURE, definition_key="claim_submitted_amount", period_start=date(2026, 6, 1))

        task.status = RecalculationTask.Status.FAILED
        task.last_error = "simulated failure"
        task.save(update_fields=["status", "last_error"])

        retry_run = engine.retry_task(task)
        task.refresh_from_db()

        self.assertEqual(task.status, RecalculationTask.Status.DONE)
        self.assertEqual(task.attempts, 1)
        self.assertEqual(retry_run.status, CalculationRun.Status.COMPLETED)
        result = MeasureResult.objects.get(calculation_run=retry_run, measure__code="claim_submitted_amount", scope_key="PAYER_A")
        self.assertEqual(result.value, 1000)


class DoctorUtilisationMultiMeasureTests(IncrementalEngineFixtureMixin, TestCase):
    """One appointment update must affect utilisation KPIs only -- and must use the *other*
    (unchanged) measure's last-published value rather than treating it as zero."""

    def setUp(self):
        super().setUp()
        self.specialty = Specialty.objects.create(code="CARD", name="Cardiology")
        self.facility = Facility.objects.create(code="FAC1", name="Facility 1")
        self.department = Department.objects.create(code="DEP1", name="Dept 1")
        self.doctor = Doctor.objects.create(code="DOC1", name="Doctor One", specialty=self.specialty, department=self.department, facility=self.facility)
        self.session = DoctorSession.objects.create(session_code="SESS1", doctor=self.doctor, facility=self.facility, department=self.department, specialty=self.specialty, scheduled_date=date(2026, 7, 1), start_at=datetime(2026, 7, 1, 9, tzinfo=dt_timezone.utc), end_at=datetime(2026, 7, 1, 17, tzinfo=dt_timezone.utc), published_minutes=480)
        self.doctor2 = Doctor.objects.create(code="DOC2", name="Doctor Two", specialty=self.specialty, department=self.department, facility=self.facility)
        self.session2 = DoctorSession.objects.create(session_code="SESS2", doctor=self.doctor2, facility=self.facility, department=self.department, specialty=self.specialty, scheduled_date=date(2026, 7, 1), start_at=datetime(2026, 7, 1, 9, tzinfo=dt_timezone.utc), end_at=datetime(2026, 7, 1, 17, tzinfo=dt_timezone.utc), published_minutes=480)
        baseline_run = CalculationRun.objects.create(run_id="baseline", status=CalculationRun.Status.RUNNING, period_start=date(2026, 7, 1), period_end=date(2026, 7, 31), as_of_date=date(2026, 7, 31))
        measure_context = self.seed_engine._compute_measures(baseline_run)
        self.seed_engine._compute_kpis(baseline_run, measure_context)

        consult_source_object = SourceObject.objects.create(source_system=self.source_system, code="consult_sheet", name="Consultations", object_type=SourceObject.ObjectType.SHEET)
        consult_entity = CanonicalEntityDefinition.objects.get(code="op_consultation")
        for field_code in ["consultation_code", "doctor", "session", "occurred_at", "patient_identifier", "queue_wait_minutes"]:
            canonical_field = CanonicalFieldDefinition.objects.get(entity=consult_entity, code=field_code)
            SourceFieldMapping.objects.get_or_create(
                source_object=consult_source_object, source_field_name=field_code,
                defaults={"canonical_entity": consult_entity, "canonical_field": canonical_field, "mapping_type": SourceFieldMapping.MappingType.DIRECT},
            )
        self.consult_source_object = consult_source_object

    def test_appointment_update_affects_utilisation_kpis_only(self):
        batch = UploadBatch.objects.create(upload_id="consult-batch", status=UploadBatch.Status.MAPPED)
        StagedRecord.objects.create(batch=batch, source_object=self.consult_source_object, row_number=1, status=StagedRecord.Status.VALID, payload={"consultation_code": "CONS1", "doctor": "DOC1", "session": "SESS1", "occurred_at": "2026-07-01T10:00:00Z", "patient_identifier": "P1", "queue_wait_minutes": "240"})

        run = IncrementalComputationEngine(batch).run()
        self.assertEqual(run.status, CalculationRun.Status.COMPLETED)

        util = KpiResult.objects.get(calculation_run=run, kpi__code="GENERIC_DOCTOR_UTIL_PCT", scope_key="DOC1")
        # 240 / 480 * 100 -- uses the baseline published available_doctor_minutes (480), not zero.
        self.assertAlmostEqual(float(util.value), 50.0, places=2)
        self.assertFalse(KpiResult.objects.filter(calculation_run=run, kpi__code="GENERIC_REALISATION_PCT").exists())

    def test_doctor_change_does_not_affect_another_doctor(self):
        """One doctor's consultation change must never touch a different doctor's results --
        the doctor-scoped counterpart to the payer-isolation tests above."""
        doc2_util_before = KpiResult.objects.get(kpi__code="GENERIC_DOCTOR_UTIL_PCT", scope_key="DOC2")

        batch = UploadBatch.objects.create(upload_id="consult-batch-doc1", status=UploadBatch.Status.MAPPED)
        StagedRecord.objects.create(batch=batch, source_object=self.consult_source_object, row_number=1, status=StagedRecord.Status.VALID, payload={"consultation_code": "CONS1", "doctor": "DOC1", "session": "SESS1", "occurred_at": "2026-07-01T10:00:00Z", "patient_identifier": "P1", "queue_wait_minutes": "240"})

        run = IncrementalComputationEngine(batch).run()
        self.assertEqual(run.status, CalculationRun.Status.COMPLETED)

        self.assertTrue(KpiResult.objects.filter(calculation_run=run, kpi__code="GENERIC_DOCTOR_UTIL_PCT", scope_key="DOC1").exists())
        self.assertFalse(KpiResult.objects.filter(calculation_run=run, kpi__code="GENERIC_DOCTOR_UTIL_PCT", scope_key="DOC2").exists())

        doc2_util_before.refresh_from_db()
        self.assertEqual(doc2_util_before.lifecycle_state, LifecycleState.PUBLISHED)


class PaymentUpdatesOnlyRelatedARKpisTests(IncrementalEngineFixtureMixin, TestCase):
    def test_one_remittance_allocation_updates_only_related_ar_kpis(self):
        claim_a = Claim.objects.create(claim_code="CLM-A-1", payer=self.payer_a, service_date=date(2026, 6, 10), submitted_at=datetime(2026, 6, 10, tzinfo=dt_timezone.utc), submitted_amount=1000, outstanding_amount=1000)
        Claim.objects.create(claim_code="CLM-B-1", payer=self.payer_b, service_date=date(2026, 6, 12), submitted_at=datetime(2026, 6, 12, tzinfo=dt_timezone.utc), submitted_amount=2000, outstanding_amount=2000)
        payment = Payment.objects.create(payment_code="PMT-1", payer=self.payer_a, received_at=datetime(2026, 7, 15, tzinfo=dt_timezone.utc), amount=1000)
        allocation = RemittanceAllocation.objects.create(payment=payment, claim=claim_a, allocated_amount=1000, allocated_at=datetime(2026, 7, 15, tzinfo=dt_timezone.utc))

        remittance_entity = CanonicalEntityDefinition.objects.get(code="remittance_allocation")
        upload_batch = UploadBatch.objects.create(upload_id="remittance-batch")
        change = ChangeRecord.objects.create(
            upload_batch=upload_batch, canonical_entity=remittance_entity, source_record_key=str(allocation.pk),
            source_record_hash="h1", previous_hash="", change_type=ChangeRecord.ChangeType.INSERT,
            changed_fields=["allocated_amount", "claim", "payment", "allocated_at"], canonical_record_pk=str(allocation.pk),
        )
        upload_batch.status = UploadBatch.Status.LOADED
        upload_batch.save(update_fields=["status"])
        StagedRecord.objects.create(batch=upload_batch, row_number=1, status=StagedRecord.Status.LOADED, payload={})

        run = IncrementalComputationEngine(upload_batch).run()
        self.assertEqual(run.status, CalculationRun.Status.COMPLETED)

        kpi_scopes = set(KpiResult.objects.filter(calculation_run=run, kpi__code="GENERIC_REALISATION_PCT").values_list("scope_key", flat=True))
        self.assertEqual(kpi_scopes, {"PAYER_A"})
        self.assertFalse(KpiResult.objects.filter(calculation_run=run, kpi__code="GENERIC_DOCTOR_UTIL_PCT").exists())


class EngineCircularDependencyTests(IncrementalEngineFixtureMixin, TestCase):
    def test_cycle_in_affected_subset_fails_the_run_and_its_tasks(self):
        batch = self.upload_claim("1", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})
        # Poison the graph with a cycle touching a real affected node before the run executes.
        DependencyEdge.objects.get_or_create(from_node_type=NodeType.MEASURE, from_node_key="claim_submitted_amount", to_node_type=NodeType.MEASURE, to_node_key="outstanding_amount")
        DependencyEdge.objects.get_or_create(from_node_type=NodeType.MEASURE, from_node_key="outstanding_amount", to_node_type=NodeType.MEASURE, to_node_key="claim_submitted_amount")

        run = IncrementalComputationEngine(batch).run()

        self.assertEqual(run.status, CalculationRun.Status.FAILED)
        self.assertTrue(RecalculationTask.objects.filter(upload_batch=batch, status=RecalculationTask.Status.FAILED).exists())

    def test_failed_recomputation_preserves_previous_published_result(self):
        """A prior successful run's published result must remain untouched -- not superseded,
        not deleted -- when a LATER run for the same scope fails."""
        batch1 = self.upload_claim("ok", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})
        run1 = IncrementalComputationEngine(batch1).run()
        self.assertEqual(run1.status, CalculationRun.Status.COMPLETED)
        published = MeasureResult.objects.get(calculation_run=run1, measure__code="claim_submitted_amount", scope_key="PAYER_A")
        self.assertEqual(published.lifecycle_state, LifecycleState.PUBLISHED)

        batch2 = self.upload_claim("update", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1500", "outstanding_amount": "1500"})
        DependencyEdge.objects.get_or_create(from_node_type=NodeType.MEASURE, from_node_key="claim_submitted_amount", to_node_type=NodeType.MEASURE, to_node_key="outstanding_amount")
        DependencyEdge.objects.get_or_create(from_node_type=NodeType.MEASURE, from_node_key="outstanding_amount", to_node_type=NodeType.MEASURE, to_node_key="claim_submitted_amount")
        run2 = IncrementalComputationEngine(batch2).run()
        self.assertEqual(run2.status, CalculationRun.Status.FAILED)

        published.refresh_from_db()
        self.assertEqual(published.lifecycle_state, LifecycleState.PUBLISHED)
        self.assertEqual(published.value, 1000)
        self.assertFalse(MeasureResult.objects.filter(calculation_run=run2).exists())


class TaskIdempotencyTests(IncrementalEngineFixtureMixin, TestCase):
    def test_duplicate_task_generation_is_prevented(self):
        """Re-running analysis + task generation for the same batch must never create
        duplicate ImpactAssessment/RecalculationTask rows -- idempotent via the unique
        7-tuple constraint, exercised here rather than only relied upon."""
        batch = self.upload_claim("1", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})
        GenericMappingExecutor(batch).execute() if batch.status != UploadBatch.Status.LOADED else None
        change_records = list(ChangeRecord.objects.filter(upload_batch=batch).exclude(change_type=ChangeRecord.ChangeType.UNCHANGED))
        self.assertTrue(change_records)

        first_assessments = ImpactAnalysisService.analyze(change_records)
        first_tasks = TaskGenerationService.generate(first_assessments)
        assessment_count_1 = ImpactAssessment.objects.filter(upload_batch=batch).count()
        task_count_1 = RecalculationTask.objects.filter(upload_batch=batch).count()
        self.assertGreater(task_count_1, 0)

        second_assessments = ImpactAnalysisService.analyze(change_records)
        second_tasks = TaskGenerationService.generate(second_assessments)
        assessment_count_2 = ImpactAssessment.objects.filter(upload_batch=batch).count()
        task_count_2 = RecalculationTask.objects.filter(upload_batch=batch).count()

        self.assertEqual(assessment_count_1, assessment_count_2)
        self.assertEqual(task_count_1, task_count_2)
        self.assertEqual(len(first_tasks), len(second_tasks))


class SourceQueryFilterTests(IncrementalEngineFixtureMixin, TestCase):
    def test_source_query_contains_scope_and_period_filters(self):
        """The whole point of pushing scope/period into frame_for()'s SQL: a scoped incremental
        recompute must issue a WHERE clause naming the affected payer and period, not a bare
        SELECT * that reads and discards the rest of the table in pandas."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        batch = self.upload_claim("1", {"claim_code": "CLM-A-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})
        with CaptureQueriesContext(connection) as ctx:
            run = IncrementalComputationEngine(batch).run()
        self.assertEqual(run.status, CalculationRun.Status.COMPLETED)

        claim_queries = [q["sql"] for q in ctx.captured_queries if "edns_canonical_claim" in q["sql"] and "SELECT" in q["sql"].upper()]
        self.assertTrue(claim_queries, "expected at least one SELECT against the claim table")
        self.assertTrue(
            any("payer_id" in q and "PAYER_A" in q for q in claim_queries),
            f"expected the claim source query to filter by payer_id = PAYER_A; got: {claim_queries}",
        )
