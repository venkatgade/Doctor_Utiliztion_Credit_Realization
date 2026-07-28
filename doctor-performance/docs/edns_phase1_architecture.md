# EDNS 360 Platform Foundation

## Proposed Django app structure

- `doctor_performance`: placeholder UI shell and landing page.
- `edns_core`: shared abstract models and common persistence primitives.
- `edns_metadata`: canonical entity registry, field registry, source mappings, measure definitions, KPI definitions, and dependency metadata.
- `edns_ingestion`: upload batches, sheet-level validation state, staged rows, mapping runs, and canonical lineage.
- `edns_canonical`: canonical operational entities for the first two demo modules.
- `edns_engine`: calculation runs, measure/KPI results, evidence, and computation planning.
- `edns_intelligence`: signal definitions, signal occurrences, situations, forecasts, recommendations, and action orchestration records.
- `edns_agents`: agent definitions, skill bindings, agent runs, and generated artifacts.
- `edns_api`: DRF orchestration and projection endpoints.

## PostgreSQL schema direction

- Metadata schema:
  - `source_system`, `source_object`, `source_field_mapping`
  - `canonical_entity_definition`, `canonical_field_definition`, `entity_relationship`
  - `measure_definition`, `measure_version`
  - `kpi_definition`, `kpi_version`, `kpi_dependency`
- Ingestion schema:
  - `upload_batch`, `upload_sheet`, `staged_record`, `mapping_run`, `canonical_lineage_record`
- Canonical demo schema:
  - `facility`, `department`, `specialty`, `doctor`, `doctor_contract`
  - `doctor_session`, `appointment_slot`, `op_consultation`, `billing_charge`
  - `payer`, `corporate_account`, `credit_account`, `claim`, `claim_status_event`, `payment`, `remittance_allocation`
- Analytics schema:
  - `calculation_run`, `measure_result`, `kpi_result`, `kpi_result_evidence`, `rca_finding`
- Intelligence schema:
  - `signal_definition`, `signal_occurrence`
  - `situation_definition`, `situation_occurrence`, `situation_evidence`
  - `forecast_model_definition`, `forecast_run`, `forecast_result`
  - `recommendation_definition`, `recommendation_instance`
  - `action_task`, `action_status_history`
- Agent schema:
  - `agent_definition`, `agent_skill_binding`, `agent_run`, `agent_artifact`

All monetary fields remain in INR base units using `NUMERIC(18,2)` semantics. Presentation-unit conversion belongs in the API projection layer, not persisted facts.

## Core model principles

- Canonical facts never compute directly from upload field names.
- Every measure, KPI, signal, forecast model, recommendation, and agent can be governed through metadata.
- Formula logic is stored as DSL JSON metadata.
- Evidence lineage connects staged upload rows to canonical records and then to KPI, signal, and situation outputs.
- Calculation runs store execution plans and validation flags before computation starts.
- APIs project stored engine outputs; they do not embed business formulas.

## Formula DSL design

- Representation: JSON AST.
- Validation: whitelist operators only.
- Core operators: aggregate, conditional, date/time, rolling window, comparison, correlation, and safe arithmetic.
- Required safeguards:
  - `safe_divide`
  - explicit `null_policy`
  - grain validation before SQL compilation
  - dependency cycle detection

Example:

```json
{
  "operator": "multiply",
  "arguments": [
    {
      "operator": "safe_divide",
      "arguments": [
        {"operator": "sum", "measure": "productive_consultation_minutes"},
        {"operator": "sum", "measure": "available_doctor_minutes"}
      ]
    },
    100
  ]
}
```

## Computation execution flow

1. `UploadBatch` created.
2. Raw rows land in `StagedRecord`.
3. Validation checks schema, datatypes, nullability, grain, duplicates, units, and join safety.
4. `SourceFieldMapping` resolves upload fields to canonical fields.
5. Canonical facts are loaded and linked through `CanonicalLineageRecord`.
6. `CalculationRun` captures the execution plan.
7. Measure dependencies resolve first.
8. KPI dependencies resolve second.
9. Signal detection evaluates deterministic, statistical, drift, and predictive metadata.
10. Situation composition groups related signals with impact and confidence.
11. RCA, forecast, recommendation, action, and agent phases consume persisted results and evidence.
12. API projection reads result tables only.

## Upload-to-canonical mapping flow

1. UI uploads workbook or file bundle to `/api/v1/uploads/operational-data`.
2. Batch metadata is stored in `upload_batch`.
3. Sheet-level metadata is stored in `upload_sheet`.
4. Rows are staged in `staged_record`.
5. `source_field_mapping` metadata determines canonical target fields.
6. Transformation DSL normalizes codes, timestamps, units, and enumerations.
7. Loaders persist canonical records for doctors, sessions, consultations, charges, claims, payments, and allocations.
8. `canonical_lineage_record` preserves row-level evidence for every loaded canonical record.

## Platform phases and placement

- Validation and mapping: `edns_ingestion`
- Canonical loading: `edns_canonical`
- Measures, KPIs, and dependency planning: `edns_engine`
- Signals, situations, RCA, forecast, recommendation, and actions: `edns_intelligence`
- Agent execution and artifacts: `edns_agents`
- API contract projection: `edns_api`

## Current implementation boundary

- Delivered now:
  - modular monolith structure
  - PostgreSQL-ready Django settings
  - metadata registry models
  - canonical demo models
  - ingestion and lineage models
  - calculation run/result models
  - intelligence and agent orchestration models
  - Formula DSL validator and dependency resolver skeleton
  - DRF orchestration/status endpoints
  - computation plan that explicitly includes signals, situations, forecasting, recommendations, actions, and agents
- Next execution phases:
  - workbook parsing and source-profile seeding from the EDNS files
  - SQL compiler for measure and KPI execution
  - signal evaluators and situation composer
  - forecast runners and recommendation ranking
  - agent workflows and full API_SPEC.md projections
