from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken


class HealthAndAuthTests(TestCase):
    """Regression tests for the boot-crash / auth-lockdown fixes."""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(username="tester", password="testpass123")

    def _auth_headers(self):
        token = str(RefreshToken.for_user(self.user).access_token)
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_health_is_open_without_auth(self):
        response = self.client.get("/api/v1/health/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])

    def test_platform_status_requires_auth(self):
        response = self.client.get("/api/v1/platform/status")
        self.assertEqual(response.status_code, 401)

    def test_platform_status_works_with_auth(self):
        # Regression test: this endpoint used AgentRun without importing it and 500'd on every call.
        response = self.client.get("/api/v1/platform/status", **self._auth_headers())
        self.assertEqual(response.status_code, 200)
        self.assertIn("agentRuns", response.json()["occurrences"])

    def test_bad_page_param_does_not_crash(self):
        response = self.client.get("/api/v1/module1/doctors?page=notanumber&pageSize=huge", **self._auth_headers())
        self.assertNotEqual(response.status_code, 500)

    def test_token_endpoints_resolve(self):
        response = self.client.post("/api/v1/auth/token", {"username": "tester", "password": "testpass123"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.json())


class SnapshotMetaTests(TestCase):
    def test_snapshot_meta_uses_current_display_date_without_rewriting_run_date(self):
        from edns_api.views import _snapshot_meta
        from edns_engine.models import CalculationRun

        run = CalculationRun.objects.create(
            run_id="snapshot-meta-run",
            status=CalculationRun.Status.COMPLETED,
            period_start=timezone.datetime(2026, 7, 1).date(),
            period_end=timezone.datetime(2026, 7, 31).date(),
            as_of_date=timezone.datetime(2026, 7, 10).date(),
        )

        meta = _snapshot_meta(run)

        self.assertEqual(meta["runId"], "snapshot-meta-run")
        self.assertEqual(meta["periodStart"], "2026-07-01")
        self.assertEqual(meta["periodEnd"], "2026-07-31")
        self.assertEqual(meta["asOfDate"], str(timezone.localdate()))
        self.assertEqual(meta["dataAsOfDate"], "2026-07-10")


class Module2FunnelAuditApiTests(TestCase):
    def setUp(self):
        from datetime import date, datetime, timezone as dt_timezone

        from edns_canonical.models import Claim, ClaimStatusEvent, Department, Doctor, Facility, Payer, RemittanceAllocation, Payment, Specialty
        from edns_engine.models import CalculationRun, KpiResult
        from edns_ingestion.pipeline import CanonicalRegistryBootstrap
        from edns_metadata.models import CanonicalEntityDefinition, KpiDefinition, KpiVersion
        from edns_metadata.operating_model import seed_operating_model_registry

        self.client = APIClient()
        user = User.objects.create_user(username="funnelaudit", password="testpass123")
        token = str(RefreshToken.for_user(user).access_token)
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

        specialty = Specialty.objects.create(code="CARDAPI", name="Cardiology")
        facility = Facility.objects.create(code="FACAPI", name="Facility API")
        department = Department.objects.create(code="DEPAPI", name="Dept API", facility=facility)
        payer = Payer.objects.create(code="PAYAPI", name="Payer API")
        doctor = Doctor.objects.create(code="DOCAPI", name="Doctor API", specialty=specialty, facility=facility, department=department)
        claim = Claim.objects.create(
            claim_code="CLMAPI",
            payer=payer,
            doctor=doctor,
            department=department,
            service_date=date(2026, 7, 5),
            submitted_at=datetime(2026, 7, 5, 12, tzinfo=dt_timezone.utc),
            submitted_amount=100000,
            paid_amount=25000,
            outstanding_amount=75000,
            status=Claim.Status.PARTIALLY_PAID,
        )
        ClaimStatusEvent.objects.create(claim=claim, status_code="submitted", event_at=datetime(2026, 7, 5, 13, tzinfo=dt_timezone.utc))
        ClaimStatusEvent.objects.create(claim=claim, status_code="payment_posted", event_at=datetime(2026, 7, 7, 13, tzinfo=dt_timezone.utc))
        payment = Payment.objects.create(payment_code="PMTAPI", payer=payer, received_at=datetime(2026, 7, 7, 10, tzinfo=dt_timezone.utc), amount=25000)
        RemittanceAllocation.objects.create(payment=payment, claim=claim, allocated_amount=25000, allocated_at=datetime(2026, 7, 7, 10, tzinfo=dt_timezone.utc))
        run = CalculationRun.objects.create(
            run_id="run-funnel-audit-api",
            status=CalculationRun.Status.COMPLETED,
            period_start=date(2026, 7, 1),
            period_end=date(2026, 7, 31),
            as_of_date=date(2026, 7, 31),
        )
        CanonicalRegistryBootstrap.run()
        seed_operating_model_registry()
        claim_entity = CanonicalEntityDefinition.objects.get(code="claim")
        kpi = KpiDefinition.objects.create(
            code="TEST_KPI_API_AUDIT",
            name="Test KPI API Audit",
            domain="test",
            unit="Percentage",
            direction=KpiDefinition.Direction.HIGHER_IS_BETTER,
            base_entity=claim_entity,
            status=KpiDefinition.Status.ACTIVE,
        )
        version = KpiVersion.objects.create(kpi=kpi, version=1, formula_dsl={"op": "literal", "value": 1}, is_active=True)
        KpiResult.objects.create(
            calculation_run=run,
            kpi=kpi,
            kpi_version=version,
            scope_type="network",
            scope_key="all",
            scope_label="All",
            period_start=date(2026, 7, 1),
            period_end=date(2026, 7, 31),
            value=1,
            goal=1,
            attainment=100,
            status="MET",
            unit="Percentage",
            fmt="pct",
        )

    def test_module2_funnel_api_exposes_audit_fields(self):
        response = self.client.get("/api/v1/module2/funnel?as_of=run-funnel-audit-api", **self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()

        submitted = next(node for node in body["nodes"] if node["key"] == "submitted")
        self.assertTrue(body["meta"]["audit"]["enabled"])
        self.assertEqual(body["meta"]["audit"]["nodeField"], "sourceBasis")
        self.assertIn("ClaimStatusEvent.status_code = 'submitted'", submitted["sourceBasis"])

    def test_module2_funnel_stage_accounts_api_echoes_stage_basis(self):
        response = self.client.get("/api/v1/module2/funnel/submitted/accounts?as_of=run-funnel-audit-api", **self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()

        self.assertTrue(body["meta"]["audit"]["enabled"])
        self.assertEqual(body["stage"]["key"], "submitted")
        self.assertIn("ClaimStatusEvent.status_code = 'submitted'", body["stage"]["sourceBasis"])

    def test_module2_payers_api_exposes_audit_rules(self):
        response = self.client.get("/api/v1/module2/payers?as_of=run-funnel-audit-api", **self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()

        self.assertTrue(body["meta"]["audit"]["enabled"])
        billed_rule = next(rule for rule in body["meta"]["audit"]["rules"] if rule["path"] == "items[].billed")
        self.assertEqual(billed_rule["label"], "Billed")
        self.assertIn("Claim.submitted_amount", billed_rule["sourceBasis"])

    def test_process_explorer_groups_api_exposes_audit_rules(self):
        response = self.client.get("/api/v1/process-explorer/groups", **self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()

        self.assertTrue(body["meta"]["audit"]["enabled"])
        count_rule = next(rule for rule in body["meta"]["audit"]["rules"] if rule["path"] == "items[].nProc|items[].processCount")
        self.assertEqual(count_rule["label"], "Process count")


class IncrementalModeApiTests(TestCase):
    """mode="incremental" (default) routes to the new engine; the computation-run and
    task-status endpoints expose it end to end through the real API layer."""

    def setUp(self):
        from edns_canonical.models import Payer
        from edns_ingestion.models import StagedRecord, UploadBatch
        from edns_ingestion.pipeline import CanonicalRegistryBootstrap
        from edns_metadata.models import CanonicalEntityDefinition, CanonicalFieldDefinition, SourceFieldMapping, SourceObject, SourceSystem

        self.client = APIClient()
        user = User.objects.create_user(username="tester2", password="testpass123")
        token = str(RefreshToken.for_user(user).access_token)
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

        CanonicalRegistryBootstrap.run()
        Payer.objects.create(code="PAYER_A", name="Payer A")
        source_system = SourceSystem.objects.create(code="TEST_SRC", name="Test Source")
        source_object = SourceObject.objects.create(source_system=source_system, code="claims_sheet", name="Claims", object_type=SourceObject.ObjectType.SHEET)
        claim_entity = CanonicalEntityDefinition.objects.get(code="claim")
        for field_code in ["claim_code", "payer", "service_date", "submitted_at", "submitted_amount", "outstanding_amount"]:
            canonical_field = CanonicalFieldDefinition.objects.get(entity=claim_entity, code=field_code)
            SourceFieldMapping.objects.get_or_create(
                source_object=source_object, source_field_name=field_code,
                defaults={"canonical_entity": claim_entity, "canonical_field": canonical_field, "mapping_type": SourceFieldMapping.MappingType.DIRECT},
            )
        self.upload = UploadBatch.objects.create(upload_id="api-batch-1", status=UploadBatch.Status.MAPPED)
        StagedRecord.objects.create(batch=self.upload, source_object=source_object, row_number=1, status=StagedRecord.Status.VALID, payload={"claim_code": "CLM-API-1", "payer": "PAYER_A", "service_date": "2026-06-05", "submitted_at": "2026-06-05", "submitted_amount": "1000", "outstanding_amount": "1000"})

    def test_incremental_mode_run_and_task_status_endpoint(self):
        response = self.client.post(
            "/api/v1/computation-runs",
            {"uploadId": "api-batch-1", "modules": ["module2"], "periodStart": "2026-06-01", "periodEnd": "2026-06-30", "asOfDate": "2026-06-30", "mode": "incremental"},
            format="json",
            **self.auth,
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual(body["status"], "completed")
        run_id = body["runId"]

        tasks_response = self.client.get(f"/api/v1/computation-runs/{run_id}/tasks", **self.auth)
        self.assertEqual(tasks_response.status_code, 200)
        tasks_body = tasks_response.json()
        self.assertGreater(len(tasks_body["tasks"]), 0)
        self.assertIn("done", tasks_body["statusCounts"])

    def test_full_mode_triggers_the_full_engine_not_incremental(self):
        """mode="full" is the explicit administrator-triggered rebuild path (formula changes,
        mapping changes, historical correction, backfill) -- retained completely unmodified."""
        response = self.client.post(
            "/api/v1/computation-runs",
            {"uploadId": "api-batch-1", "modules": ["module2"], "periodStart": "2026-06-01", "periodEnd": "2026-06-30", "asOfDate": "2026-06-30", "mode": "full"},
            format="json",
            **self.auth,
        )
        self.assertEqual(response.status_code, 201, response.content)
        run_id = response.json()["runId"]

        from edns_engine.models import CalculationRun

        run = CalculationRun.objects.get(run_id=run_id)
        # The full engine's own static execution_plan payload (validate_grain/phases/...),
        # never the incremental engine's stats -- confirms mode="full" bypassed the new engine.
        self.assertNotIn("incremental", run.execution_plan)
        self.assertIn("phases", run.execution_plan)
        self.assertTrue(run.measures_computed > 0)


class MultiFileUploadTests(TestCase):
    """Frontend contract: POST /uploads/operational-data accepts repeated `files` parts."""

    def setUp(self):
        from edns_canonical.models import Payer
        from edns_ingestion.pipeline import CanonicalRegistryBootstrap

        CanonicalRegistryBootstrap.run()
        Payer.objects.get_or_create(code="PAY001", defaults={"name": "Payer 1"})
        self.client = APIClient()
        user = User.objects.create_user(username="multitest", password="testpass123")
        token = str(RefreshToken.for_user(user).access_token)
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def _csv_file(self, name, content):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, content.encode("utf-8"), content_type="text/csv")

    def test_two_distinct_files_are_ingested_into_one_batch(self):
        claim_a = self._csv_file("claims_a.csv", "claim_code,payer,service_date,submitted_at,submitted_amount,outstanding_amount\nMF-CLM-A,PAY001,2026-06-01,2026-06-01,1000,0\n")
        claim_b_entity = self._csv_file("claims_b.csv", "claim_code,payer,service_date,submitted_at,submitted_amount,outstanding_amount\nMF-CLM-B,PAY001,2026-06-02,2026-06-02,2000,0\n")

        response = self.client.post(
            "/api/v1/uploads/operational-data",
            {"sourceSystemCode": "multi_test", "files": [claim_a, claim_b_entity]},
            format="multipart",
            **self.auth,
        )
        body = response.json()
        self.assertEqual(response.status_code, 201, body)
        self.assertEqual(body["filesReceived"], 2)
        self.assertEqual(body["rowsReceived"], 2)
        self.assertEqual(body["rejectedRows"], 0)
        self.assertEqual({f["name"] for f in body["files"]}, {"claims_a.csv", "claims_b.csv"})

    def test_same_named_files_do_not_collide(self):
        """Two files sharing a filename (and therefore the same sheet/object name) must be
        merged (rows concatenated), not have one silently overwrite the other -- and must still
        appear as two distinct entries in the files[] breakdown."""
        file1 = self._csv_file("claim.csv", "claim_code,payer,service_date,submitted_at,submitted_amount,outstanding_amount\nMF-CLM-1,PAY001,2026-06-01,2026-06-01,1000,0\n")
        file2 = self._csv_file("claim.csv", "claim_code,payer,service_date,submitted_at,submitted_amount,outstanding_amount\nMF-CLM-2,PAY001,2026-06-02,2026-06-02,2000,0\nMF-CLM-3,PAY001,2026-06-03,2026-06-03,3000,0\n")

        response = self.client.post(
            "/api/v1/uploads/operational-data",
            {"sourceSystemCode": "collide_test", "files": [file1, file2]},
            format="multipart",
            **self.auth,
        )
        body = response.json()
        self.assertEqual(response.status_code, 201, body)
        self.assertEqual(body["filesReceived"], 2)
        self.assertEqual(body["rowsReceived"], 3)
        self.assertEqual(len(body["files"]), 2)
        self.assertEqual({f["rows"] for f in body["files"]}, {1, 2})

        from edns_ingestion.models import StagedRecord

        staged_codes = {r.payload.get("claim_code") for r in StagedRecord.objects.filter(batch__upload_id=body["uploadId"])}
        self.assertEqual(staged_codes, {"MF-CLM-1", "MF-CLM-2", "MF-CLM-3"})

    def test_single_file_upload_path_still_works_unchanged(self):
        """The pre-existing single `file` field must keep working exactly as before."""
        import tempfile

        from django.test import override_settings

        single = self._csv_file("claim.csv", "claim_code,payer,service_date,submitted_at,submitted_amount,outstanding_amount\nMF-CLM-SINGLE,PAY001,2026-06-01,2026-06-01,1000,0\n")
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            response = self.client.post(
                "/api/v1/uploads/operational-data",
                {"sourceSystemCode": "single_test", "file": single},
                format="multipart",
                **self.auth,
            )
        body = response.json()
        self.assertEqual(response.status_code, 201, body)
        self.assertNotIn("filesReceived", body)  # single-file response shape is unchanged
        self.assertEqual(body["rowsReceived"], 1)


class GracefulFailureTests(TestCase):
    """A full/demo-mode compute failure must return a normal JSON {"status":"failed","error":...}
    response, not an unhandled 500 -- required by the frontend's polling contract."""

    def setUp(self):
        self.client = APIClient()
        user = User.objects.create_user(username="failtest", password="testpass123")
        token = str(RefreshToken.for_user(user).access_token)
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_full_mode_compute_failure_is_graceful(self):
        from edns_ingestion.models import UploadBatch

        UploadBatch.objects.create(upload_id="fail-batch-1", status=UploadBatch.Status.RECEIVED)

        response = self.client.post(
            "/api/v1/computation-runs",
            {"uploadId": "fail-batch-1", "modules": ["module1"], "periodStart": "2026-06-01", "periodEnd": "2026-06-30", "asOfDate": "2026-06-30", "mode": "full"},
            format="json",
            **self.auth,
        )
        body = response.json()
        self.assertEqual(response.status_code, 201, body)  # the HTTP call succeeds -- the RUN failed
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["phase"], "failed")
        self.assertEqual(body["progress"], 100)
        self.assertIn("error", body)
        self.assertTrue(body["error"])

    def test_unsupported_file_type_returns_400_not_500(self):
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        bad_file = SimpleUploadedFile("notes.txt", b"this is not a supported upload format", content_type="text/plain")
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            response = self.client.post(
                "/api/v1/uploads/operational-data",
                {"sourceSystemCode": "bad_type_test", "file": bad_file},
                format="multipart",
                **self.auth,
            )
        body = response.json()
        self.assertEqual(response.status_code, 400, body)
        self.assertIn("error", body)

    def test_corrupt_workbook_returns_400_not_500(self):
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        corrupt_xlsx = SimpleUploadedFile("broken.xlsx", b"not actually a zip/xlsx file at all", content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            response = self.client.post(
                "/api/v1/uploads/operational-data",
                {"sourceSystemCode": "corrupt_test", "file": corrupt_xlsx},
                format="multipart",
                **self.auth,
            )
        body = response.json()
        self.assertEqual(response.status_code, 400, body)
        self.assertIn("error", body)


class NumericParityApiTests(TestCase):
    """Regression test: uploaded financial facts, published measures, and projection API
    values must all agree for the same payer."""

    def setUp(self):
        from edns_canonical.models import Payer
        from edns_ingestion.pipeline import CanonicalRegistryBootstrap

        CanonicalRegistryBootstrap.run()
        Payer.objects.get_or_create(code="PAY001", defaults={"name": "Parity Payer"})
        self.client = APIClient()
        user = User.objects.create_user(username="paritytest", password="testpass123")
        token = str(RefreshToken.for_user(user).access_token)
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def _csv_file(self, name, content):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, content.encode("utf-8"), content_type="text/csv")

    def test_module2_payer_numbers_match_published_measure_results(self):
        from edns_engine.models import CalculationRun, LifecycleState, MeasureResult

        claim = self._csv_file(
            "claim.csv",
            (
                "claim_code,payer,service_date,submitted_at,due_date,submitted_amount,approved_amount,"
                "paid_amount,denied_amount,short_paid_amount,outstanding_amount,status\n"
                "PAR-CLM-1,PAY001,2026-06-05,2026-06-05T10:00:00Z,2026-07-05,12500000,10000000,"
                "7500000,1250000,2500000,3750000,partially_paid\n"
            ),
        )

        upload_response = self.client.post(
            "/api/v1/uploads/operational-data",
            {"sourceSystemCode": "parity_test", "file": claim},
            format="multipart",
            **self.auth,
        )
        upload_body = upload_response.json()
        self.assertEqual(upload_response.status_code, 201, upload_body)
        self.assertEqual(upload_body["rowsReceived"], 1)

        run_response = self.client.post(
            "/api/v1/computation-runs",
            {
                "uploadId": upload_body["uploadId"],
                "modules": ["module2"],
                "periodStart": "2026-06-01",
                "periodEnd": "2026-06-30",
                "asOfDate": "2026-06-30",
                "mode": "incremental",
            },
            format="json",
            **self.auth,
        )
        self.assertEqual(run_response.status_code, 201, run_response.content)
        run = CalculationRun.objects.get(run_id=run_response.json()["runId"])
        self.assertEqual(run.status, CalculationRun.Status.COMPLETED)

        payer_measures = {
            code: float(value)
            for code, value in MeasureResult.objects.filter(
                calculation_run=run,
                scope_type="payer",
                scope_key="PAY001",
                lifecycle_state=LifecycleState.PUBLISHED,
            ).values_list("measure__code", "value")
        }
        self.assertEqual(payer_measures["claim_submitted_amount"], 12500000.0)
        self.assertEqual(payer_measures["claim_approved_amount"], 10000000.0)
        self.assertEqual(payer_measures["claim_paid_amount"], 7500000.0)
        self.assertEqual(payer_measures["claim_denied_amount"], 1250000.0)
        self.assertEqual(payer_measures["claim_short_paid_amount"], 2500000.0)
        self.assertEqual(payer_measures["outstanding_amount"], 3750000.0)

        payers_response = self.client.get("/api/v1/module2/payers", **self.auth)
        payers_body = payers_response.json()
        self.assertEqual(payers_response.status_code, 200, payers_body)
        payer_item = next(item for item in payers_body["items"] if item["id"] == "PAY001")

        self.assertEqual(payer_item["billed"], round(payer_measures["claim_submitted_amount"] / 10000000, 2))
        self.assertEqual(payer_item["approved"], round(payer_measures["claim_approved_amount"] / 10000000, 2))
        self.assertEqual(payer_item["paid"], round(payer_measures["claim_paid_amount"] / 10000000, 2))
        self.assertEqual(payer_item["outstanding"], round(payer_measures["outstanding_amount"] / 10000000, 2))
        self.assertEqual(payer_item["denial"], round((payer_measures["claim_denied_amount"] / payer_measures["claim_submitted_amount"]) * 100, 1))
        self.assertEqual(payer_item["shortPay"], round((payer_measures["claim_short_paid_amount"] / payer_measures["claim_approved_amount"]) * 100, 1))
        self.assertEqual(payer_item["realisedPct"], round((payer_measures["claim_paid_amount"] / payer_measures["claim_submitted_amount"]) * 100, 1))
