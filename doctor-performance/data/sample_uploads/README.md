# Sample uploads — Doctor Utilisation & Credit Realisation

Verified end-to-end against the live deployment (`http://192.168.1.111:8444`) on 2026-07-19.

## Files

- `claim.csv` — 10 claims for existing payer `PAY001` (Credit Realisation: `GENERIC_REALISATION_PCT`, `GENERIC_OUTSTANDING_PCT`, `GENERIC_NET_REALISATION_AMT`).
- `doctor_utilisation_sample.zip` — `doctor_session.csv` (5 sessions) + `op_consultation.csv` (8 consultations) for existing doctor `DOC0000001` (Doctor Utilisation: `GENERIC_DOCTOR_UTIL_PCT`). Packaged together because a consultation's `session` FK must resolve to a session created in the *same* upload batch — the engine loads `doctor_session` before `op_consultation` automatically (dependency-ordered load).

Filenames are the canonical entity codes (`claim`, `doctor_session`, `op_consultation`) — the upload pipeline resolves the target entity from the object/sheet name directly, no manual `SourceFieldMapping` setup needed. Column headers match canonical field codes directly for the same reason.

Both reference codes (`PAY001`, `DOC0000001`, `F001`, `D002`, `S001`) that already exist in this deployment from the loaded synthetic dataset — swap them for your own if targeting a different environment (they must already exist; both FKs are non-nullable, so unknown codes reject that row rather than crash).

## Usage

```bash
TOKEN=$(curl -s -X POST http://192.168.1.111:8444/api/v1/auth/token \
  -H "Content-Type: application/json" \
  -d '{"username":"<user>","password":"<password>"}' | python3 -c "import sys,json;print(json.load(sys.stdin)['access'])")

# Credit Realisation
UPLOAD_ID=$(curl -s -X POST http://192.168.1.111:8444/api/v1/uploads/operational-data \
  -H "Authorization: Bearer $TOKEN" \
  -F "sourceSystemCode=sample_credit_realisation" \
  -F "file=@claim.csv" | python3 -c "import sys,json;print(json.load(sys.stdin)['uploadId'])")

curl -s -X POST http://192.168.1.111:8444/api/v1/computation-runs \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d "{\"uploadId\":\"$UPLOAD_ID\",\"modules\":[\"module2\"],\"periodStart\":\"2026-06-01\",\"periodEnd\":\"2026-06-30\",\"asOfDate\":\"2026-06-30\",\"mode\":\"incremental\"}"

# Doctor Utilisation
UPLOAD_ID=$(curl -s -X POST http://192.168.1.111:8444/api/v1/uploads/operational-data \
  -H "Authorization: Bearer $TOKEN" \
  -F "sourceSystemCode=sample_doctor_utilisation" \
  -F "file=@doctor_utilisation_sample.zip" | python3 -c "import sys,json;print(json.load(sys.stdin)['uploadId'])")

curl -s -X POST http://192.168.1.111:8444/api/v1/computation-runs \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d "{\"uploadId\":\"$UPLOAD_ID\",\"modules\":[\"module1\"],\"periodStart\":\"2026-06-01\",\"periodEnd\":\"2026-06-30\",\"asOfDate\":\"2026-06-30\",\"mode\":\"incremental\"}"
```

Then `GET /api/v1/computation-runs/{runId}/tasks` to see exactly which measures/KPIs/signals/situations were recomputed and for which scope+period.

## Verified results (this deployment, 2026-07-19)

- `claim.csv`: 10/10 rows valid, 6 measures + 10 KPIs computed, run completed in ~11.5s.
- `doctor_utilisation_sample.zip`: 2 sheets / 13 rows valid, 8 measures + 5 KPIs computed, 66 recalculation tasks all `done`, run completed in ~12.4s.
