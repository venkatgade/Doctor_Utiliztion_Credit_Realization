from datetime import date, datetime, timezone as dt_timezone

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from edns_canonical.models import (
    AppointmentSlot,
    BillingCharge,
    Claim,
    ClaimStatusEvent,
    Department,
    Doctor,
    DoctorSession,
    DoctorContract,
    Facility,
    OPConsultation,
    Payer,
    Payment,
    RemittanceAllocation,
    Specialty,
)
from edns_engine.generic_pipeline import GenericComputationEngine
from edns_engine.generic_projection import GenericProjectionService
from edns_engine.models import CalculationRun, MeasureResult
from edns_engine.payouts import sync_doctor_payouts_for_as_of
from edns_ingestion.models import UploadBatch
from edns_metadata.models import MeasureDefinition


class GenericProjectionAggregationTests(TestCase):
    """Regression test: doctor/payer projections must aggregate correctly from the
    current published measure/KPI pipeline, without regressing into obvious N+1 behavior.
    """

    def setUp(self):
        specialty = Specialty.objects.create(code="CARD", name="Cardiology")
        facility = Facility.objects.create(code="FAC1", name="Facility 1")
        department = Department.objects.create(code="DEP1", name="Dept 1", facility=facility)
        self.payer = Payer.objects.create(code="PAY1", name="Test Payer")
        for i in range(1, 4):
            doctor = Doctor.objects.create(code=f"DOC{i}", name=f"Doctor {i}", specialty=specialty, facility=facility, department=department)
            session = DoctorSession.objects.create(
                session_code=f"SESS{i}",
                doctor=doctor,
                facility=facility,
                department=department,
                specialty=specialty,
                scheduled_date=date(2026, 1, i),
                start_at=datetime(2026, 1, i, 9, tzinfo=dt_timezone.utc),
                end_at=datetime(2026, 1, i, 17, tzinfo=dt_timezone.utc),
                published_minutes=480,
            )
            slot = AppointmentSlot.objects.create(
                slot_code=f"SLOT{i}",
                session=session,
                starts_at=datetime(2026, 1, i, 10, tzinfo=dt_timezone.utc),
                ends_at=datetime(2026, 1, i, 10, 30, tzinfo=dt_timezone.utc),
                duration_minutes=30,
                is_bookable=True,
                booking_status=AppointmentSlot.BookingStatus.COMPLETED,
                patient_identifier=f"P{i}",
            )
            OPConsultation.objects.create(
                consultation_code=f"CONS{i}",
                doctor=doctor,
                session=session,
                slot=slot,
                occurred_at=datetime(2026, 1, i, 10, tzinfo=dt_timezone.utc),
                patient_identifier=f"P{i}",
            )
            BillingCharge.objects.create(
                charge_code=f"CHG{i}",
                doctor=doctor,
                department=department,
                service_code="SVC",
                net_billable_amount=1000 * i,
                charge_captured_at=datetime(2026, 1, i, 11, tzinfo=dt_timezone.utc),
            )
            Claim.objects.create(
                claim_code=f"CLM{i}",
                payer=self.payer,
                doctor=doctor,
                department=department,
                service_date=date(2026, 1, i),
                submitted_at=datetime(2026, 1, i, 12, tzinfo=dt_timezone.utc),
                submitted_amount=1000 * i,
                outstanding_amount=100 * i,
                paid_amount=800 * i,
                approved_amount=900 * i,
                denied_amount=50 * i,
            )

        upload = UploadBatch.objects.create(upload_id="projection-test-batch")
        self.run = CalculationRun.objects.create(
            run_id="run-test",
            status=CalculationRun.Status.COMPLETED,
            upload_batch=upload,
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 31),
            as_of_date=date(2026, 1, 31),
        )
        engine = GenericComputationEngine(upload)
        engine._seed_defaults()
        engine._seed_doctor_utilisation_defaults()
        measure_context = engine._compute_measures(self.run)
        engine._compute_kpis(self.run, measure_context)
        self.service = GenericProjectionService(self.run)

    def test_module1_doctors_query_count_independent_of_doctor_count(self):
        with CaptureQueriesContext(connection) as ctx:
            result = self.service.module1_doctors(page=1, page_size=10)
        self.assertEqual(len(result["items"]), 3)
        self.assertLessEqual(len(ctx.captured_queries), 10)

    def test_module1_doctors_aggregation_matches_published_totals(self):
        result = self.service.module1_doctors(page=1, page_size=10)
        by_id = {item["id"]: item for item in result["items"]}
        self.assertEqual(by_id["DOC1"]["sess"], 1)
        self.assertEqual(by_id["DOC2"]["sess"], 1)
        self.assertEqual(by_id["DOC3"]["sess"], 1)
        self.assertAlmostEqual(by_id["DOC3"]["revCr"], round(3000 / 10000000, 2))
        self.assertAlmostEqual(by_id["DOC3"]["outCr"], round(300 / 10000000, 2))

    def test_module2_payers_query_count_independent_of_payer_count(self):
        with CaptureQueriesContext(connection) as ctx:
            result = self.service.module2_payers()
        self.assertTrue(any(item["id"] == "PAY1" for item in result["items"]))
        self.assertLessEqual(len(ctx.captured_queries), 6)

    def test_module2_payers_aggregation_matches_published_totals(self):
        result = self.service.module2_payers()
        payer_item = next(item for item in result["items"] if item["id"] == "PAY1")
        self.assertAlmostEqual(payer_item["billed"], round(6000 / 10000000, 2))
        self.assertAlmostEqual(payer_item["approved"], round(5400 / 10000000, 2))
        self.assertAlmostEqual(payer_item["paid"], round(4800 / 10000000, 2))
        self.assertAlmostEqual(payer_item["outstanding"], round(600 / 10000000, 2))
        self.assertEqual(payer_item["denial"], 5.0)
        self.assertEqual(payer_item["realisedPct"], 80.0)
        self.assertEqual(payer_item["shortPay"], 0.0)


