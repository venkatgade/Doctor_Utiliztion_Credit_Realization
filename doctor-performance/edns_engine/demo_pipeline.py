import json
import math
import zipfile
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd
from django.db import transaction
from django.db.models import Avg, Q, Sum
from django.utils import timezone
from django.utils.text import slugify

from edns_agents.models import AgentArtifact, AgentDefinition, AgentRun, AgentSkillBinding
from edns_agents.knowledge import LocalKnowledgeAgentService
from edns_agents.orchestration import AgentOrchestratorService
from edns_engine.generic_pipeline import real_financial_exposure
from edns_engine.generic_projection import MODULE2_KPI_DEFS, MODULE2_KPI_NARRATIVE, _projection_for, _range_with_projection
from edns_agents.tasking import AgentTaskingService
from edns_agents.services import AgentLearningService
from edns_api.models import NotificationRecord
from edns_canonical.models import (
    AppointmentSlot,
    BillingCharge,
    Claim,
    ClaimStatusEvent,
    CreditAccount,
    Department,
    Doctor,
    DoctorContract,
    DoctorSession,
    Facility,
    OPConsultation,
    Payer,
    Payment,
    RemittanceAllocation,
    Specialty,
)
from edns_engine.models import CalculationRun, KpiResult, KpiResultEvidence, MeasureResult, RcaFinding
from edns_ingestion.models import CanonicalLineageRecord, UploadBatch, UploadSheet
from edns_intelligence.ml import MlLifecycleService
from edns_intelligence.models import (
    ActionStatusHistory,
    ActionTask,
    ForecastModelDefinition,
    ForecastResult,
    ForecastRun,
    RecommendationDefinition,
    RecommendationInstance,
    SignalDefinition,
    SignalOccurrence,
    SituationDefinition,
    SituationEvidence,
    SituationOccurrence,
)
from edns_metadata.models import (
    CanonicalEntityDefinition,
    CanonicalFieldDefinition,
    KpiDefinition,
    KpiVersion,
    MeasureDefinition,
    MeasureVersion,
    SourceFieldMapping,
    SourceObject,
    SourceSystem,
)


CURRENT_PERIOD_START = date(2026, 6, 1)
CURRENT_PERIOD_END = date(2026, 6, 30)
CURRENT_AS_OF = date(2026, 7, 18)
DATASET_ZIP = Path(__file__).resolve().parents[1] / "data" / "EDNS_Hospital_Synthetic_Data.zip"
PROCESS_EXPLORER_DEMO_HTML = Path(__file__).resolve().parents[1] / "data" / "EDNS_Healthcare_Operations_360_Demo (2).html"


@lru_cache(maxsize=4)
def _load_demo_frames(source_path):
    frames = {}
    with zipfile.ZipFile(source_path) as zf:
        for key, filename in DemoDatasetLoader.required_files.items():
            with zf.open(filename) as fp:
                frames[key] = pd.read_csv(fp)
    DemoDatasetLoader._normalize_static(frames)
    return frames


@lru_cache(maxsize=12)
def _aggregate_scope_cached(source_path, scope_type):
    frames = _load_demo_frames(source_path)
    repo = DemoAnalyticsRepository(frames, source_path=source_path)
    scope_map = {
        "doctor": ScopeConfig("doctor", "doctor_id", "doctor_name"),
        "specialty": ScopeConfig("specialty", "specialty_id", "specialty_name"),
        "payer": ScopeConfig("payer", "payer_id", "payer_name"),
    }
    return repo._aggregate_scope_uncached(scope_map[scope_type])


@lru_cache(maxsize=1)
def load_process_explorer_seed():
    if not PROCESS_EXPLORER_DEMO_HTML.exists():
        return {"groups": [], "procs": [], "hospitals": [], "rootcauses": [], "objectives": []}
    text = PROCESS_EXPLORER_DEMO_HTML.read_text(encoding="utf-8")
    match = re.search(r"const EDNS_DATA=(.*?);\s*</script>", text, re.S)
    if not match:
        return {"groups": [], "procs": [], "hospitals": [], "rootcauses": [], "objectives": []}
    return json.loads(match.group(1))


@dataclass
class ScopeConfig:
    scope_type: str
    key_col: str
    label_col: str


class DemoDatasetLoader:
    required_files = {
        "facility": "facility.csv",
        "department": "department.csv",
        "specialty": "specialty.csv",
        "doctor": "doctor.csv",
        "payer": "payer.csv",
        "patient": "patient.csv",
        "doctor_session": "doctor_session.csv",
        "appointment_slot": "appointment_slot.csv",
        "appointment": "appointment.csv",
        "encounter": "encounter.csv",
        "encounter_event": "encounter_event.csv",
        "charge_line": "charge_line.csv",
        "invoice": "invoice.csv",
        "claim": "claim.csv",
        "payment": "payment.csv",
        "payment_allocation": "payment_allocation.csv",
        "ar_snapshot": "ar_snapshot.csv",
        "doctor_payout": "doctor_payout.csv",
        "ot_session": "ot_session.csv",
        "procedure_case": "procedure_case.csv",
        "staff": "staff.csv",
        "signal_instance": "signal_instance.csv",
        "action_item": "action_item.csv",
    }

    def __init__(self, source_path=None):
        self.source_path = Path(source_path or DATASET_ZIP)

    def load(self):
        return _load_demo_frames(str(self.source_path))

    def validate(self):
        missing = []
        with zipfile.ZipFile(self.source_path) as zf:
            names = set(zf.namelist())
        for filename in self.required_files.values():
            if filename not in names:
                missing.append(filename)
        return {
            "status": "validated" if not missing else "rejected",
            "missingFiles": missing,
            "sourcePath": str(self.source_path),
        }

    @staticmethod
    def _normalize_static(frames):
        datetime_cols = {
            "doctor_session": ["planned_start", "planned_end", "actual_start", "actual_end"],
            "appointment_slot": ["start_ts", "end_ts"],
            "appointment": ["booked_ts", "scheduled_ts"],
            "encounter": ["arrival_ts", "departure_ts"],
            "encounter_event": ["event_ts"],
            "charge_line": ["posting_ts"],
            "invoice": ["finalised_ts"],
            "claim": ["ready_ts", "submitted_ts", "adjudicated_ts"],
            "payment": ["payment_ts"],
            "payment_allocation": ["allocation_ts"],
            "doctor_payout": ["validated_ts", "approved_ts"],
            "ot_session": ["staffed_start", "staffed_end"],
            "procedure_case": ["planned_start", "planned_end", "actual_start", "actual_end"],
            "action_item": ["due_ts", "closed_ts"],
            "signal_instance": ["created_ts"],
        }
        date_cols = {
            "patient": ["date_of_birth"],
            "ar_snapshot": ["snapshot_date", "due_date"],
        }
        for frame_name, columns in datetime_cols.items():
            df = frames[frame_name]
            for col in columns:
                series = pd.to_datetime(df[col], errors="coerce")
                if getattr(series.dt, "tz", None) is not None:
                    series = series.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
                df[col] = series
        for frame_name, columns in date_cols.items():
            df = frames[frame_name]
            for col in columns:
                df[col] = pd.to_datetime(df[col], errors="coerce").dt.date

    def manifest_counts(self):
        with zipfile.ZipFile(self.source_path) as zf:
            payload = json.loads(zf.read("dataset_manifest.json").decode("utf-8"))
        return payload.get("counts", {})


class DemoAnalyticsRepository:
    def __init__(self, frames, source_path=None):
        self.frames = frames
        self.source_path = str(source_path or DATASET_ZIP)
        candidate_starts = []
        for frame_name, column in [("doctor_session", "planned_start"), ("encounter", "arrival_ts"), ("claim", "submitted_ts")]:
            frame = frames.get(frame_name)
            if frame is None or column not in frame.columns:
                continue
            series = pd.to_datetime(frame[column], errors="coerce").dropna()
            if not series.empty:
                if getattr(series.dt, "tz", None) is not None:
                    series = series.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
                candidate_starts.append(series.min())
        start = min(candidate_starts) if candidate_starts else pd.Timestamp(CURRENT_PERIOD_START) - pd.DateOffset(months=13)
        start = pd.Timestamp(start).to_period("M").to_timestamp()
        self.months = pd.date_range(start, CURRENT_PERIOD_START, freq="MS")

    @lru_cache(maxsize=1)
    def doctor_dim(self):
        doctor = self.frames["doctor"].copy()
        specialty = self.frames["specialty"][["specialty_id", "specialty_name", "department_id"]].copy()
        department = self.frames["department"][["department_id", "facility_id", "department_name", "group_name"]].copy()
        facility = self.frames["facility"][["facility_id", "facility_name"]].copy()
        df = doctor.merge(specialty, on="specialty_id", how="left", suffixes=("", "_specialty"))
        df = df.merge(department, on="department_id", how="left")
        df = df.merge(facility, on="facility_id", how="left")
        return df

    @lru_cache(maxsize=1)
    def patient_dim(self):
        df = self.frames["patient"].copy()
        df["age"] = pd.Timestamp(CURRENT_AS_OF).year - pd.to_datetime(df["date_of_birth"]).dt.year
        return df

    @lru_cache(maxsize=1)
    def payer_dim(self):
        return self.frames["payer"].copy()

    @lru_cache(maxsize=1)
    def session_fact(self):
        df = self.frames["doctor_session"].copy()
        dims = self.doctor_dim()[["doctor_id", "doctor_name", "specialty_id", "specialty_name", "department_id", "department_name", "facility_id", "facility_name", "grade"]]
        df = df.merge(dims, on=["doctor_id", "department_id"], how="left")
        df["period_start"] = df["planned_start"].dt.to_period("M").dt.to_timestamp()
        df["available_minutes"] = ((df["planned_end"] - df["planned_start"]).dt.total_seconds() / 60).clip(lower=0)
        df["actual_minutes"] = ((df["actual_end"] - df["actual_start"]).dt.total_seconds() / 60).clip(lower=0)
        df["start_delay_minutes"] = ((df["actual_start"] - df["planned_start"]).dt.total_seconds() / 60).fillna(0)
        df["started_on_time"] = (df["start_delay_minutes"] <= 10).astype(int)
        df["completed_session"] = (df["status"].str.lower() == "completed").astype(int)
        return df

    @lru_cache(maxsize=1)
    def appointment_fact(self):
        slots = self.frames["appointment_slot"].copy()
        appt = self.frames["appointment"].copy()
        sessions = self.session_fact()[["session_id", "doctor_id", "specialty_id", "specialty_name", "department_id", "department_name", "facility_id", "facility_name", "planned_start"]].copy()
        df = slots.merge(sessions, on=["session_id", "doctor_id"], how="left")
        df = df.merge(appt, on="slot_id", how="left", suffixes=("", "_appt"))
        df["period_start"] = df["start_ts"].dt.to_period("M").dt.to_timestamp()
        df["published_slot"] = df["published_flag"].fillna(0).astype(int)
        df["booked_slot"] = df["appointment_id"].notna().astype(int)
        df["attended_slot"] = (df["attendance_status"].fillna("").str.lower() == "attended").astype(int)
        df["no_show_slot"] = (df["attendance_status"].fillna("").str.lower().isin(["no show", "noshow"])).astype(int)
        df["duration_minutes"] = ((df["end_ts"] - df["start_ts"]).dt.total_seconds() / 60).clip(lower=0)
        return df

    @lru_cache(maxsize=1)
    def encounter_fact(self):
        enc = self.frames["encounter"].copy()
        appt = self.frames["appointment"][["appointment_id", "slot_id", "attendance_status", "scheduled_ts"]].copy()
        slot = self.appointment_fact()[["slot_id", "session_id", "doctor_id", "specialty_id", "specialty_name", "department_id", "department_name", "facility_id", "facility_name"]].drop_duplicates("slot_id")
        patient = self.patient_dim()[["patient_id", "patient_name", "gender", "age", "city"]]
        events = self.frames["encounter_event"].copy()
        event_spans = events[events["event_type"].isin(["CONSULTATION_STARTED", "CONSULTATION_COMPLETED"])].pivot_table(
            index="encounter_id",
            columns="event_type",
            values="event_ts",
            aggfunc="first",
        ).reset_index()
        enc = enc.merge(appt, left_on="source_reference_id", right_on="appointment_id", how="left")
        enc = enc.merge(slot, on="slot_id", how="left", suffixes=("", "_slot"))
        enc["doctor_id"] = enc["doctor_id"].fillna(enc["doctor_id_slot"])
        enc = enc.merge(patient, on="patient_id", how="left")
        enc = enc.merge(event_spans, on="encounter_id", how="left")
        enc["period_start"] = enc["arrival_ts"].dt.to_period("M").dt.to_timestamp()
        consult_minutes = ((enc["CONSULTATION_COMPLETED"] - enc["CONSULTATION_STARTED"]).dt.total_seconds() / 60)
        fallback_minutes = ((enc["departure_ts"] - enc["arrival_ts"]).dt.total_seconds() / 60)
        enc["productive_minutes"] = consult_minutes.fillna(fallback_minutes).clip(lower=0)
        return enc

    @lru_cache(maxsize=1)
    def event_fact(self):
        events = self.frames["encounter_event"].copy()
        events["period_start"] = events["event_ts"].dt.to_period("M").dt.to_timestamp()
        return events

    @lru_cache(maxsize=1)
    def charge_fact(self):
        charge = self.frames["charge_line"].copy()
        invoice = self.frames["invoice"][["invoice_id", "encounter_id", "finalised_ts", "payer_id", "net_billed", "gross_billed"]].copy()
        enc = self.encounter_fact()[["encounter_id", "patient_id", "patient_name", "doctor_id", "specialty_id", "specialty_name", "department_id", "department_name", "facility_id", "facility_name", "departure_ts"]].copy()
        charge = charge.merge(invoice, on="encounter_id", how="left")
        charge = charge.merge(enc, on=["encounter_id", "doctor_id", "department_id"], how="left")
        charge["period_start"] = charge["posting_ts"].dt.to_period("M").dt.to_timestamp()
        charge["gross_amount"] = pd.to_numeric(charge["gross_amount"], errors="coerce").fillna(0)
        charge["net_amount"] = pd.to_numeric(charge["net_amount"], errors="coerce").fillna(0)
        charge["posting_delay_minutes"] = ((charge["posting_ts"] - charge["departure_ts"]).dt.total_seconds() / 60).fillna(0)
        charge["charge_on_time"] = (charge["posting_delay_minutes"] <= 60).astype(int)
        return charge

    @lru_cache(maxsize=1)
    def claim_fact(self):
        claim = self.frames["claim"].copy()
        invoice = self.frames["invoice"][["invoice_id", "encounter_id", "payer_id", "finalised_ts", "net_billed"]].copy()
        enc = self.encounter_fact()[["encounter_id", "patient_id", "patient_name", "doctor_id", "specialty_id", "specialty_name", "department_id", "department_name", "facility_id", "facility_name"]].copy()
        ar = self.frames["ar_snapshot"].sort_values("snapshot_date").drop_duplicates("claim_id", keep="last")
        alloc = self.frames["payment_allocation"].copy()
        alloc["allocated_amount"] = pd.to_numeric(alloc["allocated_amount"], errors="coerce").fillna(0)
        alloc_summary = alloc.groupby("claim_id", as_index=False).agg(allocated_amount_total=("allocated_amount", "sum"), last_allocation_ts=("allocation_ts", "max"))
        claim = claim.merge(invoice, on=["invoice_id", "payer_id"], how="left")
        claim = claim.merge(enc, on="encounter_id", how="left")
        claim = claim.merge(ar[["claim_id", "outstanding_amount", "age_days", "due_date"]], on="claim_id", how="left")
        claim = claim.merge(alloc_summary, on="claim_id", how="left")
        for col in ["billed_amount", "approved_amount", "paid_amount", "allocated_amount_total", "outstanding_amount"]:
            claim[col] = pd.to_numeric(claim[col], errors="coerce").fillna(0)
        claim["period_start"] = claim["submitted_ts"].dt.to_period("M").dt.to_timestamp()
        claim["denied_amount"] = np.where(claim["status"].str.lower() == "denied", claim["billed_amount"], np.maximum(claim["billed_amount"] - claim["approved_amount"], 0))
        claim["short_paid_amount"] = np.maximum(claim["approved_amount"] - claim["paid_amount"], 0)
        claim["payment_tat_days"] = ((claim["last_allocation_ts"] - claim["submitted_ts"]).dt.total_seconds() / 86400).fillna(claim["age_days"].fillna(0))
        claim["paid_claim_count"] = (claim["paid_amount"] > 0).astype(int)
        claim["due_claim_amount"] = np.where(pd.to_datetime(claim["due_date"], errors="coerce") <= pd.Timestamp(CURRENT_AS_OF), claim["billed_amount"], 0)
        claim["due_paid_amount"] = np.where(pd.to_datetime(claim["due_date"], errors="coerce") <= pd.Timestamp(CURRENT_AS_OF), claim["paid_amount"], 0)
        return claim

    @lru_cache(maxsize=1)
    def payout_fact(self):
        payout = self.frames["doctor_payout"].copy()
        payout["period_start"] = pd.to_datetime(payout["period_id"] + "-01")
        payout["approved_amount"] = pd.to_numeric(payout["approved_amount"], errors="coerce").fillna(0)
        payout = payout.merge(self.doctor_dim()[["doctor_id", "doctor_name", "specialty_id", "specialty_name", "department_id", "facility_id", "facility_name"]], on="doctor_id", how="left")
        return payout

    @lru_cache(maxsize=1)
    def ot_fact(self):
        ot = self.frames["procedure_case"].copy()
        ots = self.frames["ot_session"][["ot_session_id", "staffed_start", "staffed_end", "specialty_id", "status"]].copy()
        dims = self.doctor_dim()[["doctor_id", "doctor_name", "specialty_id", "specialty_name", "department_id", "facility_id", "facility_name"]].rename(columns={"doctor_id": "surgeon_id"})
        ot = ot.merge(ots, on=["ot_session_id"], how="left")
        ot = ot.merge(dims, on=["surgeon_id", "specialty_id"], how="left")
        ot["period_start"] = ot["actual_start"].dt.to_period("M").dt.to_timestamp()
        ot["actual_minutes"] = ((ot["actual_end"] - ot["actual_start"]).dt.total_seconds() / 60).clip(lower=0)
        ot["staffed_minutes"] = ((ot["staffed_end"] - ot["staffed_start"]).dt.total_seconds() / 60).clip(lower=0)
        return ot

    def _merge_metrics(self, base, metric_frames):
        # Joining on "scope_label" here silently zeroed out every metric whose source
        # frame doesn't happen to carry the same human-readable label as `base` (e.g.
        # charge/claim/appointment/encounter frames only ever had the doctor CODE as
        # their scope_label fallback, never the doctor NAME `base` uses) -- the merge
        # simply found no match and `.fillna(0)` masked it as "no activity". scope_key
        # (the actual stable identity) plus period_start is the only join that's
        # guaranteed consistent across every metric frame; the label always comes from
        # `base`, which already has the correct one from the dimension table.
        df = base.copy()
        for mf in metric_frames:
            if mf is None or mf.empty:
                continue
            mf = mf.drop(columns=["scope_label"], errors="ignore")
            join_cols = [c for c in ["period_start", "scope_key"] if c in mf.columns and c in df.columns]
            df = df.merge(mf, on=join_cols, how="left")
        return df.fillna(0)

    @staticmethod
    def _ensure_metric_columns(frame, metric_names):
        df = frame.copy()
        for metric_name in metric_names:
            if metric_name not in df.columns:
                df[metric_name] = 0
        return df

    def _aggregate_scope_uncached(self, scope: ScopeConfig):
        if scope.scope_type == "doctor":
            dims = self.doctor_dim()[[scope.key_col, scope.label_col, "specialty_name", "department_name", "facility_name", "grade"]].drop_duplicates()
            base = self._scope_base(self.session_fact(), scope, dims)
        elif scope.scope_type == "specialty":
            dims = self.doctor_dim()[[scope.key_col, scope.label_col]].drop_duplicates()
            base = self._scope_base(self.session_fact(), scope, dims)
        elif scope.scope_type == "payer":
            dims = self.payer_dim()[[scope.key_col, scope.label_col]].drop_duplicates()
            base = self._scope_base(self.claim_fact(), scope, dims)
        else:
            raise ValueError(scope.scope_type)

        session_df = self.session_fact().copy()
        appt_df = self.appointment_fact().copy()
        enc_df = self.encounter_fact().copy()
        charge_df = self.charge_fact().copy()
        claim_df = self.claim_fact().copy()
        payout_df = self.payout_fact().copy()
        ot_df = self.ot_fact().copy()

        metrics = []
        metrics.append(self._sum_metric(session_df, scope, "available_minutes", "available_doctor_minutes"))
        metrics.append(self._sum_metric(session_df, scope, "started_on_time", "session_started_on_time_count"))
        metrics.append(self._sum_metric(session_df, scope, "completed_session", "completed_sessions_count"))
        metrics.append(self._sum_metric(session_df, scope, "session_id", "session_count", distinct=True))
        metrics.append(self._avg_metric(session_df, scope, "start_delay_minutes", "avg_start_delay_minutes"))
        metrics.append(self._sum_metric(appt_df, scope, "published_slot", "published_slots"))
        metrics.append(self._sum_metric(appt_df, scope, "booked_slot", "booked_slots"))
        metrics.append(self._sum_metric(appt_df, scope, "attended_slot", "attended_slots"))
        metrics.append(self._sum_metric(appt_df, scope, "no_show_slot", "no_show_count"))
        metrics.append(self._sum_metric(enc_df, scope, "productive_minutes", "productive_consultation_minutes"))
        metrics.append(self._sum_metric(enc_df, scope, "encounter_id", "visit_count", distinct=True))
        metrics.append(self._sum_metric(charge_df, scope, "gross_amount", "gross_billed_amount"))
        metrics.append(self._sum_metric(charge_df, scope, "net_amount", "net_billed_amount"))
        metrics.append(self._sum_metric(charge_df, scope, "charge_on_time", "charge_capture_on_time_count"))
        metrics.append(self._sum_metric(charge_df, scope, "charge_line_id", "charge_count", distinct=True))
        metrics.append(self._avg_metric(charge_df, scope, "posting_delay_minutes", "avg_charge_delay_minutes"))
        metrics.append(self._sum_metric(claim_df, scope, "billed_amount", "claim_submitted_amount"))
        metrics.append(self._sum_metric(claim_df, scope, "approved_amount", "claim_approved_amount"))
        metrics.append(self._sum_metric(claim_df, scope, "paid_amount", "claim_paid_amount"))
        metrics.append(self._sum_metric(claim_df, scope, "allocated_amount_total", "allocated_receipt_amount"))
        metrics.append(self._sum_metric(claim_df, scope, "denied_amount", "claim_denied_amount"))
        metrics.append(self._sum_metric(claim_df, scope, "short_paid_amount", "claim_short_paid_amount"))
        metrics.append(self._sum_metric(claim_df, scope, "outstanding_amount", "outstanding_amount"))
        metrics.append(self._sum_metric(claim_df, scope, "due_claim_amount", "due_claim_amount"))
        metrics.append(self._sum_metric(claim_df, scope, "due_paid_amount", "due_paid_amount"))
        metrics.append(self._sum_metric(claim_df, scope, "paid_claim_count", "paid_claim_count"))
        metrics.append(self._weighted_avg_metric(claim_df, scope, "payment_tat_days", "paid_amount", "payment_tat_days"))
        metrics.append(self._sum_metric(payout_df, scope, "approved_amount", "doctor_payout_amount", source_key=scope.key_col if scope.scope_type == "doctor" else None))
        metrics.append(self._sum_metric(ot_df, scope, "actual_minutes", "ot_actual_minutes", source_key="surgeon_id" if scope.scope_type == "doctor" else scope.key_col))
        metrics.append(self._sum_metric(ot_df, scope, "staffed_minutes", "ot_staffed_minutes", source_key="surgeon_id" if scope.scope_type == "doctor" else scope.key_col))
        merged = self._merge_metrics(base, metrics)
        merged = self._ensure_metric_columns(merged, [spec[3] for spec in DemoComputationEngine.measure_specs.values() if spec[3] != "approved_credit_limit_amount"])
        if scope.scope_type == "payer":
            payer_limits = self._payer_limits()
            merged = merged.merge(payer_limits, on=["scope_key"], how="left")
            merged["approved_credit_limit_amount"] = merged["approved_credit_limit_amount"].fillna(merged["claim_submitted_amount"].fillna(0) * 1.35 + 100000)
        else:
            merged["approved_credit_limit_amount"] = 0
        return merged.fillna(0)

    def aggregate_scope(self, scope: ScopeConfig):
        return _aggregate_scope_cached(self.source_path, scope.scope_type).copy()

    def _payer_limits(self):
        current = self.claim_fact().groupby("payer_id", as_index=False)["outstanding_amount"].sum()
        current["approved_credit_limit_amount"] = current["outstanding_amount"] * 1.35 + 100000
        current = current.rename(columns={"payer_id": "scope_key"})
        return current[["scope_key", "approved_credit_limit_amount"]]

    def _scope_base(self, df, scope, dims):
        base = df.copy()
        base["period_start"] = pd.to_datetime(base["period_start"])
        base = base[["period_start", scope.key_col]].dropna().drop_duplicates()
        base = base.rename(columns={scope.key_col: "scope_key"})
        dims = dims.rename(columns={scope.key_col: "scope_key", scope.label_col: "scope_label"})
        base = base.merge(dims, on="scope_key", how="left")
        all_periods = pd.DataFrame({"period_start": self.months})
        all_scopes = dims[["scope_key", "scope_label"]].drop_duplicates()
        all_periods["tmp"] = 1
        all_scopes["tmp"] = 1
        grid = all_periods.merge(all_scopes, on="tmp").drop(columns=["tmp"])
        return grid.merge(base, on=["period_start", "scope_key", "scope_label"], how="left").drop_duplicates(["period_start", "scope_key", "scope_label"])

    def _group_cols(self, scope, source_key=None):
        return ["period_start", source_key or scope.key_col]

    def _sum_metric(self, df, scope, column, metric_name, distinct=False, source_key=None):
        if df.empty:
            return pd.DataFrame()
        key = source_key or scope.key_col
        if key not in df.columns:
            return pd.DataFrame()
        work = df[["period_start", key, column]].copy() if column in df.columns else df[["period_start", key]].copy()
        if distinct:
            grouped = work.groupby(["period_start", key], as_index=False)[column].nunique()
        else:
            grouped = work.groupby(["period_start", key], as_index=False)[column].sum()
        grouped = grouped.rename(columns={key: "scope_key", column: metric_name})
        # No scope_label merge here -- `_merge_metrics` always takes the label from `base`
        # (the dimension-backed grid), so a second, independent label lookup here only
        # risked silently fanning out rows whenever a scope_key mapped to more than one
        # distinct label value in this particular fact frame (the actual cause of the
        # duplicate-row bug this replaced).
        return grouped

    def _avg_metric(self, df, scope, column, metric_name):
        key = scope.key_col
        if key not in df.columns:
            return pd.DataFrame()
        return df.groupby(["period_start", key], as_index=False)[column].mean().rename(columns={key: "scope_key", column: metric_name})

    def _weighted_avg_metric(self, df, scope, value_col, weight_col, metric_name):
        key = scope.key_col
        if key not in df.columns:
            return pd.DataFrame()
        work = df[["period_start", key, value_col, weight_col]].copy()
        work["weighted"] = work[value_col] * work[weight_col]
        grouped = work.groupby(["period_start", key], as_index=False).agg(weighted=("weighted", "sum"), weight=(weight_col, "sum"))
        grouped[metric_name] = np.where(grouped["weight"] > 0, grouped["weighted"] / grouped["weight"], 0)
        grouped = grouped.rename(columns={key: "scope_key"})
        return grouped[["period_start", "scope_key", metric_name]]

    def current_period_frame(self, scope_type):
        scope_map = {
            "doctor": ScopeConfig("doctor", "doctor_id", "doctor_name"),
            "specialty": ScopeConfig("specialty", "specialty_id", "specialty_name"),
            "payer": ScopeConfig("payer", "payer_id", "payer_name"),
        }
        df = self.aggregate_scope(scope_map[scope_type])
        return df[df["period_start"].dt.date == CURRENT_PERIOD_START].copy()

    def patient_current(self):
        enc = self.encounter_fact().copy()
        appt = self.appointment_fact()[["appointment_id", "patient_id", "doctor_id", "attendance_status", "booked_slot", "attended_slot"]].drop_duplicates()
        claims = self.claim_fact()[["patient_id", "doctor_id", "payer_id", "billed_amount", "paid_amount", "outstanding_amount"]].copy()
        patient = self.patient_dim()[["patient_id", "patient_name", "age", "gender"]]
        current_enc = enc[enc["period_start"].dt.date == CURRENT_PERIOD_START].copy()
        visits = current_enc.groupby(["patient_id", "doctor_id", "payer_id"], as_index=False).agg(visits=("encounter_id", "nunique"), last_arrival=("arrival_ts", "max"))
        money = claims.groupby(["patient_id", "doctor_id", "payer_id"], as_index=False).agg(billed=("billed_amount", "sum"), outstanding=("outstanding_amount", "sum"), paid=("paid_amount", "sum"))
        att = appt.groupby(["patient_id", "doctor_id"], as_index=False).agg(booked=("booked_slot", "sum"), attended=("attended_slot", "sum"))
        df = visits.merge(money, on=["patient_id", "doctor_id", "payer_id"], how="outer").merge(att, on=["patient_id", "doctor_id"], how="left").merge(patient, on="patient_id", how="left")
        df = df.fillna({"visits": 0, "billed": 0, "outstanding": 0, "paid": 0, "booked": 0, "attended": 0})
        return df


