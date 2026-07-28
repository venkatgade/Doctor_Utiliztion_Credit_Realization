from django.db import models

from edns_core.models import DatasetStampedModel, ManagedModel


class Facility(ManagedModel):
    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return self.code


class Department(ManagedModel):
    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255)
    facility = models.ForeignKey(Facility, on_delete=models.PROTECT, related_name="departments", null=True, blank=True)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return self.code


class Specialty(ManagedModel):
    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return self.code


class Doctor(ManagedModel):
    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255)
    specialty = models.ForeignKey(Specialty, on_delete=models.PROTECT, related_name="doctors", null=True, blank=True)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="doctors", null=True, blank=True)
    facility = models.ForeignKey(Facility, on_delete=models.PROTECT, related_name="doctors", null=True, blank=True)
    active_from = models.DateField(null=True, blank=True)
    active_to = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return self.code


class Payer(ManagedModel):
    class PayerType(models.TextChoices):
        INSURER = "insurer", "Insurer"
        TPA = "tpa", "TPA"
        CORPORATE = "corporate", "Corporate"

    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255)
    payer_type = models.CharField(max_length=20, choices=PayerType.choices, default=PayerType.INSURER)
    approved_credit_limit_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return self.code


class Patient(ManagedModel):
    # patient_identifier (e.g. "PAT0009676") is used as the join key everywhere else in this
    # system (OPConsultation/BillingCharge/Claim all store it as a plain string, not an FK) --
    # this model doesn't change that; it's a real name lookup, backfilled from the original
    # dataset generator's own patient.csv (which carries real generated names keyed by the same
    # patient_id) that was never ingested into any canonical model before now. Only
    # patient_identifier ever made it through ingestion, so every patient-facing card/title in
    # the app showed the raw code instead of a name.
    patient_identifier = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=10, blank=True)
    city = models.CharField(max_length=100, blank=True)
    blood_group = models.CharField(max_length=5, blank=True)
    payer = models.ForeignKey(Payer, on_delete=models.SET_NULL, related_name="patients", null=True, blank=True)

    class Meta:
        ordering = ["patient_identifier"]

    def __str__(self):
        return self.patient_identifier


class CorporateAccount(ManagedModel):
    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255)
    approved_credit_limit_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return self.code


class DoctorContract(ManagedModel, DatasetStampedModel):
    class ContractType(models.TextChoices):
        SALARIED = "salaried", "Salaried"
        VISITING = "visiting", "Visiting"
        REVENUE_SHARE = "revenue_share", "Revenue Share"
        HYBRID = "hybrid", "Hybrid"

    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name="contracts")
    contract_type = models.CharField(max_length=20, choices=ContractType.choices)
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)
    payout_basis = models.CharField(max_length=50, default="realised_revenue")
    fixed_consultation_fee = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    fixed_procedure_fee = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    revenue_share_pct = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    minimum_guarantee_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    rules = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["doctor__code", "-effective_from"]


class DoctorSession(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        PUBLISHED = "published", "Published"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"
        BLOCKED = "blocked", "Blocked"

    session_code = models.CharField(max_length=100, unique=True)
    doctor = models.ForeignKey(Doctor, on_delete=models.PROTECT, related_name="sessions")
    facility = models.ForeignKey(Facility, on_delete=models.PROTECT, related_name="sessions")
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="sessions")
    specialty = models.ForeignKey(Specialty, on_delete=models.PROTECT, related_name="sessions")
    scheduled_date = models.DateField()
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    planned_start_at = models.DateTimeField(null=True, blank=True)
    planned_end_at = models.DateTimeField(null=True, blank=True)
    actual_start_at = models.DateTimeField(null=True, blank=True)
    actual_end_at = models.DateTimeField(null=True, blank=True)
    published_minutes = models.PositiveIntegerField(default=0)
    blocked_minutes = models.PositiveIntegerField(default=0)
    location_code = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PUBLISHED)

    class Meta:
        ordering = ["scheduled_date", "session_code"]


class AppointmentSlot(ManagedModel, DatasetStampedModel):
    class BookingStatus(models.TextChoices):
        OPEN = "open", "Open"
        BOOKED = "booked", "Booked"
        COMPLETED = "completed", "Completed"
        NO_SHOW = "no_show", "No Show"
        CANCELLED = "cancelled", "Cancelled"

    slot_code = models.CharField(max_length=100, unique=True)
    session = models.ForeignKey(DoctorSession, on_delete=models.CASCADE, related_name="slots")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    duration_minutes = models.PositiveIntegerField(default=0)
    is_bookable = models.BooleanField(default=True)
    is_blocked = models.BooleanField(default=False)
    patient_identifier = models.CharField(max_length=100, blank=True)
    booking_status = models.CharField(max_length=20, choices=BookingStatus.choices, default=BookingStatus.OPEN)

    class Meta:
        ordering = ["starts_at", "slot_code"]


