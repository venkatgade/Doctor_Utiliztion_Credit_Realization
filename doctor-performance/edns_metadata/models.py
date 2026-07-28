from django.db import models

from edns_core.models import ManagedModel


class SourceSystem(ManagedModel):
    class SourceType(models.TextChoices):
        EXCEL = "excel", "Excel"
        CSV = "csv", "CSV"
        API = "api", "API"
        DATABASE = "database", "Database"

    code = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=255)
    source_type = models.CharField(max_length=20, choices=SourceType.choices)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return self.code


class CanonicalEntityDefinition(ManagedModel):
    class Layer(models.TextChoices):
        FOUNDATION = "foundation", "Foundation"
        REFERENCE = "reference", "Reference"
        TRANSACTION = "transaction", "Transaction"
        EVENT = "event", "Event"
        ANALYTICS = "analytics", "Analytics"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        RETIRED = "retired", "Retired"

    code = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=255)
    layer = models.CharField(max_length=20, choices=Layer.choices)
    description = models.TextField(blank=True)
    business_grain = models.CharField(max_length=255)
    time_field_code = models.CharField(max_length=100, blank=True)
    is_dimension = models.BooleanField(default=False)
    is_fact = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)

    class Meta:
        ordering = ["layer", "code"]

    def __str__(self):
        return self.code


class CanonicalFieldDefinition(ManagedModel):
    class DataType(models.TextChoices):
        TEXT = "text", "Text"
        INTEGER = "integer", "Integer"
        DECIMAL = "decimal", "Decimal"
        DATE = "date", "Date"
        DATETIME = "datetime", "Datetime"
        BOOLEAN = "boolean", "Boolean"
        JSON = "json", "JSON"
        UUID = "uuid", "UUID"

    class PeriodRole(models.TextChoices):
        NONE = "none", "None"
        EVENT = "event", "Event period"
        SERVICE = "service", "Service period"
        SUBMISSION = "submission", "Submission period"
        PAYMENT = "payment", "Payment period"
        COHORT = "cohort", "Cohort period"
        CURRENT_AS_OF = "current_as_of", "Current as-of period"

    entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.CASCADE, related_name="fields")
    code = models.CharField(max_length=100)
    name = models.CharField(max_length=255)
    data_type = models.CharField(max_length=20, choices=DataType.choices)
    role = models.CharField(max_length=100, blank=True)
    period_role = models.CharField(max_length=20, choices=PeriodRole.choices, default=PeriodRole.NONE, blank=True)
    unit = models.CharField(max_length=50, blank=True)
    nullable = models.BooleanField(default=True)
    is_primary_key = models.BooleanField(default=False)
    is_business_key = models.BooleanField(default=False)
    is_required_for_compute = models.BooleanField(default=False)
    description = models.TextField(blank=True)
    json_schema = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["entity__code", "code"]
        unique_together = [("entity", "code")]

    def __str__(self):
        return f"{self.entity.code}.{self.code}"


class EntityRelationship(ManagedModel):
    class RelationshipType(models.TextChoices):
        PARENT_CHILD = "parent_child", "Parent Child"
        LOOKUP = "lookup", "Lookup"
        BRIDGE = "bridge", "Bridge"
        FACT_LINK = "fact_link", "Fact Link"

    class Cardinality(models.TextChoices):
        ONE_TO_ONE = "1:1", "1:1"
        ONE_TO_MANY = "1:n", "1:n"
        MANY_TO_ONE = "n:1", "n:1"
        MANY_TO_MANY = "n:n", "n:n"

    from_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.CASCADE, related_name="outgoing_relationships")
    to_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.CASCADE, related_name="incoming_relationships")
    from_field_code = models.CharField(max_length=100)
    to_field_code = models.CharField(max_length=100)
    relationship_type = models.CharField(max_length=20, choices=RelationshipType.choices)
    cardinality = models.CharField(max_length=5, choices=Cardinality.choices)
    join_type = models.CharField(max_length=20, default="inner")
    is_active = models.BooleanField(default=True)
    is_required = models.BooleanField(default=True)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ["from_entity__code", "to_entity__code"]
        unique_together = [("from_entity", "to_entity", "from_field_code", "to_field_code")]

    def __str__(self):
        return f"{self.from_entity.code}->{self.to_entity.code}"


