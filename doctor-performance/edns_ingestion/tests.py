from django.test import TestCase

from edns_canonical.models import Claim, Payer
from edns_ingestion.models import StagedRecord, UploadBatch
from edns_ingestion.pipeline import CanonicalRegistryBootstrap, GenericMappingExecutor
from edns_metadata.models import (
    CanonicalEntityDefinition,
    CanonicalFieldDefinition,
    SourceFieldMapping,
    SourceObject,
    SourceSystem,
)


class PerRowIsolationTests(TestCase):
    """Regression test: one bad row must not roll back the whole ingestion batch."""

    def setUp(self):
        CanonicalRegistryBootstrap.run()
        self.payer = Payer.objects.create(code="PAY1", name="Test Payer")
        self.source_system = SourceSystem.objects.create(code="TEST_SRC", name="Test Source")
        self.source_object = SourceObject.objects.create(
            source_system=self.source_system, code="claims_sheet", name="Claims", object_type=SourceObject.ObjectType.SHEET
        )
        claim_entity = CanonicalEntityDefinition.objects.get(code="claim")
        for field_code in ["claim_code", "payer", "service_date", "submitted_amount"]:
            canonical_field = CanonicalFieldDefinition.objects.get(entity=claim_entity, code=field_code)
            SourceFieldMapping.objects.get_or_create(
                source_object=self.source_object,
                source_field_name=field_code,
                defaults={"canonical_entity": claim_entity, "canonical_field": canonical_field, "mapping_type": SourceFieldMapping.MappingType.DIRECT},
            )

    def test_bad_row_rejected_without_losing_good_rows(self):
        batch = UploadBatch.objects.create(upload_id="isolation-test-batch", status=UploadBatch.Status.MAPPED)
        good_row = StagedRecord.objects.create(
            batch=batch, source_object=self.source_object, row_number=1, status=StagedRecord.Status.VALID,
            payload={"claim_code": "CLM-GOOD-1", "payer": "PAY1", "service_date": "2026-01-05", "submitted_amount": "1000"},
        )
        bad_row = StagedRecord.objects.create(
            batch=batch, source_object=self.source_object, row_number=2, status=StagedRecord.Status.VALID,
            payload={"claim_code": "CLM-BAD-1", "payer": "PAYER_DOES_NOT_EXIST", "service_date": "2026-01-06", "submitted_amount": "500"},
        )

        mapping_run = GenericMappingExecutor(batch).execute()

        good_row.refresh_from_db()
        bad_row.refresh_from_db()

        self.assertEqual(mapping_run.status, "completed")
        self.assertEqual(mapping_run.mapped_records, 1)
        self.assertEqual(mapping_run.rejected_records, 1)
        self.assertEqual(good_row.status, StagedRecord.Status.LOADED)
        self.assertEqual(bad_row.status, StagedRecord.Status.INVALID)
        self.assertTrue(Claim.objects.filter(claim_code="CLM-GOOD-1").exists())
        self.assertFalse(Claim.objects.filter(claim_code="CLM-BAD-1").exists())
