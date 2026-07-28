import csv
import io
import json
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from django.apps import apps
from django.core.files.storage import default_storage
from django.db import models, transaction
from django.utils import timezone
from django.utils.text import slugify

from edns_canonical import models as canonical_models
from edns_incremental.change_detection import ChangeDetectionService
from edns_metadata.models import (
    CanonicalEntityDefinition,
    CanonicalFieldDefinition,
    SourceFieldMapping,
    SourceObject,
    SourceSystem,
)
from edns_metadata.operating_model import seed_operating_model_registry

from .models import CanonicalLineageRecord, MappingRun, StagedRecord, UploadBatch, UploadSheet


ENTITY_MODEL_REGISTRY = {
    "facility": canonical_models.Facility,
    "department": canonical_models.Department,
    "specialty": canonical_models.Specialty,
    "doctor": canonical_models.Doctor,
    "payer": canonical_models.Payer,
    "doctor_contract": canonical_models.DoctorContract,
    "doctor_session": canonical_models.DoctorSession,
    "appointment_slot": canonical_models.AppointmentSlot,
    "op_consultation": canonical_models.OPConsultation,
    "billing_charge": canonical_models.BillingCharge,
    "ot_session": canonical_models.OTSession,
    "procedure_case": canonical_models.ProcedureCase,
    "credit_account": canonical_models.CreditAccount,
    "claim": canonical_models.Claim,
    "claim_status_event": canonical_models.ClaimStatusEvent,
    "payment": canonical_models.Payment,
    "payment_allocation": canonical_models.PaymentAllocation,
    "remittance_allocation": canonical_models.RemittanceAllocation,
    "doctor_payout": canonical_models.DoctorPayout,
}

ENTITY_ALIASES = {
    "doctor_master": "doctor",
    "doctors": "doctor",
    "doctor_contracts": "doctor_contract",
    "corporate": "corporate_account",
    "corporates": "corporate_account",
    "doctor_sessions": "doctor_session",
    "appointment_slots": "appointment_slot",
    "op_consultations": "op_consultation",
    "billing_charges": "billing_charge",
    "ot_sessions": "ot_session",
    "procedure_cases": "procedure_case",
    "credit_accounts": "credit_account",
    "claims": "claim",
    "claim_status_history": "claim_status_event",
    "claim_status_events": "claim_status_event",
    "payments": "payment",
    "payment_allocations": "payment_allocation",
    "remittance_allocation": "remittance_allocation",
    "doctor_payouts": "doctor_payout",
    "facilities": "facility",
    "departments": "department",
    "specialties": "specialty",
    "payers": "payer",
}