class OPConsultation(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"
        NO_SHOW = "no_show", "No Show"

    consultation_code = models.CharField(max_length=100, unique=True)
    doctor = models.ForeignKey(Doctor, on_delete=models.PROTECT, related_name="consultations")
    session = models.ForeignKey(DoctorSession, on_delete=models.PROTECT, related_name="consultations")
    slot = models.ForeignKey(AppointmentSlot, on_delete=models.PROTECT, related_name="consultations", null=True, blank=True)
    occurred_at = models.DateTimeField()
    patient_identifier = models.CharField(max_length=100)
    checked_in_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    queue_wait_minutes = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.COMPLETED)

    class Meta:
        ordering = ["occurred_at", "consultation_code"]


class BillingCharge(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        CAPTURED = "captured", "Captured"
        BILLED = "billed", "Billed"
        REVERSED = "reversed", "Reversed"

    class EncounterClass(models.TextChoices):
        OPD = "opd", "Outpatient"
        IP = "ip", "Inpatient"
        OT = "ot", "Theatre"
        DAYCARE = "daycare", "Daycare"

    charge_code = models.CharField(max_length=100, unique=True)
    consultation = models.ForeignKey(OPConsultation, on_delete=models.PROTECT, related_name="charges", null=True, blank=True)
    # Inpatient and theatre revenue has no OPConsultation to hang off, so the encounter it belongs
    # to is carried here instead. Without these the dataset could only ever express OPD ancillary
    # revenue -- three service codes at ~Rs 800 each -- and a 300-bed hospital billed Rs 18 Cr a
    # year. encounter_reference groups every line of one admission (bed-days, ICU, theatre,
    # implant, pharmacy, professional fees) so an admission can be totalled and claimed as one bill.
    encounter_class = models.CharField(max_length=20, choices=EncounterClass.choices, default=EncounterClass.OPD, db_index=True)
    encounter_reference = models.CharField(max_length=100, blank=True, default="", db_index=True)
    procedure_case = models.ForeignKey("ProcedureCase", on_delete=models.PROTECT, related_name="charges", null=True, blank=True)
    doctor = models.ForeignKey(Doctor, on_delete=models.PROTECT, related_name="charges")
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="charges")
    payer = models.ForeignKey(Payer, on_delete=models.PROTECT, related_name="charges", null=True, blank=True)
    corporate_account = models.ForeignKey(CorporateAccount, on_delete=models.PROTECT, related_name="charges", null=True, blank=True)
    service_code = models.CharField(max_length=100)
    gross_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    discount_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    package_adjustment_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    net_billable_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    patient_responsibility_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    payer_responsibility_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    # Indexed: every reporting query and every rebuild step filters charges by capture date, and at
    # ~2M rows an unindexed scan per day of a 755-day rebuild dominated the runtime.
    charge_captured_at = models.DateTimeField(db_index=True)
    billed_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.CAPTURED)

    class Meta:
        ordering = ["charge_captured_at", "charge_code"]


class OTSession(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    session_code = models.CharField(max_length=100, unique=True)
    room_code = models.CharField(max_length=100)
    specialty = models.ForeignKey(Specialty, on_delete=models.PROTECT, related_name="ot_sessions", null=True, blank=True)
    staffed_start_at = models.DateTimeField()
    staffed_end_at = models.DateTimeField()
    staffed_minutes = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SCHEDULED)

    class Meta:
        ordering = ["staffed_start_at", "session_code"]


class ProcedureCase(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    case_code = models.CharField(max_length=100, unique=True)
    ot_session = models.ForeignKey(OTSession, on_delete=models.PROTECT, related_name="cases")
    room_code = models.CharField(max_length=100)
    procedure_group = models.CharField(max_length=100, blank=True)
    surgeon = models.ForeignKey(Doctor, on_delete=models.PROTECT, related_name="procedure_cases", null=True, blank=True)
    planned_start_at = models.DateTimeField(null=True, blank=True)
    planned_end_at = models.DateTimeField(null=True, blank=True)
    actual_start_at = models.DateTimeField(null=True, blank=True)
    actual_end_at = models.DateTimeField(null=True, blank=True)
    planned_minutes = models.PositiveIntegerField(default=0)
    actual_minutes = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SCHEDULED)

    class Meta:
        ordering = ["planned_start_at", "case_code"]


class CreditAccount(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        ON_HOLD = "on_hold", "On Hold"
        CLOSED = "closed", "Closed"

    account_code = models.CharField(max_length=100, unique=True)
    payer = models.ForeignKey(Payer, on_delete=models.PROTECT, related_name="credit_accounts", null=True, blank=True)
    corporate_account = models.ForeignKey(CorporateAccount, on_delete=models.PROTECT, related_name="credit_accounts", null=True, blank=True)
    facility = models.ForeignKey(Facility, on_delete=models.PROTECT, related_name="credit_accounts", null=True, blank=True)
    approved_limit_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    active_from = models.DateField(null=True, blank=True)
    active_to = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)

    class Meta:
        ordering = ["account_code"]


