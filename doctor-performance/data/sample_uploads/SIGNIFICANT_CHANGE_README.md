# Significant Change UI Upload Pack

This pack is for the **generic upload path** and is intended to create a visibly different UI after recomputation.

## Files
- `significant_ui_upload_bundle.zip` : ready-to-upload ZIP for the UI.
- Source CSVs:
  - `significant_doctor_session.csv`
  - `significant_op_consultation.csv`
  - `significant_billing_charge.csv`
  - `significant_claim.csv`
  - `significant_payment.csv`
  - `significant_remittance_allocation.csv`
- Diagnostics:
  - `significant_change_expected_impact.csv`
  - `significant_change_summary.json`

## Intended impact
- `DOC0000001 / PAY002` : low utilisation, weak collections, high outstanding.
- `DOC0000002 / PAY003` : high utilisation, strong collections, high realised revenue.
- `DOC0000008 / PAY005 + PAY007` : oncology-heavy high-value charges with mixed and stressed cash conversion.

## Totals
- Sessions: 34
- Consultations: 83
- Charges: 83
- Claims: 83
- Payments: 83
- Remittance allocations: 83
- Submitted amount: 4343480.00
- Paid amount: 3180625.40
- Outstanding amount: 1006140.10

## Upload notes
- These files rely on existing master/reference data already present in this environment:
  - Facility `F001`
  - Departments `D002`, `D003`, `D009`
  - Specialties `S001`, `S002`, `S008`
  - Doctors `DOC0000001`, `DOC0000002`, `DOC0000008`
  - Payers `PAY002`, `PAY003`, `PAY005`, `PAY007`
- Upload the ZIP from the UI, then create a computation run.
- Use `mode=full` if you want a full generic rebuild; `mode=incremental` will selectively recompute affected scope/periods.