FIELD_ALIASES = {
    "doctor": ["doctor", "doctor_id", "doctor_code", "consultant_id", "provider_id", "physician_id"],
    "session": ["session", "session_code", "doctor_session_code", "session_id"],
    "slot": ["slot", "slot_code", "appointment_slot_code", "slot_id"],
    "consultation": ["consultation", "consultation_code", "op_consultation_code", "encounter_id"],
    "charge": ["charge", "charge_code", "billing_charge_code", "charge_id", "charge_line_id"],
    "payment": ["payment", "payment_code", "receipt_id", "payment_id"],
    "ot_session": ["ot_session", "ot_session_id", "session_id"],
    "procedure_case": ["procedure_case", "case_id"],
    "doctor_payout": ["doctor_payout", "payout_id"],
    "payment_allocation": ["payment_allocation", "allocation_id"],
    "claim": ["claim", "claim_code", "claim_id"],
    "doctor_id": ["doctor_id", "doctor_code", "doctor", "consultant_id", "consultant_code", "provider_id", "provider_code", "physician_id"],
    "name": ["name", "doctor_name", "facility_name", "department_name", "specialty_name", "payer_name"],
    "code": ["code", "facility_code", "department_code", "specialty_code", "payer_code"],
    "facility": ["facility", "facility_code", "facility_id"],
    "facility_id": ["facility_id", "facility_code"],
    "department": ["department", "department_code", "department_id"],
    "department_id": ["department_id", "department_code"],
    "specialty": ["specialty", "specialty_code", "specialty_id"],
    "specialty_id": ["specialty_id", "specialty_code"],
    "payer": ["payer", "payer_code", "payer_id"],
    "payer_id": ["payer_id", "payer_code"],
    "session_code": ["session_code", "doctor_session_code", "session_id"],
    "slot_code": ["slot_code", "appointment_slot_code", "slot_id"],
    "consultation_code": ["consultation_code", "op_consultation_code", "encounter_id"],
    "charge_code": ["charge_code", "billing_charge_code", "charge_id", "charge_line_id"],
    "account_code": ["account_code", "credit_account_code", "credit_id", "corporate_account_id"],
    "claim_code": ["claim_code", "claim_id"],
    "payment_code": ["payment_code", "payment_id", "receipt_id"],
    "allocation_code": ["allocation_code", "allocation_id"],
    "payout_code": ["payout_code", "payout_id"],
    "case_code": ["case_code", "case_id"],
    "gross_amount": ["gross_amount", "gross_charge", "gross_billed"],
    "discount_amount": ["discount_amount", "discount"],
    "package_adjustment_amount": ["package_adjustment_amount", "package_adjustment"],
    "net_billable_amount": ["net_billable_amount", "net_billable", "net_amount", "net_billed"],
    "patient_responsibility_amount": ["patient_responsibility_amount", "patient_pay_amount", "patient_pay"],
    "payer_responsibility_amount": ["payer_responsibility_amount", "payer_pay_amount", "payer_pay", "credit_amount"],
    "charge_captured_at": ["charge_captured_at", "charge_capture_time", "captured_at", "posting_ts"],
    "billed_at": ["billed_at", "invoice_date", "bill_time"],
    "occurred_at": ["occurred_at", "consultation_date", "visit_time"],
    "checked_in_at": ["checked_in_at", "checkin_time"],
    "started_at": ["started_at", "consultation_started_at", "start_at", "start_ts", "actual_start"],
    "completed_at": ["completed_at", "consultation_completed_at", "end_at", "end_ts", "actual_end"],
    "scheduled_date": ["scheduled_date", "session_date", "date"],
    "planned_start_at": ["planned_start_at", "planned_start"],
    "planned_end_at": ["planned_end_at", "planned_end"],
    "actual_start_at": ["actual_start_at", "actual_start"],
    "actual_end_at": ["actual_end_at", "actual_end"],
    "start_at": ["start_at", "planned_start", "scheduled_start", "start_ts", "actual_start"],
    "end_at": ["end_at", "planned_end", "scheduled_end", "end_ts", "actual_end"],
    "staffed_start_at": ["staffed_start_at", "staffed_start"],
    "staffed_end_at": ["staffed_end_at", "staffed_end"],
    "room_code": ["room_code", "ot_id", "room_id"],
    "location_code": ["location_code", "location_id", "room_id"],
    "session_code": ["session_code", "doctor_session_code", "session_id", "ot_session_id"],
    "surgeon": ["surgeon", "surgeon_id", "doctor_id"],
    "specialty": ["specialty", "specialty_code", "specialty_id"],
    "procedure_group": ["procedure_group", "procedure_type"],
    "staffed_minutes": ["staffed_minutes"],
    "planned_minutes": ["planned_minutes"],
    "actual_minutes": ["actual_minutes"],
    "published_minutes": ["published_minutes", "available_minutes", "published_session_minutes"],
    "blocked_minutes": ["blocked_minutes", "blocked_session_minutes"],
    "duration_minutes": ["duration_minutes", "slot_duration_minutes", "consultation_minutes"],
    "is_bookable": ["is_bookable", "bookable", "published_flag"],
    "is_blocked": ["is_blocked", "blocked_flag"],
    "patient_identifier": ["patient_identifier", "patient_id", "mrn", "patient_code"],
    "booking_status": ["booking_status", "slot_status", "attendance_status"],
    "queue_wait_minutes": ["queue_wait_minutes", "waiting_minutes", "queue_time_minutes"],
    "status": ["status", "claim_status", "payment_status", "booking_status", "attendance_status"],
    "approved_limit_amount": ["approved_limit_amount", "approved_credit_limit_amount", "credit_limit", "approved_limit"],
    "service_date": ["service_date", "claim_service_date", "date_of_service"],
    "submitted_at": ["submitted_at", "claim_submitted_at", "submitted_ts"],
    "due_date": ["due_date", "claim_due_date"],
    "billed_amount": ["billed_amount", "claim_billed_amount", "credit_billed_amount"],
    "submitted_amount": ["submitted_amount", "claim_submitted_amount"],
    "approved_amount": ["approved_amount", "claim_approved_amount"],
    "paid_amount": ["paid_amount", "claim_paid_amount", "settled_amount"],
    "denied_amount": ["denied_amount", "claim_denied_amount"],
    "short_paid_amount": ["short_paid_amount", "short_pay_amount"],
    "outstanding_amount": ["outstanding_amount", "balance_amount", "receivable_outstanding"],
    "status_code": ["status_code", "event_status", "claim_status_code"],
    "event_at": ["event_at", "status_time", "event_time"],
    "reason_code": ["reason_code", "denial_reason", "status_reason"],
    "received_at": ["received_at", "payment_date", "receipt_date"],
    "amount": ["amount", "payment_amount", "receipt_amount"],
    "reference_number": ["reference_number", "utr", "remittance_reference"],
    "allocated_amount": ["allocated_amount", "allocation_amount", "paid_allocated_amount"],
    "allocated_at": ["allocated_at", "allocation_time"],
    "allocation_status": ["allocation_status", "allocation_state"],
    "invoice_reference": ["invoice_reference", "invoice_id"],
    "contract_type": ["contract_type", "doctor_contract_type"],
    "effective_from": ["effective_from", "active_from", "contract_start_date"],
    "effective_to": ["effective_to", "active_to", "contract_end_date"],
    "payout_basis": ["payout_basis", "payout_method"],
    "fixed_consultation_fee": ["fixed_consultation_fee", "consultation_fee"],
    "fixed_procedure_fee": ["fixed_procedure_fee", "procedure_fee"],
    "revenue_share_pct": ["revenue_share_pct", "revenue_share_percentage"],
    "minimum_guarantee_amount": ["minimum_guarantee_amount", "minimum_guarantee"],
    "period_start": ["period_start", "period_id", "period"],
    "calculated_amount": ["calculated_amount"],
    "validated_amount": ["validated_amount"],
    "approved_amount": ["approved_amount", "claim_approved_amount"],
    "validated_at": ["validated_at", "validated_ts"],
    "approved_at": ["approved_at", "approved_ts"],
}