class SourceObject(ManagedModel):
    class ObjectType(models.TextChoices):
        SHEET = "sheet", "Sheet"
        TABLE = "table", "Table"
        ENDPOINT = "endpoint", "Endpoint"
        FILE = "file", "File"

    source_system = models.ForeignKey(SourceSystem, on_delete=models.CASCADE, related_name="source_objects")
    code = models.CharField(max_length=100)
    name = models.CharField(max_length=255)
    object_type = models.CharField(max_length=20, choices=ObjectType.choices)
    description = models.TextField(blank=True)
    business_grain = models.CharField(max_length=255, blank=True)
    version = models.CharField(max_length=50, blank=True)

    class Meta:
        ordering = ["source_system__code", "code"]
        unique_together = [("source_system", "code")]

    def __str__(self):
        return f"{self.source_system.code}.{self.code}"


class SourceFieldMapping(ManagedModel):
    class MappingType(models.TextChoices):
        DIRECT = "direct", "Direct"
        DERIVED = "derived", "Derived"
        CONSTANT = "constant", "Constant"
        LOOKUP = "lookup", "Lookup"

    source_object = models.ForeignKey(SourceObject, on_delete=models.CASCADE, related_name="field_mappings")
    source_field_name = models.CharField(max_length=255)
    canonical_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.CASCADE)
    canonical_field = models.ForeignKey(CanonicalFieldDefinition, on_delete=models.CASCADE)
    mapping_type = models.CharField(max_length=20, choices=MappingType.choices, default=MappingType.DIRECT)
    transform_dsl = models.JSONField(default=dict, blank=True)
    default_value = models.CharField(max_length=255, blank=True)
    is_required = models.BooleanField(default=False)
    null_policy = models.CharField(max_length=50, default="propagate")

    class Meta:
        ordering = ["source_object__code", "source_field_name"]
        unique_together = [("source_object", "source_field_name")]

    def __str__(self):
        return f"{self.source_object}.{self.source_field_name}"


class MeasureDefinition(ManagedModel):
    class Aggregation(models.TextChoices):
        SUM = "sum", "Sum"
        COUNT = "count", "Count"
        COUNT_DISTINCT = "count_distinct", "Count Distinct"
        AVG = "avg", "Average"
        MIN = "min", "Minimum"
        MAX = "max", "Maximum"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        RETIRED = "retired", "Retired"

    code = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    base_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.PROTECT, related_name="measures")
    value_field = models.ForeignKey(CanonicalFieldDefinition, on_delete=models.PROTECT, related_name="measures", null=True, blank=True)
    aggregation = models.CharField(max_length=20, choices=Aggregation.choices)
    filter_dsl = models.JSONField(default=dict, blank=True)
    unit = models.CharField(max_length=50, blank=True)
    output_data_type = models.CharField(max_length=20, default="decimal")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return self.code


class MeasureVersion(ManagedModel):
    measure = models.ForeignKey(MeasureDefinition, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField()
    expression_dsl = models.JSONField(default=dict)
    null_policy = models.CharField(max_length=50, default="propagate")
    rounding_scale = models.PositiveSmallIntegerField(default=2)
    effective_from = models.DateField(null=True, blank=True)
    effective_to = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["measure__code", "-version"]
        unique_together = [("measure", "version")]

    def __str__(self):
        return f"{self.measure.code}.v{self.version}"


class KpiDefinition(ManagedModel):
    class Direction(models.TextChoices):
        HIGHER_IS_BETTER = "higher", "Higher Is Better"
        LOWER_IS_BETTER = "lower", "Lower Is Better"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        RETIRED = "retired", "Retired"

    code = models.CharField(max_length=100, unique=True)
    name = models.CharField(max_length=255)
    domain = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    unit = models.CharField(max_length=50)
    direction = models.CharField(max_length=20, choices=Direction.choices)
    base_entity = models.ForeignKey(CanonicalEntityDefinition, on_delete=models.PROTECT, related_name="kpis")
    supported_dimensions = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)

    class Meta:
        ordering = ["domain", "code"]

    def __str__(self):
        return self.code


