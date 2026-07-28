import uuid

from django.db import models


class UUIDPrimaryKeyModel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class Meta:
        abstract = True


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class ManagedModel(UUIDPrimaryKeyModel, TimeStampedModel):
    created_by = models.CharField(max_length=100, blank=True)
    updated_by = models.CharField(max_length=100, blank=True)

    class Meta:
        abstract = True


class DatasetStampedModel(models.Model):
    dataset_version = models.CharField(max_length=100, blank=True)
    generator_version = models.CharField(max_length=100, blank=True)
    scenario_id = models.CharField(max_length=100, blank=True)
    generation_batch_id = models.CharField(max_length=100, blank=True)

    class Meta:
        abstract = True