COMMON_UNIQUE_FIELDS = [
    "code",
    "session_code",
    "slot_code",
    "consultation_code",
    "charge_code",
    "account_code",
    "claim_code",
    "payment_code",
    "allocation_code",
    "payout_code",
    "case_code",
]

ENTITY_LOAD_ORDER = ["facility", "department", "specialty", "payer", "corporate_account", "doctor", "doctor_contract", "doctor_session", "appointment_slot", "op_consultation", "ot_session", "procedure_case", "billing_charge", "credit_account", "claim", "claim_status_event", "payment", "payment_allocation", "remittance_allocation", "doctor_payout"]

COMMON_FK_LOOKUP_FIELDS = [
    "code",
    "session_code",
    "slot_code",
    "consultation_code",
    "charge_code",
    "account_code",
    "claim_code",
    "payment_code",
    "name",
]


class IngestionError(Exception):
    pass


class CanonicalRegistryBootstrap:
    MODEL_LAYER = {
        "Facility": CanonicalEntityDefinition.Layer.FOUNDATION,
        "Department": CanonicalEntityDefinition.Layer.FOUNDATION,
        "Specialty": CanonicalEntityDefinition.Layer.REFERENCE,
        "Doctor": CanonicalEntityDefinition.Layer.REFERENCE,
        "Payer": CanonicalEntityDefinition.Layer.REFERENCE,
        "CorporateAccount": CanonicalEntityDefinition.Layer.REFERENCE,
        "DoctorContract": CanonicalEntityDefinition.Layer.REFERENCE,
        "DoctorSession": CanonicalEntityDefinition.Layer.TRANSACTION,
        "AppointmentSlot": CanonicalEntityDefinition.Layer.TRANSACTION,
        "OPConsultation": CanonicalEntityDefinition.Layer.TRANSACTION,
        "BillingCharge": CanonicalEntityDefinition.Layer.TRANSACTION,
        "OTSession": CanonicalEntityDefinition.Layer.TRANSACTION,
        "ProcedureCase": CanonicalEntityDefinition.Layer.TRANSACTION,
        "CreditAccount": CanonicalEntityDefinition.Layer.REFERENCE,
        "Claim": CanonicalEntityDefinition.Layer.TRANSACTION,
        "ClaimStatusEvent": CanonicalEntityDefinition.Layer.EVENT,
        "Payment": CanonicalEntityDefinition.Layer.TRANSACTION,
        "PaymentAllocation": CanonicalEntityDefinition.Layer.TRANSACTION,
        "RemittanceAllocation": CanonicalEntityDefinition.Layer.TRANSACTION,
        "DoctorPayout": CanonicalEntityDefinition.Layer.TRANSACTION,
    }

    @classmethod
    def run(cls):
        seed_operating_model_registry()
        for entity_code, model in ENTITY_MODEL_REGISTRY.items():
            layer = cls.MODEL_LAYER.get(model.__name__, CanonicalEntityDefinition.Layer.TRANSACTION)
            entity, _ = CanonicalEntityDefinition.objects.get_or_create(
                code=entity_code,
                defaults={
                    "name": model._meta.verbose_name.title(),
                    "layer": layer,
                    "business_grain": f"one row per {entity_code}",
                    "time_field_code": cls._default_time_field(model),
                    "is_dimension": layer in {CanonicalEntityDefinition.Layer.FOUNDATION, CanonicalEntityDefinition.Layer.REFERENCE},
                    "is_fact": layer in {CanonicalEntityDefinition.Layer.TRANSACTION, CanonicalEntityDefinition.Layer.EVENT},
                    "status": CanonicalEntityDefinition.Status.ACTIVE,
                },
            )
            cls._sync_fields(entity, model)

    @classmethod
    def _default_time_field(cls, model):
        for name in ["occurred_at", "submitted_at", "received_at", "allocated_at", "service_date", "scheduled_date", "start_at", "charge_captured_at", "event_at"]:
            try:
                model._meta.get_field(name)
                return name
            except Exception:
                continue
        return ""

    @classmethod
    def _sync_fields(cls, entity, model):
        for field in model._meta.get_fields():
            if getattr(field, "auto_created", False) and not getattr(field, "concrete", False):
                continue
            if not getattr(field, "concrete", False):
                continue
            if field.name in {"id", "created_at", "updated_at", "created_by", "updated_by"}:
                continue
            data_type = cls._data_type(field)
            role = "foreign_key" if isinstance(field, models.ForeignKey) else "attribute"
            unit = ""
            if field.name.endswith("_amount"):
                unit = "INR"
            elif field.name.endswith("_minutes"):
                unit = "minutes"
            canonical_field, _ = CanonicalFieldDefinition.objects.get_or_create(
                entity=entity,
                code=field.name,
                defaults={
                    "name": field.verbose_name.title(),
                    "data_type": data_type,
                    "role": role,
                    "unit": unit,
                    "nullable": getattr(field, "null", True),
                    "is_primary_key": getattr(field, "unique", False),
                    "is_business_key": getattr(field, "unique", False),
                    "is_required_for_compute": False,
                    "json_schema": {"aliases": FIELD_ALIASES.get(field.name, [])},
                },
            )
            aliases = set(canonical_field.json_schema.get("aliases", []))
            aliases.update(FIELD_ALIASES.get(field.name, []))
            if canonical_field.json_schema.get("aliases") != sorted(aliases):
                canonical_field.json_schema = {**canonical_field.json_schema, "aliases": sorted(aliases)}
                canonical_field.save(update_fields=["json_schema", "updated_at"])

    @staticmethod
    def _data_type(field):
        if isinstance(field, (models.CharField, models.TextField)):
            return CanonicalFieldDefinition.DataType.TEXT
        if isinstance(field, (models.IntegerField, models.PositiveIntegerField, models.AutoField, models.BigIntegerField)):
            return CanonicalFieldDefinition.DataType.INTEGER
        if isinstance(field, (models.DecimalField, models.FloatField)):
            return CanonicalFieldDefinition.DataType.DECIMAL
        if isinstance(field, models.DateField) and not isinstance(field, models.DateTimeField):
            return CanonicalFieldDefinition.DataType.DATE
        if isinstance(field, models.DateTimeField):
            return CanonicalFieldDefinition.DataType.DATETIME
        if isinstance(field, models.BooleanField):
            return CanonicalFieldDefinition.DataType.BOOLEAN
        if isinstance(field, models.JSONField):
            return CanonicalFieldDefinition.DataType.JSON
        return CanonicalFieldDefinition.DataType.TEXT