class Claim(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        PREPARED = "prepared", "Prepared"
        SUBMITTED = "submitted", "Submitted"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"
        QUERIED = "queried", "Queried"
        APPROVED = "approved", "Approved"
        PARTIALLY_PAID = "partially_paid", "Partially Paid"
        PAID = "paid", "Paid"
        DENIED = "denied", "Denied"

    claim_code = models.CharField(max_length=100, unique=True)
    charge = models.ForeignKey(BillingCharge, on_delete=models.PROTECT, related_name="claims", null=True, blank=True)
    payer = models.ForeignKey(Payer, on_delete=models.PROTECT, related_name="claims")
    doctor = models.ForeignKey(Doctor, on_delete=models.PROTECT, related_name="claims", null=True, blank=True)
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="claims", null=True, blank=True)
    service_date = models.DateField()
    submitted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    due_date = models.DateField(null=True, blank=True)
    billed_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    submitted_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    approved_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    paid_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    denied_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    # Contractual disallowance: submitted minus approved on a claim the payer DID accept -- tariff
    # reductions, non-payable line items, package capping. Distinct from denied_amount, which is
    # value the payer refused outright (status=denied).
    #
    # Added because the two were conflated: the residual was being written into denied_amount on
    # every partially-paid claim, so 89.8% of claims looked denied against a true denial rate of
    # 1.45%, and denial leakage read 19.30% when the real figure is 7.80%. Disallowance is a
    # negotiated-tariff conversation; denial is an appeals conversation. They are not the same
    # problem and cannot share a field.
    disallowed_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    short_paid_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    outstanding_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PREPARED)

    class Meta:
        ordering = ["service_date", "claim_code"]


class ClaimStatusEvent(ManagedModel, DatasetStampedModel):
    claim = models.ForeignKey(Claim, on_delete=models.CASCADE, related_name="status_events")
    status_code = models.CharField(max_length=50)
    event_at = models.DateTimeField()
    reason_code = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["event_at", "claim__claim_code"]


class Payment(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        RECEIVED = "received", "Received"
        POSTED = "posted", "Posted"
        REVERSED = "reversed", "Reversed"

    payment_code = models.CharField(max_length=100, unique=True)
    payer = models.ForeignKey(Payer, on_delete=models.PROTECT, related_name="payments", null=True, blank=True)
    received_at = models.DateTimeField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    reference_number = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RECEIVED)

    class Meta:
        ordering = ["received_at", "payment_code"]


class PaymentAllocation(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        ALLOCATED = "allocated", "Allocated"
        PARTIAL = "partial", "Partial"
        UNALLOCATED = "unallocated", "Unallocated"

    allocation_code = models.CharField(max_length=100, unique=True)
    payment = models.ForeignKey(Payment, on_delete=models.CASCADE, related_name="payment_allocations")
    claim = models.ForeignKey(Claim, on_delete=models.CASCADE, related_name="payment_allocations")
    invoice_reference = models.CharField(max_length=100, blank=True)
    allocated_amount = models.DecimalField(max_digits=18, decimal_places=2)
    allocated_at = models.DateTimeField()
    allocation_status = models.CharField(max_length=20, choices=Status.choices, default=Status.ALLOCATED)

    class Meta:
        ordering = ["allocated_at", "allocation_code"]
        unique_together = [("payment", "claim", "allocated_at")]


class RemittanceAllocation(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        ALLOCATED = "allocated", "Allocated"
        PARTIAL = "partial", "Partial"
        UNALLOCATED = "unallocated", "Unallocated"

    payment = models.ForeignKey(Payment, on_delete=models.CASCADE, related_name="allocations")
    claim = models.ForeignKey(Claim, on_delete=models.CASCADE, related_name="allocations")
    allocated_amount = models.DecimalField(max_digits=18, decimal_places=2)
    allocated_at = models.DateTimeField()
    allocation_status = models.CharField(max_length=20, choices=Status.choices, default=Status.ALLOCATED)

    class Meta:
        ordering = ["allocated_at", "payment__payment_code"]
        unique_together = [("payment", "claim", "allocated_at")]


class DoctorPayout(ManagedModel, DatasetStampedModel):
    class Status(models.TextChoices):
        CALCULATED = "calculated", "Calculated"
        VALIDATED = "validated", "Validated"
        APPROVED = "approved", "Approved"
        PAID = "paid", "Paid"
        REJECTED = "rejected", "Rejected"

    payout_code = models.CharField(max_length=100, unique=True)
    doctor = models.ForeignKey(Doctor, on_delete=models.PROTECT, related_name="payouts")
    period_start = models.DateField()
    calculated_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    validated_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    approved_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    validated_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.CALCULATED)

    class Meta:
        ordering = ["-period_start", "doctor__code"]
