import hashlib
import json
from datetime import date, datetime
from decimal import Decimal

from django.db import IntegrityError
from django.db.models import Model as DjangoModel

from .models import ChangeRecord, RowHashIndex

EXCLUDED_HASH_FIELDS = {"id", "created_at", "updated_at", "created_by", "updated_by"}


def _normalize_value(value):
    if isinstance(value, dict):
        return {k: _normalize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_value(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, DjangoModel):
        return str(value.pk)
    return value


def stable_hash_payload(payload):
    """sha256 over a recursively-normalized, key-sorted JSON encoding of a mapped canonical
    payload. Deliberately NOT reusing GenericMappingExecutor._json_safe, which only flattens
    top-level values -- nested Decimal/date values inside a JSONField-wrapped column would
    otherwise break a stable hash."""
    normalized = {k: _normalize_value(v) for k, v in payload.items() if k not in EXCLUDED_HASH_FIELDS}
    encoded = json.dumps(normalized, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _diff_fields(existing_instance, mapped_payload):
    changed = []
    for field_name, new_value in mapped_payload.items():
        if field_name in EXCLUDED_HASH_FIELDS:
            continue
        old_value = getattr(existing_instance, field_name, None)
        if _normalize_value(old_value) != _normalize_value(new_value):
            changed.append(field_name)
    return sorted(changed)


def _upsert_row_hash_index(canonical_entity, business_key, new_hash, canonical_record_pk, attempts=3):
    last_error = None
    for _ in range(attempts):
        try:
            obj, created = RowHashIndex.objects.get_or_create(
                canonical_entity=canonical_entity,
                source_record_key=business_key,
                defaults={"current_hash": new_hash, "canonical_record_pk": canonical_record_pk},
            )
            if not created:
                obj.current_hash = new_hash
                obj.canonical_record_pk = canonical_record_pk
                obj.save(update_fields=["current_hash", "canonical_record_pk", "updated_at"])
            return obj
        except IntegrityError as exc:
            last_error = exc
            continue
    raise RuntimeError(f"Failed to upsert RowHashIndex for {canonical_entity}/{business_key} after {attempts} attempts") from last_error


class ChangeDetectionService:
    @staticmethod
    def process_row(*, canonical_entity, business_key, mapped_payload, existing_instance, canonical_record_pk, staged_record, upload_batch):
        new_hash = stable_hash_payload(mapped_payload)
        row_hash = RowHashIndex.objects.filter(canonical_entity=canonical_entity, source_record_key=business_key).first()
        previous_hash = row_hash.current_hash if row_hash else ""

        if row_hash is None:
            change_type = ChangeRecord.ChangeType.INSERT
            changed_fields = sorted(k for k in mapped_payload if k not in EXCLUDED_HASH_FIELDS)
        elif previous_hash == new_hash:
            change_type = ChangeRecord.ChangeType.UNCHANGED
            changed_fields = []
        else:
            change_type = ChangeRecord.ChangeType.UPDATE
            changed_fields = _diff_fields(existing_instance, mapped_payload) if existing_instance is not None else sorted(k for k in mapped_payload if k not in EXCLUDED_HASH_FIELDS)

        _upsert_row_hash_index(canonical_entity, business_key, new_hash, canonical_record_pk)

        return ChangeRecord.objects.create(
            upload_batch=upload_batch,
            canonical_entity=canonical_entity,
            source_record_key=business_key,
            source_record_hash=new_hash,
            previous_hash=previous_hash,
            change_type=change_type,
            changed_fields=changed_fields,
            canonical_record_pk=canonical_record_pk,
            staged_record=staged_record,
        )

    @staticmethod
    def detect_deletes(upload_batch, canonical_entity, seen_business_keys):
        """Opt-in only: deletes are inferred ONLY when the caller explicitly marks this upload
        as a full reconciliation snapshot for the source object (upload_batch.metadata['reconciliation']
        truthy). Inferring deletes from a partial/additive upload is undecidable without that
        explicit contract, so absent the flag this returns [] and nothing is ever assumed deleted.

        Deliberately does NOT cascade-delete the canonical row or the RowHashIndex entry --
        actual removal of billing/claim data is a separate, human-confirmed operation, out of
        scope here. The RowHashIndex row is left in place so a later re-appearance of this
        business key is correctly detected as an UPDATE, not a fresh INSERT.
        """
        if not upload_batch.metadata.get("reconciliation"):
            return []
        stale = RowHashIndex.objects.filter(canonical_entity=canonical_entity).exclude(source_record_key__in=seen_business_keys)
        records = []
        for row in stale:
            records.append(
                ChangeRecord.objects.create(
                    upload_batch=upload_batch,
                    canonical_entity=canonical_entity,
                    source_record_key=row.source_record_key,
                    source_record_hash="",
                    previous_hash=row.current_hash,
                    change_type=ChangeRecord.ChangeType.DELETE,
                    changed_fields=[],
                    canonical_record_pk=row.canonical_record_pk,
                )
            )
        return records