class GenericUploadPipeline:
    @classmethod
    def ingest(cls, batch: UploadBatch):
        CanonicalRegistryBootstrap.run()
        source = cls._resolve_source(batch)
        parsed = cls._parse_source(source)
        with transaction.atomic():
            batch.status = UploadBatch.Status.VALIDATING
            batch.started_at = batch.started_at or timezone.now()
            batch.metadata = {**(batch.metadata or {}), "sourcePath": str(source), "ingestionMode": parsed["mode"]}
            batch.save(update_fields=["status", "started_at", "metadata", "updated_at"])
            cls._persist_parsed(batch, parsed)
            validator = GenericValidationService(batch)
            validation_summary = validator.validate()
            batch.validation_summary = validation_summary
            batch.valid_rows = validation_summary["validRows"]
            batch.rejected_rows = validation_summary["rejectedRows"]
            batch.status = UploadBatch.Status.VALIDATED if validation_summary["rejectedRows"] == 0 else UploadBatch.Status.REJECTED
            batch.completed_at = timezone.now()
            batch.save(update_fields=["validation_summary", "valid_rows", "rejected_rows", "status", "completed_at", "updated_at"])
        return batch

    @classmethod
    def ingest_multi(cls, batch: UploadBatch, sources):
        """Multi-file upload: sources is a list of (Path, file_label) tuples -- file_label is
        the display filename ONLY, not a unique key (two uploaded files can share a name).
        Every file is parsed independently, then merged into one combined objects dict
        (same-named sheets/objects across files are concatenated, not overwritten) and
        persisted/validated ONCE -- _persist_parsed() deletes-then-recreates a batch's staged
        rows, so calling it once per file would wipe out the previous file's rows. Row ranges
        are tracked per (object_name, file_index) -- indexed by position in `sources`, since
        file_label alone can't distinguish two same-named files -- so the per-file breakdown
        can be reconstructed afterwards from the single persisted StagedRecord set. Returns
        (validation_summary, files_payload, rejections)."""
        CanonicalRegistryBootstrap.run()
        merged_objects = {}
        row_ranges = defaultdict(list)  # object_name -> [(start, end, file_index), ...], 0-based/exclusive-end
        for file_index, (source, _file_label) in enumerate(sources):
            parsed = cls._parse_source(source)
            for object_name, records in parsed["objects"].items():
                existing = merged_objects.setdefault(object_name, [])
                start = len(existing)
                existing.extend(records)
                row_ranges[object_name].append((start, len(existing), file_index))

        with transaction.atomic():
            batch.status = UploadBatch.Status.VALIDATING
            batch.started_at = batch.started_at or timezone.now()
            batch.metadata = {**(batch.metadata or {}), "sourcePaths": [str(s) for s, _ in sources], "ingestionMode": "multi"}
            batch.save(update_fields=["status", "started_at", "metadata", "updated_at"])
            cls._persist_parsed(batch, {"mode": "multi", "objects": merged_objects})
            validator = GenericValidationService(batch)
            validation_summary = validator.validate()
            batch.validation_summary = validation_summary
            batch.valid_rows = validation_summary["validRows"]
            batch.rejected_rows = validation_summary["rejectedRows"]
            batch.status = UploadBatch.Status.VALIDATED if validation_summary["rejectedRows"] == 0 else UploadBatch.Status.REJECTED
            batch.completed_at = timezone.now()
            batch.save(update_fields=["validation_summary", "valid_rows", "rejected_rows", "status", "completed_at", "updated_at"])

        file_stats = {i: {"sheets": set(), "rows": 0, "validRows": 0, "rejectedRows": 0} for i in range(len(sources))}
        rejections = []
        for object_name, ranges in row_ranges.items():
            staged_rows = list(StagedRecord.objects.filter(batch=batch, sheet__sheet_name=object_name).order_by("row_number"))
            for start, end, file_index in ranges:
                chunk = staged_rows[start:end]
                file_label = sources[file_index][1]
                file_stats[file_index]["sheets"].add(object_name)
                file_stats[file_index]["rows"] += len(chunk)
                for row in chunk:
                    if row.status == StagedRecord.Status.VALID:
                        file_stats[file_index]["validRows"] += 1
                    else:
                        file_stats[file_index]["rejectedRows"] += 1
                        if row.status == StagedRecord.Status.INVALID and len(rejections) < 20:
                            reason = "; ".join(e.get("message", "") for e in (row.validation_errors or [])) or "validation failed"
                            rejections.append({"file": file_label, "row": row.row_number, "reason": reason[:300]})
        files_payload = [
            {"name": sources[i][1], "sheets": len(stats["sheets"]), "rows": stats["rows"], "validRows": stats["validRows"], "rejectedRows": stats["rejectedRows"]}
            for i, stats in file_stats.items()
        ]
        return validation_summary, files_payload, rejections

    @classmethod
    def _resolve_source(cls, batch):
        if batch.uploaded_file:
            return Path(batch.uploaded_file.path)
        source_path = (batch.metadata or {}).get("sourcePath")
        if source_path:
            return Path(source_path)
        raise IngestionError("No upload file or source path supplied.")

    @classmethod
    def _parse_source(cls, source: Path):
        suffix = source.suffix.lower()
        if suffix in {".xlsx", ".xlsm", ".xls"}:
            return cls._parse_excel(source)
        if suffix == ".csv":
            return cls._parse_csv(source)
        if suffix == ".zip":
            return cls._parse_zip(source)
        raise IngestionError(f"Unsupported upload type: {suffix}")

    @classmethod
    def _parse_excel(cls, source):
        xl = pd.ExcelFile(source)
        sheets = {}
        for sheet_name in xl.sheet_names:
            df = pd.read_excel(source, sheet_name=sheet_name)
            sheets[sheet_name] = cls._frame_to_records(df)
        return {"mode": "excel", "objects": sheets}

    @classmethod
    def _parse_csv(cls, source):
        df = pd.read_csv(source)
        return {"mode": "csv", "objects": {source.stem: cls._frame_to_records(df)}}

    @classmethod
    def _parse_zip(cls, source):
        objects = {}
        with zipfile.ZipFile(source) as zf:
            for name in zf.namelist():
                if name.endswith("/"):
                    continue
                if name.lower().endswith(".csv"):
                    with zf.open(name) as handle:
                        df = pd.read_csv(handle)
                    objects[Path(name).stem] = cls._frame_to_records(df)
                elif name.lower().endswith(".json"):
                    with zf.open(name) as handle:
                        payload = json.loads(handle.read().decode("utf-8"))
                    if isinstance(payload, list):
                        objects[Path(name).stem] = [cls._json_safe(row) for row in payload]
        return {"mode": "zip", "objects": objects}

    @classmethod
    def _frame_to_records(cls, df):
        df = df.where(pd.notnull(df), None)
        return [cls._json_safe(record) for record in df.to_dict(orient="records")]

    @classmethod
    def _json_safe(cls, value):
        if isinstance(value, dict):
            return {str(k): cls._json_safe(v) for k, v in value.items()}
        if isinstance(value, list):
            return [cls._json_safe(v) for v in value]
        if isinstance(value, pd.Timestamp):
            return value.isoformat()
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, Decimal):
            return float(value)
        if pd.isna(value):
            return None
        return value

    @classmethod
    def _persist_parsed(cls, batch, parsed):
        UploadSheet.objects.filter(batch=batch).delete()
        StagedRecord.objects.filter(batch=batch).delete()
        objects = parsed["objects"]
        sheets_received = 0
        rows_received = 0
        for object_name, records in objects.items():
            sheets_received += 1
            rows_received += len(records)
            source_object = cls._resolve_source_object(batch.source_system, object_name)
            schema = cls._infer_schema(records)
            sheet = UploadSheet.objects.create(
                batch=batch,
                sheet_name=object_name,
                row_count=len(records),
                valid_row_count=0,
                rejected_row_count=0,
                status=UploadSheet.Status.RECEIVED,
                schema_snapshot=schema,
            )
            staged = []
            for idx, payload in enumerate(records, start=1):
                external_row_id = str(payload.get("id") or payload.get("code") or payload.get("claim_code") or idx)
                staged.append(StagedRecord(
                    batch=batch,
                    sheet=sheet,
                    source_object=source_object,
                    row_number=idx,
                    external_row_id=external_row_id,
                    payload=payload,
                    status=StagedRecord.Status.PENDING,
                ))
            StagedRecord.objects.bulk_create(staged, batch_size=1000)
        batch.sheets_received = sheets_received
        batch.rows_received = rows_received
        batch.save(update_fields=["sheets_received", "rows_received", "updated_at"])

    @classmethod
    def _resolve_source_object(cls, source_system, object_name):
        if not source_system:
            source_system, _ = SourceSystem.objects.get_or_create(
                code="auto_upload",
                defaults={"name": "Auto Upload", "source_type": SourceSystem.SourceType.EXCEL, "description": "Auto-registered upload source."},
            )
        code = slugify(object_name).replace("-", "_")
        return SourceObject.objects.get_or_create(
            source_system=source_system,
            code=code,
            defaults={"name": object_name, "object_type": SourceObject.ObjectType.SHEET, "business_grain": f"one row per {code}"},
        )[0]

    @staticmethod
    def _infer_schema(records):
        if not records:
            return {"columns": {}, "rowCount": 0}
        samples = records[:25]
        cols = defaultdict(Counter)
        for row in samples:
            for key, value in row.items():
                cols[str(key)][GenericValidationService.infer_type(value)] += 1
        return {"columns": {k: dict(v) for k, v in cols.items()}, "rowCount": len(records)}


