from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Sum
from django.utils import timezone

from edns_canonical.models import (
    BillingCharge,
    DoctorContract,
    DoctorPayout,
    OPConsultation,
    ProcedureCase,
    RemittanceAllocation,
)


def month_start(day):
    return day.replace(day=1)


def _active_contracts(period_start, as_of_date):
    contracts = {}
    qs = DoctorContract.objects.select_related('doctor').filter(
        effective_from__lte=as_of_date,
    ).order_by('doctor__code', '-effective_from')
    for contract in qs:
        if contract.effective_to and contract.effective_to < period_start:
            continue
        contracts.setdefault(contract.doctor_id, contract)
    return contracts


def _money_map(qs, key_field):
    out = defaultdict(Decimal)
    for row in qs:
        out[row[key_field]] = Decimal(row['total'] or 0)
    return out


@transaction.atomic
def sync_doctor_payouts_for_as_of(as_of_date, doctor_ids=None):
    period_start = month_start(as_of_date)
    contracts = _active_contracts(period_start, as_of_date)
    if doctor_ids is not None:
        doctor_ids = {str(doctor_id) for doctor_id in doctor_ids}
        contracts = {doctor_id: contract for doctor_id, contract in contracts.items() if str(doctor_id) in doctor_ids}
    existing = {
        payout.doctor_id: payout
        for payout in DoctorPayout.objects.filter(
            period_start=period_start,
            **({'doctor_id__in': contracts.keys()} if contracts else {'doctor_id__in': doctor_ids or []}),
        ).select_related('doctor')
    }
    if not contracts:
        deleted = len(existing)
        changed_doctor_codes = sorted(
            payout.doctor.code
            for payout in existing.values()
            if payout.doctor and payout.doctor.code
        )
        if deleted:
            DoctorPayout.objects.filter(id__in=[payout.id for payout in existing.values()]).delete()
        return {
            'period_start': period_start,
            'updated': 0,
            'created': 0,
            'deleted': deleted,
            'skipped': 0,
            'unchanged': 0,
            'changed_doctor_codes': changed_doctor_codes,
        }

    billed_by_doctor = _money_map(
        BillingCharge.objects.filter(
            doctor_id__in=contracts,
            charge_captured_at__date__gte=period_start,
            charge_captured_at__date__lte=as_of_date,
        )
        .values('doctor_id')
        .annotate(total=Sum('net_billable_amount')),
        'doctor_id',
    )
    realised_by_doctor = _money_map(
        RemittanceAllocation.objects.filter(
            claim__charge__doctor_id__in=contracts,
            allocated_at__date__gte=period_start,
            allocated_at__date__lte=as_of_date,
        )
        .values('claim__charge__doctor_id')
        .annotate(total=Sum('allocated_amount')),
        'claim__charge__doctor_id',
    )
    consults_by_doctor = defaultdict(int)
    for row in OPConsultation.objects.filter(
        doctor_id__in=contracts,
        occurred_at__date__gte=period_start,
        occurred_at__date__lte=as_of_date,
    ).values('doctor_id').annotate(total=Count('id')):
        consults_by_doctor[row['doctor_id']] = int(row['total'] or 0)
    procedures_by_doctor = defaultdict(int)
    for row in ProcedureCase.objects.filter(
        surgeon_id__in=contracts,
        actual_start_at__date__gte=period_start,
        actual_start_at__date__lte=as_of_date,
    ).values('surgeon_id').annotate(total=Count('id')):
        procedures_by_doctor[row['surgeon_id']] = int(row['total'] or 0)

    created = 0
    updated = 0
    deleted = 0
    skipped = 0
    unchanged = 0
    now = timezone.now()
    changed_doctor_codes = set()
    for doctor_id, contract in contracts.items():
        if contract.payout_basis == 'billed_revenue':
            basis_amount = billed_by_doctor.get(doctor_id, Decimal('0'))
        else:
            basis_amount = realised_by_doctor.get(doctor_id, Decimal('0'))
        amount = basis_amount * (Decimal(contract.revenue_share_pct or 0) / Decimal('100'))
        amount += Decimal(contract.fixed_consultation_fee or 0) * consults_by_doctor.get(doctor_id, 0)
        amount += Decimal(contract.fixed_procedure_fee or 0) * procedures_by_doctor.get(doctor_id, 0)
        amount = max(amount, Decimal(contract.minimum_guarantee_amount or 0))
        amount = amount.quantize(Decimal('0.01'))
        existing_payout = existing.get(doctor_id)
        if amount <= 0:
            if existing_payout:
                changed_doctor_codes.add(existing_payout.doctor.code)
                existing_payout.delete()
                deleted += 1
            else:
                skipped += 1
            continue
        desired = {
            'payout_code': f'DPOAUTO-{contract.doctor.code}-{period_start:%Y%m}',
            'calculated_amount': amount,
            'validated_amount': amount,
            'approved_amount': Decimal('0.00'),
            'validated_at': now,
            'approved_at': None,
            'status': DoctorPayout.Status.VALIDATED,
        }
        if existing_payout is None:
            DoctorPayout.objects.create(
                doctor=contract.doctor,
                period_start=period_start,
                **desired,
            )
            created += 1
            changed_doctor_codes.add(contract.doctor.code)
            continue
        if not any(getattr(existing_payout, field_name) != field_value for field_name, field_value in desired.items()):
            unchanged += 1
            skipped += 1
            continue
        for field_name, field_value in desired.items():
            setattr(existing_payout, field_name, field_value)
        existing_payout.save(update_fields=[*desired.keys(), 'updated_at'])
        updated += 1
        changed_doctor_codes.add(contract.doctor.code)
    stale_payout_ids = [payout.id for doctor_id, payout in existing.items() if doctor_id not in contracts]
    if stale_payout_ids:
        changed_doctor_codes.update(
            payout.doctor.code
            for doctor_id, payout in existing.items()
            if doctor_id not in contracts and payout.doctor and payout.doctor.code
        )
        deleted += len(stale_payout_ids)
        DoctorPayout.objects.filter(id__in=stale_payout_ids).delete()
    return {
        'period_start': period_start,
        'updated': updated,
        'created': created,
        'deleted': deleted,
        'skipped': skipped,
        'unchanged': unchanged,
        'changed_doctor_codes': sorted(changed_doctor_codes),
    }