class ProcessGroupCountOverrideTests(TestCase):
    def test_process_group_cards_use_register_counts(self):
        run = CalculationRun.objects.create(
            run_id="process-group-run",
            status=CalculationRun.Status.COMPLETED,
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 31),
            as_of_date=date(2026, 1, 31),
        )
        service = GenericProjectionService(run)
        result = service.process_groups()
        by_id = {item["id"]: item for item in result["items"]}

        self.assertEqual(by_id[1]["nProc"], 15)
        self.assertEqual(by_id[2]["nProc"], 14)
        self.assertEqual(by_id[3]["nProc"], 15)
        self.assertEqual(by_id[4]["nProc"], 16)
        self.assertEqual(by_id[5]["nProc"], 18)
        self.assertEqual(by_id[6]["nProc"], 16)
        self.assertEqual(by_id[7]["nProc"], 15)
        self.assertEqual(by_id[8]["nProc"], 10)
        self.assertEqual(by_id[9]["nProc"], 7)
        self.assertEqual(result["summary"]["processCount"], 126)


class CommandBarStatsTests(TestCase):
    def test_command_bar_processes_use_register_counts_for_g1_and_g5(self):
        run = CalculationRun.objects.create(
            run_id="command-bar-run",
            status=CalculationRun.Status.COMPLETED,
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 31),
            as_of_date=date(2026, 1, 31),
        )
        stats = GenericProjectionService(run).command_bar_stats()["stats"]

        processes = next(item for item in stats if item["key"] == "processes")
        self.assertEqual(processes["value"], "33")
        self.assertEqual(processes["byGroup"], {"group_01": 15, "group_05": 18})