class GenericValidationService:
    def __init__(self, batch: UploadBatch):
        self.batch = batch

    @staticmethod
    def normalize(name):
        return slugify(str(name)).replace("-", "_")

    @staticmethod
    def infer_type(value):
        if value is None or value == "":
            return "null"
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, int):
            return "integer"
        if isinstance(value, float):
            return "decimal"
        if isinstance(value, (datetime, date)):
            return "datetime"
        return "text"

    def validate(self):
        summary = {"objects": {}, "validRows": 0, "rejectedRows": 0, "mappedObjects": {}}
        for source_object in SourceObject.objects.filter(id__in=self.batch.staged_records.exclude(source_object=None).values_list("source_object_id", flat=True).distinct()):
            entity = self._resolve_target_entity(source_object)
            mappings = self._ensure_mappings(source_object, entity)
            object_valid = 0
            object_rejected = 0
            for record in StagedRecord.objects.filter(batch=self.batch, source_object=source_object).select_related("sheet"):
                errors = []
                if not entity:
                    errors.append({"code": "NO_ENTITY", "message": f"No target canonical entity could be resolved for source object {source_object.code}."})
                for mapping in mappings:
                    if mapping.is_required and self._empty(record.payload.get(mapping.source_field_name)):
                        errors.append({"code": "REQUIRED", "field": mapping.source_field_name, "message": "Required field missing."})
                    if not self._empty(record.payload.get(mapping.source_field_name)):
                        converted, error = self._validate_value(record.payload.get(mapping.source_field_name), mapping.canonical_field)
                        if error:
                            errors.append(error)
                if errors:
                    record.status = StagedRecord.Status.INVALID
                    record.validation_errors = errors
                    object_rejected += 1
                else:
                    record.status = StagedRecord.Status.VALID
                    record.validation_errors = []
                    object_valid += 1
                record.save(update_fields=["status", "validation_errors", "updated_at"])
            sheet = UploadSheet.objects.filter(batch=self.batch, sheet_name=source_object.name).first() or UploadSheet.objects.filter(batch=self.batch, sheet_name=source_object.code).first()
            if sheet:
                sheet.valid_row_count = object_valid
                sheet.rejected_row_count = object_rejected
                sheet.status = UploadSheet.Status.VALIDATED if object_rejected == 0 else UploadSheet.Status.REJECTED
                sheet.save(update_fields=["valid_row_count", "rejected_row_count", "status", "updated_at"])
            summary["objects"][source_object.code] = {"valid": object_valid, "rejected": object_rejected}
            summary["mappedObjects"][source_object.code] = entity.code if entity else None
            summary["validRows"] += object_valid
            summary["rejectedRows"] += object_rejected
        return summary

    def _resolve_target_entity(self, source_object):
        normalized = self.normalize(source_object.code)
        entity_code = ENTITY_ALIASES.get(normalized, normalized)
        entity = CanonicalEntityDefinition.objects.filter(code=entity_code).first()
        if entity:
            return entity
        payload_keys = Counter()
        for record in StagedRecord.objects.filter(batch=self.batch, source_object=source_object)[:25]:
            payload_keys.update(self.normalize(k) for k in record.payload.keys())
        best = None
        best_score = -1
        for candidate in CanonicalEntityDefinition.objects.all():
            aliases = {self.normalize(candidate.code), self.normalize(candidate.name)}
            candidate_fields = set(self.normalize(f.code) for f in candidate.fields.all())
            score = len(candidate_fields.intersection(payload_keys)) + len(aliases.intersection(payload_keys))
            if score > best_score:
                best = candidate
                best_score = score
        return best

    def _ensure_mappings(self, source_object, entity):
        existing = list(SourceFieldMapping.objects.filter(source_object=source_object).select_related("canonical_field", "canonical_entity"))
        if existing:
            return existing
        if not entity:
            return []
        fields = list(entity.fields.all())
        field_lookup = {}
        for field in fields:
            aliases = {self.normalize(field.code), self.normalize(field.name)}
            aliases.update(self.normalize(a) for a in field.json_schema.get("aliases", []))
            for alias in aliases:
                field_lookup[alias] = field
        sample = StagedRecord.objects.filter(batch=self.batch, source_object=source_object).first()
        created = []
        if not sample:
            return []
        for source_field in sample.payload.keys():
            normalized = self.normalize(source_field)
            field = field_lookup.get(normalized)
            if not field:
                for alias, candidate in field_lookup.items():
                    if alias == normalized or alias.endswith(normalized) or normalized.endswith(alias):
                        field = candidate
                        break
            if field:
                created.append(SourceFieldMapping.objects.create(
                    source_object=source_object,
                    source_field_name=source_field,
                    canonical_entity=entity,
                    canonical_field=field,
                    mapping_type=SourceFieldMapping.MappingType.DIRECT,
                    is_required=field.is_business_key or field.is_primary_key,
                ))
        return created

    def _validate_value(self, value, canonical_field):
        try:
            self._coerce_value(value, canonical_field)
            return True, None
        except Exception as exc:
            return False, {"code": "TYPE", "field": canonical_field.code, "message": str(exc)}

    def _coerce_value(self, value, canonical_field):
        if self._empty(value):
            return None
        dtype = canonical_field.data_type
        if dtype == CanonicalFieldDefinition.DataType.INTEGER:
            return int(float(value))
        if dtype == CanonicalFieldDefinition.DataType.DECIMAL:
            return Decimal(str(value))
        if dtype == CanonicalFieldDefinition.DataType.DATE:
            return pd.to_datetime(value).date()
        if dtype == CanonicalFieldDefinition.DataType.DATETIME:
            return pd.to_datetime(value).to_pydatetime()
        if dtype == CanonicalFieldDefinition.DataType.BOOLEAN:
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in {"1", "true", "yes", "y", "booked", "completed", "attended"}
        if dtype == CanonicalFieldDefinition.DataType.JSON and isinstance(value, str):
            return json.loads(value)
        return str(value)

    @staticmethod
    def _empty(value):
        return value in {None, "", "nan", "NaN"}