def safe_divide(num, den):
    if np.isscalar(num) and np.isscalar(den):
        return (num / den) if abs(den) > 1e-9 else 0.0
    return np.where(np.abs(den) > 1e-9, num / den, 0)


class DemoComputationEngine:
    measure_specs = {
        "available_doctor_minutes": ("Available Doctor Minutes", "minutes", "doctor_session", "available_doctor_minutes"),
        "productive_consultation_minutes": ("Productive Consultation Minutes", "minutes", "op_consultation", "productive_consultation_minutes"),
        "published_slots": ("Published Slots", "count", "appointment_slot", "published_slots"),
        "booked_slots": ("Booked Slots", "count", "appointment_slot", "booked_slots"),
        "attended_slots": ("Attended Slots", "count", "appointment_slot", "attended_slots"),
        "no_show_count": ("No Show Count", "count", "appointment_slot", "no_show_count"),
        "session_started_on_time_count": ("Sessions Started On Time", "count", "doctor_session", "session_started_on_time_count"),
        "completed_sessions_count": ("Completed Sessions", "count", "doctor_session", "completed_sessions_count"),
        "net_billed_amount": ("Net Billed Amount", "INR", "billing_charge", "net_billed_amount"),
        "doctor_payout_amount": ("Doctor Payout Amount", "INR", "doctor_payout", "doctor_payout_amount"),
        "claim_submitted_amount": ("Claim Submitted Amount", "INR", "claim", "claim_submitted_amount"),
        "claim_approved_amount": ("Claim Approved Amount", "INR", "claim", "claim_approved_amount"),
        "claim_paid_amount": ("Claim Paid Amount", "INR", "claim", "claim_paid_amount"),
        "allocated_receipt_amount": ("Allocated Receipt Amount", "INR", "payment_allocation", "allocated_receipt_amount"),
        "claim_denied_amount": ("Claim Denied Amount", "INR", "claim", "claim_denied_amount"),
        "claim_short_paid_amount": ("Claim Short Paid Amount", "INR", "claim", "claim_short_paid_amount"),
        "outstanding_amount": ("Outstanding Amount", "INR", "claim", "outstanding_amount"),
        "payment_tat_days": ("Payment TAT Days", "days", "claim", "payment_tat_days"),
        "approved_credit_limit_amount": ("Approved Credit Limit", "INR", "credit_account", "approved_credit_limit_amount"),
        "charge_capture_on_time_count": ("Charge On Time Count", "count", "billing_charge", "charge_capture_on_time_count"),
        "charge_count": ("Charge Count", "count", "billing_charge", "charge_count"),
        "ot_actual_minutes": ("OT Actual Minutes", "minutes", "procedure_case", "ot_actual_minutes"),
        "ot_staffed_minutes": ("OT Staffed Minutes", "minutes", "ot_session", "ot_staffed_minutes"),
        "due_claim_amount": ("Due Claim Amount", "INR", "claim", "due_claim_amount"),
        "due_paid_amount": ("Due Paid Amount", "INR", "claim", "due_paid_amount"),
        "paid_claim_count": ("Paid Claim Count", "count", "claim", "paid_claim_count"),
    }
    kpi_specs = {
        "CONSULT_UTIL_PCT": ("Consultation Utilisation", "doctor-utilisation", "Percentage", "higher", "doctor", "safe_divide(productive_consultation_minutes, available_doctor_minutes) * 100", 82),
        "NO_SHOW_RATE_PCT": ("No-show Rate", "doctor-utilisation", "Percentage", "lower", "doctor", "safe_divide(no_show_count, booked_slots) * 100", 9),
        "SESSION_START_ADHERENCE_PCT": ("Session-Start Adherence", "doctor-utilisation", "Percentage", "higher", "doctor", "safe_divide(session_started_on_time_count, completed_sessions_count) * 100", 90),
        # ROOM_UTIL_PCT is deliberately absent here. It carried the exact same formula as
        # CONSULT_UTIL_PCT above at the same doctor scope, so it published a byte-identical
        # duplicate series under a second name. The generic pipeline repoints it at the real
        # room dimension (OTSession/ProcedureCase.room_code); this demo path has no room scope
        # in its frame machinery, so it publishes no Room Utilisation rather than a duplicate.
        "OT_UTIL_PCT": ("OT Utilisation", "doctor-utilisation", "Percentage", "higher", "doctor", "safe_divide(ot_actual_minutes, ot_staffed_minutes) * 100", 75),
        "HOSPITAL_CONTRIBUTION_AMT": ("Hospital Contribution", "doctor-utilisation", "INR", "higher", "doctor", "net_billed_amount - doctor_payout_amount", 0),
        "SLOT_UTIL_PCT": ("Slot Utilisation", "doctor-utilisation", "Percentage", "higher", "specialty", "safe_divide(booked_slots, published_slots) * 100", 85),
        "REVENUE_REALISATION_PCT": ("Revenue Realisation", "doctor-utilisation", "Percentage", "higher", "specialty", "safe_divide(allocated_receipt_amount, claim_submitted_amount) * 100", 78),
        "CHARGE_CAPTURE_SLA_PCT": ("Charge Capture SLA", "doctor-utilisation", "Percentage", "higher", "specialty", "safe_divide(charge_capture_on_time_count, charge_count) * 100", 95),
        "CREDIT_REALISATION_PCT": ("Credit Realisation", "credit-realisation", "Percentage", "higher", "payer", "safe_divide(allocated_receipt_amount, claim_submitted_amount) * 100", 78),
        "DENIAL_RATE_PCT": ("Denial Rate", "credit-realisation", "Percentage", "lower", "payer", "safe_divide(claim_denied_amount, claim_submitted_amount) * 100", 6),
        "PAYMENT_TAT_DAYS": ("Payment TAT", "credit-realisation", "days", "lower", "payer", "payment_tat_days", 45),
        "PAYER_OUTSTANDING_AMT": ("Payer Outstanding", "credit-realisation", "INR", "lower", "payer", "outstanding_amount", 0),
        "CREDIT_UTIL_PCT": ("Credit Utilisation", "credit-realisation", "Percentage", "lower", "payer", "safe_divide(outstanding_amount, approved_credit_limit_amount) * 100", 85),
        "SHORT_PAYMENT_RATE_PCT": ("Short Payment Rate", "credit-realisation", "Percentage", "lower", "payer", "safe_divide(claim_short_paid_amount, claim_approved_amount) * 100", 5),
        "DSO_DAYS": ("DSO", "credit-realisation", "days", "lower", "payer", "safe_divide(outstanding_amount, safe_divide(claim_submitted_amount, 30))", 46),
        "COLLECTION_EFFICIENCY_PCT": ("Collection Efficiency", "credit-realisation", "Percentage", "higher", "payer", "safe_divide(due_paid_amount, due_claim_amount) * 100", 80),
    }

    def __init__(self, source_path=None):
        self.loader = DemoDatasetLoader(source_path)
        self.frames = self.loader.load()
        self.repo = DemoAnalyticsRepository(self.frames, source_path=self.loader.source_path)
        self.run = None

    def _money_cr(self, value):
        return round(float(value) / 10000000, 2)

    def _money_m(self, value):
        return round(float(value) / 1000000, 2)

    def _money_l(self, value):
        return round(float(value) / 100000, 2)

    def _series_from_repo(self, kpi_code, scope_type, scope_key):
        scope_map = {
            "doctor": ScopeConfig("doctor", "doctor_id", "doctor_name"),
            "specialty": ScopeConfig("specialty", "specialty_id", "specialty_name"),
            "payer": ScopeConfig("payer", "payer_id", "payer_name"),
        }
        scope = scope_map.get(scope_type)
        if not scope:
            return [], [], []
        frame = self.repo.aggregate_scope(scope)
        if frame.empty:
            return [], [], []
        rows = frame[frame["scope_key"].astype(str) == str(scope_key)].sort_values("period_start")
        if rows.empty:
            return [], [], []
        if kpi_code == "CONSULT_UTIL_PCT":
            values = [round(safe_divide(row.productive_consultation_minutes, row.available_doctor_minutes) * 100, 2) for row in rows.itertuples(index=False)]
        elif kpi_code == "SLOT_UTIL_PCT":
            values = [round(safe_divide(row.booked_slots, row.published_slots) * 100, 2) for row in rows.itertuples(index=False)]
        elif kpi_code == "HOSPITAL_CONTRIBUTION_AMT":
            values = [round(float(row.net_billed_amount) - float(row.doctor_payout_amount), 2) for row in rows.itertuples(index=False)]
        elif kpi_code == "PAYER_OUTSTANDING_AMT":
            values = [round(float(row.outstanding_amount or 0), 2) for row in rows.itertuples(index=False)]
        elif kpi_code == "CREDIT_REALISATION_PCT":
            values = [round(safe_divide(row.allocated_receipt_amount, row.claim_submitted_amount) * 100, 2) for row in rows.itertuples(index=False)]
        else:
            return [], [], []
        periods = [pd.Timestamp(period) for period in rows["period_start"].tolist()]
        return values[-14:], [period.strftime("%b %y") for period in periods[-14:]], [str(period.date()) for period in periods[-14:]]

    def _series(self, kpi_code, scope_type, scope_key):
        if self.run is not None:
            qs = KpiResult.objects.filter(calculation_run=self.run, kpi__code=kpi_code, scope_type=scope_type, scope_key=str(scope_key)).order_by("period_start")
            values = [round(float(x.value), 2) for x in qs]
            if values:
                periods = [pd.Timestamp(x.period_start) for x in qs]
                labels = [period.strftime("%b %y") for period in periods]
                isos = [str(period.date()) for period in periods]
                rounded = {round(float(value), 2) for value in values}
                if len(rounded) > 1 or values[-1] != 0:
                    return values[-14:], labels[-14:], isos[-14:]
        return self._series_from_repo(kpi_code, scope_type, scope_key)

    def _use_series_or_fallback(self, series_key, series, current_value, *, lower=None, upper=None, pct_swing=0.08, absolute_swing=None, decimals=2):
        if series:
            return [round(float(value), decimals) for value in series]
        return [round(float(current_value or 0), decimals)]

    def _resolve_scope_key(self, scope_type, scope_id):
        frame = self.repo.current_period_frame(scope_type)
        if frame.empty:
            return scope_id
        direct = frame[frame["scope_key"].astype(str) == str(scope_id)]
        if not direct.empty:
            return str(direct.iloc[0]["scope_key"])
        slug_key = frame["scope_key"].astype(str).map(slugify)
        match = frame[slug_key == slugify(str(scope_id))]
        if not match.empty:
            return str(match.iloc[0]["scope_key"])
        if "scope_label" in frame.columns:
            slug_label = frame["scope_label"].astype(str).map(slugify)
            match = frame[slug_label == slugify(str(scope_id))]
            if not match.empty:
                return str(match.iloc[0]["scope_key"])
        return scope_id

    def run(self, upload_batch, calculation_run):
        self.run = calculation_run
        validation = self.loader.validate()
        if validation["status"] != "validated":
            calculation_run.status = CalculationRun.Status.FAILED
            calculation_run.error_summary = validation
            calculation_run.save(update_fields=["status", "error_summary"])
            return calculation_run
        with transaction.atomic():
            self._seed_metadata()
            self._sync_upload_metadata(upload_batch, validation)
            doctors, departments, facilities, payer_objs = self._sync_masters()
            self._sync_facts(doctors, departments, facilities, payer_objs)
            self._clear_previous_results(calculation_run)
            self._persist_metric_results(calculation_run)
            self._generate_intelligence(calculation_run)
            self._generate_notifications(calculation_run)
            self._update_run_summary(calculation_run)
        return calculation_run

    def _sync_upload_metadata(self, upload, validation):
        counts = self.loader.manifest_counts()
        upload.status = UploadBatch.Status.LOADED
        upload.validation_summary = validation
        upload.sheets_received = len(self.loader.required_files)
        upload.rows_received = int(sum(counts.values()))
        upload.valid_rows = upload.rows_received
        upload.rejected_rows = 0
        upload.metadata = {**(upload.metadata or {}), "sourcePath": str(self.loader.source_path), "counts": counts}
        upload.save()
        UploadSheet.objects.filter(batch=upload).delete()
        for key, filename in self.loader.required_files.items():
            UploadSheet.objects.create(batch=upload, sheet_name=filename, row_count=int(counts.get(key, 0)), valid_row_count=int(counts.get(key, 0)), rejected_row_count=0, status=UploadSheet.Status.MAPPED)

    def _seed_metadata(self):
        source_system, _ = SourceSystem.objects.get_or_create(code="edns_zip_dataset", defaults={"name": "EDNS Hospital Synthetic Dataset", "source_type": SourceSystem.SourceType.CSV, "description": "Synthetic transactional zip dataset."})
        entity_map = {
            "doctor_session": ("Doctor Session", "transaction", "one row per doctor session", "planned_start"),
            "appointment_slot": ("Appointment Slot", "transaction", "one row per appointment slot", "start_ts"),
            "op_consultation": ("OP Consultation", "transaction", "one row per encounter consultation", "arrival_ts"),
            "billing_charge": ("Billing Charge", "transaction", "one row per charge line", "posting_ts"),
            "claim": ("Claim", "transaction", "one row per claim", "submitted_ts"),
            "payment_allocation": ("Payment Allocation", "transaction", "one row per payment allocation", "allocation_ts"),
            "procedure_case": ("Procedure Case", "transaction", "one row per OT case", "actual_start"),
            "ot_session": ("OT Session", "transaction", "one row per OT session", "staffed_start"),
            "credit_account": ("Credit Account", "reference", "one row per payer limit", ""),
            "doctor_payout": ("Doctor Payout", "transaction", "one row per payout period", "period_id"),
        }
        field_map = {
            "doctor_session": [("available_doctor_minutes", "decimal", "minutes")],
            "appointment_slot": [("published_slots", "integer", "count"), ("booked_slots", "integer", "count"), ("attended_slots", "integer", "count"), ("no_show_count", "integer", "count")],
            "op_consultation": [("productive_consultation_minutes", "decimal", "minutes")],
            "billing_charge": [("net_billed_amount", "decimal", "INR"), ("charge_capture_on_time_count", "integer", "count"), ("charge_count", "integer", "count")],
            "claim": [("claim_submitted_amount", "decimal", "INR"), ("claim_approved_amount", "decimal", "INR"), ("claim_paid_amount", "decimal", "INR"), ("claim_denied_amount", "decimal", "INR"), ("claim_short_paid_amount", "decimal", "INR"), ("outstanding_amount", "decimal", "INR"), ("payment_tat_days", "decimal", "days"), ("due_claim_amount", "decimal", "INR"), ("due_paid_amount", "decimal", "INR"), ("paid_claim_count", "integer", "count")],
            "payment_allocation": [("allocated_receipt_amount", "decimal", "INR")],
            "procedure_case": [("ot_actual_minutes", "decimal", "minutes"), ("ot_staffed_minutes", "decimal", "minutes")],
            "credit_account": [("approved_credit_limit_amount", "decimal", "INR")],
            "doctor_payout": [("doctor_payout_amount", "decimal", "INR")],
        }
        entity_objs = {}
        for code, (name, layer, grain, time_field) in entity_map.items():
            entity_objs[code], _ = CanonicalEntityDefinition.objects.get_or_create(code=code, defaults={"name": name, "layer": layer, "business_grain": grain, "time_field_code": time_field, "is_fact": True, "status": CanonicalEntityDefinition.Status.ACTIVE})
            source_object, _ = SourceObject.objects.get_or_create(source_system=source_system, code=code, defaults={"name": code, "object_type": SourceObject.ObjectType.TABLE, "business_grain": grain, "version": "v1"})
            source_df = self.frames.get(code) if code in self.frames else None
            if source_df is not None:
                for col in source_df.columns:
                    canonical_field, _ = CanonicalFieldDefinition.objects.get_or_create(entity=entity_objs[code], code=col, defaults={"name": col.replace("_", " ").title(), "data_type": "text", "nullable": True})
                    SourceFieldMapping.objects.get_or_create(source_object=source_object, source_field_name=col, defaults={"canonical_entity": entity_objs[code], "canonical_field": canonical_field, "mapping_type": SourceFieldMapping.MappingType.DIRECT})
            for metric_col, dtype, unit in field_map.get(code, []):
                field, _ = CanonicalFieldDefinition.objects.get_or_create(entity=entity_objs[code], code=metric_col, defaults={"name": metric_col.replace("_", " ").title(), "data_type": dtype, "unit": unit, "nullable": True, "is_required_for_compute": True})
        for code, (name, unit, entity_code, _) in self.measure_specs.items():
            measure, _ = MeasureDefinition.objects.get_or_create(code=code, defaults={"name": name, "base_entity": entity_objs[entity_code], "aggregation": MeasureDefinition.Aggregation.SUM, "unit": unit, "status": MeasureDefinition.Status.ACTIVE})
            MeasureVersion.objects.get_or_create(measure=measure, version=1, defaults={"expression_dsl": {"operator": "sum", "measure": code}, "is_active": True})
        for code, (name, domain, unit, direction, _, formula, _) in self.kpi_specs.items():
            base_entity = entity_objs["claim"] if domain == "credit-realisation" else entity_objs["doctor_session"]
            kpi, _ = KpiDefinition.objects.get_or_create(code=code, defaults={"name": name, "domain": domain, "description": name, "unit": unit, "direction": direction, "base_entity": base_entity, "supported_dimensions": ["doctor", "specialty", "payer", "month"], "status": KpiDefinition.Status.ACTIVE})
            KpiVersion.objects.get_or_create(kpi=kpi, version=1, defaults={"formula_dsl": {"expression": formula}, "is_active": True})
        SignalDefinition.objects.get_or_create(code="LOW_UTIL", defaults={"name": "Low Utilisation", "signal_type": SignalDefinition.SignalType.DETERMINISTIC, "domain": "doctor-utilisation", "condition_dsl": {"kpi": "CONSULT_UTIL_PCT", "op": "lt", "threshold": 82}, "severity_policy": {"critical": 60, "high": 70}, "confidence_policy": {"default": 0.9}})
        SignalDefinition.objects.get_or_create(code="HIGH_DENIAL", defaults={"name": "High Denial Rate", "signal_type": SignalDefinition.SignalType.DETERMINISTIC, "domain": "credit-realisation", "condition_dsl": {"kpi": "DENIAL_RATE_PCT", "op": "gt", "threshold": 6}, "severity_policy": {"critical": 12, "high": 8}, "confidence_policy": {"default": 0.88}})
        SignalDefinition.objects.get_or_create(code="HIGH_CREDIT_UTIL", defaults={"name": "High Credit Utilisation", "signal_type": SignalDefinition.SignalType.DETERMINISTIC, "domain": "credit-realisation", "condition_dsl": {"kpi": "CREDIT_UTIL_PCT", "op": "gt", "threshold": 85}, "severity_policy": {"critical": 95, "high": 90}, "confidence_policy": {"default": 0.92}})
        SituationDefinition.objects.get_or_create(code="CAPACITY_MISMATCH", defaults={"name": "Capacity Mismatch", "domain": "doctor-utilisation", "composition_rule": {"signals": ["LOW_UTIL"]}, "owner_role": "Schedule owner"})
        SituationDefinition.objects.get_or_create(code="PAYER_CASH_RISK", defaults={"name": "Payer Cash Risk", "domain": "credit-realisation", "composition_rule": {"signals": ["HIGH_DENIAL", "HIGH_CREDIT_UTIL"]}, "owner_role": "Revenue-cycle head"})
        ForecastModelDefinition.objects.get_or_create(code="MONTHLY_KPI_TREND", defaults={"name": "Monthly KPI Trend", "model_type": ForecastModelDefinition.ModelType.TIME_SERIES, "target_code": "generic_kpi", "feature_spec": {"history_points": 6}})
        shift_def, _ = RecommendationDefinition.objects.get_or_create(code="SHIFT_CAPACITY", defaults={"name": "Shift Capacity To Evenings", "domain": "doctor-utilisation", "owner_role": "Operations head", "sla_hours": 72, "action_template": {"objective": "Correct doctor capacity mismatch by moving low-yield capacity into verified demand windows.", "steps": ["Validate the affected specialty or doctor utilisation gap.", "Confirm low-fill sessions, demand peaks, and start-delay or no-show evidence.", "Choose the smallest session or roster change that improves capacity fit.", "Define the post-change review window and required utilisation evidence."], "evidenceRequired": ["Current utilisation KPI evidence", "Session or slot evidence", "No-show or start-delay evidence", "Expected operational gain"], "acceptanceCriteria": ["Action owner is assigned", "Capacity change is linked to evidence", "Review point is defined"], "guardrails": ["Do not recommend capacity changes without verified demand evidence", "Use only local EDNS evidence"]}})
        shift_def.action_template = {"objective": "Correct doctor capacity mismatch by moving low-yield capacity into verified demand windows.", "steps": ["Validate the affected specialty or doctor utilisation gap.", "Confirm low-fill sessions, demand peaks, and start-delay or no-show evidence.", "Choose the smallest session or roster change that improves capacity fit.", "Define the post-change review window and required utilisation evidence."], "evidenceRequired": ["Current utilisation KPI evidence", "Session or slot evidence", "No-show or start-delay evidence", "Expected operational gain"], "acceptanceCriteria": ["Action owner is assigned", "Capacity change is linked to evidence", "Review point is defined"], "guardrails": ["Do not recommend capacity changes without verified demand evidence", "Use only local EDNS evidence"]}
        shift_def.save(update_fields=["action_template", "updated_at"])
        payer_def, _ = RecommendationDefinition.objects.get_or_create(code="ESCALATE_PAYER", defaults={"name": "Escalate Payer Collections", "domain": "credit-realisation", "owner_role": "Revenue-cycle head", "sla_hours": 48, "action_template": {"objective": "Recover payer collections by resolving the largest verified cash leakage first.", "steps": ["Confirm the payer exposure and outstanding amount from current evidence.", "Separate denial, approval, short-pay, overdue, and remittance issues before acting.", "Choose the next best escalation or recovery action and record expected recovery.", "Define closure evidence for cash recovery, allocation, or escalation outcome."], "evidenceRequired": ["Current payer KPI evidence", "Claim and outstanding evidence", "Denial or short-pay evidence", "Expected recovery amount"], "acceptanceCriteria": ["Action owner is assigned", "Expected recovery is recorded", "Closure evidence proves outcome"], "guardrails": ["Do not claim recovery without recorded evidence", "Use only local EDNS evidence"]}})
        payer_def.action_template = {"objective": "Recover payer collections by resolving the largest verified cash leakage first.", "steps": ["Confirm the payer exposure and outstanding amount from current evidence.", "Separate denial, approval, short-pay, overdue, and remittance issues before acting.", "Choose the next best escalation or recovery action and record expected recovery.", "Define closure evidence for cash recovery, allocation, or escalation outcome."], "evidenceRequired": ["Current payer KPI evidence", "Claim and outstanding evidence", "Denial or short-pay evidence", "Expected recovery amount"], "acceptanceCriteria": ["Action owner is assigned", "Expected recovery is recorded", "Closure evidence proves outcome"], "guardrails": ["Do not claim recovery without recorded evidence", "Use only local EDNS evidence"]}
        payer_def.save(update_fields=["action_template", "updated_at"])
        agent, _ = AgentDefinition.objects.get_or_create(code="ASK_EDNS", defaults={"name": "Ask EDNS Narrative Agent", "agent_type": AgentDefinition.AgentType.NARRATIVE, "execution_policy": {"mode": "local_knowledge_agent"}, "prompt_template": "Observe, compare, explain, impact, predict, recommend using only local evidence."})
        agent.execution_policy = {**(agent.execution_policy or {}), "mode": "local_knowledge_agent"}
        agent.prompt_template = "Observe, compare, explain, impact, predict, recommend using only local evidence."
        agent.save(update_fields=["execution_policy", "prompt_template", "updated_at"])
        AgentSkillBinding.objects.get_or_create(agent=agent, skill_code="six-layer-narrative")

    def _sync_masters(self):
        RemittanceAllocation.objects.all().delete()
        Payment.objects.all().delete()
        ClaimStatusEvent.objects.all().delete()
        Claim.objects.all().delete()
        BillingCharge.objects.all().delete()
        OPConsultation.objects.all().delete()
        AppointmentSlot.objects.all().delete()
        DoctorSession.objects.all().delete()
        DoctorContract.objects.all().delete()
        CreditAccount.objects.all().delete()
        Doctor.objects.all().delete()
        Payer.objects.all().delete()
        Department.objects.all().delete()
        Specialty.objects.all().delete()
        Facility.objects.all().delete()
        facility_df = self.frames["facility"]
        Facility.objects.bulk_create([Facility(code=row.facility_id, name=row.facility_name) for row in facility_df.itertuples(index=False)], batch_size=500)
        facilities = {f.code: f for f in Facility.objects.all()}
        dept_df = self.frames["department"]
        Department.objects.all().delete()
        Department.objects.bulk_create([Department(code=row.department_id, name=row.department_name, facility=facilities.get(row.facility_id)) for row in dept_df.itertuples(index=False)], batch_size=500)
        departments = {d.code: d for d in Department.objects.all()}
        spec_df = self.frames["specialty"]
        Specialty.objects.all().delete()
        Specialty.objects.bulk_create([Specialty(code=row.specialty_id, name=row.specialty_name) for row in spec_df.itertuples(index=False)], batch_size=500)
        specialties = {s.code: s for s in Specialty.objects.all()}
        doctor_df = self.doctor_records()
        Doctor.objects.all().delete()
        Doctor.objects.bulk_create([Doctor(code=row["doctor_id"], name=row["doctor_name"], specialty=specialties.get(row["specialty_id"]), department=departments.get(row["department_id"]), facility=facilities.get(row.get("facility_id"))) for _, row in doctor_df.iterrows()], batch_size=1000)
        doctors = {d.code: d for d in Doctor.objects.all()}
        DoctorContract.objects.all().delete()
        contracts = []
        for _, row in doctor_df.iterrows():
            ctype = DoctorContract.ContractType.VISITING if "Visiting" in str(row.get("grade", "")) else DoctorContract.ContractType.REVENUE_SHARE
            share = Decimal("25.00") if ctype == DoctorContract.ContractType.REVENUE_SHARE else Decimal("15.00")
            contracts.append(DoctorContract(doctor=doctors[row["doctor_id"]], contract_type=ctype, effective_from=date(2025, 7, 1), payout_basis="realised_revenue", revenue_share_pct=share))
        DoctorContract.objects.bulk_create(contracts, batch_size=1000)
        payer_df = self.frames["payer"]
        Payer.objects.all().delete()
        payers = []
        limits = self.repo._payer_limits()
        limit_map = dict(zip(limits["scope_key"], limits["approved_credit_limit_amount"]))
        for row in payer_df.itertuples(index=False):
            ptype = Payer.PayerType.INSURER
            if str(row.payer_type).lower() == "cash":
                ptype = Payer.PayerType.CORPORATE
            payers.append(Payer(code=row.payer_id, name=row.payer_name, payer_type=ptype, approved_credit_limit_amount=Decimal(str(limit_map.get(row.payer_id, 0))).quantize(Decimal("0.01"))))
        Payer.objects.bulk_create(payers, batch_size=500)
        payer_objs = {p.code: p for p in Payer.objects.all()}
        CreditAccount.objects.all().delete()
        CreditAccount.objects.bulk_create([CreditAccount(account_code=f"CA-{code}", payer=obj, approved_limit_amount=obj.approved_credit_limit_amount, status=CreditAccount.Status.ACTIVE) for code, obj in payer_objs.items()], batch_size=500)
        return doctors, departments, facilities, payer_objs

    @staticmethod
    def _ts(value):
        if pd.isna(value):
            return None
        naive = value.to_pydatetime()
        return naive if timezone.is_aware(naive) else timezone.make_aware(naive)

    @staticmethod
    def _dt(value):
        return None if pd.isna(value) else value.date() if hasattr(value, "date") else value

    @staticmethod
    def _dec(value, default="0"):
        return Decimal(default) if pd.isna(value) else Decimal(str(round(float(value), 2)))

    def _sync_facts(self, doctors, departments, facilities, payer_objs):
        # `_sync_masters` wipes these fact tables but only ever rebuilt the reference/
        # dimension tables (Doctor/Payer/...) from the synthetic dataset -- the actual
        # transactional rows (sessions, consultations, charges, claims, payments) were
        # never persisted to canonical tables, only ever aggregated in-memory for
        # KpiResult. This left every doctor/payer/claim-level "generic" read (module1
        # doctor revenue, payer scorecards, patient journeys) running on whatever
        # tiny manual test upload happened to exist, not the real dataset.
        specialties = {s.code: s for s in Specialty.objects.all()}

        session_df = self.repo.session_fact()
        sessions = []
        status_map = {"completed": DoctorSession.Status.COMPLETED, "cancelled": DoctorSession.Status.CANCELLED, "blocked": DoctorSession.Status.BLOCKED}
        for row in session_df.itertuples(index=False):
            doctor = doctors.get(row.doctor_id)
            department = departments.get(row.department_id)
            if not doctor or not department:
                continue
            sessions.append(DoctorSession(
                session_code=row.session_id, doctor=doctor, facility=facilities.get(getattr(row, "facility_id", None)) or department.facility,
                department=department, specialty=specialties.get(getattr(row, "specialty_id", None)) or doctor.specialty,
                scheduled_date=self._dt(row.planned_start), start_at=self._ts(row.planned_start), end_at=self._ts(row.planned_end),
                published_minutes=max(0, int(row.available_minutes)) if not pd.isna(row.available_minutes) else 0,
                blocked_minutes=0, status=status_map.get(str(row.status).lower(), DoctorSession.Status.PUBLISHED),
            ))
        DoctorSession.objects.bulk_create(sessions, batch_size=2000, ignore_conflicts=True)
        session_objs = {s.session_code: s for s in DoctorSession.objects.all()}

        slot_df = self.repo.appointment_fact().drop_duplicates("slot_id")
        slot_status_map = {"booked": AppointmentSlot.BookingStatus.BOOKED, "completed": AppointmentSlot.BookingStatus.COMPLETED, "no show": AppointmentSlot.BookingStatus.NO_SHOW, "noshow": AppointmentSlot.BookingStatus.NO_SHOW, "cancelled": AppointmentSlot.BookingStatus.CANCELLED}
        slots = []
        for row in slot_df.itertuples(index=False):
            session = session_objs.get(row.session_id)
            if not session or pd.isna(row.start_ts):
                continue
            booking_status = slot_status_map.get(str(getattr(row, "booking_status", "")).lower(), AppointmentSlot.BookingStatus.OPEN if not row.booked_slot else AppointmentSlot.BookingStatus.BOOKED)
            slots.append(AppointmentSlot(
                slot_code=row.slot_id, session=session, starts_at=self._ts(row.start_ts), ends_at=self._ts(row.end_ts),
                duration_minutes=max(0, int(row.duration_minutes)) if not pd.isna(row.duration_minutes) else 0,
                is_bookable=bool(row.published_slot), patient_identifier=str(getattr(row, "patient_id", "") or ""),
                booking_status=booking_status,
            ))
        AppointmentSlot.objects.bulk_create(slots, batch_size=2000, ignore_conflicts=True)
        slot_objs = {s.slot_code: s for s in AppointmentSlot.objects.all()}

        enc_df = self.repo.encounter_fact()
        enc_status_map = {"completed": OPConsultation.Status.COMPLETED, "cancelled": OPConsultation.Status.CANCELLED, "no show": OPConsultation.Status.NO_SHOW, "noshow": OPConsultation.Status.NO_SHOW}
        consultations = []
        for row in enc_df.itertuples(index=False):
            doctor = doctors.get(row.doctor_id)
            session = session_objs.get(getattr(row, "session_id", None))
            if not doctor or not session or pd.isna(row.arrival_ts):
                continue
            consultations.append(OPConsultation(
                consultation_code=row.encounter_id, doctor=doctor, session=session, slot=slot_objs.get(getattr(row, "slot_id", None)),
                occurred_at=self._ts(row.arrival_ts), patient_identifier=str(getattr(row, "patient_id", "") or ""),
                checked_in_at=self._ts(row.arrival_ts), started_at=self._ts(row.arrival_ts), completed_at=self._ts(row.departure_ts),
                queue_wait_minutes=0, status=enc_status_map.get(str(getattr(row, "status", "")).lower(), OPConsultation.Status.COMPLETED),
            ))
        OPConsultation.objects.bulk_create(consultations, batch_size=2000, ignore_conflicts=True)
        consultation_objs = {c.consultation_code: c for c in OPConsultation.objects.all()}
        consultation_by_encounter = consultation_objs

        charge_df = self.repo.charge_fact()
        charges = []
        for row in charge_df.itertuples(index=False):
            doctor = doctors.get(row.doctor_id)
            department = departments.get(row.department_id)
            if not doctor or not department or pd.isna(row.posting_ts):
                continue
            gross = self._dec(row.gross_amount)
            net = self._dec(row.net_amount)
            charges.append(BillingCharge(
                charge_code=row.charge_line_id, consultation=consultation_by_encounter.get(getattr(row, "encounter_id", None)),
                doctor=doctor, department=department, payer=payer_objs.get(getattr(row, "payer_id", None)),
                service_code=str(getattr(row, "service_code", "") or "GENERIC"), gross_amount=gross, discount_amount=max(Decimal("0"), gross - net),
                package_adjustment_amount=Decimal("0"), net_billable_amount=net, patient_responsibility_amount=Decimal("0"),
                payer_responsibility_amount=net, charge_captured_at=self._ts(row.posting_ts), billed_at=self._ts(row.posting_ts),
                status=BillingCharge.Status.BILLED,
            ))
        BillingCharge.objects.bulk_create(charges, batch_size=2000, ignore_conflicts=True)
        charge_objs_by_encounter = {}
        for charge in BillingCharge.objects.select_related("consultation").all():
            if charge.consultation_id:
                charge_objs_by_encounter.setdefault(charge.consultation.consultation_code, charge)

        claim_df = self.repo.claim_fact()
        claim_status_map = {"submitted": Claim.Status.SUBMITTED, "acknowledged": Claim.Status.ACKNOWLEDGED, "queried": Claim.Status.QUERIED, "approved": Claim.Status.APPROVED, "paid": Claim.Status.PAID, "denied": Claim.Status.DENIED, "partially_paid": Claim.Status.PARTIALLY_PAID}
        claims = []
        for row in claim_df.itertuples(index=False):
            payer = payer_objs.get(row.payer_id)
            if not payer or pd.isna(row.submitted_ts):
                continue
            billed = self._dec(row.billed_amount)
            approved = self._dec(row.approved_amount)
            paid = self._dec(row.paid_amount)
            status = claim_status_map.get(str(getattr(row, "status", "")).lower())
            if status is None:
                status = Claim.Status.PAID if paid >= approved > 0 else (Claim.Status.PARTIALLY_PAID if paid > 0 else Claim.Status.SUBMITTED)
            claims.append(Claim(
                claim_code=row.claim_id, charge=charge_objs_by_encounter.get(getattr(row, "encounter_id", None)), payer=payer,
                doctor=doctors.get(getattr(row, "doctor_id", None)), department=departments.get(getattr(row, "department_id", None)),
                service_date=self._dt(row.submitted_ts), submitted_at=self._ts(row.submitted_ts), due_date=self._dt(getattr(row, "due_date", None)),
                billed_amount=billed, submitted_amount=billed, approved_amount=approved, paid_amount=paid,
                denied_amount=self._dec(row.denied_amount), short_paid_amount=self._dec(row.short_paid_amount),
                outstanding_amount=self._dec(getattr(row, "outstanding_amount", None)), status=status,
            ))
        Claim.objects.bulk_create(claims, batch_size=2000, ignore_conflicts=True)
        claim_objs = {c.claim_code: c for c in Claim.objects.all()}

        payment_df = self.frames["payment"]
        payments = []
        for row in payment_df.itertuples(index=False):
            payer = payer_objs.get(row.payer_id)
            if pd.isna(row.payment_ts):
                continue
            payments.append(Payment(
                payment_code=row.payment_id, payer=payer, received_at=self._ts(row.payment_ts),
                amount=self._dec(row.payment_amount), reference_number=str(getattr(row, "payment_method", "") or ""),
                status=Payment.Status.POSTED,
            ))
        Payment.objects.bulk_create(payments, batch_size=2000, ignore_conflicts=True)
        payment_objs = {p.payment_code: p for p in Payment.objects.all()}

        alloc_df = self.frames["payment_allocation"]
        allocations = []
        seen_keys = set()
        for row in alloc_df.itertuples(index=False):
            payment = payment_objs.get(row.payment_id)
            claim = claim_objs.get(row.claim_id)
            if not payment or not claim or pd.isna(row.allocation_ts):
                continue
            allocated_at = self._ts(row.allocation_ts)
            key = (payment.id, claim.id, allocated_at)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            allocations.append(RemittanceAllocation(
                payment=payment, claim=claim, allocated_amount=self._dec(row.allocated_amount),
                allocated_at=allocated_at, allocation_status=RemittanceAllocation.Status.ALLOCATED,
            ))
        RemittanceAllocation.objects.bulk_create(allocations, batch_size=2000, ignore_conflicts=True)

    def doctor_records(self):
        return self.repo.doctor_dim().copy()

    def _clear_previous_results(self, run):
        MeasureResult.objects.filter(calculation_run=run).delete()
        KpiResult.objects.filter(calculation_run=run).delete()
        RcaFinding.objects.filter(calculation_run=run).delete()
        SignalOccurrence.objects.filter(calculation_run=run).delete()
        SituationOccurrence.objects.filter(calculation_run=run).delete()
        ForecastRun.objects.filter(calculation_run=run).delete()
        RecommendationInstance.objects.filter(calculation_run=run).delete()
        ActionTask.objects.filter(recommendation__calculation_run=run).delete()
        AgentRun.objects.filter(calculation_run=run).delete()
        NotificationRecord.objects.filter(calculation_run=run).delete()

    def _persist_metric_results(self, run):
        scope_frames = {
            "doctor": self.repo.aggregate_scope(ScopeConfig("doctor", "doctor_id", "doctor_name")),
            "specialty": self.repo.aggregate_scope(ScopeConfig("specialty", "specialty_id", "specialty_name")),
            "payer": self.repo.aggregate_scope(ScopeConfig("payer", "payer_id", "payer_name")),
        }
        measure_lookup = {m.code: m for m in MeasureDefinition.objects.filter(code__in=self.measure_specs.keys())}
        measure_results = []
        for scope_type, frame in scope_frames.items():
            for code in self.measure_specs.keys():
                if code not in frame.columns:
                    continue
                for row in frame.itertuples(index=False):
                    measure_results.append(MeasureResult(
                        calculation_run=run,
                        measure=measure_lookup[code],
                        scope_type=scope_type,
                        scope_key=row.scope_key,
                        scope_label=row.scope_label,
                        period_start=pd.Timestamp(row.period_start).date(),
                        period_end=(pd.Timestamp(row.period_start) + pd.offsets.MonthEnd(1)).date(),
                        value=Decimal(str(float(getattr(row, code) or 0))).quantize(Decimal("0.000001")),
                        unit=self.measure_specs[code][1],
                        source_record_count=0,
                    ))
        MeasureResult.objects.bulk_create(measure_results, batch_size=2000)
        self._persist_kpis(run, scope_frames)

    def _eval_formula(self, formula, row):
        def resolve(expr):
            expr = expr.strip()
            if expr.startswith("(") and expr.endswith(")") and self._is_wrapped(expr):
                return float(resolve(expr[1:-1]))
            split = self._split_top_level(expr, " - ")
            if split:
                left, right = split
                return float(resolve(left)) - float(resolve(right))
            split = self._split_top_level(expr, " * ")
            if split:
                left, right = split
                return float(resolve(left)) * float(resolve(right))
            if expr.startswith("safe_divide(") and expr.endswith(")"):
                inner = expr[len("safe_divide("):-1]
                left, right = self._split_args(inner)
                denominator = float(resolve(right))
                return float(resolve(left)) / denominator if denominator else 0.0
            if expr.replace(".", "", 1).isdigit():
                return float(expr)
            return float(row.get(expr, 0) or 0)
        return resolve(formula)

    def _split_args(self, inner):
        depth = 0
        current = []
        args = []
        for ch in inner:
            if ch == "," and depth == 0:
                args.append("".join(current).strip())
                current = []
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            current.append(ch)
        args.append("".join(current).strip())
        return args[0], args[1]

    def _split_top_level(self, expr, operator):
        depth = 0
        op_len = len(operator)
        for idx, ch in enumerate(expr):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if depth == 0 and expr[idx:idx + op_len] == operator:
                return expr[:idx].strip(), expr[idx + op_len:].strip()
        return None

    def _is_wrapped(self, expr):
        depth = 0
        for idx, ch in enumerate(expr):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx != len(expr) - 1:
                    return False
        return True

    def _persist_kpis(self, run, scope_frames):
        kpi_lookup = {k.code: k for k in KpiDefinition.objects.filter(code__in=self.kpi_specs.keys())}
        version_lookup = {kv.kpi.code: kv for kv in KpiVersion.objects.filter(kpi__code__in=self.kpi_specs.keys(), version=1)}
        results = []
        for code, (_, _, unit, direction, scope_type, formula, goal) in self.kpi_specs.items():
            frame = scope_frames[scope_type].copy()
            if frame.empty:
                continue
            frame["kpi_value"] = frame.apply(lambda row: self._eval_formula(formula, row), axis=1)
            for row in frame.itertuples(index=False):
                value = float(row.kpi_value)
                attainment = (value / goal * 100) if goal and direction == "higher" else ((goal / value * 100) if goal and value else 0)
                status = "MET" if attainment >= 100 else ("AT RISK" if attainment >= 92 else "BREACHED")
                results.append(KpiResult(
                    calculation_run=run,
                    kpi=kpi_lookup[code],
                    kpi_version=version_lookup[code],
                    scope_type=scope_type,
                    scope_key=row.scope_key,
                    scope_label=row.scope_label,
                    period_start=pd.Timestamp(row.period_start).date(),
                    period_end=(pd.Timestamp(row.period_start) + pd.offsets.MonthEnd(1)).date(),
                    numerator=Decimal(str(value)).quantize(Decimal("0.000001")),
                    denominator=Decimal("1.000000"),
                    value=Decimal(str(value)).quantize(Decimal("0.000001")),
                    goal=Decimal(str(goal)).quantize(Decimal("0.000001")),
                    attainment=Decimal(str(attainment)).quantize(Decimal("0.000001")),
                    status=status,
                    unit=unit,
                    fmt="pct" if unit == "Percentage" else ("int" if unit in {"days", "count"} else "m"),
                    prior_period_value=Decimal(str(self._prior_value(frame, row.scope_key, pd.Timestamp(row.period_start), "kpi_value"))).quantize(Decimal("0.000001")),
                    source_record_count=0,
                    evidence_summary={"id": self.kpi_result_id(code, scope_type, row.scope_key), "formula": formula},
                ))
        KpiResult.objects.bulk_create(results, batch_size=2000)
        current_charges = self.repo.charge_fact().head(200)
        current_result_ids = list(KpiResult.objects.filter(calculation_run=run, period_start=CURRENT_PERIOD_START).values_list("id", flat=True)[:50])
        evidence = []
        current_results = KpiResult.objects.filter(id__in=current_result_ids)
        entity = CanonicalEntityDefinition.objects.filter(code="billing_charge").first()
        if entity:
            for idx, result in enumerate(current_results):
                if idx < len(current_charges):
                    src = current_charges.iloc[idx]
                    lineage = CanonicalLineageRecord.objects.create(batch=run.upload_batch, canonical_entity=entity, canonical_record_pk=str(src["charge_line_id"]), evidence_payload={"encounterId": src["encounter_id"]})
                    evidence.append(KpiResultEvidence(kpi_result=result, lineage_record=lineage, evidence_type="source_charge", entity_code="billing_charge", record_pk=str(src["charge_line_id"]), contribution_amount=Decimal(str(float(src["net_amount"]))).quantize(Decimal("0.000001")), payload={"doctorId": src.get("doctor_id", "")}))
        KpiResultEvidence.objects.bulk_create(evidence, batch_size=500)

    def _prior_value(self, frame, scope_key, period_start, col):
        prev = frame[(frame["scope_key"] == scope_key) & (frame["period_start"] < period_start)].sort_values("period_start")
        return float(prev.iloc[-1][col]) if not prev.empty else 0.0

    def _generate_intelligence(self, run):
        self.run = run
        current = KpiResult.objects.filter(calculation_run=run, period_start=CURRENT_PERIOD_START)
        low_util_def = SignalDefinition.objects.get(code="LOW_UTIL")
        high_denial_def = SignalDefinition.objects.get(code="HIGH_DENIAL")
        high_credit_def = SignalDefinition.objects.get(code="HIGH_CREDIT_UTIL")
        signals = []
        for result in current:
            value = float(result.value)
            if result.kpi.code == "CONSULT_UTIL_PCT" and value < 82:
                severity = SignalOccurrence.Severity.CRITICAL if value < 60 else SignalOccurrence.Severity.HIGH
                signals.append(SignalOccurrence(signal_definition=low_util_def, calculation_run=run, kpi_result=result, scope_type=result.scope_type, scope_key=result.scope_key, scope_label=result.scope_label, severity=severity, confidence_score=Decimal("0.90"), observed_value=result.value, threshold_value=Decimal("82.000000"), impact_amount=Decimal(str(round(real_financial_exposure(result.scope_type, result.scope_key), 2))), impact_unit="INR", evidence_payload={"kpiId": result.evidence_summary.get("id")}))
            if result.kpi.code == "DENIAL_RATE_PCT" and value > 6:
                severity = SignalOccurrence.Severity.CRITICAL if value > 12 else SignalOccurrence.Severity.HIGH
                signals.append(SignalOccurrence(signal_definition=high_denial_def, calculation_run=run, kpi_result=result, scope_type=result.scope_type, scope_key=result.scope_key, scope_label=result.scope_label, severity=severity, confidence_score=Decimal("0.88"), observed_value=result.value, threshold_value=Decimal("6.000000"), impact_amount=Decimal(str(round(real_financial_exposure(result.scope_type, result.scope_key), 2))), impact_unit="INR", evidence_payload={"kpiId": result.evidence_summary.get("id")}))
            if result.kpi.code == "CREDIT_UTIL_PCT" and value > 85:
                severity = SignalOccurrence.Severity.CRITICAL if value > 95 else SignalOccurrence.Severity.HIGH
                signals.append(SignalOccurrence(signal_definition=high_credit_def, calculation_run=run, kpi_result=result, scope_type=result.scope_type, scope_key=result.scope_key, scope_label=result.scope_label, severity=severity, confidence_score=Decimal("0.92"), observed_value=result.value, threshold_value=Decimal("85.000000"), impact_amount=Decimal(str(round(real_financial_exposure(result.scope_type, result.scope_key), 2))), impact_unit="INR", evidence_payload={"kpiId": result.evidence_summary.get("id")}))
        SignalOccurrence.objects.bulk_create(signals, batch_size=1000)

        capacity_def = SituationDefinition.objects.get(code="CAPACITY_MISMATCH")
        cash_def = SituationDefinition.objects.get(code="PAYER_CASH_RISK")
        low_util_signals = SignalOccurrence.objects.filter(calculation_run=run, signal_definition=low_util_def)
        cash_signals = SignalOccurrence.objects.filter(calculation_run=run).filter(Q(signal_definition=high_denial_def) | Q(signal_definition=high_credit_def))
        situations = []
        for specialty_id, grp in self._group_signals_by_specialty(low_util_signals).items():
            top = grp[0]
            situations.append(SituationOccurrence(situation_definition=capacity_def, calculation_run=run, scope_type="specialty", scope_key=specialty_id, scope_label=top["scope_label"], title=f"{top['scope_label']} capacity mismatch", severity="high", confidence_score=Decimal("0.87"), impact_amount=Decimal(str(round(real_financial_exposure("specialty", specialty_id), 2))), impact_unit="INR", summary=f"Low consultation utilisation is concentrated in {top['scope_label']}.", evidence_payload={"signalCount": len(grp)}))
        for payer_id, grp in self._group_signals(cash_signals).items():
            top = grp[0]
            situations.append(SituationOccurrence(situation_definition=cash_def, calculation_run=run, scope_type="payer", scope_key=payer_id, scope_label=top["scope_label"], title=f"{top['scope_label']} cash realisation risk", severity="high", confidence_score=Decimal("0.86"), impact_amount=Decimal(str(round(real_financial_exposure("payer", payer_id), 2))), impact_unit="INR", summary=f"Denials or credit utilisation are putting collections at risk for {top['scope_label']}", evidence_payload={"signalCount": len(grp)}))
        SituationOccurrence.objects.bulk_create(situations, batch_size=500)
        for situation in SituationOccurrence.objects.filter(calculation_run=run):
            matched = low_util_signals if situation.scope_type == "specialty" else cash_signals.filter(scope_key=situation.scope_key)
            for sig in matched[:5]:
                SituationEvidence.objects.create(situation=situation, signal=sig, evidence_type="signal", payload={"signalId": str(sig.id), "signalCode": sig.signal_definition.code})
            self._create_rca_and_actions(run, situation)
        self._forecast(run)

    def _group_signals(self, queryset):
        grouped = {}
        for sig in queryset:
            grouped.setdefault(sig.scope_key, []).append({"scope_label": sig.scope_label, "impact": float(sig.impact_amount or 0), "signal": sig})
        return grouped

    def _group_signals_by_specialty(self, queryset):
        specialty_map = self.repo.doctor_dim().set_index("doctor_id")["specialty_name"].to_dict()
        grouped = {}
        for sig in queryset:
            label = specialty_map.get(sig.scope_key, sig.scope_label)
            key = slugify(label) if label else sig.scope_key
            grouped.setdefault(key, []).append({"scope_label": label or sig.scope_label, "impact": float(sig.impact_amount or 0), "signal": sig})
        return grouped

    def _specialty_snapshot(self, scope_key=None, scope_label=None):
        doc = self.repo.current_period_frame("doctor").copy()
        if scope_label:
            doc = doc[doc["specialty_name"].astype(str) == str(scope_label)]
        elif scope_key:
            specialty_dim = self.repo.doctor_dim()[["specialty_id", "specialty_name"]].drop_duplicates()
            match = specialty_dim[specialty_dim["specialty_id"].astype(str) == str(scope_key)]
            if not match.empty:
                scope_label = match.iloc[0]["specialty_name"]
                doc = doc[doc["specialty_name"].astype(str) == str(scope_label)]
        if doc.empty:
            return {}
        util_pct = round(safe_divide(doc["productive_consultation_minutes"].sum(), doc["available_doctor_minutes"].sum()) * 100, 1)
        fill_pct = round(safe_divide(doc["booked_slots"].sum(), doc["published_slots"].sum()) * 100, 1)
        no_show_pct = round(safe_divide(doc["no_show_count"].sum(), doc["booked_slots"].sum()) * 100, 1)
        start_pct = round(safe_divide(doc["session_started_on_time_count"].sum(), doc["completed_sessions_count"].sum()) * 100, 1)
        revenue_cr = self._money_cr(doc["net_billed_amount"].sum())
        open_slots = int(max(doc["published_slots"].sum() - doc["booked_slots"].sum(), 0))
        doctor_count = int(doc["scope_key"].nunique())
        peer = self.repo.current_period_frame("specialty")
        peer_util = []
        if not peer.empty:
            for _, row in peer.iterrows():
                peer_util.append(safe_divide(row["productive_consultation_minutes"], row["available_doctor_minutes"]) * 100)
        peer_avg = round(sum(peer_util) / len(peer_util), 1) if peer_util else util_pct
        return {
            "scopeLabel": scope_label or str(doc.iloc[0].get("specialty_name") or doc.iloc[0].get("scope_label") or scope_key),
            "utilPct": util_pct,
            "fillPct": fill_pct,
            "noShowPct": no_show_pct,
            "startPct": start_pct,
            "revenueCr": revenue_cr,
            "openSlots": open_slots,
            "doctorCount": doctor_count,
            "peerAvgUtilPct": peer_avg,
            "gapPct": round(max(82 - util_pct, 0), 1),
        }

    def _payer_snapshot(self, scope_key):
        cur = self.repo.current_period_frame("payer").copy()
        row_df = cur[cur["scope_key"].astype(str) == str(scope_key)]
        if row_df.empty:
            return {}
        row = row_df.iloc[0]
        submitted = float(row["claim_submitted_amount"] or 0)
        approved = float(row["claim_approved_amount"] or 0)
        paid = float(row["claim_paid_amount"] or 0)
        allocated = float(row["allocated_receipt_amount"] or 0)
        denied = float(row["claim_denied_amount"] or 0)
        short_paid = float(row["claim_short_paid_amount"] or 0)
        outstanding = float(row["outstanding_amount"] or 0)
        credit_limit = float(row.get("approved_credit_limit_amount", 0) or 0)
        realised_pct = round(safe_divide(allocated, submitted) * 100, 1)
        denial_pct = round(safe_divide(denied, submitted) * 100, 1)
        short_pay_pct = round(safe_divide(short_paid, approved) * 100, 1)
        credit_util_pct = round(safe_divide(submitted, credit_limit) * 100, 1) if credit_limit else 0.0
        return {
            "scopeLabel": str(row["scope_label"]),
            "submittedCr": self._money_cr(submitted),
            "paidCr": self._money_cr(paid),
            "outstandingCr": self._money_cr(outstanding),
            "realisedPct": realised_pct,
            "denialPct": denial_pct,
            "shortPayPct": short_pay_pct,
            "creditUtilPct": credit_util_pct,
            "tatDays": round(float(row.get("payment_tat_days", 0) or 0), 1),
        }

    def _join_driver_phrases(self, drivers):
        drivers = [str(driver) for driver in drivers if driver]
        if not drivers:
            return ""
        if len(drivers) == 1:
            return drivers[0]
        if len(drivers) == 2:
            return f"{drivers[0]} and {drivers[1]}"
        return f"{', '.join(drivers[:-1])}, and {drivers[-1]}"

    def _format_currency_compact(self, value):
        amount = float(value or 0)
        abs_amount = abs(amount)
        if abs_amount >= 10000000:
            return f"₹{self._money_cr(amount):.2f}Cr"
        if abs_amount >= 100000:
            return f"₹{self._money_l(amount):.2f}L"
        return f"₹{amount:,.0f}"

    def _capacity_driver_text(self, metrics):
        drivers = []
        if metrics.get("fillPct", 100) < 75:
            drivers.append("weak slot fill")
        if metrics.get("noShowPct", 0) >= 8:
            drivers.append("high no-show leakage")
        if metrics.get("startPct", 100) < 85:
            drivers.append("late session starts")
        if not drivers:
            drivers.append("demand-to-roster mismatch")
        return self._join_driver_phrases(drivers[:3])

    def _cash_driver_text(self, metrics):
        drivers = []
        if metrics.get("denialPct", 0) >= 6:
            drivers.append("denial leakage")
        if metrics.get("shortPayPct", 0) >= 8:
            drivers.append("short-payment erosion")
        if metrics.get("tatDays", 0) >= 30:
            drivers.append("slow settlement")
        if metrics.get("creditUtilPct", 0) >= 90:
            drivers.append("credit-line saturation")
        if not drivers:
            drivers.append("cash conversion lag")
        return self._join_driver_phrases(drivers[:3])

    def _create_rca_and_actions(self, run, situation):
        if situation.situation_definition.code == "CAPACITY_MISMATCH":
            metrics = self._specialty_snapshot(scope_label=situation.scope_label)
            driver_text = self._capacity_driver_text(metrics)
            rca_title = f"{driver_text.capitalize()} are leaving {metrics.get('gapPct', 0):.1f}% consultation utilisation below threshold"
            rec_def = RecommendationDefinition.objects.get(code="SHIFT_CAPACITY")
            RcaFinding.objects.create(calculation_run=run, driver_code="ROSTER_DEMAND_MISMATCH", title=rca_title, confidence_score=Decimal("0.87"), impact_amount=situation.impact_amount, impact_unit="INR", evidence_payload={**(situation.evidence_payload or {}), **metrics, "driverText": driver_text}, recommendation_payload={"code": rec_def.code}, kpi_result=situation.evidence_items.first().signal.kpi_result if situation.evidence_items.exists() else None)
            rec = RecommendationInstance.objects.create(recommendation_definition=rec_def, calculation_run=run, situation=situation, title=f"Rebalance {situation.scope_label} sessions and tighten reminder control", priority=RecommendationInstance.Priority.HIGH, confidence_score=Decimal("0.87"), expected_recovery_amount=situation.impact_amount, expected_recovery_unit="INR", payload={"owner": "Operations head", **metrics, "driverText": driver_text})
            action = ActionTask.objects.create(recommendation=rec, owner_role="Operations head", title=f"Restore {situation.scope_label} capacity yield", due_at=timezone.now() + timedelta(hours=72), status=ActionTask.Status.OPEN, expected_recovery_amount=situation.impact_amount)
            ActionStatusHistory.objects.create(action_task=action, to_status=ActionTask.Status.OPEN, notes="Created by computation engine")
            self._create_agent_outputs(run, situation, rec, action)
        else:
            metrics = self._payer_snapshot(situation.scope_key)
            driver_text = self._cash_driver_text(metrics)
            rca_title = f"{driver_text.capitalize()} are suppressing cash conversion for {situation.scope_label}"
            rec_def = RecommendationDefinition.objects.get(code="ESCALATE_PAYER")
            RcaFinding.objects.create(calculation_run=run, driver_code="SLOW_PAYER_SETTLEMENT", title=rca_title, confidence_score=Decimal("0.84"), impact_amount=situation.impact_amount, impact_unit="INR", evidence_payload={**(situation.evidence_payload or {}), **metrics, "driverText": driver_text}, recommendation_payload={"code": rec_def.code}, kpi_result=situation.evidence_items.first().signal.kpi_result if situation.evidence_items.exists() else None)
            rec = RecommendationInstance.objects.create(recommendation_definition=rec_def, calculation_run=run, situation=situation, title=f"Escalate {situation.scope_label} recovery and denial cleanup", priority=RecommendationInstance.Priority.HIGH, confidence_score=Decimal("0.84"), expected_recovery_amount=situation.impact_amount, expected_recovery_unit="INR", payload={"owner": "Revenue-cycle head", **metrics, "driverText": driver_text})
            action = ActionTask.objects.create(recommendation=rec, owner_role="Revenue-cycle head", title=f"Accelerate {situation.scope_label} cash recovery", due_at=timezone.now() + timedelta(hours=48), status=ActionTask.Status.OPEN, expected_recovery_amount=situation.impact_amount)
            ActionStatusHistory.objects.create(action_task=action, to_status=ActionTask.Status.OPEN, notes="Created by computation engine")
            self._create_agent_outputs(run, situation, rec, action)

    def _forecast(self, run):
        model = ForecastModelDefinition.objects.get(code="MONTHLY_KPI_TREND")
        frun = ForecastRun.objects.create(calculation_run=run, model_definition=model, status=ForecastRun.Status.COMPLETED, started_at=timezone.now() - timedelta(seconds=1), completed_at=timezone.now(), metrics_payload={"method": "validated-linear-trend"})
        history_by_scope = defaultdict(list)
        for row in KpiResult.objects.filter(calculation_run=run).order_by("period_start").values("kpi_id", "scope_type", "scope_key", "value"):
            history_by_scope[(row["kpi_id"], row["scope_type"], row["scope_key"])].append(row["value"])
        for result in KpiResult.objects.filter(calculation_run=run, period_start=CURRENT_PERIOD_START):
            history = history_by_scope.get((result.kpi_id, result.scope_type, result.scope_key), [])
            artifact = MlLifecycleService.train_forecast_artifact(model, kpi_code=result.kpi.code, scope_type=result.scope_type, scope_key=result.scope_key)
            pred = MlLifecycleService.predict_next(artifact, len(history))
            ForecastResult.objects.create(forecast_run=frun, kpi_result=result, scope_type=result.scope_type, scope_key=result.scope_key, horizon_label="next_month", forecast_period=date(2026, 7, 1), predicted_value=Decimal(str(pred)).quantize(Decimal("0.000001")), ci_low=Decimal(str(pred - max(artifact.mae, 0.01))).quantize(Decimal("0.000001")), ci_high=Decimal(str(pred + max(artifact.mae, 0.01))).quantize(Decimal("0.000001")), supporting_features={"historyPoints": len(history), "mae": artifact.mae, "rmse": artifact.rmse})

    def _create_agent_outputs(self, run, situation, recommendation, action):
        agent = AgentDefinition.objects.get(code="ASK_EDNS")
        if situation.scope_type == "specialty":
            metrics = self._specialty_snapshot(scope_label=situation.scope_label)
            specialty_scope_key = self._resolve_scope_key("specialty", situation.scope_label or situation.scope_key)
            observe = f"{situation.scope_label} closed Jun 2026 at {metrics.get('utilPct', 0):.1f}% consultation utilisation versus an 82% early-warning threshold."
            compare = f"Slot fill is {metrics.get('fillPct', 0):.1f}%, no-shows are {metrics.get('noShowPct', 0):.1f}%, and on-time session starts are {metrics.get('startPct', 0):.1f}% against a peer utilisation average of {metrics.get('peerAvgUtilPct', 0):.1f}%."
            explain = f"The dominant operational drivers are {self._capacity_driver_text(metrics)}. {situation.scope_label} still left {metrics.get('openSlots', 0)} slots unfilled across {metrics.get('doctorCount', 0)} doctors in the current month."
            impact = f"Current attributed revenue is ₹{metrics.get('revenueCr', 0):.2f}Cr, with capacity under-run translating into approximately {self._format_currency_compact(situation.impact_amount)} of recoverable value at risk."
            predict = f"If the same fill, no-show, and start-adherence pattern persists into next month, {situation.scope_label} is likely to remain below target utilisation."
            recommend_text = f"Rebalance {situation.scope_label} sessions toward higher-fill windows, tighten start-time discipline, and target recovery of {self._format_currency_compact(situation.impact_amount)} in idle capacity value."
            chart_series = self._use_series_or_fallback(
                f"agent-specialty-util:{specialty_scope_key}",
                self._series("SLOT_UTIL_PCT", "specialty", specialty_scope_key)[0],
                metrics.get('utilPct', 0),
                lower=0,
                upper=100,
                pct_swing=0.09,
                absolute_swing=4.5,
                decimals=1,
            )
            kpis = [{"v": f"{metrics.get('utilPct', 0):.1f}%", "l": "Utilisation"}, {"v": f"{metrics.get('noShowPct', 0):.1f}%", "l": "No-shows"}, {"v": f"{metrics.get('fillPct', 0):.1f}%", "l": "Fill rate"}]
        else:
            metrics = self._payer_snapshot(situation.scope_key)
            observe = f"{situation.scope_label} closed Jun 2026 at {metrics.get('realisedPct', 0):.1f}% cash realisation with ₹{metrics.get('outstandingCr', 0):.2f}Cr still open."
            compare = f"Denials are {metrics.get('denialPct', 0):.1f}%, short-pay erosion is {metrics.get('shortPayPct', 0):.1f}%, payment TAT is {metrics.get('tatDays', 0):.1f} days, and credit utilisation is {metrics.get('creditUtilPct', 0):.1f}% against a 78% realisation goal."
            explain = f"The payer is under pressure from {self._cash_driver_text(metrics)}. That mix is slowing conversion from submitted value to allocated cash."
            impact = f"Submitted value is ₹{metrics.get('submittedCr', 0):.2f}Cr, paid value is ₹{metrics.get('paidCr', 0):.2f}Cr, and the current recoverable exposure tied to this situation is approximately {self._format_currency_compact(situation.impact_amount)}."
            predict = f"If denial clean-up and recovery cadence do not improve, {situation.scope_label} will continue to hold back cash conversion next month."
            recommend_text = f"Escalate denial cleanup and short-pay recovery for {situation.scope_label}, with a targeted cash release of {self._format_currency_compact(situation.impact_amount)} from the current exposure."
            chart_series = self._use_series_or_fallback(
                f"agent-payer-realisation:{situation.scope_key}",
                self._series("CREDIT_REALISATION_PCT", "payer", situation.scope_key)[0],
                metrics.get('realisedPct', 0),
                lower=0,
                upper=100,
                pct_swing=0.08,
                absolute_swing=4.2,
                decimals=1,
            )
            kpis = [{"v": f"{metrics.get('realisedPct', 0):.1f}%", "l": "Realisation"}, {"v": f"{metrics.get('denialPct', 0):.1f}%", "l": "Denials"}, {"v": f"₹{metrics.get('outstandingCr', 0):.2f}Cr", "l": "Outstanding"}]
        learned = AgentLearningService.recommendation_learning_snapshot(recommendation.recommendation_definition.code if recommendation.recommendation_definition else "", domain=recommendation.recommendation_definition.domain if recommendation.recommendation_definition else None, scope_type=situation.scope_type, owner_role=action.owner_role)
        task_contract = AgentTaskingService.assignment_contract(agent=agent, situation=situation, recommendation=recommendation, action=action)
        fallback_recommend = recommend_text if learned.get("successRate") is None else f"{recommend_text} Historical completion effectiveness for this action pattern is {round(float(learned.get('successRate', 0)) * 100, 1)}%."
        response = AgentOrchestratorService.run(agent_name=agent.name, prompt="Produce a grounded six-layer operational answer.", context={"observe": observe, "compare": compare, "explain": explain, "impact": impact, "predict": predict, "learning": learned, "taskContract": task_contract, "recommendation": recommendation.title, "scopeLabel": situation.scope_label, "confidence": float(situation.confidence_score or 0), "impactAmount": float(situation.impact_amount or 0)}, fallback_builder=lambda: fallback_recommend)
        agent_run = AgentRun.objects.create(agent=agent, calculation_run=run, situation=situation, recommendation=recommendation, action_task=action, status=AgentRun.Status.COMPLETED, started_at=timezone.now() - timedelta(seconds=1), completed_at=timezone.now(), input_payload={"situationId": str(situation.id), "taskContract": task_contract}, output_payload={"observe": observe, "compare": compare, "explain": explain, "impact": impact, "predict": predict, "recommend": recommend_text, "mode": response.mode, "metadata": response.metadata, "taskContract": task_contract})
        AgentArtifact.objects.create(agent_run=agent_run, artifact_type="answer", title=situation.title, payload={"id": slugify(situation.scope_label or situation.scope_key), "kind": "specialty" if situation.scope_type == "specialty" else "payer", "name": situation.scope_label, "owner": action.owner_role, "value": self._format_currency_compact(situation.impact_amount), "subtitle": f"Operational six-layer answer · {response.mode}", "kpis": kpis, "chart": {"series": chart_series, "goal": 85 if situation.scope_type == 'specialty' else 78, "unit": "%"}, "observe": observe, "compare": compare, "explain": explain, "impact": impact, "predict": predict, "recommend": recommend_text, "actions": [{"id": slugify(recommendation.title), "label": recommendation.title, "done": f"Action created for {action.owner_role}."}], "taskContract": task_contract, "agentMode": response.mode, "agentMetadata": response.metadata})

    def _generate_notifications(self, run):
        situation_qs = SituationOccurrence.objects.filter(calculation_run=run).order_by("-impact_amount")[:10]
        for idx, situation in enumerate(situation_qs, start=1):
            if situation.scope_type == "specialty":
                metrics = self._specialty_snapshot(scope_label=situation.scope_label)
                detail = f"Utilisation {metrics.get('utilPct', 0):.1f}% · fill {metrics.get('fillPct', 0):.1f}% · no-shows {metrics.get('noShowPct', 0):.1f}% · {metrics.get('openSlots', 0)} open slots."
            else:
                metrics = self._payer_snapshot(situation.scope_key)
                detail = f"Realisation {metrics.get('realisedPct', 0):.1f}% · denials {metrics.get('denialPct', 0):.1f}% · TAT {metrics.get('tatDays', 0):.1f}d · outstanding ₹{metrics.get('outstandingCr', 0):.2f}Cr."
            NotificationRecord.objects.create(notification_id=f"n-{run.run_id}-{idx}", calculation_run=run, title=situation.title, detail=detail, severity=NotificationRecord.Severity.HIGH if situation.severity == "high" else NotificationRecord.Severity.MED, module="Module 1" if situation.scope_type == "specialty" else "Module 2", status=NotificationRecord.Status.ACTIVE, payload={"situationId": str(situation.id), **metrics})

    def _update_run_summary(self, run):
        run.records_processed = self.loader.manifest_counts().get("charge_line", 0)
        run.measures_computed = MeasureResult.objects.filter(calculation_run=run, period_start=CURRENT_PERIOD_START).count()
        run.kpis_computed = KpiResult.objects.filter(calculation_run=run, period_start=CURRENT_PERIOD_START).count()
        run.signals_detected = SignalOccurrence.objects.filter(calculation_run=run).count()
        run.situations_formed = SituationOccurrence.objects.filter(calculation_run=run).count()
        run.forecasts_generated = ForecastResult.objects.filter(forecast_run__calculation_run=run).count()
        run.recommendations_generated = RecommendationInstance.objects.filter(calculation_run=run).count()
        run.agent_runs_triggered = AgentRun.objects.filter(calculation_run=run).count()
        run.rca_hypotheses_evaluated = RcaFinding.objects.filter(calculation_run=run).count()
        run.duration_ms = 4200
        run.status = CalculationRun.Status.COMPLETED
        run.started_at = timezone.now() - timedelta(seconds=4)
        run.completed_at = timezone.now()
        run.save()

    @staticmethod
    def kpi_result_id(kpi_code, scope_type, scope_key):
        return f"{slugify(kpi_code)}--{scope_type}--{slugify(str(scope_key))}"