class DoctorPayoutSyncTests(TestCase):
    def setUp(self):
        self.specialty = Specialty.objects.create(code="CARD", name="Cardiology")
        self.facility = Facility.objects.create(code="FAC2", name="Facility 2")
        self.department = Department.objects.create(code="DEP2", name="Dept 2", facility=self.facility)
        self.doctor = Doctor.objects.create(code="DOC100", name="Doctor 100", specialty=self.specialty, facility=self.facility, department=self.department)
        self.payer = Payer.objects.create(code="PAY100", name="Payer 100")
        self.contract = DoctorContract.objects.create(
            doctor=self.doctor,
            contract_type="revenue_share",
            effective_from=date(2026, 7, 1),
            payout_basis="realised_revenue",
            revenue_share_pct=25,
        )
        self.claim = Claim.objects.create(
            claim_code="CLM100",
            payer=self.payer,
            doctor=self.doctor,
            department=self.department,
            service_date=date(2026, 7, 10),
            submitted_at=datetime(2026, 7, 10, 12, tzinfo=dt_timezone.utc),
            submitted_amount=100000,
            outstanding_amount=0,
            paid_amount=100000,
            approved_amount=100000,
            denied_amount=0,
        )
        charge = BillingCharge.objects.create(
            charge_code="CHG100",
            doctor=self.doctor,
            department=self.department,
            payer=self.payer,
            service_code="SVC",
            net_billable_amount=100000,
            charge_captured_at=datetime(2026, 7, 10, 11, tzinfo=dt_timezone.utc),
        )
        self.claim.charge = charge
        self.claim.save(update_fields=["charge"])
        payment = Payment.objects.create(
            payment_code="PAY100",
            payer=self.payer,
            received_at=datetime(2026, 7, 15, 11, tzinfo=dt_timezone.utc),
            amount=100000,
        )
        RemittanceAllocation.objects.create(
            payment=payment,
            claim=self.claim,
            allocated_amount=100000,
            allocated_at=datetime(2026, 7, 15, 11, tzinfo=dt_timezone.utc),
        )
        self.run = CalculationRun.objects.create(
            run_id="module1-payout-run",
            status=CalculationRun.Status.COMPLETED,
            period_start=date(2026, 7, 1),
            period_end=date(2026, 7, 31),
            as_of_date=date(2026, 7, 31),
        )
        self.service = GenericProjectionService(self.run)

    def test_sync_doctor_payouts_creates_real_current_period_rows(self):
        result = sync_doctor_payouts_for_as_of(date(2026, 7, 31))
        self.assertEqual(result["created"], 1)
        payload = self.service.module1_payout()
        self.assertEqual(payload["kpis"][0]["value"], "₹25.0K")
        self.assertEqual(payload["kpis"][0]["foot"], "1 payout statements this period")
        self.assertEqual(payload["exceptions"]["rows"][0]["doctor"], "Doctor 100")
        self.assertEqual(payload["exceptions"]["rows"][0]["exception"], "Validated")


class Module2FunnelAuditTests(TestCase):
    def setUp(self):
        specialty = Specialty.objects.create(code="CARD2", name="Cardiology")
        facility = Facility.objects.create(code="FAC3", name="Facility 3")
        department = Department.objects.create(code="DEP3", name="Dept 3", facility=facility)
        payer = Payer.objects.create(code="PAY200", name="Payer 200")
        doctor = Doctor.objects.create(code="DOC200", name="Doctor 200", specialty=specialty, facility=facility, department=department)
        self.claim = Claim.objects.create(
            claim_code="CLM200",
            payer=payer,
            doctor=doctor,
            department=department,
            service_date=date(2026, 7, 5),
            submitted_at=datetime(2026, 7, 5, 12, tzinfo=dt_timezone.utc),
            submitted_amount=150000,
            paid_amount=50000,
            outstanding_amount=100000,
            short_paid_amount=0,
            denied_amount=0,
            status=Claim.Status.PARTIALLY_PAID,
        )
        ClaimStatusEvent.objects.create(claim=self.claim, status_code="submitted", event_at=datetime(2026, 7, 5, 13, tzinfo=dt_timezone.utc))
        ClaimStatusEvent.objects.create(claim=self.claim, status_code="payment_posted", event_at=datetime(2026, 7, 10, 13, tzinfo=dt_timezone.utc))
        payment = Payment.objects.create(
            payment_code="PAY200",
            payer=payer,
            received_at=datetime(2026, 7, 10, 11, tzinfo=dt_timezone.utc),
            amount=50000,
        )
        RemittanceAllocation.objects.create(
            payment=payment,
            claim=self.claim,
            allocated_amount=50000,
            allocated_at=datetime(2026, 7, 10, 11, tzinfo=dt_timezone.utc),
        )
        self.run = CalculationRun.objects.create(
            run_id="module2-funnel-audit-run",
            status=CalculationRun.Status.COMPLETED,
            period_start=date(2026, 7, 1),
            period_end=date(2026, 7, 31),
            as_of_date=date(2026, 7, 31),
        )
        self.service = GenericProjectionService(self.run)

    def test_module2_funnel_exposes_node_source_basis(self):
        payload = self.service.module2_funnel()
        nodes = {node["key"]: node for node in payload["nodes"]}

        self.assertIn("sourceBasis", nodes["submitted"])
        self.assertEqual(nodes["submitted"]["audit"]["basisType"], "direct")
        self.assertIn("ClaimStatusEvent.status_code = 'submitted'", nodes["submitted"]["sourceBasis"])
        self.assertIn("RemittanceAllocation", nodes["reconciled"]["sourceBasis"])

    def test_module2_funnel_stage_accounts_echo_stage_audit_basis(self):
        payload = self.service.module2_funnel_stage_accounts("submitted", page=1, page_size=10)

        self.assertEqual(payload["stage"]["key"], "submitted")
        self.assertEqual(payload["stage"]["basisType"], "direct")
        self.assertIn("ClaimStatusEvent.status_code = 'submitted'", payload["stage"]["sourceBasis"])