class GenericMappingExecutor:
    def __init__(self, batch: UploadBatch):
        self.batch = batch

    def execute(self):
        mapping_run = MappingRun.objects.create(batch=self.batch, status=MappingRun.Status.RUNNING, started_at=timezone.now())
        mapped_records = 0
        rejected_records = 0
        with transaction.atomic():
            validation_service = GenericValidationService(self.batch)
            source_objects = list(SourceObject.objects.filter(id__in=self.batch.staged_records.exclude(source_object=None).values_list("source_object_id", flat=True).distinct()))
            entity_by_source_object = {obj.id: validation_service._resolve_target_entity(obj) for obj in source_objects}
            source_objects.sort(key=lambda obj: ENTITY_LOAD_ORDER.index(entity_by_source_object[obj.id].code) if entity_by_source_object[obj.id] and entity_by_source_object[obj.id].code in ENTITY_LOAD_ORDER else len(ENTITY_LOAD_ORDER))
            for source_object in source_objects:
                entity = entity_by_source_object[source_object.id]
                model = ENTITY_MODEL_REGISTRY.get(entity.code) if entity else None
                mappings = list(SourceFieldMapping.objects.filter(source_object=source_object, canonical_entity=entity).select_related("canonical_field")) if entity else []
                seen_business_keys = set()
                for record in StagedRecord.objects.filter(batch=self.batch, source_object=source_object, status=StagedRecord.Status.VALID):
                    if not model:
                        record.status = StagedRecord.Status.INVALID
                        record.validation_errors = [{"code": "NO_MODEL", "message": f"No Django model registered for canonical entity {entity.code if entity else 'unknown'}."}]
                        record.save(update_fields=["status", "validation_errors", "updated_at"])
                        rejected_records += 1
                        continue
                    try:
                        # Savepoint per row: a bad row (e.g. an unresolved non-nullable FK)
                        # rolls back only its own insert, not every already-mapped record in the batch.
                        with transaction.atomic():
                            mapped_payload = self._build_model_payload(model, mappings, record.payload)
                            unique_field = self._resolve_unique_field(model, mapped_payload)
                            business_key = str(mapped_payload[unique_field]) if unique_field else None
                            existing_instance = model.objects.filter(**{unique_field: mapped_payload[unique_field]}).first() if unique_field else None
                            instance = self._upsert_model(model, mapped_payload, unique_field=unique_field)
                            CanonicalLineageRecord.objects.create(
                                batch=self.batch,
                                staged_record=record,
                                canonical_entity=entity,
                                canonical_record_pk=str(instance.pk),
                                lineage_type=CanonicalLineageRecord.LineageType.DIRECT,
                                evidence_payload={"sourceObject": source_object.code, "mappedPayload": self._json_safe(mapped_payload)},
                            )
                            if business_key is not None:
                                seen_business_keys.add(business_key)
                                ChangeDetectionService.process_row(
                                    canonical_entity=entity,
                                    business_key=business_key,
                                    mapped_payload=mapped_payload,
                                    existing_instance=existing_instance,
                                    canonical_record_pk=str(instance.pk),
                                    staged_record=record,
                                    upload_batch=self.batch,
                                )
                    except Exception as exc:
                        record.status = StagedRecord.Status.INVALID
                        record.validation_errors = [{"code": "LOAD_FAILED", "message": str(exc)}]
                        record.save(update_fields=["status", "validation_errors", "updated_at"])
                        rejected_records += 1
                        continue
                    record.status = StagedRecord.Status.LOADED
                    record.save(update_fields=["status", "updated_at"])
                    mapped_records += 1
                if entity is not None:
                    ChangeDetectionService.detect_deletes(self.batch, entity, seen_business_keys)
            self.batch.status = UploadBatch.Status.LOADED
            self.batch.save(update_fields=["status", "updated_at"])
            mapping_run.status = MappingRun.Status.COMPLETED
            mapping_run.mapped_records = mapped_records
            mapping_run.rejected_records = rejected_records
            mapping_run.summary = {"mapped": mapped_records, "rejected": rejected_records}
            mapping_run.completed_at = timezone.now()
            mapping_run.save(update_fields=["status", "mapped_records", "rejected_records", "summary", "completed_at", "updated_at"])
        return mapping_run

    def _build_model_payload(self, model, mappings, source_payload):
        payload = {}
        for mapping in mappings:
            field = model._meta.get_field(mapping.canonical_field.code)
            raw_value = source_payload.get(mapping.source_field_name)
            value = self._apply_mapping(mapping, raw_value, source_payload)
            if value is None and field.null:
                payload[field.name] = None
                continue
            payload[field.name] = self._resolve_model_value(field, value)
        if "name" in [f.name for f in model._meta.fields] and not payload.get("name"):
            for candidate in ["doctor_name", "facility_name", "department_name", "specialty_name", "payer_name", "name"]:
                if source_payload.get(candidate):
                    payload["name"] = source_payload[candidate]
                    break
        return payload

    def _apply_mapping(self, mapping, raw_value, row):
        if mapping.mapping_type == SourceFieldMapping.MappingType.CONSTANT:
            return mapping.default_value
        if mapping.mapping_type == SourceFieldMapping.MappingType.DERIVED and mapping.transform_dsl:
            op = mapping.transform_dsl.get("op")
            if op == "coalesce":
                for field_name in mapping.transform_dsl.get("fields", []):
                    if row.get(field_name) not in {None, ""}:
                        raw_value = row.get(field_name)
                        break
            elif op == "concat":
                sep = mapping.transform_dsl.get("sep", "-")
                return sep.join(str(row.get(name, "")) for name in mapping.transform_dsl.get("fields", []))
        return raw_value if raw_value not in {"", "nan", "NaN"} else None

    def _resolve_model_value(self, field, value):
        if value is None:
            return None
        if isinstance(field, models.ForeignKey):
            model = field.remote_field.model
            for lookup in COMMON_FK_LOOKUP_FIELDS:
                if not self._field_exists(model, lookup):
                    continue
                instance = model.objects.filter(**{lookup: str(value)}).first()
                if instance:
                    return instance
            return None
        if isinstance(field, models.DecimalField):
            try:
                return Decimal(str(value))
            except InvalidOperation:
                return Decimal("0")
        if isinstance(field, models.IntegerField):
            return int(float(value))
        if isinstance(field, models.BooleanField):
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in {"1", "true", "yes", "y", "booked", "completed", "attended"}
        if isinstance(field, models.DateField) and not isinstance(field, models.DateTimeField):
            return pd.to_datetime(value).date() if value else None
        if isinstance(field, models.DateTimeField):
            if not value:
                return None
            dt = pd.to_datetime(value).to_pydatetime()
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt, ZoneInfo("Asia/Kolkata"))
            else:
                dt = dt.astimezone(ZoneInfo("Asia/Kolkata"))
            return dt
        if isinstance(field, models.JSONField):
            return value if isinstance(value, (dict, list)) else {"value": value}
        return value

    def _resolve_unique_field(self, model, payload):
        for candidate in COMMON_UNIQUE_FIELDS:
            if self._field_exists(model, candidate) and payload.get(candidate):
                return candidate
        uniques = [f for f in model._meta.fields if getattr(f, "unique", False) and f.name != "id"]
        if uniques and payload.get(uniques[0].name):
            return uniques[0].name
        return None

    def _upsert_model(self, model, payload, unique_field=None):
        if unique_field is None:
            unique_field = self._resolve_unique_field(model, payload)
        if unique_field:
            instance, _ = model.objects.update_or_create(defaults=payload, **{unique_field: payload[unique_field]})
            return instance
        return model.objects.create(**payload)

    @staticmethod
    def _field_exists(model, field_name):
        try:
            model._meta.get_field(field_name)
            return True
        except Exception:
            return False

    @staticmethod
    def _json_safe(payload):
        result = {}
        for key, value in payload.items():
            if isinstance(value, models.Model):
                result[key] = str(value.pk)
            elif isinstance(value, (datetime, date)):
                result[key] = value.isoformat()
            elif isinstance(value, Decimal):
                result[key] = float(value)
            else:
                result[key] = value
        return result
