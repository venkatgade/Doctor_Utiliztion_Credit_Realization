from datetime import datetime
from pathlib import Path
from uuid import uuid4

from django.core.files.storage import default_storage

from edns_engine.demo_pipeline import DATASET_ZIP

from .models import UploadBatch
from .pipeline import GenericUploadPipeline


class UploadBatchService:
    @staticmethod
    def create_batch(*, file_obj=None, source_system=None, metadata=None, auto_ingest=True):
        payload = metadata or {}
        if "sourcePath" not in payload:
            payload["sourcePath"] = str(DATASET_ZIP)
        batch = UploadBatch.objects.create(
            upload_id=f"upl_{datetime.utcnow():%Y%m%d_%H%M%S}_{uuid4().hex[:6]}",
            source_system=source_system,
            uploaded_file=file_obj,
            metadata=payload,
            status=UploadBatch.Status.RECEIVED,
        )
        if auto_ingest:
            GenericUploadPipeline.ingest(batch)
        return batch

    @staticmethod
    def create_multi_file_batch(*, files, source_system=None, metadata=None):
        """Multi-file upload: each of `files` (Django UploadedFile objects) is saved to
        storage, then all are ingested into ONE UploadBatch together. Returns
        (batch, files_payload, rejections) -- see GenericUploadPipeline.ingest_multi."""
        batch = UploadBatch.objects.create(
            upload_id=f"upl_{datetime.utcnow():%Y%m%d_%H%M%S}_{uuid4().hex[:6]}",
            source_system=source_system,
            metadata=metadata or {},
            status=UploadBatch.Status.RECEIVED,
        )
        sources = []
        for uploaded_file in files:
            saved_name = default_storage.save(f"uploads/multi/{batch.upload_id}/{uploaded_file.name}", uploaded_file)
            sources.append((Path(default_storage.path(saved_name)), uploaded_file.name))
        _validation_summary, files_payload, rejections = GenericUploadPipeline.ingest_multi(batch, sources)
        return batch, files_payload, rejections