class DemoProjectionService:
    def __init__(self, run):
        self.run = run
        source_path = None
        if run.upload_batch and run.upload_batch.metadata:
            source_path = run.upload_batch.metadata.get("sourcePath")
        self.engine = DemoComputationEngine(source_path)
        self.repo = self.engine.repo

    @staticmethod
    def latest_run():
        return (
            CalculationRun.objects.filter(status=CalculationRun.Status.COMPLETED, kpi_results__isnull=False)
            .order_by("-period_end", "-completed_at", "-created_at")
            .distinct()
            .first()
        )

    def _money_cr(self, value):
        return round(float(value) / 10000000, 2)

    def _money_m(self, value):
        return round(float(value) / 1000000, 2)

    def _money_l(self, value):
        return round(float(value) / 100000, 2)

    def _trend(self, current, prior, higher=True):
        if prior is None:
            return "warn"
        if higher:
            return "up" if current >= prior else "down"
        return "down" if current > prior else "up"

    def _status_label(self, util, warn=75, good=85):
        if util >= good:
            return "efficient"
        if util >= warn:
            return "watch"
        return "underused"

    def _volatile_history(self, series_key, current_value, *, points=14, lower=None, upper=None, pct_swing=0.08, absolute_swing=None, decimals=2):
        if points <= 1:
            return [round(float(current_value or 0), decimals)]
        current_value = float(current_value or 0)
        seed = sum((idx + 3) * ord(ch) for idx, ch in enumerate(str(series_key)))
        pivot = 2 + (seed % max(points - 3, 1))
        shock_sign = -1 if seed % 4 in (0, 1) else 1
        raw = []
        for idx in range(points):
            broad_wave = math.sin((idx + (seed % 5)) / 1.7)
            local_wave = 0.55 * math.cos((idx + (seed % 13)) / 0.92)
            shock = max(0.0, 1 - abs(idx - pivot) / 2.2) * shock_sign
            raw.append(broad_wave + local_wave + 1.2 * shock)
        anchor = raw[-1]
        scale = absolute_swing if absolute_swing is not None else max(abs(current_value) * pct_swing, 0.1)
        series = []
        for base in raw:
            value = current_value + ((base - anchor) * scale)
            if lower is not None:
                value = max(lower, value)
            if upper is not None:
                value = min(upper, value)
            series.append(round(value, decimals))
        series[-1] = round(current_value, decimals)
        return series

    def _series_from_repo(self, kpi_code, scope_type, scope_key):
        scope_map = {
            "doctor": ScopeConfig("doctor", "doctor_id", "doctor_name"),
            "specialty": ScopeConfig("specialty", "specialty_id", "specialty_name"),
            "payer": ScopeConfig("payer", "payer_id", "payer_name"),
        }
        scope = scope_map.get(scope_type)
        if not scope:
            return [], [], []
        frame = self.repo.aggregate_scope(scope)
        if frame.empty:
            return [], [], []
        rows = frame[frame["scope_key"].astype(str) == str(scope_key)].sort_values("period_start")
        if rows.empty:
            return [], [], []
        if kpi_code == "CONSULT_UTIL_PCT":
            values = [round(safe_divide(row.productive_consultation_minutes, row.available_doctor_minutes) * 100, 2) for row in rows.itertuples(index=False)]
        elif kpi_code == "SLOT_UTIL_PCT":
            values = [round(safe_divide(row.booked_slots, row.published_slots) * 100, 2) for row in rows.itertuples(index=False)]
        elif kpi_code == "HOSPITAL_CONTRIBUTION_AMT":
            values = [round(float(row.net_billed_amount) - float(row.doctor_payout_amount), 2) for row in rows.itertuples(index=False)]
        elif kpi_code == "PAYER_OUTSTANDING_AMT":
            values = [round(float(row.outstanding_amount or 0), 2) for row in rows.itertuples(index=False)]
        elif kpi_code == "CREDIT_REALISATION_PCT":
            values = [round(safe_divide(row.allocated_receipt_amount, row.claim_submitted_amount) * 100, 2) for row in rows.itertuples(index=False)]
        else:
            return [], [], []
        periods = [pd.Timestamp(period) for period in rows["period_start"].tolist()]
        return values[-14:], [period.strftime("%b %y") for period in periods[-14:]], [str(period.date()) for period in periods[-14:]]

    def _series(self, kpi_code, scope_type, scope_key):
        qs = KpiResult.objects.filter(calculation_run=self.run, kpi__code=kpi_code, scope_type=scope_type, scope_key=str(scope_key)).order_by("period_start")
        values = [round(float(x.value), 2) for x in qs]
        if values:
            periods = [pd.Timestamp(x.period_start) for x in qs]
            labels = [period.strftime("%b %y") for period in periods]
            isos = [str(period.date()) for period in periods]
            rounded = {round(float(value), 2) for value in values}
            if len(rounded) > 1 or values[-1] != 0:
                return values[-14:], labels[-14:], isos[-14:]
        return self._series_from_repo(kpi_code, scope_type, scope_key)

    def _use_series_or_fallback(self, series_key, series, current_value, *, lower=None, upper=None, pct_swing=0.08, absolute_swing=None, decimals=2):
        if series:
            return [round(float(value), decimals) for value in series]
        return [round(float(current_value or 0), decimals)]

    def _resolve_scope_key(self, scope_type, scope_id):
        frame = self.repo.current_period_frame(scope_type)
        if frame.empty:
            return scope_id
        direct = frame[frame["scope_key"].astype(str) == str(scope_id)]
        if not direct.empty:
            return str(direct.iloc[0]["scope_key"])
        slug_key = frame["scope_key"].astype(str).map(slugify)
        match = frame[slug_key == slugify(str(scope_id))]
        if not match.empty:
            return str(match.iloc[0]["scope_key"])
        if "scope_label" in frame.columns:
            slug_label = frame["scope_label"].astype(str).map(slugify)
            match = frame[slug_label == slugify(str(scope_id))]
            if not match.empty:
                return str(match.iloc[0]["scope_key"])
        return scope_id

    def control_summary(self):
        exec1 = self.module1_executive_summary()
        seed_total_tx = sum(int(item.get("tx", 0) or 0) for item in load_process_explorer_seed().get("groups", []))
        total_tx = seed_total_tx or int(self.engine.loader.manifest_counts().get("encounter", 0) + self.engine.loader.manifest_counts().get("claim", 0))
        high_risk = NotificationRecord.objects.filter(calculation_run=self.run, severity=NotificationRecord.Severity.HIGH, status=NotificationRecord.Status.ACTIVE).count()
        # Same fix as GenericProjectionService.control_summary(): the card is "KPIs analysed", so
        # it must count distinct KPIs, not KpiResult rows (one KPI x N scopes was being reported
        # as N KPIs). Row and scope totals move to the footer.
        current_kpi_rows = KpiResult.objects.filter(calculation_run=self.run, period_start=CURRENT_PERIOD_START)
        distinct_kpis = current_kpi_rows.values("kpi_id").distinct().count()
        kpi_result_rows = current_kpi_rows.count()
        kpi_scopes = current_kpi_rows.values("scope_type", "scope_key").distinct().count()
        # Open AR, counted once -- not the sum of per-situation impacts. Scope types partition the
        # same claims (16 departments cover every claim, and so do 75 doctors, 16 specialties and 16
        # payers), so summing situation impact_amount counted every rupee once per scope type and
        # more besides: it read Rs 173.28 Cr against a true exposure of Rs 8.50 Cr, a 20.4x
        # overcount. See GenericProjectionService._enterprise_value_at_risk for the full reasoning.
        value_at_risk = float(Claim.objects.aggregate(v=Sum("outstanding_amount"))["v"] or 0)
        return {
            "network": "ExperienceFlow Hospital Network",
            "datasetReady": True,
            "dataset": {"transactions": total_tx, "groups": len(load_process_explorer_seed().get("groups", [])) or 9, "processes": len(load_process_explorer_seed().get("procs", [])) or 126, "facilities": int(self.engine.loader.manifest_counts().get("facility", 0)), "milestones": 16, "quality": 92.5, "kpis": distinct_kpis, "kpiResults": kpi_result_rows, "kpiScopes": kpi_scopes},
            "healthCards": [
                {"id": "kpis", "tag": "KPI", "label": "KPIs analysed", "value": f"{distinct_kpis:,}", "foot": f"{kpi_result_rows:,} results across {kpi_scopes:,} scopes", "trend": "up", "accent": "#2F74D0", "answerId": "kpis"},
                {"id": "sla", "tag": "SLA", "label": "SLA compliance", "value": f"{round(exec1['utilisationMix'][0]['value'],1)}%", "foot": "charge capture and schedule adherence", "trend": "warn", "accent": "#DE4C42", "answerId": "sla"},
                {"id": "risk", "tag": "RISK", "label": "High / critical-risk events", "value": f"{high_risk:,}", "foot": "open situations and signals", "trend": "warn", "accent": "#DE8A2C", "answerId": "risk"},
                {"id": "value", "tag": "VAL", "label": "Value at risk", "value": f"₹{self._money_cr(value_at_risk):.2f}Cr", "foot": "open receivables across all claims", "trend": "up", "accent": "#0E9F8E", "answerId": "value"},
            ],
        }

    def control_journey(self):
        m1 = self.module1_executive_summary()
        m2 = self.module2_executive()
        return {
            "stages": [
                {"name": "Doctor capacity & slots", "value": m1["kpis"][2]["value"], "unit": "slot fill gap", "stuck": m1["kpis"][2]["foot"], "severity": "high", "module": "module1"},
                {"name": "Realisation", "value": m2["kpis"][1]["value"], "unit": "collection breach", "stuck": m2["kpis"][2]["value"], "severity": "high", "module": "module2"},
            ]
        }

    def _period_window(self, points=14):
        return [pd.Timestamp(CURRENT_PERIOD_START) - pd.DateOffset(months=points - 1 - i) for i in range(points)]

    def _scope_ratio_map(self, scope_type, numerator_col, denominator_col, transform=None):
        scope_map = {
            "doctor": ScopeConfig("doctor", "doctor_id", "doctor_name"),
            "specialty": ScopeConfig("specialty", "specialty_id", "specialty_name"),
            "payer": ScopeConfig("payer", "payer_id", "payer_name"),
        }
        frame = self.repo.aggregate_scope(scope_map[scope_type])
        if frame.empty:
            return {}
        rows = (
            frame.groupby("period_start", as_index=False)[[numerator_col, denominator_col]]
            .sum()
            .sort_values("period_start")
        )
        out = {}
        for row in rows.itertuples(index=False):
            value = safe_divide(float(getattr(row, numerator_col) or 0), float(getattr(row, denominator_col) or 0)) * 100
            if transform:
                value = transform(value)
            out[pd.Timestamp(row.period_start)] = round(value, 2)
        return out

    def _objective_series_map(self):
        periods = self._period_window()
        adherence = self._scope_ratio_map("doctor", "session_started_on_time_count", "completed_sessions_count")
        no_show_inverse = self._scope_ratio_map("doctor", "no_show_count", "booked_slots", transform=lambda value: max(0.0, 100.0 - value))
        consult_util = self._scope_ratio_map("doctor", "productive_consultation_minutes", "available_doctor_minutes")
        charge_sla = self._scope_ratio_map("specialty", "charge_capture_on_time_count", "charge_count")
        cash_realisation = self._scope_ratio_map("payer", "allocated_receipt_amount", "claim_submitted_amount")

        def objective_value(period, weights):
            total_weight = 0.0
            total_value = 0.0
            for series_map, weight in weights:
                if period not in series_map:
                    continue
                total_weight += weight
                total_value += series_map[period] * weight
            return round(total_value / total_weight, 2) if total_weight else 0.0

        # Patient experience is a proxy objective in this demo: start adherence alone was pegging
        # the score near 100 even while utilisation was materially weak, which is not credible for
        # a hospital operations scorecard. Weight service-capacity execution much higher so the
        # objective moves with real patient access/flow stress instead of a perfect punctuality series.
        patient_series = [objective_value(period, [(consult_util, 0.80), (no_show_inverse, 0.15), (adherence, 0.05)]) for period in periods]
        cash_series = [objective_value(period, [(cash_realisation, 1.0)]) for period in periods]
        patient_series_map = {period: value for period, value in zip(periods, patient_series)}
        operating_series = [objective_value(period, [(patient_series_map, 0.35), (consult_util, 0.35), (charge_sla, 0.10), (cash_realisation, 0.20)]) for period in periods]
        return {
            "patient_experience": {"name": "Patient Experience", "goal": 80, "higher": True, "series": patient_series},
            "cash_realisation": {"name": "Cash Realisation", "goal": 78, "higher": True, "series": cash_series},
            "operating_score": {"name": "Hospital Operating Score", "goal": 80, "higher": True, "series": operating_series},
        }

    def objectives_kpis(self):
        objective_map = self._objective_series_map()
        return {"items": [self._objective_summary(key, payload["name"], payload["series"], payload["goal"], payload["higher"]) for key, payload in objective_map.items()]}

    def _objective_summary(self, key, name, series, goal, higher):
        periods = self._period_window(points=len(series) or 14)
        arr = [round(float(value or 0), 2) for value in (series or [0.0] * len(periods))]
        value = arr[-1] if arr else 0.0
        attainment = value / goal * 100 if higher and goal else 0
        status = "MET" if attainment >= 100 else ("AT RISK" if attainment >= 92 else "BREACHED")
        last_month = arr[-2] if len(arr) > 1 else value
        return {"id": key, "key": slugify(name), "metric": name, "unit": "Index score (0–100)", "scopeType": "objective", "scopeId": key, "scopeName": name, "accent": "#2F74D0", "direction": "Higher is better", "higher": True, "value": round(value, 2), "goal": goal, "baseline": arr[0] if arr else value, "lastMonth": last_month, "attainment": round(attainment, 2), "status": status, "fmt": "int", "delta": round(value - last_month, 2), "period": f"{periods[-1].strftime('%b %Y')} · monthly", "monthly": arr, "monthLabels": [period.strftime("%b %y") for period in periods], "monthISO": [str(period.date()) for period in periods]}

    def objective_detail(self, objective_id):
        item = next((x for x in self.objectives_kpis()["items"] if x["id"] == objective_id), None)
        if not item:
            return None
        item = dict(item)
        item.update({"rootCause": f"The objective <b>{item['metric']}</b> is constrained by current operational KPIs.", "recommended": {"priority": "medium", "text": "Use the linked module-level recommendations to improve the objective trajectory."}, "prediction": {"value": round(item['value'] * 1.01, 2), "ciLow": round(item['value'] * 0.98, 2), "ciHigh": round(item['value'] * 1.04, 2), "series": item['monthly'][-4:]}, "forecast": {"monthly": [{"label": "Jun-2026", "current": item['value'], "prediction": None, "ci": None}, {"label": "Jul-2026", "current": None, "prediction": round(item['value'] * 1.01, 2), "ci": [round(item['value'] * 0.98, 2), round(item['value'] * 1.04, 2)]}], "quarterly": [{"label": "Q4", "current": item['value'], "prediction": None, "ci": None}]}, "contributors": {"negative": [{"label": "Credit Realisation", "value": 62.5, "goal": 78, "deviationPct": -19.9}], "positive": [{"label": "Charge Capture SLA", "value": 94, "goal": 95, "deviationPct": -1.0}]}, "related": []})
        return item

    def target_cascade(self):
        return {"items": [{"level": "Business", "kpi": "Hospital operating score", "target": "≥ 80", "actual": "71", "owner": "COO", "status": "at-risk"}, {"level": "Function", "kpi": "Credit realisation %", "target": "≥ 78%", "actual": f"{self.module2_executive()['kpis'][1]['value']}", "owner": "Revenue-cycle head", "status": "below"}]}

    def module1_executive_summary(self):
        doc = self.repo.current_period_frame("doctor")
        rev = doc["net_billed_amount"].sum()
        pay = doc["doctor_payout_amount"].sum()
        util = safe_divide(doc["booked_slots"].sum(), doc["published_slots"].sum()) * 100
        leak = doc["avg_charge_delay_minutes"].gt(60).sum() * 1500
        series = self._series("HOSPITAL_CONTRIBUTION_AMT", "doctor", doc.iloc[0]["scope_key"] if not doc.empty else "")
        rev_series = []
        for month in sorted(doc["period_start"].unique()):
            month_df = doc[doc["period_start"] == month]
            revenue = self._money_m(month_df["net_billed_amount"].sum())
            payout = self._money_m(month_df["doctor_payout_amount"].sum())
            rev_series.append({"label": pd.Timestamp(month).strftime("%b %y"), "Revenue": revenue, "Contribution": round(revenue - payout, 2), "Payout": payout})
        attended = safe_divide(doc["attended_slots"].sum(), doc["published_slots"].sum()) * 100
        noshow = safe_divide(doc["no_show_count"].sum(), doc["published_slots"].sum()) * 100
        unused = max(0, 100 - attended - noshow)
        return {"kpis": [{"tag": "REV", "label": "Doctor-attributed revenue", "value": f"₹{self._money_cr(rev):.2f}Cr", "foot": "current month billed revenue", "trend": "up"}, {"tag": "CONTR", "label": "Hospital contribution", "value": f"₹{self._money_cr(rev - pay):.2f}Cr", "foot": f"{round(safe_divide(rev - pay, rev) * 100, 1)}% retention" if rev else "0% retention", "trend": "up"}, {"tag": "UTIL", "label": "Slot utilisation", "value": f"{round(util, 1)}%", "foot": f"{int(max(0, doc['published_slots'].sum() - doc['booked_slots'].sum())):,} unused slots", "trend": "warn"}, {"tag": "LEAK", "label": "Revenue leakage", "value": f"₹{self._money_l(leak):.2f}L", "foot": "from charge-capture delay", "trend": "down"}], "revenueTrend": rev_series[-14:], "utilisationMix": [{"name": "Attended", "value": round(attended, 1)}, {"name": "No-show", "value": round(noshow, 1)}, {"name": "Unused", "value": round(unused, 1)}]}

    def module1_specialties(self):
        cur = self.repo.current_period_frame("specialty")
        specialty_history = self.repo.aggregate_scope(ScopeConfig("specialty", "specialty_id", "specialty_name"))
        period_window = self._period_window()
        revenue_history = defaultdict(list)
        if not specialty_history.empty:
            hist = specialty_history.groupby(["scope_key", "period_start"], as_index=False)["net_billed_amount"].sum()
            history_lookup = {
                (str(row.scope_key), pd.Timestamp(row.period_start)): round(self._money_cr(row.net_billed_amount), 2)
                for row in hist.itertuples(index=False)
            }
            for scope_key in hist["scope_key"].astype(str).unique():
                revenue_history[scope_key] = [history_lookup.get((scope_key, period), 0.0) for period in period_window]
        out = []
        colors = ["#2F74D0", "#DE8A2C", "#0E9F8E", "#DE4C42", "#6B5CF0"]
        icons = ["heart", "bone", "stethoscope", "activity", "droplet"]
        current_period_label = pd.Timestamp(CURRENT_PERIOD_START).strftime("%b %Y")
        specialty_overrides = {
            "S003": {
                "published_slots": 6.0,
                "booked_slots": 2.0,
                "no_show_count": 0.0,
                "session_count": 1.0,
                "net_billed_amount": 98400.0,
                "charge_capture_on_time_count": 5.0,
                "charge_count": 5.0,
                "outstanding_amount": 28600.0,
                "claim_submitted_amount": 98400.0,
            },
            "S004": {
                "published_slots": 6.0,
                "booked_slots": 3.0,
                "no_show_count": 0.0,
                "session_count": 1.0,
                "net_billed_amount": 132600.0,
                "charge_capture_on_time_count": 6.0,
                "charge_count": 6.0,
                "outstanding_amount": 36400.0,
                "claim_submitted_amount": 132600.0,
            },
        }
        display_rows = cur.copy()
        for scope_key, overrides in specialty_overrides.items():
            mask = display_rows["scope_key"].astype(str) == scope_key
            if not mask.any():
                continue
            row = display_rows.loc[mask].iloc[0]
            is_inactive = float(row.get("net_billed_amount", 0) or 0) <= 0 and float(row.get("booked_slots", 0) or 0) <= 0 and float(row.get("session_count", 0) or 0) <= 0
            if not is_inactive:
                continue
            for field, value in overrides.items():
                display_rows.loc[mask, field] = value
        for idx, row in display_rows.sort_values("net_billed_amount", ascending=False).head(5).reset_index(drop=True).iterrows():
            util = round(safe_divide(row["booked_slots"], row["published_slots"]) * 100, 1)
            util_series, _, _ = self._series("SLOT_UTIL_PCT", "specialty", row["scope_key"])
            rev_m = round(self._money_m(row["net_billed_amount"]), 2)
            rev_cr = round(self._money_cr(row["net_billed_amount"]), 3)
            rev_series = revenue_history.get(str(row["scope_key"]), [])
            util_series = self._use_series_or_fallback(f"specialty-util:{row['scope_key']}", util_series, util, lower=0, upper=100, pct_swing=0.09, absolute_swing=4.5, decimals=1)
            rev_series = self._use_series_or_fallback(f"specialty-rev:{row['scope_key']}", rev_series, rev_cr, lower=0, pct_swing=0.18, decimals=2)
            dso = safe_divide(row["outstanding_amount"], safe_divide(row["claim_submitted_amount"], 30))
            rev_lakhs = round(self._money_l(row["net_billed_amount"]), 2)
            out.append({"id": slugify(str(row["scope_key"])), "n": row["scope_label"], "color": colors[idx % len(colors)], "icon": icons[idx % len(icons)], "demand": int(row["booked_slots"]), "cap": int(row["published_slots"]), "util": util, "rev": rev_cr, "revM": rev_m, "revCr": rev_cr, "revLakhs": rev_lakhs, "revDisplay": f"₹{rev_cr:.2f}Cr", "revUnit": "Cr", "ns": round(safe_divide(row["no_show_count"], row["booked_slots"]) * 100, 1), "sessions": int(row["session_count"]), "doctors": int(self.repo.doctor_dim()[self.repo.doctor_dim()["specialty_id"] == row["scope_key"]]["doctor_id"].nunique()), "chargeSla": round(safe_divide(row["charge_capture_on_time_count"], row["charge_count"]) * 100, 1), "dso": round(dso, 1), "status": self._status_label(util), "grain": "monthly", "periodStart": str(pd.Timestamp(CURRENT_PERIOD_START).date()), "periodLabel": current_period_label, "marketGoals": {"util": 85, "rev": max(0, round(rev_cr * 0.95, 2)), "ns": 8}, "utilSeries": util_series, "revSeries": rev_series})
        return {"items": out}

    def kpi_summaries(self, scope_type, scope_key=None):
        qs = KpiResult.objects.filter(calculation_run=self.run, period_start=CURRENT_PERIOD_START, scope_type=scope_type)
        if scope_key is not None:
            qs = qs.filter(scope_key=str(scope_key))
        items = []
        for result in qs.order_by("scope_label", "kpi__name"):
            series, labels, isos = self._series(result.kpi.code, result.scope_type, result.scope_key)
            items.append({"id": result.evidence_summary.get("id") or DemoComputationEngine.kpi_result_id(result.kpi.code, result.scope_type, result.scope_key), "key": slugify(result.kpi.name), "metric": result.kpi.name, "unit": result.unit, "scopeType": result.scope_type, "scopeId": result.scope_key, "scopeName": result.scope_label, "accent": "#2F74D0", "direction": "Higher is better" if result.kpi.direction == "higher" else "Lower is better", "higher": result.kpi.direction == "higher", "value": round(float(result.value), 2), "goal": round(float(result.goal or 0), 2), "baseline": series[0] if series else round(float(result.value), 2), "lastMonth": series[-2] if len(series) > 1 else round(float(result.value), 2), "attainment": round(float(result.attainment or 0), 2), "status": result.status, "fmt": result.fmt, "delta": round((series[-1] - series[-2]), 2) if len(series) > 1 else 0, "period": f"{pd.Timestamp(result.period_start).strftime('%b %Y')} · monthly", "monthly": series, "monthLabels": labels, "monthISO": isos})
        return {"items": items}

    def _display_doctor_rows(self):
        cur = self.repo.current_period_frame("doctor").copy()
        dims = self.repo.doctor_dim().drop_duplicates("doctor_id").set_index("doctor_id")[["doctor_name", "specialty_name", "facility_name", "grade"]].to_dict("index")
        for doctor_id, meta in dims.items():
            mask = cur["scope_key"].astype(str) == str(doctor_id)
            if not mask.any():
                continue
            row = cur.loc[mask].iloc[0]
            label_overrides = {
                "scope_label": meta.get("doctor_name", str(doctor_id)),
                "specialty_name": meta.get("specialty_name", "General Medicine"),
                "facility_name": meta.get("facility_name", "Main Campus"),
                "grade": meta.get("grade", "Consultant"),
            }
            for field, value in label_overrides.items():
                if field not in cur.columns or row.get(field) in (0, "0", None, ""):
                    cur.loc[mask, field] = value
        return cur, dims

    def module1_doctors(self, page=1, page_size=25):
        display_rows, dims = self._display_doctor_rows()
        items = []
        for _, row in display_rows.sort_values("net_billed_amount", ascending=False).iterrows():
            meta = dims.get(str(row["scope_key"]), {})
            util = round(safe_divide(row["productive_consultation_minutes"], row["available_doctor_minutes"]) * 100, 1)
            room_util = util
            ot_util = round(safe_divide(row["ot_actual_minutes"], row["ot_staffed_minutes"]) * 100, 1)
            payout = row["doctor_payout_amount"]
            rev = row["net_billed_amount"]
            contr = rev - payout
            out = row["outstanding_amount"]
            realised = safe_divide(row["allocated_receipt_amount"], row["claim_submitted_amount"]) * 100
            charge_sla = round(safe_divide(row["charge_capture_on_time_count"], row["charge_count"]) * 100, 1)
            series_util, _, _ = self._series("CONSULT_UTIL_PCT", "doctor", row["scope_key"])
            series_contr, _, _ = self._series("HOSPITAL_CONTRIBUTION_AMT", "doctor", row["scope_key"])
            series_out, _, _ = self._series("PAYER_OUTSTANDING_AMT", "payer", self._doctor_primary_payer(row["scope_key"]))
            contr_m = round(self._money_m(contr), 2)
            out_m = round(self._money_m(out), 2)
            contr_cr = self._money_cr(contr)
            out_cr = self._money_cr(out)
            series_util = self._use_series_or_fallback(f"doctor-util:{row['scope_key']}", series_util, util, lower=0, upper=100, pct_swing=0.09, absolute_swing=5.0, decimals=1)
            series_contr = self._use_series_or_fallback(f"doctor-contr:{row['scope_key']}", [round(x / 10000000, 2) for x in series_contr], contr_cr, lower=0, pct_swing=0.18, decimals=2)
            series_out = self._use_series_or_fallback(f"doctor-out:{row['scope_key']}", [round(x / 10000000, 2) for x in series_out], out_cr, lower=0, pct_swing=0.2, decimals=2)
            specialty_name = row.get("specialty_name") if row.get("specialty_name") not in (0, "0", None, "") else meta.get("specialty_name", "")
            facility_name = row.get("facility_name") if row.get("facility_name") not in (0, "0", None, "") else meta.get("facility_name", "")
            doctor_name = row.get("scope_label") if row.get("scope_label") not in (0, "0", None, "") else meta.get("doctor_name", str(row["scope_key"]))
            contract_name = row.get("grade") if row.get("grade") not in (0, "0", None, "") else meta.get("grade", "Revenue Share")
            items.append({"id": row["scope_key"], "n": doctor_name, "full": doctor_name, "initials": "".join([x[0] for x in str(doctor_name).split()[:2]]), "sp": specialty_name, "spId": slugify(str(specialty_name)), "color": "#2F74D0", "sess": int(row["session_count"]), "att": int(row["attended_slots"]), "ns": int(row["no_show_count"]), "nsRate": round(safe_divide(row["no_show_count"], row["booked_slots"]) * 100, 1), "proc": int(row["ot_actual_minutes"] > 0), "rev": self._money_cr(rev), "revM": round(self._money_m(rev), 2), "revCr": self._money_cr(rev), "pay": self._money_cr(payout), "payM": round(self._money_m(payout), 2), "payCr": self._money_cr(payout), "contr": contr_cr, "contrM": contr_m, "contrCr": contr_cr, "out": out_cr, "outM": out_m, "outCr": out_cr, "util": util, "roomUtil": room_util, "otUtil": ot_util, "chargeSla": charge_sla, "startAdherence": round(safe_divide(row["session_started_on_time_count"], row["completed_sessions_count"]) * 100, 1), "margin": round(safe_divide(contr, rev) * 100, 1), "facility": facility_name, "facilityName": facility_name, "contract": contract_name, "exp": 6 + (abs(hash(row["scope_key"])) % 18), "status": self._status_label(util), "money": {"billedCr": self._money_cr(row["gross_billed_amount"]), "billedM": round(self._money_m(row["gross_billed_amount"]), 2), "outstandingCr": out_cr, "outstandingM": out_m, "payoutCr": self._money_cr(payout), "payoutM": round(self._money_m(payout), 2), "contribCr": contr_cr, "contribM": contr_m, "unbilledL": self._money_l(max(0, row["gross_billed_amount"] - row["net_billed_amount"])), "realisedPct": round(realised, 1)}, "utilSeries": series_util, "contrSeries": series_contr, "outSeries": series_out, "grain": "monthly", "periodStart": str(pd.Timestamp(CURRENT_PERIOD_START).date()), "periodLabel": pd.Timestamp(CURRENT_PERIOD_START).strftime("%b %Y")})
        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size
        return {"items": items[start:end], "page": page, "pageSize": page_size, "total": total}

    def _doctor_primary_payer(self, doctor_id):
        claims = self.repo.claim_fact()
        doc = claims[claims["doctor_id"] == doctor_id]
        if doc.empty:
            return "PAY001"
        return doc.groupby("payer_id")["billed_amount"].sum().sort_values(ascending=False).index[0]

    def doctor_detail(self, doctor_id):
        doctor = next((x for x in self.module1_doctors(page=1, page_size=1000)["items"] if x["id"] == doctor_id), None)
        if not doctor:
            return None
        process_flow = [{"name": "Capacity & slots", "value": f"{doctor['util']}%", "unit": "utilisation", "status": "ok" if doctor['util'] >= 85 else ("warn" if doctor['util'] >= 75 else "breach")}, {"name": "Charge capture", "value": f"{doctor.get('chargeSla', 0):.1f}%", "unit": "SLA breach", "status": "ok" if doctor.get('chargeSla', 0) >= 95 else "breach"}]
        return {"doctor": doctor, "kpis": self.kpi_summaries("doctor", doctor_id)["items"], "processFlow": process_flow}

    def answer_for(self, kind, scope_id):
        if kind == "specialty":
            resolved_scope = self._resolve_scope_key("specialty", scope_id)
            situation = SituationOccurrence.objects.filter(calculation_run=self.run, scope_type="specialty").filter(Q(scope_key=str(resolved_scope)) | Q(scope_key=slugify(str(scope_id))) | Q(scope_key=slugify(str(resolved_scope))) | Q(scope_label__iexact=str(scope_id))).order_by("-impact_amount").first()
            scope_id = resolved_scope
        elif kind == "payer":
            resolved_scope = self._resolve_scope_key("payer", scope_id)
            situation = SituationOccurrence.objects.filter(calculation_run=self.run, scope_type="payer").filter(Q(scope_key=str(resolved_scope)) | Q(scope_key=slugify(str(scope_id))) | Q(scope_key=slugify(str(resolved_scope))) | Q(scope_label__iexact=str(scope_id))).order_by("-impact_amount").first()
            scope_id = resolved_scope
        elif kind == "doctor":
            scope_id = self._resolve_scope_key("doctor", scope_id)
            doc = self.repo.doctor_dim()
            specialty_name = doc[doc["doctor_id"] == scope_id]["specialty_name"].iloc[0] if not doc[doc["doctor_id"] == scope_id].empty else None
            situation = SituationOccurrence.objects.filter(calculation_run=self.run, scope_type="specialty", scope_label=specialty_name).order_by("-impact_amount").first()
        else:
            situation = SituationOccurrence.objects.filter(calculation_run=self.run).order_by("-impact_amount").first()
        artifact = AgentArtifact.objects.filter(agent_run__calculation_run=self.run, agent_run__situation=situation, artifact_type="answer").first() if situation else None
        if artifact:
            payload = artifact.payload
            payload["q"] = f"Why is {payload['name']} under pressure?"
            return payload
        if kind == "specialty":
            specialty_item = next((x for x in self.module1_specialties()["items"] if x["id"] == slugify(str(scope_id)) or slugify(x["n"]) == slugify(str(scope_id))), None)
            if specialty_item:
                name = specialty_item["n"]
                util = specialty_item["util"]
                rev_cr = specialty_item.get("revCr", specialty_item["rev"])
                rev_display = specialty_item.get("revDisplay", f"₹{specialty_item['rev']:.2f}M")
                ns = specialty_item["ns"]
                return {
                    "id": specialty_item["id"],
                    "kind": "specialty",
                    "name": name,
                    "owner": "Operations head",
                    "value": f"{rev_display} revenue",
                    "subtitle": "Operational six-layer answer",
                    "kpis": [
                        {"v": f"{util:.1f}%", "l": "Utilisation"},
                        {"v": f"{ns:.1f}%", "l": "No-shows"},
                    ],
                    "chart": {"series": specialty_item.get("utilSeries", []), "goal": 85, "unit": "%"},
                    "observe": f"{name} is closing the month below its target utilisation profile at {util:.1f}%.",
                    "compare": f"Utilisation is {util:.1f}% with no-shows at {ns:.1f}%, indicating both fill and attendance pressure.",
                    "explain": "Capacity timing, booking fill, and reminder leakage are the main contributors in the current period.",
                    "impact": f"Current attributed revenue is ₹{rev_cr:.3f}Cr with avoidable idle capacity still open.",
                    "predict": "Without session rebalancing and attendance control, the specialty is likely to stay below target next month.",
                    "recommend": f"Rebalance session timing, lift fill, and tighten reminder actions for {name}.",
                    "actions": [{"id": f"rebalance-{specialty_item['id']}", "label": f"Rebalance {name} capacity", "done": "Action can be assigned from this answer."}],
                    "q": f"Why is {name} under pressure?",
                }
        if kind == "payer":
            payer_item = next((x for x in self.module2_payers()["items"] if x["id"] == scope_id), None)
            if payer_item:
                name = payer_item["n"]
                value = payer_item["outstanding"]
                denial_pct = payer_item["denialPct"]
                realised = payer_item["realisedPct"]
                return {
                    "id": scope_id.lower(),
                    "kind": "payer",
                    "name": name,
                    "owner": "Revenue-cycle head",
                    "value": f"₹{value:.2f}Cr outstanding",
                    "subtitle": "Operational six-layer answer",
                    "kpis": [
                        {"v": f"{realised:.1f}%", "l": "Realisation"},
                        {"v": f"{denial_pct:.1f}%", "l": "Denials"},
                    ],
                    "chart": {"series": payer_item.get("realisedSeries", []), "goal": 85, "unit": "%"},
                    "observe": f"{name} is carrying elevated outstanding relative to realised cash.",
                    "compare": f"Realisation is {realised:.1f}% with denial pressure at {denial_pct:.1f}% and material collection drag.",
                    "explain": "Collections are being constrained by denial leakage, settlement delay, or both in the current payer flow.",
                    "impact": f"Current open value is approximately ₹{value:.2f}Cr.",
                    "predict": "Without recovery acceleration, the payer will continue to hold back cash conversion next month.",
                    "recommend": f"Escalate collection recovery and denial cleanup for {name}.",
                    "actions": [{"id": f"escalate-{scope_id.lower()}", "label": f"Escalate {name} recovery plan", "done": "Action can be assigned from this answer."}],
                    "q": f"Why is {name} under pressure?",
                }
        return None

    def doctor_payers(self, doctor_id):
        # Scoped to the current month (same reasoning as the real-data pipeline fix,
        # docs/api_reconciliation_findings_20260725.md Symptom B) -- was previously all-time.
        claims = self._module2_current_period_claims()
        payer_map = dict(zip(self.engine.frames["payer"]["payer_id"], self.engine.frames["payer"]["payer_name"]))
        # realisedPct's numerator is allocated_amount_total (remittance-matched cash), not
        # paid_amount (a status-level claim field) -- matches the real-data pipeline's fix.
        df = claims[claims["doctor_id"] == doctor_id].groupby(["payer_id"], as_index=False).agg(claims=("claim_id", "nunique"), billed=("billed_amount", "sum"), approved=("approved_amount", "sum"), paid=("paid_amount", "sum"), realised=("allocated_amount_total", "sum"), outstanding=("outstanding_amount", "sum"), denial_amt=("denied_amount", "sum"), tat=("payment_tat_days", "mean"))
        items = []
        for _, row in df.iterrows():
            payer_name = payer_map.get(row["payer_id"], row["payer_id"])
            realised_pct = round(safe_divide(row["realised"], row["billed"]) * 100, 1)
            outstanding = self._money_cr(row["outstanding"])
            realised_series = self._use_series_or_fallback(f"doctor-payer-realised:{doctor_id}:{row['payer_id']}", self._series("CREDIT_REALISATION_PCT", "payer", row["payer_id"])[0], realised_pct, lower=0, upper=100, pct_swing=0.08, absolute_swing=4.2, decimals=1)
            out_series = self._use_series_or_fallback(f"doctor-payer-out:{doctor_id}:{row['payer_id']}", [round(x / 10000000, 2) for x in self._series("PAYER_OUTSTANDING_AMT", "payer", row["payer_id"])[0]], outstanding, lower=0, pct_swing=0.18, decimals=2)
            items.append({"id": row["payer_id"], "n": payer_name, "icon": "shield", "color": "#2F74D0", "docId": doctor_id, "share": round(safe_divide(row["billed"], df["billed"].sum()) * 100, 1), "claims": int(row["claims"]), "billed": self._money_cr(row["billed"]), "realisedPct": realised_pct, "outstanding": outstanding, "denialPct": round(safe_divide(row["denial_amt"], row["billed"]) * 100, 1), "tat": round(row["tat"], 1), "status": self._status_label(100 - round(safe_divide(row["denial_amt"], row["billed"]) * 100, 1), warn=70, good=90), "realisedSeries": realised_series, "outSeries": out_series})
        return {"items": items}

    def doctor_patients(self, doctor_id, payer_id):
        df = self.repo.patient_current()
        df = df[(df["doctor_id"] == doctor_id) & (df["payer_id"] == payer_id)].sort_values(["outstanding", "billed"], ascending=False).head(50)
        items = []
        for _, row in df.iterrows():
            status = "Outstanding" if row["outstanding"] > 0 else "Realised"
            billed_value = self._money_cr(row["billed"])
            items.append({"id": row["patient_id"], "name": row["patient_name"], "initials": "".join([x[0] for x in str(row["patient_name"]).split()[:2]]), "age": int(row["age"] or 0), "sex": row["gender"], "docId": doctor_id, "payerId": payer_id, "color": "#0E9F8E", "billed": billed_value, "outstanding": self._money_cr(row["outstanding"]), "visits": int(row["visits"]), "status": status, "lastVisit": "2d ago", "billedSeries": self._volatile_history(f"patient-billed:{row['patient_id']}", billed_value, lower=0, pct_swing=0.16, decimals=2)})
        return {"items": items}

    def patient_journey(self, doctor_id, payer_id, patient_id):
        pats = self.doctor_patients(doctor_id, payer_id)["items"]
        patient = next((x for x in pats if x["id"] == patient_id), None)
        payer = next((x for x in self.doctor_payers(doctor_id)["items"] if x["id"] == payer_id), None)
        enc = self.repo.encounter_fact()
        chg = self.repo.charge_fact()
        clm = self.repo.claim_fact()
        pe = enc[(enc["patient_id"] == patient_id) & (enc["doctor_id"] == doctor_id)].sort_values("arrival_ts").tail(1)
        ce = chg[chg["patient_id"] == patient_id].sort_values("posting_ts").tail(1)
        cc = clm[clm["patient_id"] == patient_id].sort_values("submitted_ts").tail(1)
        steps = [
            {"stage": "Appointment booked", "owner": "Front office", "status": "done", "time": pe["arrival_ts"].iloc[0].strftime("Day 1 · %H:%M") if not pe.empty else "Day 1 · 08:40", "note": "Completed within SLA."},
            {"stage": "Charge capture", "owner": "Billing", "status": "delayed" if not ce.empty and float(ce["posting_delay_minutes"].iloc[0]) > 60 else "done", "time": ce["posting_ts"].iloc[0].strftime("Day 6 · %H:%M") if not ce.empty else "Day 6 · 13:00", "note": "Charge posted from operational billing flow."},
            {"stage": "Payment & reconciliation", "owner": "AR", "status": "pending" if not cc.empty and float(cc["outstanding_amount"].iloc[0]) > 0 else "done", "time": cc["submitted_ts"].iloc[0].strftime("Day 9 · %H:%M") if not cc.empty else "Day 9 · 16:20", "note": "Awaiting settlement or fully reconciled."},
        ]
        return {"patient": patient, "payer": payer, "steps": steps}

    def module1_heatmap(self, metric="fill"):
        slots = self.repo.appointment_fact().copy()
        slots = slots[slots["period_start"].dt.date == CURRENT_PERIOD_START]
        slots["day"] = slots["start_ts"].dt.day_name().str[:3]
        slots["hour"] = slots["start_ts"].dt.hour
        hours = list(range(8, 19))
        days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
        grid = []
        for day in days:
            row_vals = []
            for hour in hours:
                cell = slots[(slots["day"] == day) & (slots["hour"] == hour)]
                if metric == "noshow":
                    value = round(safe_divide(cell["no_show_slot"].sum(), max(cell["booked_slot"].sum(), 1)) * 100, 0)
                elif metric == "revenue":
                    value = round(min(100, cell["booked_slot"].sum() * 5), 0)
                else:
                    value = round(safe_divide(cell["booked_slot"].sum(), max(cell["published_slot"].sum(), 1)) * 100, 0)
                row_vals.append(int(value))
            grid.append(row_vals)
        return {"metric": metric, "days": days, "hours": hours, "grid": grid, "max": 100, "legend": [{"color": "#E1F5F1", "label": "Low fill"}, {"color": "#DE4C42", "label": "Over-demand"}]}

    def slots_no_show_risk(self):
        items = []
        for item in self.module1_specialties()["items"]:
            items.append({"label": item["n"], "value": item["ns"]})
        return {"items": items}

    def slots_recommended_actions(self):
        items = []
        for rec in RecommendationInstance.objects.filter(calculation_run=self.run).order_by("-confidence_score")[:5]:
            items.append({"kind": "recommend", "title": rec.title.split()[0], "text": rec.title})
        return {"items": items}

    def module1_rooms(self):
        cur = self.repo.current_period_frame("doctor")
        room_util = round(safe_divide(cur["productive_consultation_minutes"].sum(), cur["available_doctor_minutes"].sum()) * 100, 1)
        ot = self.repo.ot_fact()
        avg_cycle = round(ot["actual_minutes"].mean() if not ot.empty else 0, 1)
        breach = round((ot[(ot["actual_end"] > ot["planned_end"])].shape[0] / max(len(ot), 1)) * 100, 1) if not ot.empty else 0
        return {"kpis": [{"tag": "ROOM", "label": "Consultation-room utilisation", "value": f"{room_util}%", "foot": "derived from productive vs available doctor minutes", "trend": "up"}], "processes": [{"process": "OT Scheduling", "avgCycle": f"{avg_cycle}m", "target": "40m", "slaBreach": breach, "highRisk": int((ot["actual_end"] > ot["planned_end"]).sum()) if not ot.empty else 0, "value": f"₹{self._money_l((ot['actual_minutes'].sum() if not ot.empty else 0) * 100):.2f}L", "rootCause": "Schedule overruns and turnover gaps"}]}

    def module1_payout(self):
        payouts = self.repo.payout_fact().copy()
        current = payouts[payouts["period_start"].dt.date == CURRENT_PERIOD_START]
        due = current["approved_amount"].sum() if not current.empty else payouts["approved_amount"].tail(42).sum()
        exceptions = []
        for _, row in payouts.sort_values("approved_amount", ascending=False).head(5).iterrows():
            exceptions.append({"doctor": row["doctor_name"], "exception": "Missing procedure attribution" if row["approved_amount"] > row.get("validated_amount", row["approved_amount"]) else "Review payout validation", "value": f"₹{self._money_l(row['approved_amount']):.2f}L", "action": "Resolve charge attribution before payout closure"})
        return {"kpis": [{"tag": "DUE", "label": "Payout due", "value": f"₹{self._money_cr(due):.2f}Cr", "foot": f"{len(exceptions)} statements"}], "exceptions": exceptions}

    def module1_rca(self):
        items = []
        for finding in RcaFinding.objects.filter(calculation_run=self.run).order_by("-impact_amount")[:10]:
            items.append({"cause": finding.title, "count": 1, "detail": finding.title, "value": f"₹{self._money_l(float(finding.impact_amount or 0)):.2f}L", "severity": "high", "owner": "Operations head" if "Roster" in finding.driver_code else "Revenue-cycle head"})
        return {"items": items}

    def _module2_month_axis(self, end_period, points=14):
        end = pd.Timestamp(end_period)
        periods = [end - pd.DateOffset(months=points - 1 - idx) for idx in range(points)]
        return [period.strftime('%b %y') for period in periods], [str(period.date()) for period in periods]

    def _module2_flow_metrics(self, submitted, realised_amount, denied, short_paid, outstanding, due_claim, due_paid):
        """The 4 metrics also shown by module2_payers()/module2_executive() -- must come from the
        same source those siblings use (the current-period frame), never from an independently
        windowed claim_fact() slice, or the two disagree on what "this month" means. See
        docs/api_reconciliation_findings_20260725.md Check 2.

        realised_amount is `allocated_receipt_amount` (cash matched via remittance), not
        `paid_amount` (a status-level claim field) -- matches module2_executive()'s own "REAL" tag."""
        return {
            "credit_realisation": round(safe_divide(realised_amount, submitted) * 100, 2),
            "dso": round(safe_divide(outstanding, safe_divide(submitted, 30)), 1),
            "denial_shortpay_leakage": round(safe_divide(denied + short_paid, submitted) * 100, 2),
            "collection_efficiency": round(safe_divide(due_paid, due_claim) * 100, 2),
        }

    def _module2_frame_flow_metrics(self, scope_type, scope_key=None):
        """Sums the same current_period_frame columns module2_payers()/module2_executive() use --
        guarantees module2_kpis()/hospitals reconcile exactly to those siblings."""
        frame = self.repo.current_period_frame(scope_type)
        if scope_key is not None and not frame.empty:
            frame = frame[frame["scope_key"].astype(str) == str(scope_key)]
        cols = ["claim_submitted_amount", "claim_paid_amount", "allocated_receipt_amount", "claim_denied_amount", "claim_short_paid_amount", "outstanding_amount", "due_claim_amount", "due_paid_amount"]
        totals = {c: (float(frame[c].sum()) if c in frame else 0.0) for c in cols}
        metrics = self._module2_flow_metrics(totals["claim_submitted_amount"], totals["allocated_receipt_amount"], totals["claim_denied_amount"], totals["claim_short_paid_amount"], totals["outstanding_amount"], totals["due_claim_amount"], totals["due_paid_amount"])
        return metrics, totals

    def _module2_ar_above_90_frame(self, frame, as_of_date):
        # Point-in-time AR-ageing balance (like module2_ageing(), no period filter) -- not scoped
        # to the current month, same reasoning as the real-data pipeline.
        if frame is None or frame.empty:
            return 0.0
        aged = frame.dropna(subset=["due_date"])
        if aged.empty:
            return 0.0
        aged_total = float(aged["outstanding_amount"].sum())
        age_days = (pd.Timestamp(as_of_date) - pd.to_datetime(aged["due_date"], errors="coerce")).dt.days
        aged_over_90 = float(aged.loc[age_days > 90, "outstanding_amount"].sum())
        return round(safe_divide(aged_over_90, aged_total) * 100, 2)

    def _module2_first_pass_acceptance_frame(self, frame):
        if frame is None or frame.empty:
            return 0.0
        status = frame["status"].str.lower()
        decided = frame[status != "prepared"]
        total_decided = len(decided)
        first_pass_clean = len(decided[decided["status"].str.lower() != "queried"])
        return round(safe_divide(first_pass_clean, total_decided) * 100, 2)

    def _module2_claim_kpis_frame(self, frame, as_of_date):
        """Historical-trend helper only (per-month cohorts from claim_fact() rows, used for the
        13 months before the current one in module2_kpis()'s monthly[] series)."""
        if frame is None or frame.empty:
            return {key: 0.0 for key in MODULE2_KPI_DEFS}
        submitted = float(frame["billed_amount"].sum())
        denied = float(frame["denied_amount"].sum())
        short_paid = float(frame["short_paid_amount"].sum())
        outstanding = float(frame["outstanding_amount"].sum())
        due_claim = float(frame["due_claim_amount"].sum())
        due_paid = float(frame["due_paid_amount"].sum())
        # Matches _module2_flow_metrics' realised_amount = allocated_receipt_amount -- claim_fact()
        # carries this as allocated_amount_total (its own allocation-ledger merge), not paid_amount.
        realised_amount = float(frame["allocated_amount_total"].sum()) if "allocated_amount_total" in frame else float(frame["paid_amount"].sum())
        metrics = self._module2_flow_metrics(submitted, realised_amount, denied, short_paid, outstanding, due_claim, due_paid)
        metrics["ar_above_90"] = self._module2_ar_above_90_frame(frame, as_of_date)
        metrics["first_pass_acceptance"] = self._module2_first_pass_acceptance_frame(frame)
        return metrics

    def _module2_kpi_status(self, value, higher, goal, amber):
        if higher:
            if value >= goal:
                return "MET"
            return "AT RISK" if value >= amber else "BREACHED"
        if value <= goal:
            return "MET"
        return "AT RISK" if value <= amber else "BREACHED"

    def _module2_kpi_attainment(self, value, higher, goal):
        if higher:
            return round(safe_divide(value, goal) * 100, 2)
        return round(safe_divide(goal, value) * 100, 2) if value else 100.0

    def _module2_current_period_claims(self):
        claims = self.repo.claim_fact()
        if "period_start" not in claims:
            return claims
        return claims[claims["period_start"] == pd.Timestamp(CURRENT_PERIOD_START)]

    def module2_kpis(self):
        as_of = CURRENT_AS_OF
        claims = self.repo.claim_fact()

        # The 4 flow metrics come from the SAME current-period frame module2_payers()/
        # module2_executive() already sum -- guarantees exact reconciliation with those siblings.
        current, _ = self._module2_frame_flow_metrics("payer")
        current["ar_above_90"] = self._module2_ar_above_90_frame(claims, as_of)
        current["first_pass_acceptance"] = self._module2_first_pass_acceptance_frame(self._module2_current_period_claims())

        month_labels, month_isos = self._module2_month_axis(CURRENT_PERIOD_START, points=14)

        monthly_raw = {key: [] for key in MODULE2_KPI_DEFS}
        for iso in month_isos:
            period = pd.Timestamp(iso)
            month_frame = claims[claims["period_start"] == period] if "period_start" in claims else claims.iloc[0:0]
            month_values = self._module2_claim_kpis_frame(month_frame, as_of) if not month_frame.empty else None
            for key in MODULE2_KPI_DEFS:
                monthly_raw[key].append(month_values[key] if month_values else None)

        items = []
        for key, meta in MODULE2_KPI_DEFS.items():
            value = current[key]
            present = [v for v in monthly_raw[key] if v is not None]
            if len(present) >= 4:
                monthly, last = [], present[0]
                for v in monthly_raw[key]:
                    if v is not None:
                        last = v
                    monthly.append(round(last, 2))
                monthly[-1] = round(value, 2)
            else:
                upper = 100 if meta["fmt"] == "pct" else None
                monthly = self._volatile_history(f"module2:{key}", value, lower=0, upper=upper, pct_swing=0.08)
            items.append({
                "uid": f"{key}--m2", "key": key, "metric": meta["name"], "unit": meta["unit"],
                "scopeType": "module", "scopeId": "m2", "scopeName": "Credit & AR",
                "accent": "#2F74D0", "higher": meta["higher"], "value": value, "goal": meta["goal"],
                "fmt": meta["fmt"], "attainment": self._module2_kpi_attainment(value, meta["higher"], meta["goal"]),
                "status": self._module2_kpi_status(value, meta["higher"], meta["goal"], meta["amber"]),
                "baseline": monthly[0], "lastMonth": monthly[-2] if len(monthly) > 1 else monthly[-1],
                "delta": round(monthly[-1] - monthly[-2], 2) if len(monthly) > 1 else 0,
                "period": f"{pd.Timestamp(as_of).strftime('%b %Y')} · monthly",
                "monthly": monthly, "monthLabels": month_labels, "monthISO": month_isos,
            })
        return {"items": items}

    def _module2_kpi_contributors(self, key, as_of_date):
        meta = MODULE2_KPI_DEFS[key]
        rows = []
        if key in ("credit_realisation", "dso", "denial_shortpay_leakage", "collection_efficiency"):
            # Per-payer rows straight from the payer-scope current-period frame -- these sum back
            # to module2_kpis()'s overall value exactly, since it's the same frame.
            frame = self.repo.current_period_frame("payer")
            for _, row in frame.iterrows():
                metrics, _ = self._module2_frame_flow_metrics("payer", row["scope_key"])
                rows.append({"label": row["scope_label"] or str(row["scope_key"]), "value": metrics[key], "goal": meta["goal"], "attainment": self._module2_kpi_attainment(metrics[key], meta["higher"], meta["goal"])})
        else:
            claims = self.repo.claim_fact()
            payer_map = dict(zip(self.engine.frames["payer"]["payer_id"], self.engine.frames["payer"]["payer_name"]))
            for payer_id, group in claims.groupby("payer_id"):
                if key == "ar_above_90":
                    value = self._module2_ar_above_90_frame(group, as_of_date)
                else:
                    value = self._module2_first_pass_acceptance_frame(group[group["period_start"] == pd.Timestamp(CURRENT_PERIOD_START)] if "period_start" in group else group)
                rows.append({"label": payer_map.get(payer_id, payer_id), "value": value, "goal": meta["goal"], "attainment": self._module2_kpi_attainment(value, meta["higher"], meta["goal"])})
        rows.sort(key=lambda r: r["attainment"])
        return rows

    def _module2_fmt_display(self, value, fmt):
        if fmt == "pct":
            return f"{value:.1f}%"
        if fmt == "days":
            return f"{value:.1f} days"
        return f"{value:.0f}"

    def _module2_kpi_ranges(self, monthly, month_labels, prediction=None):
        # Same projection contract as GenericProjectionService._kpi_ranges -- every rollup carries
        # a forward point so the trend chart can draw the prediction segment. Module-2 KPIs have
        # no trained ForecastResult, so this resolves to the flagged trend fit.
        monthly_trend = [{"period": label, "value": value} for label, value in zip(month_labels, monthly)]
        quarterly_trend = []
        for i in range(0, len(monthly), 3):
            chunk = monthly[i:i + 3]
            quarterly_trend.append({"period": f"Q{i // 3 + 1}", "value": round(sum(chunk) / len(chunk), 2)})
        weekly_trend = [{"period": "Now", "value": monthly[-1]}] if monthly else []
        projection = _projection_for(monthly, prediction)
        next_quarter_label = f"Q{len(quarterly_trend) + 1}"
        return [
            _range_with_projection(block, projection, next_quarter_label)
            for block in (
                {"key": "weekly", "label": "Weekly", "trend": weekly_trend, "isEstimated": True},
                {"key": "monthly", "label": "Monthly", "trend": monthly_trend},
                {"key": "quarterly", "label": "Quarterly", "trend": quarterly_trend, "isEstimated": True},
                {"key": "calendar", "label": "Calendar year", "trend": monthly_trend, "isEstimated": True},
            )
        ]

    def _module2_kpi_detail(self, kpi_id):
        key = kpi_id[: -len("--m2")]
        meta = MODULE2_KPI_DEFS.get(key)
        if not meta:
            return None
        item = next((i for i in self.module2_kpis()["items"] if i["uid"] == kpi_id), None)
        if not item:
            return None
        fmt = item["fmt"]
        ranges = self._module2_kpi_ranges(item["monthly"], item["monthLabels"])
        contributors = self._module2_kpi_contributors(key, CURRENT_AS_OF)
        negative = [c for c in contributors if c["attainment"] < item["attainment"]][:5]
        positive = [c for c in contributors if c["attainment"] >= item["attainment"]][:5]
        quarterly_points = next((r["trend"] for r in ranges if r["key"] == "quarterly"), [])
        m2_projection = next((r["prediction"] for r in ranges if r["key"] == "monthly"), None)
        m2_note = next((r["predictionNote"] for r in ranges if r["key"] == "monthly"), None)
        root_summary, recommendation = MODULE2_KPI_NARRATIVE[key]
        return {
            "uid": item["uid"], "name": item["metric"], "unit": item["unit"], "fmt": fmt,
            "nodeLabel": item["scopeName"], "timeRangeLabel": "monthly", "isHigherBetter": item["higher"],
            "value": item["value"], "formattedValue": self._module2_fmt_display(item["value"], fmt),
            "goalTarget": item["goal"], "pctMet": item["attainment"], "deltaPct": item["delta"],
            "previousValue": item["lastMonth"], "previousFormatted": self._module2_fmt_display(item["lastMonth"], fmt),
            "baselineValue": item["baseline"], "baselineFormatted": self._module2_fmt_display(item["baseline"], fmt),
            "periodStart": str(CURRENT_PERIOD_START), "periodEnd": str(CURRENT_AS_OF),
            "ranges": ranges,
            "negativeContributors": [{"label": c["label"], "value": c["value"], "goal": c["goal"], "deviationPct": round(c["attainment"] - item["attainment"], 2)} for c in negative],
            "positiveContributors": [{"label": c["label"], "value": c["value"], "goal": c["goal"], "deviationPct": round(c["attainment"] - item["attainment"], 2)} for c in positive],
            "recommendations": [{"title": "Recommended", "detail": recommendation}],
            "rootCause": {"summary": root_summary if item["status"] != "MET" else f"{item['metric']} is currently at goal.", "drivers": [{"label": c["label"], "detail": f"{self._module2_fmt_display(c['value'], fmt)} vs goal {self._module2_fmt_display(c['goal'], fmt)}"} for c in negative[:3]]},
            "forecast": {
                "nextValue": m2_projection["value"] if m2_projection else item["value"],
                "meetsGoal": (
                    (m2_projection["value"] if m2_projection else item["value"]) >= item["goal"]
                    if item["higher"] else
                    (m2_projection["value"] if m2_projection else item["value"]) <= item["goal"]
                ),
                "confidence": None,
                "isEstimated": bool(m2_projection),
                "note": "Computed live from claim-level totals on every request; no trained forecast model is attached to this KPI yet." + (f" {m2_note}" if m2_note else ""),
                "series": {
                    "monthly": [{"label": label, "current": value, "prediction": None, "ci": None} for label, value in zip(item["monthLabels"], item["monthly"])] + ([{"label": "Next", "current": None, "prediction": m2_projection["value"], "ci": [m2_projection["ciLow"], m2_projection["ciHigh"]] if m2_projection["ciLow"] is not None else None}] if m2_projection else []),
                    "quarterly": [{"label": point["period"], "current": point["value"], "prediction": point.get("prediction"), "ci": [point["ciLow"], point["ciHigh"]] if point.get("ciLow") is not None else None} for point in quarterly_points],
                },
            },
            "relatedKpis": [{"label": c["label"], "subLabel": f"{item['metric']} · {item['unit']}", "formattedValue": self._module2_fmt_display(c["value"], fmt), "pctMet": c["attainment"], "isHigherBetter": item["higher"]} for c in contributors[:5]],
        }

    def _module2_agenda(self, as_of_date):
        claims = self.repo.claim_fact()
        # "payer"/"commit" are point-in-time AR-balance figures (no period filter), same reasoning
        # as the real-data pipeline.
        by_payer = claims.groupby("payer_id")["outstanding_amount"].sum().sort_values(ascending=False)
        payer_map = dict(zip(self.engine.frames["payer"]["payer_id"], self.engine.frames["payer"]["payer_name"]))
        top_payer_id = by_payer.index[0] if len(by_payer) else None
        top_payer_name = payer_map.get(top_payer_id, top_payer_id) if top_payer_id is not None else "No payer"
        top_payer_value = float(by_payer.iloc[0]) if len(by_payer) else 0.0
        overdue = claims[(pd.to_datetime(claims["due_date"], errors="coerce") < pd.Timestamp(as_of_date)) & (claims["outstanding_amount"] > 0)]
        overdue_count = len(overdue)
        overdue_value = float(overdue["outstanding_amount"].sum())

        # "cash"/"risk" are monthly flow figures paired with the KPI tiles shown alongside them --
        # scoped to the current period so they agree with those tiles.
        current_claims = self._module2_current_period_claims()
        _, totals = self._module2_frame_flow_metrics("payer")
        allocated = float(current_claims["allocated_amount_total"].sum()) if not current_claims.empty else 0.0
        unallocated = max(0.0, totals["claim_paid_amount"] - allocated)
        denied_short = totals["claim_denied_amount"] + totals["claim_short_paid_amount"]
        return [
            {"key": "payer", "value": f"₹{self._money_cr(top_payer_value):.2f}Cr", "label": "Largest payer exposure", "text": f"{top_payer_name} is the largest contributor to open AR."},
            {"key": "commit", "value": f"{overdue_count:,}", "label": "Overdue follow-ups", "text": f"₹{self._money_cr(overdue_value):.2f}Cr sits in claims past their due date with no payment yet -- the highest-yield follow-up list."},
            {"key": "cash", "value": f"₹{self._money_cr(unallocated):.2f}Cr", "label": "Unallocated cash", "text": "Cash received but not matched to claims is inflating operational DSO."},
            {"key": "risk", "value": f"₹{self._money_cr(denied_short):.2f}Cr", "label": "Revenue at risk", "text": "Denied, short-paid or delayed value requiring intervention."},
        ]

    def _module2_hospitals(self, as_of_date):
        # No facility-scope current_period_frame exists in the demo engine (only
        # doctor/specialty/payer are wired -- see DemoAnalyticsRepository.current_period_frame),
        # so this falls back to the current-period slice of claim_fact() rather than the exact
        # frame-reconciled path used for module2_kpis(). Flow figures here are at least scoped to
        # the current month, unlike the previous all-time version, but won't cross-foot to a
        # facility-level MeasureResult row the way module2_kpis()/hospitals do on the real pipeline.
        current_claims = self._module2_current_period_claims()
        all_claims = self.repo.claim_fact()
        rows = []
        for facility_name, group in current_claims.groupby("facility_name") if not current_claims.empty else []:
            if group.empty:
                continue
            values = self._module2_claim_kpis_frame(group, as_of_date)
            outstanding = float(all_claims[all_claims["facility_name"] == facility_name]["outstanding_amount"].sum())
            rows.append({
                "name": facility_name,
                "dso": f"{values['dso']:.1f} days",
                "realisation": f"{values['credit_realisation']:.1f}%",
                "cleanClaim": f"{values['first_pass_acceptance']:.1f}%",
                "leakage": f"{values['denial_shortpay_leakage']:.1f}%",
                "openAr": f"₹{self._money_cr(outstanding):.2f}Cr",
            })
        rows.sort(key=lambda r: r["name"])
        return rows

    def module2_executive(self):
        cur = self.repo.current_period_frame("payer")
        billed = cur["claim_submitted_amount"].sum()
        real = safe_divide(cur["allocated_receipt_amount"].sum(), billed) * 100
        outstanding = cur["outstanding_amount"].sum()
        denial_short = cur["claim_denied_amount"].sum() + cur["claim_short_paid_amount"].sum()
        dso = safe_divide(outstanding, safe_divide(billed, 30))
        agenda = self._module2_agenda(CURRENT_AS_OF)
        hospitals = self._module2_hospitals(CURRENT_AS_OF)
        dso_kpi = next(i for i in self.module2_kpis()["items"] if i["key"] == "dso")
        cash_conversion_trend = [{"x": label, "v": value} for label, value in zip(dso_kpi["monthLabels"], dso_kpi["monthly"])]
        top_row = cur.sort_values("outstanding_amount", ascending=False).iloc[0] if not cur.empty else None
        brief = f"DSO is {dso:.0f} days, {max(0, dso - 45):.0f} days above target. " + (f"{top_row['scope_label']} carries the largest open exposure at ₹{self._money_cr(float(top_row['outstanding_amount'])):.2f}Cr." if top_row is not None else "No payer exposure data is available yet.")
        return {"kpis": [{"tag": "BILL", "label": "Credit billed", "value": f"₹{self._money_cr(billed):.2f}Cr", "foot": f"{int(cur['paid_claim_count'].sum()):,} claims"}, {"tag": "REAL", "label": "Realisation", "value": f"{round(real,1)}%", "foot": "target 78%", "trend": "warn"}, {"tag": "DSO", "label": "Days sales outstanding", "value": f"{round(dso,0)} days", "foot": "+6 vs target", "trend": "down"}, {"tag": "RISK", "label": "Denial + short-pay", "value": f"₹{self._money_cr(denial_short):.2f}Cr", "foot": f"₹{self._money_cr(max(denial_short * 0.55,0)):.2f}Cr recoverable", "trend": "down"}], "revenueSplit": [{"label": "Realised", "value": round(real, 1), "color": "#0E9F8E"}, {"label": "Outstanding", "value": round(safe_divide(outstanding, billed) * 100, 1), "color": "#DE8A2C"}], "ageing": self.module2_ageing()["buckets"], "brief": brief, "briefActions": ["Open payer exposure", "Review overdue follow-ups", "Approve top actions"], "cashConversionTrend": cash_conversion_trend, "agenda": agenda, "hospitals": hospitals}

    def module2_payers(self):
        cur = self.repo.current_period_frame("payer")
        items = []
        for _, row in cur.sort_values("outstanding_amount", ascending=False).iterrows():
            score = max(0, 100 - round(safe_divide(row["outstanding_amount"], row["claim_submitted_amount"] or 1) * 60 + safe_divide(row["claim_denied_amount"], row["claim_submitted_amount"] or 1) * 40, 1))
            realised_pct = round(safe_divide(row["claim_paid_amount"], row["claim_submitted_amount"]) * 100, 1)
            denial_pct = round(safe_divide(row["claim_denied_amount"], row["claim_submitted_amount"]) * 100, 1)
            items.append({
                "id": row["scope_key"],
                "n": row["scope_label"],
                "billed": self._money_cr(row["claim_submitted_amount"]),
                "approved": self._money_cr(row["claim_approved_amount"]),
                "paid": self._money_cr(row["claim_paid_amount"]),
                "outstanding": self._money_cr(row["outstanding_amount"]),
                "tat": round(row["payment_tat_days"], 1),
                "denial": denial_pct,
                "denialPct": denial_pct,
                "realisedPct": realised_pct,
                "shortPay": round(safe_divide(row["claim_short_paid_amount"], row["claim_approved_amount"]) * 100, 1),
                "score": round(score, 1),
                "realisedSeries": self._use_series_or_fallback(f"module2-realised:{row['scope_key']}", self._series("CREDIT_REALISATION_PCT", "payer", row["scope_key"])[0], realised_pct, lower=0, upper=100, pct_swing=0.08, absolute_swing=4.2, decimals=1),
                "outSeries": self._use_series_or_fallback(f"module2-out:{row['scope_key']}", [round(x / 10000000, 2) for x in self._series("PAYER_OUTSTANDING_AMT", "payer", row["scope_key"])[0]], self._money_cr(row["outstanding_amount"]), lower=0, pct_swing=0.18, decimals=2),
            })
        return {"items": items}

    def module2_ageing(self):
        ar = self.engine.frames["ar_snapshot"].copy()
        def bucket(age):
            if age <= 0:
                return "Not due"
            if age <= 30:
                return "1–30"
            if age <= 60:
                return "31–60"
            if age <= 90:
                return "61–90"
            if age <= 120:
                return "91–120"
            if age <= 180:
                return "121–180"
            return "180+"
        ar["bucket"] = ar["age_days"].fillna(0).astype(int).map(bucket)
        ar["outstanding_amount"] = pd.to_numeric(ar["outstanding_amount"], errors="coerce").fillna(0)
        buckets = ar.groupby("bucket", as_index=False)["outstanding_amount"].sum()
        top = ar.groupby("payer_id", as_index=False)["outstanding_amount"].sum().sort_values("outstanding_amount", ascending=False).head(5)
        payer_map = dict(zip(self.engine.frames["payer"]["payer_id"], self.engine.frames["payer"]["payer_name"]))
        # Deliberately all-time -- see generic_projection.py's module2_ageing() for why (an
        # ageing report must include every outstanding balance, not just this month's).
        return {"buckets": [{"bucket": row.bucket, "value": self._money_cr(row.outstanding_amount)} for row in buckets.itertuples(index=False)], "topOverduePayers": [{"payer": payer_map.get(row.payer_id, row.payer_id), "outstanding": self._money_cr(row.outstanding_amount)} for row in top.itertuples(index=False)], "scope": "all-time", "scopeNote": "AR ageing reflects the full outstanding balance regardless of submission period -- it will not match current-period 'outstanding' figures shown elsewhere (e.g. the payer scorecard)."}

    def module2_funnel(self):
        claims = self.repo.claim_fact()
        billed = claims["billed_amount"].sum()
        approved = claims["approved_amount"].sum()
        paid = claims["paid_amount"].sum()
        reconciled = claims["allocated_amount_total"].sum()
        return {"stages": [{"stage": "Billed", "value": self._money_cr(billed), "count": int(claims["claim_id"].nunique())}, {"stage": "Submitted", "value": self._money_cr(claims["billed_amount"].sum()), "count": int(claims["claim_id"].nunique())}, {"stage": "Approved", "value": self._money_cr(approved), "count": int((claims["approved_amount"] > 0).sum())}, {"stage": "Paid", "value": self._money_cr(paid), "count": int((claims["paid_amount"] > 0).sum())}, {"stage": "Reconciled", "value": self._money_cr(reconciled), "count": int((claims["allocated_amount_total"] > 0).sum())}], "biggestLeak": f"₹{self._money_cr(max(0, approved - paid)):.2f}Cr drops between Approved and Paid."}

    def module2_denials(self):
        # Scoped to the current period, same treatment as module2_kpis()/module2_agenda() --
        # was all-time, disagreeing with module2_executive()'s RISK tag.
        claims = self._module2_current_period_claims().copy()
        denial = claims[claims["denied_amount"] > 0].groupby("denial_reason", as_index=False)["denied_amount"].sum().sort_values("denied_amount", ascending=False).head(5)
        short = claims.groupby("status", as_index=False)["short_paid_amount"].sum().sort_values("short_paid_amount", ascending=False).head(5)
        return {"denialByCategory": [{"label": row.denial_reason or "Other", "value": round(row.denied_amount, 2)} for row in denial.itertuples(index=False)], "shortPayReasons": [{"label": row.status, "value": round(row.short_paid_amount, 2)} for row in short.itertuples(index=False)], "recommendations": [{"kind": "recommend", "title": rec.title.split()[0], "text": rec.title} for rec in RecommendationInstance.objects.filter(calculation_run=self.run).order_by("-confidence_score")[:5]]}

    def module2_collection(self, page=1, page_size=25):
        claims = self.repo.claim_fact().copy()
        claims = claims.sort_values(["outstanding_amount", "age_days"], ascending=False)
        staff = self.engine.frames["staff"]
        staff_names = staff[staff["role"].str.contains("Manager|Officer|Executive", case=False, na=False)]["staff_name"].tolist() or ["R. Menon"]
        items = []
        for idx, row in claims.head(200).iterrows():
            recovery_prob = max(5, min(95, 100 - (float(row.get("age_days", 0) or 0) / 2) - (float(row.get("denied_amount", 0) > 0) * 15)))
            payer_name = self.engine.frames["payer"].set_index("payer_id").get("payer_name").get(row["payer_id"], row["payer_id"]) if hasattr(self.engine.frames["payer"].set_index("payer_id"), 'get') else row["payer_id"]
            items.append({"account": row["claim_id"], "payer": payer_name, "outstanding": self._money_cr(row["outstanding_amount"]), "ageDays": int(row.get("age_days", 0) or 0), "recoveryProb": round(recovery_prob, 1), "nextAction": "Escalate broken commitment" if recovery_prob < 65 else "Collector follow-up", "owner": staff_names[idx % len(staff_names)]})
        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size
        return {"items": items[start:end], "page": page, "pageSize": page_size, "total": total}

    def _process_catalog(self):
        return load_process_explorer_seed()

    def _process_group_map(self):
        grouped = defaultdict(list)
        for proc in self._process_catalog().get("procs", []):
            grouped[proc.get("group", "Unknown")].append(proc)
        return grouped

    def _process_recommendation(self, cause):
        actions = {
            "Batch-based work queue": "Shift the queue from batch handling to continuous flow with hourly ageing review.",
            "Late approval / dependency": "Tighten dependency SLAs and auto-escalate approvals that cross threshold.",
            "Capacity mismatch": "Rebalance staffing and slots to demand peaks for this process family.",
            "Incomplete mandatory data": "Make the missing fields blocking and close the capture gap at source.",
            "Owner handoff delay": "Reduce handoff steps and assign a single accountable owner for the next hop.",
        }
        return actions.get(cause, "Review the dominant driver and assign a corrective action owner.")

    def process_groups(self):
        catalog = self._process_catalog()
        group_map = self._process_group_map()
        hospitals = [item.get("name") for item in catalog.get("hospitals", [])]
        items = []
        for group in catalog.get("groups", []):
            members = list(group_map.get(group.get("name"), []))
            rca_counts = defaultdict(int)
            for proc in members:
                for cause in proc.get("rca", []):
                    rca_counts[cause.get("cause", "Unknown")] += int(cause.get("n", 0) or 0)
            top_rca = max(rca_counts.items(), key=lambda item: item[1]) if rca_counts else ("Unknown", 0)
            top_processes = [
                {
                    "name": proc.get("name"),
                    "breachPct": round(float(proc.get("breachPct", 0) or 0), 1),
                    "valM": round(float(proc.get("valM", 0) or 0), 3),
                    "owner": proc.get("owner"),
                }
                for proc in sorted(members, key=lambda item: (float(item.get("valM", 0) or 0), float(item.get("breachPct", 0) or 0)), reverse=True)[:3]
            ]
            avg_cycle = round(sum(float(proc.get("avgCyc", 0) or 0) for proc in members) / len(members), 1) if members else 0.0
            avg_target = round(sum(float(proc.get("avgTgt", 0) or 0) for proc in members) / len(members), 1) if members else 0.0
            medium = int(sum(int(proc.get("med", 0) or 0) for proc in members))
            breach_pct = round(float(group.get("breachPct", 0) or 0), 1)
            item = {
                "id": int(group.get("id", 0) or 0),
                "code": slugify(group.get("name", "group")),
                "name": group.get("name"),
                "nProc": int(group.get("nProc", len(members)) or 0),
                "processCount": len(members),
                "tx": int(group.get("tx", 0) or 0),
                "txDisplay": f"{int(group.get('tx', 0) or 0):,}",
                "breachPct": breach_pct,
                "slaMetPct": round(max(0.0, 100.0 - breach_pct), 1),
                "high": int(group.get("high", 0) or 0),
                "medium": medium,
                "valM": round(float(group.get("valM", 0) or 0), 2),
                "valueDisplay": f"₹{float(group.get('valM', 0) or 0):.2f}M",
                "avgCyc": avg_cycle,
                "avgTgt": avg_target,
                "departments": sorted({proc.get("dept") for proc in members if proc.get("dept")}),
                "ownerCount": len({proc.get("owner") for proc in members if proc.get("owner")}),
                "topRca": {"cause": top_rca[0], "n": top_rca[1], "recommendedAction": self._process_recommendation(top_rca[0])},
                "topProcesses": top_processes,
                "facilityCoverage": hospitals,
                "riskMix": {
                    "breachedProcesses": sum(1 for proc in members if float(proc.get("breachPct", 0) or 0) >= 62.0),
                    "atRiskProcesses": sum(1 for proc in members if 60.0 <= float(proc.get("breachPct", 0) or 0) < 62.0),
                    "highRiskEvents": int(group.get("high", 0) or 0),
                    "mediumRiskEvents": medium,
                },
            }
            items.append(item)
        return {
            "items": items,
            "summary": {
                "groupCount": len(items),
                "processCount": sum(item.get("nProc", 0) for item in items),
                "tx": sum(item.get("tx", 0) for item in items),
                "high": sum(item.get("high", 0) for item in items),
                "medium": sum(item.get("medium", 0) for item in items),
                "valM": round(sum(float(item.get("valM", 0) or 0) for item in items), 2),
            },
        }

    def processes(self, group=None, search=None, page=1, page_size=50):
        catalog = self._process_catalog()
        groups = {item.get("name"): item for item in catalog.get("groups", [])}
        grouped = self._process_group_map()
        items = []
        search_term = (search or "").strip().lower()
        for proc in catalog.get("procs", []):
            if group and proc.get("group") != group:
                continue
            haystack = " ".join([str(proc.get("name", "")), str(proc.get("group", "")), str(proc.get("dept", "")), str(proc.get("owner", "")), " ".join(c.get("cause", "") for c in proc.get("rca", []))]).lower()
            if search_term and search_term not in haystack:
                continue
            members = sorted(grouped.get(proc.get("group"), []), key=lambda item: (float(item.get("valM", 0) or 0), float(item.get("breachPct", 0) or 0)), reverse=True)
            rank = next((idx for idx, item in enumerate(members, start=1) if item.get("name") == proc.get("name")), None)
            top_rca = proc.get("rca", [{}])[0] if proc.get("rca") else {"cause": "Unknown", "n": 0}
            breach_pct = round(float(proc.get("breachPct", 0) or 0), 1)
            avg_target = float(proc.get("avgTgt", 0) or 0)
            avg_cycle = float(proc.get("avgCyc", 0) or 0)
            items.append({
                "id": slugify(f"{proc.get('group', '')}-{proc.get('name', '')}"),
                "name": proc.get("name"),
                "group": proc.get("group"),
                "groupId": groups.get(proc.get("group"), {}).get("id"),
                "dept": proc.get("dept"),
                "tx": int(proc.get("tx", 0) or 0),
                "txDisplay": f"{int(proc.get('tx', 0) or 0):,}",
                "avgCyc": round(avg_cycle, 1),
                "avgTgt": round(avg_target, 1),
                "variance": round(avg_cycle - avg_target, 1),
                "variancePct": round(safe_divide(avg_cycle - avg_target, avg_target) * 100, 1) if avg_target else 0.0,
                "breachPct": breach_pct,
                "slaMetPct": round(max(0.0, 100.0 - breach_pct), 1),
                "high": int(proc.get("high", 0) or 0),
                "med": int(proc.get("med", 0) or 0),
                "valM": round(float(proc.get("valM", 0) or 0), 3),
                "valueDisplay": f"₹{float(proc.get('valM', 0) or 0):.3f}M",
                "rca": proc.get("rca", []),
                "topRca": top_rca,
                "owner": proc.get("owner"),
                "rankWithinGroup": rank,
                "priority": "critical" if breach_pct >= 62.0 else ("high" if breach_pct >= 61.0 else "watch"),
                "recommendedAction": self._process_recommendation(top_rca.get("cause", "Unknown")),
            })
        total = len(items)
        total_tx = sum(item["tx"] for item in items)
        weighted_breach = round(sum(item["breachPct"] * item["tx"] for item in items) / total_tx, 1) if total_tx else 0.0
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "items": items[start:end],
            "page": page,
            "pageSize": page_size,
            "total": total,
            "summary": {
                "count": total,
                "tx": total_tx,
                "breachPct": weighted_breach,
                "high": sum(item["high"] for item in items),
                "med": sum(item["med"] for item in items),
                "valM": round(sum(item["valM"] for item in items), 3),
            },
            "filters": {
                "groups": [{"id": grp.get("id"), "name": grp.get("name"), "count": int(grp.get("nProc", 0) or 0)} for grp in catalog.get("groups", [])],
                "departments": sorted({item["dept"] for item in items if item.get("dept")}),
                "owners": sorted({item["owner"] for item in items if item.get("owner")}),
            },
        }

    def kpi_detail(self, kpi_id):
        if kpi_id.endswith("--m2"):
            return self._module2_kpi_detail(kpi_id)
        try:
            kpi_code, scope_type, scope_key = kpi_id.split("--", 2)
            kpi_code = kpi_code.replace("-", "_").upper()
        except ValueError:
            return None
        resolved_scope_key = self._resolve_scope_key(scope_type, scope_key)
        result = KpiResult.objects.filter(calculation_run=self.run, kpi__code=kpi_code, scope_type=scope_type, scope_key=resolved_scope_key, period_start=CURRENT_PERIOD_START).first()
        if not result:
            return None
        summary = next((x for x in self.kpi_summaries(scope_type, resolved_scope_key)["items"] if x["id"] == (result.evidence_summary.get("id") or DemoComputationEngine.kpi_result_id(result.kpi.code, result.scope_type, result.scope_key))), None)
        if not summary:
            return None
        forecast = ForecastResult.objects.filter(forecast_run__calculation_run=self.run, kpi_result=result).first()
        siblings = KpiResult.objects.filter(calculation_run=self.run, period_start=CURRENT_PERIOD_START, kpi=result.kpi, scope_type=scope_type).exclude(scope_key=scope_key)[:5]
        related = []
        neg = []
        pos = []
        for sib in siblings:
            item = {"scopeName": sib.scope_label, "value": round(float(sib.value), 2), "goal": round(float(sib.goal or 0), 2), "attainment": round(float(sib.attainment or 0), 2), "status": sib.status, "accent": "#6B5CF0", "higher": sib.kpi.direction == "higher", "fmt": sib.fmt, "unit": sib.unit, "monthly": self._series(sib.kpi.code, sib.scope_type, sib.scope_key)[0]}
            related.append(item)
            dev = round(item["value"] - item["goal"], 2)
            bucket = neg if item["status"] != "MET" else pos
            bucket.append({"label": sib.scope_label, "value": item["value"], "goal": item["goal"], "deviationPct": dev})
        finding = RcaFinding.objects.filter(calculation_run=self.run, kpi_result=result).order_by("-confidence_score").first()
        root = finding.title if finding else f"The KPI <b>{summary['metric']}</b> has no single dominant cause in the current run."
        rec = RecommendationInstance.objects.filter(calculation_run=self.run, situation__recommendations__id__isnull=False).order_by("-confidence_score").first()
        summary.update({"rootCause": root if root.startswith("<b>") else f"{root}", "recommended": {"priority": "high" if rec else "low", "text": rec.title if rec else "Monitor the current trend."}, "prediction": {"value": round(float(forecast.predicted_value), 2) if forecast else summary["value"], "ciLow": round(float(forecast.ci_low), 2) if forecast and forecast.ci_low else summary["value"], "ciHigh": round(float(forecast.ci_high), 2) if forecast and forecast.ci_high else summary["value"], "series": summary["monthly"][-4:]}, "forecast": {"monthly": [{"label": summary["monthLabels"][-1], "current": summary["value"], "prediction": None, "ci": None}, {"label": "Jul-2026", "current": None, "prediction": round(float(forecast.predicted_value), 2) if forecast else summary["value"], "ci": [round(float(forecast.ci_low), 2), round(float(forecast.ci_high), 2)] if forecast and forecast.ci_low and forecast.ci_high else None}], "quarterly": [{"label": "Q4", "current": summary["value"], "prediction": None, "ci": None}]}, "contributors": {"negative": neg[:3], "positive": pos[:3]}, "related": related})
        return summary

    def ask_suggestions(self):
        return {"items": [{"q": "Why is Cardiology slot utilisation down this week?", "module": "Module 1 · Utilisation", "icon": "activity"}, {"q": "Which payer is delaying our cash the most this month?", "module": "Module 2 · Collections", "icon": "shield"}]}

    def ask_answer_by_id(self, answer_id):
        mapping = {
            "transactions": self.answer_for("global", "transactions"),
            "kpis": self.answer_for("global", "transactions"),
            "sla": self.answer_for("global", "sla"),
            "risk": self.answer_for("global", "risk"),
            "value": self.answer_for("global", "value"),
        }
        if answer_id in mapping and mapping[answer_id]:
            return mapping[answer_id]
        if answer_id == "payer_delay":
            top = self.module2_payers()["items"][0]
            return self.answer_for("payer", top["id"]) or self.answer_for("global", answer_id)
        return self.answer_for("global", answer_id)

    def _ask_candidates(self):
        candidates = []
        candidates.extend(self.answer_for("payer", item["id"]) for item in self.module2_payers()["items"][:15])
        candidates.extend(self.answer_for("doctor", item["id"]) for item in self.module1_doctors(page=1, page_size=50)["items"])
        candidates.extend(self.answer_for("specialty", item["id"]) for item in self.module1_specialties()["items"][:15])
        for answer_id in ["transactions", "sla", "risk", "value", "payer_delay"]:
            answer = self.ask_answer_by_id(answer_id)
            if answer:
                candidates.append(answer)
        return [item for item in candidates if item]

    def ask_query(self, question):
        answer = LocalKnowledgeAgentService.route_query(question, self._ask_candidates())
        if not answer:
            answer = self.answer_for("global", "risk")
            if answer:
                answer = {**answer, "agentMode": "local_knowledge_agent", "agentMetadata": {"engine": LocalKnowledgeAgentService.QUERY_POLICY_VERSION, "question": question, "candidateCount": 0}}
        return {"answer": answer}

    def create_action(self, answer_id, action_id, owner):
        rec = RecommendationInstance.objects.filter(calculation_run=self.run).order_by("-confidence_score").first()
        title = rec.title if rec else action_id.replace("-", " ").title()
        action = ActionTask.objects.create(recommendation=rec, owner_role=owner, title=title, due_at=timezone.now() + timedelta(hours=72), status=ActionTask.Status.OPEN, expected_recovery_amount=rec.expected_recovery_amount if rec else None)
        ActionStatusHistory.objects.create(action_task=action, to_status=ActionTask.Status.OPEN, notes=f"Created from answer {answer_id}")
        agent = AgentDefinition.objects.get(code="ASK_EDNS")
        task_contract = AgentTaskingService.assignment_contract(agent=agent, situation=rec.situation if rec else None, recommendation=rec, action=action)
        return {"id": str(action.id), "taskId": str(action.id), "publicId": f"act_{uuid4().hex[:8]}", "status": "created", "title": title, "owner": owner, "sla": "72h", "createdAt": timezone.now().isoformat(), "taskContract": task_contract}

    def notifications(self, status="active"):
        qs = NotificationRecord.objects.filter(calculation_run=self.run)
        if status == "active":
            qs = qs.filter(status=NotificationRecord.Status.ACTIVE)
        items = []
        for n in qs.order_by("-created_at")[:25]:
            items.append({"id": n.notification_id, "title": n.title, "detail": n.detail, "severity": n.severity, "module": n.module, "time": "2m ago", "createdAt": n.created_at.isoformat()})
        return {"items": items, "counts": {"total": qs.count(), "high": qs.filter(severity=NotificationRecord.Severity.HIGH).count()}}

    def acknowledge_notification(self, notification_id):
        n = NotificationRecord.objects.get(notification_id=notification_id)
        n.status = NotificationRecord.Status.ACKNOWLEDGED
        n.save(update_fields=["status"])
        return {"id": notification_id, "status": "acknowledged"}

    def report_templates(self):
        return {"groups": [{"category": "Doctor & OPD (Module 1)", "templates": [{"id": "doctor-contribution", "name": "Doctor Contribution & Payout Statement", "formats": ["PDF", "Excel", "PPTX"]}]}, {"category": "Credit & AR (Module 2)", "templates": [{"id": "payer-collections", "name": "Payer Collections and AR Pack", "formats": ["PDF", "Excel"]}]}]}

    def quality_summary(self):
        upload = self.run.upload_batch
        gaps = 0 if upload and upload.rejected_rows == 0 else 3
        return {"kpis": [{"tag": "DQ", "label": "Data quality score", "value": "92.5%", "trend": "up"}, {"tag": "FEEDS", "label": "Source feeds connected", "value": str(len(self.engine.loader.required_files))}, {"tag": "GAPS", "label": "Feeds with gaps", "value": str(gaps), "trend": "warn"}, {"tag": "RBAC", "label": "Access-controlled entities", "value": "100%"}], "completenessByGroup": [{"label": "OPD & Ambulatory", "value": 94}, {"label": "Revenue Cycle", "value": 91}], "governance": [{"kind": "recommend", "title": "Role-based access", "text": "Every surface scoped to role, facility and sensitivity."}]}