class KpiVersion(ManagedModel):
    kpi = models.ForeignKey(KpiDefinition, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField()
    formula_dsl = models.JSONField(default=dict)
    numerator_measure = models.ForeignKey(MeasureDefinition, on_delete=models.PROTECT, related_name="numerator_kpis", null=True, blank=True)
    denominator_measure = models.ForeignKey(MeasureDefinition, on_delete=models.PROTECT, related_name="denominator_kpis", null=True, blank=True)
    null_policy = models.CharField(max_length=50, default="propagate")
    safe_divide_default = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    rounding_scale = models.PositiveSmallIntegerField(default=2)
    effective_from = models.DateField(null=True, blank=True)
    effective_to = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["kpi__code", "-version"]
        unique_together = [("kpi", "version")]

    def __str__(self):
        return f"{self.kpi.code}.v{self.version}"


class KpiDependency(ManagedModel):
    class DependencyKind(models.TextChoices):
        MEASURE = "measure", "Measure"
        KPI = "kpi", "KPI"

    kpi_version = models.ForeignKey(KpiVersion, on_delete=models.CASCADE, related_name="dependencies")
    dependency_kind = models.CharField(max_length=20, choices=DependencyKind.choices)
    depends_on_measure = models.ForeignKey(MeasureDefinition, on_delete=models.CASCADE, null=True, blank=True, related_name="dependent_kpis")
    depends_on_kpi_version = models.ForeignKey(KpiVersion, on_delete=models.CASCADE, null=True, blank=True, related_name="dependent_versions")

    class Meta:
        ordering = ["kpi_version__kpi__code"]

    def __str__(self):
        return f"{self.kpi_version} dependency"


class OperatingModelGroup(ManagedModel):
    code = models.CharField(max_length=50, unique=True)
    sequence = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=255)
    short_name = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)
    intelligence_focus = models.TextField(blank=True)
    primary_module = models.CharField(max_length=20, blank=True)
    process_count = models.PositiveIntegerField(default=0)
    transaction_volume = models.PositiveIntegerField(default=0)
    breach_pct = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    high_risk_count = models.PositiveIntegerField(default=0)
    value_at_risk_m = models.DecimalField(max_digits=12, decimal_places=3, default=0)

    class Meta:
        ordering = ["sequence", "code"]

    def __str__(self):
        return self.code


class OperatingModelProcess(ManagedModel):
    code = models.CharField(max_length=100, unique=True)
    group = models.ForeignKey(OperatingModelGroup, on_delete=models.CASCADE, related_name="processes")
    sequence = models.PositiveSmallIntegerField(default=0)
    name = models.CharField(max_length=255)
    department_name = models.CharField(max_length=100, blank=True)
    owner_name = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)
    primary_outcome = models.CharField(max_length=255, blank=True)
    transaction_volume = models.PositiveIntegerField(default=0)
    average_cycle_minutes = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    target_cycle_minutes = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    breach_pct = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    high_risk_count = models.PositiveIntegerField(default=0)
    medium_risk_count = models.PositiveIntegerField(default=0)
    value_at_risk_m = models.DecimalField(max_digits=12, decimal_places=3, default=0)

    class Meta:
        ordering = ["group__sequence", "sequence", "name"]
        unique_together = [("group", "name")]

    def __str__(self):
        return self.code
